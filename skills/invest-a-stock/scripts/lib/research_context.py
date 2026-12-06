"""最小可解释研究上下文（v0.3.3 W2）。

只做三件事：
1. **按研究截止过滤未来披露行**（R1）——派生视图不改源封存；
2. 从已有 collection 提取**真正可比**的财务多期序列（年报/同报告期/
   单季差分/TTM）与已请求的宏观序列窗口；
3. 输出覆盖、缺口与**不含新数字**的待验证问题。

不写因果、不输出投资判断、不新增指标族（不做回撤/波动/相关性/
估值隐含利润等本题未要求的推导）。纯函数，无 I/O、无网络、不改输入。

## R1 截止规则

``fetched_at``（缺失时 ``collection_completed_at`` → ``collection_started_at``）
按 Asia/Shanghai 取日期为研究截止。财务行：
- ``end_date`` 晚于截止 → 排除（报告期尚未结束）；
- ``ann_date`` 晚于截止 → 排除（公告尚未发生）；
- 同一 ``end_date`` 多行 → 只在**截止前**的版本中选 ``ann_date`` 最新者；
  同 ``ann_date`` 选字段最全者；被排除/未选中的行全部留痕。
- 截止不可判定 → 不过滤，但显式标「无法验证未来披露」，不得当作已知最新期。

300308 collection 181 反例：``end_date=20260930, ann_date=20261030`` 在
2026-10-29 截止下被排除；后续分析使用 20260630（ann_date 20260822）。

## 产出

``build_research_context(collection)`` 返回 ``items/questions/coverage/gaps``；
item 字段见 ``_Context.add``。``source_path`` 只对可直接定位的标量给出
（``dimension_by_name.<dim>.data.<i>.<field>`` 或 top-level 路径）；派生序列的
底层点放在 ``source_paths``。W1 ``analysis.json`` 的 source_path/source_url
协议未定，本模块不另造第二套校验协议。
"""

from __future__ import annotations

import datetime as _dt
import math
import statistics
from collections import defaultdict
from typing import Any, Iterable

from lib.stats import le_share_pct

from .financial_periods import (
    cutoff_date as research_cutoff_date,
    date_key,
    select_financial_rows,
    to_ymd as _ymd,
)

CONTEXT_VERSION = 1
_MAX_ANNUAL = 5
_MAX_SAME_PERIOD = 5
_MAX_QUARTERS = 8

_ANNUAL_METRICS: tuple[tuple[str, str, str, float, int], ...] = (
    ("revenue", "营收", "亿元", 1e8, 2),
    ("net_profit", "净利润", "亿元", 1e8, 2),
    ("n_cashflow_act", "经营现金流", "亿元", 1e8, 2),
    ("grossprofit_margin", "毛利率", "%", 1.0, 2),
    ("roe", "ROE", "%", 1.0, 2),
)
_SAME_PERIOD_METRICS: tuple[tuple[str, str, str, float, int], ...] = (
    ("revenue", "营收", "亿元", 1e8, 2),
    ("net_profit", "净利润", "亿元", 1e8, 2),
    ("n_cashflow_act", "经营现金流", "亿元", 1e8, 2),
    ("profit_dedt", "扣非净利润", "亿元", 1e8, 2),
    ("grossprofit_margin", "毛利率", "%", 1.0, 2),
)
_MACRO_LABELS = {
    "pmi": "PMI(指数)", "cpi": "CPI(同比%)", "ppi": "PPI(同比%)",
    "lpr": "LPR(%)", "money_supply": "M2(同比%)", "loan": "新增信贷(亿元)",
    "vix": "VIX(点)", "sox": "SOX(点)",
    "dgs10": "美10Y(%)", "dgs30": "美30Y(%)", "dfii10": "美实际利率10Y(%)",
    "t10y2y": "美10Y-2Y(%)", "t5yie": "美5Y盈亏平衡(%)",
    "dtwexbgs": "广义美元指数", "dcoilbrenteu": "布伦特油价(美元/桶)",
    "dexchus": "USDCNY(人民币元/美元)",
    "sovereign_gb10y": "英国10Y(%)", "sovereign_de10y": "德国10Y(%)",
    "sovereign_fr10y": "法国10Y(%)", "sovereign_jp10y": "日本10Y(%)",
    "acm_tp10": "ACM 10Y期限溢价(%)",
}
# 只对本题最常用、方向易解释的宏观键做窗口变化；其余只进最新读数。
_MACRO_SERIES_META = {
    "dgs10": {"label": "美10Y", "unit": "pp", "mode": "pp",
              "roles": ("financial", "industry")},
    "dfii10": {"label": "美实际利率10Y", "unit": "pp", "mode": "pp",
               "roles": ("financial", "industry")},
    "dexchus": {"label": "USDCNY", "unit": "%", "mode": "pct",
                "roles": ("financial", "industry")},
    "dcoilbrenteu": {"label": "布伦特油价", "unit": "%", "mode": "pct",
                     "roles": ("industry",)},
    "dtwexbgs": {"label": "广义美元指数", "unit": "%", "mode": "pct",
                 "roles": ("financial", "industry")},
    "vix": {"label": "VIX", "unit": "%", "mode": "pct",
            "roles": ("financial",)},
}


# ---------------------------------------------------------------------------
# 基础工具（agent_facts 复用；行为与旧实现一致）
# ---------------------------------------------------------------------------

def normalized_period_key(row: dict) -> str:
    raw = date_key(row)
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) != 8:
        return ""
    try:
        _dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return ""
    return digits


def prior_year_period(row: dict) -> str | None:
    period = normalized_period_key(row)
    if not period:
        return None
    return f"{int(period[:4]) - 1:04d}{period[4:]}"


def rows_asc(rows) -> list[dict]:
    if not rows:
        return []
    out = [r for r in rows if isinstance(r, dict)]
    out.sort(key=date_key)
    return out


def dedupe_by_date(rows: list[dict]) -> tuple[list[dict], int]:
    seen: dict[str, dict] = {}
    for r in rows:
        seen.setdefault(date_key(r), r)
    return list(seen.values()), max(0, len(rows) - len(seen))


def num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def pct(a, b):
    a, b = num(a), num(b)
    if a is None or b is None or b <= 0:
        return None
    return (a / b - 1.0) * 100.0


def diff(a, b):
    a, b = num(a), num(b)
    return None if a is None or b is None else a - b


def percentile_rank(series, value):
    xs = [x for x in (num(v) for v in series) if x is not None]
    return le_share_pct(xs, num(value))


def _fmt_number(v, nd: int = 2, comma: bool = False) -> str:
    x = num(v)
    if x is None:
        return "不可得"
    return f"{x:,.{nd}f}" if comma else f"{x:.{nd}f}"


def _fmt_series(labels, values, nd: int = 2, comma: bool = False,
                unit: str = "") -> str:
    parts = []
    for lab, v in zip(labels, values):
        if num(v) is None:
            parts.append(f"{lab}: 不可得")
        else:
            parts.append(f"{lab}: {_fmt_number(v, nd, comma)}{unit}")
    return " / ".join(parts)


def _period_label(period: str) -> str:
    p = str(period or "")
    if len(p) != 8 or not p.isdigit():
        return p
    return {"0331": f"{p[:4]}Q1", "0630": f"{p[:4]}H1",
            "0930": f"{p[:4]}Q3", "1231": f"{p[:4]}FY"}.get(p[4:], p)


def _mmdd(period: str) -> str:
    return period[4:8] if len(period) == 8 else ""


def _year_of(period: str) -> int | None:
    try:
        return int(period[:4])
    except (TypeError, ValueError):
        return None


def _is_annual(period: str) -> bool:
    return _mmdd(period) == "1231"


def _direction(delta, eps: float = 1e-9) -> str:
    if delta is None:
        return "不可判定"
    if delta > eps:
        return "上升"
    if delta < -eps:
        return "下降"
    return "持平"


def _same_sign(a, b) -> bool | None:
    if num(a) is None or num(b) is None:
        return None
    return (num(a) > 0) == (num(b) > 0)


def _same_value(a, b) -> bool:
    """两个金额是否相等（同源回填通常逐位相等；容差只防浮点表示）。"""
    x, y = num(a), num(b)
    if x is None or y is None:
        return False
    return abs(x - y) <= max(1.0, 1e-9 * max(abs(x), abs(y)))


