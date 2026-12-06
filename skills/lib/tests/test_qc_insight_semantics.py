"""R11：Insight 最终 MD 必须执行同一语义检查层。

Insight 有同代 analysis 自由文本与真实最终 MD；不能以「独立 Finding 模型」
跳过 W1 六类文本/分析语义检查。测试只锁语义层适用性，不要求 full 九模块/
固定章节完整度；insight-contract 继续校验同代 sidecar。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SKILLS_LIB = Path(__file__).resolve().parents[1]
if str(_SKILLS_LIB) not in sys.path:
    sys.path.insert(0, str(_SKILLS_LIB))

import report_qc  # noqa: E402


def _insight_md(body: str = "") -> str:
    return f"""# 300308 — 研究要点

> ⚠️ 风险提示：本报告是基于可追溯数据的研究整理，不构成任何投资建议、买卖指令或目标价预测。

## 可得结论
- 研究结论示例。

## 核心矛盾
- 矛盾示例。

## 观察节点与更新规则
- 下一观察节点。

## 已知未知与补证路径
- 待核项。

## 证据底稿
{body}
"""


def _write(tmp_path: Path, *, body: str = "", analysis: list[dict] | None = None,
           synthesis: str = "injected") -> Path:
    report = tmp_path / "300308-测试" / "2026-10-30-00-00-00.insight.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(_insight_md(body), encoding="utf-8")
    sidecar = report.with_suffix(".analysis.json")
    if analysis is not None:
        sidecar.write_text(json.dumps(analysis, ensure_ascii=False), encoding="utf-8")
    elif sidecar.exists():
        sidecar.unlink()
    (report.with_suffix(".facts.json")).write_text(json.dumps({
        "facts": [{"id": "F1", "source_ids": ["s1"], "as_of": "2026-06-30"}],
    }), encoding="utf-8")
    (report.with_suffix(".insight.json")).write_text(json.dumps({
        "mode": "insight", "completion": "insufficient",
        "findings": [], "analysis_chains": [], "core_tension": {},
        "synthesis": {"status": synthesis},
    }), encoding="utf-8")
    manifest = {"mode": "insight", "report": report.name}
    if analysis is not None:
        manifest["analysis_sidecar"] = sidecar.name
    (report.with_suffix(".report.json")).write_text(json.dumps(manifest), encoding="utf-8")
    return report


def _section(text: str, *, facts: list[dict] | None = None,
             read_evidence: list[dict] | None = None,
             module: str = "overview", position: str = "overview") -> dict:
    sec = {
        "module": module, "title": "分析段",
        "facts_md": text, "analysis_md": "见上。",
        "evidence_tag": "B", "position": position, "facts": facts or [],
    }
    if read_evidence is not None:
        sec["read_evidence"] = read_evidence
    return sec


def _semantics(result) -> report_qc.LayerResult:
    return next(layer for layer in result.layers if layer.layer == "semantics")


def test_insight_qc_has_semantics_layer(tmp_path: Path):
    report = _write(tmp_path, analysis=[_section("本期收入100。")])
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    assert any(layer.layer == "semantics" for layer in result.layers)
    assert _semantics(result).findings_count == 0


def test_insight_legal_primary_causal_claim_passes(tmp_path: Path):
    facts = [
        {"id": "F1", "value": 100, "field": "revenue(20260630)",
         "source_url": "https://example.com/filing.pdf"},
        {"id": "F2", "value": 50, "field": "revenue(20250630)",
         "source_url": "https://example.com/filing.pdf"},
    ]
    ev = [{
        "status": "partial_read",
        "source_url": "https://example.com/filing.pdf",
        "fetched_at": "2026-10-29T20:00:00+08:00",
        "location": "physical p8", "period": "2026H1/2025H1",
        "fields": {"revenue": "extracted"}, "fact_ids": ["F1", "F2"],
    }]
    analysis = [{
        "module": "overview", "title": "原文事实", "evidence_tag": "B",
        "position": "overview",
        "facts_md": "本期收入100，上年同期50。[事实: F1][事实: F2]",
        "analysis_md": "因此本期收入增长有实际财报佐证[事实: F1]。",
        "facts": facts, "read_evidence": ev,
    }]
    report = _write(tmp_path, analysis=analysis)
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    layer = _semantics(result)
    assert not [d for d in layer.details if d["severity"] == "error"]


def test_insight_scenario_error_is_blocked(tmp_path: Path):
    body = ("现价100元，当前PE10x。\n"
            "|情景|条件|价格区间|\n|---|---|---|\n"
            "|悲观|PE<14|120 至 140|\n")
    report = _write(tmp_path, body=body, analysis=[_section("情景见正文。")])
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    layer = _semantics(result)
    assert layer.status == "fail"
    assert any(d["rule_id"] == "law6a-scenario-range-inconsistent"
               for d in layer.details)


def test_insight_historical_cashflow_wrong_period_is_blocked(tmp_path: Path):
    facts = [
        {"id": "F1", "value": 150, "field": "financials.n_cashflow_act(20260630)"},
        {"id": "F2", "value": 100, "field": "financials.n_income_attr_p(20260630)"},
        {"id": "F3", "value": 1.7, "formula": "170/100"},
    ]
    analysis = [_section(
        "2026 年上半年经营现金流/净利润（归母口径）为 1.70[事实: F3]。",
        facts=facts)]
    report = _write(
        tmp_path,
        body="2026 年上半年经营现金流/净利润（归母口径）为 1.70。",
        analysis=analysis)
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    layer = _semantics(result)
    assert layer.status == "fail"
    assert any(d["rule_id"] == "semantic-cashflow-caliber" for d in layer.details)


def test_insight_unverified_consensus_in_forward_pe_is_blocked(tmp_path: Path):
    facts = [{"id": "F1", "value": 918.01,
              "field": "检索摘要口径:2026 净利一致预期均值",
              "source_url": "https://example.com/search"}]
    analysis = [{
        "module": "overview", "title": "预期", "evidence_tag": "B",
        "position": "overview",
        "facts_md": "外部一致预期 918.01 亿元[事实: F1]。",
        "analysis_md": "据此前瞻 PE[事实: F1]。",
        "facts": facts,
    }]
    report = _write(tmp_path, analysis=analysis)
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    layer = _semantics(result)
    assert layer.status == "fail"
    assert any(d["rule_id"] == "semantic-consensus-unverified"
               and d["severity"] == "error" for d in layer.details)


def test_insight_action_phrase_is_blocked_by_lint(tmp_path: Path):
    report = _write(tmp_path, body="→ 可关注估值修复机会。",
                    analysis=[_section("正文。")])
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    lint = next(layer for layer in result.layers if layer.layer == "lint")
    assert lint.status == "fail"
    assert any(d["id"] == "wording-action-opportunity" for d in lint.details)


def test_insight_without_analysis_marks_unverified_not_complete(tmp_path: Path):
    report = _write(tmp_path, synthesis="absent", analysis=None)
    result = report_qc.qc_file(report, profile="claude", fail_on="error")
    layer = _semantics(result)
    assert any(d["rule_id"] == "semantic-analysis-sidecar-missing"
               for d in layer.details)
    # 无分析不伪造完整研究；insight-contract 仍走自己的合同
    assert any(layer.layer == "insight-contract" for layer in result.layers)


def test_semantics_module_unavailable_is_not_reported_as_executed(tmp_path: Path, monkeypatch):
    report = _write(tmp_path, analysis=[_section("正文。")])
    original = report_qc._load_stock_module

    def _missing(name):
        if name == "report_semantics":
            raise ImportError("missing")
        return original(name)

    monkeypatch.setattr(report_qc, "_load_stock_module", _missing)
    layer = report_qc._check_semantics(report, report.read_text(encoding="utf-8"))
    assert layer.status == "warn"
    assert any(d["id"] == "semantics-unavailable" for d in layer.details)
