"""三层风险扫描：报表 / 商业 / 市场共 17 个定量信号。

纯函数，无 API 调用；不输出买卖建议。
"""

from __future__ import annotations

from typing import Any

from lib.financials import dedupe_by_end_date, find_yoy_row, normalize_end_date
from lib.nums import ONE_PER_YI, coalesce_field, safe_float
from lib.technical import compute, rsi_series, sort_kline_asc


def _fin(rows: list[dict]) -> list[dict]:
    """财务行按报告期升序，ann_date 为次要排序键；同报告期修订行先去重（C1-a）。"""
    return dedupe_by_end_date(sorted(
        sort_kline_asc(rows),
        key=lambda r: (
            str(r.get("trade_date") or r.get("end_date", "")),
            str(r.get("ann_date", "")),
        ),
    ))


def _ocf(row: dict) -> float | None:
    return coalesce_field(row, "n_cashflow_act", "ocf")


def _signal(
    id: str,
    name: str,
    category: str,
    *,
    triggered: bool,
    severity: str | None,
    detail: str,
    auto: bool,
    status: str | None = None,
) -> dict[str, Any]:
    if status is None:
        status = "triggered" if triggered else "clear"
    return {
        "id": id,
        "name": name,
        "category": category,
        "triggered": triggered,
        "severity": severity if triggered else None,
        "detail": detail,
        "auto": auto,
        "status": status,
    }