def profit_basis_for_rows(rows: list[dict]) -> dict:
    """为整段财务序列选**唯一**利润字段/口径（R3）。

    优先级：
    1. 每一行都有显式 ``n_income_attr_p`` → 用该字段，归母口径；
       相对合并 OCF 标为「归母代理」，因为现金流量表含少数股东。
    2. 否则用 ``net_profit``，但**口径未核**——producer 可能把
       ``income.n_income_attr_p`` 回填进 net_profit，字段名本身不能证明
       合并口径或归母口径；不得写字段名推断的口径标签。
    3. 两字段都不全 → 仍用 net_profit，缺失期记不可得，不中途切换。

    同一返回值用于年报/同报告期/单季/TTM/覆盖比，避免两端切换分母。
    """
    rows = [r for r in rows if isinstance(r, dict)]
    total = len(rows)
    attr_vals = [num(r.get("n_income_attr_p")) for r in rows]
    np_vals = [num(r.get("net_profit")) for r in rows]
    attr_ok = total > 0 and all(v is not None for v in attr_vals)
    np_ok = total > 0 and all(v is not None for v in np_vals)
    if attr_ok:
        return {
            "field": "n_income_attr_p",
            "basis": "parent",
            "label": "归母净利润（n_income_attr_p；相对合并 OCF 为归母代理口径）",
            "short": "归母净利润",
            "coverage": f"{total}/{total} 期有显式归母字段",
            "note": ("OCF 为合并现金流量表，含少数股东；OCF/归母净利润覆盖比"
                     "与应计差只作范围不一致的参照，不是同口径净额。"),
            "short_note": "口径归母（n_income_attr_p）；OCF 为合并现金流量表。",
        }
    both = sum(1 for r in rows
               if num(r.get("net_profit")) is not None
               and num(r.get("n_income_attr_p")) is not None)
    equal = sum(1 for r in rows if _same_value(r.get("net_profit"),
                                               r.get("n_income_attr_p")))
    return {
        "field": "net_profit",
        "basis": "unspecified",
        "label": "净利润（legacy net_profit；口径未核）",
        "short": "净利润（口径未核）",
        "coverage": (f"{both}/{total} 期有归母字段可对照"
                     + (f"，其中 {equal} 期与 net_profit 相等" if both else "")),
        "note": ("net_profit 可能由 income.n_income_attr_p 回填，字段名不能证明"
                 "利润口径；OCF 为合并现金流量表，覆盖比/应计差仅参照，"
                 "不得据此写合并口径趋势。"),
        "short_note": "口径未核（legacy net_profit）；OCF 为合并现金流量表。",
    }


def profit_value(row: dict, basis: dict):
    return num((row or {}).get(basis.get("field") or "net_profit"))


def profit_metric_label(key: str, label: str, basis: dict) -> str:
    """净利润类指标的统一显示名；其它字段原样。"""
    if key != "net_profit":
        return label
    return "归母净利润" if basis.get("basis") == "parent" else "净利润（口径未核）"


def profit_metric_field(key: str, basis: dict) -> str:
    return (basis.get("field") or "net_profit") if key == "net_profit" else key


def industry_quality_applicability(collection: dict) -> dict:
    """复用既有 industry profile 的质量覆盖，判断工业现金质量指标是否适用。

    R13：bank profile 的 ``quality_overrides`` 已声明
    ``ocf_to_np/ocf_negative/inventory_turnover/receivables_turnover`` = skip；
    Insight / research_context / agent_facts 必须遵守，而不是另建银行框架。

    Returns:
        ``{"industry", "profile", "overrides", "skipped",
        "cash_quality_skip", "focus"}``。未知行业/无行业 → default profile，
        ``cash_quality_skip=False``，保持正常制造业输出。
    """
    if (isinstance(collection, dict) and "dimensions" not in collection
            and isinstance(collection.get("raw_json"), dict)):
        collection = collection["raw_json"]
    industry = ""
    for dim in (collection or {}).get("dimensions") or []:
        if not isinstance(dim, dict) or dim.get("dimension") != "basic_info":
            continue
        data = dim.get("data")
        if isinstance(data, dict):
            industry = str(data.get("industry") or data.get("行业") or "").strip()
        break
    profile = None
    overrides: dict[str, str] = {}
    if industry:
        try:
            from lib.industry import resolve_industry_profile  # noqa: PLC0415

            profile = resolve_industry_profile(industry)
            overrides = dict(getattr(profile, "quality_overrides", None) or {})
        except Exception:  # noqa: BLE001 - 行业模块不可用时保持正常工业输出
            profile = None
            overrides = {}
    skipped = sorted(k for k, v in overrides.items() if v == "skip")
    cash_quality_skip = (overrides.get("ocf_to_np") == "skip"
                         or overrides.get("ocf_negative") == "skip")
    focus: list[str] = []
    if profile is not None:
        for key, meta in (getattr(profile, "operational_metrics", None) or {}).items():
            if isinstance(meta, dict):
                focus.append(str(meta.get("display") or key))
    return {
        "industry": industry,
        "profile": profile,
        "overrides": overrides,
        "skipped": skipped,
        "cash_quality_skip": cash_quality_skip,
        "focus": focus,
    }


def _source_path(dim: str, idx: int, field: str) -> str:
    return f"dimension_by_name.{dim}.data.{idx}.{field}"


# ---------------------------------------------------------------------------
# 截止与可见财务行（R1）
# ---------------------------------------------------------------------------

def _asof_ymd(raw) -> str | None:
    """宏/报告 as_of：YYYY-MM 视为该月 1 日；其余同 ``_ymd``。"""
    d = _ymd(raw)
    if d:
        return d
    s = str(raw or "").strip()
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) == 6:
        return digits + "01"
    return None


def _indexed_rows(coll: dict, name: str) -> list[tuple[int, dict]]:
    for d in (coll.get("dimensions") or []):
        if isinstance(d, dict) and d.get("dimension") == name:
            data = d.get("data")
            if not isinstance(data, list):
                return []
            rows = [(i, r) for i, r in enumerate(data) if isinstance(r, dict)]
            rows.sort(key=lambda ir: date_key(ir[1]))
            return rows
    return []


def unwrap_collection(coll: dict) -> dict:
    if not isinstance(coll, dict):
        return {}
    if "dimensions" not in coll and isinstance(coll.get("raw_json"), dict):
        return coll["raw_json"]
    return coll


# ---------------------------------------------------------------------------
# 上下文容器
# ---------------------------------------------------------------------------

class _Context:
    def __init__(self, coll: dict):
        self.coll = coll
        self.items: list[dict] = []
        self.questions: list[dict] = []
        self.coverage: dict[str, Any] = {}
        self.gaps: list[dict] = []

    def add(self, key: str, label: str, *, roles: Iterable[str], value,
            display: str | None = None, unit: str = "", formula: str | None = None,
            field: str | None = None, source_path: str | None = None,
            source_paths: Iterable[str] | None = None, period: str | None = None,
            section: str = "", note: str | None = None,
            kind: str | None = None) -> None:
        if bool(formula) == bool(field):
            raise ValueError(f"context item 必须且只能有 formula/field 之一: {key}")
        self.items.append({
            "key": key, "section": section or key.split(".", 1)[0],
            "label": label, "value": value, "display": display, "unit": unit,
            "formula": formula, "field": field, "source_path": source_path,
            "source_paths": list(source_paths or []), "period": period,
            "kind": kind or ("derived" if formula else "direct"),
            "roles": tuple(dict.fromkeys(roles)), "note": note,
        })

    def unavailable(self, key: str, label: str, *, roles: Iterable[str],
                    reason: str, section: str = "", note: str | None = None,
                    period: str | None = None) -> None:
        self.items.append({
            "key": key, "section": section or key.split(".", 1)[0],
            "label": label, "value": None, "display": None, "unit": "",
            "formula": None, "field": None, "source_path": None,
            "source_paths": [], "period": period, "kind": "unavailable",
            "roles": tuple(dict.fromkeys(roles)), "note": note, "reason": reason,
        })
        self.gaps.append({"section": self.items[-1]["section"],
                          "item": key, "reason": reason})

    def ask(self, key: str, *, roles: Iterable[str], question: str,
            trigger: str, missing: str, section: str) -> None:
        self.questions.append({
            "key": key, "section": section,
            "roles": tuple(dict.fromkeys(roles)),
            "question": question, "trigger": trigger, "missing": missing,
        })


# ---------------------------------------------------------------------------
# 财务：年报 / 同报告期 / 单季 / TTM
# ---------------------------------------------------------------------------

def _adjacent_years(periods: list[str]) -> list[bool]:
    out = [False] * len(periods)
    for i in range(1, len(periods)):
        y0, y1 = _year_of(periods[i - 1]), _year_of(periods[i])
        out[i] = bool(y0 is not None and y1 is not None and y1 - y0 == 1)
    return out


