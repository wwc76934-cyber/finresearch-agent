"""Compare B2 and B2-Native on frozen tasks. Mock mode checks the measurement path."""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages"))

from agent_runtime import ResearchRequest, run_research
from agent_runtime.llm import NativeToolCall, OpenAICompatLLM, get_llm, load_dotenv
from agent_runtime.tool_registry import InvalidToolCall, PeriodArgs, financial_registry, fingerprint
from data_platform.catalog import cn_name
from data_platform.serving import label_to_end
from evaluation_platform.datasets import load_tasks
from evaluation_platform.evaluators import evaluate, task_passed
from rag_engine.index import get_retriever


# Acceptable selections for this experiment only. Business scoring uses the existing Oracle.
EXPECTED_TOOLS = {
    "X010": {"get_valuation"},
    "X012": {"get_statements"},
    "X014": {"get_ratios"},
    "X016": {"get_ratios"},
    "G011": {"detect_anomalies", "get_statements", "get_ratios", "search_documents", "list_announcements"},
    "G021": {"list_announcements", "get_valuation", "search_documents"},
}


def mock_provider(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    last = body["messages"][-1]
    action = "get_statements"
    arguments = {"period": "2025Q3"}
    if "tools" in body and last["role"] == "user":
        message = {"content": None, "tool_calls": [
            NativeToolCall("mock-statements", action, json.dumps(arguments)).message_part(),
            NativeToolCall("mock-ratios", "get_ratios", json.dumps(arguments)).message_part(),
        ]}
    elif "tools" in body:
        statement = json.loads(body["messages"][-2]["content"])
        number = re.search(r"\[(E\d+)\].*\(net_profit: ([-\d.]+) CNY\)", statement["content"])
        final = {"can_answer": True, "values": {"A1": float(number[2])},
                 "claims": [{"text": "归母净利润可在合并财务报表中找到。", "sources": [number[1]]}]}
        message = {"content": json.dumps({"final": final}, ensure_ascii=False)}
    elif '"action"' in body["messages"][0]["content"]:
        if "O2：" in last["content"]:
            number = re.search(rf"{re.escape(cn_name('net_profit'))}=([-\d.]+)亿元", last["content"])
            final = {"can_answer": True, "values": {"A1": float(number[1]) * 1e8},
                     "claims": [{"text": "归母净利润可在合并财务报表中找到。", "sources": ["O1"]}]}
            data = {"final": final}
        else:
            data = {"action": "get_ratios" if "O1：" in last["content"] else action, "args": arguments}
        message = {"content": json.dumps(data, ensure_ascii=False)}
    else:
        message = {"content": '{"asks":[],"summary":""}'}
    return httpx.Response(200, json={"choices": [{"message": message}], "usage": {
        "prompt_tokens": 100, "completion_tokens": 20,
    }})


def observed_calls(architecture: str, report: dict, events: list[dict]) -> tuple[list[dict], dict]:
    if architecture == "B2-Native":
        calls = [{"name": t["args"]["name"], **t["details"]} for span in report["trace"]
                 for t in span["tool_calls"] if t["tool"] == "native_dispatch"]
        return calls, report["run_outcome"]

    registry = financial_registry()
    calls, seen = [], set()
    as_of = datetime.fromisoformat(report["as_of"]).date()
    for event in events:
        if event["type"] != "b2_tool_observation":
            continue
        name, args = event["name"], event["args"]
        error = None
        try:
            _, params = registry.validate(NativeToolCall("diagnostic", name, json.dumps(args)))
            signature = fingerprint([name, params.model_dump()])
            if isinstance(params, PeriodArgs) and params.period and label_to_end(params.period) > as_of:
                error = "PIT_PERIOD_AFTER_AS_OF"
        except InvalidToolCall as exc:
            error = exc.code
            signature = fingerprint([name, args])
        invoked = error != "UNKNOWN_TOOL"
        succeeded = event["has_evidence"] or name == "detect_anomalies"
        status = "permanent_error" if event["error"] else "success" if succeeded else "no_data"
        calls.append({"name": name, "error_code": error, "handler_invoked": invoked, "status": status,
                      "repeated_call": signature in seen})
        seen.add(signature)
    terminal = next((e for e in events if e["type"] == "b2_react_outcome"), None)
    return calls, {"status": terminal["status"] if terminal else "react_not_entered",
                   "model_rounds": terminal["rounds"] if terminal else 0,
                   "has_final_output": bool(terminal and terminal["status"] in ("final", "unanswerable"))}


def run_case(task: dict, architecture: str, llm: OpenAICompatLLM) -> tuple[dict, dict]:
    events = []
    request = ResearchRequest(ticker=task["ticker"], as_of=datetime.fromisoformat(task["as_of"]),
                              question=task["question"], mode=task.get("mode", "deep"), data_mode="offline_golden",
                              fault_injection=task.get("fault_injection", {}))
    started = time.perf_counter()
    report = run_research(request, architecture, llm=llm, listener=events.append, persist=False)
    latency_ms = (time.perf_counter() - started) * 1000
    calls, outcome = observed_calls(architecture, report, events)
    scores = evaluate(task, report)
    totals = report["totals"]
    row = {"task_id": task["task_id"], "architecture": architecture, "snapshot_id": report["snapshot_id"],
           "model": llm.models["strong"], "outcome": outcome["status"], "model_rounds": outcome["model_rounds"],
           "all_model_calls": totals["llm_calls"], "model_call_failures": totals["llm_calls_failed"],
           "loop_only_passed": outcome["has_final_output"] and task_passed(scores, task),
           "report_passed": task_passed(scores, task) and (architecture == "B2" or outcome["has_final_output"]),
           "calls": calls, "latency_ms": latency_ms, "tokens": totals["llm_tokens"], "scores": scores}
    return row, report


def summarize(rows: list[dict]) -> dict:
    tagged = [(c, EXPECTED_TOOLS[r["task_id"]]) for r in rows for c in r["calls"]]
    calls = [c for c, _ in tagged]
    executed = [c for c in calls if c["handler_invoked"]]
    latency = [r["latency_ms"] for r in rows]

    def rate(count, denominator):
        return count / denominator if denominator else None

    def score(name):
        values = [r["scores"][name]["score"] for r in rows if r["scores"].get(name) is not None]
        return statistics.mean(values) if values else None

    return {"tasks": len(rows), "tool_requests": len(calls), "tool_handlers_invoked": len(executed),
            "tool_selection_accuracy": rate(sum(c["name"] in expected for c, expected in tagged), len(calls)),
            "parameter_failure_rate": rate(sum(c["error_code"] in ("INVALID_JSON", "INVALID_ARGUMENTS", "PIT_PERIOD_AFTER_AS_OF")
                                               for c in calls), len(calls)),
            "unknown_tool_rate": rate(sum(c["error_code"] == "UNKNOWN_TOOL" for c in calls), len(calls)),
            "invalid_call_rate": rate(sum(c["error_code"] in ("UNKNOWN_TOOL", "INVALID_JSON", "INVALID_ARGUMENTS",
                                                            "PIT_PERIOD_AFTER_AS_OF", "TOOL_BUDGET") for c in calls), len(calls)),
            "tool_execution_success_rate": rate(sum(c["status"] in ("success", "no_data") for c in executed), len(executed)),
            "redundant_call_rate": rate(sum(c["repeated_call"] for c in calls), len(calls)),
            "task_success_rate": statistics.mean(r["loop_only_passed"] for r in rows),
            "citation_validity": score("citation_validity"), "numerical_accuracy": score("numerical_accuracy"),
            "pit_violation_rate": score("pit_violation"), "model_rounds_mean": statistics.mean(r["model_rounds"] for r in rows),
            "tool_requests_mean": len(calls) / len(rows), "tokens_mean": statistics.mean(r["tokens"] for r in rows),
            "p50_ms": statistics.median(latency),
            "p95_ms": statistics.quantiles(latency, n=100, method="inclusive")[94] if len(latency) > 1 else latency[0]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "online"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    payload = {"mode": args.mode, "status": "not_run", "tasks": [], "summary": {}}

    def save():
        (args.out / "comparison.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.mode == "online":
        if args.env_file:
            load_dotenv(args.env_file)
        llm = get_llm()
        if not isinstance(llm, OpenAICompatLLM):
            payload["blocker"] = "No enabled OpenAI-compatible model credentials."
            save()
            return 2
        probe = llm.chat_with_tools([{"role": "user", "content": "Call get_statements exactly once."}],
                                    financial_registry().specifications())
        if probe.error_code or not probe.tool_calls:
            payload["blocker"] = probe.error_code or "PROBE_EMITTED_NO_NATIVE_TOOL_CALL"
            payload["probe"] = {"model": probe.model, "in": probe.input_tokens, "out": probe.output_tokens,
                                "usage_source": probe.usage_source, "latency_ms": probe.latency_ms}
            llm.client.close()
            save()
            return 2
    else:
        llm = OpenAICompatLLM("https://mock.invalid/v1", "mock", "mock-scripted", "mock-scripted")
        llm.client.close()
        llm.client = httpx.Client(transport=httpx.MockTransport(mock_provider))

    try:
        get_retriever(None, anchors=True)  # same cached index key used by RunContext
        task_ids = {"X012"} if args.mode == "mock" else EXPECTED_TOOLS.keys()
        tasks = [task for task in load_tasks(("chaos", "golden")) if task["task_id"] in task_ids]
        for index, task in enumerate(tasks):
            pair = []
            order = ("B2", "B2-Native") if index % 2 == 0 else ("B2-Native", "B2")
            for architecture in order:
                llm.fatal_error = None
                row, report = run_case(task, architecture, llm)
                pair.append(row)
                payload["tasks"].append(row)
                (args.out / f"{task['task_id']}-{architecture}.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                save()
            if pair[0]["snapshot_id"] != pair[1]["snapshot_id"]:
                raise RuntimeError("Paired experiment used different data snapshots.")
    finally:
        llm.client.close()

    payload["status"] = "mock_complete" if args.mode == "mock" else "online_complete"
    for architecture in ("B2", "B2-Native"):
        payload["summary"][architecture] = summarize([r for r in payload["tasks"] if r["architecture"] == architecture])
    save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