def scan_financial_risks(
    financials: list[dict],
    *,
    industry_median_debt: float | None = None,
) -> list[dict]:
    """报表风险 7 信号。"""
    rows = _fin(financials or [])
    signals: list[dict] = []

    # 1 现金流持续为负
    if len(rows) >= 2:
        q1, q2 = rows[-2], rows[-1]
        o1, o2 = _ocf(q1), _ocf(q2)
        trig = o1 is not None and o2 is not None and o1 < 0 and o2 < 0
        detail = (
            f"近两期经营现金流均为负（{q1.get('end_date')}: {o1:.0f}，"
            f"{q2.get('end_date')}: {o2:.0f}）"
            if trig
            else "近两期经营现金流未连续为负"
        )
    else:
        trig, detail = False, "财务期数不足 2 期，无法判断连续季度现金流"
    signals.append(_signal("cashflow_negative", "现金流持续为负", "financial",
                             triggered=trig, severity="高", detail=detail, auto=True))

    # 2 利润质量低（连续 2 年 OCF/净利润 < 0.6）
    # C1-a：只收年报行——某年只有 Q1/半年累计行时，累计口径会被当整年比值使用。
    by_year: dict[str, dict] = {}
    for r in rows:
        ed = normalize_end_date(str(r.get("end_date") or ""))
        if len(ed) == 8 and ed.endswith("1231"):
            by_year[ed[:4]] = r
    years = sorted(by_year)[-2:]
    qual_trig = False
    qual_parts: list[str] = []
    low_flags: list[bool] = []
    if len(years) == 2:
        for y in years:
            r = by_year[y]
            ocf = _ocf(r)
            np_v = coalesce_field(r, "n_income_attr_p", "net_profit", "netprofit")
            np_label = "归母净利润" if safe_float(r.get("n_income_attr_p")) is not None else "净利润"
            if ocf is not None and np_v is not None and np_v > 0:
                ratio = ocf / np_v
                qual_parts.append(f"{y}: OCF/{np_label}={ratio:.2f}")
                low_flags.append(ratio < 0.6)
        qual_trig = len(low_flags) == 2 and all(low_flags)
        detail = "覆盖关系：" + "；".join(qual_parts) if qual_parts else "缺少 OCF/净利润字段"
        if not qual_trig and qual_parts:
            detail += "（未连续 2 年均低于 0.6）"
    else:
        detail = "年度财务数据不足 2 年"
    signals.append(_signal("profit_quality_low", "利润质量低", "financial",
                             triggered=qual_trig, severity="中", detail=detail, auto=True))

    # 3–5 应收 / 存货 / 扣非
    # 同比必须限定**相同报告期类型**（Q1 对 Q1、年报对年报）：
    # fina_indicator 的 revenue 为累计 YTD 口径，相邻行（如 2026Q1 累计 vs
    # 2025 年报）直接相除会得到 ~-75% 的伪同比 → 应收/存货扩张信号几乎每轮
    # 误触发。用 find_yoy_row 取去年同期同类型行；不可比时标不可得/跳过，不误报。
    latest = rows[-1] if rows else {}
    yoy_row = find_yoy_row(rows, latest) if latest else None
    if yoy_row is not None:
        rev_cur = safe_float(latest.get("revenue"))
        rev_yoy = safe_float(yoy_row.get("revenue"))
        rev_g = ((rev_cur - rev_yoy) / rev_yoy * 100) if rev_cur is not None and rev_yoy and rev_yoy > 0 else None
        rev_base = f"（同比基期 {yoy_row.get('end_date')}）"
    else:
        rev_cur, rev_g = None, None
        rev_base = (f"（{latest.get('end_date')} 无去年同期可比行）" if latest
                    else "（无财务数据）")

    ar_cur = safe_float(latest.get("accounts_receiv") or latest.get("ar"))
    ar_yoy = safe_float(yoy_row.get("accounts_receiv") or yoy_row.get("ar")) if yoy_row else None
    if ar_cur is not None and ar_yoy is not None and ar_yoy > 0 and rev_g is not None:
        ar_g = (ar_cur - ar_yoy) / ar_yoy * 100
        ar_trig = ar_g > rev_g * 1.5
        ar_status = "triggered" if ar_trig else "clear"
        ar_detail = f"应收同比 {ar_g:+.1f}% vs 营收同比 {rev_g:+.1f}%{rev_base}"
    else:
        ar_trig, ar_detail, ar_status = False, f"应收同比不可比或字段不足{rev_base}", "insufficient_data"
    signals.append(_signal("receivable_expansion", "应收扩张异常", "financial",
                             triggered=ar_trig, severity="中", detail=ar_detail, auto=True,
                             status=ar_status))

    inv_cur = safe_float(latest.get("inventories") or latest.get("inventory"))
    inv_yoy = safe_float(yoy_row.get("inventories") or yoy_row.get("inventory")) if yoy_row else None
    if inv_cur is not None and inv_yoy is not None and inv_yoy > 0 and rev_g is not None:
        inv_g = (inv_cur - inv_yoy) / inv_yoy * 100
        inv_trig = inv_g > rev_g * 1.5
        inv_status = "triggered" if inv_trig else "clear"
        inv_detail = f"存货同比 {inv_g:+.1f}% vs 营收同比 {rev_g:+.1f}%{rev_base}"
    else:
        inv_trig, inv_detail, inv_status = False, f"存货同比不可比或字段不足{rev_base}", "insufficient_data"
    signals.append(_signal("inventory_expansion", "存货扩张异常", "financial",
                             triggered=inv_trig, severity="中", detail=inv_detail, auto=True,
                             status=inv_status))

    pd_v = safe_float(latest.get("profit_dedt"))
    np_v = coalesce_field(latest, "n_income_attr_p", "net_profit", "netprofit")
    np_label = "归母净利润" if safe_float(latest.get("n_income_attr_p")) is not None else "净利润"
    if pd_v is not None and np_v is not None and np_v > 0:
        ratio = pd_v / np_v
        ded_trig = ratio < 0.7
        ded_detail = f"扣非/{np_label} = {ratio:.2f}（{latest.get('end_date')}）"
    else:
        ded_trig, ded_detail = False, "扣非或净利润字段不足"
    signals.append(_signal("deducted_profit_divergence", "扣非大幅背离", "financial",
                             triggered=ded_trig, severity="中", detail=ded_detail, auto=True))

    # 6 负债率升高（连续 2 年上升且超行业中位数 +10pp）
    debt_years = [(y, safe_float(by_year[y].get("debt_to_assets"))) for y in sorted(by_year)]
    debt_years = [(y, d) for y, d in debt_years if d is not None]
    debt_trig = False
    if len(debt_years) >= 2:
        (y0, d0), (y1, d1) = debt_years[-2], debt_years[-1]
        rising = d0 < d1
        above_ind = industry_median_debt is not None and d1 > industry_median_debt + 10
        debt_trig = rising and above_ind
        debt_detail = (
            f"资产负债率 {y0}→{y1}: {d0:.1f}%→{d1:.1f}%"
            f"{'' if industry_median_debt is None else f'；行业中位数 {industry_median_debt:.1f}%+10pp'}"
        )
        if rising and not above_ind and industry_median_debt is not None:
            debt_detail += f"（未超行业中位数+10pp，当前 {d1:.1f}%）"
        elif rising and industry_median_debt is None:
            debt_detail += "（行业中位数不可得，无法判定是否超阈值）"
    else:
        debt_detail = "负债率年度数据不足 2 年"
    signals.append(_signal("debt_ratio_rising", "负债率升高", "financial",
                             triggered=debt_trig, severity="中", detail=debt_detail, auto=True))

    # 7 利息保障弱
    ebit = safe_float(latest.get("ebit"))
    int_exp = coalesce_field(latest, "int_exp", "fin_exp_int_exp", "interest_expense", "interestexpense")
    if ebit is not None and int_exp is not None and int_exp > 0:
        cov = ebit / int_exp
        int_trig = cov < 2
        int_detail = f"利息保障倍数 = {cov:.2f}（EBIT {ebit:.0f} / 利息 {int_exp:.0f}）"
    elif int_exp is not None and int_exp <= 0:
        int_trig, int_detail = False, "利息支出为零或缺失，利息保障倍数不适用"
    else:
        int_trig, int_detail = False, "EBIT 或利息支出字段不足"
    signals.append(_signal("interest_coverage_weak", "利息保障弱", "financial",
                             triggered=int_trig, severity="高", detail=int_detail, auto=True))

    return signals


