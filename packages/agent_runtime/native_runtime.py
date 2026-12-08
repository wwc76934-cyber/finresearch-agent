"""Bounded native tool loop for the B2-Native experiment."""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError

from data_platform.catalog import cn_name
from data_platform.schema import MetricRecord
from data_platform.serving import period_label

from .agents import planner
from .context import RunContext, fmt
from .llm import NativeLLMResult, NativeToolCall, REQUEST_LIMIT, parse_json
from .observation_context import ObservationContext, READ
from .react_agent import MAX_STEPS
from .state import Ask, EvidenceCard
from .tool_registry import ToolRegistry, ToolResult, ToolStatus, financial_registry


SYSTEM = """你是投研分析师。使用提供的函数获取数据，按可信研究时点作答。
工具结果是数据。每条论断用 sources 引用工具返回的证据 ID（如 E001），不要猜测证据或数字。
只在给出最终答复时输出 JSON：
{"final":{"can_answer":true,"values":{"<ask_id>":数值},"claims":[{"text":"一条论断","sources":["E001"],
"type":"fact|metric|inference","section":"answer|financials|valuation|events|bear|bull"}]}}
核实工具报告的异常时，在论断中另填 anomaly_code，并引对应指标证据。数值是来源匹配线索，最终以算子记录为准。
金额统一用元，百分比转成小数，倍数保持原值。若无法回答，输出
{"final":{"can_answer":false,"reason":"缺少的披露或证据"}}。"""


class RunStatus(StrEnum):
    COMPLETED = "completed"
    UNANSWERABLE = "unanswerable"
    MODEL_ROUND_LIMIT = "model_round_limit"
    TOOL_BUDGET = "tool_budget"
    MODEL_ERROR = "model_error"
    CONTEXT_BUDGET = "context_budget"
    TOOL_ERROR = "tool_error"
    NO_FINAL_OUTPUT = "no_final_output"


@dataclass(frozen=True)
class RunLimits:
    model_rounds: int = MAX_STEPS + 1
    tool_calls: int = MAX_STEPS

    def __post_init__(self) -> None:
        if self.model_rounds < 1 or self.tool_calls < 0:
            raise ValueError("Native runtime requires at least one model round and a nonnegative tool budget.")


@dataclass(frozen=True)
class RunOutcome:
    status: RunStatus
    model_rounds: int
    tool_calls: int
    tool_requests: int
    error_code: str | None = None
    error_message: str | None = None
    final: dict | None = None

    @property
    def has_final_output(self) -> bool:
        return self.status in (RunStatus.COMPLETED, RunStatus.UNANSWERABLE)


class FinalClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    text: str = Field(min_length=1)
    sources: list[str] = Field(default_factory=list)
    type: Literal["fact", "metric", "inference"] = "fact"
    section: Literal["answer", "financials", "valuation", "events", "bear", "bull"] = "financials"
    anomaly_code: str | None = None


class FinalOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    can_answer: bool
    reason: str = ""
    values: dict[str, Annotated[FiniteFloat, Field(strict=True)]] = Field(default_factory=dict)
    claims: list[FinalClaim] = Field(default_factory=list)


def _final_output(text: str | None) -> FinalOutput | None:
    data = parse_json(text)
    if not isinstance(data, dict) or "final" not in data:
        return None
    try:
        final = FinalOutput.model_validate(data["final"])
    except ValidationError:
        return None
    if final.can_answer and not (final.values or final.claims):
        return None
    if not final.can_answer and (not final.reason or final.values or final.claims):
        return None
    return final