def _yoy_series(periods: list[str], values: list[Any]) -> tuple[list[float | None], int]:
    adjacent = _adjacent_years(periods)
    out: list[float | None] = [None] * len(values)
    bad = 0
    for i in range(1, len(values)):
        if not adjacent[i]:
            bad += 1
            continue
        g = pct(values[i], values[i - 1])
        if g is None:
            bad += 1
        out[i] = g
    return out, bad


def _annual_context(ctx: _Context, fin: list[tuple[int, dict]],
                    basis: dict) -> None:
    roles = ("business", "financial", "industry", "risk")
    annual = [(idx, r) for idx, r in fin
              if _is_annual(normalized_period_key(r))][-_MAX_ANNUAL:]
    if len(annual) < 2:
        ctx.unavailable("financial.annual", "年报序列（可比多期）", roles=roles,
                        reason=f"可用年报 {len(annual)} 期，<2 期无法同口径比较",
                        section="financial")
        return
    periods = [normalized_period_key(r) for _, r in annual]
    years = [p[:4] for p in periods]
    missing = []
    for key, label, unit, scale, nd in _ANNUAL_METRICS:
        actual = profit_metric_field(key, basis)
        shown = profit_metric_label(key, label, basis)
        raw = [num(r.get(actual)) for _, r in annual]
        if sum(1 for v in raw if v is not None) < 2:
            missing.append(shown)
            continue
        vals = [None if v is None else round(v / scale, nd) for v in raw]
        ctx.add(
            f"financial.annual.{key}", f"年报 {shown}（{unit}，{years[0]}→{years[-1]}）",
            roles=roles, value=vals,
            display=_fmt_series(years, vals, nd, comma=(scale == 1e8), unit=unit),
            unit=unit,
            formula=(f"financials.{actual} / 1e8（年报，升序）" if scale != 1
                     else None),
            field=(f"financials.{actual}（年报 {years[0]}→{years[-1]}，升序）"
                   if scale == 1 else None),
            source_paths=[_source_path("financials", idx, actual)
                          for (idx, _r), v in zip(annual, raw) if v is not None],
            period=f"{periods[0]}→{periods[-1]}", section="financial",
            note=(basis["short_note"] if key == "net_profit" else None))
    if missing:
        ctx.unavailable("financial.annual.missing", "年报缺失字段", roles=roles,
                        reason=f"年报非空不足 2 期：{'、'.join(missing)}",
                        section="financial")

    for key, label in (("revenue", "营收"), ("net_profit", "净利润"),
                       ("n_cashflow_act", "经营现金流")):
        actual = profit_metric_field(key, basis)
        shown = profit_metric_label(key, label, basis)
        raw = [num(r.get(actual)) for _, r in annual]
        yoy, bad = _yoy_series(periods, raw)
        if all(v is None for v in yoy):
            ctx.unavailable(f"financial.annual.{key}_yoy", f"年报 {shown} 同比",
                            roles=roles,
                            reason=f"相邻年报不足或基期非正（{bad} 点不可算）",
                            section="financial")
            continue
        vals = [None if v is None else round(v, 2) for v in yoy]
        ctx.add(f"financial.annual.{key}_yoy", f"年报 {shown} 同比（%，{years[1]}→{years[-1]}）",
                roles=roles, value=vals,
                display=_fmt_series(years, vals, 2, unit="%"), unit="%",
                formula=(f"同比=({actual}_t/{actual}_{{t-1}}−1)×100；仅相邻自然年；"
                         f"基期≤0/缺失记不可得（{bad} 点）"),
                source_paths=[_source_path("financials", idx, actual) for idx, _ in annual],
                period=f"{periods[0]}→{periods[-1]}", section="financial",
                note=("跨年缺口不计算同比；不得把两期差当 CAGR/趋势。"
                      + (f" {basis['short_note']}" if key == "net_profit" else "")))


