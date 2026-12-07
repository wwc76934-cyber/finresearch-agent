import json
from datetime import datetime
from types import SimpleNamespace as NS

import httpx
import pytest

from agent_runtime.agents.debate import _accept_args, _catalog
from agent_runtime.debate_context import debate_json
from agent_runtime.graph import _account, _used_tokens
from agent_runtime.llm import BaseLLM, LLMResult, OpenAICompatLLM, estimate_tokens
from agent_runtime.state import EvidenceCard, ResearchRequest
from evaluation_platform.tracing import Tracer


AS_OF = datetime(2025, 1, 1)


class Capture(BaseLLM):
    online = True

    def __init__(self):
        self.payloads = []

    def chat(self, system, user, tier="strong", json_mode=False):
        self.payloads.append(json.loads(user))
        return LLMResult("{}", 99999, 20, 0, "scripted", estimated_input_tokens=estimate_tokens(user))


def fixture(policy):
    ctx = NS(run_id="paired", ticker="A", tickers=["A"], as_of=AS_OF, snapshot_id="s1",
             request=ResearchRequest(ticker="A", as_of=AS_OF, question="cashflow 2024Q3",
                                     debate_context_policy=policy, debate_context_capacity=1500,
                                     debate_output_reserve=150, debate_safety_margin=50),
             llm=Capture(), tracer=Tracer("paired"), evidence={}, evidence_scope={}, claims={},
             plan=NS(subtasks=[], hypotheses=[], asks=[NS(kind="metric", metric="cashflow", period="2024Q3")]))
    def add(eid, *, summary="other", source=None, date=AS_OF, ticker="A", period="2024Q3",
            snapshot="s1", metric="other", side="bull", value=1):
        ctx.evidence[eid] = EvidenceCard(evidence_id=eid, source_ref=source or eid, kind="metric",
                                       summary=summary, available_at=date, produced_by=side)
        ctx.evidence_scope[eid] = dict(ticker=ticker, period=period, snapshot_id=snapshot, metric=metric,
                                       value=value, unit="CNY")
    add("future", date=datetime(2025, 2, 1))
    add("foreign", ticker="B")
    add("wrong_period", period="2023Q3")
    add("wrong_snapshot", snapshot="s2")
    for i in range(45):
        add(f"noise{i:02d}", source="dup", summary=("cashflow " if i < 44 else "") + "noise " * 25)
    add("critical", summary="cashflow improved", metric="cashflow")
    add("counter", summary="cashflow weakened", metric="cashflow", side="bear", value=-1)
    return ctx


def run_case(ctx):
    before = {k: v.model_dump() for k, v in ctx.evidence.items()}
    with ctx.tracer.node("debate"):
        result = debate_json(ctx, "bear", "bear_response", "use provided evidence",
                           {"evidence": _catalog(ctx), "new_counter_evidence": []},
                           lambda d: True, catalog=True, counter_ids={"counter"})
    assert {k: v.model_dump() for k, v in ctx.evidence.items()} == before
    call = ctx.tracer.spans[0]["llm_calls"][0]
    return result, call["details"]["context_manifest"]


@pytest.mark.parametrize("policy", ["A", "B", "C"])
def test_paired_selection_and_manifest(policy):
    ctx = fixture(policy)
    (_, loaded), m = run_case(ctx)
    payload = ctx.llm.payloads[0]
    assert loaded == {e["id"] for key in ("evidence", "new_counter_evidence") for e in payload[key]}
    assert "future" not in loaded
    assert len(payload["new_counter_evidence"]) == int(policy == "C")
    if policy == "C":
        assert {"critical", "counter"} <= loaded
        assert m["missing_required_evidence_ids"] == []
        assert m["filtered"]["foreign"] == "out_of_scope_security"
        assert m["filtered"]["wrong_period"] == "out_of_scope_period"
        assert m["filtered"]["wrong_snapshot"] == "snapshot_mismatch"
        assert m["filtered"]["future"] == "future_disclosure"
        assert sum(r == "duplicate_source" for r in m["filtered"].values()) == 43
        assert m["filtered"]["noise44"] == "no_task_overlap"
        chosen = next(e for e in payload["evidence"] if e["id"] == "critical")
        assert all(chosen[k] for k in ("id", "security", "period", "unit", "source", "available_at"))
    else:
        assert not loaded & {"critical", "counter"}
        assert m["missing_required_evidence_ids"] == ["counter"]
        assert m["budget_triggered"] == (policy == "B")
    assert m["provider_usage"] is None