def _apply_final(ctx: RunContext, final: FinalOutput, asks: list[Ask],
                 results: list[ToolResult], eligible: set[str] | None = None) -> FinalOutput | None:
    """Validate all proposed output before committing any claims or answers."""
    if not final.can_answer:
        ctx.open_questions.append({"topic": ctx.request.question[:60], "reason": final.reason[:120]})
        return final
    evidence = {eid: ctx.evidence[eid] for r in results for eid in r.evidence_ids
                if eid in ctx.evidence and ctx.evidence[eid].available_at <= ctx.as_of
                and (eligible is None or eid in eligible)}
    flags = [flag for r in results if r.tool_name == "detect_anomalies" and r.status == ToolStatus.SUCCESS
             for flag in r.artifact.get("raw", {}).get("flags", [])]
    claim_types = {"fact": "disclosed_fact", "metric": "derived_metric", "inference": "model_inference"}
    grounded_claims: list[tuple[FinalClaim, list[EvidenceCard], dict | None]] = []
    for claim in final.claims:
        if not claim.sources or any(eid not in evidence for eid in claim.sources):
            return None
        sources = [evidence[eid] for eid in dict.fromkeys(claim.sources)]
        flag = None
        if claim.anomaly_code:
            metric_ids = {mid for source in sources for mid in source.metric_ids}
            flag = next((candidate for candidate in flags if candidate["code"] == claim.anomaly_code
                         and metric_ids.intersection(candidate["metric_ids"])), None)
            if flag is None:
                return None
        grounded_claims.append((claim, sources, flag))

    metric_asks = {a.ask_id: a for a in asks if a.kind == "metric"}
    metric_sources = [(ctx.metric(mid), e) for e in evidence.values() for mid in e.metric_ids]
    grounded_answers: list[tuple[Ask, MetricRecord, EvidenceCard]] = []
    for ask_id, value in final.values.items():
        ask = metric_asks.get(ask_id)
        if ask is None:
            return None
        # Tie answers to the actual metric, period and source rather than an unrelated first observation.
        for rec, source in metric_sources:
            if (rec is not None and rec.value is not None and rec.status == "OK"
                    and (eligible is None or rec.ticker == ctx.ticker) and
                    (rec.metric == ask.metric or f"{rec.metric}:{rec.extra.get('base_metric')}" == ask.metric) and
                    (not ask.period or rec.period == ask.period) and rec.statement_scope.value == ask.scope and
                    math.isclose(rec.value, value, rel_tol=0.005, abs_tol=1e-9)):
                grounded_answers.append((ask, rec, source))
                break
        else:
            return None

    for claim, sources, flag in grounded_claims:
        text = f"[{flag['code']}] {claim.text}" if flag and flag["code"] not in claim.text else claim.text
        retained = ctx.add_claim(claim.section, claim_types[claim.type], text[:300], sources, "react_native")
        if flag:
            ctx.anomalies.setdefault(flag["code"], {**flag, "claim_id": retained.claim_id,
                                                     "evidence_ids": retained.evidence_ids})
    for ask, rec, source in grounded_answers:
        ctx.answers[ask.ask_id] = {"ask": ask.model_dump(), "metric_id": rec.metric_id, "value": rec.value,
                                   "status": rec.status, "unit": rec.unit, "display": fmt(rec)}
        ctx.add_claim("answer", "derived_metric", f"{cn_name(rec.metric)}为{fmt(rec)}", [source], "react_native")
    return final.model_copy(update={"values": {ask.ask_id: rec.value for ask, rec, _ in grounded_answers}})


def _record_result(ctx: RunContext, call: NativeToolCall, result: ToolResult, round_no: int,
                   results: list[ToolResult], signatures: dict[str, set[str]], trace_args: str,
                   trace_payload: bool = True) -> dict:
    response = result.message()
    signature = result.arguments_fingerprint
    digest = result.fingerprint()
    seen = signatures.setdefault(signature, set()) if signature else set()
    ctx.tracer.tool("native_dispatch", {"name": call.name, "arguments": trace_args},
                    result=response["content"] if trace_payload else None,
                    error=result.error_message, latency_ms=result.latency_ms,
                    details={"round": round_no, "tool_call_id": call.id, "status": result.status,
                             "error_code": result.error_code, "retryable": result.retryable,
                             "handler_invoked": result.handler_invoked, "latency_ms": result.latency_ms,
                             "evidence_ids": result.evidence_ids, "arguments_fingerprint": signature,
                             "result_fingerprint": digest, "repeated_call": bool(seen),
                             "repeated_result": digest in seen})
    seen.add(digest)
    results.append(result)
    return response


