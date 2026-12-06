"""Paired A/B/C domain-skill evaluation on existing frozen tasks."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages"))

from agent_runtime import ResearchRequest
from agent_runtime.domain_skills import ANOMALY, EARNINGS, EXPERIMENT_SKILLS, SkillMode, run_domain_research
from agent_runtime.llm import BaseLLM, NativeLLMResult, NativeToolCall, OpenAICompatLLM, get_llm, load_dotenv
from agent_runtime.tool_registry import financial_registry
from evaluation_platform.datasets import load_tasks
from evaluation_platform.evaluators import evaluate, task_passed
from rag_engine.index import get_retriever


MODES: tuple[SkillMode, ...] = ("A", "B", "C")
MOCK_CASES = {"datasets": ["golden", "multidoc", "chaos"], "repeats": 1, "cases": [
    {"task_id": "G020", "skills": [ANOMALY]},
    {"task_id": "M001", "skills": [EARNINGS]},
    {"task_id": "X012", "skills": []},
]}
DEVELOPMENT_IDS = frozenset({"G012", "G013", "G020", "L011", "M001", "M002", "X012"})


class ScriptedModel(BaseLLM):
    """Fixed trajectory for exercising the harness, independent of the quality claim."""

    online = True

    def __init__(self, task_id: str):
        self.task_id = task_id

    def chat_with_tools(self, messages, tools, tool_choice="auto", tier="strong") -> NativeLLMResult:
        attempted = [call["function"]["name"] for m in messages for call in m.get("tool_calls", [])]
        conclusion = None
        calls: tuple[NativeToolCall, ...] = ()
        if self.task_id == "G020" and any(t["function"]["name"] == "load_skill" for t in tools) and not attempted:
            calls = (NativeToolCall("wrong-skill", "load_skill", json.dumps({"name": EARNINGS, "reason": "Mock negative"})),)
        elif tool_choice != "none" and (
            self.task_id == "G020" and attempted == ["load_skill"]
            or self.task_id == "M001" and not attempted and any(t["function"]["name"] == "load_skill" for t in tools)
        ):
            name = ANOMALY if self.task_id == "G020" else EARNINGS
            calls = (NativeToolCall("apply-skill", "load_skill", json.dumps({"name": name, "reason": "Mock positive"})),)
        elif "get_statements" not in attempted and tool_choice != "none":
            calls = (NativeToolCall("statements", "get_statements", "{}"),)
        else:
            data = json.loads(messages[-1]["content"])
            number = re.search(r"\[(E\d+)\].*\(net_profit: ([-\d.]+) CNY\)", data["content"])
            if self.task_id == "X012" and number:
                conclusion = {"final": {"can_answer": True, "values": {"A1": float(number[2])}}}
            else:
                conclusion = {"final": {"can_answer": True, "claims": [
                    {"text": "找到研究时点前的报表证据。", "sources": data["evidence_ids"][:1]},
                ]}}
        return NativeLLMResult(json.dumps(conclusion) if conclusion else None,
                               sum(len(m.get("content") or "") for m in messages) // 4, 20, 0,
                               "ae-t02-scripted-mock", calls, "tool_calls" if calls else "stop", usage_source="mock")


def _case_plan(manifest: dict, excluded: frozenset[str] = frozenset()) -> tuple[list[tuple[dict, set[str]]], int]:
    tasks = {t["task_id"]: t for t in load_tasks(tuple(manifest["datasets"]))}
    repeats = manifest["repeats"]
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    seen = set()
    groups = set()
    cases = []
    for row in manifest["cases"]:
        ident = row["task_id"]
        skills = set(row["skills"])
        if ident in excluded:
            raise ValueError("A named development case appears in the independent evaluation manifest.")
        if ident in seen or ident not in tasks or not skills <= EXPERIMENT_SKILLS:
            raise ValueError("Duplicate task, unknown task or unknown skill in case manifest.")
        if not skills:
            groups.add("negative")
        groups.update(skills)
        seen.add(ident)
        cases.append((tasks[ident], skills))
    if groups != EXPERIMENT_SKILLS | {"negative"}:
        raise ValueError("Include each skill's positive cases and no-skill negatives.")
    return cases, repeats


def _row(task: dict, expected: set[str], mode: SkillMode, repetition: int, rep: dict) -> dict:
    attempts = rep["skill_trace"]["attempts"]
    active = set(rep["skill_trace"]["active_skills"])
    spans = rep["trace"]
    dispatch = [t for s in spans for t in s["tool_calls"] if t["tool"] == "native_dispatch"]
    scores = evaluate(task, rep)
    return {
        "task_id": task["task_id"], "mode": mode, "repetition": repetition, "snapshot_id": rep["snapshot_id"],
        "expected_skills": sorted(expected), "active_skills": sorted(active),
        "activation_exact": active == expected if mode == "C" else None,
        "wrong_activation": bool(active - expected) if mode == "C" else None,
        "missed_skills": sorted(expected - active) if mode == "C" else None,
        "skill_attempts": attempts, "rejected_skill_attempts": sum(
            a["status"] not in {"ACTIVE", "ALREADY_ACTIVE"} for a in attempts
        ),
        "status": rep["run_outcome"]["status"],
        "passed": rep["run_outcome"]["has_final_output"] and task_passed(scores, task),
        "numerical_accuracy": scores.get("numerical_accuracy", {}).get("score"),
        "evidence_support": scores.get("support_rate", {}).get("score"),
        "pit_violation": scores.get("pit_violation", {}).get("score"),
        "model_rounds": rep["run_outcome"]["model_rounds"],
        "tool_requests": rep["run_outcome"]["tool_requests"], "admitted_tool_calls": rep["run_outcome"]["tool_calls"],
        "financial_handlers_invoked": sum(t["details"]["handler_invoked"] for t in dispatch
                                         if t["args"]["name"] != "load_skill"),
        "input_tokens": rep["totals"]["input_tokens"], "output_tokens": rep["totals"]["output_tokens"],
        "usage_sources": sorted({c.get("details", {}).get("usage_source", "unavailable")
                                 for s in spans for c in s["llm_calls"]}),
        "latency_ms": rep["totals"]["latency_ms"],
    }


def _summary(rows: list[dict]) -> dict:
    numeric = ("passed", "numerical_accuracy", "evidence_support", "pit_violation", "activation_exact",
               "wrong_activation", "model_rounds", "tool_requests", "admitted_tool_calls",
               "financial_handlers_invoked", "input_tokens", "output_tokens")
    stats = {}
    for key in numeric:
        values = [r[key] for r in rows if r[key] is not None]
        stats[key] = {"mean": statistics.mean(values) if values else None, "n": len(values)}
    negatives = [r["wrong_activation"] for r in rows if not r["expected_skills"] and r["wrong_activation"] is not None]
    stats["negative_wrong_activation"] = {"mean": statistics.mean(negatives) if negatives else None, "n": len(negatives)}
    elapsed = [r["latency_ms"] for r in rows]
    stats["latency_ms"] = {"p50": statistics.median(elapsed),
                           "p95": statistics.quantiles(elapsed, n=100, method="inclusive")[94] if len(elapsed) > 1 else elapsed[0]}
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "online"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case-file", type=Path, help="Independently labelled, frozen online case manifest.")
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {"mode": args.mode, "status": "not_run", "tasks": [], "summary": {}}

    def save() -> None:
        (args.out / "comparison.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    model: BaseLLM | None = None
    if args.mode == "online":
        if args.env_file:
            load_dotenv(args.env_file)
        model = get_llm()
        if not isinstance(model, OpenAICompatLLM) or not args.case_file:
            data["blockers"] = (["NO_ENABLED_MODEL_CREDENTIALS"] if not isinstance(model, OpenAICompatLLM) else []) + (
                ["NO_INDEPENDENT_CASE_MANIFEST"] if not args.case_file else []
            )
            if isinstance(model, OpenAICompatLLM):
                model.client.close()
            save()
            return 2
        raw = args.case_file.read_bytes()
        manifest = json.loads(raw)
        data["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        data["model"] = model.models["strong"]
    else:
        manifest = MOCK_CASES
        data["model"] = "ae-t02-scripted-mock"

    try:
        cases, repeats = _case_plan(manifest, DEVELOPMENT_IDS if args.mode == "online" else frozenset())
        if isinstance(model, OpenAICompatLLM):
            probe = model.chat_with_tools(
                [{"role": "user", "content": "Call get_statements exactly once."}],
                financial_registry().specifications(),
            )
            if not probe.tool_calls or probe.error_code:
                data["blockers"] = [probe.error_code or "NATIVE_TOOL_CALL_NOT_OBSERVED"]
                save()
                return 2
        get_retriever(None, anchors=True)
        for index, (task, expected) in enumerate(cases):
            request = ResearchRequest(ticker=task["ticker"], as_of=datetime.fromisoformat(task["as_of"]),
                                      question=task["question"], mode=task.get("mode", "deep"),
                                      fault_injection=task.get("fault_injection", {}), data_mode="offline_golden")
            for repetition in range(repeats):
                shift = (index + repetition) % len(MODES)
                snapshots = set()
                for variant in MODES[shift:] + MODES[:shift]:
                    report = run_domain_research(request, variant, llm=model or ScriptedModel(task["task_id"]))
                    snapshots.add(report["snapshot_id"])
                    data["tasks"].append(_row(task, expected, variant, repetition, report))
                    if args.mode == "mock":
                        path = args.out / f"{task['task_id']}-{variant}.json"
                        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                    save()
                if len(snapshots) != 1:
                    raise RuntimeError("Paired case used different data snapshots.")
    finally:
        if isinstance(model, OpenAICompatLLM):
            model.client.close()
    data["status"] = "mock_complete" if args.mode == "mock" else "online_complete"
    data["summary"] = {m: _summary([row for row in data["tasks"] if row["mode"] == m]) for m in MODES}
    save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
