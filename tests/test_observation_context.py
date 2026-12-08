import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ae_t04_compare import assert_protocol, fixture_registry, native_call, trial

from agent_runtime.graph import prepare
from agent_runtime.context import drop_context
from agent_runtime.llm import NativeLLMResult, OpenAICompatLLM
from agent_runtime.observation_context import ObservationContext, READ
from agent_runtime.native_runtime import run_native, RunStatus
from agent_runtime.state import ArchConfig
from agent_runtime.tool_registry import ToolResult, ToolStatus
from ae_t04_compare import request, Scripted


@pytest.fixture
def archives():
    contexts = []
    def setup():
        ctx = prepare(request("C", capacity=4000), ArchConfig(name="archive-test"), llm=Scripted("tail"))
        contexts.append(ctx)
        registry = fixture_registry("tail")
        call = native_call("q1", params={"period": "2025Q3"})
        result = registry.execute(ctx, call)
        archive = ObservationContext(ctx)
        archive.store(result, 1)
        obs = archive.by_call[call.id]
        assert result.status == ToolStatus.SUCCESS
        messages = [{"role":"system","content":"system"},{"role":"user","content":"task"},
                    {"role":"assistant","content":None,"tool_calls":[call.message_part()]},result.message()]
        projected, manifest = archive.prepare(messages, registry.specifications(), "auto", 2)
        assert_protocol(projected)
        return objects(ctx, registry.extend(archive.definition()), archive, obs, result, messages, projected, manifest)
    yield setup
    for ctx in contexts:
        drop_context(ctx.run_id)


def objects(*xs):
    return SimpleNamespace(**dict(zip(("ctx", "registry", "archive", "obs", "result",
                                       "messages", "projected", "manifest"), xs)))


def read(a, **kwargs):
    return a.registry.execute(a.ctx, native_call("read", READ, {"observation_id": a.obs.ident, **kwargs}))


def test_archival_is_copy_on_write_and_original_tail_is_recoverable(archives):
    a = archives()
    receipt = json.loads(a.projected[-1]["content"])
    assert receipt["tool_name"] == "get_statements"
    assert receipt["observation_id"] == a.obs.ident and receipt["read_ref"]["tool"] == READ
    assert receipt["reason"] == "large_result" and receipt["evidence_ids"] == a.result.evidence_ids
    assert a.messages[-1] == a.result.message() and a.messages[-1] != a.projected[-1]
    assert a.manifest["after_estimated_input_tokens"] < a.manifest["before_estimated_input_tokens"]
    assert a.manifest["visible_evidence_ids"] == []
    offset = 2550
    r = read(a, offset=offset, limit_chars=300)
    data = json.loads(r.original_content)
    assert data["text"] == a.result.original_content[offset:offset + 300]
    assert data["next_offset"] == offset + 300
    r2 = read(a, offset=data["next_offset"], limit_chars=300)
    assert json.loads(r2.original_content)["text"] == a.result.original_content[offset+300:offset+600]


def test_unmasked_excerpt_still_has_controlled_read_reference(archives):
    a = archives()
    a.result.model_visible_content = "concise excerpt"
    a.messages[-1] = a.result.message()
    projected, m = a.archive.prepare(a.messages, a.registry.specifications(), "auto", 2)
    payload = json.loads(projected[-1]["content"])
    assert payload["content"] == "concise excerpt" and payload["read_ref"]["observation_id"] == a.obs.ident
    assert m["offloaded"] == {} and m["visible_evidence_ids"] == a.result.evidence_ids


def test_exact_metric_restores_value_unit_period_and_security(archives):
    a = archives()
    eid = a.result.evidence_ids[0]
    r = read(a, evidence_id=eid)
    view = json.loads(r.original_content)["metric_record"]
    original = a.result.artifact["raw"]["metrics"][0]
    assert r.status == ToolStatus.SUCCESS and r.evidence_ids == [eid]
    assert all(view[k] == original[k] for k in ("value", "unit", "ticker", "period", "metric_id", "available_at"))
    assert a.archive.read_events[-1]["status"] == "success"