def scan_business_risks(
    financials: list[dict],
    industry: dict | None,
) -> list[dict]:
    """商业风险 4 信号（部分需 Agent 补充）。"""
    rows = _fin(financials or [])
    industry = industry or {}
    signals: list[dict] = []

    # 8 毛利率下降
    from lib.financials import gross_margin_annual_series

    annual = gross_margin_annual_series(rows)
    gm_trig = False
    if len(annual) >= 2:
        (_, m0), (_, m1) = annual[-2], annual[-1]
        gm_trig = m0 > m1 and (m0 - m1) > 3
        # R23：序列仅含年报行；标题/字段明确年报口径，避免把 9M 累计当年度。
        gm_detail = (f"毛利率年报口径 {annual[-2][0]}→{annual[-1][0]}: "
                     f"{m0:.2f}%→{m1:.2f}%")
    else:
        gm_detail = "毛利率年报不足 2 年（季报/半年报不冒充年度）"
    signals.append(_signal("gross_margin_decline", "毛利率下降", "business",
                             triggered=gm_trig, severity="中", detail=gm_detail, auto=True))

    # 9 竞争加剧（同行毛利率普降，需 industry_peers 趋势字段）
    peers = industry.get("peers") or []
    trends = [p.get("gross_margin_trend") for p in peers if p.get("gross_margin_trend")]
    if len(trends) >= 3:
        down_n = sum(1 for t in trends if str(t).lower() in ("down", "decline", "falling"))
        comp_trig = down_n >= max(2, int(len(trends) * 0.6))
        comp_detail = f"同行毛利率下行 {down_n}/{len(trends)} 家"
        comp_status = "triggered" if comp_trig else "clear"
    else:
        comp_trig, comp_detail, comp_status = False, "同行毛利率趋势数据不足", "insufficient_data"
    signals.append(_signal("competition_intense", "竞争加剧", "business",
                             triggered=comp_trig, severity="中", detail=comp_detail, auto=True,
                             status=comp_status))

    # 10 技术替代（引擎不判定，交 Agent）
    signals.append(_signal("tech_substitution", "技术替代", "business",
                             triggered=False, severity=None,
                             detail="需 WebSearch 验证技术路线变化与替代时间维度",
                             auto=False, status="pending_agent"))

    # 11 客户集中
    conc = None
    for src in (rows[-1] if rows else {}, industry.get("target") or {}, industry):
        conc = safe_float(
            src.get("top5_customer_ratio")
            or src.get("top5_cust_sale_pct")
            or src.get("customer_concentration")
        )
        if conc is not None:
            break
    if conc is not None:
        cust_trig = conc > 50
        cust_detail = f"前五大客户营收占比 {conc:.1f}%"
        cust_status = "triggered" if cust_trig else "clear"
    else:
        cust_trig, cust_detail, cust_status = False, "前五大客户占比数据不可得", "insufficient_data"
    signals.append(_signal("customer_concentration", "客户集中", "business",
                             triggered=cust_trig, severity="中", detail=cust_detail, auto=True,
                             status=cust_status))

    return signals


