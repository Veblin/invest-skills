"""W1/v0.3.3 报告语义一致性回归。

覆盖 issue #37 六类缺陷的最小正反例：
- 情景区间与 PE 条件（含开闭/精度/固定 EPS 命名）
- 同报告期现金流覆盖趋势与分母口径
- 一手材料读取/抽取证据与缺口字段
- 分部完整表、极值反例与 mix 归因
- 未核一致预期/定价动机
- 动作/占位（YAML 规则）与终稿 QC 接线

合成夹具为匿名最小数据；真实 300750 报告验收在集成后单独记录。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from lib import report_semantics as rs

_SKILLS_LIB = Path(__file__).resolve().parents[2] / "lib"
if str(_SKILLS_LIB) not in sys.path:
    sys.path.insert(0, str(_SKILLS_LIB))


def _ids(findings: list[dict], severity: str | None = None) -> set[str]:
    return {
        f["rule_id"] for f in findings
        if severity is None or f.get("severity") == severity
    }


def _section(text: str, *, module: str = "conclusion", position: str = "conclusion",
             facts: list[dict] | None = None, read_evidence: list[dict] | None = None) -> dict:
    sec = {
        "module": module,
        "title": "语义测试段",
        "facts_md": text,
        "analysis_md": "见上。",
        "evidence_tag": "B",
        "position": position,
        "facts": facts or [],
    }
    if read_evidence is not None:
        sec["read_evidence"] = read_evidence
    return sec


def _financials(rows: list[dict]) -> dict:
    return {"dimensions": [{"dimension": "financials", "data": rows}]}


def _segments(rows: list[dict]) -> dict:
    return {"dimensions": [{"dimension": "segments", "data": rows}]}


def _collection(fin_rows: list[dict] | None = None,
                seg_rows: list[dict] | None = None,
                events: list[dict] | None = None) -> dict:
    dims = []
    if fin_rows is not None:
        dims.append({"dimension": "financials", "data": fin_rows})
    if seg_rows is not None:
        dims.append({"dimension": "segments", "data": seg_rows})
    out = {"dimensions": dims}
    if events is not None:
        out["events"] = events
    return out


# ─────────────────────────────────────────────────────────────────────────────
# W1-1 情景
# ─────────────────────────────────────────────────────────────────────────────

_SCENARIO_TEXT = """
现价 {price} 元[事实: F1]，当前 PE {pe}x[事实: F2]。

