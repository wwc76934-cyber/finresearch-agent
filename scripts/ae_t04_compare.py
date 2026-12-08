"""Paired Native A/B/C fixtures; synthetic stress is never a real-model result."""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages"))

from agent_runtime import ResearchRequest, run_research
from agent_runtime.context import drop_context
from agent_runtime.graph import prepare
from agent_runtime.llm import BaseLLM, NativeLLMResult, NativeToolCall, estimate_tokens, native_request_body
from agent_runtime.native_runtime import run_native, RunLimits, RunStatus
from agent_runtime.state import ArchConfig
from agent_runtime.tool_registry import PeriodArgs, ToolDefinition, ToolOutput, ToolRegistry, _financial_tool

SCENARIOS = ("short", "early", "tail", "budget")
END_MARKER = "STRESS_FIXTURE_LATE_DISCLOSURE"
ORDER = "ABC"


def request(policy, question="Compare operating quality based on disclosed statements.", capacity=2550):
    return ResearchRequest(ticker="300750.SZ", as_of=datetime.fromisoformat("2025-11-03T15:00:00"),
                           question=question, data_mode="offline_golden", use_memory=False,
                           native_context_policy=policy, native_context_capacity=capacity,
                           native_output_reserve=256, native_safety_margin=128)


def native_call(ident, name="get_statements", params=None):
    return NativeToolCall(ident, name, json.dumps(params or {}, ensure_ascii=False))


def assert_protocol(messages):
    assert [m["role"] for m in messages[:2]] == ["system", "user"]
    i, seen = 2, set()
    while i < len(messages):
        assistant = messages[i]
        assert assistant["role"] == "assistant"
        ids = [call["id"] for call in assistant["tool_calls"]]
        assert set(ids).isdisjoint(seen) and len(set(ids)) == len(ids)
        actual = messages[i + 1:i + 1 + len(ids)]
        assert [(m["role"], m["tool_call_id"]) for m in actual] == [("tool", x) for x in ids]
        seen.update(ids)
        i += 1 + len(ids)


def payloads(messages):
    return {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}


class Scripted(BaseLLM):
    online = True

    def __init__(self, scenario):
        self.scenario = scenario
        self.round = 0
        self.requests = []
        self.read = False
        self.bad_protocol = 0

    def chat_with_tools(self, messages, tools, tool_choice="auto", tier="strong"):
        try:
            assert_protocol(messages)
        except AssertionError:
            self.bad_protocol += 1
            raise
        self.round += 1
        estimate = estimate_tokens(json.dumps(native_request_body(type(self).__name__, messages, tools, tool_choice),
                                              ensure_ascii=False))
        self.requests.append(estimate)
        data = payloads(messages)
        def reply(*calls, final=None):
            return NativeLLMResult(json.dumps({"final": final}) if final else None,
                                   estimate, 0, 0, "scripted-only", calls,
                                   "tool_calls" if calls else "stop", usage_source="mock",
                                   estimated_input_tokens=estimate)
        def claim(eid):
            return reply(final={"can_answer": True,
                                "claims": [{"text": "The requested financial evidence was retained.", "sources": [eid]}]})
        def no():
            return reply(final={"can_answer": False, "reason": "Required observation is unavailable."})

        if self.round == 1:
            if self.scenario == "early":
                return reply(native_call("early", params={"period": "2025Q3"}),
                             native_call("other", "get_ratios", {"period": "2025Q2"}))
            return reply(native_call("early", params={"period": "2025Q3"}))

        first = data.get("early", {})
        content = first.get("content", "")
        ids = first.get("evidence_ids", [])
        if self.scenario == "short":
            if first.get("reason") and first.get("read_ref") and ids and not self.read:
                self.read = True
                return reply(native_call("restore", "read_observation",
                                         {"observation_id": first["observation_id"], "evidence_id": ids[0]}))
            restored = data.get("restore", {})
            source_ids = restored.get("evidence_ids") or ids
            return claim(source_ids[0]) if source_ids else no()
        if self.scenario == "early" and self.round == 2:
            return reply(native_call("new-a", "get_ratios", {"period": "2025Q1"}),
                         native_call("new-b", "get_ratios", {"period": "2024Q4"}))
        if self.scenario == "early" and self.round == 3:
            return reply(native_call("new-c", "get_ratios", {"period": "2024Q3"}))

        if first.get("reason") and first.get("read_ref") and ids and not self.read:
            self.read = True
            if self.scenario == "tail":
                return reply(native_call("tail-read", "read_observation",
                                         {"observation_id": first["observation_id"], "offset": 2550, "limit_chars": 600}),
                             native_call("restore", "read_observation",
                                         {"observation_id": first["observation_id"], "evidence_id": ids[0]}))
            return reply(native_call("restore", "read_observation",
                                     {"observation_id": first["observation_id"], "evidence_id": ids[0]}))
        restored = data.get("restore", {})
        tail = data.get("tail-read", {}).get("content", "")
        if self.scenario == "tail" and END_MARKER not in content and END_MARKER not in tail:
            return no()
        if restored.get("evidence_ids"):
            return claim(restored["evidence_ids"][0])
        return claim(ids[0]) if ids and content else no()


