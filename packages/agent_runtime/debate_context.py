"""Opt-in Debate context policies. No retrieval or financial calculation here."""
from __future__ import annotations

import json
import re

from dataclasses import asdict
from .llm import (ContextLimit, LLMResult, REQUEST_LIMIT, context_limit, estimate_tokens,
                  message_estimate, parse_json)


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _words(text: str) -> set[str]:
    words = re.findall(r"[a-zA-Z0-9_]+|[\\u3400-\\u9fff]+", text.lower())
    return {gram for word in words for gram in (
        {word} if word.isascii() else {word[i:i + 2] for i in range(max(1, len(word) - 1))}
    )}


def _filter(ctx, ev, periods: set[str]) -> str | None:
    meta = ctx.evidence_scope.get(ev.evidence_id)
    if ev.available_at > ctx.as_of:
        return "future_disclosure"
    if not meta:
        return "unverified_provenance"
    if meta.get("snapshot_id") != ctx.snapshot_id:
        return "snapshot_mismatch"
    if ev.kind == "document" and not meta.get("document_visible"):
        return "document_not_visible"
    if meta.get("computation_as_of") and meta["computation_as_of"] > ctx.as_of:
        return "future_computation"
    if meta.get("ticker") not in {ctx.ticker, *ctx.tickers}:
        return "out_of_scope_security"
    if periods and meta.get("period") and meta["period"] not in periods:
        return "out_of_scope_period"
    return None


def _item(ev, meta) -> dict:
    result = {"id": ev.evidence_id, "kind": ev.kind, "summary": ev.summary,
              "security": meta.get("ticker"), "period": meta.get("period"), "unit": meta.get("unit"),
              "source": ev.source_ref, "document_id": ev.document_id, "page": ev.page,
              "available_at": ev.available_at.isoformat()}
    if ev.kind == "document":
        result["excerpt"] = ev.excerpt[:300]
    return result


def _scoped(ctx, payload, requested_counter):
    periods = set(re.findall(r"(?<![0-9])[12][0-9]{3}Q[1-4](?![0-9])", ctx.request.question.upper()))
    plan = ctx.plan
    subtopics = " ".join([t.objective for t in plan.subtasks] +
                         [h.hypothesis_statement for h in plan.hypotheses]) if plan else ""
    payload = {key: value for key, value in payload.items() if key != "earlier_theses"}
    linked, targets = set(), []
    for key, value in list(payload.items()):
        if not isinstance(value, list) or key in ("evidence", "new_counter_evidence"):
            continue
        # Rebuild claim views before they can pass evidence text outside the catalog gate.
        views = []
        for row in value:
            claim = ctx.claims.get(row.get("claim_id")) if isinstance(row, dict) else None
            if not claim:
                continue
            linked.update(claim.evidence_ids)
            if claim.evidence_ids and all(
                    eid in ctx.evidence and not _filter(ctx, ctx.evidence[eid], periods)
                    for eid in claim.evidence_ids):
                views.append(row)
                targets.append(claim.text)
        payload[key] = views
    focus = _words(" ".join([ctx.request.question, subtopics, *targets]))
    asked = {(a.metric.split(":")[-1], a.period) for a in plan.asks
             if a.kind == "metric" and a.metric} if plan else set()
    candidates, required, filtered = [], linked | requested_counter, {}
    wanted_found = set()
    eligible = []
    known = set(ctx.evidence)
    filtered.update({eid: "missing_source" for eid in required - known})
    for eid, ev in ctx.evidence.items():
        reason = _filter(ctx, ev, periods)
        if reason:
            filtered[eid] = reason
            continue
        meta = ctx.evidence_scope[eid]
        hits = {(metric, period) for metric, period in asked
                if metric == meta.get("metric") and (period is None or period == meta.get("period"))
                and meta.get("ticker") == ctx.ticker and meta.get("value") is not None}
        wanted_found.update(hits)
        if hits:
            required.add(eid)
        item = _item(ev, meta)
        # A run-specific signal, not a semantic contradiction classifier.
        counter = (eid in requested_counter or (ev.produced_by == "bear") or
                   meta.get("section_type") == "RISK_FACTORS")
        identity = (ev.kind, ev.source_ref, ev.excerpt if ev.kind == "document" else "")
        score = len(focus & _words(" ".join([ev.summary, ev.excerpt[:300], meta.get("metric") or ""])))
        eligible.append((eid, item, identity, counter, score))
    # Reserve at least one appropriate risk signal when candidates exist, even on the bull call.
    counters = sorted((r for r in eligible if r[3]), key=lambda r: (-r[4], r[0]))
    if counters:
        required.add(counters[0][0])
    order = sorted(eligible, key=lambda r: (r[0] not in required,
                   r[0] not in requested_counter, not r[3], -r[4], r[0]))
    seen = set()
    for eid, item, identity, counter, score in order:
        if score == 0 and eid not in required:
            filtered[eid] = "no_task_overlap"
        elif identity in seen and eid not in required:
            filtered[eid] = "duplicate_source"
        else:
            seen.add(identity)
            candidates.append(item)
    missing_metrics = sorted(f"{metric}:{period or '*'}" for metric, period in asked - wanted_found)
    return payload, candidates, required, filtered, missing_metrics


