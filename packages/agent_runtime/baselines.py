"""Baselines B0-B2 for the evaluation platform (B3/B4 are graph configurations).

B0 Vanilla LLM: question only, no tools. Offline it can only decline.
B1 Naive RAG: fixed-size chunks, no PIT/metadata filter, numbers read from text.
B2 Single ReAct agent: one agent, shared context, fixed tool budget, no verifier.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from data_platform.schema import MetricRecord, StatementScope
from rag_engine.index import get_retriever

from . import tools
from .agents import faults, planner, report as report_mod
from .agents.collectors import answer_asks, answer_factor_asks
from .context import RunContext, drop_context, fmt
from .graph import finalize, prepare
from .llm import LLMResult, call_json, estimate_tokens
from .state import ArchConfig, ResearchRequest

if TYPE_CHECKING:
    from .domain_skills import SkillSession

OFF = dict(replanning=False, debate=False, risk_agent=False, tier1_verifier=False, tier2_verifier=False)


def _wrap(fn):
    def run(request: ResearchRequest, db_url=None, llm=None, listener=None, persist=True):
        name = fn.__name__.split("_")[0].upper()
        ctx = prepare(request, ArchConfig(name=name, **OFF), db_url, llm, listener)
        started, t0 = datetime.now(), time.perf_counter()
        try:
            debate = fn(ctx)
            faults.inject(ctx)
            with ctx.tracer.node("report"):
                rep = report_mod.build_report(ctx, debate, {}, name)
            rep = finalize(ctx, rep, started, (time.perf_counter() - t0) * 1000, persist)
            rep["architecture"] = name
            return rep
        finally:
            drop_context(ctx.run_id)
    return run


@_wrap
def b0_vanilla(ctx: RunContext) -> dict:
    with ctx.tracer.node("vanilla_llm"):
        sys_p = "你是金融分析师。回答用户的投研问题。输出JSON {\"answer\":\"...\",\"numbers\":{\"指标\":数值}}"
        data = call_json(ctx.llm, ctx.tracer, "vanilla", sys_p,
                         f"股票{ctx.ticker}，研究时点{ctx.as_of}。问题：{ctx.request.question}", "strong")
        asks = planner.rule_asks(ctx.request.question, None)
        if data is None:
            ctx.open_questions.append({"topic": "全部问题", "reason": "无外部数据且模型离线，无法作答"})
        else:
            # whatever the model says is recorded as an unverified inference with no evidence
            ctx.add_claim("answer", "model_inference", str(data.get("answer", ""))[:800], [], "vanilla")
            for a in asks:
                ctx.answers[a.ask_id] = {"ask": a.model_dump(), "metric_id": None, "value": None, "status": "LLM_ONLY"}
    return {}


NUM_NEAR = re.compile(r"\|\s*([^|]+?)\s*\|\s*([-\d,]+\.\d+)\s*\|")
METRIC_CN = {"operating_revenue": "营业收入", "net_profit": "归属于母公司股东的净利润", "operating_cost": "营业成本",
             "operating_cash_flow": "经营活动产生的现金流量净额", "accounts_receivable": "应收账款", "inventory": "存货"}


def _b1_llm_answer(ctx: RunContext, asks, evs) -> bool:
    """Classic Naive RAG: paste the five raw chunks into one prompt and let the model read the numbers and do the
    arithmetic itself. No calculator, no unit anchors, no as_of filter, no refusal logic of its own."""
    from data_platform.catalog import cn_name

    wanted = [{"ask_id": a.ask_id, "metric": a.metric, "name": cn_name(a.metric.split(":")[-1]), "period": a.period}
              for a in asks if a.kind == "metric" and a.metric]
    sys_p = ("你是金融分析师。只根据给出的检索片段回答问题。若片段里找不到答案，can_answer 填 false。"
             '输出JSON {"can_answer":true,"answer":"一两句话","values":{"<ask_id>":数值}}。'
             "values 的数值：金额用“元”，比率/增速用小数（如 0.123 表示 12.3%），倍数用倍。需要计算时自己计算。")
    user = json.dumps({"question": ctx.request.question, "as_of": ctx.as_of.isoformat(), "wanted": wanted,
                       "chunks": [e.excerpt[:1500] for e in evs]}, ensure_ascii=False)
    d = call_json(ctx.llm, ctx.tracer, "naive", sys_p, user, "strong", validate=lambda d: isinstance(d.get("values", {}), dict))
    if not d:
        return False
    if d.get("can_answer") is False:
        ctx.open_questions.append({"topic": ctx.request.question[:60], "reason": "模型在检索片段中找不到答案"})
        return True
    for a in asks:
        raw = (d.get("values") or {}).get(a.ask_id)
        if a.kind != "metric" or not a.metric or not isinstance(raw, (int, float)):
            continue
        unit = ("ratio" if a.metric.endswith(("_yoy", "_qoq", "margin", "ocf_to_net_profit")) or a.metric == "gross_margin"
                else "x" if a.metric in ("pe_ttm", "pb_lf", "ev_ebitda") else "CNY")
        rec = MetricRecord(metric_id=f"m_naive_{a.ask_id}", ticker=ctx.ticker, metric=a.metric, value=float(raw), unit=unit,
                           period=a.period or "?", statement_scope=StatementScope.CONSOLIDATED, formula="read by the model from chunks",
                           input_ids=[evs[0].source_ref] if evs else [], available_at=evs[0].available_at if evs else ctx.as_of,
                           as_of=ctx.as_of)
        ctx.calc.store[rec.metric_id] = rec
        ctx.answers[a.ask_id] = {"ask": a.model_dump(), "metric_id": rec.metric_id, "value": rec.value, "status": "OK",
                                 "unit": unit, "display": fmt(rec)}
        if evs:
            ctx.add_claim("answer", "disclosed_fact", f"{cn_name(a.metric.split(':')[-1])}约为{fmt(rec)}", [evs[0]], "naive")
    if d.get("answer") and evs:
        ctx.add_claim("financials", "disclosed_fact", str(d["answer"])[:200], [evs[0]], "naive")
    return True


@_wrap
def b1_naive(ctx: RunContext) -> dict:
    with ctx.tracer.node("naive_rag") as span:
        retr = get_retriever(ctx.db_url, naive=True)
        # PRD v1.2 1.3: standard Top-5 dense retrieval over fixed-length chunks. The company is known from the request, so
        # the search is limited to it; there is NO as_of / scope / section filter, no table anchors and no calculator.
        hits = retr.search(ctx.request.question, ticker=ctx.ticker, as_of=None, mode="dense", top_k=5,
                           rerank=False, return_parents=False)
        ctx.tracer.tool("retrieve", {"query": ctx.request.question, "filters": f"ticker={ctx.ticker} only"},
                        result=f"{len(hits)} chunks")
        evs = [ctx.evidence_from_hit(h, "naive") for h in hits]
        ctx.tracer.llm("naive", LLMResult(None, estimate_tokens("".join(e.excerpt for e in evs)), 0, 0, "context"), "strong")
        asks = planner.rule_asks(ctx.request.question, None)
        if ctx.llm.online and _b1_llm_answer(ctx, asks, evs):
            span["summary"] = f"{len(hits)} chunks -> one LLM call reading raw text, {len(ctx.answers)} answers"
            return {}
        for a in asks:
            if a.kind == "unanswerable":
                continue  # naive pipelines do not know when to refuse
            if a.kind != "metric" or a.metric not in METRIC_CN:
                continue
            for e in evs:
                for name, num in NUM_NEAR.findall(e.excerpt):
                    if METRIC_CN[a.metric] in name or name in METRIC_CN[a.metric]:
                        v = float(num.replace(",", ""))  # unit unknown in a header-less chunk: read as 元
                        rec = MetricRecord(metric_id=f"m_naive_{a.ask_id}", ticker=ctx.ticker, metric=a.metric, value=v,
                                           unit="CNY", period=a.period or "?", statement_scope=StatementScope.CONSOLIDATED,
                                           formula="regex from chunk", input_ids=[e.source_ref], available_at=e.available_at,
                                           as_of=ctx.as_of)
                        ctx.calc.store[rec.metric_id] = rec
                        ctx.answers[a.ask_id] = {"ask": a.model_dump(), "metric_id": rec.metric_id, "value": v,
                                                 "status": "OK", "unit": "CNY", "display": fmt(rec)}
                        ctx.add_claim("answer", "disclosed_fact", f"{name}为{num}", [e], "naive")
                        break
                if a.ask_id in ctx.answers:
                    break
        for e in evs[:3]:
            ctx.add_claim("financials", "disclosed_fact", e.excerpt[:120].replace("\n", " "), [e], "naive")
        span["summary"] = f"{len(hits)} chunks, {len(ctx.answers)} answers"
    return {}


@_wrap
def b2_react(ctx: RunContext) -> dict:
    """One agent, one shared scratchpad, budget of 6 tool calls."""
    from .agents import collectors

    budget = 6
    with ctx.tracer.node("react_agent") as span:
        ctx.plan = planner.plan(ctx)
        if ctx.llm.online and not ctx.factor_only:
            from .react_agent import react

            from data_platform.serving import period_label

            latest = ctx.svc.latest_period(ctx.ticker)
            if react(ctx, planner.rule_asks(ctx.request.question, period_label(latest) if latest else None)):
                span["summary"] = f"online ReAct loop, {len(ctx.claims)} claims, {len(ctx.answers)} answers"
                return {}
        steps = [("statements", lambda: collectors.f_fetch({"run_id": ctx.run_id, "task": {"agent": "react"}})),
                 ("metrics", lambda: collectors.f_compute({"run_id": ctx.run_id, "task": {"agent": "react"}})),
                 ("asks", lambda: {"claim_ids": answer_asks(ctx, ctx.plan.asks, "fundamental", ())
                                   + answer_factor_asks(ctx, ctx.plan.asks, "react")}),   # B2 holds every tool
                 ("market", lambda: collectors.m_valuation({"run_id": ctx.run_id, "task": {"agent": "react"}})),
                 ("anomalies", lambda: collectors.f_anomalies({"run_id": ctx.run_id, "task": {"agent": "react"}})),
                 ("events", lambda: collectors.n_events({"run_id": ctx.run_id, "task": {"agent": "react"}}))]
        done = []
        for name, step in steps:
            used = len(span["tool_calls"])
            if used >= budget * 2:  # each step issues ~2 tool calls; stop when the budget is spent
                break
            step()
            done.append(name)
            # shared scratchpad: every observation goes back into the next prompt
            ctx.tracer.llm("react", LLMResult(None, estimate_tokens("\n".join(ctx.raw_outputs)), 80, 0, "context"), "strong")
        span["summary"] = f"steps={done}"
    return {}


def b2_native(request: ResearchRequest, db_url=None, llm=None, listener=None, persist=True, run_id=None, *,
              skill_session: SkillSession | None = None) -> dict:
    from .native_runtime import run_native
    from .tool_registry import financial_registry

    name = "B2-Native"
    started, t0 = datetime.now(), time.perf_counter()
    ctx = prepare(request, ArchConfig(name=name, **OFF), db_url, llm, listener, run_id)
    try:
        with ctx.tracer.node("react_native") as span:
            registry = financial_registry([skill_session.tool()]) if skill_session and skill_session.mode == "C" else None
            render = skill_session.render if skill_session and skill_session.mode != "A" else None
            outcome, results = run_native(ctx, registry=registry, render_system=render)
            summary = {**asdict(outcome), "has_final_output": outcome.has_final_output}
            span["summary"] = f"{outcome.status}: {outcome.model_rounds} model rounds, {outcome.tool_calls} admitted calls"
            if not outcome.has_final_output:
                span["status"] = "error"
        if outcome.has_final_output:
            faults.inject(ctx)  # preserve the existing evaluator's explicit post-runtime fault injection
        with ctx.tracer.node("report"):
            rep = report_mod.build_report(ctx, {}, {}, name, summarize=False)
        rep["run_outcome"] = summary
        rep["tool_artifacts"] = {r.tool_call_id: r.artifact for r in results if r.artifact}
        if skill_session is not None:
            rep["skill_trace"] = skill_session.summary(ctx.tracer.as_dicts())
        return finalize(ctx, rep, started, (time.perf_counter() - t0) * 1000, persist)
    finally:
        drop_context(ctx.run_id)


BASELINES = {"B0": b0_vanilla, "B1": b1_naive, "B2": b2_react, "B2-Native": b2_native}
