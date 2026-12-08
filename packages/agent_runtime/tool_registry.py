"""Schemas, dispatch and results for the native B2 tool boundary."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from functools import partial
from typing import Callable, Iterable, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from data_platform.serving import PITViolation, label_to_end, period_label

from . import tools
from .context import RunContext
from .llm import NativeToolCall
from .react_agent import OBS_CHARS, run_tool
from .state import EvidenceCard


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class PeriodArgs(ToolArgs):
    period: str | None = Field(default=None, pattern=r"^[0-9]{4}Q[1-4]$",
                               description="报告期，形如 2025Q3。省略时使用研究时点前最近已披露报告期。")

    @field_validator("period")
    @classmethod
    def valid_year(cls, period: str | None) -> str | None:
        if period is not None:
            label_to_end(period)
        return period


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=80, description="具备业务含义的检索词，最多 80 字。")
    section: Literal["NOTES", "MDA", "ANNOUNCEMENT"] | None = Field(
        default=None, description="附注、管理层讨论与分析、公告。省略时检索全部章节。")


class ToolStatus(StrEnum):
    SUCCESS = "success"
    NO_DATA = "no_data"
    INVALID = "invalid_arguments"
    TRANSIENT = "transient_error"
    FAILED = "permanent_error"
    SKIPPED = "skipped"


@dataclass
class ToolOutput:
    text: str
    evidence: list[EvidenceCard] = field(default_factory=list)
    raw: dict[str, list[dict]] = field(default_factory=dict)
    no_data_code: str | None = None
    append_evidence_labels: bool = True


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: type[ToolArgs]
    handler: Callable[[RunContext, ToolArgs], ToolOutput]
    retryable_exceptions: tuple[type[Exception], ...] = ()
    public_arguments: frozenset[str] | None = None

    def specification(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                "parameters": self.parameters.model_json_schema()}}


@dataclass
class ToolResult:
    tool_call_id: str
    tool_name: str
    status: ToolStatus
    model_visible_content: str = ""
    evidence_ids: list[str] = field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    latency_ms: float = 0
    arguments_fingerprint: str = ""
    artifact: dict = field(default_factory=dict, repr=False)
    handler_invoked: bool = False
    original_content: str | None = field(default=None, repr=False)

    def message(self) -> dict:
        payload = {"tool_name": self.tool_name, "status": self.status, "content": self.model_visible_content,
                   "evidence_ids": self.evidence_ids, "error_code": self.error_code,
                   "error_message": self.error_message, "retryable": self.retryable}
        return {"role": "tool", "tool_call_id": self.tool_call_id,
                "content": json.dumps(payload, ensure_ascii=False)}

    def fingerprint(self) -> str:
        sources = [{k: v for k, v in card.items() if k != "evidence_id"}
                   for card in self.artifact.get("evidence", {}).values()]
        raw = self.artifact.get("raw")
        # The legacy context can assign a new EvidenceCard ID to the same disclosed fact.
        return fingerprint([self.status, self.error_code, self.error_message, self.retryable, sources, raw,
                            self.model_visible_content if not (sources or raw) else None])


def fingerprint(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class InvalidToolCall(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _json_object(entries: list[tuple[str, object]]) -> dict:
    value = dict(entries)
    if len(value) != len(entries):
        raise ValueError("duplicate JSON property")
    return value


def _invalid_constant(_: str) -> None:
    raise ValueError("non-JSON number")


class ToolRegistry:
    def __init__(self, definitions: list[ToolDefinition]):
        self._definitions = {definition.name: definition for definition in definitions}
        if len(self._definitions) != len(definitions):
            raise ValueError("Tool names must be unique.")

    def extend(self, definition: ToolDefinition) -> ToolRegistry:
        return ToolRegistry([*self._definitions.values(), definition])

    def specifications(self) -> list[dict]:
        return [definition.specification() for definition in self._definitions.values()]

    def trace_arguments(self, call: NativeToolCall) -> str:
        definition = self._definitions.get(call.name)
        return "[redacted]" if definition and definition.public_arguments is not None else call.arguments

    def validate(self, call: NativeToolCall) -> tuple[ToolDefinition, ToolArgs]:
        definition = self._definitions.get(call.name)
        if definition is None:
            raise InvalidToolCall("UNKNOWN_TOOL", "Choose a registered tool from the supplied list.")
        try:
            payload = json.loads(call.arguments, object_pairs_hook=_json_object, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            raise InvalidToolCall("INVALID_JSON", "Send one valid JSON object as arguments.") from None
        if not isinstance(payload, dict):
            raise InvalidToolCall("INVALID_ARGUMENTS", "Tool arguments must be a JSON object.")
        try:
            validated = definition.parameters.model_validate(payload)
        except ValidationError as exc:
            if definition.public_arguments is not None:
                raise InvalidToolCall("INVALID_ARGUMENTS", "Check the tool argument schema.") from None
            fields = [f"{'.'.join(map(str, error['loc']))[:60]} ({error['type']})"
                      for error in exc.errors(include_input=False, include_context=False, include_url=False)[:8]]
            raise InvalidToolCall("INVALID_ARGUMENTS", "Check the tool schema: " + ", ".join(fields)) from None
        return definition, validated

    def execute(self, ctx: RunContext, call: NativeToolCall) -> ToolResult:
        started = time.perf_counter()
        signature = fingerprint([call.name, self.trace_arguments(call)])
        invoked = False

        def result(status: ToolStatus, **fields) -> ToolResult:
            return ToolResult(call.id, call.name, status, latency_ms=(time.perf_counter() - started) * 1000,
                              arguments_fingerprint=signature, handler_invoked=invoked, **fields)

        try:
            definition, args = self.validate(call)
        except InvalidToolCall as exc:
            return result(ToolStatus.INVALID, error_code=exc.code, error_message=str(exc))
        if definition.public_arguments is None:
            signature = fingerprint([call.name, args.model_dump()])
        else:
            signature = fingerprint([call.name, args.model_dump(include=set(definition.public_arguments))])
        try:
            if isinstance(args, PeriodArgs) and args.period and label_to_end(args.period) > ctx.as_of.date():
                return result(ToolStatus.INVALID, error_code="PIT_PERIOD_AFTER_AS_OF",
                              error_message="Choose a report period ending by the trusted research time.")
            invoked = True
            output = definition.handler(ctx, args)
            if any(e.available_at > ctx.as_of for e in output.evidence):
                raise PITViolation("Tool returned evidence after the trusted research time.")
            ids = list(dict.fromkeys(e.evidence_id for e in output.evidence))
            artifact = {"raw": output.raw, "evidence": {e.evidence_id: e.model_dump(mode="json") for e in output.evidence}}
            metrics = {rec["metric_id"]: rec for rec in output.raw.get("metrics", [])}
            labels = []
            for evidence in {e.evidence_id: e for e in output.evidence}.values():
                rec = metrics.get(evidence.source_ref)
                exact = f" ({rec['metric']}: {rec['value']} {rec['unit']})" if rec and rec["value"] is not None else ""
                labels.append(f"[{evidence.evidence_id}] {evidence.summary[:140]}{exact}")
            labels_text = "\n".join(labels) if output.append_evidence_labels else ""
            text = "\n".join(part for part in (output.text[:OBS_CHARS], labels_text) if part)
            return result(ToolStatus.NO_DATA if output.no_data_code else ToolStatus.SUCCESS,
                          model_visible_content=text, evidence_ids=ids, artifact=artifact,
                          original_content=output.text, error_code=output.no_data_code)
        except InvalidToolCall as exc:
            return result(ToolStatus.INVALID, error_code=exc.code, error_message=str(exc))
        except PITViolation:
            return result(ToolStatus.FAILED, error_code="PIT_EVIDENCE_BLOCKED",
                          error_message="Tool evidence exceeded the trusted research time.")
        except Exception as exc:
            transient = isinstance(exc, definition.retryable_exceptions) or (
                isinstance(exc, httpx.HTTPStatusError) and
                (exc.response.status_code == 429 or 500 <= exc.response.status_code < 600)
            )
            return result(ToolStatus.TRANSIENT if transient else ToolStatus.FAILED,
                          error_code="UPSTREAM_TEMPORARY" if transient else "TOOL_EXECUTION_FAILED",
                          error_message=f"{type(exc).__name__}: " + (
                              "Upstream tool is temporarily unavailable." if transient else "Tool could not execute."),
                          retryable=transient)


def _financial_tool(name: str, ctx: RunContext, args: ToolArgs) -> ToolOutput:
    raw: dict[str, list[dict]] = {}
    params = args.model_dump(exclude_none=True)
    if isinstance(args, PeriodArgs):
        visible = ctx.svc.visible_periods(ctx.ticker)
        period = label_to_end(args.period) if args.period else (visible[-1] if visible else None)
        if period is None or period not in visible:
            return ToolOutput("研究时点前无该报告期的可用披露。", no_data_code="NO_DISCLOSURE_AS_OF")
        params["period"] = period_label(period)

    def capture(kind: str, rows: list) -> None:
        retained = raw.setdefault(kind, [])
        for row in rows:
            if kind == "hits":
                dated = [row.chunk] + ([row.parent] if row.parent else [])
                item = asdict(row)
            elif kind == "announcements":
                dated = [row]
                item = {key: getattr(row, key) for key in (
                    "document_id", "ticker", "title", "doc_type", "period_end", "published_at",
                    "available_at", "content_hash", "path", "version")}
            else:
                dated = [row] if kind == "metrics" else []
                item = row.model_dump(mode="json")
            if any(source.available_at > ctx.as_of for source in dated):
                raise PITViolation("Source object is unavailable at the research time.")
            retained.append(item)

    text, evidence = run_tool(ctx, name, params, capture=capture)
    available = (any(row["value"] is not None for row in raw.get("metrics", [])) or
                 bool(raw.get("announcements") or raw.get("hits")) or name == "detect_anomalies")
    # Serialize dates from source metadata without shortening document bodies or metric input IDs.
    raw = json.loads(json.dumps(raw, ensure_ascii=False, default=lambda v: v.isoformat()))
    return ToolOutput(text, evidence, raw, None if available else "NO_EVIDENCE")


def financial_registry(extra: Iterable[ToolDefinition] = ()) -> ToolRegistry:
    definitions: list[tuple[str, str, type[ToolArgs]]] = [
        ("get_statements", "获取报告期的原始合并财务报表项目，例如营收、归母净利润和经营现金流。", PeriodArgs),
        ("get_ratios", "获取报告期的财务比率与增长指标，例如毛利率、ROE、同比和环比。", PeriodArgs),
        ("get_valuation", "获取研究时点的估值、市场风险指标及同行估值中位数。", ToolArgs),
        ("detect_anomalies", "检测指定报告期的财务异常。空异常列表表示本次检测未触发信号。", PeriodArgs),
        ("search_documents", "在研究时点前可见的财报和公告原文中检索相关证据片段。", SearchArgs),
        ("list_announcements", "列出截至研究时点已公开的公司公告，包含标题与日期。", ToolArgs),
    ]
    retryable = (tools.ToolError, TimeoutError, httpx.TransportError)
    return ToolRegistry([ToolDefinition(name, desc, params, partial(_financial_tool, name), retryable)
                         for name, desc, params in definitions] + list(extra))
