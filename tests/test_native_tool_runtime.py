import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from agent_runtime import ResearchRequest, run_research
from agent_runtime.context import drop_context
from agent_runtime.graph import prepare
from agent_runtime.llm import BaseLLM, NativeLLMResult, NativeToolCall, OpenAICompatLLM
from agent_runtime.native_runtime import RunLimits, RunStatus, run_native
from agent_runtime.state import ArchConfig
from agent_runtime.tool_registry import (
    ToolArgs, ToolDefinition, ToolOutput, ToolRegistry, ToolStatus, financial_registry,
)
from data_platform.db import ResearchRunRow, get_session_factory
from evaluation_platform import runner
from evaluation_platform.tracing import Tracer


def call(ident, name="get_statements", arguments="{}"):
    return NativeToolCall(ident, name, arguments)


def reply(*calls, final=None, text=None, finish_reason=None):
    content = json.dumps({"final": final}, ensure_ascii=False) if final is not None else text
    return NativeLLMResult(content, 20, 9, 1.0, "mock-native", calls, finish_reason, usage_source="mock")


class MockLLM(BaseLLM):
    online = True

    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    def chat_with_tools(self, messages, tools, tool_choice="auto", tier="strong"):
        self.requests.append((list(messages), tools, tool_choice))
        step = next(self.steps)
        return step(messages) if callable(step) else step


def sample_request(as_of="2025-11-03T15:00:00", question="宁德时代2025Q3累计营业收入是多少？", **kwargs):
    return ResearchRequest(ticker="300750.SZ", question=question, as_of=datetime.fromisoformat(as_of),
                           data_mode="offline_golden", **kwargs)


@pytest.fixture
def context():
    def create(llm, **request):
        ctx = prepare(sample_request(**request), ArchConfig(name="native-test"), llm=llm)
        contexts.append(ctx)
        return ctx

    contexts = []
    yield create
    for ctx in contexts:
        drop_context(ctx.run_id)


def run(ctx, **kwargs):
    with ctx.tracer.node("react_native"):
        return run_native(ctx, **kwargs)


def completed(messages):
    content = json.loads(messages[-1]["content"])
    evidence = content["evidence_ids"][0]
    return reply(final={"can_answer": True, "claims": [{"text": "存在已披露的财报证据。", "sources": [evidence]}]})


def test_native_adapter_uses_messages_tools_and_call_ids():
    first = call("call_1", arguments='{"period":"2025Q3"}')
    second = call("call_2", "get_ratios")
    requests = []

    def provider(request):
        body = json.loads(request.content)
        requests.append(body)
        msg = ({"content": None, "tool_calls": [first.message_part(), second.message_part()], "reasoning_content": "private"}
               if len(requests) == 1 else {"content": "plain text"})
        return httpx.Response(200, json={"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 25}})

    model = OpenAICompatLLM("https://test.invalid/v1", "mock", "same-model", "light")
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        model.client.close()
        model.client = client
        specs = financial_registry().specifications()
        messages = [{"role": "system", "content": "instruction"}, {"role": "user", "content": "question"}]
        received = model.chat_with_tools(messages, specs, tool_choice={"type": "function", "function": {"name": first.name}})
        assert received.tool_calls == (first, second)
        assert (received.input_tokens, received.output_tokens, received.usage_source) == (100, 25, "provider")
        assert received.latency_ms >= 0
        history = messages + [received.assistant_message()] + [
            {"role": "tool", "tool_call_id": c.id, "content": "{}"} for c in received.tool_calls
        ]
        assert model.chat_with_tools(history, specs, tool_choice="none").text == "plain text"
    assert requests[0]["messages"] == messages
    assert requests[1]["messages"] == history
    assert requests[1]["tool_choice"] == "none"
    assert requests[0]["tools"] == specs
    assert all("strict" not in t["function"] for t in specs)


@pytest.mark.parametrize(("response", "code"), [
    (httpx.Response(400, json={"error": {"message": "This model does not support tools"}}), "NATIVE_TOOLS_UNSUPPORTED"),
    (httpx.Response(400, json={"error": {"message": "Invalid tools schema"}}), "MODEL_HTTP_ERROR"),
    (httpx.Response(403, text="sensitive response"), "MODEL_HTTP_ERROR"),
    (httpx.Response(200, json={"choices": [{"message": {"function_call": {"name": "old"}}}]}), "NATIVE_TOOLS_UNSUPPORTED"),
    (httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{"id": "x"}]}}]}), "MODEL_PROTOCOL_ERROR"),
    (httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
        call("duplicate").message_part(), call("duplicate").message_part()]}}]}), "MODEL_PROTOCOL_ERROR"),
])
def test_adapter_errors_are_explicit_and_one_request(response, code):
    requests = []

    def provider(request):
        requests.append(request)
        return response

    model = OpenAICompatLLM("https://test.invalid", "mock", "same-model", "light")
    model.client.close()
    with httpx.Client(transport=httpx.MockTransport(provider)) as model.client:
        result = model.chat_with_tools([{"role": "user", "content": "test"}], [])
    assert result.error_code == code
    assert "sensitive response" not in result.error_message
    assert len(requests) == 1