| 情景 | 核心假设 | 估值区间（元） | 概率 |
|---|---|---|---|
| 悲观 | {condition}[事实: F3] | {lo}[事实: F4] 至 {hi}[事实: F5] | 30% |
"""


def _scenario_section(condition: str, lo: float, hi: float, *,
                      price: float = 293.5, pe: float = 15.98,
                      extra: str = "") -> dict:
    text = _SCENARIO_TEXT.format(price=price, pe=pe, condition=condition, lo=lo, hi=hi)
    text = extra + text
    facts = [
        {"id": "F1", "value": price, "field": "kline.close"},
        {"id": "F2", "value": pe, "field": "valuation.pe_ttm"},
        {"id": "F3", "value": 13.98, "field": "valuation.pe 序列最小值"},
        {"id": "F4", "value": lo, "formula": f"{price}*{lo/price:.6f}"},
        {"id": "F5", "value": hi, "formula": f"{price}*{hi/price:.6f}"},
    ]
    return _section(text, module="conclusion", position="conclusion", facts=facts)


class TestScenarioConsistency:
    def test_issue_37_range_does_not_satisfy_condition(self):
        # EPS≈18.37；区间 256.77–298.64 对应 PE 13.98–16.26x，不满足 PE<13.98
        findings = rs.analyze([_scenario_section("PE 跌破分位窗口最低值 13.98x", 256.77, 298.64)])
        assert "law6a-scenario-range-inconsistent" in _ids(findings, "error")

    def test_whole_interval_must_satisfy_strict_condition(self):
        # EPS=10；PE<14 时 139 合法、140 不合法（等号不满足“跌破/低于”）
        good = rs.analyze([_scenario_section("PE<14x", 120, 139, price=100, pe=10)])
        assert "law6a-scenario-range-inconsistent" not in _ids(good, "error")
        bad = rs.analyze([_scenario_section("PE<14x", 120, 140, price=100, pe=10)])
        assert "law6a-scenario-range-inconsistent" in _ids(bad, "error")

    def test_inclusive_condition_accepts_endpoint(self):
        # EPS=10；PE≤14 时 140 合法
        findings = rs.analyze([_scenario_section("PE≤14x", 120, 140, price=100, pe=10)])
        assert "law6a-scenario-range-inconsistent" not in _ids(findings, "error")

    def test_only_lower_bound_fixed_still_fails(self):
        # 只把下端改成 250、保留 298.64 → 仍不满足 PE<13.98
        findings = rs.analyze([_scenario_section("PE 跌破 13.98x", 250, 298.64)])
        assert "law6a-scenario-range-inconsistent" in _ids(findings, "error")

    def test_fixed_eps_cannot_be_named_earnings_cut(self):
        findings = rs.analyze([_scenario_section(
            "单位盈利继续下行；PE 跌破 13.98x", 200, 250,
            extra="区间换算假设每股收益不变。")])
        assert "law6a-scenario-eps-fixed-earnings-cut" in _ids(findings, "error")

    def test_fixed_eps_position_reference_passes(self):
        findings = rs.analyze([_scenario_section(
            "历史 PE 位置参照；PE<13.98x", 200, 250,
            extra="区间换算假设每股收益不变，仅作位置参照。")])
        assert "law6a-scenario-eps-fixed-earnings-cut" not in _ids(findings, "error")

    def test_unparsed_threshold_is_warning_not_pass(self):
        findings = rs.analyze([_scenario_section("PE 处于合理区间", 200, 250)])
        assert "law6a-scenario-params-unverified" in _ids(findings, "warning")


# ─────────────────────────────────────────────────────────────────────────────
# W1-2 现金流
# ─────────────────────────────────────────────────────────────────────────────

_FIN_ROWS = [
    {"end_date": "20260630", "n_cashflow_act": 60_216_851_000,
     "n_income_attr_p": 43_284_002_000, "net_profit": 43_284_002_000,
     "revenue": 276_916_580_000, "grossprofit_margin": 23.9284},
    {"end_date": "20250630", "n_cashflow_act": 58_687_066_000,
     "n_income_attr_p": 30_485_139_000, "net_profit": 30_485_139_000,
     "revenue": 178_886_253_000, "grossprofit_margin": 25.023},
]


class TestCashflowSemantics:
    def test_decline_written_as_improvement_fails(self):
        text = ("经营现金流/净利润覆盖比从 1.93 降至 1.39，"
                "是本期唯一反向改善的指标。")
        findings = rs.analyze([_section(text)], _collection(_FIN_ROWS))
        msg = [f["message"] for f in findings if f["rule_id"] == "semantic-cashflow-trend"]
        assert msg and "1.39" in msg[0] and "1.93" in msg[0]

    def test_decline_without_prior_fails(self):
        # 有当期 facts、缺上年同期 → 趋势判断为 error
        facts = [
            {"id": "F1", "value": 602.17, "field": "financials.n_cashflow_act(20260630)"},
            {"id": "F2", "value": 432.84, "field": "financials.n_income_attr_p(20260630)"},
        ]
        findings = rs.analyze([_section("经营现金流覆盖比改善，达到 1.39。", facts=facts)])
        assert "semantic-cashflow-trend" in _ids(findings, "error")

    def test_improvement_with_facts_but_no_period_is_unverified_warning(self):
        # 有 facts 但无法识别断言期间 → warning，不套最新
        facts = [{"id": "F1", "value": 1.39, "field": "financials.ocf_to_np.latest"}]
        findings = rs.analyze([_section("经营现金流覆盖比改善，达到 1.39。", facts=facts)])
        assert "semantic-cashflow-trend" not in _ids(findings, "error")
        assert "semantic-cashflow-trend" in _ids(findings, "warning")

    def test_no_facts_no_collection_uses_global_info_only(self):
        findings = rs.analyze([_section("经营现金流覆盖比改善，达到 1.39。")])
        assert "semantic-cashflow-trend" not in _ids(findings, "error")

    def test_ambiguous_unique_improvement_with_ratio_but_no_prior_fails(self):
        # issue #37 原句：同段唯一明确指标是覆盖比，却没有上年同期
        facts = [
            {"id": "F1", "value": 602.17, "field": "financials.n_cashflow_act(20260630)"},
            {"id": "F2", "value": 432.84, "field": "financials.n_income_attr_p(20260630)"},
        ]
        text = ("现金流是本组数据中唯一反向改善的指标。"
                "经营现金流/净利润 = 1.39[事实: F1]。")
        findings = rs.analyze([_section(text, facts=facts)])
        assert "semantic-cashflow-trend" in _ids(findings, "error")

    def test_negated_improvement_is_not_flagged(self):
        text = "覆盖比由 1.93 降至 1.39，不能称改善；当期仍大于 1。"
        findings = rs.analyze([_section(text)], _collection(_FIN_ROWS))
        assert "semantic-cashflow-trend" not in _ids(findings, "error")

    def test_caliber_label_required(self):
        text = "经营现金流/净利润 = 1.39。"
        findings = rs.analyze([_section(text)], _collection(_FIN_ROWS))
        assert "semantic-cashflow-caliber" in _ids(findings, "warning")
        labeled = rs.analyze([_section("经营现金流/归母净利润 = 1.39。")], _collection(_FIN_ROWS))
        assert "semantic-cashflow-caliber" not in _ids(labeled)

    def test_prior_ratio_used_as_current_is_period_error(self):
        text = "2026年上半年经营现金流/净利润 = 1.93，覆盖充分。"
        findings = rs.analyze([_section(text)], _collection(_FIN_ROWS))
        assert "semantic-cashflow-period" in _ids(findings, "error")

    def test_single_ratio_cannot_exclude_paper_profit(self):
        text = "覆盖比 1.39，排除纸面利润。"
        findings = rs.analyze([_section(text)], _collection(_FIN_ROWS))
        assert "semantic-cashflow-quality-unsupported" in _ids(findings, "error")


# ─────────────────────────────────────────────────────────────────────────────
# W1-3 一手材料证据
# ─────────────────────────────────────────────────────────────────────────────

class TestEvidenceSemantics:
    def test_mdna_title_with_unread_body_fails(self):
        text = "> **MD&A 快速扫描** (自动计算)\n\n本段未读取 MD&A 正文，不推断管理层意图。"
        findings = rs.analyze([_section(text, module="financials", position="financials")])
        assert "semantic-mdna-title-unread" in _ids(findings, "error")

    def test_mdna_title_with_read_evidence_passes(self):
        text = "> **MD&A 快速扫描**（已读正文）\n\n管理层讨论显示价格竞争加剧。"
        ev = [{
            "source": "2026 年半年度报告", "status": "full_read",
            "source_url": "https://example.invalid/report.pdf", "period": "2026H1",
            "fetched_at": "2026-09-27T04:00:00Z", "location": "第 20 页 管理层讨论",
            "fields": {"mda": "extracted"},
        }]
        findings = rs.analyze([_section(text, module="mda_narrative",
                                        position="analysis", read_evidence=ev)])
        assert "semantic-mdna-title-unverified" not in _ids(findings)

    def test_inventory_gap_contradicts_collection(self):
        text = "缺少资产负债表应收/存货字段，无法分析。"
        findings = rs.analyze([_section(text, module="financials",
                                        position="financials")],
                              _collection([{
                                  "end_date": "20260630",
                                  "inventory": 130_819_000_000,
                                  "accounts_receiv": 60_000_000_000,
                              }]))
        assert "semantic-gap-contradicts-source" in _ids(findings, "error")

    def test_inventory_subitem_gap_is_allowed(self):
        text = "存货分项与跌价准备不可得，需读财报附注。"
        findings = rs.analyze([_section(text, module="financials",
                                        position="financials")],
                              _collection(_FIN_ROWS))
        assert "semantic-gap-contradicts-source" not in _ids(findings, "error")

    def test_dividend_gap_contradicts_read_evidence(self):
        text = "分红记录不可得，列为证据缺口。"
        ev = [{
            "source": "2026 年半年度报告", "status": "partial_read",
            "source_url": "https://example.invalid/report.pdf", "period": "2026H1",
            "fetched_at": "2026-09-27T04:00:00Z", "location": "第 30 页 分红实施",
            "fields": {"dividend": "extracted"},
        }]
        findings = rs.analyze([_section(text, module="events", position="events",
                                        read_evidence=ev)])
        assert "semantic-gap-contradicts-source" in _ids(findings, "error")

    def test_read_evidence_incomplete_fails(self):
        ev = [{
            "source": "2026 年半年度报告", "status": "partial_read",
            "source_url": "https://example.invalid/report.pdf", "period": "2026H1",
            "fetched_at": "2026-09-27T04:00:00Z",
        }]
        findings = rs.analyze([_section("正文。", module="financials",
                                        position="financials", read_evidence=ev)])
        assert "semantic-read-evidence-incomplete" in _ids(findings, "error")

    def test_source_claim_without_read_evidence_fails(self):
        findings = rs.analyze([_section("已阅读半年报原文并核对存货分类。",
                                        module="financials", position="financials")])
        assert "semantic-source-claim-unverified" in _ids(findings, "error")


# ─────────────────────────────────────────────────────────────────────────────
# W1-4 分部
# ─────────────────────────────────────────────────────────────────────────────

_SEG_ROWS = [
    {"end_date": "20260630", "type": "product", "item": "动力电池系统",
     "sales": 192_124_890_000, "profit": 39_632_779_000, "margin_pct": 20.63},
    {"end_date": "20260630", "type": "product", "item": "储能电池系统",
     "sales": 53_260_967_000, "profit": 12_760_114_000, "margin_pct": 23.96},
    {"end_date": "20260630", "type": "product", "item": "电池材料及回收、矿产资源",
     "sales": 18_811_078_000, "profit": 5_087_196_000, "margin_pct": 27.04},
    {"end_date": "20260630", "type": "product", "item": "其他业务",
     "sales": 12_719_645_000, "profit": 8_781_601_000, "margin_pct": 69.04},
    {"end_date": "20250630", "type": "product", "item": "动力电池系统",
     "sales": 131_572_512_000, "profit": 29_487_257_000, "margin_pct": 22.41},
    {"end_date": "20250630", "type": "product", "item": "储能电池系统",
     "sales": 28_400_044_000, "profit": 7_246_775_000, "margin_pct": 25.52},
    {"end_date": "20250630", "type": "product", "item": "电池材料及回收",
     "sales": 7_887_379_000, "profit": 2_083_464_000, "margin_pct": 26.42},
    {"end_date": "20250630", "type": "product", "item": "电池矿产资源",
     "sales": 3_361_240_000, "profit": 304_734_000, "margin_pct": 9.07},
    {"end_date": "20250630", "type": "product", "item": "其他业务",
     "sales": 7_665_079_000, "profit": 5_640_421_000, "margin_pct": 73.59},
]
_SEG_TEXT = """
| 分部 | 收入（亿元） | 收入占比 | 毛利率 | 收入同比 |
|---|---|---|---|---|
| 动力电池系统 | 1921.25 | 69.4% | 20.63% | +46.02% |
| 储能电池系统 | 532.61 | 19.2% | 23.96% | +87.54% |
| 电池材料及回收、矿产资源 | 188.11 | 6.8% | 27.04% | — |
| 其他业务 | 127.20 | 4.6% | 69.04% | +65.90% |
"""


class TestSegmentSemantics:
    def test_missing_yoy_supported_by_collection_fails(self):
        findings = rs.analyze([_section(_SEG_TEXT, module="research",
                                        position="research")],
                              _collection(_FIN_ROWS, _SEG_ROWS))
        msgs = [f["message"] for f in findings if f["rule_id"] == "semantic-segment-table-incomplete"]
        assert msgs and "+67.23%" in msgs[0]

    def test_uniqueness_claim_gets_counterexample(self):
        text = _SEG_TEXT + "\n\n储能是本期唯一同时具备高增速与高毛利的分部。"
        findings = rs.analyze([_section(text, module="research", position="research")],
                              _collection(_FIN_ROWS, _SEG_ROWS))
        assert "semantic-segment-counterexample" in _ids(findings, "error")

    def test_alias_conflict_flags_naive_yoy(self):
        text = _SEG_TEXT.replace("| 电池材料及回收、矿产资源 | 188.11 | 6.8% | 27.04% | — |",
                                 "| 电池材料及回收、矿产资源 | 188.11 | 6.8% | 27.04% | +138.50% |")
        findings = rs.analyze([_section(text, module="research", position="research")],
                              _collection(_FIN_ROWS, _SEG_ROWS))
        assert "semantic-segment-alias-conflict" in _ids(findings, "error")

    def test_undefined_mix_attribution_fails(self):
        text = "境内占比上升本身即拉低综合毛利率——这是结构效应（mix）。"
        findings = rs.analyze([_section(text, module="research", position="research")],
                              _collection(_FIN_ROWS, _SEG_ROWS))
        assert "semantic-segment-mix-attribution" in _ids(findings, "error")

    def test_hypothesis_mix_attribution_passes(self):
        text = "境内占比上升可能拉低综合毛利率，这是待验证假说。"
        findings = rs.analyze([_section(text, module="research", position="research")],
                              _collection(_FIN_ROWS, _SEG_ROWS))
        assert "semantic-segment-mix-attribution" not in _ids(findings, "error")


# ─────────────────────────────────────────────────────────────────────────────
# W1-5 一致预期 / 定价动机
# ─────────────────────────────────────────────────────────────────────────────

class TestConsensusSemantics:
    def test_unverified_consensus_in_derivation_fails(self):
        facts = [{
            "id": "F1", "value": 918.01,
            "field": "检索摘要口径:2026 净利一致预期均值",
            "source_url": "https://example.invalid/search",
        }]
        text = "外部一致预期（出处待核实）918.01 亿元[事实: F1]，对应前瞻 PE 14.79x。"
        findings = rs.analyze([_section(text, module="overview", position="overview",
                                        facts=facts)])
        assert "semantic-consensus-unverified" in _ids(findings, "error")

    def test_unverified_line_excluded_from_derivation_passes(self):
        facts = [{
            "id": "F1", "value": 918.01,
            "field": "检索摘要口径:2026 净利一致预期均值",
        }]
        text = "外部一致预期 918.01 亿元[事实: F1]，出处待核实，不参与前瞻 PE 推导。"
        findings = rs.analyze([_section(text, module="overview", position="overview",
                                        facts=facts)])
        assert "semantic-consensus-unverified" not in _ids(findings, "error")

    def test_verified_fact_requires_location_and_read_at(self):
        bad = [{
            "id": "F1", "value": 918.01, "field": "检索摘要口径:一致预期",
            "verification": {
                "status": "verified", "publisher": "某机构", "as_of": "2026-09-01",
                "sample": "31 家机构", "source_url": "https://example.invalid",
            },
        }]
        findings = rs.analyze([_section("一致预期 918.01 亿元[事实: F1]。",
                                        module="valuation", position="valuation",
                                        facts=bad)])
        assert "semantic-consensus-metadata-incomplete" in _ids(findings, "error")

    def test_verified_fact_with_full_metadata_passes(self):
        good = [{
            "id": "F1", "value": 918.01, "field": "检索摘要口径:一致预期",
            "verification": {
                "status": "verified", "publisher": "某机构", "as_of": "2026-09-01",
                "sample": "31 家机构", "location": "原文第 3 页",
                "read_at": "2026-09-02T10:00:00Z",
                "source_url": "https://example.invalid",
            },
        }]
        findings = rs.analyze([_section("一致预期 918.01 亿元[事实: F1]。",
                                        module="valuation", position="valuation",
                                        facts=good)])
        assert "semantic-consensus-metadata-incomplete" not in _ids(findings, "error")

    def test_pricing_motive_certainty_fails(self):
        findings = rs.analyze([_section("低估值与高增速并存，说明定价重心不在当期盈利。",
                                        module="overview", position="overview")])
        assert "semantic-pricing-motive-claim" in _ids(findings, "error")

    def test_pricing_motive_hypothesis_passes(self):
        findings = rs.analyze([_section("待验证假说：市场定价重心可能在远期份额。",
                                        module="overview", position="overview")])
        assert "semantic-pricing-motive-claim" not in _ids(findings, "error")


# ─────────────────────────────────────────────────────────────────────────────
# 终稿 QC 接线
# ─────────────────────────────────────────────────────────────────────────────

def _write_report(tmp_path: Path, text: str, payload: list[dict]) -> Path:
    report = tmp_path / "300750-测试股" / "2026-10-29-10-00-00.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(text, encoding="utf-8")
    (report.parent / "2026-10-29-10-00-00.analysis.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return report


class TestFinalQcWiring:
    def test_semantics_layer_fails_on_issue_37_shape(self, tmp_path):
        import report_qc

        text = (
            "# 300750 测试股 研究快照\n\n"
            "> ⚠️ **风险提示:** 本报告由自动化引擎生成，仅供研究备忘录参考，"
            "不构成任何投资建议、买卖指令或目标价预测。\n\n"
            "现价 100 元，当前 PE 10x。\n\n"
            "| 情景 | 假设 | 估值区间（元） |\n|---|---|---|\n"
            "| 悲观 | PE<14x | 120 至 140 |\n"
        )
        payload = [_scenario_section("PE<14x", 120, 140, price=100, pe=10)]
        report = _write_report(tmp_path, text, payload)
        result = report_qc.qc_file(report, profile="claude", fail_on="error")
        layer = next(l for l in result.layers if l.layer == "semantics")
        assert layer.status == "fail"
        assert any(d["rule_id"] == "law6a-scenario-range-inconsistent"
                   for d in layer.details)

    def test_semantics_layer_passes_legit_scenario(self, tmp_path):
        import report_qc

        text = (
            "# 300750 测试股 研究快照\n\n"
            "> ⚠️ **风险提示:** 本报告由自动化引擎生成，仅供研究备忘录参考，"
            "不构成任何投资建议、买卖指令或目标价预测。\n\n"
            "现价 100 元，当前 PE 10x。\n\n"
            "| 情景 | 假设 | 估值区间（元） |\n|---|---|---|\n"
            "| 悲观 | PE<14x | 120 至 139 |\n"
        )
        payload = [_scenario_section("PE<14x", 120, 139, price=100, pe=10)]
        report = _write_report(tmp_path, text, payload)
        result = report_qc.qc_file(report, profile="claude", fail_on="error")
        layer = next(l for l in result.layers if l.layer == "semantics")
        assert layer.status == "pass"

    def test_missing_sidecar_records_unverified_info(self, tmp_path):
        import report_qc

        text = "# 300750 测试股 研究快照\n\n> 本报告由自动化引擎生成。\n\n现价 100 元。\n"
        report = tmp_path / "300750-测试股" / "2026-10-29-10-00-00.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(text, encoding="utf-8")
        result = report_qc.qc_file(report, profile="claude", fail_on="error")
        layer = next(l for l in result.layers if l.layer == "semantics")
        assert any(d["rule_id"] == "semantic-analysis-sidecar-missing"
                   for d in layer.details)


_R2_COLLECTION = _collection([
    {"end_date": "20250630", "n_cashflow_act": 120,
     "n_income_attr_p": 60, "net_profit": 80},
    {"end_date": "20260630", "n_cashflow_act": 150,
     "n_income_attr_p": 100, "net_profit": 125},
])


class TestPrimaryVsConsensus:
    """R6：财报原文事实（有读证/抽取绑定）≠ 未核一致预期。"""

    @staticmethod
    def _sec(text, *, facts=None, read_evidence=None):
        return _section(text, module="overview", position="overview",
                        facts=facts or [], read_evidence=read_evidence)

    def _primary_facts(self):
        return [
            {"id": "F1", "value": 100, "field": "revenue(20260630)",
             "source_url": "https://example.com/filing.pdf"},
            {"id": "F2", "value": 50, "field": "revenue(20250630)",
             "source_url": "https://example.com/filing.pdf"},
        ]

    def _read_evidence(self, **overrides):
        entry = {
            "status": "partial_read",
            "source_url": "https://example.com/filing.pdf",
            "fetched_at": "2026-10-29T20:00:00+08:00",
            "location": "physical p8",
            "period": "2026H1/2025H1",
            "fields": {"revenue": "extracted"},
            "fact_ids": ["F1", "F2"],
        }
        entry.update(overrides)
        return [entry]

    def test_primary_fact_with_read_evidence_allows_causal_claim(self):
        text = "本期收入100，上年同期50。[事实: F1][事实: F2] 因此本期收入增长有实际财报佐证[事实: F1]。"
        findings = rs.analyze([self._sec(
            text, facts=self._primary_facts(),
            read_evidence=self._read_evidence())])
        assert not [x for x in findings if x["severity"] == "error"]

    def test_primary_fact_url_only_is_warning_not_error(self):
        text = "本期收入100，上年同期50。[事实: F1] 因此本期收入增长有实际财报佐证[事实: F1]。"
        findings = rs.analyze([self._sec(text, facts=self._primary_facts())])
        assert not [x for x in findings if x["severity"] == "error"]
        assert "semantic-consensus-unverified" in _ids(findings, "warning")

    def test_attempt_failed_read_evidence_does_not_claim_verified(self):
        text = "本期收入100。[事实: F1] 因此收入增长有财报佐证[事实: F1]。"
        findings = rs.analyze([self._sec(
            text, facts=self._primary_facts(),
            read_evidence=self._read_evidence(status="attempt_failed",
                                              location="", fields={}))])
        assert not [x for x in findings if x["severity"] == "error"]
        assert "semantic-consensus-unverified" in _ids(findings, "warning")

    def test_extracted_without_fact_binding_is_not_verified(self):
        text = "本期收入100。[事实: F1] 因此收入增长有财报佐证[事实: F1]。"
        findings = rs.analyze([self._sec(
            text, facts=self._primary_facts(),
            read_evidence=self._read_evidence(fact_ids=[]))])
        assert not [x for x in findings if x["severity"] == "error"]
        assert "semantic-consensus-unverified" in _ids(findings, "warning")

    def test_unverified_forecast_still_errors_in_forward_pe(self):
        facts = [{"id": "F1", "value": 918.01,
                  "field": "检索摘要口径:2026 净利一致预期均值",
                  "source_url": "https://example.com/search"}]
        text = "一致预期 918.01 亿元[事实: F1]，据此计算前瞻 PE。"
        findings = rs.analyze([self._sec(text, facts=facts)])
        assert "semantic-consensus-unverified" in _ids(findings, "error")

    def test_primary_fact_with_engine_source_path_has_no_warning(self):
        facts = [{"id": "F1", "value": 100,
                  "source_path": "dimension_by_name.financials.data.0.revenue"}]
        text = "本期收入100。[事实: F1] 因此收入增长有报表数据佐证[事实: F1]。"
        findings = rs.analyze([self._sec(text, facts=facts)])
        assert "semantic-consensus-unverified" not in _ids(findings)


class TestRootProbeR2:
    """root 探针 R2-a/b/c 的匿名反例（必须纳入真实 tests）。"""

    def test_reversed_interval_preserves_order_and_fails(self):
        text = ("现价100元，当前PE10x。\n"
                "|情景|条件|价格区间|\n|---|---|---|\n"
                "|悲观|PE≤14|140–120|")
        findings = rs.analyze(None, None, text=text)
        assert "law6a-scenario-range-inconsistent" in _ids(findings, "error")
        msg = next(f["message"] for f in findings
                   if f["rule_id"] == "law6a-scenario-range-inconsistent")
        assert "140–120" in msg and "顺序颠倒" in msg

    def test_ocf_amount_up_while_coverage_down_passes(self):
        text = ("经营现金流同比提升，归母口径覆盖比从2.00降至1.50；"
                "覆盖关系不单独构成利润质量结论。")
        findings = rs.analyze([_section(text)], _R2_COLLECTION)
        assert "semantic-cashflow-trend" not in _ids(findings, "error")

    def test_coverage_ratio_up_while_amount_down_passes(self):
        # 金额下降但覆盖比上升：按覆盖比对象判断，不拿金额趋势反证
        text = "归母口径覆盖比同比提升。"
        findings = rs.analyze([_section(text)], _collection([
            {"end_date": "20250630", "n_cashflow_act": 150,
             "n_income_attr_p": 100, "net_profit": 125},
            {"end_date": "20260630", "n_cashflow_act": 120,
             "n_income_attr_p": 60, "net_profit": 80},
        ]))
        assert "semantic-cashflow-trend" not in _ids(findings, "error")

    def test_ocf_amount_down_written_as_improvement_fails(self):
        text = "2026年上半年经营现金流金额同比提升。"
        findings = rs.analyze([_section(text)], _collection([
            {"end_date": "20250630", "n_cashflow_act": 150,
             "n_income_attr_p": 100, "net_profit": 125},
            {"end_date": "20260630", "n_cashflow_act": 120,
             "n_income_attr_p": 60, "net_profit": 80},
        ]))
        assert "semantic-cashflow-trend" in _ids(findings, "error")

    def test_explicit_consolidated_ratio_uses_same_caliber(self):
        text = "经营现金流/净利润（合并口径）为1.20，归母口径另列，不据此判断质量。"
        findings = rs.analyze([_section(text)], _R2_COLLECTION)
        assert "semantic-cashflow-caliber" not in _ids(findings, "error")
        assert "semantic-cashflow-period" not in _ids(findings, "error")

    def test_explicit_consolidated_ratio_without_evidence_is_warning(self):
        # R3：net_profit 字段名不能证明合并；未核合并不得 error 拦合法原文
        text = "2026年上半年经营现金流/净利润（合并口径）为1.80。"
        findings = rs.analyze([_section(text)], _R2_COLLECTION)
        assert "semantic-cashflow-caliber" not in _ids(findings, "error")
        assert "semantic-cashflow-caliber" in _ids(findings, "warning")

    def test_explicit_consolidated_ratio_with_verified_source_fails(self):
        facts = [
            {"id": "F1", "value": 150,
             "field": "financials.n_cashflow_act(20260630)"},
            {"id": "F2", "value": 125, "field": "financials.net_profit(20260630)",
             "verification": {"status": "verified", "publisher": "p",
                              "as_of": "2026-08-22", "sample": "n",
                              "location": "p1", "read_at": "2026-08-23T00:00:00Z",
                              "source_url": "https://example.invalid"}},
            {"id": "F3", "value": 100,
             "field": "financials.n_income_attr_p(20260630)"},
        ]
        findings = rs.analyze([_section(
            "2026年上半年经营现金流/净利润（合并口径）为1.80。", facts=facts)])
        assert "semantic-cashflow-caliber" in _ids(findings, "error")

    def test_unspecified_caliber_with_divergent_directions_is_warning(self):
        collection = _collection([
            {"end_date": "20250630", "n_cashflow_act": 120,
             "n_income_attr_p": 100, "net_profit": 60},
            {"end_date": "20260630", "n_cashflow_act": 150,
             "n_income_attr_p": 200, "net_profit": 60},
        ])
        findings = rs.analyze([_section("2026年上半年覆盖比同比提升。")], collection)
        assert "semantic-cashflow-trend" not in _ids(findings, "error")
        assert "semantic-cashflow-trend" in _ids(findings, "warning")

    def test_prior_not_fallback_across_caliber(self):
        # 当期有归母、上年同期只有合并 → 归母 prior 缺失，不得拿合并 prior 顶替
        collection = _collection([
            {"end_date": "20250630", "n_cashflow_act": 120, "net_profit": 80},
            {"end_date": "20260630", "n_cashflow_act": 150,
             "n_income_attr_p": 100, "net_profit": 125},
        ])
        findings = rs.analyze([_section("2026年上半年归母口径覆盖比同比提升。")], collection)
        assert "semantic-cashflow-trend" in _ids(findings, "error")

    def test_unspecified_prior_not_fallback_across_caliber(self):
        collection = _collection([
            {"end_date": "20250630", "n_cashflow_act": 120, "net_profit": 80},
            {"end_date": "20260630", "n_cashflow_act": 150,
             "n_income_attr_p": 100, "net_profit": 125},
        ])
        findings = rs.analyze([_section("2026年上半年覆盖比同比提升。")], collection)
        assert "semantic-cashflow-trend" in _ids(findings, "error")


_FUTURE_COLLECTION = {
    "fetched_at": "2026-10-29T13:03:24+00:00",
    "dimensions": [
        {"dimension": "financials", "data": [
            {"end_date": "20250630", "ann_date": "20250820",
             "n_cashflow_act": 120, "n_income_attr_p": 60, "net_profit": 80,
             "revenue": 900},
            {"end_date": "20260630", "ann_date": "20260820",
             "n_cashflow_act": 150, "n_income_attr_p": 100, "net_profit": 125,
             "revenue": 1000},
            # Q3 期末已过，但公告日 2026-10-30 晚于研究截止 2026-10-29
            {"end_date": "20260930", "ann_date": "20261030",
             "n_income_attr_p": 999, "net_profit": 999, "revenue": 2000},
        ]},
        {"dimension": "research", "data": [], "research_summary": {}},
    ],
}


class TestPublicationCutoff:
    """R1：生成截止后才公告的报告期不得进入最新期/事实底稿。"""

    def test_cutoff_and_disclosed_rows(self):
        assert rs.generation_cutoff(_FUTURE_COLLECTION) == "20261029"
        rows = rs.disclosed_financial_rows(_FUTURE_COLLECTION)
        assert [r["end_date"] for r in rows] == ["20250630", "20260630"]
        assert rs._cashflow_from_collection(_FUTURE_COLLECTION)["period"] == "20260630"

    def test_disclosed_view_marks_future_row_without_reindexing(self):
        from lib.report_snapshot import disclosed_view, verify_facts

        view = disclosed_view(_FUTURE_COLLECTION)
        rows = view["dimensions"][0]["data"]
        assert rows[0]["end_date"] == "20250630"
        assert rows[2].get("_undisclosed") is True
        # 原封存体未被改写
        assert "_undisclosed" not in _FUTURE_COLLECTION["dimensions"][0]["data"][2]

        future_fact = [{
            "module": "financials", "title": "t", "facts_md": "事实",
            "analysis_md": "分析", "evidence_tag": "B", "position": "financials",
            "facts": [{"id": "F1", "value": 2000,
                       "source_path": "dimension_by_name.financials.data.2.revenue"}],
        }]
        errors = verify_facts(future_fact, view)
        assert any("尚未公告" in e for e in errors)

        past_fact = [{
            "module": "financials", "title": "t", "facts_md": "事实",
            "analysis_md": "分析", "evidence_tag": "B", "position": "financials",
            "facts": [{"id": "F1", "value": 1000,
                       "source_path": "dimension_by_name.financials.data.1.revenue"}],
        }]
        assert verify_facts(past_fact, view) == []

    def test_fundamentals_context_latest_skips_future_period(self):
        from lib.render_markdown._v3 import _FundamentalsContext

        dims = {"financials": {"data": _FUTURE_COLLECTION["dimensions"][0]["data"]}}
        ctx = _FundamentalsContext(dims, _FUTURE_COLLECTION)
        assert ctx.latest_fin.get("end_date") == "20260630"
        assert ctx.np_v == 100

    def test_mda_card_latest_skips_future_period(self):
        from lib.analysis_templates import _build_mda_card

        card = _build_mda_card(_FUTURE_COLLECTION)
        assert card is not None
        assert card.revenue_growth_yoy == round((1000 - 900) / 900 * 100, 2)
        assert card.net_profit == 100

    def test_sentiment_card_filters_future_research(self):
        from lib.analysis_templates import _build_sentiment_card

        collection = {
            "fetched_at": "2026-10-29T13:03:24+00:00",
            "dimensions": [{
                "dimension": "research", "data": [{"report_title": "x"}],
                "research_summary": {
                    "latest_ratings": [
                        {"org": "A", "rating": "增持", "report_date": "20261001"},
                        {"org": "B", "rating": "中性", "report_date": "20261101"},
                    ],
                    "eps_forecasts": [
                        {"quarter": "2026Q3", "avg_eps": 1.0, "n_analysts": 1,
                         "as_of": "20261001"},
                        {"quarter": "2026Q4", "avg_eps": 2.0, "n_analysts": 1,
                         "as_of": "20261101"},
                    ],
                    "source": "tushare.report_rc", "status": "ok",
                    "summary_text": "",
                },
            }],
        }
        card = _build_sentiment_card(collection)
        assert card is not None
        assert card.research_count == 1
        assert card.eps_forecast_mean == 1.0


_HIST_COLLECTION = _collection([
    {"end_date": "20250630", "n_cashflow_act": 120,
     "n_income_attr_p": 60, "net_profit": 80},
    {"end_date": "20260630", "n_cashflow_act": 150,
     "n_income_attr_p": 100, "net_profit": 125},
    {"end_date": "20260930", "n_cashflow_act": 300,
     "n_income_attr_p": 100, "net_profit": 150},
])


class TestHistoricalPeriodBinding:
    """R2-d：按断言期间绑定，不用全球最新报表替代历史期间。"""

    def test_explicit_h1_uses_h1_ratio_not_latest_q3(self):
        text = ("2026年上半年，经营现金流/净利润（归母口径）为1.50；"
                "此处讨论半年报，三季报另列。")
        findings = rs.analyze(None, _HIST_COLLECTION, text=text)
        assert not [x for x in findings if x["severity"] == "error"]

    def test_explicit_h1_wrong_value_still_fails(self):
        text = "2026年上半年，经营现金流/净利润（归母口径）为1.70。"
        findings = rs.analyze(None, _HIST_COLLECTION, text=text)
        assert "semantic-cashflow-caliber" in _ids(findings, "error")

    def test_h1_same_period_trend_is_legal(self):
        text = "2026年上半年归母口径覆盖比从2.00降至1.50。"
        findings = rs.analyze(None, _HIST_COLLECTION, text=text)
        assert not [x for x in findings if x["severity"] == "error"]

    def test_no_identifiable_period_does_not_use_latest(self):
        text = "经营现金流/净利润（归母口径）为1.50。"
        findings = rs.analyze(None, _HIST_COLLECTION, text=text)
        assert "semantic-cashflow-caliber" not in _ids(findings, "error")
        assert "semantic-cashflow-caliber" in _ids(findings, "warning")

    def test_explicit_q3_uses_q3_ratio(self):
        text = "2026年三季报经营现金流/净利润（归母口径）为3.00。"
        findings = rs.analyze(None, _HIST_COLLECTION, text=text)
        assert not [x for x in findings if x["severity"] == "error"]

    def test_period_without_data_is_warning(self):
        text = "2025年一季度经营现金流/净利润（归母口径）为1.50。"
        findings = rs.analyze(None, _HIST_COLLECTION, text=text)
        assert not [x for x in findings if x["severity"] == "error"]
        assert "semantic-cashflow-caliber" in _ids(findings, "warning")


class TestSchemaEvidenceProtocol:
    @staticmethod
    def _payload(**extra) -> list[dict]:
        sec = {
            "module": "events", "title": "证据协议",
            "facts_md": "事实 [来源: engine]", "analysis_md": "分析。",
            "evidence_tag": "B", "position": "events",
            "facts": [{"id": "F1", "value": 1.0, "field": "engine.field"}],
        }
        sec.update(extra)
        return [sec]

    def test_read_evidence_valid(self):
        from lib.analysis_schema import validate_sections

        ev = [{
            "source": "半年报", "status": "full_read",
            "source_url": "https://example.invalid/r.pdf", "period": "2026H1",
            "fetched_at": "2026-09-27T04:00:00Z", "location": "第 130 页",
            "fields": {"inventory_breakdown": "extracted"},
            "fact_ids": ["F1"],
        }]
        assert validate_sections(self._payload(read_evidence=ev)) == []

    def test_read_evidence_missing_location_fails(self):
        from lib.analysis_schema import validate_sections

        ev = [{
            "source": "半年报", "status": "partial_read",
            "source_url": "https://example.invalid/r.pdf", "period": "2026H1",
            "fetched_at": "2026-09-27T04:00:00Z",
        }]
        errors = validate_sections(self._payload(read_evidence=ev))
        assert any("location" in e for e in errors)

    def test_attempted_sources_not_a_read_status(self):
        from lib.analysis_schema import validate_sections

        ev = [{"status": "attempted_sources", "source": "半年报"}]
        errors = validate_sections(self._payload(read_evidence=ev))
        assert any("status 非法" in e for e in errors)

    def test_verified_fact_requires_read_at(self):
        from lib.analysis_schema import validate_sections

        facts = [{
            "id": "F1", "value": 1.0, "field": "检索摘要",
            "verification": {
                "status": "verified", "publisher": "机构", "as_of": "2026-09-01",
                "sample": "31 家", "location": "第 3 页",
                "source_url": "https://example.invalid",
            },
        }]
        sec = self._payload()[0]
        sec["facts"] = facts
        errors = validate_sections([sec])
        assert any("read_at" in e for e in errors)


class TestLintW1Rules:
    @staticmethod
    def _lint(tmp_path: Path, body: str) -> set[str]:
        from lib import lint as lint_mod

        lint_mod._RULES_CACHE = None
        path = tmp_path / "probe.md"
        path.write_text("# 测试\n\n" + body + "\n", encoding="utf-8")
        try:
            return {f.rule_id for f in lint_mod.lint_file(path, profile="claude")}
        finally:
            lint_mod._RULES_CACHE = None

    def test_entry_range_action_and_placeholder_flagged(self, tmp_path):
        assert "wording-stale-entry-range" in self._lint(
            tmp_path, "> 入场区间不等于买入建议；分批动作与比例由使用者决定。")
        assert "wording-action-opportunity" in self._lint(
            tmp_path, "→ 可关注估值修复机会。")
        assert "wording-placeholder-residue" in self._lint(
            tmp_path, "⏭️ 待补来源：暂无稳定 API")
        assert "wording-unverified-in-derivation" in self._lint(
            tmp_path, "外部一致预期（出处待核实）用于前瞻 PE")

    def test_exact_disclaimer_and_legit_watch_pass(self, tmp_path):
        ids = self._lint(tmp_path, "> 本报告不提供入场区间、分批动作与仓位建议，不构成投资建议。")
        assert "wording-stale-entry-range" not in ids
        ids = self._lint(tmp_path, "下一观察节点值得关注（不是操作建议）。")
        assert "wording-action-opportunity" not in ids
        ids = self._lint(tmp_path, "来源缺口：暂无稳定 API")
        assert "wording-placeholder-residue" not in ids
        ids = self._lint(tmp_path, "该数字出处待核实，不参与前瞻 PE。")
        assert "wording-unverified-in-derivation" not in ids

    def test_target_price_mean_flagged_and_sourced_third_party_passes(self, tmp_path):
        assert "law6-target-price" in self._lint(tmp_path, "A 股目标价均值 522.91 元")
        assert "law6-target-price" not in self._lint(
            tmp_path, "| 某券商研报 | 目标价 660 港元 |")