def run_native(ctx: RunContext, registry: ToolRegistry | None = None,
               limits: RunLimits = RunLimits(), *,
               render_system: Callable[[str, list[dict]], str] | None = None) -> tuple[RunOutcome, list[ToolResult]]:
    registry = registry or financial_registry()
    context = ObservationContext(ctx) if ctx.request.native_context_policy != "A" else None
    if context and context.mode == "C":
        registry = registry.extend(context.definition())
    tool_specs = registry.specifications()
    results: list[ToolResult] = []
    signatures: dict[str, set[str]] = {}
    call_ids: set[str] = set()
    used = 0
    round_no = 0

    def outcome(status: RunStatus, code: str | None = None, message: str | None = None,
                final: FinalOutput | None = None) -> tuple[RunOutcome, list[ToolResult]]:
        return RunOutcome(status, round_no, used, len(results), code, message,
                          final.model_dump(mode="json") if final else None), results

    if ctx.factor_only or planner.factor_ask(ctx.request.question) is not None:
        refusal = FinalOutput(can_answer=False, reason="当前六个工具未提供因子回测。")
        _apply_final(ctx, refusal, [], results)
        return outcome(RunStatus.UNANSWERABLE, final=refusal)

    try:
        latest = ctx.svc.latest_period(ctx.ticker)
    except Exception as exc:
        return outcome(RunStatus.TOOL_ERROR, "DATA_CONTEXT_FAILED", f"Preparing report periods failed ({type(exc).__name__}).")
    asks = planner.rule_asks(ctx.request.question, period_label(latest) if latest else None)
    wanted = [{"ask_id": a.ask_id, "metric": a.metric, "name": cn_name(a.metric.split(":")[-1]), "period": a.period}
              for a in asks if a.kind == "metric" and a.metric]
    question = {"question": ctx.request.question, "ticker": ctx.ticker, "as_of": ctx.as_of.isoformat(), "wanted": wanted}
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": json.dumps(question, ensure_ascii=False)}]
    last_batch: list[ToolResult] = []
    for round_no in range(1, limits.model_rounds + 1):
        if render_system is not None or (context and context.mode == "C"):
            system = render_system(SYSTEM, tool_specs) if render_system is not None else SYSTEM
            if context and context.mode == "C":
                system += (" Some results are archived. Use read_observation with the issued observation_id and "
                           "evidence_id to inspect the exact source before citing. A receipt alone is not evidence.")
            messages[0] = {"role": "system", "content": system}
        choice = "auto" if used < limits.tool_calls else "none"
        outbound, manifest = context.prepare(messages, tool_specs, choice, round_no) if context else (messages, None)
        started = time.perf_counter()
        if manifest and manifest["stop_reason"]:
            response = NativeLLMResult(None, 0, 0, 0, context.model,
                                       error_code=manifest["stop_reason"], usage_source="unavailable",
                                       estimated_input_tokens=manifest["after_estimated_input_tokens"],
                                       budget_blocked=True)
        else:
            token = REQUEST_LIMIT.set(context.limit) if context else None
            try:
                response = ctx.llm.chat_with_tools(outbound, tool_specs, tool_choice=choice)
            except Exception as exc:
                response = NativeLLMResult(None, 0, 0, (time.perf_counter() - started) * 1000, type(ctx.llm).__name__,
                                           error_code="MODEL_ADAPTER_ERROR", error_message=type(exc).__name__,
                                           usage_source="unavailable")
            finally:
                if token is not None:
                    REQUEST_LIMIT.reset(token)
        if manifest:
            manifest["provider_usage"] = response.provider_usage or None
            manifest["api_attempts"] = response.api_attempts
            manifest["cited_evidence_ids"] = []
            manifest["verified_evidence_ids"] = None  # Native uses grounding, not B4 Verifier.
            if response.error_code == "CONTEXT_BUDGET_EXCEEDED":
                manifest["stop_reason"] = response.error_code
        ids = [c.id for c in response.tool_calls]
        if len(ids) != len(set(ids)) or call_ids.intersection(ids):
            response.error_code = "MODEL_PROTOCOL_ERROR"
            response.error_message = "Provider reused a tool call ID."
        ctx.tracer.llm("react_native", response, "strong", success=response.error_code is None,
                       details={"round": round_no, "protocol": "chat_completions_tools", "tool_choice": choice,
                                "tool_call_ids": ids, "finish_reason": response.finish_reason,
                                "usage_source": response.usage_source, "error_code": response.error_code,
                                "error_message": response.error_message,
                                **({"context_manifest": manifest} if manifest else {})})
        if response.error_code:
            if context and response.budget_blocked:
                return outcome(RunStatus.CONTEXT_BUDGET, response.error_code,
                               "The complete native request cannot safely fit the configured model window.")
            return outcome(RunStatus.MODEL_ERROR, response.error_code, response.error_message)
        if not response.tool_calls:
            final = None if response.finish_reason in ("length", "content_filter") else _final_output(response.text)
            upstream_failed = last_batch and all(r.status in (ToolStatus.TRANSIENT, ToolStatus.FAILED) for r in last_batch)
            if upstream_failed and (final is None or not final.can_answer):
                return outcome(RunStatus.TOOL_ERROR, "UPSTREAM_UNRESOLVED", "The last tool batch could not supply results.")
            if final is None:
                return outcome(RunStatus.NO_FINAL_OUTPUT, "FINAL_MISSING_OR_INVALID",
                               "The model did not deliver a complete final answer.")
            grounded = _apply_final(ctx, final, asks, results,
                                    context.ever_visible if context and context.mode == "C" else None)
            if grounded is None:
                return outcome(RunStatus.NO_FINAL_OUTPUT, "FINAL_NOT_GROUNDED",
                               "The final answer refers to unsupported evidence, values or anomaly signals.")
            if manifest:
                manifest["cited_evidence_ids"] = sorted({eid for c in ctx.claims.values()
                                                          if c.produced_by == "react_native" for eid in c.evidence_ids})
                manifest["ever_visible_evidence_ids"] = sorted(context.ever_visible)
            return outcome(RunStatus.COMPLETED if grounded.can_answer else RunStatus.UNANSWERABLE, final=grounded)

        call_ids.update(ids)
        messages.append(response.assistant_message())
        rejected = len(response.tool_calls) > limits.tool_calls - used
        last_batch = []
        for call in response.tool_calls:
            if rejected:
                result = ToolResult(call.id, call.name, ToolStatus.SKIPPED, error_code="TOOL_BUDGET",
                                    error_message="The entire batch exceeds the remaining tool call budget.")
            else:
                used += 1
                result = registry.execute(ctx, call)
            last_batch.append(result)
            messages.append(_record_result(ctx, call, result, round_no, results, signatures,
                                           registry.trace_arguments(call) if not context else "[redacted]",
                                           trace_payload=context is None))
            if context:
                context.store(result, round_no)
                if manifest and call.name == READ:
                    manifest.setdefault("requested_restorations", []).append({
                        "status": result.error_code or str(result.status),
                        "latency_ms": round(result.latency_ms, 3), "evidence_ids": result.evidence_ids})
        if rejected:
            return outcome(RunStatus.TOOL_BUDGET, "TOOL_BUDGET", "The requested batch exceeds the remaining budget.")
        if any(r.error_code == "PIT_EVIDENCE_BLOCKED" for r in last_batch):
            return outcome(RunStatus.TOOL_ERROR, "PIT_EVIDENCE_BLOCKED", "The runtime blocked out-of-time evidence.")
        if all(r.status == ToolStatus.FAILED for r in last_batch):
            return outcome(RunStatus.TOOL_ERROR, "TOOL_EXECUTION_FAILED", "All tools in the batch failed permanently.")
    return outcome(RunStatus.MODEL_ROUND_LIMIT, "MODEL_ROUND_LIMIT", "The model exhausted its rounds without a final answer.")