@pytest.mark.parametrize(("field", "bad"), [("ticker", "000001.SZ"), ("period", "2099Q4"),
                                              ("available_at", "2099-01-01T00:00:00"),
                                              ("as_of", "2099-01-01T00:00:00")])
def test_read_revalidates_raw_and_projection_fail_closed(archives, field, bad):
    a = archives()
    a.result.artifact["raw"]["metrics"][0][field] = bad
    r = read(a, evidence_id=a.result.evidence_ids[0])
    assert r.error_code in {"OBSERVATION_SCOPE_DENIED", "OBSERVATION_UNRECOVERABLE"}
    projected, m = a.archive.prepare(a.messages, a.registry.specifications(), "auto", 2)
    assert_protocol(projected)
    out = json.loads(projected[-1]["content"])
    assert out["read_ref"] is None and out["evidence_ids"] == []
    assert m["visible_evidence_ids"] == [] and m["reference_only_evidence_ids"] == []
    assert m["offloaded"][a.obs.ident] == "scope_blocked"


def test_snapshot_change_is_denied(archives):
    a = archives()
    a.ctx.svc.snapshot_id = "different"
    assert read(a).error_code == "OBSERVATION_SCOPE_DENIED"


def test_cross_run_observation_and_arbitrary_path_are_not_accessible(archives):
    first, other = archives(), archives()
    r = other.registry.execute(other.ctx, native_call("x", READ, {"observation_id": first.obs.ident}))
    assert r.error_code == "OBSERVATION_NOT_FOUND"
    assert first.obs.ident != other.obs.ident
    r = other.registry.execute(other.ctx, native_call("x", READ, {"observation_id": other.obs.ident, "path": "/data"}))
    assert r.error_code == "INVALID_ARGUMENTS"
    assert not r.handler_invoked


def test_invalid_id_range_and_missing_source(archives):
    a = archives()
    assert read(a, evidence_id="E99999").error_code == "OBSERVATION_EVIDENCE_NOT_FOUND"
    assert read(a, offset=999999).error_code == "OBSERVATION_RANGE_INVALID"
    a.result.artifact["raw"] = {}
    assert read(a).error_code == "OBSERVATION_UNRECOVERABLE"


def test_document_restore_checks_pit_service_and_returns_period_unit(archives):
    a = archives()
    ctx = a.ctx
    doc = next(d for d in ctx.svc.documents(ctx.ticker) if d.period_end)
    eid = a.result.evidence_ids[0]
    card = ctx.evidence[eid]
    src = "chunk-mock"
    ctx.evidence[eid] = card.model_copy(update={"kind":"document","source_ref":src,"document_id":doc.document_id})
    ctx.evidence_scope[eid] = {"ticker":ctx.ticker,"snapshot_id":ctx.snapshot_id}
    chunk = {"chunk_id":src,"ticker":ctx.ticker,"document_id":doc.document_id,
             "available_at":doc.available_at.isoformat(),"unit":"CNY","text":"original page segment " * 50}
    a.result.artifact["raw"] = {"hits":[{"chunk":chunk}]}
    restored = json.loads(read(a, evidence_id=eid).original_content)
    assert restored["source"]["period_end"] == doc.period_end.isoformat()
    assert restored["source"]["unit"] == "CNY"
    assert restored["text"] == chunk["text"][:500]
    chunk["document_id"] = "unknown"
    assert read(a, evidence_id=eid).error_code == "OBSERVATION_SCOPE_DENIED"


def test_same_batch_call_ids_survive_and_recent_read_stays_intact():
    r = trial("early", "C")
    assert r["passed"] and r["protocol_errors"] == 0
    assert r["restoration_successes"] == 1 and r["restored_metric_accuracy"] is True
    assert any(m["offloaded"] for m in r["manifest"])
    assert r["manifest"][-1]["cited_evidence_ids"] and r["manifest"][-1]["verified_evidence_ids"] is None


