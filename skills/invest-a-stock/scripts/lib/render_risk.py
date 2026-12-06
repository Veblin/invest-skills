"""Risk / bull-bear / left-right probability sections."""
from __future__ import annotations

import logging
from typing import Any

from lib.financials import prior_year_end_date
from lib.nums import ONE_PER_YI, safe_float as _safe_num
from lib.technical import compute, sort_kline_asc
from lib.participant_scan import flow_direction_relation, resolve_moneyflow
from lib.schema import ProbabilityStructure
from lib.valuation import ZONE_HIGH_THRESHOLD, ZONE_LOW_THRESHOLD

from .financial_periods import select_financial_rows
from .shared_dates import normalize_end_date as _norm_ed

from .render_utils import (
    _bull_bear_valuation_divergence_text,
    _compute_metric_cagr,
    _cv,
    _evidence_conclusion_block,
    _get_dim_data,
    _historical_pe_median,
    _pct_medians,
    _pct_median_suffix,
    _pct_median_inline,
    _v3_cv7_block,
    _v3_cv8_block,
    pcr_is_current_for_snapshot,
    _v3_trend_stage_hints,
    _v3_valuation_percentiles,
    _wrap_details,
    _fmt_v2,
)

logger = logging.getLogger(__name__)

_INDUSTRY_CUSTOM_UNKNOWN_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    # v0.2.3: 行业 Known Unknowns 已迁移至 lib/industry/ 下的行业模块。
    # 此常量保留为空元组，实际规则由 _generate_custom_unknowns 从
    # lib.industry.get_unknown_rules() 动态获取。
)


def _single_quarter_revenue(rows: list[dict], end_date: str) -> float | None:
    """报告期累计值差分得单季营收（Q2 = H1 − Q1；Q1 单季 = 累计本身）。

    fina_indicator 的 revenue 为累计 YTD 口径；缺上期累计行或报告期
    非 0331/0630/0930/1231 → None（不做跨期减法）。
    """
    norm = _norm_ed(end_date)
    if len(norm) != 8 or norm[4:8] not in ("0331", "0630", "0930", "1231"):
        return None
    by_ed: dict[str, float] = {}
    for r in rows:
        ed = _norm_ed(str(r.get("end_date", "")))
        v = _safe_num(r.get("revenue"))
        if ed and v is not None:
            by_ed[ed] = v  # 同报告期重复行后者覆盖（与 _orchestrate 反向扫描语义一致）
    cum = by_ed.get(norm)
    if cum is None:
        return None
    if norm[4:8] == "0331":
        return cum  # Q1 单季 = 年初至今累计
    prev_ed = norm[:4] + {"0630": "0331", "0930": "0630", "1231": "0930"}[norm[4:8]]
    prev_cum = by_ed.get(prev_ed)
    if prev_cum is None:
        return None
    return cum - prev_cum


def _revenue_single_q_yoy_from_rows(rows: list[dict]) -> float | None:
    """最新报告期单季营收同比（%）；任一必需行缺失 → None（不误报）。"""
    if not rows:
        return None
    sorted_rows = sort_kline_asc([r for r in rows if isinstance(r, dict)])
    ed = _norm_ed(str(sorted_rows[-1].get("end_date", "")))
    if not ed:
        return None
    cur_single = _single_quarter_revenue(sorted_rows, ed)
    if cur_single is None:
        return None
    yoy_single = _single_quarter_revenue(sorted_rows, prior_year_end_date(ed))
    if yoy_single is None or yoy_single <= 0:
        return None
    return round((cur_single - yoy_single) / yoy_single * 100, 2)



# --- _v3_build_risk_report ---
def _v3_build_risk_report(
    collection: dict, dims: dict[str, dict], market_structure: dict,
    *, val_cache: dict | None = None,
) -> dict[str, Any]:
    """汇总 risk_report 入参（模块 5/7 共用）。"""
    from lib.risk_scanner import risk_report

    fin = _get_dim_data(dims, "financials")
    fin_list = fin if isinstance(fin, list) else []
    pe_pct, _, _ = _v3_valuation_percentiles(dims, val_cache)
    val_payload: dict[str, Any] = {}
    if pe_pct is not None:
        # 中位数随分位一并下发：风险信号 detail 含分位读数，须同行带中位数
        # （report-conventions.md §9.2 估值分位规则 3；见 risk_scanner._pe_median）
        _pe_med_payload, _ = _pct_medians(val_cache, dims)
        val_payload["pe_percentile"] = pe_pct
        val_payload["pe"] = {"pct": pe_pct, "median": _pe_med_payload}
        if _pe_med_payload is not None:
            val_payload["pe_median"] = _pe_med_payload
    industry_peers = collection.get("industry_peers") or {}
    peers = industry_peers.get("peers") or []
    debt_vals = [
        _safe_num(p.get("debt_to_assets"))
        for p in peers
        if _safe_num(p.get("debt_to_assets")) is not None
    ]
    industry_median_debt: float | None = None
    if debt_vals:
        from lib.valuation import median_of
        industry_median_debt = median_of([float(x) for x in debt_vals])
    kline = _get_dim_data(dims, "kline")
    return risk_report(
        fin_list,
        industry_peers=industry_peers,
        valuation=val_payload or None,
        northbound=market_structure.get("northbound"),
        kline=kline if isinstance(kline, list) else None,
        industry_median_debt=industry_median_debt,
    )


# --- _v3_bull_bear_implied_growth ---
def _v3_bull_bear_implied_growth(
    dims: dict[str, dict], market_structure: dict, *, val_cache: dict | None = None,
) -> tuple[dict[str, Any], float | None, float | None]:
    """复用 D-③：当前 PE + implied_growth + 实际 CAGR。"""
    cache_key = "bull_bear_implied_growth"
    if val_cache is not None and cache_key in val_cache:
        return val_cache[cache_key]
    val_data = _get_dim_data(dims, "valuation")
    current_pe: float | None = None
    if val_data and isinstance(val_data, list):
        val_sorted = sort_kline_asc(val_data)
        pe_seq = [r.get("pe_ttm") for r in val_sorted if r.get("pe_ttm") is not None]
        if pe_seq:
            current_pe = float(pe_seq[-1])
    ig: dict[str, Any] = {}
    if current_pe is not None and current_pe > 0:
        from lib.financials import resolve_rf
        rf = resolve_rf(market_structure.get("erp"))  # C2-a：优先人民币口径
        risk_free_is_default = rf["is_default"]
        risk_free = 0.025 if risk_free_is_default else rf["rate_pct"] / 100.0
        from lib.valuation import implied_growth
        # V-2（v0.2.9）policy：与模块 4 D-③ 同源渲染 r±1pp 带（code-review max F9
        # ——5d 曾渲染裸点估计，与 D-③ 的"无 r 假设的单一 g* 不进报告"标准不一致）
        ig = implied_growth(current_pe, risk_free, erp=0.06, sensitivity=True)
        # review2 A-1：r 为默认猜测（FRED 不可得）时渲染层不得出精确带——同 D-③ F14 规则
        ig["rf_is_default"] = risk_free_is_default
        # C2-a：美元口径 rf 同默认值处理——不进入方向解读（5c/5d 闸门）
        ig["rf_is_wrong_currency"] = rf["is_wrong_currency"]
        # R1（2026-10-04）：来源/币种未确认同暂停；rf_usable=仅 CNY 确认准入
        ig["rf_is_currency_unconfirmed"] = rf["is_currency_unconfirmed"]
        ig["rf_usable"] = rf["rf_usable"]
        # R11：无效输入降级说明（非空时消费者如实披露，不得静默）
        ig["rf_note"] = rf.get("degraded_note", "")
        ig["rf_label"] = rf["label"]
    fin = _get_dim_data(dims, "financials")
    cagr, np_cagr = None, None
    if fin and isinstance(fin, list):
        fin_list = sort_kline_asc(fin)
        cagr, _ = _compute_metric_cagr(fin_list, "revenue")
        np_cagr, _ = _compute_metric_cagr(fin_list, "net_profit")
    result = (ig, cagr, np_cagr)
    if val_cache is not None:
        val_cache[cache_key] = result
    return result


def _growth_reference(cagr: float | None, np_cagr: float | None
                      ) -> tuple[float | None, str | None]:
    """实际增长参考口径：优先营收，缺失时用净利润。"""
    if cagr is not None:
        return cagr, "营收"
    if np_cagr is not None:
        return np_cagr, "净利润"
    return None, None