def test_single_call_preserves_evidence_lineage_in_report():
    llm = MockLLM(reply(call("statement", arguments='{"period":"2025Q3"}')), completed)
    rep = run_research(sample_request(), "B2-Native", llm=llm, persist=False, run_id="test_native_trace")
    trace = next(s for s in rep["trace"] if s["node"] == "react_native")
    details = next(t["details"] for t in trace["tool_calls"] if t["tool"] == "native_dispatch")
    evidence_id = details["evidence_ids"][0]
    assert rep["run_outcome"]["status"] == "completed"
    assert rep["run_id"] == "test_native_trace"
    assert rep["totals"]["llm_calls"] == 2
    assert rep["totals"]["llm_calls_failed"] == 0
    assert evidence_id in rep["evidence"]
    artifact = rep["tool_artifacts"]["statement"]
    assert len(artifact["raw"]["metrics"]) > 1
    assert artifact["raw"]["metrics"][0]["input_ids"]
    assert artifact["evidence"][evidence_id] == rep["evidence"][evidence_id]
    assert llm.requests[1][0][-1]["tool_call_id"] == "statement"


def test_multi_call_ids_failures_and_fingerprints(context):
    llm = MockLLM(reply(call("s1"), call("bad-json", arguments="{"), call("bad-name", "not_registered"),
                        call("bad-query", "search_documents", '{}')),
                  reply(call("s2", arguments=' { } ')), completed)
    ctx = context(llm)
    outcome, results = run(ctx)
    assert outcome.status == RunStatus.COMPLETED
    assert outcome.tool_calls == 5
    assert [r.error_code for r in results] == [None, "INVALID_JSON", "UNKNOWN_TOOL", "INVALID_ARGUMENTS", None]
    first_history = llm.requests[1][0]
    assert [m["tool_call_id"] for m in first_history[3:]] == [p["id"] for p in first_history[2]["tool_calls"]]
    last = [t["details"] for t in ctx.tracer.as_dicts()[0]["tool_calls"] if t["tool"] == "native_dispatch"][-1]
    assert last["repeated_call"] and last["repeated_result"]


@pytest.mark.parametrize(("name", "args", "code"), [
    ("get_statements", '{"period":202503}', "INVALID_ARGUMENTS"),
    ("get_statements", '{"period":"2025Q5"}', "INVALID_ARGUMENTS"),
    ("get_statements", '{"period":"0000Q1"}', "INVALID_ARGUMENTS"),
    ("get_statements", '{"period":"2026Q1"}', "PIT_PERIOD_AFTER_AS_OF"),
    ("get_statements", '{"snapshot_id":"other","as_of":"2099-01-01"}', "INVALID_ARGUMENTS"),
    ("search_documents", '{"query":"   "}', "INVALID_ARGUMENTS"),
    ("search_documents", '{"query":"财务","section":"unknown"}', "INVALID_ARGUMENTS"),
    ("search_documents", '{"query":"财务","query":"公告"}', "INVALID_JSON"),
    ("search_documents", "[]", "INVALID_ARGUMENTS"),
])
def test_strict_validation_before_handler(name, args, code):
    ctx = SimpleNamespace(as_of=datetime(2025, 11, 3))
    result = financial_registry().execute(ctx, call("check", name, args))
    assert result.error_code == code
    assert result.status == ToolStatus.INVALID
    assert not result.handler_invoked