def _pe_percentile(valuation: dict | None) -> float | None:
    if not valuation:
        return None
    v = safe_float(valuation.get("pe_percentile"))
    if v is not None:
        return v
    pe = valuation.get("pe") or {}
    return safe_float(pe.get("pct"))


def _pe_median(valuation: dict | None) -> float | None:
    """PE 历史中位数——分位读数须伴随中位数（report-conventions.md §9.2 估值分位规则 3）。"""
    if not valuation:
        return None
    v = safe_float(valuation.get("pe_median"))
    if v is not None:
        return v
    pe = valuation.get("pe") or {}
    return safe_float(pe.get("median"))


def _technical_breakdown(technical: dict | None) -> tuple[bool, str]:
    if not technical or technical.get("error"):
        return False, "技术指标数据不足"
    ma = (technical.get("trend") or {}).get("ma") or {}
    close = safe_float(technical.get("latest_close"))

    def _latest(period: int) -> float | None:
        vals = ma.get(str(period), [])
        return safe_float(vals[-1]) if vals else None

    m5, m20, m60, m120 = _latest(5), _latest(20), _latest(60), _latest(120)
    if None in (close, m5, m20, m60, m120):
        return False, "MA120 或收盘价数据不足"
    bearish = m5 < m20 < m60 < m120
    below = close < m120
    trig = bearish and below
    detail = (
        f"收盘 {close:.2f} < MA120 {m120:.2f}，且 MA5<MA20<MA60<MA120"
        if trig else f"收盘 {close:.2f}，均线排列未满足破位条件"
    )
    return trig, detail


def _rsi14_streak(technical: dict | None, *, high: bool) -> tuple[bool, str]:
    series = (technical or {}).get("rsi14")
    if not series:
        return False, "RSI(14) 序列不可用"
    tail = [safe_float(v) for v in series[-3:]]
    if len(tail) < 3 or any(v is None for v in tail):
        return False, "RSI(14) 近 3 日数据不足"
    if high:
        trig = all(v > 80 for v in tail)
        label = ">80"
    else:
        trig = all(v < 20 for v in tail)
        label = "<20"
    vals = ", ".join(f"{v:.1f}" for v in tail)
    return trig, f"近 3 日 RSI(14) {vals}（连续 {label}）"