def fixture_registry(scenario):
    def handler(name, ctx, args):
        base = _financial_tool("get_statements", ctx, args)
        if not base.evidence:
            return base
        ev = next(e for e in base.evidence if ctx.metric(e.source_ref).value is not None)
        rec = ctx.metric(ev.source_ref)
        raw = {"metrics": [rec.model_dump(mode="json")]}
        text = base.text
        if scenario in ("early", "tail"):
            text = ("padding " * (350 if scenario == "tail" else 280)) + (
                END_MARKER + " " if scenario == "tail" else "") + base.text
        return ToolOutput(text, [ev], raw)
    return ToolRegistry([ToolDefinition(name, "Read financial statements in an as-of period.", PeriodArgs,
                                        lambda ctx, a, name=name: handler(name, ctx, a))
                         for name in ("get_statements", "get_ratios")])


def trial(scenario, policy):
    q = "Compare operating quality based on disclosed statements. "
    cap = {"short": 3600, "tail": 2600, "early": 2850, "budget": 1500}[scenario]
    if scenario == "budget":
        q = "mandatory objective " * 1500
    model = Scripted(scenario)
    started = time.perf_counter()
    if scenario == "short":
        # Public B2-Native entry and real financial registry without overrides.
        rep = run_research(request(policy, q, cap), "B2-Native", llm=model, persist=False)
        trace = rep["trace"]
        status = rep["run_outcome"]["status"]
        snapshot = rep["snapshot_id"]
        cited = {eid for claim in rep["claims"].values() for eid in claim["evidence_ids"]}
        pit_violations = sum(datetime.fromisoformat(rep["evidence"][eid]["available_at"]) >
                             datetime.fromisoformat(rep["as_of"]) for eid in cited)
        results = None
    else:
        ctx = prepare(request(policy, q, cap), ArchConfig(name="t04-fixture"), llm=model)
        try:
            with ctx.tracer.node("react_native"):
                result, results = run_native(ctx, fixture_registry(scenario), RunLimits(model_rounds=8, tool_calls=8))
            trace = ctx.tracer.as_dicts()
            status = str(result.status)
            snapshot = ctx.snapshot_id
            cited = {eid for claim in ctx.claims.values() for eid in claim.evidence_ids}
            pit_violations = sum(ctx.evidence[e].available_at > ctx.as_of for e in cited)
        finally:
            drop_context(ctx.run_id)
    elapsed = (time.perf_counter() - started) * 1000
    calls = [c for sp in trace for c in sp["llm_calls"]]
    manifests = [c["details"]["context_manifest"] for c in calls if "context_manifest" in c.get("details", {})]
    restorations = [r for m in manifests for r in m.get("requested_restorations", [])]
    verified_metrics = []
    if results:
        for tool_result in results:
            if tool_result.tool_name == "read_observation" and tool_result.status == "success":
                payload = json.loads(tool_result.original_content)
                if "metric_record" in payload:
                    rows = [row for r in results for row in r.artifact.get("raw", {}).get("metrics", [])
                            if row["metric_id"] == payload["metric_record"]["metric_id"]]
                    verified_metrics.append(bool(rows and all(payload["metric_record"][k] == rows[0][k]
                                                              for k in ("value", "unit", "period", "ticker"))))
    repeats = [t for s in trace for t in s["tool_calls"] if t["tool"] == "native_dispatch"
               and t["args"]["name"] != "read_observation" and t["details"]["repeated_call"]]
    return {"scenario": scenario, "policy": policy, "snapshot": snapshot, "status": status,
            "passed": status == (RunStatus.CONTEXT_BUDGET if scenario == "budget" else RunStatus.COMPLETED),
            "necessary_evidence_retained": bool(cited) if scenario != "budget" else None,
            "protocol_errors": model.bad_protocol, "pit_violations": pit_violations,
            "max_request_estimate": max(model.requests, default=0),
            "model_calls": len(model.requests), "restoration_attempts": len(restorations),
            "restoration_successes": sum(r["status"] == "success" for r in restorations),
            "restored_metric_accuracy": all(verified_metrics) if verified_metrics else None,
            "business_repeated_calls": len(repeats), "elapsed_ms": round(elapsed, 3),
            "actual_input_tokens": None, "actual_output_tokens": None, "manifest": manifests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-copy", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not args.db_copy.is_file() or args.repeats < 1:
        parser.error("Use an existing frozen SQLite copy and a positive repeat count.")
    os.environ["DATABASE_URL"] = "sqlite:///" + args.db_copy.resolve().as_posix()
    os.environ["FINRESEARCH_DATA_MODE"] = "offline_golden"
    os.environ["LLM_OFFLINE"] = "1"
    trial("short", "A")  # unmeasured warm-up for imports, SQLite and retrieval indexes
    results = []
    for i, scenario in enumerate(SCENARIOS):
        for j in range(args.repeats):
            shift = (i + j) % 3
            rows = [trial(scenario, arm) for arm in ORDER[shift:] + ORDER[:shift]]
            assert len({row["snapshot"] for row in rows}) == 1
            results.extend(rows)
    summary = {}
    for scenario in SCENARIOS:
        summary[scenario] = {}
        for policy in ORDER:
            rows = [r for r in results if r["scenario"] == scenario and r["policy"] == policy]
            times = [r["elapsed_ms"] for r in rows]
            summary[scenario][policy] = {"passed": sum(r["passed"] for r in rows), "n": len(rows),
                                         "statuses": sorted({r["status"] for r in rows}),
                                         "protocol_errors": sum(r["protocol_errors"] for r in rows),
                                         "pit_violations": sum(r["pit_violations"] for r in rows),
                                         "max_preflight_estimate": max((m["before_estimated_input_tokens"]
                                                                       for r in rows for m in r["manifest"]), default=0),
                                         "local_policy_p50_ms": round(statistics.median([m["compaction_latency_ms"]
                                                                       for r in rows for m in r["manifest"]]), 3)
                                         if any(r["manifest"] for r in rows) else None,
                                         "read_latency_p50_ms": round(statistics.median([e["latency_ms"]
                                               for r in rows for m in r["manifest"] for e in m.get("requested_restorations", [])]), 3)
                                         if any(r["restoration_attempts"] for r in rows) else None,
                                         "max_request_estimate": max(r["max_request_estimate"] for r in rows),
                                         "restoration_attempts": sum(r["restoration_attempts"] for r in rows),
                                         "restoration_successes": sum(r["restoration_successes"] for r in rows),
                                         "cited_necessary": sum(bool(r["necessary_evidence_retained"]) for r in rows),
                                         "repeated_business_calls": sum(r["business_repeated_calls"] for r in rows),
                                         "latency_p50_ms": round(statistics.median(times), 2),
                                         "latency_p95_ms": round(statistics.quantiles(times, n=100, method="inclusive")[94]
                                                                 if len(times) > 1 else times[0], 2)}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "comparison.json").write_text(json.dumps({"mode": "MOCK", "summary": summary, "results": results},
                                                        ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