def test_existing_retry_then_model_recovers(context):
    llm = MockLLM(reply(call("first")), reply(call("retry")), completed)
    ctx = context(llm, fault_injection={"tool_error": {"tool": "get_financial_statements", "remaining": 3}})
    outcome, results = run(ctx)
    assert outcome.status == RunStatus.COMPLETED
    assert [r.status for r in results] == [ToolStatus.TRANSIENT, ToolStatus.SUCCESS]
    assert results[0].retryable
    assert not results[1].retryable
    physical = [t for t in ctx.tracer.as_dicts()[0]["tool_calls"] if t["tool"] == "get_financial_statements"]
    assert len(physical) == 4 and sum(bool(t["error"]) for t in physical) == 3


def test_unavailable_disclosure_is_an_explicit_refusal(context):
    llm = MockLLM(reply(call("unavailable", arguments='{"period":"2025Q3"}')),
                  reply(final={"can_answer": False, "reason": "报告期已结束，财报尚未披露。"}))
    ctx = context(llm, as_of="2025-09-30T15:00:00")
    outcome, results = run(ctx)
    assert outcome.status == RunStatus.UNANSWERABLE
    assert results[0].status == ToolStatus.NO_DATA
    assert results[0].error_code == "NO_DISCLOSURE_AS_OF"
    assert not results[0].evidence_ids


def test_future_retrieval_is_blocked_before_model_or_artifact(context, monkeypatch):
    from agent_runtime import tools
    from rag_engine.chunking import Chunk
    from rag_engine.retrieval import Hit

    chunk = Chunk("future", "future", "300750.SZ", None, "child", "notes", "NOTES",
                  False, None, None, None, 1, 1, "future text", datetime(2099, 1, 1))
    monkeypatch.setattr(tools, "retrieve_document_evidence", lambda *args, **kwargs: [Hit(chunk, 1.0)])
    llm = MockLLM(reply(call("future", "search_documents", '{"query":"财务"}')))
    ctx = context(llm)
    outcome, results = run(ctx)
    assert outcome.status == RunStatus.TOOL_ERROR
    assert results[0].error_code == "PIT_EVIDENCE_BLOCKED"
    assert not results[0].artifact and not ctx.evidence
    assert len(llm.requests) == 1


def test_document_artifact_retains_untrimmed_source(context, monkeypatch):
    from agent_runtime import tools
    from rag_engine.chunking import Chunk
    from rag_engine.retrieval import Hit

    text = "已披露证据。" * 300
    chunk = Chunk("source", "doc", "300750.SZ", None, "child", "notes", "NOTES",
                  False, None, None, None, 1, 1, text, datetime(2025, 10, 22))
    monkeypatch.setattr(tools, "retrieve_document_evidence", lambda *args, **kwargs: [Hit(chunk, 1.0)])
    ctx = context(MockLLM())
    result = financial_registry().execute(ctx, call("retrieval", "search_documents", '{"query":"披露"}'))
    assert result.artifact["raw"]["hits"][0]["chunk"]["text"] == text
    assert text not in result.model_visible_content
    assert result.evidence_ids[0] in ctx.evidence


def test_permanent_failure_is_a_tool_outcome(context):
    def crash(ctx, args):
        raise RuntimeError("private upstream detail")

    registry = ToolRegistry([ToolDefinition("fails", "failure", ToolArgs, crash)])
    ctx = context(MockLLM(reply(call("broken", "fails"))))
    outcome, results = run(ctx, registry=registry)
    assert outcome.status == RunStatus.TOOL_ERROR
    assert results[0].status == ToolStatus.FAILED
    assert "private upstream detail" not in results[0].error_message