def scan_market_risks(
    valuation: dict | None,
    northbound: dict | None,
    technical: dict | None,
) -> list[dict]:
    """市场风险 6 信号。"""
    signals: list[dict] = []

    pe_pct = _pe_percentile(valuation)
    if pe_pct is not None:
        _med = _pe_median(valuation)
        _med_s = f"（中位数 {_med:.2f}x）" if _med is not None else ""
        high_trig = pe_pct >= 90
        signals.append(_signal("valuation_extreme_high", "估值极端高", "market",
                                 triggered=high_trig, severity="中",
                                 detail=f"PE 历史分位 {pe_pct:.1f}%{_med_s}（≥90%）" if high_trig
                                 else f"PE 历史分位 {pe_pct:.1f}%{_med_s}", auto=True))
        low_trig = pe_pct <= 10
        signals.append(_signal("valuation_extreme_low", "估值极端低", "market",
                                 triggered=low_trig, severity="参考",
                                 detail=f"PE 历史分位 {pe_pct:.1f}%{_med_s}（≤10%）" if low_trig
                                 else f"PE 历史分位 {pe_pct:.1f}%{_med_s}", auto=True))
    else:
        for sid, name in (("valuation_extreme_high", "估值极端高"),
                          ("valuation_extreme_low", "估值极端低")):
            signals.append(_signal(sid, name, "market", triggered=False, severity=None,
                                     detail="PE 历史分位数据不足", auto=True,
                                     status="insufficient_data"))

    nb = northbound or {}
    nb_v = safe_float(nb.get("net_sum_10d"))
    if nb_v is not None:
        nb_trig = nb_v < -500_000_000
        # R15 round-8：信号名只描述窗口读数——触发量是近 10 日累计净额，
        # 「持续流出」是对逐日形态的外推（累计和为负不代表逐日持续），旧名撤下。
        signals.append(_signal("northbound_outflow", "北向资金近 10 日净流出", "market",
                                 triggered=nb_trig, severity="低",
                                 detail=f"近 10 日北向净额 {nb_v / ONE_PER_YI:.2f} 亿元"
                                 + ("（净流出超 5 亿）" if nb_trig else ""), auto=True))
    else:
        signals.append(_signal("northbound_outflow", "北向资金近 10 日净流出", "market",
                                 triggered=False, severity=None, detail="北向资金数据不足",
                                 auto=True, status="insufficient_data"))

    br_trig, br_detail = _technical_breakdown(technical)
    if not technical or technical.get("error"):
        br_status = "insufficient_data"
    elif br_detail and ("数据不足" in br_detail or "不可用" in br_detail):
        br_status = "insufficient_data"
    else:
        br_status = "clear"
    signals.append(_signal("technical_breakdown", "技术面破位", "market",
                             triggered=br_trig, severity="低", detail=br_detail, auto=True,
                             status="triggered" if br_trig else br_status))

    os_trig, os_detail = _rsi14_streak(technical, high=False)
    rsi_ok = bool((technical or {}).get("rsi14"))
    os_status = "triggered" if os_trig else ("clear" if rsi_ok else "insufficient_data")
    signals.append(_signal("momentum_oversold", "动量超卖", "market",
                             triggered=os_trig, severity="参考", detail=os_detail, auto=True,
                             status=os_status))

    ob_trig, ob_detail = _rsi14_streak(technical, high=True)
    ob_status = "triggered" if ob_trig else ("clear" if rsi_ok else "insufficient_data")
    signals.append(_signal("momentum_overbought", "动量超买", "market",
                             triggered=ob_trig, severity="参考", detail=ob_detail, auto=True,
                             status=ob_status))

    return signals


_AGENT_UNKNOWNS: dict[str, str] = {
    "tech_substitution": "技术替代：需 WebSearch 验证技术路线变化与时间维度",
    "competition_intense": "竞争加剧：同行毛利率下行，需 Agent 补充价格战持续时间",
    "gross_margin_decline": "毛利率下降：需区分行业性下行与公司特异性",
    "customer_concentration": "客户集中：需评估大客户议价权与合同稳定性",
}


def risk_report(
    financials: list[dict],
    industry_peers: dict | None = None,
    valuation: dict | None = None,
    northbound: dict | None = None,
    kline: list[dict] | None = None,
    industry_median_debt: float | None = None,
) -> dict[str, Any]:
    """汇总 17 个风险信号 + Known Unknowns。"""
    technical: dict | None = None
    if kline:
        sorted_k = sort_kline_asc(kline)
        technical = compute(sorted_k)
        if technical and "error" not in technical:
            closes = [v for v in (safe_float(r.get("close")) for r in sorted_k) if v is not None]
            technical = {**technical, "rsi14": rsi_series(closes, 14)}

    fin_signals = scan_financial_risks(financials, industry_median_debt=industry_median_debt)
    biz_signals = scan_business_risks(financials, industry_peers)
    mkt_signals = scan_market_risks(valuation, northbound, technical)
    signals = fin_signals + biz_signals + mkt_signals

    known_unknowns: list[str] = []
    for s in signals:
        sid = s["id"]
        if s["status"] == "pending_agent":
            known_unknowns.append(_AGENT_UNKNOWNS[sid])
        elif s["status"] == "insufficient_data" and sid in ("customer_concentration", "competition_intense"):
            known_unknowns.append(f"{s['name']}：{s['detail']}")
        elif s["triggered"] and sid in _AGENT_UNKNOWNS:
            known_unknowns.append(_AGENT_UNKNOWNS[sid])

    auto_count = sum(
        1 for s in signals
        if s["auto"] and s["status"] in ("triggered", "clear", "insufficient_data")
    )

    return {
        "signals": signals,
        "triggered_count": sum(1 for s in signals if s["triggered"]),
        "known_unknowns": known_unknowns,
        "coverage": {"auto": auto_count, "total": 17},
    }