def _same_period_context(ctx: _Context, fin: list[tuple[int, dict]],
                         basis: dict, applicability: dict | None = None) -> None:
    roles = ("business", "financial", "risk")
    if not fin:
        return
    latest_p = normalized_period_key(fin[-1][1])
    mmdd = _mmdd(latest_p)
    if not mmdd or mmdd == "1231":
        return
    group = [(normalized_period_key(r), idx, r) for idx, r in fin
             if _mmdd(normalized_period_key(r)) == mmdd]
    group.sort(key=lambda x: x[0])
    group = group[-_MAX_SAME_PERIOD:]
    if len(group) < 2:
        ctx.unavailable("financial.same_period", f"同报告期序列（{mmdd}）",
                        roles=roles,
                        reason=f"同报告期仅 {len(group)} 期（{latest_p}），无历史对照",
                        section="financial")
        return
    periods = [p for p, _, _ in group]
    labels = [_period_label(p) for p in periods]

    for key, label, unit, scale, nd in _SAME_PERIOD_METRICS:
        actual = profit_metric_field(key, basis)
        shown = profit_metric_label(key, label, basis)
        raw = [num(r.get(actual)) for _, _, r in group]
        if sum(1 for v in raw if v is not None) < 2:
            continue
        vals = [None if v is None else round(v / scale, nd) for v in raw]
        ctx.add(f"financial.same_period.{key}",
                f"同报告期 {shown}（{unit}，{labels[0]}→{labels[-1]}）",
                roles=roles, value=vals,
                display=_fmt_series(labels, vals, nd, comma=(scale == 1e8), unit=unit),
                unit=unit,
                formula=(f"financials.{actual} / 1e8（{mmdd} 各年，升序）"
                         if scale != 1 else None),
                field=(f"financials.{actual}（{mmdd} 各年，升序）" if scale == 1 else None),
                source_paths=[_source_path("financials", idx, actual)
                              for (_, idx, _r), v in zip(group, raw) if v is not None],
                period=f"{periods[0]}→{periods[-1]}", section="financial",
                note=(basis["short_note"] if key == "net_profit" else None))

    for key, label in (("revenue", "营收"), ("net_profit", "净利润"),
                       ("n_cashflow_act", "经营现金流"),
                       ("profit_dedt", "扣非归母净利润")):
        actual = profit_metric_field(key, basis)
        shown = profit_metric_label(key, label, basis)
        raw = [num(r.get(actual)) for _, _, r in group]
        yoy, bad = _yoy_series(periods, raw)
        if all(v is None for v in yoy):
            ctx.unavailable(f"financial.same_period.{key}_yoy", f"同报告期 {shown} 同比",
                            roles=roles,
                            reason=f"无精确上年同期或基期非正（{bad} 点不可算）",
                            section="financial")
            continue
        vals = [None if v is None else round(v, 2) for v in yoy]
        ctx.add(f"financial.same_period.{key}_yoy",
                f"同报告期 {shown} 同比（%，{labels[1]}→{labels[-1]}）",
                roles=roles, value=vals,
                display=_fmt_series(labels, vals, 2, unit="%"), unit="%",
                formula=(f"同比=({actual}_t/{actual}_{{t-1}}−1)×100；仅精确上年同期；"
                         f"基期≤0/缺失记不可得（{bad} 点）"),
                source_paths=[_source_path("financials", idx, actual) for _, idx, _ in group],
                period=f"{periods[0]}→{periods[-1]}", section="financial",
                note=("缺上年同期时该点不可得；不得用其他季度/年份替代。"
                      + (f" {basis['short_note']}" if key == "net_profit" else "")))

    if len(group) < 2:
        return
    prior_p, prior_idx, prior_row = group[-2]
    latest_p2, latest_idx, latest_row = group[-1]
    exact_prior = prior_p == f"{int(latest_p2[:4]) - 1:04d}{latest_p2[4:]}"
    if exact_prior:
        for key, label in (("grossprofit_margin", "毛利率"),
                           ("roe", "ROE")):
            v_l, v_p = num(latest_row.get(key)), num(prior_row.get(key))
            if v_l is None or v_p is None:
                continue
            ctx.add(f"financial.same_period.{key}_change",
                    f"同报告期 {label}变化（pp）", roles=roles,
                    value=round(v_l - v_p, 2), unit="pp",
                    display=(f"{_period_label(prior_p)} {v_p:.2f}% → "
                             f"{_period_label(latest_p2)} {v_l:.2f}%"
                             f"（{v_l - v_p:+.2f} pp）"),
                    formula=f"{latest_p2}.{key} − {prior_p}.{key}（百分点差）",
                    source_paths=[_source_path("financials", latest_idx, key),
                                  _source_path("financials", prior_idx, key)],
                    period=f"{prior_p}→{latest_p2}", section="financial",
                    note="百分点差只描述水平变化；原因需结合收入结构/成本/价格。")
    if not exact_prior:
        ctx.unavailable("financial.same_period.prior", "同报告期最新对照期",
                        roles=roles,
                        reason=f"最新期 {latest_p2} 的精确上年同期缺失（最近可用 {prior_p}）",
                        section="financial")
        ctx.ask("q.same_period_prior", roles=roles,
                question="同报告期最新期缺精确上年同期，同比与覆盖比方向不可计算",
                trigger="见「同报告期最新对照期」缺口",
                missing="上年同期财报/公告原文",
                section="financial")
        return

    # R13：行业质量覆盖跳过 OCF/存货/应收时，不生成工业现金转化推断。
    if applicability and applicability.get("cash_quality_skip"):
        return

    # OCF/利润覆盖比：分子为合并 OCF，分母统一使用 basis 选定字段。
    profit_field = basis["field"]
    profit_short = "归母净利润" if basis["basis"] == "parent" else "净利润（口径未核）"
    ratio_label = ("OCF/归母净利润" if basis["basis"] == "parent"
                   else "OCF/净利润（口径未核）")
    ratios, rlabels, nonpos = [], [], 0
    ratio_paths: list[str] = []
    for p, idx, r in group:
        ocf, ni = num(r.get("n_cashflow_act")), profit_value(r, basis)
        rlabels.append(_period_label(p))
        ratio_paths += [_source_path("financials", idx, "n_cashflow_act"),
                        _source_path("financials", idx, profit_field)]
        if ocf is None or ni is None or ni <= 0:
            ratios.append(None)
            if ni is not None and ni <= 0:
                nonpos += 1
        else:
            ratios.append(round(ocf / ni, 3))
    if sum(1 for v in ratios if v is not None) >= 2:
        ctx.add("financial.same_period.ocf_ni_ratio",
                f"同报告期 {ratio_label}覆盖比（倍）", roles=roles, value=ratios,
                display=_fmt_series(rlabels, ratios, 3, unit=" 倍"), unit="倍",
                formula=(f"n_cashflow_act / {profit_field} 逐期；"
                         "净利≤0/OCF 缺失记不可得"),
                source_paths=ratio_paths,
                period=f"{periods[0]}→{periods[-1]}", section="financial",
                note=(f"分母为{profit_short}；{nonpos} 期净利≤0，覆盖比无定义。"
                      f" {basis['short_note']}"))
    ocf_l, ni_l = num(latest_row.get("n_cashflow_act")), profit_value(latest_row, basis)
    ocf_p, ni_p = num(prior_row.get("n_cashflow_act")), profit_value(prior_row, basis)
    r_l = ocf_l / ni_l if (ocf_l is not None and ni_l is not None and ni_l > 0) else None
    r_p = ocf_p / ni_p if (ocf_p is not None and ni_p is not None and ni_p > 0) else None
    if r_l is None or r_p is None:
        ctx.unavailable("financial.same_period.ocf_ni_ratio_change",
                        f"同报告期 {ratio_label}覆盖比变化", roles=roles,
                        reason="最新期或上年同期净利≤0/缺失，或 OCF 缺失",
                        section="financial")
    else:
        delta = r_l - r_p
        ctx.add("financial.same_period.ocf_ni_ratio_change",
                f"同报告期 {ratio_label}覆盖比变化（倍）", roles=roles,
                value=round(delta, 3), unit="倍",
                display=(f"{_period_label(prior_p)} {r_p:.3f} → "
                         f"{_period_label(latest_p2)} {r_l:.3f}；"
                         f"{_direction(delta)} {abs(delta):.3f} 倍"),
                formula=(f"{latest_p2}.n_cashflow_act/{latest_p2}.{profit_field} − "
                         f"{prior_p}.n_cashflow_act/{prior_p}.{profit_field}"),
                source_paths=[_source_path("financials", latest_idx, "n_cashflow_act"),
                              _source_path("financials", latest_idx, profit_field),
                              _source_path("financials", prior_idx, "n_cashflow_act"),
                              _source_path("financials", prior_idx, profit_field)],
                period=f"{prior_p}→{latest_p2}", section="financial",
                note=("只描述比值方向；下降不等于利润质量恶化，需读营运资本/"
                      f"一次性项目附注。 {basis['short_note']}"))

    # 利润−经营现金流（应计/营运资本差额）；分母/被减数同一 basis。
    gap_l = diff(profit_value(latest_row, basis), latest_row.get("n_cashflow_act"))
    gap_p = diff(profit_value(prior_row, basis), prior_row.get("n_cashflow_act"))
    if gap_l is not None and gap_p is not None:
        ctx.add("financial.same_period.accrual_gap",
                f"同报告期{profit_short}−经营现金流（亿元）", roles=roles,
                value=round(gap_l / 1e8, 2), unit="亿元",
                display=(f"{_period_label(prior_p)} {gap_p / 1e8:,.2f} → "
                         f"{_period_label(latest_p2)} {gap_l / 1e8:,.2f} 亿元"),
                formula=f"({profit_field} − n_cashflow_act) / 1e8",
                source_paths=[_source_path("financials", latest_idx, profit_field),
                              _source_path("financials", latest_idx, "n_cashflow_act"),
                              _source_path("financials", prior_idx, profit_field),
                              _source_path("financials", prior_idx, "n_cashflow_act")],
                period=f"{prior_p}→{latest_p2}", section="financial",
                note=("正值=利润高于经营现金流（应计/营运资本占用）；不等同质量结论。"
                      f" {basis['short_note']}"))
    else:
        ctx.unavailable("financial.same_period.accrual_gap",
                        f"同报告期{profit_short}−经营现金流", roles=roles,
                        reason="净利润或 OCF 缺失，无法计算差额", section="financial")

    # 利润 vs OCF 同比方向（同一 basis 两端）。
    np_yoy = pct(profit_value(latest_row, basis), profit_value(prior_row, basis))
    ocf_yoy = pct(latest_row.get("n_cashflow_act"), prior_row.get("n_cashflow_act"))
    if np_yoy is not None and ocf_yoy is not None:
        same = _same_sign(np_yoy, ocf_yoy)
        label = "方向背离" if same is False else "同向"
        ctx.add("financial.same_period.np_ocf_divergence",
                f"同报告期{profit_short}/经营现金流同比方向", roles=roles, value=label,
                display=f"利润同比 {np_yoy:+.2f}% / OCF 同比 {ocf_yoy:+.2f}%；{label}",
                formula=f"sign({profit_field} 同比) vs sign(n_cashflow_act 同比)",
                source_paths=[_source_path("financials", latest_idx, profit_field),
                              _source_path("financials", latest_idx, "n_cashflow_act"),
                              _source_path("financials", prior_idx, profit_field),
                              _source_path("financials", prior_idx, "n_cashflow_act")],
                period=f"{prior_p}→{latest_p2}", section="financial",
                note=("只描述方向；不能由方向差异判定利润质量或经营恶化。"
                      f" {basis['short_note']}"))
        if same is False:
            ctx.ask("q.np_ocf_divergence", roles=roles,
                    question=("利润与经营现金流同比方向背离，需判断是营运资本/"
                              "一次性项目还是收入确认与回款节奏差异"),
                    trigger=f"见「同报告期{profit_short}/经营现金流同比方向」",
                    missing="现金流量表补充资料、应收/存货/合同负债变动、非经常性损益",
                    section="financial")
    else:
        ctx.unavailable("financial.same_period.np_ocf_divergence",
                        f"同报告期{profit_short}/经营现金流同比方向", roles=roles,
                        reason="利润或 OCF 的精确上年同期不可得/基期非正",
                        section="financial")

    # 扣非（归母）占比：分子 profit_dedt 是扣非归母，分母必须是归母口径。
    if basis["basis"] != "parent":
        ctx.unavailable(
            "financial.same_period.deducted_share", "同报告期扣非归母/归母净利润",
            roles=("financial", "risk"),
            reason=("profit_dedt 为扣非归母，但本段净利润口径未核（legacy "
                    "net_profit）；分子分母无法匹配，不计算占比"),
            section="financial")
    else:
        ded_l, ded_p = num(latest_row.get("profit_dedt")), num(prior_row.get("profit_dedt"))
        if ded_l is not None and ded_p is not None and ni_l is not None and ni_p is not None \
                and ni_l > 0 and ni_p > 0:
            ctx.add("financial.same_period.deducted_share",
                    "同报告期扣非归母/归母净利润（%）",
                    roles=("financial", "risk"),
                    value=round(ded_l / ni_l * 100, 2), unit="%",
                    display=(f"{_period_label(prior_p)} {ded_p / ni_p * 100:.2f}% → "
                             f"{_period_label(latest_p2)} {ded_l / ni_l * 100:.2f}%"
                             f"（{ded_l / ni_l * 100 - ded_p / ni_p * 100:+.2f} pp）"),
                    formula=f"profit_dedt / {profit_field}×100；两者均为归母口径",
                    source_paths=[_source_path("financials", latest_idx, "profit_dedt"),
                                  _source_path("financials", latest_idx, profit_field),
                                  _source_path("financials", prior_idx, "profit_dedt"),
                                  _source_path("financials", prior_idx, profit_field)],
                    period=f"{prior_p}→{latest_p2}", section="financial",
                    note="扣非归母/归母净利润；用于识别非经常性损益，不外推利润质量。")
        else:
            ctx.unavailable(
                "financial.same_period.deducted_share",
                "同报告期扣非归母/归母净利润", roles=("financial", "risk"),
                reason="扣非归母或归母净利润缺失/≤0，占比无定义",
                section="financial")