def test_batch_budget_is_atomic_and_round_budget_is_distinct(context):
    observed = []

    def handler(ctx, args):
        observed.append(args)
        return ToolOutput("ok")

    registry = ToolRegistry([ToolDefinition("one", "test", ToolArgs, handler)])
    llm = MockLLM(reply(call("first", "one")), reply(call("x", "one"), call("y", "one")))
    outcome, results = run(context(llm), registry=registry, limits=RunLimits(5, 2))
    assert outcome.status == RunStatus.TOOL_BUDGET
    assert (outcome.tool_calls, outcome.tool_requests, len(observed)) == (1, 3, 1)
    assert [r.message()["tool_call_id"] for r in results] == ["first", "x", "y"]
    assert [r.status for r in results[1:]] == [ToolStatus.SKIPPED, ToolStatus.SKIPPED]
    ctx = context(MockLLM(reply(call("only", "one"))))
    outcome, _ = run(ctx, registry=registry, limits=RunLimits(1, 8))
    assert outcome.status == RunStatus.MODEL_ROUND_LIMIT
    assert not outcome.has_final_output


def test_exact_tool_budget_allows_final_text_round(context):
    llm = MockLLM(reply(call("only")), completed)
    outcome, results = run(context(llm), limits=RunLimits(2, 1))
    assert outcome.status == RunStatus.COMPLETED
    assert outcome.tool_calls == len(results) == 1
    assert llm.requests[1][2] == "none"


def test_provider_cannot_reuse_call_ids_across_rounds(context):
    llm = MockLLM(reply(call("same")), reply(call("same")))
    outcome, results = run(context(llm))
    assert outcome.status == RunStatus.MODEL_ERROR
    assert outcome.error_code == "MODEL_PROTOCOL_ERROR"
    assert [r.tool_call_id for r in results] == ["same"]


def test_six_financial_handlers_with_frozen_snapshot(context):
    registry = financial_registry()
    ctx = context(MockLLM())
    assert len(registry.specifications()) == 6
    for spec in registry.specifications():
        name = spec["function"]["name"]
        args = '{"query":"应收账款","section":"NOTES"}' if name == "search_documents" else "{}"
        result = registry.execute(ctx, call(name, name, args))
        assert result.status in (ToolStatus.SUCCESS, ToolStatus.NO_DATA), (name, result.error_message)
        assert result.handler_invoked


@pytest.mark.parametrize("text", [None, "text only", '{"final":{"can_answer":true}}',
                                  '{"final":{"can_answer":false}}', '{"final":{"can_answer":true,"values":{"A1":true}}}'])
def test_no_final_output_is_not_success(context, text):
    outcome, _ = run(context(MockLLM(reply(text=text))))
    assert outcome.status == RunStatus.NO_FINAL_OUTPUT
    assert not outcome.has_final_output


def test_unsupported_model_does_not_fallback_and_persists_failure():
    rep = run_research(sample_request(), "B2-Native", llm=BaseLLM(), persist=True)
    assert rep["run_outcome"]["status"] == "model_error"
    assert rep["run_outcome"]["error_code"] == "NATIVE_TOOLS_UNSUPPORTED"
    assert rep["totals"]["llm_calls"] == 1
    assert not rep["answers"]
    with get_session_factory()() as session:
        row = session.get(ResearchRunRow, rep["run_id"])
        assert row.status == "failed"


def test_evaluator_cannot_pass_a_failed_native_outcome(monkeypatch):
    monkeypatch.setattr(runner, "run_research", lambda *a, **kw: {
        "run_id": "test", "totals": {"latency_ms": 0}, "run_outcome": {"has_final_output": False},
    })
    monkeypatch.setattr(runner, "evaluate", lambda *a: {})
    monkeypatch.setattr(runner, "task_passed", lambda *a: True)
    monkeypatch.setattr(runner, "classify", lambda *a: None)
    task = {"task_id": "test", "ticker": "300750.SZ", "as_of": "2025-12-01", "question": "test",
            "dataset": "golden", "category": "refusal"}
    assert runner.run_task(task, "B2-Native", persist=False)["passed"] is False


@pytest.mark.parametrize("final", [
    {"can_answer": True, "values": {"unknown": 1}},
    {"can_answer": True, "claims": [{"text": "unsupported", "sources": ["E999"]}]},
    {"can_answer": True, "claims": [{"text": "no sources"}]},
])
def test_ungrounded_final_does_not_write_report_content(context, final):
    ctx = context(MockLLM(reply(final=final)))
    outcome, _ = run(ctx)
    assert outcome.status == RunStatus.NO_FINAL_OUTPUT
    assert outcome.error_code == "FINAL_NOT_GROUNDED"
    assert not ctx.claims and not ctx.answers


