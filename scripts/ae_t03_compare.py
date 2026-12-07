"""Paired Debate A/B/C comparison on a frozen SQLite COPY; no default live calls."""
import argparse
import json
import os
import statistics
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages"))
from agent_runtime import ResearchRequest, run_research
from agent_runtime.llm import BaseLLM, LLMResult, estimate_tokens, get_llm
from evaluation_platform.datasets import load_tasks
from evaluation_platform.evaluators import evaluate, task_passed


class ScriptedDebate(BaseLLM):
    online = True

    def chat(self, system, user, tier="strong", json_mode=False):
        try:
            data = json.loads(user)
        except (TypeError, ValueError):
            data = {}
        response = None
        if isinstance(data, dict) and "evidence" in data and '"arguments"' in system:
            items = data.get("new_counter_evidence", []) + data["evidence"]
            first = next((e for e in items if e.get("kind") in ("fact", "metric")), None)
            response = {"arguments": [{"thesis": "Financial indicator merits attention",
                                        "evidence_ids": [first["id"]]}] if first else []}
        elif '"queries"' in system and isinstance(data, dict) and "bull_points" in data:
            response = {"queries": [{"query": "应收账款 经营现金流", "section": "NOTES"}]}
        elif '"disagreements"' in system and isinstance(data, dict) and {"bull", "bear"} <= set(data):
            response = {"disagreements": [], "summary": "Evidence should be assessed with caution"}
        return LLMResult(json.dumps(response) if response else None, estimate_tokens(system + user), 0, 0,
                         "scripted-mock", estimated_input_tokens=estimate_tokens(system + user))


def metric(scores, key):
    return scores.get(key, {}).get("score")


def percentile95(values):
    return statistics.quantiles(values, n=100, method="inclusive")[94] if len(values) > 1 else values[0]


def avg(rows, key):
    values = [r[key] for r in rows if r[key] is not None]
    return statistics.mean(values) if values else None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db-copy", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--mode", choices=["offline", "mock", "online"], default="mock")
    p.add_argument("--case-file", type=Path, help="Independent cases; JSON with datasets and cases list")
    args = p.parse_args()
    if not args.db_copy.is_file():
        p.error("--db-copy must be an existing isolated SQLite copy, not the original")
    os.environ["DATABASE_URL"] = "sqlite:///" + args.db_copy.resolve().as_posix()
    os.environ["FINRESEARCH_DATA_MODE"] = "offline_golden"
    os.environ["LLM_OFFLINE"] = os.environ.get("LLM_OFFLINE", "0") if args.mode == "online" else "1"
    args.out.mkdir(parents=True, exist_ok=True)
    model = get_llm() if args.mode != "mock" else ScriptedDebate()
    architecture = "B4-no_router"
    out = {"mode": args.mode, "architecture": architecture, "results": [], "summary": {}, "blockers": []}
    if args.mode == "online":
        if not model.online:
            out["blockers"].append("NO_ENABLED_MODEL_CREDENTIALS")
        if args.case_file is None:
            out["blockers"].append("NO_INDEPENDENT_CASE_MANIFEST")
    if out["blockers"]:
        (args.out / "comparison.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(json.dumps(out))
        return
    manifest = (json.loads(args.case_file.read_text(encoding="utf-8")) if args.case_file else
                {"datasets": ["golden", "multidoc"], "cases": ["G020", "M001", "G013"]})
    cases = manifest["cases"]
    if len(set(cases)) != len(cases) or not cases:
        p.error("cases must be nonempty, unique task IDs")
    if args.mode == "online" and set(cases) & {"G020", "M001", "G013"}:
        p.error("online case file must not reuse development cases")
    tasks = {task["task_id"]: task for task in load_tasks(tuple(manifest["datasets"]))}
    if set(cases) - tasks.keys():
        p.error("case file references an unknown task ID")
    modes = ("A", "B", "C")
    for i, task_id in enumerate(cases):
        task = tasks[task_id]
        snapshots = set()
        for variant in modes[i % 3:] + modes[:i % 3]:
            request = ResearchRequest(ticker=task["ticker"], question=task["question"],
                                      as_of=datetime.fromisoformat(task["as_of"]), mode=task.get("mode", "deep"),
                                      use_memory=False, data_mode="offline_golden", debate_context_policy=variant,
                                      debate_context_capacity=4096, debate_output_reserve=512, debate_safety_margin=128)
            rep = run_research(request, architecture, llm=model, persist=False)
            snapshots.add(rep["snapshot_id"])
            scores = evaluate(task, rep)
            trace = [c["details"]["context_manifest"] for span in rep["trace"] for c in span["llm_calls"]
                     if "context_manifest" in c.get("details", {})]
            totals = rep["totals"]
            if model.online and not any(m["stage"] == "bull_open" for m in trace):
                raise RuntimeError(f"Debate not exercised for {task_id}/{variant}")
            def coverage(key):
                relevant = [m for m in trace if m["stage"] in ("bull_open", "bear_response", "bull_rebuttal")]
                expected = sum(len(m[key]) for m in relevant)
                present = sum(len(set(m[key]) & set(m["loaded_evidence_ids"])) for m in relevant)
                return present / expected if expected else None
            out["results"].append({"task_id": task_id, "policy": variant, "snapshot_id": rep["snapshot_id"],
                                   "passed": task_passed(scores, task), "numeric": metric(scores, "numerical_accuracy"),
                                   "support": metric(scores, "support_rate"), "pit": metric(scores, "pit_violation"),
                                   "latency_ms": totals["latency_ms"],
                                   "actual_input_tokens": totals["actual_input_tokens"],
                                   "actual_output_tokens": totals["actual_output_tokens"],
                                   "actual_total_tokens": totals["actual_total_tokens"],
                                   "required_proxy_coverage": coverage("required_evidence_ids"),
                                   "targeted_counter_retention": coverage("targeted_counter_evidence_ids"),
                                   "debate_estimated_input_tokens": sum(m["estimated_input_tokens"] for m in trace),
                                   "budget_triggers": sum(m["budget_triggered"] for m in trace),
                                   "hard_blocks": sum(c["budget_blocked"] for span in rep["trace"] for c in span["llm_calls"]),
                                   "context_manifest": trace})
        if len(snapshots) != 1:
            raise RuntimeError(f"snapshot drift for {task_id}")
    for policy in modes:
        rows = [r for r in out["results"] if r["policy"] == policy]
        lats = [r["latency_ms"] for r in rows]
        out["summary"][policy] = {"n": len(rows), "passes": sum(r["passed"] for r in rows),
                                   "latency_p50_ms": statistics.median(lats), "latency_p95_ms": percentile95(lats),
                                   **{key: avg(rows, key) for key in ("numeric", "support", "pit",
                                       "actual_input_tokens", "actual_output_tokens", "actual_total_tokens",
                                       "debate_estimated_input_tokens", "budget_triggers", "hard_blocks",
                                       "required_proxy_coverage", "targeted_counter_retention")}}
    (args.out / "comparison.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(out["summary"], indent=2))


if __name__ == "__main__":
    main()