def _quarter_context(ctx: _Context, fin: list[tuple[int, dict]],
                     basis: dict) -> None:
    roles = ("business", "financial", "risk")
    by_year: dict[int, dict[str, tuple[int, dict]]] = defaultdict(dict)
    for idx, row in fin:
        p = normalized_period_key(row)
        y = _year_of(p)
        if y is not None:
            by_year[y][p] = (idx, row)
    derived = 0
    missing: list[str] = []
    series: dict[str, list[tuple[str, float]]] = defaultdict(list)
    series_paths: dict[str, list[str]] = defaultdict(list)
    for year in sorted(by_year):
        rows = by_year[year]
        q1, h1, q3, fy = (rows.get(f"{year}0331"), rows.get(f"{year}0630"),
                          rows.get(f"{year}0930"), rows.get(f"{year}1231"))
        for p, cur, prev, is_derived in (
            (f"{year}0331", q1, None, False),
            (f"{year}0630", h1, q1, True),
            (f"{year}0930", q3, h1, True),
            (f"{year}1231", fy, q3, True),
        ):
            if cur is None:
                continue
            if prev is None:
                if is_derived:
                    missing.append(_period_label(p))
                continue
            if is_derived:
                derived += 1
            for key in ("revenue", "net_profit", "n_cashflow_act"):
                actual = profit_metric_field(key, basis)
                v_cur = num(cur[1].get(actual))
                v_prev = num(prev[1].get(actual))
                if v_cur is None or (is_derived and v_prev is None):
                    continue
                series[key].append((p, v_cur - v_prev if is_derived else v_cur))
                series_paths[key].append(_source_path("financials", cur[0], actual))
                if is_derived:
                    series_paths[key].append(
                        _source_path("financials", prev[0], actual))
    if not series:
        ctx.unavailable("financial.quarterly", "单季还原序列", roles=roles,
                        reason="无可用累计期或字段缺失，无法差分重建",
                        section="financial")
        return
    periods = sorted({p for vals in series.values() for p, _ in vals})
    ctx.add("financial.quarterly.coverage", "单季还原覆盖", roles=roles,
            value=len(periods),
            display=(f"{_period_label(periods[0])}→{_period_label(periods[-1])}，"
                     f"共 {len(periods)} 季（其中差分重建 {derived} 季）"),
            formula=f"累计期差分：可重建 {len(periods)} 季；缺前置累计 {len(missing)} 季",
            section="financial", period=f"{periods[0]}→{periods[-1]}",
            note=("Q2=H1−Q1, Q3=9M−H1, Q4=FY−9M；Q1 原始；"
                  + (f"缺前置：{'、'.join(missing)}。" if missing else "")))

    for key, label in (("revenue", "营收"), ("net_profit", "净利润"),
                       ("n_cashflow_act", "经营现金流")):
        actual = profit_metric_field(key, basis)
        shown = profit_metric_label(key, label, basis)
        vals = sorted(series.get(key) or [])[-_MAX_QUARTERS:]
        if len(vals) < 2:
            continue
        labels = [_period_label(p) for p, _ in vals]
        nums = [round(v / 1e8, 2) for _, v in vals]
        ctx.add(f"financial.quarterly.{key}", f"单季 {shown}（亿元，差分重建）",
                roles=roles, value=nums,
                display=_fmt_series(labels, nums, 2, comma=True, unit="亿元"),
                unit="亿元",
                formula=(f"{actual} 累计值差分 / 1e8"
                         "（Q2=H1−Q1, Q3=9M−H1, Q4=FY−9M；Q1 原始）"),
                source_paths=series_paths.get(key) or [],
                period=f"{vals[0][0]}→{vals[-1][0]}", section="financial",
                note=("差分重建值不是原始披露单季；缺前置累计的季度未输出。"
                      + (f" {basis['short_note']}" if key == "net_profit" else "")))

    # 最新单季同比（同季上年），合并为一条，避免每个字段一条事实。
    yoy_parts = []
    for key, label in (("revenue", "营收"), ("net_profit", "净利润"),
                       ("n_cashflow_act", "经营现金流")):
        shown = profit_metric_label(key, label, basis)
        full = sorted(series.get(key) or [])
        if not full:
            continue
        last_p, last_v = full[-1]
        y = _year_of(last_p)
        prev = next((v for p, v in full if y is not None and p == f"{y - 1}{last_p[4:]}"), None)
        g = pct(last_v, prev)
        yoy_parts.append(f"{shown} {'不可得' if g is None else f'{g:+.2f}%'}")
    if yoy_parts:
        ctx.add("financial.quarterly.latest_yoy", "最新单季同比（同季上年）",
                roles=roles, value=" / ".join(yoy_parts),
                display=" / ".join(yoy_parts),
                formula="(本季/上年同季−1)×100；缺失/基期≤0 记不可得",
                period=str(sorted({p for vals in series.values() for p, _ in vals})[-1]),
                section="financial", note="同季同比消除季节性；不得用环比替代。")


def _ttm_context(ctx: _Context, fin: list[tuple[int, dict]],
                 basis: dict) -> None:
    roles = ("business", "financial", "risk")
    if not fin:
        return
    by_period = {normalized_period_key(r): (idx, r) for idx, r in fin
                 if normalized_period_key(r)}
    latest = normalized_period_key(fin[-1][1])
    if not latest:
        return

    def _ttm(period: str, key: str):
        cur = by_period.get(period)
        if cur is None:
            return None, "缺报告期", []
        if _is_annual(period):
            v = num(cur[1].get(key))
            return (v, None, [_source_path("financials", cur[0], key)]) if v is not None \
                else (None, "年报字段缺失", [])
        y = _year_of(period)
        fy = by_period.get(f"{y - 1}1231") if y else None
        prev = by_period.get(f"{y - 1}{period[4:]}") if y else None
        if fy is None or prev is None:
            return None, "缺上年年报或上年同期", []
        vals = [num(fy[1].get(key)), num(cur[1].get(key)), num(prev[1].get(key))]
        if any(v is None for v in vals):
            return None, "TTM 分量缺失", []
        return (vals[0] + vals[1] - vals[2], None,
                [_source_path("financials", fy[0], key),
                 _source_path("financials", cur[0], key),
                 _source_path("financials", prev[0], key)])

    prior = f"{int(latest[:4]) - 1}{latest[4:]}" if _year_of(latest) else None
    for key, label in (("revenue", "营收"), ("net_profit", "净利润"),
                       ("n_cashflow_act", "经营现金流")):
        actual = profit_metric_field(key, basis)
        shown = profit_metric_label(key, label, basis)
        val, reason, paths = _ttm(latest, actual)
        if val is None:
            ctx.unavailable(f"financial.ttm.{key}", f"TTM {shown}", roles=roles,
                            reason=f"{reason}（报告期 {latest}）", section="financial")
            continue
        prior_val, _prior_reason, prior_paths = (_ttm(prior, actual) if prior
                                                else (None, None, []))
        yoy = pct(val, prior_val) if prior_val is not None else None
        ctx.add(f"financial.ttm.{key}",
                f"TTM {shown}（亿元，{_period_label(latest)}）", roles=roles,
                value=round(val / 1e8, 2), unit="亿元",
                display=(f"{val / 1e8:,.2f} 亿元；" +
                         (f"同比 {yoy:+.2f}%" if yoy is not None
                          else "上年 TTM 不可得/非正，增速不可定义")),
                formula=((f"FY{int(latest[:4]) - 1}.{actual} + {_period_label(latest)}."
                          f"{actual} − {_period_label(prior)}.{actual}")
                         if not _is_annual(latest)
                         else f"FY{latest[:4]}.{actual}（年报即 TTM）"),
                source_paths=list(paths) + list(prior_paths),
                period=f"{prior or ''}→{latest}", section="financial",
                note=("TTM=上年年报+本期累计−上年同期；三项必须同字段同口径。"
                      + (f" {basis['short_note']}" if key == "net_profit" else "")))


