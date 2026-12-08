"""Run-local projection of native tool results; never alter the canonical transcript."""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from pydantic import Field

from data_platform.serving import label_to_end

from .llm import ContextLimit, context_limit, estimate_tokens, native_request_body
from .tool_registry import InvalidToolCall, ToolArgs, ToolDefinition, ToolOutput, ToolResult, ToolStatus


READ = "read_observation"
PREVIEW_CHARS = 240
LARGE_CHARS = 1750
FINANCIAL_TOOLS = {"get_statements", "get_ratios", "get_valuation", "detect_anomalies",
                   "search_documents", "list_announcements"}


class ReadObservationArgs(ToolArgs):
    observation_id: str = Field(pattern=r"^obs_[a-f0-9]{32}$")
    evidence_id: str | None = Field(default=None, max_length=64)
    offset: int = Field(default=0, ge=0)
    limit_chars: int = Field(default=500, ge=80, le=800)


@dataclass(frozen=True)
class Observation:
    ident: str
    result: ToolResult
    snapshot: str
    round_no: int
    retainable: bool


class ObservationContext:
    def __init__(self, ctx):
        self.ctx = ctx
        self.mode = ctx.request.native_context_policy
        self.run_id = ctx.run_id
        self.snapshot = ctx.snapshot_id
        self.policy = f"native-{self.mode}-v1"
        self.by_call: dict[str, Observation] = {}
        self.by_id: dict[str, Observation] = {}
        self.read_events: list[dict] = []
        self.ever_visible: set[str] = set()
        self.used_calls: set[str] = set()
        self.model = getattr(ctx.llm, "models", {}).get("strong", type(ctx.llm).__name__)
        configured = context_limit(self.model, "strong")
        requested = ContextLimit(ctx.request.native_context_capacity, ctx.request.native_output_reserve,
                                 ctx.request.native_safety_margin)
        self.limit = ContextLimit(min(configured.capacity, requested.capacity),
                                  max(configured.output_reserve, requested.output_reserve),
                                  max(configured.safety_margin, requested.safety_margin)) if configured else requested

    def store(self, result: ToolResult, round_no: int) -> None:
        entry = Observation("obs_" + uuid.uuid4().hex, result, self.ctx.svc.snapshot_id, round_no,
                            result.status == ToolStatus.SUCCESS and result.original_content is not None
                            and result.tool_name in FINANCIAL_TOOLS)
        self.by_call[result.tool_call_id] = entry
        self.by_id[entry.ident] = entry

    @staticmethod
    def _hits(raw):
        for hit in raw.get("hits", []):
            for key in ("chunk", "parent"):
                if hit.get(key):
                    yield hit[key]

    def _scope(self, row, *, permit_peer: bool = False) -> None:
        ctx = self.ctx
        allowed = {ctx.ticker, *ctx.tickers} if permit_peer else {ctx.ticker}
        try:
            if row["ticker"] not in allowed or datetime.fromisoformat(row["available_at"]) > ctx.as_of:
                raise ValueError
            if row.get("as_of") and datetime.fromisoformat(row["as_of"]) > ctx.as_of:
                raise ValueError
            period = row.get("period")
            if period and re.fullmatch(r"[0-9]{4}Q[1-4]", period) and label_to_end(period) > ctx.as_of.date():
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise InvalidToolCall("OBSERVATION_SCOPE_DENIED",
                                  "Source does not match the permitted security, period or research time.") from None

    def _identities(self, obs: Observation):
        raw = obs.result.artifact.get("raw", {})
        rows = {row["metric_id"]: ("metric", row) for row in raw.get("metrics", [])}
        rows.update({row["chunk_id"]: ("document", row) for row in self._hits(raw)})
        return raw, rows

    def _observation(self, ctx, oid):
        if (ctx is not self.ctx or ctx.run_id != self.run_id or ctx.snapshot_id != self.snapshot
                or ctx.svc.snapshot_id != self.snapshot or ctx.svc.as_of != ctx.as_of):
            raise InvalidToolCall("OBSERVATION_SCOPE_DENIED", "Run or snapshot does not match.")
        obs = self.by_id.get(oid)
        if obs is None or obs.result.tool_call_id not in self.used_calls:
            raise InvalidToolCall("OBSERVATION_NOT_FOUND", "No such observation was issued to this run.")
        if obs.snapshot != self.snapshot:
            raise InvalidToolCall("OBSERVATION_SCOPE_DENIED", "Observation belongs to a different snapshot.")
        if not obs.retainable:
            raise InvalidToolCall("OBSERVATION_UNRECOVERABLE", "No recoverable financial source was captured.")
        return obs

    def _validate_doc(self, row, documents):
        self._scope(row, permit_peer=True)
        key = (row["ticker"], row["document_id"])
        if key not in documents or documents[key].available_at > self.ctx.as_of:
            raise InvalidToolCall("OBSERVATION_SCOPE_DENIED", "Document is not visible for this run.")

    def _read(self, ctx, args: ReadObservationArgs) -> ToolOutput:
        started = time.perf_counter()
        event = {"observation_id": args.observation_id, "evidence_id": args.evidence_id, "offset": args.offset}
        try:
            obs = self._observation(ctx, args.observation_id)
            raw, records = self._identities(obs)
            eid = args.evidence_id
            ev = None
            selected = None
            if eid:
                if eid not in obs.result.evidence_ids or eid not in ctx.evidence:
                    raise InvalidToolCall("OBSERVATION_EVIDENCE_NOT_FOUND", "Evidence does not belong to this observation.")
                ev = ctx.evidence[eid]
                meta = ctx.evidence_scope.get(eid)
                if not meta or meta.get("snapshot_id") != self.snapshot or ev.available_at > ctx.as_of:
                    raise InvalidToolCall("OBSERVATION_SCOPE_DENIED", "Evidence provenance is outside this run.")
                selected = records.get(ev.source_ref)
                if not selected or selected[1].get("ticker") != meta.get("ticker"):
                    raise InvalidToolCall("OBSERVATION_UNRECOVERABLE", "Original source object is not recoverable.")
            sources = [selected] if selected else list(records.values()) + [
                ("document", x) for x in raw.get("announcements", [])]
            if not sources:
                raise InvalidToolCall("OBSERVATION_UNRECOVERABLE", "No verifiable source object was captured.")
            doc_tickers = {row.get("ticker") for kind, row in sources if kind == "document"}
            if not doc_tickers.issubset({ctx.ticker, *ctx.tickers}):
                raise InvalidToolCall("OBSERVATION_SCOPE_DENIED", "Document security is outside the run.")
            documents = {(d.ticker, d.document_id): d for ticker in doc_tickers for d in ctx.svc.documents(ticker)}
            for kind, row in sources:
                if kind == "document":
                    self._validate_doc(row, documents)
                else:
                    self._scope(row, permit_peer=True)

            if selected and selected[0] == "metric":
                row = selected[1]
                if args.offset:
                    raise InvalidToolCall("OBSERVATION_RANGE_INVALID", "Metric records are read as one complete item.")
                # Never split a numeric value from its unit, security, period or source.
                view = {k: row.get(k) for k in ("metric_id", "metric", "ticker", "period", "value", "unit",
                                                 "status", "statement_scope", "available_at")}
                answer = {"observation_id": obs.ident, "evidence_id": eid, "metric_record": view, "next_offset": None}
            else:
                text = selected[1].get("text") if selected else obs.result.original_content
                if not text:
                    raise InvalidToolCall("OBSERVATION_UNRECOVERABLE", "Original text was not recorded.")
                if args.offset >= len(text):
                    raise InvalidToolCall("OBSERVATION_RANGE_INVALID", "Offset is outside the original text.")
                length = min(len(text), args.offset + args.limit_chars)
                source = {}
                if selected:
                    row = selected[1]
                    doc = documents[(row["ticker"], row["document_id"])]
                    source = {k: row.get(k) for k in ("ticker", "document_id", "chunk_id", "unit", "available_at")}
                    source["period_end"] = doc.period_end.isoformat() if doc.period_end else None
                answer = {"observation_id": obs.ident, "evidence_id": eid, "source": source, "offset": args.offset,
                          "next_offset": length if length < len(text) else None, "text": text[args.offset:length]}
            content = json.dumps(answer, ensure_ascii=False, separators=(",", ":"))
            # JSON escaping is variable; refuse instead of silently truncating the recovery envelope.
            if len(content) > 1350:
                raise InvalidToolCall("OBSERVATION_PAGE_TOO_LARGE", "Repeat with a smaller limit_chars.")
            event["status"] = "success"
            event["chars"] = len(content)
            # A read does not create new EvidenceCards. It returns the selected already collected card.
            return ToolOutput(content, [ev] if ev else [], append_evidence_labels=False)
        except InvalidToolCall as exc:
            event["status"] = exc.code
            raise
        except (KeyError, TypeError, ValueError):
            event["status"] = "OBSERVATION_UNRECOVERABLE"
            raise InvalidToolCall(event["status"], "Captured provenance could not be decoded.") from None
        finally:
            event["latency_ms"] = round((time.perf_counter() - started) * 1000, 3)
            self.read_events.append(event)

    def definition(self) -> ToolDefinition:
        return ToolDefinition(READ, "Read one bounded page or exact evidence record from this run. "
                              "Use the observation_id in a receipt; supply evidence_id for an exact financial "
                              "record or document, or offset for the original tool output. Not a path.",
                              ReadObservationArgs, self._read, public_arguments=frozenset(
                                  {"observation_id", "evidence_id", "offset", "limit_chars"}))

    def _project(self, msg, entry, reason):
        if self.mode == "B":
            data = {"tool_name": entry.result.tool_name, "status": entry.result.status,
                    "content": "[observation hidden by window]", "evidence_ids": []}
        elif reason == "scope_blocked":
            data = {"observation_id": entry.ident, "tool_name": entry.result.tool_name, "status": "blocked",
                    "description": "Captured provenance is out of scope.", "evidence_ids": [],
                    "reason": reason, "read_ref": None}
        else:
            recoverable = entry.retainable and bool(entry.result.artifact.get("raw"))
            data = {"observation_id": entry.ident, "tool_name": entry.result.tool_name, "status": entry.result.status,
                    "description": "Full tool result retained for this run." if recoverable else "Source not pageable.",
                    "evidence_ids": entry.result.evidence_ids, "reason": reason,
                    "read_ref": {"tool": READ, "observation_id": entry.ident} if recoverable else None}
            if reason == "large_result":
                data["preview"] = entry.result.model_visible_content[:PREVIEW_CHARS]
                artifact_evidence = entry.result.artifact.get("evidence", {})
                data["index"] = {eid: artifact_evidence[eid]["summary"][:55]
                                 for eid in entry.result.evidence_ids[:6] if eid in artifact_evidence}
        return {**msg, "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}

    def prepare(self, messages, specs, choice, round_no):
        start = time.perf_counter()
        def size(msgs):
            body = native_request_body(self.model, msgs, specs, choice)
            body["max_tokens"] = self.limit.output_reserve
            return estimate_tokens(json.dumps(body, ensure_ascii=False))

        canonical = list(messages)
        projected = canonical.copy()
        before = size(canonical)
        indexes = {i: self.by_call[m["tool_call_id"]] for i, m in enumerate(canonical) if m["role"] == "tool"}
        reasons: dict[int, str] = {}
        fingerprints = set()

        def mask(i, reason):
            replacement = self._project(canonical[i], indexes[i], reason)
            if len(replacement["content"]) < len(projected[i]["content"]):
                projected[i] = replacement
                reasons[i] = reason

        if self.mode == "C":
            for i, entry in indexes.items():
                if not entry.retainable:
                    continue
                try:
                    raw, records = self._identities(entry)
                    rows = [row for _, row in records.values()] + raw.get("announcements", [])
                    if entry.snapshot != self.snapshot or self.ctx.svc.snapshot_id != self.snapshot:
                        raise InvalidToolCall("OBSERVATION_SCOPE_DENIED", "Snapshot changed.")
                    for row in rows:
                        self._scope(row, permit_peer=True)
                except (InvalidToolCall, KeyError, TypeError, ValueError):
                    # Never send preview or IDs for an out-of-scope result, even if the stub is longer.
                    projected[i] = self._project(canonical[i], entry, "scope_blocked")
                    reasons[i] = "scope_blocked"
                    continue
                # Keep latest small results (including reads) intact; large financial bodies are previewed.
                if len(canonical[i]["content"]) > LARGE_CHARS:
                    mask(i, "large_result")
                if i not in reasons and rows:
                    # The normal tool response may itself contain an excerpt of a much larger source.
                    # Hide no details here; make that source pageable even before memory pressure.
                    announced = json.loads(canonical[i]["content"])
                    announced.update(observation_id=entry.ident,
                                     read_ref={"tool": READ, "observation_id": entry.ident})
                    projected[i] = {**canonical[i], "content": json.dumps(announced, ensure_ascii=False)}
            for i, entry in reversed(list(indexes.items())):
                if not entry.retainable or reasons.get(i) == "scope_blocked":
                    continue
                fp = entry.result.fingerprint()
                if fp in fingerprints and entry.round_no < round_no - 1:
                    mask(i, "duplicate")
                fingerprints.add(fp)

        current = size(projected)
        for i, entry in indexes.items():
            if current <= self.limit.input_limit:
                break
            if (i in reasons and reasons[i] != "large_result") or entry.round_no >= round_no - 1:
                continue
            if self.mode == "C" and not entry.retainable and entry.result.tool_name != READ:
                continue
            mask(i, "window" if self.mode == "B" else "budget_old")
            current = size(projected)

        blocked = current > self.limit.input_limit
        collected = {eid for entry in indexes.values() for eid in entry.result.evidence_ids}
        detailed = {eid for i, entry in indexes.items() if i not in reasons for eid in entry.result.evidence_ids}
        reference_only = {eid for i in reasons for eid in indexes[i].result.evidence_ids} - detailed
        if not blocked:
            self.used_calls.update(entry.result.tool_call_id for i, entry in indexes.items()
                                   if reasons.get(i) != "scope_blocked")
            self.ever_visible.update(detailed)
        manifest = {"run_id": self.run_id, "snapshot_id": self.snapshot, "policy": self.policy, "round": round_no,
                    "before_estimated_input_tokens": before, "after_estimated_input_tokens": current,
                    "budget_input_limit": self.limit.input_limit, "output_reserve": self.limit.output_reserve,
                    "safety_margin": self.limit.safety_margin,
                    "stop_reason": "CONTEXT_BUDGET_UNSATISFIABLE" if blocked else None,
                    "offloaded": {indexes[i].ident: why for i, why in reasons.items()}, "collected_evidence_ids": sorted(collected),
                    "visible_evidence_ids": sorted(detailed) if not blocked else [],
                    "removed_detail_evidence_ids": sorted(reference_only) if not blocked else sorted(collected),
                    "reference_only_evidence_ids": sorted({eid for i in reasons if reasons[i] != "scope_blocked"
                                                           for eid in indexes[i].result.evidence_ids} - detailed)
                    if self.mode == "C" and not blocked else [],
                    "restoration_events": list(self.read_events),
                    "compaction_latency_ms": round((time.perf_counter() - start) * 1000, 3),
                    "compaction_model_calls": 0, "summary_failure": None}
        self.read_events.clear()
        return projected, manifest