# --- _section_bull_bear ---
def _section_bull_bear(
    collection: dict,
    symbol: str,
    dims: dict[str, dict],
    market_structure: dict,
    risk_data: dict[str, Any],
    *,
    val_cache: dict | None = None,
    analysis: list[dict] | None = None,
    fold_engine_chain: bool = True,
) -> str:
    """模块 5：多空逻辑链、关键分歧点、预期差（LAW 15）。

    升级后的格式 v0.1.4:
    - 多头/空头链改为「假设→传导→数字」结构
    - 每链包含: 核心假设, 传导链, 对应数字(利润预测表+隐含市值)
    - 末尾增加「关键分歧点」独立章节

    analysis（v0.3.0 fix③）：引擎未生成空头链时，命中 bear_chain 槽位的段
    取代「当前数据未形成明确空头逻辑链」——该串是 QC
    `completion-empty-basis` 的 error 级命中项（空头依据节不得为空）。
    """
    pe_pct, pb_pct, pe_zone = _v3_valuation_percentiles(dims, val_cache)
    pe_med, _pb_med5 = _pct_medians(val_cache, dims)

    # LAW 17: 构建含数据的标题 + 段首主旨句
    pe_s = f"PE {pe_pct:.1f}% 分位{_pct_median_suffix(pe_med)}" if pe_pct is not None else ""
    title_suffix = f"Bull/Bear 多空逻辑链 · {pe_s}" if pe_s else "Bull/Bear 多空逻辑链与情景估值"
    judgment = (
        f"当前 {pe_s}，以下并列列示支持证据、风险证据与待核情景前提。"
        if pe_s else "以下并列列示支持证据、风险证据与待核情景前提。"
    )

    lines = [f"## 5. {title_suffix}", ""]
    lines.append(f"**结论：** {judgment}")
    lines.append("")
    sw = market_structure.get("sw_index") or {}
    nb = market_structure.get("northbound") or {}
    industry_peers = collection.get("industry_peers") or {}
    rankings = industry_peers.get("rankings") or {}
    target = industry_peers.get("target") or {}
    fin = _get_dim_data(dims, "financials")
    latest_fin: dict = {}
    _sel = select_financial_rows(collection) if isinstance(collection, dict) else {}
    fin_visible = ([r for _idx, r in _sel["rows"]] if _sel.get("rows")
                   else (fin if isinstance(fin, list) else []))
    if fin_visible:
        latest_fin = sort_kline_asc(fin_visible)[-1]

    # ── gather raw data for chains ──────────────────────────────────
    nb_v = _safe_num(nb.get("net_sum_10d"))
    mf_net, mf_key = resolve_moneyflow(market_structure.get("moneyflow"))
    _roe_raw = latest_fin.get("roe")
    if _roe_raw is None:
        _roe_raw = target.get("roe")
    roe = _safe_num(_roe_raw)
    # F0-8 修复：非年报期用最近年报 ROE 参与多空链判断——银行 Q1 单季累计
    # ROE 2.96% 触发"ROE 偏低"空头链是期口径伪信号（2025 全年 12.02%）。
    roe_judge = roe
    if fin_visible:
        # 日期先 normalize：akshare 源 end_date 为 "2025-12-31" dash 格式，
        # 直接 endswith("1231") 恒 False → 年报行永远找不到（银行 Q1 累计
        # ROE 2.96% 误触发空头链的问题在 akshare 源下原样存在）
        _annual_rows = [
            r for r in sort_kline_asc(fin_visible)
            if _norm_ed(str(r.get("end_date") or "")).endswith("1231")
        ]
        if _annual_rows:
            _ann_roe = _safe_num(_annual_rows[-1].get("roe"))
            if _ann_roe is not None:
                roe_judge = _ann_roe
    roe_rank_pct = rankings.get("roe_pct")
    rev_yoy_pct = rankings.get("revenue_yoy_pct")
    svi = sw.get("stock_vs_industry_pct")
    erp_data = market_structure.get("erp") or {}
    erp_pct = erp_data.get("percentile_5y")
    _ocf_raw = latest_fin.get("ocf")
    if _ocf_raw is None:
        _ocf_raw = latest_fin.get("n_cashflow_act")
    ocf = _safe_num(_ocf_raw)
    np_v = _safe_num(latest_fin.get("n_income_attr_p"))
    if np_v is None:
        np_v = _safe_num(latest_fin.get("net_profit"))
    # 当前市值（亿元）— valuation 维度 total_mv（Tushare daily_basic 已归一为亿元，
    # 与腾讯快照同口径）。隐含市值一律用「市值 × PE 比值」的市值比例法，避免
    # 累计 YTD 净利 × TTM PE 的口径错配（0331/0630/0930 报告期会低估 2-4 倍）。
    # 列表按 trade_date 升序（cff62c3 统一 data[-1]=最新约定）——取**最新**一行
    # 的 total_mv（reversed 迭代首个非 None；此前 for+break 取首行 = 锚定约
    # 5 年前市值，review #3；与 render_dcf.py:202 的 [-1] 语义对齐）。
    mcap_v = None
    val_data = _get_dim_data(dims, "valuation")
    if isinstance(val_data, dict):
        mcap_v = _safe_num(val_data.get("total_mv"))
    elif isinstance(val_data, list):
        for rec in reversed(val_data):
            if not isinstance(rec, dict):
                continue
            mv = _safe_num(rec.get("total_mv"))
            if mv is not None:
                mcap_v = mv
                break
    ig, cagr, np_cagr = _v3_bull_bear_implied_growth(
        dims, market_structure, val_cache=val_cache,
    )
    ref_cagr, ref_metric = _growth_reference(cagr, np_cagr)
    ref_label = f"{ref_metric} CAGR" if ref_metric else None
    rev_yoy = target.get("revenue_yoy")
    latest_pe = ig.get("pe")

    # collected triggered risk signals
    risk_bear_signals: list[dict] = []
    risk_bull_signal: dict | None = None
    for sig in risk_data.get("signals") or []:
        if not sig.get("triggered"):
            continue
        sev = sig.get("severity") or ""
        if sev in ("高", "中"):
            risk_bear_signals.append(sig)
        elif sev == "参考" and sig.get("id") == "valuation_extreme_low":
            risk_bull_signal = sig

    # ── build bull chains (假设→传导→数字) ─────────────────────────
    bull_chains: list[dict] = []

    # Bull chain 1: 估值偏低链
    if pe_pct is not None and pe_pct < ZONE_LOW_THRESHOLD:
        chain: dict = {
            "title": "估值偏低 — 均值回归潜力",
            "assumption": (
                f"当前 PE 处于历史 {pe_zone or '偏低区'}"
                f"（分位 {pe_pct:.1f}%{_pct_median_inline(pe_med)}），"
                f"低于历史上大多数时期的估值中枢。"
            ),
            # R15（2026-10-05 round-7）：原文「低分位→情绪悲观/负面预期已计入→
            # 回归动力→股价上升」为无证据的确定因果链（低分位不证明悲观预期
            # 已计入，也不保证回归）。改为位置读数 + 两种待验证解释；数值保留。
            # R15 round-8：删除「低分位可由盈利下修本身造成」——静态恒等式
            # PE=P/E 下正盈利下降而价格不变时 PE 反而升高；低 PE 陷阱成立
            # 需要条件（盈利处高点将下修、或价格调整更大/更快），见报告规范 §9.4。
            # R15（2026-10-07 主线收尾）：round-8 的「路径只能是 A 或 B」未证明
            # 穷尽——改为候选路径（非穷尽）+ 固定价格/盈利/比较窗口的前提条件，
            # 并披露分位读数对窗口与分布的依赖（「仍低」不等于「继续下降」）。
            "transmission": (
                "低估值分位是相对自身历史的**位置读数**——它不证明市场已计入"
                "悲观预期，也不保证均值回归。待验证解释：若盈利不恶化，分位存在"
                "向历史中位数方向修复的条件；反向解释（同等成立）：「低 PE 陷阱」"
                "的成立条件——PE=P/E，正盈利下修本身会**抬高** PE。在价格/盈利"
                "读数与比较窗口固定的前提下，低分位与盈利下修并存的**候选路径"
                "（非穷尽）**包括：① 价格调整更大/更快（P 降幅大于 E 降幅）；"
                "② 当前盈利处高点、下修后 PE 回升使「便宜」表象消失。分位读数"
                "还依赖比较窗口与分布（「仍低」不等于「继续下降」）——本快照不能"
                "区分这些路径，不作方向判断。"
            ),
            "numbers": [],
            "strength": "⚠️ 中",
        }
        if latest_pe is not None:
            # C3/R14（2026-10-05 全量审查）：PE 显示精度与报告其余部分统一为
            # 两位小数（此前 .1f 输出 19.3x / 28.4x，与正文 19.32x / 28.45x
            # 同一对象两种精度）。
            chain["numbers"].append(f"- 当前 PE: {latest_pe:.2f}x")
        chain["strength"] = "✅ 强" if (pe_pct is not None and pe_pct < 10) else "⚠️ 中"
        # implied market cap — 市值比例法（当前市值 × PE 比值，净利润口径抵消；
        # 不再用累计 YTD 净利 × TTM PE，避免 0331/0630/0930 报告期低估 2-4 倍）
        if mcap_v is not None and mcap_v > 0 and latest_pe is not None:
            median_pe = _historical_pe_median(val_cache, dims)
            chain["numbers"].append(
                f"- 当前市值 {_fmt_v2(mcap_v * ONE_PER_YI)}，当前 PE {latest_pe:.2f}x"
                "（来源: valuation 维度）"
            )
            if median_pe is not None and median_pe > 0:
                implied_mc = mcap_v * (median_pe / latest_pe)
                chain["numbers"].append(
                    f"- 若 PE 修复至历史中位数 {median_pe:.2f}x（来源: valuation 维度），"
                    f"对应市值约 {_fmt_v2(implied_mc * ONE_PER_YI)}"
                )
            else:
                chain["numbers"].append(
                    "- PE 历史中位数不可得，未生成修复场景估算 [来源: valuation 维度]"
                )
        bull_chains.append(chain)

    # Bull chain 2: Extremely low valuation signal (reverse risk)
    if risk_bull_signal is not None:
        chain = {
            # 2026-09-19：原为「极端低估参考信号」——「极端低估」属措辞规范禁止的
            # 形容词式表述（须改数值比较）。改为位置描述；数值由 assumption 的
            # detail 承载（含分位 % 与中位数）。
            "title": "估值分位处历史低位参考信号",
            "assumption": f"{risk_bull_signal.get('detail', '估值分位处历史低位')}",
            # R15（round-7）：撤「可关注修复机会」操作指向；保留待验证假设标注。
            "transmission": (
                "该行为估值位置读数（分位与中位数见上）；「历史上类似阶段曾出现"
                "修复窗口」为待验证假设——样本案例与胜率尚未补足，"
                "不构成方向判断，也不作为操作依据。"
            ),
            "numbers": [f"- 信号来源: risk_scanner / {risk_bull_signal.get('category', 'market')}"],
            "strength": "⚠️ 中",
        }
        bull_chains.append(chain)

    # Bull chain 3: 资金流入链
    if nb_v is not None and nb_v > 0:
        chain = {
            # R15 round-8：标题只描述窗口读数——nb_v 为近 10 日累计净额，
            # 「持续流入」是对窗口内逐日形态的外推（累计和为正不代表逐日持续），
            # 标题改为窗口口径。
            "title": "北向资金近 10 日净流入",
            # R15（round-7）：资金流读数为价格/持仓结果，不证明「看多意愿」
            # 或未来买入；撤确定因果链。
            "assumption": (
                f"北向资金近 10 个交易日净流入 {_fmt_v2(nb_v)}（资金流读数）。"
            ),
            "transmission": (
                "北向净流入是资金流**读数**——不直接等于「外资看多」或后续"
                "流入意愿；「增量资金推升需求」为待验证解释（反向解释：被动"
                "配置/对冲交易同样可产生净流入），不构成方向判断。"
            ),
            "numbers": [f"- 近 10 日北向净流入: {_fmt_v2(nb_v)}"],
            "strength": "⚠️ 中",
        }
        if latest_pe is not None and np_v is not None and np_v > 0:
            chain["numbers"].append(
                f"- 当前 PE {latest_pe:.2f}x，最新报告期净利润（累计口径）{_fmt_v2(np_v)}；"
                f"资金流与估值的联动未经检验（仅列读数）"
            )
        bull_chains.append(chain)

    # Bull chain 4: 盈利质量链
    fund_quality = roe_judge is not None and roe_judge >= 18
    peer_roe = roe_rank_pct is not None and roe_rank_pct >= 60
    peer_rev = rev_yoy_pct is not None and rev_yoy_pct >= 60
    cf_quality = ocf is not None and np_v is not None and np_v > 0 and (ocf / np_v) >= 0.6
    if fund_quality or peer_roe or peer_rev or cf_quality:
        quality_items = []
        if roe_judge is not None and roe_judge >= 18:
            quality_items.append(f"ROE {roe_judge:.1f}%")
        if roe_rank_pct is not None and roe_rank_pct >= 60:
            # 100.0% 分位 = 排名 1/N（引擎同行池粗分类），补充排名口径说明。
            _roe_total = rankings.get("roe_total")
            _rank_note = (
                f"ROE 同行排名 1/{_roe_total}（同行池为 Tushare 粗分类，仅供参考）"
                if roe_rank_pct >= 99.5 and _roe_total
                else f"ROE 同行分位 {roe_rank_pct:.1f}%"
            )
            quality_items.append(_rank_note)
        if rev_yoy_pct is not None and rev_yoy_pct >= 60:
            quality_items.append(f"营收增速同行分位 {rev_yoy_pct:.1f}%")
        if cf_quality:
            quality_items.append(f"经营现金流/净利润覆盖 = {ocf / np_v:.2f}")
        chain = {
            "title": "基本面质量偏优",
            # R15（round-7）：「竞争优势/治理良好/盈利更稳/估值溢价/推动上行」
            # 为一串无证据推断；改为读数 + 待验证解释 + 反向解释。
            "assumption": (
                f"财务数据读数：{'；'.join(quality_items)}（阈值/字段读数）。"
                "OCF/净利润为覆盖关系指标，不构成质量与持续性结论。"
            ),
            "transmission": (
                "上述各项为**读数**；「竞争优势或治理良好」为推断，"
                "「盈利稳定性高于同业」「市场给予估值溢价」均为待验证解释——"
                "价格是否已反映上述质量因素未经检验，不构成方向判断"
                "（反向解释：质量因素已在定价中 / 行业因素未被剥离）。"
            ),
            "numbers": [],
            "strength": "✅ 强" if (roe_judge is not None and roe_judge >= 22) else "⚠️ 中",
        }
        if np_v is not None and np_v > 0:
            chain["numbers"].append(f"- 最新报告期净利润（累计口径）: {_fmt_v2(np_v)}")
        if roe_judge is not None:
            _roe_suffix = "（年报口径）" if roe_judge != roe else ""
            chain["numbers"].append(f"- ROE: {roe_judge:.1f}%{_roe_suffix}（≥18% 视为高质量门槛）")
        bull_chains.append(chain)

    # Bull chain 5: 技术动量链
    if svi is not None and svi > 0:
        chain = {
            "title": "个股相对强势",
            # R15（round-7）：原文「跑赢行业→资金主动配置→动量延续→有利多头」
            # 为无证据因果链（相对涨跌不能证明主动配置或未来优势）。
            "assumption": f"个股近 20 个交易日相对行业指数超额 {svi:+.2f}%（相对涨跌读数）。",
            "transmission": (
                "相对涨跌读数是价格结果——不能证明「资金主动配置」（无资金流"
                "证据），也不构成未来相对优势；「相对动量延续」为待验证假设，"
                "反向解释（行业内部结构差异/单日噪声）未被排除，不作方向判断。"
            ),
            "numbers": [f"- 近 20 日相对行业超额收益: {svi:+.2f}%"],
            "strength": "⚠️ 中",
        }
        bull_chains.append(chain)

    # Bull chain 6: 宏观支持链
    if erp_pct is not None and erp_pct >= 70:
        chain = {
            "title": "ERP 处于高位，权益风险溢价补偿丰厚",
            "assumption": f"ERP 5 年分位 {erp_pct:.1f}%，股权风险溢价处于历史偏高水平。",
            "transmission": (
                "ERP 分位偏高是相对估值的**读数**（权益相对债券的补偿位置）；"
                "「长期资金可能增加权益配置」为待验证解释（无资金流证据），"
                "不构成宏观方向判断。"
            ),
            "numbers": [f"- ERP 5 年分位: {erp_pct:.1f}%"],
            "strength": "⚠️ 中",
        }
        bull_chains.append(chain)

    # ── build bear chains ───────────────────────────────────────────
    bear_chains: list[dict] = []

    # Bear chain 1: 估值偏高链
    if pe_pct is not None and pe_pct > ZONE_HIGH_THRESHOLD:
        chain = {
            "title": "估值偏高 — 均值回归风险",
            "assumption": (
                f"当前 PE 处于历史 {pe_zone or '偏高区'}（{pe_pct:.1f}% 分位），"
                f"高于大多数历史时期的估值水平。"
            ),
            "transmission": (
                "高估值分位是相对自身历史的位置**读数**——不证明市场预期已充分"
                "计入；「双杀」与「向中枢回归导致下行」为待验证情景路径"
                "（需盈利与价格路径共同验证），反向解释（盈利上修可消化高估值）"
                "未被排除，不作方向判断。"
            ),
            "numbers": [],
            "strength": "✅ 强" if (pe_pct is not None and pe_pct > 90) else "⚠️ 中",
        }
        if mcap_v is not None and mcap_v > 0 and latest_pe is not None:
            median_pe = _historical_pe_median(val_cache, dims)
            chain["numbers"].append(
                f"- 当前 PE: {latest_pe:.1f}x；当前市值 {_fmt_v2(mcap_v * ONE_PER_YI)}"
                "（来源: valuation 维度）"
            )
            if median_pe is not None and median_pe > 0 and median_pe < latest_pe:
                implied_mc = mcap_v * (median_pe / latest_pe)
                chain["numbers"].append(
                    f"- 若 PE 回落至历史中位数 {median_pe:.1f}x（来源: valuation 维度），"
                    f"市值约 {_fmt_v2(implied_mc * ONE_PER_YI)}"
                )
            elif median_pe is None:
                chain["numbers"].append(
                    "- PE 历史中位数不可得，未生成回落场景估算 [来源: valuation 维度]"
                )
        bear_chains.append(chain)

    # Bear chain 2: 资金流出链
    if nb_v is not None and nb_v < -500_000_000:
        chain = {
            "title": "北向资金大幅流出（超 5 亿阈值）",
            "assumption": (
                f"北向资金近 10 个交易日净流出 {_fmt_v2(nb_v)}，"
                f"超过 5 亿元预警阈值。"
            ),
            "transmission": (
                "北向净流出是资金流**读数**——不能证明「外资主动减仓」或未来"
                "抛压；「资金面恶化压制股价」为待验证解释，不作方向判断。"
            ),
            "numbers": [f"- 近 10 日北向净流出: {_fmt_v2(nb_v)}（阈值 5 亿）"],
            "strength": "⚠️ 中",
        }
        bear_chains.append(chain)

    # Bear chain 3: 盈利弱链（F0-8：用年报 ROE 判断，单季累计 ROE 不再触发）
    if roe_judge is not None and roe_judge < 10:
        _roe_suffix = "（年报口径）" if roe_judge != roe else ""
        chain = {
            "title": "ROE 偏低",
            "assumption": f"最近年报 ROE 为 {roe_judge:.1f}%，低于 10% 的盈利效率门槛。",
            "transmission": (
                "ROE 低于阈值为**读数**；「内生增长动力有限」「市场给予估值"
                "折价」为待验证解释（反向解释：低 ROE 可由一次性因素/周期位置"
                "造成），不构成方向判断。"
            ),
            "numbers": [f"- ROE: {roe_judge:.1f}%{_roe_suffix}（<10% 视为偏低）"],
            "strength": "⚠️ 中",
        }
        if np_v is not None and np_v > 0:
            chain["numbers"].append(f"- 最新报告期净利润（累计口径）: {_fmt_v2(np_v)}")
        bear_chains.append(chain)

    # Bear chain 4: 现金流质量弱
    if ocf is not None and np_v is not None and np_v > 0 and (ocf / np_v) < 0.6:
        chain = {
            "title": "经营现金流未能覆盖净利润",
            "assumption": (
                f"经营现金流/净利润覆盖 = {ocf / np_v:.2f}，低于 0.6 的覆盖告警线"
                f"（覆盖关系指标，不单独构成利润质量结论）。"
            ),
            "transmission": (
                "覆盖比低于告警线为**读数**；「盈利可能依赖应收账款或非现金项目」"
                "为推断，「现金流紧张增加运营风险」「估值受压」为待验证解释——"
                "需现金流量表构成核验，不构成方向判断。"
            ),
            "numbers": [
                f"- OCF/NP 比率: {ocf / np_v:.2f}",
                f"- 经营现金流: {_fmt_v2(ocf)} vs 净利润: {_fmt_v2(np_v)}",
            ],
            "strength": "⚠️ 中",
        }
        bear_chains.append(chain)

    # Bear chain 5: 技术弱链
    if svi is not None and svi < 0:
        chain = {
            "title": "个股相对弱势",
            "assumption": f"个股近 20 个交易日跑输其行业指数 {svi:+.2f}%。",
            "transmission": (
                "相对涨跌读数是价格结果——不能证明「避险行为」或未来相对劣势；"
                "「相对弱势延续」为待验证假设，反向解释未被排除，不作方向判断。"
            ),
            "numbers": [f"- 近 20 日相对行业超额收益: {svi:+.2f}%"],
            "strength": "⚠️ 中",
        }
        bear_chains.append(chain)

    # Bear chain 6: risk signals
    for sig in risk_bear_signals:
        chain = {
            "title": f"风险信号: {sig['name']}",
            "assumption": sig.get("detail", "触发风险监测信号。"),
            "transmission": (
                f"该信号为阈值触发的**读数**（{sig.get('severity', '')} 级）；"
                f"其对「{sig.get('name', '相关')}」的实际影响未经核验——"
                f"「若持续或加剧，市场下调盈利预期与估值倍数」为待验证情景路径，"
                f"不构成方向判断。"
            ),
            "numbers": [f"- 严重程度: {sig.get('severity', '')} 级"],
            "strength": "✅ 强" if sig.get("severity") == "高" else "⚠️ 中",
        }
        bear_chains.append(chain)

    # ── bear chain padding (F-2): 若空头论据显著少于多头，用可复用数据构建 ──
    # 通用空方模板补齐差额；模板本身也可能因数据不足被跳过，绝不为凑数量编造
    # 无依据的论点（AGENTS.md 约束 3）。
    _bear_titles = {c["title"] for c in bear_chains}

    def _try_add_valuation_neutral_bear() -> bool:
        if "估值偏高 — 均值回归风险" in _bear_titles:
            return False  # 已存在对称的估值偏高链，无需重复
        if pe_pct is None or pe_pct < ZONE_LOW_THRESHOLD:
            return False  # PE 分位本身处于低位，构造"估值不低"论点将自相矛盾
        chain = {
            "title": "估值未处于低位 — 修复安全边际有限",
            "assumption": (
                f"当前 PE 处于历史 {pe_zone or '中性偏高区'}（{pe_pct:.1f}% 分位{_pct_median_inline(pe_med)}），"
                f"并非历史低位（位置读数）。"
            ),
            "transmission": (
                "估值分位是相对自身历史的位置**读数**；「市场已给予中性以上"
                "定价」「估值缺乏低位缓冲、对负面消息更敏感」为待验证解释，"
                "反向解释（分位受窗口与盈利路径共同影响）未被排除，不作方向判断。"
            ),
            "numbers": [f"- 当前 PE 分位: {pe_pct:.1f}%（{pe_zone or '中性偏高区'}{_pct_median_inline(pe_med)}）[来源: valuation 维度]"],
            "strength": "❓ 弱",
        }
        bear_chains.append(chain)
        _bear_titles.add(chain["title"])
        return True

    def _try_add_industry_competition_bear() -> bool:
        title = "行业竞争格局变化"
        if title in _bear_titles:
            return False
        if not industry_peers.get("sufficient"):
            return False
        items = []
        if roe_rank_pct is not None and roe_rank_pct < 50:
            items.append(f"ROE 同行分位 {roe_rank_pct:.1f}%（低于同行中位）")
        if rev_yoy_pct is not None and rev_yoy_pct < 50:
            items.append(f"营收增速同行分位 {rev_yoy_pct:.1f}%（低于同行中位）")
        if not items:
            return False  # 同行数据显示公司相对占优，不构造矛盾论点
        chain = {
            "title": title,
            "assumption": (
                f"同行对比数据显示：{'；'.join(items)}，公司在行业内的相对位置并不领先"
                f" [来源: industry_peers 维度]。"
            ),
            "transmission": (
                "同行排名为相对位置**读数**；「议价/抗风险能力偏弱」为推断，"
                "「竞争加剧时份额或毛利率率先承压、估值倍数下修」为待验证"
                "情景路径，不构成方向判断。"
            ),
            "numbers": [f"- {it}" for it in items],
            "strength": "⚠️ 中",
        }
        bear_chains.append(chain)
        _bear_titles.add(title)
        return True

    for _pad_tpl in (_try_add_valuation_neutral_bear, _try_add_industry_competition_bear):
        if len(bear_chains) >= len(bull_chains) - 1:
            break
        _pad_tpl()

    _bear_shortfall_note = ""
    if len(bear_chains) < len(bull_chains) - 1:
        _bear_shortfall_note = (
            "⚠️ 当前数据支持的空头论据数量少于多头，这是数据可得性限制导致的结构性不对称，"
            "并非模型对该标的方向性看多的结论；补充空头论据所需的同行/估值数据暂不可得。"
        )

    # ── 5a. Bull chain: 假设→传导→数字 ────────────────────────────
    lines.append("### 5a. 多头逻辑链")
    from lib.analysis_schema import (
        BEAR_CHAIN_KEYS, BULL_CHAIN_KEYS, find_section, mark_inline_consumed,
    )
    _bull = find_section(analysis, BULL_CHAIN_KEYS)
    _bull_facts = str((_bull or {}).get("facts_md") or "").strip()
    _bull_md = str((_bull or {}).get("analysis_md") or "").strip()
    if _bull_md:
        mark_inline_consumed(collection, _bull)
        lines.append("**经核对的支持证据（analysis.json 注入）**")
        lines.append("")
        if _bull_facts:
            lines.append("**[事实]**")
            lines.append("")
            lines.append(_bull_facts)
            lines.append("")
        lines.append("**[分析]**")
        lines.append("")
        lines.append(_bull_md)
        lines.append("")
        _bull_evidence = str((_bull or {}).get("evidence_tag") or "").strip()
        if _bull_evidence:
            lines.append(f"**证据等级：** {_bull_evidence}")
            lines.append("")
    if bull_chains:
        engine_lines: list[str] = []
        for idx, bc in enumerate(bull_chains, 1):
            engine_lines.append(f"#### 多头逻辑 {idx}: {bc['title']}")
            engine_lines.append(f"- **核心假设**: {bc['assumption']}")
            engine_lines.append(f"- **传导链**: {bc['transmission']}")
            engine_lines.append("**对应数字**:")
            if bc["numbers"]:
                engine_lines.extend(bc["numbers"])
            else:
                engine_lines.append("  - 数据不足，未生成量化估算")
            engine_lines.append(f"- 证据强度: {bc['strength']}")
            engine_lines.append("")
        engine_block = "\n".join(engine_lines).rstrip()
        if _bull_md:
            if fold_engine_chain:
                lines.append(_wrap_details("底稿：引擎自动多头链（未与人写依据合并）", engine_block))
            else:
                lines.append("**引擎自动多头链（未与人写依据合并）**")
                lines.append("")
                lines.append(engine_block)
        else:
            lines.append("[待 Claude 核对多头依据]")
            lines.append("")
            lines.append(engine_block)
        lines.append("")
    elif not _bull_md:
        lines.append("- 当前数据未形成明确多头逻辑链 [来源: 模块 2/4/6 汇总]")
        lines.append("")

    # ── 5b. Bear chain: 假设→传导→数字 ────────────────────────────
    lines.append("### 5b. 空头逻辑链")
    _bear = find_section(analysis, BEAR_CHAIN_KEYS)
    _bear_md = str((_bear or {}).get("analysis_md") or "").strip()
    if _bear_md:
        mark_inline_consumed(collection, _bear)
    if bear_chains:
        engine_lines: list[str] = []
        for idx, bc in enumerate(bear_chains, 1):
            engine_lines.append(f"#### 空头逻辑 {idx}: {bc['title']}")
            engine_lines.append(f"- **核心假设**: {bc['assumption']}")
            engine_lines.append(f"- **传导链**: {bc['transmission']}")
            engine_lines.append("**对应数字**:")
            if bc["numbers"]:
                engine_lines.extend(bc["numbers"])
            else:
                engine_lines.append("  - 数据不足，未生成量化估算")
            engine_lines.append(f"- 证据强度: {bc['strength']}")
            engine_lines.append("")
        engine_block = "\n".join(engine_lines).rstrip()
        # 引擎已生成空头链时，槽位段仍须渲染（否则段内容静默丢失——
        # is_inline_slotted 已把它排除出「分析详情」，无处可去）。
        # v0.3.1 A4：人写链为 5b 正文，引擎自动链下沉为**底稿折叠**——原先两者
        # 并列渲染，同一节里两套空头论述各说一遍。引擎链是独立内容（非占位），
        # 故折叠而非删除。
        if _bear_md:
            lines.append("**补充空头链（analysis.json 注入）**")
            lines.append("")
            lines.append(_bear_md)
            lines.append("")
            if fold_engine_chain:
                lines.append(
                    _wrap_details("底稿：引擎自动空头链（未与人写依据合并）", engine_block)
                )
            else:
                # full 模式下 §5b 本身已在审计底稿折内——再套一层会让「展开底稿」
                # 后引擎链仍被藏住（A4 单层契约）。改为带标签直接展开。
                lines.append("**引擎自动空头链（未与人写依据合并）**")
                lines.append("")
                lines.append(engine_block)
            lines.append("")
        else:
            lines.append(engine_block)
            lines.append("")
    elif _bear_md:
        lines.append("**补充空头链（analysis.json 注入）**")
        lines.append("")
        lines.append(_bear_md)
        lines.append("")
    else:
        # 引擎无链且无分析段 → 保持空依据声明，completion 门禁照常拦截。
        lines.append("- 当前数据未形成明确空头逻辑链 [来源: 模块 2/4/6 + risk_scanner]")
        lines.append("")

    # ── 5c. 关键分歧点 ──────────────────────────────────────────────
    lines.append("### 5c. 关键分歧点")
    lines.append("双方争议最大的两个变量：")
    divergence_count = 0
    # divergence: PE historical position vs revenue growth
    if pe_pct is not None and rev_yoy is not None:
        divergence_count += 1
        lines.append(
            f"{divergence_count}. **[估值 vs 盈利]**："
            f"{_bull_bear_valuation_divergence_text(pe_pct, pe_zone, float(rev_yoy))}"
        )
    # divergence: implied growth vs actual CAGR
    # R1：准入判据收敛为 rf_usable（仅确认 CNY）——默认/美元口径/未确认币种
    # 一律不把 g_implied 用作分歧读数
    if (ig.get("g_implied") is not None and ig.get("rf_usable")
            and ref_cagr is not None and ref_label):
        divergence_count += 1
        g_pct = ig["g_implied"] * 100
        # 2026-09-19：原实现把「两个数字不同」直接写成「Bear 认为实际 CAGR 无法匹配，
        # 定价悲观」——既把数字差异误表述为定性结论，又与 5d「与实际营收 CAGR 接近」
        # 互斥（600519 实测：5c 称「无法匹配」、5d 称「接近」）。改为中性陈述分歧：
        # 给出两数与差值，两侧读法并列，不替任一侧下「匹配/无法匹配」的判定。
        # REV-04 全文补充（2026-10-07 主线收尾）：上稿仍以「相差 X pp + Bull/Bear
        # 方向读法」呈现——两读数是不同变量/时间假设（永续模型条件读数 vs 有限
        # 历史区间已发生增速），差值不可作为分歧幅度或方向依据。改为分别列读数
        # 与不可直接比较的原因（不再输出差值）。
        lines.append(
            f"{divergence_count}. **[隐含增长读数 vs 历史增速读数（口径不同，不可直接比较）]**："
            f"隐含增长 g_implied {g_pct:.2f}% 是**条件模型读数**（取 r 与 PE 假设、永续口径）；"
            f"实际{ref_label} {ref_cagr:+.2f}% 是**有限历史区间的已发生增速**——两者变量与"
            "时间假设不同，不可直接相减、换算或读作「高估/低估」分歧；须分别核查"
            "g 读数的假设（r、永续、收益分配）与该历史增速的可持续性。"
        )
    # divergence: northbound vs moneyflow (if we haven't hit 2)
    m_v = mf_net
    if divergence_count < 2 and flow_direction_relation(nb_v, m_v) == "divergence":
        divergence_count += 1
        bull_direction = "净流入" if nb_v > 0 else "净流出"
        bear_direction = "净流入" if m_v > 0 else "净流出"
        lines.append(
            f"{divergence_count}. **[资金流向背离]**：Bull 关注北向 {_fmt_v2(nb_v)} "
            f"（{bull_direction}），认为外资流入是正面信号；Bear 关注全档资金 "
            f"{_fmt_v2(m_v)}（{bear_direction}），认为内资撤离是预警。"
        )
    if divergence_count == 0:
        lines.append("1. 关键变量数据不足，暂无法提炼定量分歧点 [来源: 多维度缺口]")
    lines.append("")

    # ── 5d. 预期差 — unchanged ──────────────────────────
    lines.append("### 5d. 预期差")
    if ig.get("rf_is_default"):
        _rf_note = f"（{ig['rf_note']}）" if ig.get("rf_note") else ""
        lines.append(
            f"- 无风险利率采用默认假设{_rf_note}，暂停隐含增长比较和方向判断；"
            "须补同估值时点的实际利率。[来源: market_structure.erp 缺口]")
    elif ig.get("rf_is_wrong_currency"):
        lines.append(
            f"- ⚠️ 无风险利率仅有美元口径（{ig.get('rf_label') or '美债 10Y'}），"
            "与 A 股折现率币种不一致——暂停隐含增长比较和方向判断；"
            "须补同币种人民币利率。[来源: market_structure.erp.cn10y 不可得]"
        )
    elif ig.get("rf_is_currency_unconfirmed"):
        lines.append(
            f"- ⚠️ 无风险利率来源/币种未确认（{ig.get('rf_label') or '来源未知'}）——"
            "无法确认与 A 股折现率同币种，暂停隐含增长比较和方向判断；"
            "须补带来源标注的人民币利率。[来源: market_structure.erp.y10_source 缺口]"
        )
    elif ig.get("g_implied") is not None:
        g_pct = ig["g_implied"] * 100
        r_label = f"{ig.get('r', 0) * 100:.2f}%"
        lines.append(
            f"- 市场隐含增长率 g_implied ≈ **{g_pct:.2f}%**（PE {ig.get('pe')}x，"
            f"r={r_label}）[来源: lib.valuation.implied_growth / 模块 4 D-③]"
        )
        if "g_band_up" in ig:
            lines.append(
                f"- g_implied 敏感性带（r±1pp）：{ig['g_band_down'] * 100:.2f}% ~ "
                f"{ig['g_band_up'] * 100:.2f}%（与模块 4 D-③ 同源）"
            )
        if ref_cagr is not None and ref_label:
            # REV-04（2026-10-07 主线收尾，全文补充）：原「接近＝定价大致反映
            # 历史增长」「差距 → 定价偏乐观/偏悲观」把两读数读作定价裁决；上一稿
            # 仍输出差值/相对差（含「相对 76.8%」）。现分别列两个读数与不可直接
            # 比较的原因——**不输出差值/相对差**，不作方向裁决（与模块 4 D-③ 同口径）。
            lines.append(
                f"- 历史增速读数（有限历史区间）：实际{ref_label} **{ref_cagr:+.2f}%**"
                "（已发生事实）[来源: financials CAGR vs D-③]"
            )
            lines.append(
                "- 两者不可直接比较：g_implied 为条件模型读数（永续口径，取 r、"
                "ERP 与 PE 假设），历史 CAGR 为有限区间已发生增速——变量与时间假设"
                "不同，差值不指示定价悲观/乐观或高估/低估；须分别核查模型假设与"
                "增长可持续性。"
            )
        else:
            lines.append("- 实际 CAGR 不可得，仅呈现 g_implied 供与模块 4 D-③ 对照 [来源: financials 缺口]")
        if ig.get("warning"):
            lines.append(f"- ⚠️ {ig['warning']}")
    else:
        lines.append("- PE 或国债收益率不可得，预期差计算跳过（详见模块 4 D-③） [来源: valuation/erp 缺口]")
    if pb_pct is not None and pe_pct is not None:
        if (pe_pct >= 70 and pb_pct < 50) or (pe_pct <= 30 and pb_pct >= 50):
            lines.append("")
            lines.append(
                _cv(
                    "divergence", "CV-6", "PE 分位 vs PB 分位（分歧视角）",
                    f"PE 分位 {pe_pct:.1f}%{_pct_median_suffix(pe_med)}"
                    f" 与 PB 分位 {pb_pct:.1f}%{_pct_median_suffix(_pb_med5)} 方向不一致",
                    "中",
                )
            )
    lines.append("")
    if _bear_shortfall_note:
        lines.append(_bear_shortfall_note)
        lines.append("")
    lines.append("🔍 **待独立验证:** 逻辑链为数据驱动的叙事框架，非方向判断；预期差须与财报 PDF 交叉核对。")
    return "\n".join(lines)