def _financial_context(ctx: _Context) -> None:
    sel = select_financial_rows(ctx.coll)
    cutoff = sel["cutoff"]
    ctx.coverage["cutoff"] = cutoff
    ctx.coverage["financial"] = {
        "status": "ok" if sel["rows"] else "unavailable",
        "rows": len(sel["rows"]), "raw_count": sel["raw_count"],
        "skipped": len(sel["skipped"]),
        "revisions": sel["revisions"],
    }
    if cutoff:
        ctx.add("financial.cutoff", "研究截止与未来披露过滤",
                roles=("business", "financial", "industry", "risk"), value=cutoff,
                display=(f"研究截止 {cutoff}；纳入 {len(sel['rows'])} 行，"
                         f"排除 {len(sel['skipped'])} 行"),
                formula="fetched_at/collection_* → Asia/Shanghai 日期",
                section="financial",
                note="端到端截止口径；派生视图过滤，源 collection 封存不改。")
    else:
        ctx.unavailable("financial.cutoff", "研究截止",
                        roles=("business", "financial", "industry", "risk"),
                        reason="collection 无 fetched_at/collection_completed_at/started_at；无法验证未来披露",
                        section="financial")
    if sel["skipped"]:
        detail = "；".join(
            f"{s['period']} ann={s['ann_date'] or '缺失'}：{s['reason']}"
            for s in sel["skipped"][:5])
        ctx.add("financial.skipped_future", "已排除的未来披露行",
                roles=("business", "financial", "industry", "risk"),
                value=len(sel["skipped"]),
                display=f"{len(sel['skipped'])} 行：{detail}",
                formula="end_date/ann_date 晚于研究截止（Asia/Shanghai）",
                section="financial",
                note="不得把被排除行的盈利指标与更早报告期的收入/现金流拼成最新期。")
    if cutoff and sel["missing_ann"]:
        ctx.unavailable(
            "financial.missing_ann", "公告日缺失（无法验证未来披露）",
            roles=("financial", "risk"),
            reason=(f"{len(sel['missing_ann'])} 行无 ann_date，按 end_date 纳入但"
                    f"公告时点未核：{'、'.join(sel['missing_ann'][:5])}"),
            section="financial")
    if not sel["rows"]:
        ctx.unavailable("financial.series", "财务序列",
                        roles=("business", "financial", "industry", "risk"),
                        reason="截止过滤后无可见 financials 行", section="financial")
        return
    fin = sel["rows"]
    periods = [normalized_period_key(r) for _, r in fin]
    basis = profit_basis_for_rows([r for _, r in fin])
    applicability = industry_quality_applicability(ctx.coll)
    if applicability["cash_quality_skip"]:
        ctx.coverage["financial"]["cash_quality_skip"] = True
        focus = "、".join(applicability["focus"]) or "行业关键经营/资产质量指标"
        reason = (
            f"行业「{applicability['industry'] or '未标注'}」质量覆盖 "
            f"ocf_to_np/ocf_negative=skip；OCF/净利润覆盖比、应计差、"
            f"现金转化/营运资本问题与扣非占比不生成。原始 CFO/NP 保留审计，"
            f"不作工业现金质量推断；应按行业指标复核：{focus}"
        )
        ctx.add("financial.quality_applicability", "工业现金质量指标适用性",
                roles=("business", "financial", "industry", "risk"),
                value="not_applicable",
                display=f"不适用（{applicability['industry'] or '行业未标注'}）："
                        "跳过 OCF/净利润、应计差、扣非占比与现金转化问题；"
                        "原始 CFO/NP 仅审计",
                formula=("industry.quality_overrides: "
                         f"ocf_to_np={applicability['overrides'].get('ocf_to_np')}, "
                         f"ocf_negative={applicability['overrides'].get('ocf_negative')}"),
                section="financial",
                note=f"应按行业指标复核：{focus}。")
        ctx.gaps.append({"section": "financial",
                         "item": "financial.quality_applicability",
                         "reason": reason})
    ctx.coverage["financial"]["profit_basis"] = basis["basis"]
    ctx.add("financial.profit_basis", "净利润字段与口径（全序列统一）",
            roles=("business", "financial", "industry", "risk"),
            value=basis["basis"], display=basis["label"],
            formula=(f"字段={basis['field']}；覆盖：{basis['coverage']}；"
                     "两字段不全时用 net_profit 并标口径未核"),
            section="financial",
            note=(basis["note"] if not applicability["cash_quality_skip"]
                  else "OCF 为合并现金流量表；本行业质量覆盖跳过现金转化指标，"
                       "原始 OCF/NP 仅审计。"))
    ctx.add("financial.coverage", "财务序列覆盖（截止过滤后）",
            roles=("business", "financial", "industry", "risk"), value=len(fin),
            display=(f"{periods[0]}→{periods[-1]}，共 {len(fin)} 期"
                     if periods else f"共 {len(fin)} 期"),
            formula=f"可见行 = {len(fin)}（原始 {sel['raw_count']}，排除 {len(sel['skipped'])}）",
            section="financial", period=f"{periods[0]}→{periods[-1]}" if periods else None,
            note="同一报告期只保留截止前最新版本；覆盖/版本选择见上。")
    ctx.add("financial.method_warning", "财务口径警告（累计期不可混比）",
            roles=("business", "financial", "industry", "risk"), value="已分列",
            display="年报/同报告期累计/单季差分/TTM 分列；不要把 Q1/H1/Q3/FY 混成趋势线",
            formula="口径分层：年报=全年累计；同报告期=相同 MM-DD；单季=累计差分；TTM=上年年报+本累计−上年同期",
            section="financial", note="旧「近 8 期混合序列」仍保留兼容，但不得用于趋势结论。")
    if sel["revisions"]:
        rev_txt = "；".join(
            f"{r['period']} {r['n']} 行（选 ann={r['selected_ann']}）"
            for r in sel["revisions"][:5])
        ctx.add("financial.revisions", "同报告期多版本选择",
                roles=("financial", "risk"), value=len(sel["revisions"]),
                display=f"{len(sel['revisions'])} 个报告期：{rev_txt}",
                formula="同一 end_date：截止前 ann_date 最新优先；同 ann_date 字段最全优先",
                section="financial",
                note="源封存不改；派生视图按截止规则选择，未使用的版本不参与计算。")
    _annual_context(ctx, fin, basis)
    _same_period_context(ctx, fin, basis, applicability)
    _quarter_context(ctx, fin, basis)
    _ttm_context(ctx, fin, basis)


# ---------------------------------------------------------------------------
# 宏观：已请求序列的窗口变化（无序列则显式缺口）
# ---------------------------------------------------------------------------

def _macro_points(ind: dict, cutoff: str | None) -> tuple[list[tuple[str, float]], int]:
    raw = ind.get("series") if isinstance(ind, dict) else None
    points: list[tuple[str, float]] = []
    dropped = 0
    if not isinstance(raw, list):
        return points, dropped
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        d, v = _ymd(item[0]), num(item[1])
        if not d or v is None:
            continue
        if cutoff and d > cutoff:
            dropped += 1
            continue
        points.append((d, v))
    points.sort(key=lambda dv: dv[0])
    return points, dropped


def _window(points: list[tuple[str, float]], n: int) -> dict | None:
    if len(points) < n + 1:
        return None
    span = points[-1 - n:]
    vals = [v for _, v in span]
    return {"start": span[0][0], "end": span[-1][0],
            "start_value": span[0][1], "end_value": span[-1][1],
            "min": min(vals), "max": max(vals),
            "min_date": span[vals.index(min(vals))][0],
            "max_date": span[vals.index(max(vals))][0],
            "pctile": le_share_pct(vals, span[-1][1])}