def revenue_acceleration_flag(financials: list[dict]) -> dict[str, Any]:
    """营收增速二阶变化软信号（F-4 财务关参考）。非买卖建议。"""
    rows = _fin(financials or [])
    if len(rows) < 3:
        return {"triggered": False, "detail": "财务期数不足 3 期，无法计算同比营收加速度"}

    yoy_pairs: list[tuple[dict, dict]] = []
    for row in reversed(rows):
        yoy = find_yoy_row(rows, row)
        if yoy is None:
            continue
        yoy_pairs.append((row, yoy))
        if len(yoy_pairs) == 2:
            break

    if len(yoy_pairs) < 2:
        return {"triggered": False, "detail": "缺少最近两组可比同比配对，无法计算同比营收加速度"}

    (latest, latest_yoy), (prev, prev_yoy) = yoy_pairs[0], yoy_pairs[1]
    latest_rev = safe_float(latest.get("revenue"))
    latest_yoy_rev = safe_float(latest_yoy.get("revenue"))
    prev_rev = safe_float(prev.get("revenue"))
    prev_yoy_rev = safe_float(prev_yoy.get("revenue"))
    if None in (latest_rev, latest_yoy_rev, prev_rev, prev_yoy_rev):
        return {"triggered": False, "detail": "同比配对期 revenue 字段缺失"}
    if latest_yoy_rev == 0 or prev_yoy_rev == 0:
        return {"triggered": False, "detail": "同比基期 revenue 为 0，无法计算同比营收加速度"}

    g2 = (latest_rev - latest_yoy_rev) / abs(latest_yoy_rev) * 100
    g1 = (prev_rev - prev_yoy_rev) / abs(prev_yoy_rev) * 100
    accel = g2 - g1
    triggered = abs(accel) >= 5.0
    return {
        "triggered": triggered,
        "detail": (
            "近两组同比营收增速变化 "
            f"{accel:+.1f}pp（{prev.get('end_date')}={g1:.1f}%, {latest.get('end_date')}={g2:.1f}%）"
        ),
        "accel_pp": round(accel, 2),
    }


def ocf_np_divergence_flag(financials: list[dict]) -> dict[str, Any]:
    """经营现金流 vs 净利润背离软信号（F-4 财务关参考）。"""
    rows = _fin(financials or [])
    if not rows:
        return {"triggered": False, "detail": "无财务数据"}
    latest = rows[-1]
    ocf = _ocf(latest)
    # coalesce_field preserves legal 0.0 (unlike `or` chains)
    np_ = coalesce_field(latest, "n_income_attr_p", "net_profit", "netprofit")
    np_label = "归母净利润" if safe_float(latest.get("n_income_attr_p")) is not None else "净利润"
    if ocf is None or np_ is None:
        return {"triggered": False, "detail": "OCF 或归母净利润字段缺失"}
    if np_ == 0:
        return {"triggered": False, "detail": f"{np_label}为 0，跳过背离检测"}
    ratio = ocf / np_
    triggered = (np_ > 0 and ratio < 0.6) or (np_ < 0 and ocf > 0)  # 0.6 阈值与 scan_financial_risks L83 一致
    return {
        "triggered": triggered,
        "detail": f"最新期 OCF/{np_label} = {ratio:.2f}（OCF={ocf:.0f}, NP={np_:.0f}；覆盖关系，非质量结论）",
        "ratio": round(ratio, 3),
    }