def test_tail_required_and_budget_stops_are_measured_separately():
    assert not trial("tail","A")["passed"]
    assert not trial("tail","B")["passed"]
    c = trial("tail","C")
    assert c["passed"] and c["restoration_successes"] == 2 and c["restored_metric_accuracy"] is True
    b = trial("budget","B")
    assert b["passed"] and b["model_calls"] == 0
    assert b["manifest"][0]["stop_reason"] == "CONTEXT_BUDGET_UNSATISFIABLE"
    assert b["manifest"][0]["provider_usage"] is None


def test_gateway_applies_model_reserve_to_complete_native_request(monkeypatch):
    monkeypatch.setenv("LLM_CONTEXT_LIMITS", json.dumps({"test": {"capacity": 250, "output_reserve": 40, "safety_margin": 20}}))
    model = OpenAICompatLLM("https://test.invalid", "mock", "test", "test")
    calls = []
    def send(r):
        calls.append(json.loads(r.content))
        return httpx.Response(200, json={"choices":[{"message":{"content":"{}"}}]})
    with httpx.Client(transport=httpx.MockTransport(send)) as model.client:
        assert model.chat_with_tools([{"role":"user","content":"small"}], []).text == "{}"
        response = model.chat_with_tools([{"role":"user","content":"small"}], [{"description":"large"*1000}])
        assert response.budget_blocked and response.api_attempts == 0
    assert len(calls) == 1 and calls[0]["max_tokens"] == 40

def test_duplicate_old_record_mask_keeps_newer_protocol_pair(archives):
    a = archives()
    again = native_call("q2", params={"period":"2025Q3"})
    result = a.registry.execute(a.ctx, again)
    assert a.result.fingerprint() == result.fingerprint()
    a.archive.store(result, 2)
    messages = a.messages + [{"role":"assistant","content":None,"tool_calls":[again.message_part()]}, result.message()]
    projected, manifest = a.archive.prepare(messages, a.registry.specifications(), "auto", 3)
    assert_protocol(projected)
    assert manifest["offloaded"][a.obs.ident] == "duplicate"
    assert json.loads(projected[-1]["content"])["reason"] == "large_result"


def test_protected_recent_source_can_force_explicit_stop(archives):
    a = archives()
    # This small record must stay visible: it is from the immediately preceding tool batch.
    a.result.model_visible_content = "current indispensable metric " * 20
    a.messages[-1] = a.result.message()
    a.messages[1] = {"role":"user","content":"required goal " * 200}
    a.archive.limit = type(a.archive.limit)(850, 180, 80)
    projected, manifest = a.archive.prepare(a.messages, a.registry.specifications(), "auto", 2)
    assert manifest["stop_reason"] == "CONTEXT_BUDGET_UNSATISFIABLE"
    assert not manifest["offloaded"]
    assert "current indispensable metric" in projected[-1]["content"]
    assert_protocol(projected)


def test_receipt_id_alone_cannot_ground_final_claim(archives):
    a = archives()

    class Guess(Scripted):
        def chat_with_tools(self, messages, tools, tool_choice="auto", tier="strong"):
            if len(messages) == 2:
                return NativeLLMResult(None,0,0,0,"mock",(native_call("g",params={"period":"2025Q3"}),))
            receipt = json.loads(messages[-1]["content"])
            assert receipt["read_ref"] and receipt["reason"] == "large_result"
            final = {"final":{"can_answer":True,"claims":[{"text":"A source must be read.",
                     "sources":[receipt["evidence_ids"][0]]}]}}
            return NativeLLMResult(json.dumps(final),0,0,0,"mock")

    a.ctx.llm = Guess("tail")
    with a.ctx.tracer.node("react_native"):
        outcome, _ = run_native(a.ctx, fixture_registry("tail"))
    assert outcome.status == RunStatus.NO_FINAL_OUTPUT and outcome.error_code == "FINAL_NOT_GROUNDED"
    entry = a.ctx.tracer.as_dicts()[-1]
    assert all(t["result"] is None for t in entry["tool_calls"] if t["tool"] == "native_dispatch")
