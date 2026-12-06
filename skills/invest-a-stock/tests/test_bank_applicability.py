"""R13：银行/明确 skip 行业的工业现金质量适用性（匿名正反例 + 真实 600036 验证）。

只验证既有 ``industry`` profile 的质量覆盖被新消费链遵守：
- 银行：不生成 OCF/净利润覆盖比、应计差、扣非占比、现金转化 Finding/链/观察；
  原始 CFO/NP fact 保留审计；缺口提示行业应读指标（NIM/资产质量等）。
- 制造业/未知行业：保持既有工业质量输出，不误伤。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import agent_facts as af  # noqa: E402
from lib import insight_model as im  # noqa: E402
from lib import research_context as rc  # noqa: E402
from lib.render_insight import render_insight_markdown  # noqa: E402

_REAL_600036 = (Path(__file__).resolve().parents[3] / "host-docs" / "v0.3.3" /
                "执行记录" / "Claude协作实施_20261029" / "evidence" / "600036" /
                "collection.json")


def _coll(industry: str, ratio: float = 3.985) -> dict:
    np_ = 100e8
    ocf = ratio * np_
    gross = None if industry == "银行" else 20.0
    rows = [
        {"end_date": "20250630", "ann_date": "20250820", "revenue": 90e8,
         "net_profit": np_, "n_income_attr_p": np_, "n_cashflow_act": ocf,
         "profit_dedt": np_, "roe": 10.0, "grossprofit_margin": gross},
        {"end_date": "20260630", "ann_date": "20260820", "revenue": 100e8,
         "net_profit": np_, "n_income_attr_p": np_, "n_cashflow_act": ocf,
         "profit_dedt": np_, "roe": 10.0, "grossprofit_margin": gross},
    ]
    return {
        "symbol": "999999",
        "fetched_at": "2026-10-29T13:00:00+00:00",
        "dimensions": [
            {"dimension": "basic_info", "status": "available",
             "data": {"industry": industry}, "_meta": {"source": "test"}},
            {"dimension": "financials", "status": "available",
             "data": rows, "_meta": {"source": "test"}},
        ],
    }


def _keys(context: dict) -> set[str]:
    return {item["key"] for item in context["items"]}


_INDUSTRIAL_KEYS = {
    "financial.same_period.ocf_ni_ratio",
    "financial.same_period.ocf_ni_ratio_change",
    "financial.same_period.accrual_gap",
    "financial.same_period.np_ocf_divergence",
    "financial.same_period.deducted_share",
}


class TestResearchContextApplicability:
    def test_bank_suppresses_industrial_cash_quality(self):
        ctx = rc.build_research_context(_coll("银行"))
        keys = _keys(ctx)
        assert not (_INDUSTRIAL_KEYS & keys)
        app = next(i for i in ctx["items"]
                   if i["key"] == "financial.quality_applicability")
        assert app["value"] == "not_applicable"
        assert "净息差" in app["note"] and "不良贷款率" in app["note"]
        assert "银行" in app["display"]
        assert not any(q["key"] == "q.np_ocf_divergence" for q in ctx["questions"])
        assert any(g["item"] == "financial.quality_applicability" for g in ctx["gaps"])

    def test_bank_raw_cfo_np_still_auditable(self):
        ctx = rc.build_research_context(_coll("银行"))
        by_key = {i["key"]: i for i in ctx["items"]}
        assert by_key["financial.same_period.n_cashflow_act"]["value"] == [398.5, 398.5]
        assert by_key["financial.same_period.net_profit"]["value"] == [100.0, 100.0]

    @pytest.mark.parametrize("industry", ["制造业", "未知行业"])
    def test_non_skip_industries_keep_existing_output(self, industry):
        ctx = rc.build_research_context(_coll(industry, ratio=0.3))
        keys = _keys(ctx)
        assert _INDUSTRIAL_KEYS <= keys
        assert "financial.quality_applicability" not in keys
        assert not any(g["item"] == "financial.quality_applicability"
                       for g in ctx["gaps"])
        assert next(i for i in ctx["items"]
                    if i["key"] == "financial.same_period.ocf_ni_ratio")["value"] == [0.3, 0.3]

    def test_missing_industry_keeps_normal_output(self):
        coll = _coll("制造业", ratio=0.3)
        coll["dimensions"] = [d for d in coll["dimensions"]
                              if d["dimension"] != "basic_info"]
        ctx = rc.build_research_context(coll)
        keys = _keys(ctx)
        assert "financial.same_period.ocf_ni_ratio" in keys
        assert "financial.quality_applicability" not in keys


class TestAgentFactsApplicability:
    def test_bank_financial_role_has_no_industrial_ratio(self):
        facts, ctx = af.build_role("financial", _coll("银行"))
        labels = [item["label"] for item in facts.items]
        assert not any(label.startswith("OCF/净利润") for label in labels)
        assert any(label == "工业现金质量指标适用性" for label in labels)
        assert ctx["coverage"]["financial"]["cash_quality_skip"] is True

    def test_bank_business_role_keeps_raw_cfo_np_for_audit(self):
        facts, _ctx = af.build_role("business", _coll("银行"))
        labels = {item["label"]: item for item in facts.items}
        assert labels["最新期 经营现金流"]["value"] == 398.5e8
        assert labels["最新期 净利润"]["value"] == 100e8

    @pytest.mark.parametrize("industry", ["制造业", "未知行业"])
    def test_non_skip_financial_role_keeps_ratio(self, industry):
        facts, _ctx = af.build_role("financial", _coll(industry, ratio=0.3))
        labels = [item["label"] for item in facts.items]
        assert any(label.startswith("OCF/净利润") for label in labels)
        assert not any(label == "工业现金质量指标适用性" for label in labels)

    def test_cli_bank_output_is_applicability_aware(self, tmp_path, capsys):
        p = tmp_path / "bank.json"
        p.write_text(json.dumps(_coll("银行"), ensure_ascii=False), encoding="utf-8")
        assert af.main([str(p), "--for", "financial"]) == 0
        out = capsys.readouterr().out
        assert "工业现金质量指标适用性" in out
        assert "OCF/净利润 近" not in out
        assert "OCF/净利润 最新期" not in out


class TestInsightApplicability:
    def test_bank_has_no_cash_conversion_finding_chain_or_observation(self):
        coll = _coll("银行")
        facts, _sources, gaps = im.extract_facts(coll)
        assert not any(f["id"] == "financials.ocf_to_np.latest" for f in facts)
        assert any(f["id"] == "financials.ocf.latest" for f in facts)
        assert any(f["id"] == "financials.net_profit.latest" for f in facts)
        assert any(g["id"] == "gap.industrial-cash-quality" for g in gaps)

        findings, tension = im.build_findings(facts, None, cash_quality_skip=True)
        assert not any(f["id"] == "cash-conversion" for f in findings)
        assert not any("0.6" in str(f.get("claim")) for f in findings)
        chains = im.build_analysis_chains(facts)
        assert not any(c["id"] == "chain.cash-conversion" for c in chains)
        assert tension.get("status") != "mixed" or "现金" not in str(tension.get("claim"))

    def test_bank_model_gap_mentions_nim_and_asset_quality(self):
        model = im.build_report_model(_coll("银行"), "999999")
        assert not any(f["id"] == "cash-conversion" for f in model["findings"])
        assert not any(c["id"] == "chain.cash-conversion"
                       for c in model["analysis_chains"])
        gap = next(g for g in model["gaps"] if g["id"] == "gap.industrial-cash-quality")
        assert "净息差" in gap["reason"] and "不良贷款率" in gap["reason"]
        md = render_insight_markdown(model)
        assert "0.6" not in md
        assert "行业质量适用性" in md

    @pytest.mark.parametrize("industry", ["制造业", "未知行业"])
    def test_non_skip_model_keeps_cash_conversion(self, industry):
        coll = _coll(industry, ratio=0.3)
        facts, _sources, gaps = im.extract_facts(coll)
        assert any(f["id"] == "financials.ocf_to_np.latest" for f in facts)
        assert not any(g["id"] == "gap.industrial-cash-quality" for g in gaps)
        model = im.build_report_model(coll, "999999")
        assert any(f["id"] == "cash-conversion" for f in model["findings"])
        assert any(c["id"] == "chain.cash-conversion"
                   for c in model["analysis_chains"])
        assert "0.6" in render_insight_markdown(model)

    def test_missing_industry_model_keeps_cash_conversion(self):
        coll = _coll("制造业", ratio=0.3)
        coll["dimensions"] = [d for d in coll["dimensions"]
                              if d["dimension"] != "basic_info"]
        monitor = im.build_report_model(coll, "999999")
        assert any(f["id"] == "cash-conversion" for f in monitor["findings"])
        assert not any(g["id"] == "gap.industrial-cash-quality"
                       for g in monitor["gaps"])


@pytest.mark.skipif(not _REAL_600036.exists(),
                    reason="local evidence 600036 collection 未挂载")
class TestReal600036:
    def test_real_model_and_agent_facts_cli(self):
        coll = json.loads(_REAL_600036.read_text(encoding="utf-8"))
        if "raw_json" in coll:
            coll = coll["raw_json"]
        model = im.build_report_model(coll, "600036")
        assert not any(f["id"] == "cash-conversion" for f in model["findings"])
        assert not any(c["id"] == "chain.cash-conversion"
                       for c in model["analysis_chains"])
        gap = next(g for g in model["gaps"] if g["id"] == "gap.industrial-cash-quality")
        assert "净息差" in gap["reason"] and "不良贷款率" in gap["reason"]

        facts, _ctx = af.build_role("financial", coll)
        labels = [item["label"] for item in facts.items]
        assert "工业现金质量指标适用性" in labels
        assert not any(label.startswith("OCF/净利润 近") for label in labels)
