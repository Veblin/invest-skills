#!/usr/bin/env python3
"""`--deep` 四视角 Agent 的 Python facts 提取器（v0.3.1，SOP-DEEP P0 修复）。

## 为什么存在

SOP-DEEP 的四个 agent prompt（``references/agent-prompts.md``）原先各自内联一段
``json.load`` 切片，**不区分维度行序**。2026-09-17 实测（300750）确认两类缺陷：

1. **喂错数据**：``financials`` 维度是**降序**（首行 = 最新），而 Agent A 用
   ``data[-1]``、Agent B 用 ``data[-5:]`` → 取到的是 **2022–2023 年**的财报。
   Agent B 的最新期实际落在 2023Q1，而真实最新期是 2026H1——**落后 13 期 / 3.2 年**。
   Agent C/D 用 ``data[:3]`` / ``data[:5]``，方向恰好相反。
2. **要求超出输入**：prompt 要求「近 8 期趋势」「PE 历史分位 + 中位数」「申万行业指数
   20/60 日涨跌」「近 12 月内部人方向」，而内联切片只给 3–5 行、且不含对应维度 →
   LLM 只能自行推算或凭空补全（P0 违规）。

## 定位（不是新引擎）

本模块是**确定性事实提取器**：只做「按行序取数 + 机械聚合（计数/极值/分位/差分/
比值）」，每个数字带 ``[来源: Python calc: formula]``；**不实现任何领域模型**
（DCF/稳态估值等仍归 ``valuation_calc.py``）。取不到的项**显式输出「不可得」**，
绝不留给 Agent 猜。

## 用法

    uv run python skills/invest-a-stock/scripts/agent_facts.py <collection.json> --for business
    uv run python skills/invest-a-stock/scripts/agent_facts.py <collection.json> --for financial --json

role ∈ {business, financial, industry, risk}（对应 Agent A/B/C/D）。

v0.3.3 W2：财务行先按 collection 研究截止（``fetched_at`` 等）过滤未来
``end_date``/``ann_date``（R1），同一报告期只取截止前最新版本；随后追加
``lib.research_context`` 的可比历史（年报/同报告期/单季差分/TTM）、宏观序列
窗口、覆盖缺口与待验证问题。既有 facts 标签与 CLI 参数不变；``--json`` 额外
输出 ``research_context``。
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys

from lib.research_context import (
    build_research_context,
    date_key,
    dedupe_by_date,
    diff,
    industry_quality_applicability,
    items_for_role,
    normalized_period_key,
    num,
    pct,
    percentile_rank,
    prior_year_period,
    profit_basis_for_rows,
    profit_metric_field,
    profit_value,
    questions_for_role,
    rows_asc,
    select_financial_rows,
    unwrap_collection,
)

# 聚合所需的最小期数（趋势类）。**写死为常量**，避免 prompt 与实际输出漂移。
TREND_PERIODS = 8


# ---------------------------------------------------------------------------
# Fact 容器
# ---------------------------------------------------------------------------

class Facts:
    """收集带来源标签的事实；每条都必须能追到公式或引擎字段。"""

    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, label: str, value, *, formula: str | None = None,
            field: str | None = None, unit: str = "",
            display: str | None = None, note: str | None = None,
            source_path: str | None = None,
            source_paths: list[str] | None = None,
            period: str | None = None, kind: str | None = None) -> None:
        """加一条事实。``formula`` 与 ``field`` 二选一（都缺 → ValueError）。

        ``display`` 只改人可读文本；``value`` 保持机器可读原值（列表/数字）。
        额外审计字段（source_path/source_paths/period/kind）供 JSON 消费方与
        后续 root 接线使用，不改变既有 text/source 契约。
        """
        if bool(formula) == bool(field):
            raise ValueError(f"fact 必须且只能有 formula/field 之一: {label}")
        src = f"[来源: Python calc: {formula}]" if formula else f"[来源: {field}]"
        shown = display if display is not None else (
            value if value is not None else "不可得")
        note_txt = f"（{note}）" if note else ""
        # display 已自带单位时不再重复追加 unit（context items 均走 display）。
        suffix = "" if display is not None else unit
        self.items.append({
            "id": f"F{len(self.items) + 1}",
            "label": label,
            "value": value,
            "unit": unit,
            "source": src,
            "text": (f"- **[{len(self.items) + 1}] {label}**："
                     f"{shown}{suffix}{note_txt} {src}"),
            "display": display,
            "note": note,
            "source_path": source_path,
            "source_paths": list(source_paths or []),
            "period": period,
            "kind": kind or ("derived" if formula else "direct"),
        })

    def unavailable(self, label: str, reason: str) -> None:
        """显式「不可得」——不留给 Agent 推测（LAW 5 / §2.3 事实边界）。"""
        self.items.append({
            "id": f"F{len(self.items) + 1}",
            "label": label,
            "value": None,
            "unit": "",
            "source": f"[不可得: {reason}]",
            "text": f"- **[{len(self.items) + 1}] {label}**：不可得（{reason}）",
        })

    def render(self) -> str:
        return "\n".join(it["text"] for it in self.items)


# ---------------------------------------------------------------------------
# 各 role 的 facts
# ---------------------------------------------------------------------------

def _dims(coll: dict) -> dict[str, dict]:
    return {d.get("dimension"): d for d in (coll.get("dimensions") or [])
            if isinstance(d, dict)}


def _data(coll: dict, name: str):
    d = _dims(coll).get(name) or {}
    return d.get("data")


def build_business(coll: dict) -> Facts:
    """Agent A（生意质量）：basic_info + financials 最新期（**升序后取末行**）。"""
    f = Facts()
    bi = _data(coll, "basic_info") or {}
    if isinstance(bi, dict) and bi:
        f.add("公司名称", bi.get("name") or None, field="basic_info.name")
        f.add("所属行业", bi.get("industry") or None, field="basic_info.industry")
        f.add("上市市场", bi.get("market") or None, field="basic_info.market")
        f.add("上市日期", bi.get("list_date") or None, field="basic_info.list_date")
    else:
        f.unavailable("基本信息", "collection 无 basic_info 维度数据")

    sel = select_financial_rows(coll)
    fin = [r for _, r in sel["rows"]]
    if not fin:
        f.unavailable("财务序列", "collection 无 financials 维度数据")
        return f
    latest = fin[-1]
    basis = profit_basis_for_rows(fin)
    f.add("最新报告期", date_key(latest), field="financials.end_date（升序后末行）")
    for label, key in (("ROE(%)", "roe"), ("毛利率(%)", "grossprofit_margin"),
                       ("净利率(%)", "netprofit_margin"), ("资产负债率(%)", "debt_to_assets"),
                       ("权益乘数", "equity_multiplier"), ("资产周转率", "assets_turn"),
                       ("营收", "revenue"), ("净利润", "net_profit"),
                       ("经营现金流", "n_cashflow_act"), ("资本开支", "cap_ex")):
        actual = profit_metric_field(key, basis)
        value = profit_value(latest, basis) if key == "net_profit" else num(latest.get(key))
        field = f"financials.{actual}（报告期 {date_key(latest)}"
        if key == "net_profit":
            field += f"；{basis['short']}"
        field += "）"
        f.add(f"最新期 {label}", value, field=field)
    f.add("可用期数", len(fin), formula=f"len(去重后的 financials 行) = {len(fin)}")
    return f


def build_financial(coll: dict) -> Facts:
    """Agent B（财务与估值）：8 期趋势 + 估值全序列分位（分位**必须**全序列算）。"""
    f = Facts()
    sel = select_financial_rows(coll)
    fin = [r for _, r in sel["rows"]]
    dropped = max(0, sel["raw_count"] - len(fin))
    if not fin:
        f.unavailable("财务序列", "collection 无 financials 维度数据")
    else:
        basis = profit_basis_for_rows(fin)
        applicability = industry_quality_applicability(coll)
        if dropped:
            f.add("财务序列未纳入行数（重复/截止）", dropped,
                  formula=(f"原始行数 - 截止过滤后行数 = {dropped}"
                           "（同报告期重复或未来披露排除）"))
        window = fin[-TREND_PERIODS:]
        f.add("财务序列期数（用于趋势）", len(window),
              formula=f"min({TREND_PERIODS}, 可用期数 {len(fin)}) = {len(window)}")
        f.add("趋势窗口报告期", " → ".join(date_key(r) for r in window),
              field="financials.end_date（升序后取末 8 期）")

        # ⚠️ 累计口径警告：窗口若跨越不同报告期类型（Q1/H1/Q3/年报），各行的
        # ROE/现金流等**累计窗口长度不同**（半年累计 vs 全年累计），直接连成
        # 「趋势」是口径错误。必须显式告知 Agent，否则它会读出一个不存在的趋势。
        months = sorted({date_key(r)[4:8] for r in window if len(date_key(r)) >= 8})
        if len(months) > 1:
            f.add("⚠️ 趋势窗口口径警告",
                  f"窗口含 {len(months)} 种报告期类型（{ '、'.join(months) }）——"
                  "各期累计窗口长度不同，**不可直接连成趋势线**；"
                  "同期对比请用下方「同报告期同比」项",
                  field="financials.end_date 月份集合")
        # 同报告期同比：最新期 vs 上年同期（消除累计窗口差异）
        wanted_base_period = prior_year_period(fin[-1])
        base = next((r for r in fin if normalized_period_key(r) == wanted_base_period), None)
        if base is not None:
            f.add("同报告期基准期", date_key(base), field="financials.end_date（上年同期）")
            for label, key in (("营收", "revenue"), ("净利润", "net_profit"),
                               ("毛利率(%)", "grossprofit_margin"), ("ROE(%)", "roe")):
                actual = profit_metric_field(key, basis)
                latest_value, base_value = num(fin[-1].get(actual)), num(base.get(actual))
                basis_txt = f"；{basis['short']}" if key == "net_profit" else ""
                if base_value is not None and base_value <= 0:
                    f.unavailable(f"{label} 同报告期同比(%)",
                                  f"上年同期基期为 {base_value}（非正），不计算常规增长率"
                                  f"（{actual}{basis_txt}）")
                    if key in {"revenue", "net_profit"} and latest_value is not None:
                        f.add(f"{label} 同报告期金额变化(元)", diff(latest_value, base_value),
                              formula=(f"latest.{actual}({date_key(fin[-1])}) − "
                                       f"base.{actual}({date_key(base)}){basis_txt}"))
                else:
                    f.add(f"{label} 同报告期同比(%)", pct(latest_value, base_value),
                          formula=(f"(latest.{actual} / base.{actual} − 1) × 100"
                                   f"{basis_txt}"))
        else:
            expected = wanted_base_period or "不可识别"
            f.unavailable("同报告期同比", f"未找到最新报告期 {date_key(fin[-1])} 的精确上年同期 {expected}")
        for label, key in (("ROE(%)", "roe"), ("毛利率(%)", "grossprofit_margin"),
                           ("净利率(%)", "netprofit_margin"), ("OCF/净利润", None)):
            if key is None:
                if applicability["cash_quality_skip"]:
                    # 不生成工业现金转化比率；research_context 会追加
                    # 「工业现金质量指标适用性」事实与行业指标复核提示。
                    continue
                profit_field = basis["field"]
                series = [num(r.get("n_cashflow_act")) for r in window]
                prof = [profit_value(r, basis) for r in window]
                vals = [round(a / b, 3) if (a is not None and b not in (None, 0)) else None
                        for a, b in zip(series, prof)]
                f.add(f"{label} 近 {len(window)} 期序列", vals,
                      formula=(f"n_cashflow_act / {profit_field} 逐期"
                               f"（末 8 期，升序；{basis['short']}；"
                               "合并 OCF 与利润范围可能不一致）"))
                latest_ratio = vals[-1]
                f.add(f"{label} 最新期", latest_ratio,
                      formula=(f"{series[-1]} / {prof[-1]}（{profit_field}；"
                               f"{basis['short']}）"))
            else:
                vals = [num(r.get(key)) for r in window]
                f.add(f"{label} 近 {len(window)} 期序列", vals,
                      field=f"financials.{key}（末 8 期，升序）")
                if len(vals) >= 2 and vals[0] is not None and vals[-1] is not None:
                    f.add(f"{label} 首末变化", round(vals[-1] - vals[0], 3),
                          formula=f"{vals[-1]} - {vals[0]}")

    val = [r for r in (_data(coll, "valuation") or []) if isinstance(r, dict)]
    if not val:
        f.unavailable("估值序列", "collection 无 valuation 维度数据")
    else:
        val = rows_asc(val)
        f.add("估值序列样本数", len(val), formula=f"len(valuation) = {len(val)}")
        f.add("估值序列区间",
              f"{date_key(val[0])} ~ {date_key(val[-1])}",
              field="valuation.trade_date（升序首/末行）")
        cur = val[-1]
        for label, key in (("PE(TTM)", "pe_ttm"), ("PB", "pb"), ("PS(TTM)", "ps_ttm")):
            # 2026-09-18 review #6：分位与中位数只在**正**序列上有定义（对齐
            # insight_model B3 的同日口径）。旧实现取全序列（含负值）：既让负 PE
            # 参与中位数，又让 latest≤0 时恒得 ≈0% 分位——Agent B 会读成「历史偏低
            # 位置（便宜）」，正是 B3 要拦的失真。「非正样本数」同时是 prompt 要求的
            # 「PE 分位失真检测（非正 PE / 缺失占比）」的数据载体（A-F03：PE≤0
            # 不确证财务亏损，只作非正样本计数；否则 Agent 只能违反 P0 自算）。
            nonnull = [num(r.get(key)) for r in val if num(r.get(key)) is not None]
            series = [x for x in nonnull if x > 0]
            nonpos = len(nonnull) - len(series)
            v = num(cur.get(key))
            f.add(f"{label} 当前", v, field=f"valuation.{key}（{date_key(cur)}）")
            f.add(f"{label} 非正样本数", nonpos,
                  formula=f"count({key} ≤ 0) = {nonpos}（全序列 n={len(nonnull)}）")
            if v is not None and v > 0:
                f.add(f"{label} 历史分位(%)", percentile_rank(series, v),
                      formula=f"count(≤ {v}) / {len(series)} × 100（**正序列** n={len(series)}）")
                if series:
                    f.add(f"{label} 中位数", round(statistics.median(series), 4),
                          formula=f"median({key} > 0 序列，n={len(series)})")
            else:
                f.unavailable(
                    f"{label} 历史分位(%)",
                    f"当前值 {v} 非正或无正样本（n={len(series)}）——分位在非正序列上无定义"
                    "（与 insight_model B3 同口径，不得用全序列近似）")

    kl = rows_asc(_data(coll, "kline") or [])
    if kl:
        f.add("K 线样本数", len(kl), formula=f"len(kline) = {len(kl)}")
        f.add("K 线区间", f"{date_key(kl[0])} ~ {date_key(kl[-1])}",
              field="kline.trade_date（升序首/末行）")
        for n in (20, 60):
            if len(kl) > n:
                f.add(f"近 {n} 个交易日涨跌(%)", pct(kl[-1].get("close"), kl[-1 - n].get("close")),
                      formula=f"close[-1] / close[-{n + 1}] − 1（升序后切片）")
    else:
        f.unavailable("K 线序列", "collection 无 kline 维度数据")
    return f


def build_industry(coll: dict) -> Facts:
    """Agent C（行业与竞争）：**取不到的一律显式不可得**，不留给 Agent 补。"""
    f = Facts()
    ind = _data(coll, "industry")
    if isinstance(ind, dict) and ind:
        for k, v in ind.items():
            f.add(f"industry.{k}", v, field=f"industry.{k}")
    else:
        f.unavailable("行业维度", "collection 无 industry 维度数据")

    # 申万行业指数：**结构性不可得**（本 collection 不产出该序列）
    f.unavailable("申万行业指数 20/60 日涨跌幅",
                  "collection 无申万行业指数序列——须标不可得，禁止用个股涨跌幅替代")
    f.unavailable("行业相对沪深 300 强弱",
                  "同上：无行业指数序列，无法计算相对强弱")

    peers = coll.get("industry_peers") or {}
    plist = (peers.get("peers") if isinstance(peers, dict) else None) or []
    if plist:
        f.add("同行样本数", len(plist), formula=f"len(industry_peers.peers) = {len(plist)}")
        for label, key in (("PE(TTM)", "pe_ttm"), ("PB", "pb"), ("ROE(%)", "roe"),
                           ("毛利率(%)", "grossprofit_margin")):
            xs = [num(p.get(key)) for p in plist if num(p.get(key)) is not None]
            if xs:
                f.add(f"同行 {label} 中位数", round(statistics.median(xs), 4),
                      formula=f"median(peers.{key}，n={len(xs)})")
                f.add(f"同行 {label} 样本数", len(xs), formula=f"len(非空 peers.{key}) = {len(xs)}")
    else:
        f.unavailable("同行可比公司", "collection 无 industry_peers.peers")

    cc = coll.get("chain_context") or {}
    if isinstance(cc, dict) and cc:
        f.add("产业链位置", cc.get("position") or cc.get("industry") or None,
              field="chain_context")
    else:
        f.unavailable("产业链位置", "collection 无 chain_context")
    # 利润池占比是**结构性不可得**（与 chain_context 是否取到无关）：引擎只产出
    # 毛利率对比框架，无上游/中游/下游利润占比数据源。无条件标注，防 Agent 用
    # 毛利率反推占比。
    f.unavailable("产业链利润池分布（上游/中游/下游利润占比）",
                  "引擎只产出毛利率对比框架，无利润池占比数据源（chain_context 自注）")
    return f


def build_risk(coll: dict) -> Facts:
    """Agent D（风险与治理）：events 全量计数 + 内部人信号（**holder_changes 补入**）。

    2026-09-18 review #8/#15 修复：

    - **#8 崩溃**：原 `ev = coll.get("events") or []` 后直接 `ev_sorted[0]`——
      events 为真值但不含 dict 行时（`["legacy string"]`，或 events 是 dict），
      过滤后 `ev_sorted` 为空 → IndexError 崩栈。与模块契约「取不到的项显式输出
      不可得」不符。守卫照 render_risk.py:973 同款 `isinstance(list)` 惯例。
    - **#15 伪事实**：原「近 N 条事件数 = min(n, len(events))」对任何 len≥n 的集合
      恒等于 n，不携带任何信息，却在 Agent D 的强制引用清单里——读者极易读成
      「近 N 日发生 N 起」（该字段与时间无关）。已删除；时间线信息由「事件日期区间」
      + 「事件类型计数」承担（agent-prompts.md 对 Agent D 无「近 N 条」强制项）。
    """
    f = Facts()
    raw_ev = coll.get("events")
    ev = [e for e in raw_ev if isinstance(e, dict)] if isinstance(raw_ev, list) else []
    f.add("事件总数", len(ev),
          formula=f"count(isinstance(e, dict) for e in events) = {len(ev)}")
    if ev:
        ev_sorted = sorted(ev, key=date_key)
        f.add("事件日期区间",
              f"{date_key(ev_sorted[0])} ~ {date_key(ev_sorted[-1])}",
              field="events.date（排序后首/末行）")
        counts: dict[str, int] = {}
        for e in ev_sorted:
            t = str(e.get("type") or e.get("event_type") or "unknown")
            counts[t] = counts.get(t, 0) + 1
        for t, c in sorted(counts.items(), key=lambda kv: -kv[1]):
            f.add(f"事件类型计数 · {t}", c, formula=f"count(type == {t!r}) = {c}")

    hc = _data(coll, "holder_changes")
    if hc:
        f.add("股东增减持记录数", len(hc), formula=f"len(holder_changes) = {len(hc)}")
    else:
        f.unavailable("内部人交易信号（近 12 月增减持方向）",
                      "collection 无 holder_changes 维度或该维度为空——禁止以公告标题推测方向")

    sh = _data(coll, "shareholders")
    if sh:
        f.add("前十大股东记录数", len(sh), formula=f"len(shareholders) = {len(sh)}")
        ratios = [(r.get("holder_name"), num(r.get("hold_ratio")))
                  for r in sh if isinstance(r, dict)]
        top = max((x for x in ratios if x[1] is not None), key=lambda x: x[1], default=None)
        if top:
            f.add("第一大股东持股比例(%)", top[1],
                  formula=f"max(hold_ratio) = {top[1]}（{top[0]}）")
    else:
        f.unavailable("股东结构", "collection 无 shareholders 维度数据")

    risk = coll.get("risk_report")
    if risk:
        f.add("风险扫描覆盖信号数", risk.get("coverage_n"), field="risk_report.coverage_n")
    return f


_BUILDERS = {"business": build_business, "financial": build_financial,
             "industry": build_industry, "risk": build_risk}


def _append_context(facts: Facts, context: dict, role: str) -> None:
    """把 role 相关的研究上下文追加为编号事实（不改变既有 facts 标签）。"""
    for it in items_for_role(context, role):
        if it.get("kind") == "unavailable":
            facts.unavailable(it["label"], str(it.get("reason") or "不可得"))
            continue
        facts.add(
            it["label"], it.get("value"),
            formula=it.get("formula"), field=it.get("field"),
            unit=str(it.get("unit") or ""), display=it.get("display"),
            note=it.get("note"), source_path=it.get("source_path"),
            source_paths=it.get("source_paths"), period=it.get("period"),
            kind=it.get("kind"),
        )


def build_role(role: str, collection: dict) -> tuple[Facts, dict]:
    """role facts + 研究上下文（main 与测试共用；旧 ``_BUILDERS`` 不变）。"""
    coll = unwrap_collection(collection)
    facts = _BUILDERS[role](coll)
    context = build_research_context(coll)
    _append_context(facts, context, role)
    return facts, context


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SOP-DEEP 四视角 Python facts 提取器")
    ap.add_argument("collection_json", help="collect --save-raw 产出的 JSON 路径")
    ap.add_argument("--for", dest="role", required=True, choices=sorted(_BUILDERS))
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args(argv)

    if args.role not in _BUILDERS:
        print(f"❌ 未知 role: {args.role}", file=sys.stderr)
        return 2
    try:
        with open(args.collection_json, encoding="utf-8") as fh:
            coll = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"❌ 读取 collection 失败: {exc}", file=sys.stderr)
        return 2

    try:
        facts, context = build_role(args.role, coll)
    except ValueError as exc:
        print(f"❌ 生成 facts 失败: {exc}", file=sys.stderr)
        return 2
    questions = questions_for_role(context, args.role)
    if args.json:
        print(json.dumps({
            "role": args.role, "facts": facts.items,
            "research_context": {
                "version": context.get("version"),
                "as_of": context.get("as_of"),
                "cutoff": (context.get("coverage") or {}).get("cutoff"),
                "coverage": context.get("coverage"),
                "gaps": context.get("gaps"),
                "questions": questions,
            },
        }, ensure_ascii=False, indent=1))
    else:
        print(f"# Python facts — role={args.role}（**所有数字必须引用本表 id，禁止自行计算**）\n")
        print(facts.render())
        if questions:
            print("\n## 待验证问题（数据模式提示，非结论；数字以上方编号事实为准）\n")
            for q in questions:
                print(f"- **{q['question']}**"
                      f"（触发：{q['trigger']}；需补：{q['missing']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