# --- _generate_custom_unknowns ---
def _generate_custom_unknowns(
    collection: dict, dims: dict[str, dict], val_cache: dict | None = None,
) -> list[tuple[str, str]]:
    """v0.1.8 A-3: 根据标的行业/估值历史位置/内部人行为特征生成定制化待验证问题。

    返回 `(问题, 为什么重要)` 元组列表；规则命中的数据字段不可得时跳过该规则，
    不编造问题所需的数据支撑（AGENTS.md 约束 3）。

    val_cache 由 _section_risk_uncertainty 透传，与报告其他模块共享分位缓存，
    避免全量重算 5 年 PE/PB/PS 分位（此前传 None 每次都重算）。
    """
    result: list[tuple[str, str]] = []
    if not isinstance(dims, dict):
        return result

    # 规则 1: 行业关键词匹配（v0.2.3: 从 industry 模块动态获取）
    basic = _get_dim_data(dims, "basic_info")
    industry_name = ""
    if isinstance(basic, dict):
        industry_name = str(basic.get("industry", "") or basic.get("行业", "") or "")
    if industry_name:
        try:
            from lib.industry import get_unknown_rules
            rules = get_unknown_rules(industry_name)
            for question, why in rules:
                result.append((question, why))
        except Exception:
            # fallback: 保留旧版硬编码规则的兼容性
            for keywords, question, why in _INDUSTRY_CUSTOM_UNKNOWN_RULES:
                if any(kw in industry_name for kw in keywords):
                    result.append((question, why))
                    break  # 仅取首个匹配的行业规则

    # 规则 2: PE 历史位置极端值
    try:
        pe_pct, _pb_pct, _zone = _v3_valuation_percentiles(dims, val_cache)
    except Exception:
        pe_pct = None
    if pe_pct is not None:
        if pe_pct > 90:
            result.append((
                f"当前估值隐含增速能否兑现：PE 历史位置已达 {pe_pct:.1f}%（>90%），"
                "市场定价隐含的增长预期是否有具体订单/产能落地依据支撑？",
                "历史高位定价对增长不及预期的敏感度更高，需要独立验证市场隐含增速的合理性，"
                "而非仅依赖历史位置数字本身下结论。",
            ))
        elif pe_pct < 10:
            result.append((
                f"低估值历史位置是否反映真实基本面恶化：PE 历史位置仅 {pe_pct:.1f}%（<10%），"
                "是短期情绪压制还是盈利模式已发生结构性变化？",
                "极低历史位置可能对应周期底部或基本面持续恶化两种截然不同的情形，"
                "仅靠估值位置无法区分，需结合订单/现金流等一手信息独立核实。",
            ))

    # 规则 3: 内部人一致性信号极端值
    holder_changes = dims.get("holder_changes") or {}
    try:
        from lib.scoring import insider_signal

        signal = insider_signal(holder_changes)
    except Exception:
        signal = "数据不足"
    if signal == "强负向":
        result.append((
            "内部人集中减持后的资金用途与后续动向：近 12 月已披露的多主体减持是否有后续增持/回购计划？",
            "多主体同向减持是行为事实但动机不明确（可能是个人资金需求，也可能反映对公司前景的判断），"
            "需要结合后续公告与管理层表态独立验证，避免单凭减持行为得出方向性结论。",
        ))

    return result