def _macro_context(ctx: _Context) -> None:
    macro = ctx.coll.get("macro_context") or {}
    inds = macro.get("indicators") if isinstance(macro, dict) else None
    if not isinstance(inds, dict) or not inds:
        ctx.unavailable("macro.context", "宏观维度",
                        roles=("business", "financial", "industry", "risk"),
                        reason="collection 无 macro_context/indicators（未启用或失败）",
                        section="macro")
        ctx.coverage["macro"] = {"status": "unavailable"}
        return
    cutoff = research_cutoff_date(ctx.coll)
    failed = [str(x) for x in (macro.get("failed_indicators") or []) if x]
    latest_parts, latest_vals = [], {}
    future_dropped, missing_asof = [], []
    series_keys, insufficient = [], []
    for key, ind in inds.items():
        if not isinstance(ind, dict):
            continue
        asof = _asof_ymd(ind.get("as_of"))
        if cutoff and asof and asof > cutoff:
            future_dropped.append(f"{key}（as_of {ind.get('as_of')}）")
            continue
        v = num(ind.get("value"))
        if v is not None:
            latest_parts.append(f"{_MACRO_LABELS.get(key, key)} {v:g}"
                                + (f"（{ind.get('as_of')}）" if ind.get("as_of") else "（as_of 缺失）"))
            latest_vals[key] = v
            if not ind.get("as_of"):
                missing_asof.append(key)
        pts, dropped = _macro_points(ind, cutoff)
        if pts:
            series_keys.append(key)
        else:
            insufficient.append(key)
    ctx.coverage["macro"] = {
        "status": "ok", "indicators": len(inds), "failed": failed,
        "series_keys": series_keys, "future_dropped": future_dropped,
        "missing_asof": missing_asof,
    }
    if latest_parts:
        ctx.add("macro.latest", "宏观最新读数（截止过滤后）",
                roles=("business", "financial", "industry", "risk"), value=latest_vals,
                display=" / ".join(latest_parts),
                formula="macro_context.indicators[key].value（as_of ≤ 研究截止）",
                section="macro",
                note=("单点读数；不能据此推断变化/传导。"
                      + (f" as_of 缺失：{'、'.join(missing_asof)}；"
                         "时效不可判定，不得当作报告日读数。" if missing_asof else "")
                      + (f" 已排除截止后指标：{'、'.join(future_dropped)}。" if future_dropped else "")))
    else:
        ctx.unavailable("macro.latest", "宏观最新读数",
                        roles=("business", "financial", "industry", "risk"),
                        reason="indicators 无可用数值或全部晚于研究截止", section="macro")
    ctx.add("macro.series_coverage", "宏观序列保留覆盖",
            roles=("financial", "industry"), value=len(series_keys),
            display=(f"有序列 {len(series_keys)} 项"
                     + (f"（{'、'.join(series_keys)}）" if series_keys else "")
                     + (f"；无序列/仅单点 {len(insufficient)} 项"
                        f"（{'、'.join(insufficient)}）" if insufficient else "")),
            formula="count(indicators[key].series 非空且含截止前日期)",
            section="macro",
            note="旧代/本次采集可能只留 latest；无序列的指标不能计算变化/窗口位置。")
    for key in series_keys:
        meta = _MACRO_SERIES_META.get(key)
        if not meta:
            continue
        pts, _dropped = _macro_points(inds[key], cutoff)
        monthly = str(inds[key].get("frequency") or "") == "monthly"
        windows = (12,) if monthly else (20, 60)
        got = 0
        for n in windows:
            w = _window(pts, n)
            if w is None:
                continue
            got += 1
            if meta["mode"] == "pp":
                change, unit = w["end_value"] - w["start_value"], "pp"
                formula = f"series 末 {n + 1} 观测：末值 − 首值"
            else:
                change, unit = pct(w["end_value"], w["start_value"]), "%"
                formula = f"series 末 {n + 1} 观测：(末值/首值 − 1) × 100"
            if change is None:
                ctx.unavailable(f"macro.{key}.{n}",
                                f"宏观 {meta['label']} {n} 期变化",
                                roles=meta["roles"],
                                reason=f"首值 {w['start_value']} 非正，相对变化无定义",
                                section="macro")
                continue
            ctx.add(f"macro.{key}.{n}", f"宏观 {meta['label']} {n} 期变化（{unit}）",
                    roles=meta["roles"], value=round(change, 3), unit=unit,
                    display=(f"末值 {w['end_value']:.4g}（{w['end']}）；"
                             f"{n} 期变化 {change:+.3f}{unit}；"
                             f"窗口 {w['start']}→{w['end']}；窗口内位置 {w['pctile']:.1f}%"
                             f"（min {w['min']:.4g}@{w['min_date']} / "
                             f"max {w['max']:.4g}@{w['max_date']}）"),
                    formula=formula,
                    source_paths=[f"macro_context.indicators.{key}.series"],
                    period=f"{w['start']}→{w['end']}", section="macro",
                    note="窗口内位置是短窗描述，不是历史估值分位；宏观读数不自动等于公司传导。")
        if got == 0:
            ctx.unavailable(f"macro.{key}.window", f"宏观 {meta['label']} 序列窗口",
                            roles=meta["roles"],
                            reason=f"序列仅 {len(pts)} 点，不足最小窗口（20 日需 21 点/12 月需 13 点）",
                            section="macro")
    if failed:
        ctx.add("macro.failed", "宏观采集失败项",
                roles=("business", "financial", "industry", "risk"), value=len(failed),
                display=f"{len(failed)} 项未获取：{'、'.join(failed)}",
                formula="len(macro_context.failed_indicators)",
                section="macro", note="失败项不填充、不推测。")
    if not series_keys:
        ctx.ask("q.macro_series_missing", roles=("financial", "industry"),
                question="宏观只有单点读数，无法判断变化方向/窗口位置；需新代采集保留序列",
                trigger="见「宏观序列保留覆盖」",
                missing="同代封存的宏观日/月序列",
                section="macro")


# ---------------------------------------------------------------------------
# 分部 / 行业截面（有则给可比事实，无则显式缺口）
# ---------------------------------------------------------------------------

def _segment_context(ctx: _Context) -> None:
    rows = _indexed_rows(ctx.coll, "segments")
    if not rows:
        ctx.unavailable("segments.series", "分部序列",
                        roles=("business", "industry", "risk"),
                        reason="collection 无 segments 维度数据", section="segments")
        return
    cutoff = research_cutoff_date(ctx.coll)
    groups: dict[tuple[str, str], list[tuple[int, dict]]] = defaultdict(list)
    skipped_future = 0
    for idx, r in rows:
        p = normalized_period_key(r)
        if not p:
            continue
        if cutoff and p > cutoff:
            skipped_future += 1
            continue
        groups[(p, str(r.get("type") or "unknown"))].append((idx, r))
    if not groups:
        ctx.unavailable("segments.series", "分部序列",
                        roles=("business", "industry", "risk"),
                        reason=(f"截止 {cutoff or '不可判定'} 过滤后无可见分部行"
                                + (f"（排除未来 {skipped_future} 行）"
                                   if skipped_future else "")),
                        section="segments")
        return
    types = sorted({t for _, t in groups})
    periods = sorted({p for p, _ in groups})
    ctx.coverage["segments"] = {"status": "ok", "periods": periods, "types": types,
                                "skipped_future": skipped_future}
    ctx.add("segments.coverage", "分部序列覆盖",
            roles=("business", "industry", "risk"), value=len(periods),
            display=f"{len(periods)} 个报告期（{periods[0]}→{periods[-1]}）；类型 {'、'.join(types)}",
            formula=f"len(唯一 end_date) = {len(periods)}",
            section="segments", period=f"{periods[0]}→{periods[-1]}",
            note="累计期之间不可跨期比较；只做同报告期对照。")
    for typ in types:
        tp = sorted(p for p, t in groups if t == typ)
        if not tp:
            continue
        latest = tp[-1]
        y = _year_of(latest)
        prior_p = f"{y - 1}{latest[4:]}" if y else None
        comparable = bool(prior_p and (prior_p, typ) in groups)
        prior = groups.get((prior_p, typ), []) if comparable else []
        cur = groups[(latest, typ)]

        def _sum(rs, field):
            vals = [num(r.get(field)) for _, r in rs]
            vals = [v for v in vals if v is not None]
            return sum(vals) if vals else None

        s_l, p_l = _sum(cur, "sales"), _sum(cur, "profit")
        s_p, p_p = _sum(prior, "sales"), _sum(prior, "profit")
        m_l = (p_l / s_l * 100) if (s_l is not None and s_l > 0 and p_l is not None) else None
        m_p = (p_p / s_p * 100) if (s_p is not None and s_p > 0 and p_p is not None) else None
        parts = [f"销售额 {s_l / 1e8:,.2f} 亿元" if s_l is not None else "销售额不可得"]
        if m_l is not None:
            parts.append(f"毛利率 {m_l:.2f}%")
        if comparable and s_l is not None and s_p is not None and s_p > 0:
            parts.append(f"销售额同比 {(s_l / s_p - 1) * 100:+.2f}%")
        if comparable and m_l is not None and m_p is not None:
            parts.append(f"毛利率变化 {m_l - m_p:+.2f} pp")
        item_parts = []
        for _, r in sorted(cur, key=lambda ir: -(num(ir[1].get("sales")) or 0.0))[:5]:
            s = num(r.get("sales"))
            m = num(r.get("margin_pct"))
            share = (s / s_l * 100) if (s is not None and s_l is not None and s_l > 0) else None
            item_parts.append(f"{r.get('item')}: "
                              f"{s / 1e8:,.2f} 亿元" if s is not None else f"{r.get('item')}: 不可得")
            if share is not None:
                item_parts[-1] += f"（占比 {share:.1f}%"
                prev = next((num(x.get("sales")) for _, x in prior
                             if str(x.get("item")) == str(r.get("item"))), None)
                prev_share = (prev / s_p * 100) if (prev is not None and s_p and s_p > 0) else None
                if comparable and prev_share is not None:
                    item_parts[-1] += f"，份额 {share - prev_share:+.1f}pp"
                item_parts[-1] += "）"
            if m is not None:
                item_parts[-1] += f" 毛利率 {m:.1f}%"
        ctx.add(f"segments.{typ}", f"分部结构（{typ}，{_period_label(latest)}）",
                roles=("business", "industry", "risk"),
                value=round(s_l / 1e8, 2) if s_l is not None else None, unit="亿元",
                display="；".join(parts) + ("；" + " / ".join(item_parts) if item_parts else ""),
                formula="sum(segments.sales/profit)；同报告期对照",
                section="segments", period=f"{prior_p or ''}→{latest}",
                note=("同报告期可比" if comparable else
                      "无精确上年同期，仅列本期结构，不做变化比较")
                     + "；分部合计可能含内部抵销，不等于利润表营收。")
        if not comparable:
            ctx.unavailable(f"segments.{typ}.prior", f"分部同报告期对照（{typ}）",
                            roles=("business", "industry", "risk"),
                            reason=f"最新期 {latest} 无精确上年同期 {prior_p}",
                            section="segments")