def debate_json(ctx, node, stage, system, payload, validate, *, catalog=False, counter_ids=()):
    request = ctx.request
    policy = request.debate_context_policy
    limit = None
    tier = "strong"
    if policy != "A":
        model = getattr(ctx.llm, "models", {}).get(tier, "")
        configured = context_limit(model, tier)
        requested = ContextLimit(request.debate_context_capacity, request.debate_output_reserve,
                                 request.debate_safety_margin)
        limit = ContextLimit(min(configured.capacity, requested.capacity),
                             max(configured.output_reserve, requested.output_reserve),
                             max(configured.safety_margin, requested.safety_margin)) if configured else requested
    counter_ids = set(counter_ids)
    payload = dict(payload)
    legacy = payload.get("evidence", [])
    legacy_counter = payload.get("new_counter_evidence", [])
    required, filtered, missing_metrics = set(counter_ids), {}, []
    if policy == "C":
        payload, selected, required, filtered, missing_metrics = _scoped(ctx, payload, counter_ids)
        # Non-catalog calls see only validated claim views, not a new evidence catalog.
        groups = {"evidence": selected} if catalog else {}
        if not catalog:
            linked = {eid for value in payload.values() if isinstance(value, list)
                      for row in value if isinstance(row, dict) for eid in row.get("evidence_ids", [])}
            required &= linked | set(filtered)
            filtered = {eid: reason for eid, reason in filtered.items() if eid in required}
            missing_metrics = []
            selected = []
        elif "new_counter_evidence" in payload:
            # Keep the output shape but do not send the same excerpt twice.
            payload["new_counter_evidence"] = []
    else:
        groups = {key: payload[key] for key in ("new_counter_evidence", "evidence") if key in payload}
        selected = legacy_counter + legacy
        if catalog:
            required |= {eid for value in payload.values() if isinstance(value, list)
                         for row in value if isinstance(row, dict) for eid in row.get("evidence_ids", [])}
    loaded: set = set()
    original = _dump(payload)
    if limit is not None and (policy == "C" or message_estimate(system, original) > limit.input_limit):
        for key in groups:
            payload[key] = []
        for key, entries in groups.items():
            for item in entries:
                eid = item["id"]
                dest = "new_counter_evidence" if policy == "C" and eid in counter_ids and "new_counter_evidence" in payload else key
                payload[dest].append(item)
                if message_estimate(system, _dump(payload)) > limit.input_limit:
                    payload[dest].pop()
                    filtered[eid] = "input_budget"
                else:
                    loaded.add(eid)
    else:
        loaded.update(item["id"] for item in selected)
    user = _dump(payload)
    claim_evidence = {eid for key, value in payload.items() if key not in groups and isinstance(value, list)
                      for row in value if isinstance(row, dict) for eid in row.get("evidence_ids", [])}
    estimate = message_estimate(system, user)
    blocked = limit is not None and estimate > limit.input_limit
    if blocked:
        filtered.update({eid: "call_blocked_budget" for eid in loaded})
        loaded.clear()
    filtered = {eid: reason for eid, reason in filtered.items() if eid not in loaded}
    if catalog:
        for eid in set(ctx.evidence) - loaded - set(filtered):
            filtered[eid] = "legacy_catalog_limit" if policy != "C" else "not_selected"
    missing = sorted(required - loaded) if catalog else sorted(set(filtered) & required)
    manifest = {"run_id": ctx.run_id, "node": node, "stage": stage,
                "policy_version": f"debate-{policy}-v1", "snapshot_id": ctx.snapshot_id,
                "candidate_evidence_ids": sorted(ctx.evidence) if catalog else sorted(required),
                "required_evidence_ids": sorted(required), "targeted_counter_evidence_ids": sorted(counter_ids),
                "loaded_evidence_ids": sorted(loaded), "claim_reference_evidence_ids": sorted(claim_evidence) if not blocked else [],
                "filtered": filtered,
                "missing_required_evidence_ids": missing, "missing_required_metrics": missing_metrics,
                "budget_triggered": blocked or any(r == "input_budget" for r in filtered.values()),
                "budget": asdict(limit) if limit else None, "estimated_input_tokens": estimate,
                "module_token_estimates": {"system": estimate_tokens(system),
                                            **{k: estimate_tokens(_dump(v)) for k, v in payload.items()}},
                "estimator": "heuristic-cjk-char-v1"}
    if blocked:
        result = LLMResult(None, 0, 0, 0, "debate-budget", estimated_input_tokens=estimate, budget_blocked=True)
    else:
        token = REQUEST_LIMIT.set(False if policy == "A" else limit)
        try:
            result = ctx.llm.chat(system, user, tier=tier, json_mode=True)
        finally:
            REQUEST_LIMIT.reset(token)
    if result.budget_blocked:
        manifest["budget_triggered"] = True
        manifest["loaded_evidence_ids"] = []
        manifest["claim_reference_evidence_ids"] = []
        manifest["filtered"].update({eid: "gateway_budget_blocked" for eid in loaded})
        manifest["missing_required_evidence_ids"] = sorted(required)
    manifest["provider_usage"] = result.provider_usage or None
    manifest["api_attempts"] = result.api_attempts
    ctx.tracer.llm(node, result, tier, details={"context_manifest": manifest})
    data = parse_json(result.text)
    if data is None or not validate(data):
        return None
    return data, loaded