# --- _section_risk_uncertainty ---
def _section_risk_uncertainty(
    collection: dict,
    symbol: str,
    dims: dict[str, dict],
    market_structure: dict,
    risk_data: dict[str, Any],
    *,
    val_cache: dict | None = None,
) -> str:
    """模块 7：三层结构风险信号表 + Known Unknowns。

    三层结构：
      1. 报表风险（Financial Statement）— category = "financial"
      2. 商业风险（Business / Operational）— category = "business"
      3. 市场风险（Market / Technical）— category = "market"

    每条风险带触发条件（detail）、严重度、时间窗口。
    输出中禁止出现"崩溃"和"崩盘"。
    """
    cat_titles = {
        "financial": "### 报表风险（Financial Statement）",
        "business": "### 商业风险（Business / Operational）",
        "market": "### 市场风险（Market / Technical）",
    }
    status_labels = {
        "triggered": "已触发",
        "clear": "未触发",
        "insufficient_data": "数据不足",
        "pending_agent": "待 Agent",
    }
    # 根据严重度推导时间窗口参考
    _TIME_WINDOW_MAP = {"高": "1-3 个月", "中": "3-6 个月", "低": "6-12 个月", "参考": "视条件触发"}

    # LAW 17: 构建含风险统计数据的标题
    # 覆盖总数取自 risk_scanner 返回结构 coverage["total"]（当前 17，随扫描器演变），
    # 不硬编码幻数（code-review: 分母 17 硬编码缺陷）。
    coverage = (risk_data.get("coverage") or {}) if isinstance(risk_data, dict) else {}
    risk_signals_n = coverage.get("auto", 0)
    risk_total_n = coverage.get("total") or risk_signals_n
    triggered_n = risk_data.get("triggered_count", 0) if isinstance(risk_data, dict) else 0
    title_suffix = f"触发 {triggered_n}/{risk_signals_n} 项风险信号" if risk_signals_n else "风险与不确定性"
    judgment = f"自动判定覆盖 {risk_signals_n}/{risk_total_n} 信号，当前触发 {triggered_n} 项，详见下方三层风险结构。" if risk_signals_n else "以下为三层风险信号与已知未知分析。"

    lines = [f"## 7. {title_suffix}", ""]
    lines.append(f"**结论：** {judgment}")
    lines.append("")
    auto_n = coverage.get("auto", 0)
    total_n = coverage.get("total") or auto_n
    lines.append(
        f"自动判定覆盖：**{auto_n}/{total_n}** 信号；"
        f"当前触发 **{risk_data.get('triggered_count', 0)}** 项。"
    )
    lines.append("")

    # 将信号按 category 分组为三层
    categories_order = ["financial", "business", "market"]
    grouped: dict[str, list[dict]] = {c: [] for c in categories_order}
    for sig in risk_data.get("signals") or []:
        cat = sig.get("category", "")
        if cat in grouped:
            grouped[cat].append(sig)
        else:
            # fallback — unknown category in a catch-all bucket
            grouped.setdefault("other", []).append(sig)

    for cat in categories_order:
        sigs = grouped.get(cat, [])
        if not sigs:
            continue
        lines.append(cat_titles[cat])
        lines.append("")
        lines.append("| 信号 | 状态 | 严重度 | 时间窗口 | 说明 |")
        lines.append("|------|------|--------|---------|------|")
        for sig in sigs:
            name = str(sig.get("name", "?"))
            raw_status = sig.get("status", "")
            status = status_labels.get(raw_status, raw_status)
            sev_raw = sig.get("severity")
            sev = str(sev_raw) if sev_raw else "—"
            triggered = sig.get("triggered", False)
            raw_detail = str(sig.get("detail", "")).replace("|", "/")

            # 状态图标：已触发用 ⚠️ 标注（非 pass/fail 语义）
            if raw_status == "triggered":
                status_display = f"⚠️ {status}"
            else:
                status_display = status

            # 时间窗口
            tw = _TIME_WINDOW_MAP.get(sev, "—") if triggered else "—"

            # 说明列：触发时展示 detail，否则 "—"
            detail_display = raw_detail if triggered or raw_status in ("insufficient_data", "pending_agent") else "—"

            lines.append(f"| {name} | {status_display} | {sev} | {tw} | {detail_display} |")
        lines.append("")

    # 处理 "other" category（如有）
    other_sigs = grouped.get("other", [])
    if other_sigs:
        lines.append("### 其他风险信号")
        lines.append("")
        lines.append("| 信号 | 状态 | 严重度 | 时间窗口 | 说明 |")
        lines.append("|------|------|--------|---------|------|")
        for sig in other_sigs:
            name = str(sig.get("name", "?"))
            raw_status = sig.get("status", "")
            status = status_labels.get(raw_status, raw_status)
            sev = str(sig.get("severity", "")) or "—"
            triggered = sig.get("triggered", False)
            raw_detail = str(sig.get("detail", "")).replace("|", "/")
            status_display = f"⚠️ {status}" if raw_status == "triggered" else status
            tw = _TIME_WINDOW_MAP.get(sev, "—") if triggered else "—"
            detail_display = raw_detail if triggered or raw_status in ("insufficient_data", "pending_agent") else "—"
            lines.append(f"| {name} | {status_display} | {sev} | {tw} | {detail_display} |")
        lines.append("")

    lines.append("### Known Unknowns（已知未知项）")
    lines.append("")
    lines.append("已知未知项（当前全市场在此处处于「盲飞」状态）：")
    _KNOWN_UNKNOWN_SLOTS = [
        ("订单可见度", "当前无公开订单披露，依赖产业链调研"),
        ("技术路线时间表", "关键技术验证节点时间窗口待独立核实"),
        ("政策/贸易变量", "相关政策的不确定时间窗口"),
    ]
    slot_idx = 0
    for slot_idx, (slot_name, default_hint) in enumerate(_KNOWN_UNKNOWN_SLOTS, 1):
        lines.append(f"{slot_idx}. **{slot_name}：** {default_hint}")

    # ---- v0.1.8 A-3: 标的定制化待验证问题 ----
    custom_unknowns = _generate_custom_unknowns(collection, dims, val_cache=val_cache)
    for question, why_it_matters in custom_unknowns:
        slot_idx += 1
        lines.append(f"{slot_idx}. **{question}** — {why_it_matters}")

    scanner_unknowns = risk_data.get("known_unknowns") or []
    if scanner_unknowns:
        slot_idx += 1
        lines.append(f"{slot_idx}. **扫描器补充：** " + "；".join(scanner_unknowns[:3]))

    # Governance events cross-reference
    events_all = collection.get("events") or []
    if events_all and isinstance(events_all, list):
        gov_types = {"litigation", "st_risk"}
        gov_events = [
            e for e in events_all
            if str(e.get("type", "")).lower() in gov_types
        ]
        if gov_events:
            gov_lines = []
            for ge in gov_events[:5]:
                gdate = str(ge.get("date", ""))
                gtitle = str(ge.get("title", ""))
                if len(gtitle) > 60:
                    gtitle = gtitle[:57] + "..."
                gov_lines.append(f"{gdate} {gtitle}")
            if gov_lines:
                slot_idx += 1
                lines.append(f"{slot_idx}. **近期治理事件:** {'；'.join(gov_lines)}")

    lines.append("")
    lines.append(
        _evidence_conclusion_block(
            f"{symbol} 风险扫描呈现报表/商业/市场三层定量信号",
            [
                # auto ≥ total-2（原 17 中 ≥15）≈ 自动判定接近全覆盖；阈值随 total 缩放
                (
                    "✅" if auto_n >= max(total_n - 2, 0) else "⚠️",
                    f"自动判定 {auto_n}/{total_n} 项",
                ),
                (
                    "⚠️" if risk_data.get("triggered_count", 0) > 0 else "✅",
                    f"触发 {risk_data.get('triggered_count', 0)} 项定量风险信号",
                ),
            ],
        )
    )
    lines.append("")
    lines.append("🔍 **待独立验证:** 商业类与客户集中度等信号需结合年报附注与 WebSearch 定性补充。")

    # 禁令检查：确保输出中不含"崩溃"或"崩盘"
    output = "\n".join(lines)
    for banned_word in ("崩溃", "崩盘"):
        if banned_word in output:
            output = output.replace(banned_word, "**违规词**")
    return output