def _industry_context(ctx: _Context) -> None:
    peers = ctx.coll.get("industry_peers") or {}
    plist = [p for p in (peers.get("peers") or []) if isinstance(p, dict)] \
        if isinstance(peers, dict) else []
    if not plist:
        ctx.unavailable("industry.peers", "同行截面",
                        roles=("industry", "business", "risk"),
                        reason="collection 无 industry_peers.peers", section="industry")
        return
    target = peers.get("target") if isinstance(peers.get("target"), dict) else {}
    ctx.coverage["industry"] = {"peers": len(plist),
                                "industry": peers.get("industry_name")}
    ctx.add("industry.peers.coverage", "同行样本覆盖",
            roles=("industry", "business", "risk"), value=len(plist),
            display=(f"{len(plist)} 家（{peers.get('industry_name') or '未标注'}；"
                     f"来源 {peers.get('peer_source') or '—'}；"
                     f"层级 {peers.get('industry_level') or '—'}）"),
            formula=f"len(industry_peers.peers) = {len(plist)}",
            section="industry",
            note="当前截面；同行业不等于可比业务，需核对产品/客户/地域。")
    for metric, label, unit in (("pe_ttm", "PE(TTM)", "x"),
                                ("roe", "ROE", "%"),
                                ("grossprofit_margin", "毛利率", "%")):
        xs = [num(p.get(metric)) for p in plist]
        xs = [x for x in xs if x is not None and (x > 0 if metric == "pe_ttm" else True)]
        tv = num(target.get(metric)) if target else None
        if len(xs) < 2:
            continue
        med = statistics.median(xs)
        pctile = le_share_pct(xs, tv) if tv is not None else None
        ctx.add(f"industry.peers.{metric}", f"同行 {label} 中位数（{unit}）",
                roles=("industry", "business"),
                value=round(med, 2), unit=unit,
                display=(f"同行中位数 {med:.2f}{unit}；"
                         + (f"目标 {tv:.2f}{unit}" if tv is not None else "目标缺失")
                         + (f"；目标 ≤ 分位 {pctile:.1f}%（n={len(xs)}）"
                            if pctile is not None else "")),
                formula=f"median(peers.{metric}, n={len(xs)})；分位=count(≤目标)/n×100",
                section="industry",
                note=("PE≤0 的同行已剔除；截面位置不是时间序列分位。"
                      if metric == "pe_ttm" else "截面位置，不是时间序列分位。"))
    ctx.unavailable("industry.peers.history", "同行/行业历史序列与相对走势",
                    roles=("industry", "business"),
                    reason=("industry_peers 仅当前截面，无同行 K 线/财务历史；"
                            "不能计算相对表现或跷跷板/轮动；需外部指数/个股历史原文"),
                    section="industry")
    ctx.ask("q.peer_history", roles=("industry",),
            question=("同行只有当前截面，无法检验相关/跷跷板行业假说；"
                      "需按业务关系选对象并取得同窗口历史序列"),
            trigger="见「同行/行业历史序列与相对走势」缺口",
            missing="上下游/替代行业的指数或个股同窗口历史价格、经营数据与原文",
            section="industry")

    ss = ctx.coll.get("sector_sync") or {}
    if isinstance(ss, dict) and ss.get("available") and isinstance(ss.get("fields"), dict):
        fields = {k: num(v) for k, v in ss["fields"].items()}
        ctx.add("industry.sector_sync", "板块同步性（引擎 E1）",
                roles=("industry", "risk"), value=fields,
                display="；".join(f"{k}={v}" for k, v in fields.items()
                                 if v is not None),
                formula="sector_sync.fields（引擎 E1）",
                section="industry",
                note="只回答收益方差归属；高同步+短窗+高波动下板块主导，中长期/低同步/尾部基本面恢复意义。")
    else:
        reasons = ss.get("reasons") if isinstance(ss, dict) else None
        reason = "；".join(str(v) for v in reasons.values() if v) \
            if isinstance(reasons, dict) else "sector_sync 不可得"
        ctx.unavailable("industry.sector_sync", "板块同步性（β/R²/离散度）",
                        roles=("industry", "risk"),
                        reason=reason, section="industry")

    chain = ctx.coll.get("chain_context") or {}
    if isinstance(chain, dict) and chain.get("status") == "ok":
        ctx.add("industry.chain", "产业链静态候选",
                roles=("business", "industry", "risk"),
                value=chain.get("chain_position"),
                display=(f"位置 {chain.get('chain_position') or '—'}；"
                         f"上游 {'/'.join(chain.get('upstream') or []) or '—'}；"
                         f"下游 {'/'.join(chain.get('downstream') or []) or '—'}"),
                formula="chain_context 静态映射",
                section="industry",
                note="静态名单只是候选对象，不是关系/利润转移证据；需原文与多期数据验证。")
        gp = [str(x) for x in (chain.get("global_peers") or []) if x]
        if gp:
            ctx.add("industry.global_peers", "全球参与者候选（静态名单）",
                    roles=("industry", "business"), value=gp, display="、".join(gp),
                    formula="chain_context.global_peers",
                    section="industry",
                    note="名单不是动态数据；须按本题业务选择并读多期原文。")
        else:
            ctx.unavailable("industry.global_peers", "全球参与者候选",
                            roles=("industry", "business"),
                            reason=("静态映射未收录；须按实际业务选择全球参与者并读原文，"
                                    "不得用相近行业（如半导体）名单替代通信设备/光模块"),
                            section="industry")
    else:
        ctx.unavailable("industry.chain", "产业链静态候选",
                        roles=("business", "industry", "risk"),
                        reason="collection 无 chain_context/status≠ok", section="industry")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build_research_context(collection: dict) -> dict:
    """从已封存 collection 构建最小研究上下文（纯函数，见模块 docstring）。"""
    coll = unwrap_collection(collection)
    ctx = _Context(coll)
    _financial_context(ctx)
    _macro_context(ctx)
    _segment_context(ctx)
    _industry_context(ctx)
    return {
        "version": CONTEXT_VERSION,
        "symbol": str(coll.get("symbol") or ""),
        "as_of": research_cutoff_date(coll) or "",
        "items": ctx.items,
        "questions": ctx.questions,
        "coverage": ctx.coverage,
        "gaps": ctx.gaps,
    }


def items_for_role(context: dict, role: str) -> list[dict]:
    return [it for it in (context.get("items") or [])
            if role in (it.get("roles") or ())]


def questions_for_role(context: dict, role: str, limit: int = 6) -> list[dict]:
    out = [q for q in (context.get("questions") or [])
           if role in (q.get("roles") or ())]
    return out[:max(0, int(limit))]
