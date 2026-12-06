"""报告语义一致性检查（W1，v0.3.3）。

纯 Python、仅标准库；同一实现供两个入口消费：

- **pre-render**：``invest.py validate-analysis --collection-id`` 与 ``report``
  渲染前，带 collection 调用 → 可核同报告期现金流、分部完整表、已封存事实。
- **post-render**：``skills/lib/report_qc.py`` 加载同代 ``.analysis.json`` 后以
  ``collection=None`` 调同一函数 → 只核文本/表格/facts 自洽与动作/占位；数据
  依赖关系未被独立证明时如实标未验证（不冒充通过）。

规则 ID 与 issue #37 六类缺陷一一对应：
    law6a-scenario-range-inconsistent / law6a-scenario-eps-fixed-earnings-cut
    semantic-cashflow-trend / semantic-cashflow-caliber / semantic-cashflow-period
    semantic-cashflow-quality-unsupported
    semantic-mdna-title-unread / semantic-mdna-title-unverified
    semantic-gap-contradicts-source / semantic-source-claim-unverified
    semantic-read-evidence-incomplete
    semantic-segment-table-incomplete / semantic-segment-counterexample
    semantic-segment-alias-conflict / semantic-segment-mix-attribution
    semantic-consensus-unverified / semantic-consensus-metadata-incomplete
    semantic-pricing-motive-claim
    semantic-analysis-sidecar-missing（info）

边界：机器只拦**可确定**的矛盾；原文/逻辑充分性仍由独立复检负责。未解析到
参数时输出 warning/info（未验证），不静默 PASS，也不改写成 error 掩盖。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .financial_periods import cutoff_date, select_financial_rows, to_ymd

# ─────────────────────────────────────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────────────────────────────────────

_READ_STATUSES = {"not_attempted", "attempt_failed", "partial_read", "full_read"}
_FIELD_STATUSES = {"extracted", "not_disclosed", "unverified"}
_CORE_POSITIONS = {"overview", "conclusion", "valuation", "analysis"}
_CORE_MODULES = {"overview", "conclusion", "valuation", "bear_chain"}

_SCENARIO_WORDS = ("乐观", "中性", "悲观")


@dataclass
class _Doc:
    """一段被检查的文本（分析段或最终 MD）。"""

    text: str
    module: str = ""
    position: str = ""
    title: str = ""
    facts: list[dict] = field(default_factory=list)
    read_evidence: list[dict] = field(default_factory=list)
    line_base: int = 1
    source: str = "section"           # section | text

    @property
    def core(self) -> bool:
        return self.position in _CORE_POSITIONS or self.module in _CORE_MODULES

    def fact(self, fid: str) -> dict | None:
        for fa in self.facts:
            if str(fa.get("id") or "").strip() == fid:
                return fa
        return None

def _finding(rule_id: str, severity: str, message: str, *,
             doc: _Doc | None = None, line: int = 0,
             section: str = "") -> dict:
    out = {
        "rule_id": rule_id,
        "severity": severity,
        "message": message,
        "line": line,
    }
    if doc is not None and doc.module:
        out["section"] = doc.module
    elif section:
        out["section"] = section
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 数值 / 文本工具
# ─────────────────────────────────────────────────────────────────────────────

_NUM_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_FACT_REF_RE = re.compile(r"\[事实\s*[:：]\s*(F\d+)\]")
_PCT_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")
_PP_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*(?:pp|个百分点)", re.I)


def _as_num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    try:
        got = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    return got if math.isfinite(got) else None


def _strip_refs(text: str) -> str:
    return _FACT_REF_RE.sub(" ", str(text or ""))


def _numbers(text: str) -> list[float]:
    return [float(m.group(0)) for m in _NUM_RE.finditer(_strip_refs(text))]


def _first_num(text: str) -> float | None:
    m = _NUM_RE.search(_strip_refs(text))
    return float(m.group(0)) if m else None


def _norm_ed(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[:8] if len(digits) >= 8 else ""


def _prior_year_ed(ed: str) -> str:
    if len(ed) != 8 or not ed.isdigit():
        return ""
    return f"{int(ed[:4]) - 1:04d}{ed[4:]}"


def _split_sentences(text: str) -> list[tuple[int, str]]:
    """返回 (行号, 句子)；句号/分号/换行切分，保留表格行独立。"""
    out: list[tuple[int, str]] = []
    line_no = 1
    for line in str(text or "").splitlines():
        starts = [0]
        for m in re.finditer(r"[。；;]", line):
            starts.append(m.end())
        for idx, start in enumerate(starts):
            end = starts[idx + 1] if idx + 1 < len(starts) else len(line)
            piece = line[start:end].strip()
            if piece:
                out.append((line_no, piece))
        line_no += 1
    return out


def _iter_tables(text: str) -> Iterable[tuple[list[str], list[tuple[int, list[str]]]]]:
    """产出 (表头, [(行号, 单元格)])；仅识别带分隔行的 Markdown 表。"""
    lines = str(text or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "|" in line and i + 1 < len(lines):
            sep = lines[i + 1]
            if "|" in sep and re.fullmatch(r"\s*\|?[\s:|-]+\|?\s*", sep) and "-" in sep:
                header = _split_row(line)
                rows: list[tuple[int, list[str]]] = []
                j = i + 2
                while j < len(lines) and "|" in lines[j]:
                    rows.append((j + 1, _split_row(lines[j])))
                    j += 1
                yield header, rows
                i = j
                continue
        i += 1


def _split_row(row: str) -> list[str]:
    raw = str(row or "").strip()
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|"):
        raw = raw[:-1]
    return [cell.strip() for cell in raw.split("|")]


def _header_index(header: list[str], *patterns: str) -> int | None:
    for idx, cell in enumerate(header):
        if any(re.search(p, cell) for p in patterns):
            return idx
    return None


def _cell(cells: list[str], idx: int | None) -> str:
    if idx is None or idx < 0 or idx >= len(cells):
        return ""
    return cells[idx]


def _parse_period(text: str) -> str:
    """从表前文识别报告期（2026 年上半年 → 20260630）。"""
    m = re.search(r"(20\d{2})\s*年\s*(上半年|半年度|一季度|一季报|前三季度|三季报|年度|全年)", text)
    if not m:
        m2 = re.search(r"(20\d{2})[-/](0[1-9]|1[0-2])[-/]([0-3]\d)", text)
        if m2:
            return f"{m2.group(1)}{m2.group(2)}{m2.group(3)}"
        return ""
    year, label = m.group(1), m.group(2)
    mmdd = {
        "上半年": "0630", "半年度": "0630", "一季度": "0331", "一季报": "0331",
        "前三季度": "0930", "三季报": "0930", "年度": "1231", "全年": "1231",
    }.get(label, "")
    return f"{year}{mmdd}" if mmdd else ""


def _dim_data(collection: dict | None, name: str) -> Any:
    if not isinstance(collection, dict):
        return None
    for dim in collection.get("dimensions") or []:
        if isinstance(dim, dict) and dim.get("dimension") == name:
            return dim.get("data")
    return None


def _events(collection: dict | None) -> list[dict]:
    if not isinstance(collection, dict):
        return []
    raw = collection.get("events")
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


# ─────────────────────────────────────────────────────────────────────────────
# 情景（W1-1）
# ─────────────────────────────────────────────────────────────────────────────

_CMP_RE = re.compile(
    r"PE[^。；;\n]{0,24}?(跌破|低于|小于|不高于|不超过|高于|超过|大于|≥|≤|>=|<=|>|<)"
    r"[^。；;\n\d]{0,16}?(\d+(?:\.\d+)?)\s*(?:x|倍)?", re.I)
_QUANT_RE = re.compile(
    r"PE[^。；;\n]{0,24}?(?:向|接近|修复至|回到|达到)\s*(\d+(?:\.\d+)?)\s*%\s*分位", re.I)
_RANGE_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[至\-–~—]\s*(\d+(?:\.\d+)?)")
_FIXED_EPS_RE = re.compile(
    r"(?:每股收益|EPS)\s*(?:不变|固定)|固定\s*(?:每股收益|EPS)|"
    r"假设\s*(?:每股收益|EPS)\s*(?:不变|固定)", re.I)
_EARNINGS_CUT_RE = re.compile(
    r"盈利[^。；\n]{0,8}(?:下修|下调|下行|下滑)|(?:EPS|每股收益)\s*(?:下修|下调)")
_POSITION_REF_RE = re.compile(r"(?:历史\s*PE\s*)?位置参照|仅作位置参照|PE\s*位置参照")
_STOP_SUPPORT_RE = re.compile(r"止跌支撑|止跌参考|支撑(?:区间|位)")


def _base_price_pe(doc: _Doc) -> tuple[float | None, float | None]:
    """基准价与当前 PE：正文优先（同段），facts 次之。"""
    text = _strip_refs(doc.text)
    price = pe = None
    for pat in (
        r"(?:现价|当前价|最新价|收盘价|收盘)\s*(?:为|是|=|：|:)?\s*(\d+(?:\.\d+)?)\s*元",
        r"(\d+(?:\.\d+)?)\s*元\s*(?:的)?(?:现价|当前价|收盘价)",
    ):
        m = re.search(pat, text)
        if m:
            price = float(m.group(1))
            break
    for pat in (
        r"当前\s*PE(?:\s*\(?TTM\)?)?\s*(?:为|是|=|：|:)?\s*(\d+(?:\.\d+)?)\s*x?",
        r"PE\s*\(?TTM\)?\s*(?:为|是|=|：|:)?\s*(\d+(?:\.\d+)?)\s*x",
    ):
        m = re.search(pat, text, re.I)
        if m:
            pe = float(m.group(1))
            break
    if price is None:
        for fa in doc.facts:
            if "kline.close" in str(fa.get("field") or ""):
                price = _as_num(fa.get("value"))
                break
    if pe is None:
        for fa in doc.facts:
            if "valuation.pe_ttm" in str(fa.get("field") or ""):
                pe = _as_num(fa.get("value"))
                break
    return price, pe


def _parse_range(cell: str) -> tuple[float, float, str] | None:
    """解析 A 至 B 区间，**保留输入顺序**（不排序）。

    倒序（B < A）是必须拦截的书写错误，不能靠排序掩盖；调用方按原序判断。
    """
    cleaned = _strip_refs(cell)
    for m in _RANGE_RE.finditer(cleaned):
        first, second = float(m.group(1)), float(m.group(2))
        if first <= 0 or second <= 0:
            continue
        # 年份区间不是价格区间
        if 1900 <= first <= 2200 and 1900 <= second <= 2200:
            continue
        return first, second, m.group(0)
    return None


def _quantile_pe(doc: _Doc, pct: str) -> float | None:
    target = f"{float(pct):.0f}" if re.fullmatch(r"\d+(?:\.0+)?", pct) else pct
    for fa in doc.facts:
        field = str(fa.get("field") or "")
        m = re.search(r"第\s*(\d+(?:\.\d+)?)\s*百分位", field)
        if m and abs(float(m.group(1)) - float(pct)) < 1e-9:
            return _as_num(fa.get("value"))
    text = _strip_refs(doc.text)
    for pat in (
        rf"(?<![\d.]){re.escape(target)}\s*%\s*分位[^\n|]{{0,24}}?(\d+(?:\.\d+)?)\s*x",
        rf"\|\s*{re.escape(target)}\s*%\s*分位\s*\|\s*(\d+(?:\.\d+)?)\s*x",
    ):
        m = re.search(pat, text)
        if m:
            return float(m.group(1))
    return None


def _scenario_thresholds(condition: str, doc: _Doc) -> tuple[list[dict], list[str]]:
    """解析条件中的 PE 阈值；返回 (可求值阈值, 未解析说明)。"""
    thresholds: list[dict] = []
    unresolved: list[str] = []
    for m in _CMP_RE.finditer(condition):
        thresholds.append({
            "kind": "cmp", "op": m.group(1), "value": m.group(2),
            "text": m.group(0).strip(),
        })
    for m in _QUANT_RE.finditer(condition):
        pct = m.group(1)
        value = _quantile_pe(doc, pct)
        if value is None:
            unresolved.append(f"{m.group(0).strip()}（未找到该分位对应 PE）")
        else:
            thresholds.append({
                "kind": "quantile", "op": "向", "value": f"{value}",
                "text": m.group(0).strip(),
            })
    if not thresholds and not unresolved and re.search(r"PE", condition, re.I):
        unresolved.append(f"「{condition.strip()}」未解析出可比 PE 阈值")
    return thresholds, unresolved


def _eval_threshold(th: dict, pe_lo: float, pe_hi: float) -> bool:
    t_str = th["value"]
    # 阈值书写精度只决定比较的显示精度；PE 至少按 2 位小数比较——阈值写
    # 「14x」时把 13.9 舍入成 14 会误伤合法区间。
    decimals = max(2, len(t_str.split(".")[1]) if "." in t_str else 0)
    t = round(float(t_str), decimals)
    lo = round(pe_lo, decimals)
    hi = round(pe_hi, decimals)
    op = th["op"]
    if op in ("跌破", "低于", "小于", "<"):
        return hi < t
    if op in ("不高于", "不超过", "≤", "<="):
        return hi <= t
    if op in ("高于", "超过", "大于", ">"):
        return lo > t
    if op in ("不低于", "≥", ">="):
        return lo >= t
    if op in ("向", "接近", "修复至", "回到", "达到"):
        return hi <= t
    return True


def _scenario_findings(docs: list[_Doc]) -> list[dict]:
    findings: list[dict] = []
    seen: set[tuple[str, int, str]] = set()
    for doc in docs:
        scenarios: list[dict] = []
        for header, rows in _iter_tables(doc.text):
            table_text = " ".join(header) + " " + " ".join(
                cell for _, cells in rows for cell in cells)
            for line_no, cells in rows:
                head = cells[0] if cells else ""
                if not any(word in head for word in _SCENARIO_WORDS):
                    continue
                condition_cells = [c for c in cells if re.search(r"PE", c, re.I)]
                range_cell = next((c for c in cells if _parse_range(c)), "")
                if not condition_cells or not range_cell:
                    continue
                parsed = _parse_range(range_cell)
                if parsed is None:
                    continue
                lo, hi, range_text = parsed
                condition = " ".join(condition_cells)
                thresholds, unresolved = _scenario_thresholds(condition, doc)
                scenarios.append({
                    "line": line_no, "head": head, "condition": condition,
                    "cells": cells, "table_text": table_text,
                    "range": (lo, hi), "range_text": range_text,
                    "thresholds": thresholds, "unresolved": unresolved,
                })
        if not scenarios:
            continue
        fixed_eps = bool(_FIXED_EPS_RE.search(doc.text))
        price, pe = _base_price_pe(doc)
        eps = (price / pe) if (price is not None and pe is not None and pe > 0) else None
        for sc in scenarios:
            # 「位置参照」必须在**同一张情景表**里出现；报告其他段落的方法学
            # 说明不能豁免本表的固定 EPS 盈利下修命名。
            position_ref = bool(_POSITION_REF_RE.search(sc["table_text"]))
            lo0, hi0 = sc["range"]
            if lo0 > hi0:
                findings.append(_finding(
                    "law6a-scenario-range-inconsistent", "error",
                    f"情景「{sc['head']}」价格区间写作 {lo0:g}–{hi0:g}：上端低于下端，"
                    "顺序颠倒；区间须按「起点–终点」书写，不能靠重排掩盖",
                    doc=doc, line=sc["line"]))
                continue
            if sc["unresolved"]:
                findings.append(_finding(
                    "law6a-scenario-params-unverified", "warning",
                    f"情景「{sc['head']}」条件含未解析阈值：{'；'.join(sc['unresolved'])}；"
                    "区间一致性未验证（不得视为通过）",
                    doc=doc, line=sc["line"]))
            if sc["thresholds"]:
                if eps is None:
                    findings.append(_finding(
                        "law6a-scenario-params-unverified", "warning",
                        f"情景「{sc['head']}」含 PE 条件但未解析到基准价/当前 PE，"
                        "无法把价格区间映射回 PE 条件；一致性未验证",
                        doc=doc, line=sc["line"]))
                else:
                    lo, hi = sc["range"]
                    pe_lo, pe_hi = lo / eps, hi / eps
                    for th in sc["thresholds"]:
                        if _eval_threshold(th, pe_lo, pe_hi):
                            continue
                        key = (doc.text[:80], sc["line"], th["text"])
                        if key in seen:
                            continue
                        seen.add(key)
                        findings.append(_finding(
                            "law6a-scenario-range-inconsistent", "error",
                            f"情景「{sc['head']}」条件「{th['text']}」与价格区间 "
                            f"{lo:g}–{hi:g} 矛盾：按基准价/PE 折算，该区间对应 "
                            f"PE {pe_lo:.2f}–{pe_hi:.2f}x（EPS≈{eps:.4g}），"
                            "整个区间须满足条件；等号不满足「跌破/低于」的严格不等",
                            doc=doc, line=sc["line"]))
            if fixed_eps and not position_ref:
                row_text = " ".join(sc.get("cells") or []) or sc["condition"]
                row_text = f"{sc['head']} {row_text}"
                if _EARNINGS_CUT_RE.search(row_text):
                    findings.append(_finding(
                        "law6a-scenario-eps-fixed-earnings-cut", "error",
                        f"情景「{sc['head']}」以固定 EPS 折算价格，却命名为盈利下修"
                        "情景/传导；固定 EPS 只能称「历史 PE 位置参照」，不能称盈利"
                        "变化情景或止跌支撑",
                        doc=doc, line=sc["line"]))
        if fixed_eps:
            for line_no, sent in _split_sentences(doc.text):
                if _POSITION_REF_RE.search(sent):
                    continue
                if _STOP_SUPPORT_RE.search(sent) and re.search(r"固定|每股收益不变|EPS\s*不变", sent):
                    findings.append(_finding(
                        "law6a-scenario-eps-fixed-earnings-cut", "error",
                        "固定 EPS 的 PE 区间被表述为止跌支撑；固定 EPS 仅能作历史 "
                        "PE 位置参照",
                        doc=doc, line=line_no))
    return findings


# ─────────────────────────────────────────────────────────────────────────────
# 现金流（W1-2）
# ─────────────────────────────────────────────────────────────────────────────

_IMPROVE_RE = re.compile(r"改善|提升|好转|走强|增强|修复")
_NEGATED_IMPROVE_RE = re.compile(
    r"不能称改善|不得写改善|不是改善|并非改善|未改善|没有改善|谈不上改善|"
    r"不构成改善|不能写成改善|不可写作改善")
_RATIO_PHRASE_RE = re.compile(r"(?:经营现金流|OCF)\s*/\s*(?:净利润|净利)|现金流覆盖比|OCF/净利", re.I)
_EXCLUDE_PAPER_RE = re.compile(r"排除[^。；\n]{0,12}纸面利润|(?:不是|非)\s*纸面利润")
_WC_FACT_RE = re.compile(r"accounts_receiv|inventory|应收|存货|应付")


def generation_cutoff(collection: dict | None) -> str:
    """生成时研究截止（YYYYMMDD，上海日历）；不可判定 → 空串。"""
    if not isinstance(collection, dict):
        return ""
    return cutoff_date(collection) or ""


def disclosed_financial_rows(collection: dict | None) -> list[dict]:
    """截止前选定修订的财务行（保留原始顺序/下标语义，不改封存体）。"""
    if not isinstance(collection, dict):
        return []
    return [row for _idx, row in select_financial_rows(collection)["rows"]]


def _financial_rows(collection: dict | None) -> list[dict]:
    return disclosed_financial_rows(collection)


def _coverage(ocf: float | None, np_value: float | None) -> float | None:
    if ocf is None or np_value is None or np_value <= 0:
        return None
    return ocf / np_value


def _cashflow_metrics(cur: dict, prior: dict, period: str, prior_period: str,
                      *, merged_evidence: bool = False,
                      prior_merged_evidence: bool = False) -> dict:
    """当期/上年同期 OCF、归母/合并利润与各自覆盖比。

    两种分母口径分别计算；**不对 prior 做跨口径 fallback**（归母 prior 缺失时
    不得拿合并 prior 顶替）。文本说哪种口径就复算哪种。

    R3：`net_profit` 字段名不能证明合并/非归母（legacy producer 可能由归母
    回填）。只有 facts 的 `verification=verified`（或原文读取证据）才把
    `net_profit` 当**已核合并**；collection 行一律 `merged_evidence=False`。
    """
    ocf = _as_num(cur.get("n_cashflow_act"))
    if ocf is None:
        ocf = _as_num(cur.get("ocf"))
    np_attr = _as_num(cur.get("n_income_attr_p"))
    np_total = _as_num(cur.get("net_profit"))
    prior_ocf = _as_num(prior.get("n_cashflow_act"))
    if prior_ocf is None:
        prior_ocf = _as_num(prior.get("ocf"))
    prior_attr = _as_num(prior.get("n_income_attr_p"))
    prior_total = _as_num(prior.get("net_profit"))
    ratio_attr = _coverage(ocf, np_attr)
    ratio_total = _coverage(ocf, np_total)
    prior_ratio_attr = _coverage(prior_ocf, prior_attr)
    prior_ratio_total = _coverage(prior_ocf, prior_total)
    caliber = ("归母净利润" if np_attr is not None
               else ("净利润（未区分归母/合并）" if np_total is not None else ""))
    np_used = np_attr if np_attr is not None else np_total
    return {
        "period": period,
        "prior_period": prior_period if prior else "",
        "ocf": ocf,
        "ocf_prior": prior_ocf,
        "np_attr": np_attr,
        "np_total": np_total,
        "np_attr_prior": prior_attr,
        "np_total_prior": prior_total,
        "np_used": np_used,
        "caliber": caliber,
        "ratio_attr": ratio_attr,
        "ratio_total": ratio_total,
        "prior_ratio_attr": prior_ratio_attr,
        "prior_ratio_total": prior_ratio_total,
        "merged_evidence": bool(merged_evidence),
        "prior_merged_evidence": bool(prior_merged_evidence),
        # 兼容旧字段：默认口径归母；文本明确合并时由消费方另取 ratio_total
        "ratio": ratio_attr if ratio_attr is not None else ratio_total,
        "prior_ratio": prior_ratio_attr if prior_ratio_attr is not None else prior_ratio_total,
    }


def _cashflow_from_collection(collection: dict | None) -> dict | None:
    rows = sorted(_financial_rows(collection), key=lambda r: _norm_ed(r.get("end_date")))
    if not rows:
        return None
    latest = rows[-1]
    ed = _norm_ed(latest.get("end_date"))
    prior_ed = _prior_year_ed(ed)
    prior = next((r for r in rows if _norm_ed(r.get("end_date")) == prior_ed), {})
    return _cashflow_metrics(latest, prior, ed, prior_ed)


def _facts_periods(docs: list[_Doc]) -> dict[str, dict]:
    """facts 的期间 → {字段: 数值}；同时记录 net_profit 是否有核验证据。"""
    periods: dict[str, dict] = {}
    for doc in docs:
        for fa in doc.facts:
            field = str(fa.get("field") or "")
            m = re.search(
                r"(n_cashflow_act|n_income_attr_p|net_profit)\s*\(\s*(20\d{6})\s*\)",
                field)
            if not m:
                continue
            ed = m.group(2)
            slot = periods.setdefault(ed, {})
            slot[m.group(1)] = _as_num(fa.get("value"))
            if m.group(1) == "net_profit" and _fact_verified(fa):
                slot["_merged_verified"] = True
            elif m.group(1) == "n_income_attr_p" and _fact_verified(fa):
                slot["_attr_verified"] = True
    return periods


def _cashflow_from_facts_period(docs: list[_Doc], period: str) -> dict | None:
    periods = _facts_periods(docs)
    if period not in periods:
        return None
    prior_ed = _prior_year_ed(period)
    cur, prior = periods[period], periods.get(prior_ed, {})
    return _cashflow_metrics(
        cur, prior, period, prior_ed,
        merged_evidence=bool(cur.get("_merged_verified")),
        prior_merged_evidence=bool(prior.get("_merged_verified")),
    )


def _cashflow_from_facts(docs: list[_Doc]) -> dict | None:
    periods = _facts_periods(docs)
    if not periods:
        return None
    return _cashflow_from_facts_period(docs, max(periods))


def _cashflow_for_period(collection: dict | None, docs: list[_Doc],
                         period: str) -> dict | None:
    """断言期间 → 同期间 metrics；不拿全球最新替代。"""
    if not period:
        return None
    if collection:
        rows = sorted(_financial_rows(collection),
                      key=lambda r: _norm_ed(r.get("end_date")))
        cur = next((r for r in rows if _norm_ed(r.get("end_date")) == period), None)
        if cur is not None:
            prior_ed = _prior_year_ed(period)
            prior = next(
                (r for r in rows if _norm_ed(r.get("end_date")) == prior_ed), {})
            # collection 行没有来源/口径证明：net_profit 不能仅凭字段名当合并
            return _cashflow_metrics(
                cur, prior, period, prior_ed,
                merged_evidence=False, prior_merged_evidence=False)
    return _cashflow_from_facts_period(docs, period)


def _working_capital_evidence(docs: list[_Doc]) -> bool:
    for doc in docs:
        for fa in doc.facts:
            if _WC_FACT_RE.search(str(fa.get("field") or "")):
                return True
        for ev in _read_evidence_entries(doc):
            fields = ev.get("fields") or {}
            for key, state in fields.items():
                if (_WC_FACT_RE.search(str(key))
                        or re.search(r"working.?capital|cashflow.?supplement", str(key), re.I)):
                    if state == "extracted":
                        return True
    return False


_PERIOD_LABEL_RE = re.compile(
    r"(20\d{2})\s*年\s*(上半年|半年度|中报|一季度|一季报|前三季度|三季报|"
    r"年度|全年|年报|Q[1-4])", re.I)
_PERIOD_H_RE = re.compile(r"(20\d{2})\s*[Hh]([12])")
_PERIOD_Q_RE = re.compile(r"(20\d{2})\s*Q([1-4])", re.I)
_PERIOD_DATE_RE = re.compile(r"(?<!\d)(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_PERIOD_COMPACT_RE = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])([0-3]\d)(?!\d)")
_LATEST_RE = re.compile(r"最新期|本期|当期|最新披露期|最新财报|当前报告期")


def _period_from_text(text: str) -> str | None:
    """从文本识别**断言期间**；识别不到返回 None（不默认全球最新）。"""
    s = str(text or "")
    m = _PERIOD_LABEL_RE.search(s)
    if m:
        mmdd = {
            "上半年": "0630", "半年度": "0630", "中报": "0630",
            "一季度": "0331", "一季报": "0331",
            "前三季度": "0930", "三季报": "0930",
            "年度": "1231", "全年": "1231", "年报": "1231",
            "Q1": "0331", "Q2": "0630", "Q3": "0930", "Q4": "1231",
        }.get(m.group(2))
        if mmdd:
            return f"{m.group(1)}{mmdd}"
    m = _PERIOD_H_RE.search(s)
    if m:
        return f"{m.group(1)}{'0630' if m.group(2) == '1' else '1231'}"
    m = _PERIOD_Q_RE.search(s)
    if m:
        mmdd = {"1": "0331", "2": "0630", "3": "0930", "4": "1231"}[m.group(2)]
        return f"{m.group(1)}{mmdd}"
    m = _PERIOD_DATE_RE.search(s)
    if m:
        return f"{m.group(1)}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    m = _PERIOD_COMPACT_RE.search(s)
    if m:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    return None


def _period_from_facts(doc: _Doc) -> str | None:
    """段内现金流/利润 fact 的报告期；多期取最新（同段事实的对比期）。"""
    periods: list[str] = []
    all_periods: list[str] = []
    for fa in doc.facts:
        field = str(fa.get("field") or "")
        m = re.search(r"(20\d{6})", field)
        if not m:
            continue
        all_periods.append(m.group(1))
        if re.search(r"n_cashflow_act|n_income_attr_p|net_profit|ocf_to_np", field):
            periods.append(m.group(1))
    if periods:
        return max(periods)
    unique = set(all_periods)
    return next(iter(unique)) if len(unique) == 1 else None


_CLAUSE_SPLIT_RE = re.compile(r"[，,；;]")
_RATIO_SUBJECT_RE = re.compile(r"覆盖比|覆盖率|OCF\s*/\s*净利|现金流\s*/\s*净利", re.I)
_AMOUNT_SUBJECT_RE = re.compile(
    r"经营现金流(?:金额|净额|净流入|同比)|OCF\s*(?:金额|净额)|现金流(?:金额|净额|净流入)", re.I)
_PROFIT_SUBJECT_RE = re.compile(r"净利润|归母净利|利润")
_AGGREGATE_RATIO_RE = re.compile(r"均值|平均|近\s*\d+\s*期|多期|中位")


def _cashflow_subject(clause: str) -> str | None:
    """改善/提升的对象：覆盖比 / OCF 金额 / 利润 / 未限定。"""
    if _RATIO_SUBJECT_RE.search(clause):
        return "ratio"
    if _AMOUNT_SUBJECT_RE.search(clause):
        return "amount"
    if _PROFIT_SUBJECT_RE.search(clause):
        return "profit"
    if re.search(r"现金流", clause):
        return "ambiguous"
    return None


def _select_ratio(metrics: dict, clause: str) -> tuple[float | None, float | None, str, bool]:
    if re.search(r"归母", clause):
        return metrics.get("ratio_attr"), metrics.get("prior_ratio_attr"), "归母净利润", True
    if re.search(r"合并(?:净利润|口径)", clause):
        return metrics.get("ratio_total"), metrics.get("prior_ratio_total"), "合并净利润", True
    # 未标注口径：当期优先归母（与旧默认一致），但 **prior 只用同一口径**，
    # 不得在归母 prior 缺失时拿合并 prior 顶替（R2-c）。
    if metrics.get("ratio_attr") is not None:
        return metrics.get("ratio_attr"), metrics.get("prior_ratio_attr"), "归母净利润", False
    if metrics.get("ratio_total") is not None:
        return metrics.get("ratio_total"), metrics.get("prior_ratio_total"), "合并净利润", False
    return None, None, str(metrics.get("caliber") or "净利润"), False


def _select_np(metrics: dict, clause: str) -> tuple[float | None, float | None, str, bool]:
    if re.search(r"归母", clause):
        return metrics.get("np_attr"), metrics.get("np_attr_prior"), "归母净利润", True
    if re.search(r"合并(?:净利润|口径)", clause):
        return metrics.get("np_total"), metrics.get("np_total_prior"), "合并净利润", True
    return metrics.get("np_used"), (
        metrics.get("np_attr_prior") if metrics.get("np_attr") is not None
        else metrics.get("np_total_prior")), str(metrics.get("caliber") or "净利润"), False


def _cashflow_findings(docs: list[_Doc], collection: dict | None) -> list[dict]:
    findings: list[dict] = []
    has_data = bool(collection) or any(doc.facts for doc in docs)
    global_metrics = _cashflow_from_collection(collection) or _cashflow_from_facts(docs)
    for doc in docs:
        section_period = _period_from_facts(doc)
        cache: dict[str, dict | None] = {}

        def metrics_for(clause: str) -> tuple[dict | None, str, bool]:
            """(metrics, 断言期间, 期间是否可识别)。不默认全球最新。"""
            period = _period_from_text(clause)
            if period is None:
                if _LATEST_RE.search(clause):
                    return global_metrics, "", True
                return None, "", False
            if period not in cache:
                cache[period] = _cashflow_for_period(collection, docs, period)
            return cache[period], period, True

        for line_no, sent in _split_sentences(doc.text):
            if _NEGATED_IMPROVE_RE.search(sent):
                continue
            clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(sent) if c.strip()]
            sent_period = _period_from_text(sent) or section_period
            sent_latest = bool(_LATEST_RE.search(sent))
            last_subject: str | None = None
            for clause in clauses:
                subject = _cashflow_subject(clause)
                if subject is not None:
                    last_subject = subject
                if not _IMPROVE_RE.search(clause):
                    continue
                if subject is None:
                    subject = last_subject
                if subject is None:
                    continue
                metrics, period, period_known = metrics_for(clause)
                if metrics is None and not period_known and sent_period:
                    # 句内没写期间，但同段/同句有明确期间 → 用该期间，不套最新
                    if sent_period not in cache:
                        cache[sent_period] = _cashflow_for_period(
                            collection, docs, sent_period)
                    metrics, period, period_known = cache[sent_period], sent_period, True
                if metrics is None and not period_known and sent_latest:
                    metrics, period = global_metrics, ""
                if metrics is None:
                    if not has_data:
                        continue
                    if period_known:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "warning",
                            f"「{clause[:40]}」所称期间 {period or '（未识别）'} 的覆盖比/"
                            "现金流数据不可得；趋势未验证",
                            doc=doc, line=line_no))
                    else:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "warning",
                            f"「{clause[:40]}」未识别断言期间；不得用全球最新报表代替，"
                            "趋势一致性未验证",
                            doc=doc, line=line_no))
                    continue
                if subject == "ratio":
                    cur, prior, label, explicit = _select_ratio(metrics, clause)
                    if not explicit:
                        pairs = [
                            (metrics.get("ratio_attr"), metrics.get("prior_ratio_attr")),
                            (metrics.get("ratio_total"), metrics.get("prior_ratio_total")),
                        ]
                        valid = [(c, p) for c, p in pairs if c is not None and p is not None]
                        if any(c < p - 0.01 for c, p in valid) and any(
                                c > p + 0.01 for c, p in valid):
                            findings.append(_finding(
                                "semantic-cashflow-trend", "warning",
                                "覆盖比未标注归母/合并口径，且两种口径趋势方向不一致；"
                                "不作单一口径判错，须明确口径后复核",
                                doc=doc, line=line_no))
                            continue
                    if cur is None:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "warning",
                            f"「{clause[:40]}」所称覆盖比口径（{label}）不可得，趋势未验证",
                            doc=doc, line=line_no))
                    elif prior is None:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "error",
                            f"{label}覆盖比缺少同报告期上年同期（不得跨口径 fallback）"
                            "；无 prior 不得作趋势判断",
                            doc=doc, line=line_no))
                    elif cur < prior - 0.01:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "error",
                            f"{label}覆盖比同比下降（{metrics['period']} {cur:.2f} vs "
                            f"{metrics['prior_period']} {prior:.2f}）却写成改善/提升；"
                            "趋势下降与当期覆盖水平>1 可同时成立，不能混写",
                            doc=doc, line=line_no))
                elif subject == "amount":
                    if metrics.get("ocf") is None:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "warning",
                            f"{metrics['period']} 经营现金流金额不可得，趋势未验证",
                            doc=doc, line=line_no))
                    elif metrics.get("ocf_prior") is None:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "error",
                            "经营现金流金额缺少上年同期；无 prior 不得作趋势判断",
                            doc=doc, line=line_no))
                    elif metrics["ocf"] < metrics["ocf_prior"] - abs(metrics["ocf_prior"]) * 0.005:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "error",
                            f"经营现金流金额同比下降（{metrics['ocf_prior']:.2f} → "
                            f"{metrics['ocf']:.2f}）却写成改善/提升",
                            doc=doc, line=line_no))
                elif subject == "profit":
                    cur, prior, label, explicit = _select_np(metrics, clause)
                    if cur is None or prior is None:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "warning",
                            f"{label}缺少可比当期/上年同期，利润趋势未验证",
                            doc=doc, line=line_no))
                    elif cur < prior - abs(prior) * 0.005:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "error",
                            f"{label}同比下降（{prior:.2f} → {cur:.2f}）却写成改善/提升",
                            doc=doc, line=line_no))
                else:  # ambiguous：不把「现金流」自动等同于覆盖比
                    paragraph = _paragraph_of(doc.text, sent)
                    amount_mentioned = bool(_AMOUNT_SUBJECT_RE.search(paragraph))
                    ratio_mentioned = bool(_RATIO_PHRASE_RE.search(paragraph))
                    ratio_declined = any(
                        cur is not None and prior is not None and cur < prior - 0.01
                        for cur, prior in (
                            (metrics.get("ratio_attr"), metrics.get("prior_ratio_attr")),
                            (metrics.get("ratio_total"), metrics.get("prior_ratio_total")),
                        )
                    )
                    if "唯一" in clause and not amount_mentioned and (
                            ratio_declined or ratio_mentioned):
                        detail = ("同段唯一明确指标为覆盖比且同比下降" if ratio_declined
                                  else "同段唯一明确指标为覆盖比但缺上年同期")
                        findings.append(_finding(
                            "semantic-cashflow-trend", "error",
                            f"「现金流…唯一反向改善」未限定金额或覆盖比，而{detail}；"
                            "无同口径 prior 不得作趋势判断，改善对象必须明确"
                            "（OCF 金额/覆盖比/利润分别核）",
                            doc=doc, line=line_no))
                    else:
                        findings.append(_finding(
                            "semantic-cashflow-trend", "warning",
                            "改善对象未限定为 OCF 金额/覆盖比/利润；同段可能同时存在"
                            "金额上升与覆盖比下降，趋势一致性未验证（不据此判错）",
                            doc=doc, line=line_no))

            # 覆盖比数值：按断言期间 + 文本明确的分母口径同口径复算。
            for clause in clauses:
                if not _RATIO_PHRASE_RE.search(clause) or _AGGREGATE_RATIO_RE.search(clause):
                    continue
                displayed = _ratio_near_phrase(clause)
                if displayed is None:
                    continue
                metrics, period, period_known = metrics_for(clause)
                if metrics is None and not period_known and sent_period:
                    if sent_period not in cache:
                        cache[sent_period] = _cashflow_for_period(
                            collection, docs, sent_period)
                    metrics, period, period_known = cache[sent_period], sent_period, True
                if metrics is None and not period_known and sent_latest:
                    metrics, period = global_metrics, ""
                if metrics is None:
                    if not has_data:
                        continue
                    findings.append(_finding(
                        "semantic-cashflow-caliber", "warning",
                        f"覆盖比 {displayed:.2f} 的断言期间"
                        + (f" {period}" if period_known and period else "")
                        + " 数据不可得/未识别；未用全球最新报表代替",
                        doc=doc, line=line_no))
                    continue
                cur, prior, label, explicit = _select_ratio(metrics, clause)
                merged_is_explicit = bool(re.search(r"合并(?:净利润|口径)", clause))
                merged_warned = False
                if explicit:
                    if cur is None:
                        findings.append(_finding(
                            "semantic-cashflow-caliber", "warning",
                            f"文本明确「{label}」口径，但该期间数据不可得；未据此复算",
                            doc=doc, line=line_no))
                    elif displayed is not None:
                        mismatch = abs(displayed - cur) > 0.05
                        if (mismatch and prior is not None
                                and abs(displayed - prior) <= 0.011
                                and not (merged_is_explicit and not metrics.get("merged_evidence"))):
                            findings.append(_finding(
                                "semantic-cashflow-period", "error",
                                f"{label}覆盖比 {displayed:.2f} 与上年同期 {prior:.2f} 一致、"
                                f"而本期为 {cur:.2f}——疑似错期引用",
                                doc=doc, line=line_no))
                        elif merged_is_explicit and not metrics.get("merged_evidence"):
                            # R3：net_profit 字段名不能证明合并；未核合并不 error
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "warning",
                                f"文本「合并口径」覆盖比 {displayed:.2f}，数据复算 "
                                f"{cur:.2f}，但 net_profit 无来源/口径核验证据"
                                "（legacy 可能由归母回填）；未用其作 error 拦截",
                                doc=doc, line=line_no))
                            merged_warned = True
                        elif mismatch:
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "error",
                                f"文本 {label}覆盖比 {displayed:.2f} 与同报告期同口径复算 "
                                f"{cur:.2f} 不一致（分母口径或期间错误）",
                                doc=doc, line=line_no))
                    np_total_val = metrics.get("np_total")
                    if merged_is_explicit:
                        if np_total_val is None:
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "warning",
                                "文本称「合并净利润」为分母，但该期间合并净利润字段不可得；"
                                "未据此复算",
                                doc=doc, line=line_no))
                        elif not metrics.get("merged_evidence") and not merged_warned:
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "warning",
                                "文本称「合并净利润」为分母，但 net_profit 只是字段名，"
                                "不能证明合并口径（legacy producer 可能由归母回填）；"
                                "无法核合并时按未验证，不拦合法原文",
                                doc=doc, line=line_no))
                        elif metrics.get("np_attr") is not None and abs(
                                np_total_val - metrics["np_attr"]) < 1e-6:
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "warning",
                                "文本称「合并净利润」为分母，但合并与归母同值，口径无法区分",
                                doc=doc, line=line_no))
                else:
                    candidates = [
                        (metrics.get("ratio_attr"), metrics.get("prior_ratio_attr"),
                         "归母净利润", True),
                        (metrics.get("ratio_total"), metrics.get("prior_ratio_total"),
                         "合并净利润", bool(metrics.get("merged_evidence"))),
                    ]
                    current = [(c, lab, ok) for c, _, lab, ok in candidates if c is not None]
                    verified_current = [(c, lab) for c, lab, ok in current if ok]
                    if displayed is not None and current:
                        if any(abs(displayed - c) <= 0.011 for c, _lab, ok in current if ok):
                            pass
                        elif any(abs(displayed - c) <= 0.011 for c, _, ok in current if not ok):
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "warning",
                                f"覆盖比 {displayed:.2f} 与未核合并口径一致；口径证据不足，"
                                "不据此判错",
                                doc=doc, line=line_no))
                        elif any(p is not None and abs(displayed - p) <= 0.011
                                 for _, p, _, _ in candidates):
                            findings.append(_finding(
                                "semantic-cashflow-period", "error",
                                f"覆盖比 {displayed:.2f} 只与上年同期一致、与本期 "
                                f"{'、'.join(f'{c:.2f}（{lab}）' for c, lab, _ok in current)} "
                                "不一致——疑似错期引用",
                                doc=doc, line=line_no))
                        elif verified_current:
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "error",
                                f"文本覆盖比 {displayed:.2f} 与任何可核分母口径复算"
                                f"（{'、'.join(f'{c:.2f}（{lab}）' for c, lab in verified_current)}）"
                                "都不一致",
                                doc=doc, line=line_no))
                        else:
                            findings.append(_finding(
                                "semantic-cashflow-caliber", "warning",
                                f"文本覆盖比 {displayed:.2f} 与可得分母口径复算不一致，"
                                "但口径未核；不据此判错",
                                doc=doc, line=line_no))
                    if displayed is not None or re.search(
                            r"覆盖(?:充分|良好|优秀|偏低|不足)|现金(?:流)?健康", clause):
                        details = "、".join(f"{c:.2f}（{lab}）" for c, lab, _ in current)
                        findings.append(_finding(
                            "semantic-cashflow-caliber", "warning",
                            "覆盖比分母只写「净利润」未标注归母/合并"
                            + (f"；可得分母口径复算：{details}" if details else "；口径数据不可得")
                            + "。须明确代理范围差异",
                            doc=doc, line=line_no))
            if _EXCLUDE_PAPER_RE.search(sent):
                if not _working_capital_evidence(docs):
                    findings.append(_finding(
                        "semantic-cashflow-quality-unsupported", "error",
                        "仅凭单期覆盖比断言排除「纸面利润」，缺少营运资本/现金流附注"
                        "证据（应收、存货、应付拆分）；单比值不能排除替代解释",
                        doc=doc, line=line_no))
                else:
                    findings.append(_finding(
                        "semantic-cashflow-quality-scope", "warning",
                        "覆盖比（合并 OCF / 归母 NP 为代理口径）配合应收/存货字段仍不足以"
                        "排除纸面利润；质量结论须以营运资本附注的实读证据限定范围",
                        doc=doc, line=line_no))
    return findings

def _ratio_near_phrase(clause: str) -> float | None:
    """取短语后紧邻的**当期**比值；区间「从 X 降至 Y」取 Y，均值/窗口不算。"""
    m = _RATIO_PHRASE_RE.search(clause)
    if not m:
        return None
    tail = clause[m.end():m.end() + 32]
    if _AGGREGATE_RATIO_RE.search(tail[:12]):
        return None
    ranged = re.search(
        r"(?:从|由)\s*(\d+\.\d+)\s*(?:降至|下降至|降到|下降为|->|→|至)\s*(\d+\.\d+)", tail)
    if ranged:
        value = float(ranged.group(2))
        return value if 0 <= value <= 20 else None
    arrow = re.search(r"(\d+\.\d+)\s*(?:->|→)\s*(\d+\.\d+)", tail)
    if arrow:
        value = float(arrow.group(2))
        return value if 0 <= value <= 20 else None
    mm = re.match(r"[^0-9+\-]{0,12}([+-]?\d+\.\d+)", tail)
    if not mm:
        return None
    after = tail[mm.end():mm.end() + 1]
    if after == "%":
        return None
    value = float(mm.group(1))
    return value if 0 <= value <= 20 else None


# ─────────────────────────────────────────────────────────────────────────────
# 一手材料读取/抽取证据（W1-3）
# ─────────────────────────────────────────────────────────────────────────────

def _read_evidence_entries(doc: _Doc) -> list[dict]:
    raw = doc.read_evidence
    return raw if isinstance(raw, list) else []


def _collect_read_evidence(sections: list[dict]) -> list[dict]:
    out: list[dict] = []
    for sec in sections:
        raw = sec.get("read_evidence") if isinstance(sec, dict) else None
        if not isinstance(raw, list):
            continue
        for entry in raw:
            if isinstance(entry, dict):
                item = dict(entry)
                item["_section"] = str(sec.get("module") or sec.get("position") or "")
                out.append(item)
    return out


def _read_evidence_valid(entry: dict) -> list[str]:
    errs: list[str] = []
    status = str(entry.get("status") or "")
    if status not in _READ_STATUSES:
        errs.append(f"read_evidence.status 非法: {status!r}")
        return errs
    if status != "not_attempted":
        if not (entry.get("source_url") or entry.get("source_path")):
            errs.append("read_evidence 非未尝试状态须有 source_url 或 source_path")
        if not entry.get("fetched_at"):
            errs.append("read_evidence 非未尝试状态须有 fetched_at（实际读取时点）")
    if status in ("partial_read", "full_read"):
        if not entry.get("location"):
            errs.append("read_evidence 部分/完整读取须有 location（原文页/段/表定位）")
        if not entry.get("period"):
            errs.append("read_evidence 部分/完整读取须有 period（披露期）")
    fields = entry.get("fields")
    if fields is not None:
        if not isinstance(fields, dict):
            errs.append("read_evidence.fields 必须为对象")
        else:
            for key, state in fields.items():
                if state not in _FIELD_STATUSES:
                    errs.append(f"read_evidence.fields[{key}] 非法状态: {state!r}")
    return errs


def _has_read(sections: list[dict], *needles: str, statuses: tuple[str, ...] = ("partial_read", "full_read")) -> bool:
    for entry in _collect_read_evidence(sections):
        hay = " ".join(str(entry.get(k) or "") for k in ("source", "source_title", "location", "document", "kind"))
        if needles and not any(n.lower() in hay.lower() for n in needles):
            continue
        if str(entry.get("status") or "") in statuses:
            return True
    return False


_GAP_MARK_RE = re.compile(r"不可得|未披露|缺失|缺少|无数据|待补|证据缺口|未获取|尚未读取|未读取")
_MDA_TITLE_RE = re.compile(r"MD&A[^\n]{0,16}(?:快速扫描|扫描)")
_MDA_UNREAD_RE = re.compile(r"未读取\s*MD&A|未读[^。\n]{0,8}MD&A|MD&A[^。\n]{0,10}未(?:读取|读)|未读取[^。\n]{0,8}正文")


def _evidence_findings(docs: list[_Doc], sections: list[dict], collection: dict | None) -> list[dict]:
    findings: list[dict] = []
    for entry in _collect_read_evidence(sections):
        for err in _read_evidence_valid(entry):
            findings.append(_finding(
                "semantic-read-evidence-incomplete", "error",
                f"读取证据不完整：{err}", section=entry.get("_section", "")))
    # 字段级证据索引：extracted 的字段名
    extracted_terms: set[str] = set()
    for entry in _collect_read_evidence(sections):
        for key, state in (entry.get("fields") or {}).items():
            if state == "extracted":
                extracted_terms.add(str(key))
    mda_read = _has_read(sections, "MD&A", "管理层讨论", "管理层论述")
    if mda_read:
        extracted_terms.add("mda")

    latest_inventory = latest_ar = None
    rows = sorted(_financial_rows(collection), key=lambda r: _norm_ed(r.get("end_date")))
    if rows:
        latest_inventory = _as_num(rows[-1].get("inventory"))
        latest_ar = _as_num(rows[-1].get("accounts_receiv"))
    event_texts = " ".join(
        str(e.get("title") or e.get("event") or "") for e in _events(collection))

    for doc in docs:
        for line_no, line in _split_sentences(doc.text):
            if _MDA_TITLE_RE.search(line):
                if _MDA_UNREAD_RE.search(doc.text):
                    findings.append(_finding(
                        "semantic-mdna-title-unread", "error",
                        "标题使用「MD&A 快速扫描」，但正文同时声明未读取 MD&A 正文；"
                        "标题与实际读取内容不一致——只有读取管理层正文时才能称扫描",
                        doc=doc, line=line_no))
                elif not mda_read:
                    findings.append(_finding(
                        "semantic-mdna-title-unverified", "warning",
                        "标题称「MD&A 快速扫描」，但没有 MD&A/管理层论述原文读取记录；"
                        "该块可能只是财务指标自动计算",
                        doc=doc, line=line_no))
            if not _GAP_MARK_RE.search(line):
                continue
            # 字段级矛盾：已抽取却写不可得
            if re.search(r"存货", line) and not re.search(r"分项|分类|明细|跌价|结构", line):
                if latest_inventory is not None or any(
                        "inventory" in t.lower() or "存货" in t for t in extracted_terms):
                    findings.append(_finding(
                        "semantic-gap-contradicts-source", "error",
                        "文本称存货数据不可得/缺失，但当次数据或读取证据已有存货字段；"
                        "缺口须精确到字段（分项/跌价准备），不能把已取到的总量写成缺失",
                        doc=doc, line=line_no))
            if re.search(r"应收", line) and not re.search(r"账龄|明细|分项", line):
                if latest_ar is not None or any(
                        "accounts_receiv" in t.lower() or "应收" in t for t in extracted_terms):
                    findings.append(_finding(
                        "semantic-gap-contradicts-source", "error",
                        "文本称应收数据不可得/缺失，但当次数据或读取证据已有应收字段",
                        doc=doc, line=line_no))
            if re.search(r"分红|派息|股息", line):
                if any("dividend" in t.lower() or "分红" in t for t in extracted_terms) or re.search(
                        r"分红|派息|权益分派", event_texts):
                    findings.append(_finding(
                        "semantic-gap-contradicts-source", "error",
                        "文本把分红记录列为不可得/待补，但当次读取证据或公告事件已有分红信息；"
                        "「不可得」只能用于一手报告与已尝试来源均无数据",
                        doc=doc, line=line_no))
            if re.search(r"配售|H\s*股", line):
                if any(re.search(r"placement|配售|h.?share", t, re.I) for t in extracted_terms):
                    findings.append(_finding(
                        "semantic-gap-contradicts-source", "error",
                        "文本把配售/H 股资料列为不可得，但读取证据已有该事实",
                        doc=doc, line=line_no))
            if re.search(r"MD&A|管理层", line) and _MDA_UNREAD_RE.search(line) and mda_read:
                findings.append(_finding(
                    "semantic-gap-contradicts-source", "error",
                    "文本称未读取 MD&A，但读取证据显示已读取/部分读取",
                    doc=doc, line=line_no))
        # 原文核验声明：必须有实际读取记录
        for line_no, sent in _split_sentences(doc.text):
            if re.search(r"已(?:阅读|读取|核对|核验)[^。；\n]{0,16}(?:半年报|年报|定期报告|招股书|公告全文|原文|MD&A)", sent):
                if not _has_read(sections, "MD&A", "管理层", "年度报告", "半年度报告", "定期报告", "招股书", "公告"):
                    findings.append(_finding(
                        "semantic-source-claim-unverified", "error",
                        "文本声称已阅读/核对一手材料，但没有可回查的读取证据"
                        "（来源、披露期、读取时点、页/段定位、绑定 fact）；"
                        "采集来源状态不等于原文已读",
                        doc=doc, line=line_no))
    return findings


# ─────────────────────────────────────────────────────────────────────────────
# 分部（W1-4）
# ─────────────────────────────────────────────────────────────────────────────

_SPLIT_ITEM_RE = re.compile(r"[、,，/]|和|及")
_ITEM_SUFFIX_RE = re.compile(r"(?:电池)?系统$|业务$|分部$|产品$|服务$")
_GENERIC_ALIASES = {"其他", "业务", "分部", "产品", "服务", "回收", "材料", "板块"}


def _match_parts(name: str) -> list[str]:
    parts = [p.strip() for p in _SPLIT_ITEM_RE.split(str(name or "")) if p.strip()]
    meaningful = [p for p in parts if p not in _GENERIC_ALIASES and len(p) >= 2]
    return meaningful or parts


def _alias_tokens(name: str) -> list[str]:
    raw = str(name or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in _SPLIT_ITEM_RE.split(raw) if p.strip()]
    tokens = [raw, *parts]
    for part in list(parts):
        stripped = _ITEM_SUFFIX_RE.sub("", part)
        if stripped and stripped != part:
            tokens.append(stripped)
    # 去重、保长优先
    return list(dict.fromkeys(sorted(tokens, key=len, reverse=True)))


def _match_item(sentence: str, items: list[str]) -> str | None:
    best = None
    for item in items:
        for token in _alias_tokens(item):
            if token in _GENERIC_ALIASES or len(token) < 2:
                continue
            if token in sentence:
                if best is None or len(token) > len(best[1]):
                    best = (item, token)
    return best[0] if best else None


def _segment_metric_table(collection: dict | None) -> dict:
    """返回 {type: {period: {item: {...}}}}，附最新期与同比对齐结果。"""
    rows = _dim_data(collection, "segments")
    if not isinstance(rows, list):
        return {}
    cutoff = generation_cutoff(collection)
    by_type: dict[str, dict[str, dict[str, dict]]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("_undisclosed"):
            continue
        ed = _norm_ed(row.get("end_date"))
        item = str(row.get("item") or "").strip()
        if not ed or not item:
            continue
        if cutoff and ed > cutoff:
            continue
        by_type.setdefault(str(row.get("type") or "product"), {}).setdefault(ed, {})[item] = {
            "sales": _as_num(row.get("sales")),
            "profit": _as_num(row.get("profit")),
            "margin": _as_num(row.get("margin_pct")),
        }
    out: dict[str, dict] = {}
    for seg_type, periods in by_type.items():
        latest = max(periods)
        prior_ed = _prior_year_ed(latest)
        prior = periods.get(prior_ed) or {}
        items = periods[latest]
        metrics: dict[str, dict] = {}
        for item, row in items.items():
            yoy, align, naive = _align_yoy(item, row, prior)
            metrics[item] = {**row, "yoy": yoy, "align": align, "naive_yoy": naive}
        out[seg_type] = {
            "period": latest, "prior_period": prior_ed if prior else "",
            "items": metrics, "periods": periods,
        }
    return out


def _align_yoy(item: str, row: dict, prior: dict) -> tuple[float | None, str, float | None]:
    sales = row.get("sales")
    if sales is None or sales <= 0:
        return None, "missing", None
    naive = None
    if item in prior and prior[item].get("sales"):
        naive = (sales / prior[item]["sales"] - 1) * 100
    parts = [p.strip() for p in _SPLIT_ITEM_RE.split(item) if p.strip()]
    if naive is None and parts:
        # 朴素匹配：只取合并名称的第一段（issue #37：+138.5% 的来源）
        for prior_item, prow in prior.items():
            if (prior_item == parts[0] or prior_item.endswith(parts[0])) and prow.get("sales"):
                naive = (sales / prow["sales"] - 1) * 100
                break
    if len(parts) >= 2:
        matched: dict[str, dict] = {}
        for part in _match_parts(item):
            hit = None
            for prior_item, prow in prior.items():
                if prior_item == part or prior_item.endswith(part) or part in prior_item:
                    hit = (prior_item, prow)
                    break
            if hit is None:
                matched = {}
                break
            matched[hit[0]] = hit[1]  # 同一 prior 行被多个片段命中时只计一次
        if matched and all(prow.get("sales") for prow in matched.values()):
            base = sum(prow["sales"] for prow in matched.values())
            if base > 0:
                return (sales / base - 1) * 100, "alias_sum", naive
        if matched:
            return None, "partial_alias", naive
    if naive is not None and abs(naive) < 1e6:
        return naive, "exact", naive
    return None, "missing", naive


def _overall_from_collection(collection: dict | None) -> tuple[float | None, float | None]:
    rows = sorted(_financial_rows(collection), key=lambda r: _norm_ed(r.get("end_date")))
    if not rows:
        return None, None
    latest = rows[-1]
    prior = next((r for r in rows if _norm_ed(r.get("end_date")) == _prior_year_ed(_norm_ed(latest.get("end_date")))), None)
    rev = _as_num(latest.get("revenue"))
    margin = _as_num(latest.get("grossprofit_margin"))
    if margin is None:
        margin = _as_num(latest.get("gross_margin"))
    growth = None
    if prior is not None and rev is not None:
        rev_prior = _as_num(prior.get("revenue"))
        if rev_prior is not None and rev_prior > 0:
            growth = (rev / rev_prior - 1) * 100
    return growth, margin


def _overall_from_text(doc: _Doc) -> tuple[float | None, float | None]:
    text = _strip_refs(doc.text)
    growth = margin = None
    m = re.search(r"营收[^。\n]{0,40}?同比\s*([+-]?\d+(?:\.\d+)?)\s*%", text)
    if m:
        growth = float(m.group(1))
    m = re.search(r"(?:综合毛利率|毛利率)\s*(?:为|：|:|约)?\s*([+-]?\d+(?:\.\d+)?)\s*%", text)
    if m:
        margin = float(m.group(1))
    return growth, margin


def _text_segment_rows(doc: _Doc) -> list[dict]:
    """不依赖 collection：从表头列名解析分部表（用于终稿自洽检查）。"""
    out: list[dict] = []
    for header, rows in _iter_tables(doc.text):
        if not any(re.search(r"分部|业务|板块|收入", h) for h in header):
            continue
        if not any(re.search(r"毛利率|毛利", h) for h in header):
            continue
        sales_idx = _header_index(header, r"收入")
        share_idx = _header_index(header, r"占比|比重")
        margin_idx = _header_index(header, r"毛利率")
        yoy_idx = _header_index(header, r"同比|增速")
        for line_no, cells in rows:
            name = cells[0] if cells else ""
            if not name or re.search(r"合计|总计|^[-—]+$", name):
                continue
            out.append({
                "name": name,
                "sales": _first_num(_cell(cells, sales_idx)),
                "share": _first_num(_cell(cells, share_idx)),
                "margin": _first_num(_cell(cells, margin_idx)),
                "yoy": _first_num(_cell(cells, yoy_idx)),
                "yoy_cell": _cell(cells, yoy_idx),
                "line": line_no,
            })
    return out


def _segment_findings(docs: list[_Doc], collection: dict | None) -> list[dict]:
    findings: list[dict] = []
    seg = _segment_metric_table(collection)
    overall_growth, overall_margin = _overall_from_collection(collection)
    for doc in docs:
        if overall_growth is None and overall_margin is None:
            overall_growth, overall_margin = _overall_from_text(doc)
        rows = _text_segment_rows(doc)
        # 用 collection 计算的分部指标补全/校验表格
        computed: dict[str, dict] = {}
        for seg_type, payload in seg.items():
            for item, m in payload["items"].items():
                computed[item] = {**m, "type": seg_type, "period": payload["period"]}
        for row in rows:
            match = _match_item(row["name"], list(computed)) if computed else None
            if not match:
                continue
            m = computed[match]
            if row["yoy"] is None and m.get("yoy") is not None:
                findings.append(_finding(
                    "semantic-segment-table-incomplete", "error",
                    f"分部表「{row['name']}」缺同比，但同报告期数据可复算 "
                    f"{m['yoy']:+.2f}%（{m.get('align')} 对齐）；完整表才能支持"
                    "「唯一/最高」等比较结论",
                    doc=doc, line=row["line"]))
            elif row["yoy"] is not None and m.get("yoy") is not None:
                if abs(row["yoy"] - m["yoy"]) > 0.11:
                    naive = m.get("naive_yoy")
                    naive_text = f"{naive:+.2f}%" if naive is not None else "不可得"
                    findings.append(_finding(
                        "semantic-segment-alias-conflict", "error",
                        f"分部「{row['name']}」表内同比 {row['yoy']:+.2f}% 与同报告期"
                        f"对齐复算 {m['yoy']:+.2f}% 不一致（名称变更/合并口径："
                        f"{m.get('align')}；朴素匹配为 {naive_text}）；"
                        "别名不可对齐时须保留未验证，不能直接比较",
                        doc=doc, line=row["line"]))
        # 极值/唯一断言
        metric_items = computed or {
            row["name"]: {
                "yoy": row["yoy"], "margin": row["margin"], "sales": row["sales"],
            }
            for row in rows
        }
        item_names = list(metric_items)
        for line_no, sent in _split_sentences(doc.text):
            if not re.search(r"唯一|最高|最低|最强|最大|最小", sent):
                continue
            if not re.search(r"分部|业务|板块", sent) and not _match_item(sent, item_names):
                continue
            claimed = _match_item(sent, item_names)
            if not claimed:
                continue
            metrics = metric_items[claimed]
            if re.search(r"同时", sent) and re.search(r"增速|增长", sent) and re.search(r"毛利", sent):
                base_growth, base_margin = overall_growth, overall_margin
                if base_growth is None:
                    ys = [m["yoy"] for m in metric_items.values() if m.get("yoy") is not None]
                    base_growth = sorted(ys)[len(ys) // 2] if ys else None
                if base_margin is None:
                    ms = [m["margin"] for m in metric_items.values() if m.get("margin") is not None]
                    base_margin = sorted(ms)[len(ms) // 2] if ms else None
                claimed_metric = metric_items.get(claimed) or {}
                if claimed_metric.get("yoy") is None or claimed_metric.get("margin") is None:
                    findings.append(_finding(
                        "semantic-segment-claim-unverified", "error",
                        f"「{claimed}」缺同比或毛利率读数，无法支撑「唯一同时具备"
                        "高增速与高毛利」的判断",
                        doc=doc, line=line_no))
                    continue
                quals = []
                missing = []
                for name, m in metric_items.items():
                    if m.get("yoy") is None or m.get("margin") is None:
                        missing.append(name)
                        continue
                    if (base_growth is not None and base_margin is not None
                            and m["yoy"] > base_growth and m["margin"] > base_margin):
                        quals.append(name)
                if base_growth is None or base_margin is None:
                    findings.append(_finding(
                        "semantic-segment-claim-unverified", "warning",
                        "「唯一同时具备高增速与高毛利」缺少公司整体增速/毛利率或分部"
                        "中位数基准；唯一性未验证",
                        doc=doc, line=line_no))
                    continue
                if missing and not computed:
                    findings.append(_finding(
                        "semantic-segment-claim-unverified", "error",
                        f"「唯一同时具备高增速与高毛利」缺少可比同比/毛利率（{('、'.join(missing[:3]))}），"
                        "无法支持唯一性判断",
                        doc=doc, line=line_no))
                    continue
                if quals and claimed not in quals:
                    findings.append(_finding(
                        "semantic-segment-counterexample", "error",
                        f"「{claimed}」不满足本句的增速+毛利组合条件（比较基准：公司整体"
                        f"营收同比 {base_growth:+.2f}%、综合毛利率 {base_margin:.2f}%），"
                        "该断言不能成立",
                        doc=doc, line=line_no))
                elif len(quals) > 1:
                    others = [q for q in quals if q != claimed]
                    findings.append(_finding(
                        "semantic-segment-counterexample", "error",
                        f"「{claimed}」并非唯一同时具备高增速与高毛利的分部："
                        f"{('、'.join(others))} 也满足（比较基准：公司整体营收同比 "
                        f"{base_growth:+.2f}%、综合毛利率 {base_margin:.2f}%）",
                        doc=doc, line=line_no))
            elif re.search(r"毛利率[^。]{0,6}(?:最高|最低)|(?:最高|最低)[^。]{0,6}毛利率", sent):
                vals = [(n, m.get("margin")) for n, m in metric_items.items() if m.get("margin") is not None]
                if vals:
                    extreme = max(vals, key=lambda x: x[1]) if "最高" in sent else min(vals, key=lambda x: x[1])
                    if extreme[0] != claimed:
                        findings.append(_finding(
                            "semantic-segment-counterexample", "error",
                            f"「{claimed}」不是毛利率{'最高' if '最高' in sent else '最低'}的分部："
                            f"{extreme[0]} 为 {extreme[1]:.2f}%",
                            doc=doc, line=line_no))
            elif re.search(r"增速[^。]{0,6}(?:最高|最快)|增长[^。]{0,6}最快", sent):
                vals = [(n, m.get("yoy")) for n, m in metric_items.items() if m.get("yoy") is not None]
                if vals:
                    extreme = max(vals, key=lambda x: x[1])
                    if extreme[0] != claimed:
                        findings.append(_finding(
                            "semantic-segment-counterexample", "error",
                            f"「{claimed}」不是增速最高的分部：{extreme[0]} 为 "
                            f"{extreme[1]:+.2f}%",
                            doc=doc, line=line_no))
        # mix/率差归因
        for line_no, sent in _split_sentences(doc.text):
            if not re.search(r"拉低|拖累|推升|抬高|导致", sent):
                continue
            if not re.search(r"综合毛利率|毛利率", sent):
                continue
            if not re.search(r"占比|结构|mix|权重", sent, re.I):
                continue
            if re.search(r"假说|待验证|推测|可能|或许|不排除|尚需|未(?:能)?区分", sent):
                continue
            paragraph = _paragraph_of(doc.text, sent)
            decomposition = bool(re.search(r"(?:结构|mix|权重|率差)[^。\n]{0,32}?[+-]?\d+(?:\.\d+)?\s*pp", paragraph, re.I)) and (
                len(_PP_RE.findall(paragraph)) >= 2
                or bool(re.search(r"权重\s*[×*x]", paragraph)))
            if not decomposition:
                findings.append(_finding(
                    "semantic-segment-mix-attribution", "error",
                    "把综合毛利率变化确定归因于收入结构/mix，但没有可复算的前后期"
                    "收入权重×分部毛利率拆解；无拆解只能作有依据的假说并标待验证",
                    doc=doc, line=line_no))
            else:
                stated = re.search(r"结构(?:效应|影响)[^。\n]{0,24}?([+-]?\d+(?:\.\d+)?)\s*pp", paragraph)
                calc = _mix_decomposition(seg, paragraph)
                if stated and calc is not None and abs(float(stated.group(1)) - calc["mix"]) > 0.06:
                    findings.append(_finding(
                        "semantic-segment-mix-attribution", "error",
                        f"文本结构效应 {float(stated.group(1)):+.2f}pp 与按同报告期权重复算 "
                        f"{calc['mix']:+.2f}pp 不一致（率差 {calc['rate']:+.2f}pp）",
                        doc=doc, line=line_no))
    return findings


def _paragraph_of(text: str, sent: str) -> str:
    pos = text.find(sent)
    if pos < 0:
        return sent
    start = max(0, text.rfind("\n\n", 0, pos))
    end = text.find("\n\n", pos)
    return text[start:end if end >= 0 else len(text)]


def _mix_decomposition(seg: dict, paragraph: str = "") -> dict | None:
    """按同 type 最新期与上年同期计算 mix/率差效应（pp）。

    段落点名了某个口径的分部（境内/境外）时优先用该口径；否则取第一个
    可算口径。不同口径的 mix 效应不可互换。
    """
    payloads = list(seg.values())
    if paragraph:
        scored = []
        for payload in payloads:
            hits = sum(1 for item in payload.get("items", {}) if _match_item(paragraph, [item]))
            scored.append((hits, payload))
        scored.sort(key=lambda x: x[0], reverse=True)
        if scored and scored[0][0] > 0:
            payloads = [scored[0][1]]
    for payload in payloads:
        prior = payload["periods"].get(payload["prior_period"]) if payload.get("prior_period") else None
        if not prior:
            continue
        cur = payload["items"]
        # 只使用两期都有、名称可对齐的分部
        pairs = []
        for item, m in cur.items():
            prow = prior.get(item)
            if prow is None and m.get("align") == "alias_sum":
                parts = _match_parts(item)
                matched = {pname: prow2 for pname, prow2 in prior.items()
                           if any(pname == p or pname.endswith(p) or p in pname for p in parts)}
                if matched and all(x.get("sales") for x in matched.values()):
                    profits = [x["profit"] for x in matched.values()
                               if x.get("profit") is not None]
                    prow = {
                        "sales": sum(x["sales"] for x in matched.values()),
                        "profit": sum(profits) if profits else None,
                    }
                    if prow["sales"] and prow["profit"] is not None:
                        prow["margin"] = prow["profit"] / prow["sales"] * 100
            if prow is None or prow.get("sales") is None or prow.get("margin") is None:
                continue
            if m.get("sales") is None or m.get("margin") is None:
                continue
            pairs.append((m["sales"], m["margin"], prow["sales"], prow["margin"]))
        if not pairs:
            continue
        cur_total = sum(p[0] for p in pairs)
        prior_total = sum(p[2] for p in pairs)
        if cur_total <= 0 or prior_total <= 0:
            continue
        mix = sum((c[0] / cur_total - c[2] / prior_total) * c[3] for c in pairs)
        rate = sum((c[0] / cur_total) * (c[1] - c[3]) for c in pairs)
        return {"mix": mix, "rate": rate, "period": payload["period"]}
    return None


# ─────────────────────────────────────────────────────────────────────────────
# 一致预期 / 定价动机（W1-5）
# ─────────────────────────────────────────────────────────────────────────────

_VERIFY_REQUIRED = ("publisher", "as_of", "sample", "location", "read_at")
_DERIVATION_RE = re.compile(r"前瞻|对应|据此|因此|所以|结论|印证|计算|推导|目标价|核心判断|估值")
# 终稿无段上下文时，只有强核心使用才升为 error；一般证据底稿的「计算式见
# facts」等只记 warning（未验证），避免把合法报道口径数值误杀。
_CORE_DERIVATION_RE = re.compile(
    r"前瞻\s*PE|目标价|核心判断|核心结论|估值区间|据此|因此|所以|印证")
_EXCLUSION_RE = re.compile(r"不参与|不用于|不计入|仅作线索|不作为|未用于|不采用")
_MOTIVE_RE = re.compile(r"定价(?:重心|逻辑|动机|的是|在)|市场(?:正在)?定价|定价的是")
_CERTAINTY_RE = re.compile(r"说明|证明|表明|意味着|反映|显示|不可能|必然")
_HEDGE_RE = re.compile(r"推测|待验证|假说|可能|或许|不排除|待核|需要验证|需验证|有待验证|待核验")


_CONSENSUS_FIELD_RE = re.compile(
    r"检索|一致预期|目标价|机构|研报|预测|传闻|forecast|rating|target|consensus", re.I)


def _fact_is_consensus(fact: dict) -> bool:
    """一致预期/研报预测/目标价等**二手预测**口径。

    不能把所有外部 URL 都当一致预期：财报/公告原文收入、现金流等事实可凭
    read_evidence 的原文定位+抽取绑定进入论证。
    """
    field = str(fact.get("field") or "")
    if _CONSENSUS_FIELD_RE.search(field):
        return True
    verification = fact.get("verification")
    if isinstance(verification, dict):
        # publisher/sample/forecast_year 是预测/机构口径的元数据指纹
        if any(k in verification for k in ("publisher", "sample", "forecast_year")):
            return True
    return False


def _fact_verified(fact: dict) -> bool:
    verification = fact.get("verification")
    return isinstance(verification, dict) and verification.get("status") == "verified"


def _read_bound_fact_ids(doc: _Doc) -> set[str]:
    """read_evidence 中「部分/完整读取 + 有定位/期间 + 至少一个字段已抽取」绑定的事实。

    仅有 URL/标题/下载不算；必须实际读取并抽取，且 fact_ids 明确绑定。
    """
    bound: set[str] = set()
    for entry in doc.read_evidence:
        if str(entry.get("status") or "") not in ("partial_read", "full_read"):
            continue
        if not entry.get("location") or not entry.get("period"):
            continue
        if not (entry.get("source_url") or entry.get("source_path")):
            continue
        fields = entry.get("fields") or {}
        if not isinstance(fields, dict):
            continue
        if not any(state == "extracted" for state in fields.values()):
            continue
        for fid in entry.get("fact_ids") or []:
            bound.add(str(fid))
    return bound


def _verification_errors(fact: dict) -> list[str]:
    verification = fact.get("verification")
    if not isinstance(verification, dict):
        return []
    status = verification.get("status")
    if status not in ("verified", "unverified", "pending"):
        return [f"verification.status 非法: {status!r}"]
    if status != "verified":
        return []
    missing = [k for k in _VERIFY_REQUIRED if not verification.get(k)]
    if not verification.get("source_url") and not verification.get("source_path"):
        missing.append("source_url/source_path")
    return [f"声称已验证但缺 {', '.join(missing)}"] if missing else []


def _consensus_findings(docs: list[_Doc], sections: list[dict],
                        *, require_core: bool = True) -> list[dict]:
    findings: list[dict] = []
    for doc in docs:
        for fa in doc.facts:
            for err in _verification_errors(fa):
                findings.append(_finding(
                    "semantic-consensus-metadata-incomplete", "error",
                    f"事实 {fa.get('id')}: {err}；元数据齐全本身不等于数字已核，"
                    "须有原出处定位与实际读取依据",
                    doc=doc, line=0))
        if require_core and not doc.core:
            continue
        read_bound = _read_bound_fact_ids(doc)
        for line_no, sent in _split_sentences(doc.text):
            # 按从句判断「使用语境」：同一句里的估值结论不该把条件从句中的
            # 已披露基数一并升级为 error。
            clauses = _CLAUSE_SPLIT_RE.split(sent)
            for ci, clause in enumerate(clauses):
                refs = [m.group(1) for m in _FACT_REF_RE.finditer(clause)]
                # 紧邻的承接从句（「…，对应前瞻 PE」）属于同一事实的使用语境；
                # 但纯推论从句（「则…」）不把前一句的已披露基数升级为 error。
                follow = clauses[ci + 1] if ci + 1 < len(clauses) else ""
                if not re.match(r"\s*(对应|据此|因此|所以|意味着|说明|表明|印证|使得|从而|进而)",
                                follow):
                    follow = ""
                context = f"{clause}，{follow}" if follow else clause
                for fid in refs:
                    fa = doc.fact(fid)
                    if not fa or _fact_verified(fa):
                        continue
                    if _EXCLUSION_RE.search(context):
                        continue
                    strong = bool(_CORE_DERIVATION_RE.search(context)
                                  or re.search(r"\d+\s*家机构", context))
                    weak = bool(_DERIVATION_RE.search(context))
                    if _fact_is_consensus(fa):
                        if strong:
                            findings.append(_finding(
                                "semantic-consensus-unverified", "error",
                                f"未核预测/一致预期 {fid}（{fa.get('field') or '无字段'}）"
                                "参与核心推导/结论；metadata、publisher、source_url 齐全"
                                "均不等于数字已核，须有原出处定位与实读依据，否则只能"
                                "留在待核线索",
                                doc=doc, line=line_no))
                            break
                        if weak:
                            findings.append(_finding(
                                "semantic-consensus-unverified", "warning",
                                f"未核预测/一致预期 {fid}（{fa.get('field') or '无字段'}）"
                                "用于推导/计算，未验证；未进入核心判断前保留待核状态",
                                doc=doc, line=line_no))
                            break
                        continue
                    # 非预测口径：原文事实。已读并抽取绑定 → 允许作为有来源论证。
                    if fid in read_bound:
                        continue
                    if fa.get("source_url") and not fa.get("source_path"):
                        # 只有 URL/元数据，没有读取证据：来源核验透明，但不升级为
                        # 未核一致预期 error（也不把 URL 当独立复检）。
                        if strong or weak:
                            findings.append(_finding(
                                "semantic-consensus-unverified", "warning",
                                f"外部事实 {fid}（{fa.get('field') or '无字段'}）仅有 "
                                "source_url/元数据，无 read_evidence 原文定位与抽取绑定；"
                                "来源核验未完成，不视为已独立复检",
                                doc=doc, line=line_no))
                            break
    return findings


def _pricing_motive_findings(docs: list[_Doc]) -> list[dict]:
    findings: list[dict] = []
    for doc in docs:
        for line_no, sent in _split_sentences(doc.text):
            if not _MOTIVE_RE.search(sent):
                continue
            if not _CERTAINTY_RE.search(sent):
                continue
            if _HEDGE_RE.search(sent):
                continue
            findings.append(_finding(
                "semantic-pricing-motive-claim", "error",
                "把市场定价动机写成确定结论（说明/证明/意味着），但没有参与者证据；"
                "动机归因缺直接证据时只能作有依据的待验证假说，并列出竞争解释",
                doc=doc, line=line_no))
    return findings


# ─────────────────────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────────────────────

def _section_docs(sections: list[dict]) -> list[_Doc]:
    docs: list[_Doc] = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        text = f"{sec.get('facts_md') or ''}\n{sec.get('analysis_md') or ''}".strip()
        if not text:
            continue
        facts = [f for f in (sec.get("facts") or []) if isinstance(f, dict)]
        doc = _Doc(
            text=text,
            module=str(sec.get("module") or ""),
            position=str(sec.get("position") or ""),
            title=str(sec.get("title") or ""),
            facts=facts,
            read_evidence=(
                [e for e in sec.get("read_evidence") if isinstance(e, dict)]
                if isinstance(sec.get("read_evidence"), list) else []
            ),
            source="section",
        )
        docs.append(doc)
    return docs


def analyze(sections: list[dict] | None = None,
            collection: dict | None = None,
            *, text: str | None = None) -> list[dict]:
    """检查分析段/最终正文的语义一致性，返回 finding 列表。

    - ``sections``：同代 analysis.json 段（facts 的事实源）。
    - ``collection``：封存 collection（仅 pre-render 提供）；缺省时数据依赖
      关系一律如实标未验证。
    - ``text``：最终 MD。给出时以正文为检查对象（行号可直接定位），
      sections 仅用于事实解析；不给时逐段检查。
    """
    payload = [s for s in (sections or []) if isinstance(s, dict)]
    section_docs = _section_docs(payload)
    text_doc: _Doc | None = None
    if text is not None and str(text).strip():
        text_doc = _Doc(text=str(text), source="text")
        for sec in payload:
            text_doc.facts.extend(f for f in (sec.get("facts") or []) if isinstance(f, dict))
            if isinstance(sec.get("read_evidence"), list):
                text_doc.read_evidence.extend(
                    e for e in sec["read_evidence"] if isinstance(e, dict))
        check_docs = [text_doc]
    else:
        check_docs = section_docs

    findings: list[dict] = []
    if isinstance(collection, dict):
        selection = select_financial_rows(collection)
        if selection["raw_count"] and not selection["cutoff_known"]:
            findings.append({
                "rule_id": "semantic-publication-cutoff-unverified",
                "severity": "warning",
                "message": "研究截止不可判定（缺 fetched_at/collection_completed_at/"
                           "collection_started_at）：未过滤未来披露，数据依赖关系未验证",
                "line": 0,
            })
        if selection["missing_ann"]:
            findings.append({
                "rule_id": "semantic-publication-cutoff-unverified",
                "severity": "warning",
                "message": "报告期无公告日、公告时点未核: "
                           + "、".join(selection["missing_ann"][:6]),
                "line": 0,
            })
    findings.extend(_scenario_findings(check_docs))
    findings.extend(_cashflow_findings(check_docs, collection))
    findings.extend(_evidence_findings(check_docs, payload, collection))
    findings.extend(_segment_findings(check_docs, collection))
    # 事实级元数据与未核使用检查始终针对段（同代侧车的事实 id 是**段内唯一**，
    # 终稿文本跨段引用会有 F1/F25 等同名冲突，不能按 id 猜段）。文本自洽的其他
    # 检查已由 text_doc 覆盖。
    findings.extend(_consensus_findings(section_docs, payload))
    findings.extend(_pricing_motive_findings(check_docs))

    if text is not None and not payload:
        findings.append({
            "rule_id": "semantic-analysis-sidecar-missing",
            "severity": "info",
            "message": "未加载同代 analysis.json：数据依赖关系（facts/collection）未验证，"
                       "仅执行文本/表格自洽检查（不视为通过数据一致性）",
            "line": 0,
        })
    return _dedupe(findings)


def _dedupe(findings: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple] = set()
    for f in findings:
        key = (f.get("rule_id"), f.get("line"), str(f.get("message"))[:80])
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out