def test_required_evidence_can_exceed_budget():
    ctx = fixture("C")
    ctx.evidence["critical"].summary = "large financial evidence " * 1000
    (_, loaded), m = run_case(ctx)
    assert "critical" not in loaded
    assert m["missing_required_evidence_ids"] == ["critical"]
    assert m["filtered"]["critical"] == "input_budget"
    assert m["budget_triggered"]


def test_impossible_fixed_payload_blocks_without_call():
    ctx = fixture("C")
    ctx.request.debate_context_capacity = 50
    result, m = run_case(ctx)
    assert result is None
    assert not ctx.llm.payloads
    assert m["budget_triggered"] and m["api_attempts"] == 0


def test_claim_with_unshown_source_is_rejected():
    ctx = fixture("C")
    log = {"filtered": []}
    assert not _accept_args(ctx, [{"thesis": "profit improves", "evidence_ids": ["critical"]}],
                            "bull", "", log, loaded=set())
    assert log["filtered"]


def test_simulated_context_never_counts_as_api():
    ctx = fixture("C")
    ctx.raw_outputs, ctx.config = ["simulated scratchpad"], NS(context_isolation=False)
    with ctx.tracer.node("debate"):
        _account(ctx, "debate", {})
        ctx.tracer.llm("debate", LLMResult("{}", 100, 20, 0, "mock", estimated_input_tokens=100), "strong")
    t = ctx.tracer.totals()
    assert t["simulated_context_tokens"] > 0
    assert t["estimated_input_tokens"] == 100
    assert t["actual_input_tokens"] is None
    assert _used_tokens(ctx) == 0
    ctx.request.debate_context_policy = "A"
    assert _used_tokens(ctx) > 100


@pytest.mark.parametrize("usage", [None, {}, {"prompt_tokens": 70}, {
    "prompt_tokens": 70, "completion_tokens": 10, "total_tokens": 80,
    "prompt_tokens_details": {"cached_tokens": 32}, "completion_tokens_details": {"reasoning_tokens": 4}
}])
@pytest.mark.parametrize("native", [False, True])
def test_gateway_usage_contract(usage, native, monkeypatch):
    monkeypatch.delenv("LLM_CONTEXT_LIMITS", raising=False)
    model = OpenAICompatLLM("https://test.invalid/v1", "mock-key", "sm", "lm")
    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                                         "usage": usage})
    model.client = httpx.Client(transport=httpx.MockTransport(handler))
    tracer = Tracer("request")
    with tracer.node("debate"):
        r = model.chat_with_tools([{"role": "user", "content": "test"}], []) if native else model.chat("system", "test")
        tracer.llm("debate", r, "strong")
    t = tracer.totals()
    assert r.text == "{}"
    assert t["estimated_input_tokens"] > 0
    assert t["actual_input_tokens"] == (usage or {}).get("prompt_tokens")
    assert t["actual_output_tokens"] == (usage or {}).get("completion_tokens")
    assert t["cached_input_tokens"] == (usage or {}).get("prompt_tokens_details", {}).get("cached_tokens")
    assert t["api_attempts_without_full_usage"] == int("completion_tokens" not in (usage or {}))


def test_gateway_checks_model_window_and_sets_output_cap(monkeypatch):
    monkeypatch.setenv("LLM_CONTEXT_LIMITS", json.dumps({
        "sm": {"capacity": 100, "output_reserve": 20, "safety_margin": 10}}))
    model = OpenAICompatLLM("https://test.invalid/v1", "mock-key", "sm", "lm")
    requests = []
    def handler(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
    model.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert model.chat("system", "long " * 500).budget_blocked
    assert model.chat_with_tools([{"role": "user", "content": "long " * 500}], []).budget_blocked
    assert requests == []
    assert model.chat("system", "short").text == "{}"
    assert requests[0]["max_tokens"] == 20