# --- _section_left_right_probability ---
def _section_left_right_probability(
    collection: dict, symbol: str, dims: dict[str, dict], market_structure: dict,
    *, val_cache: dict | None = None,
) -> str:
    # LAW 17: 构建含数据的标题
    pe_pct, pb_pct, _ = _v3_valuation_percentiles(dims, val_cache)
    pe_med6, _pb_med6 = _pct_medians(val_cache, dims)
    pe_s = f"PE {pe_pct:.1f}% 分位{_pct_median_suffix(pe_med6)}" if pe_pct is not None else ""
    title_suffix = f"左/右概率判断 · {pe_s}" if pe_s else "左侧/右侧概率判断"
    judgment = f"基于 {pe_s} 的综合位置评估，左/右概率见下方分析。" if pe_s else "左侧/右侧概率的综合评估，详见下方。"

    lines = [f"## 6. {title_suffix}", ""]
    lines.append(f"**结论：** {judgment}")
    lines.append("")
    lines.append("### 当前趋势位置（描述性参考，非单一结论）")
    kline = _get_dim_data(dims, "kline")
    # 计算一次技术指标，后续三处复用（避免 3x compute() 冗余）
    trend_label = ""
    tech: dict = {}
    if kline and isinstance(kline, list):
        tech = compute(sort_kline_asc(kline))
        if "error" not in tech:
            trend_label = tech["trend"]["alignment"].get("trend_label", "")
            lines.append(f"- **技术结构:** {trend_label}")
    lines.append("- **阶段对照（均未选定，仅供概率权重参考）:**")
    lines.append(f"  {_v3_trend_stage_hints(trend_label)}")
    lines.append("")
    lines.append("### 左侧概率的主要支撑依据")
    left_items: list[str] = []
    if pe_pct is not None and pe_pct < ZONE_LOW_THRESHOLD:
        left_items.append(f"① PE 历史位置偏低（{pe_pct:.1f}%），证据强度：⚠️")
    erp = market_structure.get("erp")
    if erp and erp.get("percentile_5y") is not None and erp["percentile_5y"] >= 70:
        left_items.append(f"② ERP 5年区间位置偏高（{erp['percentile_5y']}%），证据强度：⚠️")
    if not left_items:
        # 不写纯哨兵句：哨兵只能靠措辞躲过 QC 的 completion-empty-basis 判定，
        # 而「这一节到底有没有依据」应由**信息量**决定。这里给出实测值与阈值，
        # 读者知道差多少，门禁也按「有实质内容」正确放行。
        _pe_s = (f"PE 分位 {pe_pct:.1f}%{_pct_median_inline(pe_med6)}"
                 if pe_pct is not None else "PE 分位不可得")
        _erp_p = erp.get("percentile_5y") if isinstance(erp, dict) else None
        _erp_s = f"ERP 5年分位 {_erp_p}%" if _erp_p is not None else "ERP 5年分位不可得"
        left_items.append(
            f"① 左侧指标均未达阈：{_pe_s}（阈值 <{ZONE_LOW_THRESHOLD:.0f}%）、"
            f"{_erp_s}（阈值 ≥70%），证据强度：❓"
        )
    # 修复：left_items 原先直到「右侧」标题之后才写入，导致「左侧」节恒为空、
    # 内容全部落到「右侧」标题之下（qc completion-empty-basis 因此恒 FAIL）。
    # 此处紧接左侧标题写入，右侧同理。
    lines.extend(left_items)
    lines.append("")
    lines.append("### 右侧概率的主要支撑依据")
    right_items: list[str] = []
    if tech and "error" not in tech:
        label = tech["trend"]["alignment"].get("trend_label", "")
        if "多头" in label:
            right_items.append(f"① MA 多头排列（{label}），证据强度：⚠️")
        macd = tech["momentum"]["macd"]
        if macd.get("available"):
            right_items.append(f"② MACD DIF={macd.get('dif')} DEA={macd.get('dea')}，证据强度：❓")
    sw = market_structure.get("sw_index")
    if sw and sw.get("stock_vs_industry_pct") is not None and sw["stock_vs_industry_pct"] > 0:
        # R15（round-7）：相对涨跌为读数，不映射为「主动配置/未来优势」。
        right_items.append(
            f"③ 个股近 20 日相对行业超额 {sw['stock_vs_industry_pct']:+.2f}%"
            "（相对涨跌读数），证据强度：⚠️")
    # P1d：右侧趋势延续信号组合（满足 ≥2/3 视为强化）
    continuation_hits: list[str] = []
    fin_lr = _get_dim_data(dims, "financials")
    if fin_lr and isinstance(fin_lr, list):
        # 单季同比口径（累计差分 + 去年同期对齐，P1-1 v0.2.7）：此前取
        # 相邻报告期累计值相除标为「同比」，对同比/环比都不诚实
        # （600176 +111.3% 实为累计序贯变化，真值 Q2 单季同比 +26.9%）。
        rev_yoy_lr = _revenue_single_q_yoy_from_rows(fin_lr)
        if rev_yoy_lr is not None and rev_yoy_lr > 100:
            continuation_hits.append(f"季度营收同比 {rev_yoy_lr:+.1f}%（>100%）")
    if tech and "error" not in tech:
        # 实际键：trend['slope']['60']（slope 为 {str(p): float|None}）——
        # 曾读取不存在的 trend['ma60'],MA60 信号永不触发、分母虚报（code-review
        # 第五轮）。后期斜率可能为 None（数据不足),仅正值计数。
        ma60_slope = (tech.get("trend") or {}).get("slope", {}).get("60")
        if ma60_slope is not None and ma60_slope > 0:
            continuation_hits.append(f"MA60 斜率为正（{ma60_slope:+.2f}%/期）")
    mf_lr = market_structure.get("moneyflow") or {}
    nb_lr = market_structure.get("northbound") or {}
    _mf_raw = mf_lr.get("net_sum_10d")
    if _mf_raw is None:
        _mf_raw = nb_lr.get("net_sum_10d")
    mf10 = _safe_num(_mf_raw)
    if mf10 is not None and mf10 > 0:
        continuation_hits.append(f"全档资金/北向近10日净流入 {_fmt_v2(mf10)}")
    if len(continuation_hits) >= 2:
        right_items.append(
            f"④ 趋势延续信号组合 {len(continuation_hits)}/3 项："
            + "；".join(continuation_hits) + "，证据强度：⚠️"
        )
    if not right_items:
        # 不给纯哨兵句（v0.3.0 A7）：哨兵只能靠措辞躲过 QC 的 completion-empty-basis
        # 判定，而「这一节到底有没有依据」应由**信息量**决定。照左侧同款给出各项
        # 实测值与阈值——读者知道差多少，门禁也按「有实质内容」正确放行。
        # 左侧未改写前右侧单独告警，同数据下左右不对称。
        if tech and "error" not in tech:
            _ma_s = f"MA 排列 {label or '无明确多头结构'}"
            _macd_s = (f"MACD DIF={macd.get('dif')} DEA={macd.get('dea')}"
                       if macd.get("available") else "MACD 不可得")
        else:
            _ma_s, _macd_s = "MA 排列不可得", "MACD 不可得"
        _sw_p = sw.get("stock_vs_industry_pct") if isinstance(sw, dict) else None
        _sw_s = (f"个股相对行业 {_sw_p:+.2f}%" if _sw_p is not None
                 else "个股相对行业不可得")
        right_items.append(
            f"① 右侧指标均未达阈：{_ma_s}（阈值：出现多头排列）、{_macd_s}"
            f"（阈值：可计算）、{_sw_s}（阈值 >0%）、趋势延续信号组合 "
            f"{len(continuation_hits)}/3 项（阈值 ≥2 项），证据强度：❓"
        )

    prob = ProbabilityStructure(
        left_items=left_items,
        right_items=right_items,
        trigger_conditions=[
            "| 下季财报核心指标方向变化 | 催化剂 | 1-3 个月 | 基本面叙事可能重构 |",
            "| 行业政策/竞争格局事件 | 风险事件 | 不确定 | 行业相对强弱或改变 |",
            "| 均线/MACD 结构破坏 | 技术 | 短期 | 趋势描述需更新 |",
        ],
        watch_nodes=[
            "| 下季度财报期 | 业绩公布 | 净利润同比、经营现金流 |",
        ],
    )
    lines.extend(prob.right_items)
    lines.append("")
    lines.append("### 走势转变的触发条件")
    lines.append("| 触发条件 | 类型 | 时间窗口 | 影响 |")
    lines.append("|---------|------|---------|------|")
    lines.extend(prob.trigger_conditions)
    lines.append("")
    lines.append("### 下一个重要观察节点")
    lines.append("| 时间 | 事件 | 关注指标 |")
    lines.append("|------|------|---------|")
    lines.extend(prob.watch_nodes)
    mf_net, mf_key = resolve_moneyflow(market_structure.get("moneyflow"))
    pe_pct_lr, _, _ = _v3_valuation_percentiles(dims, val_cache)
    _pe_med_lr, _ = _pct_medians(val_cache, dims)
    cv7_lr = _v3_cv7_block(pe_pct_lr, mf_net, _pe_med_lr)
    if cv7_lr:
        lines.append("")
        lines.append("### 估值-资金交叉验证（左/右权重参考）")
        lines.append(cv7_lr)
    pcr_for_cv = market_structure.get("put_call_ratio")
    if pcr_for_cv and not pcr_is_current_for_snapshot(pcr_for_cv, collection):
        lines.append("")
        lines.append(
            f"⚠️ PCR 最新样本 {pcr_for_cv.get('current_date') or '日期未封存'}，"
            "未纳入当期情绪交叉验证。"
        )
    elif pcr_for_cv and pcr_for_cv.get("percentile_5y") is None:
        lines.append("")
        lines.append("⚠️ PCR 五年采样不完整，未纳入 CV-8 的同窗口交叉验证。")
    cv8_lr = _v3_cv8_block(
        market_structure.get("erp"),
        pcr_for_cv,
        market_structure.get("short_margin"),
        collection=collection,
    )
    if cv8_lr:
        lines.append("")
        lines.append(cv8_lr)
    lines.append("")
    lines.append("🔍 **待独立验证:** 本节呈现概率结构与支持依据，不构成位置判断。")
    return "\n".join(lines)