def test_final_value_uses_metric_record_after_matching_model_amount(context):
    def final(messages):
        text = json.loads(messages[-1]["content"])["content"]
        assert "(operating_revenue:" in text
        rec = next(r for r in ctx.calc.store.values() if r.metric == "operating_revenue")
        return reply(final={"can_answer": True, "values": {"A1": rec.value * 1.004}})

    ctx = context(MockLLM(reply(call("statement")), final))
    outcome, _ = run(ctx)
    answer = ctx.answers["A1"]
    assert outcome.status == RunStatus.COMPLETED
    assert outcome.final["values"]["A1"] == answer["value"] == ctx.metric(answer["metric_id"]).value


@pytest.mark.parametrize("code", ["GROSS_MARGIN_SHIFT", "INVENTED"])
def test_final_anomaly_links_verified_tool_flag_to_retained_claim(context, code):
    from agent_runtime import tools
    from data_platform.calculators import AnomalyFlag

    def detect(ctx, args):
        records = tools.get_financial_statements(ctx, datetime(2025, 9, 30).date())
        record = records["operating_revenue"]
        evidence = ctx.evidence_from_metric(record, "react")
        flag = AnomalyFlag(code="GROSS_MARGIN_SHIFT", severity="HIGH", metric_ids=[record.metric_id],
                           message="Anomaly", suggested_query="Margin")
        return ToolOutput("Anomaly", [evidence], raw={"flags": [flag.model_dump(mode="json")]})

    def final(messages):
        ids = json.loads(messages[-1]["content"])["evidence_ids"]
        return reply(final={"can_answer": True, "claims": [
            {"text": "信号已核查。", "sources": ids, "anomaly_code": code},
        ]})

    registry = ToolRegistry([ToolDefinition("detect_anomalies", "Detect.", ToolArgs, detect)])
    ctx = context(MockLLM(reply(call("flag", "detect_anomalies")), final))
    outcome, _ = run(ctx, registry=registry)
    if code == "INVENTED":
        assert outcome.error_code == "FINAL_NOT_GROUNDED"
        assert not ctx.anomalies and not ctx.claims
    else:
        assert outcome.status == RunStatus.COMPLETED
        anomaly = ctx.anomalies[code]
        retained = ctx.claims[anomaly["claim_id"]]
        assert anomaly["evidence_ids"] == retained.evidence_ids
        assert f"[{code}]" in retained.text


def test_g020_native_anomalies_are_visible_to_unmodified_evaluator(monkeypatch):
    from agent_runtime import native_runtime
    from evaluation_platform.datasets import load_tasks
    from evaluation_platform.evaluators import anomaly_recall

    registry = financial_registry()
    original_execute = registry.execute
    observed = []

    def remember(ctx, request):
        result = original_execute(ctx, request)
        observed.append(result)
        return result

    monkeypatch.setattr(registry, "execute", remember)
    monkeypatch.setattr(native_runtime, "financial_registry", lambda: registry)

    def final(messages):
        artifact = observed[0].artifact
        claims = []
        for flag in artifact["raw"]["flags"]:
            sources = [eid for eid, e in artifact["evidence"].items()
                       if set(e["metric_ids"]) & set(flag["metric_ids"])]
            if sources:
                claims.append({"text": flag["message"], "sources": sources, "anomaly_code": flag["code"]})
        return reply(final={"can_answer": True, "claims": claims})

    task = next(task for task in load_tasks(("golden",)) if task["task_id"] == "G020")
    request = ResearchRequest(ticker=task["ticker"], question=task["question"],
                              as_of=datetime.fromisoformat(task["as_of"]), data_mode="offline_golden")
    report = run_research(request, "B2-Native", llm=MockLLM(reply(call("flags", "detect_anomalies")), final),
                          persist=False)
    assert anomaly_recall(task, report)["score"] == 1.0
    assert all(a["claim_id"] in report["claims"] for a in report["anomalies"])
