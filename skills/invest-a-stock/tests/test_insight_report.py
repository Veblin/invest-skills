"""Contract tests for reader-first insight reports."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fixtures.collections import collection_v2_minimal


def _model(profile=None):
    from lib.insight_model import build_report_model
    return build_report_model(collection_v2_minimal(), "600176", profile)


def test_facts_are_sourced_and_derived_facts_explain_formula():
    model = _model()
    assert model["report_contract_version"] == "1.0"
    assert all(fact["source_ids"] and fact["as_of"] for fact in model["facts"])
    derived = next(fact for fact in model["facts"] if fact["id"] == "financials.ocf_to_np.latest")
    assert derived["formula"] == "n_cashflow_act/net_profit"


def test_ocf_ratio_formula_uses_actual_np_field():
    """R3：NP basis 变成归母时，formula 不能再写 net_profit（值对来源错）。"""
    from lib.insight_model import build_report_model

    collection = collection_v2_minimal()
    for dim in collection["dimensions"]:
        if dim["dimension"] == "financials":
            for row in dim["data"]:
                row["n_income_attr_p"] = row["net_profit"]
    model = build_report_model(collection, "600176", None)
    derived = next(fact for fact in model["facts"]
                   if fact["id"] == "financials.ocf_to_np.latest")
    assert derived["formula"] == "n_cashflow_act/n_income_attr_p"
    assert "归母" in derived["basis"]


@pytest.mark.parametrize("pe", [0.0, -12.34])
@pytest.mark.parametrize("profit", [None, 0, 1e8, -1e8])
def test_nonpositive_pe_does_not_establish_losses(pe, profit):
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    collection = collection_v2_minimal()
    for dim in collection["dimensions"]:
        if dim["dimension"] == "valuation":
            dim["data"][-1]["pe_ttm"] = pe
        if dim["dimension"] == "financials":
            dim["data"][-1]["net_profit"] = profit
    model = build_report_model(collection, "600176")
    finding = next(f for f in model["findings"] if f["id"] == "valuation-pe-nonpositive")
    assert "非正值" in finding["claim"] and "不计算分位" in finding["claim"]
    assert "亏损" not in finding["claim"] and "为负值" not in finding["claim"]
    assert not any(f["id"] == "valuation.pe_ttm.percentile" for f in model["facts"])
    for text in (render_insight_markdown(model), render_insight_html(model)):
        assert "非正值" in text
        assert "为负值（亏损期）" not in text


@pytest.mark.parametrize("sources", [
    ["akshare stock_history_dividend_detail"],
    ["akshare stock_dividend_cninfo", "akshare stock_shareholder_change_ths"],
    ["akshare stock_individual_notice_report", "akshare stock_history_dividend_detail"],
    [None],
])
def test_event_facts_keep_only_contributing_sources(sources):
    from lib.events import _build_summary
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    collection = collection_v2_minimal()
    collection["events"] = [
        {"date": "2026-06-10", "type": "dividend", "source": source}
        for source in sources]
    collection["_meta"] = {
        "events_legs": {"notice": "failed", "dividend": "ok", "holder_change": "ok"},
        "events_summary": _build_summary(collection["events"], 30),
    }
    for dim in collection["dimensions"]:
        if dim["dimension"] == "quote":
            dim["data"]["change_pct"] = -6.0
    model = build_report_model(collection, "600176")
    expected = {"events." + (s.replace("akshare ", "akshare.") if s else "unknown") for s in sources}
    for fact in model["facts"]:
        if fact["id"] in {"events.count", "events.types"}:
            assert set(fact["source_ids"]) == expected
            assert "事件" in fact["basis"] and "公告" not in fact["basis"]
    assert expected.issubset({s["id"] for s in model["sources"]})
    for text in (render_insight_markdown(model), render_insight_html(model)):
        assert "近窗口事件" in text and "近窗口公告" not in text
        if not any(s and "notice_report" in s for s in sources):
            assert "东财·个股公告" not in text


def test_notice_direction_provenance_is_separate_from_event_aggregate():
    from lib.insight_model import build_report_model

    collection = collection_v2_minimal()
    collection["events"] = [{"date": "2026-06-10", "source": "akshare stock_dividend_cninfo"}]
    collection["news"] = {"cards": [{"source": "notice", "direction": "neutral"}]}
    model = build_report_model(collection, "600176")
    fact = next(f for f in model["facts"] if f["id"] == "news.notice_directions")
    assert fact["source_ids"] == ["news.akshare.stock_individual_notice_report"]


def test_findings_reference_facts_and_carry_association_boundary():
    model = _model()
    fact_ids = {fact["id"] for fact in model["facts"]}
    assert model["findings"]
    for finding in model["findings"]:
        assert set(finding["fact_ids"]).issubset(fact_ids)
        assert finding["association_status"] == "descriptive"
        assert "买入" not in finding["claim"]


def test_profile_only_changes_ranking_not_evidence_set():
    base = _model()
    valuation = _model({"focuses": ["valuation"]})
    assert {f["id"] for f in base["findings"]} == {f["id"] for f in valuation["findings"]}
    assert valuation["findings"][0]["id"] == "valuation-position"


def test_insufficient_data_is_explicit_not_a_completed_conclusion():
    from lib.insight_model import build_report_model
    collection = collection_v2_minimal()
    collection["dimensions"] = collection["dimensions"][:1]
    collection["summary"] = {"total": 1, "available": 1, "sources_responded": 1}
    model = build_report_model(collection, "600176")
    assert model["completion"] == "insufficient"
    assert not model["findings"]
    assert model["core_tension"]["status"] == "insufficient"


def test_markdown_and_html_consume_same_finding_ids():
    from lib.render_insight import render_insight_html, render_insight_markdown
    model = _model()
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    for finding in model["findings"]:
        assert finding["claim"] in md
        assert f'evidence-{finding["id"]}' in html
    assert "不构成任何投资建议" in md
    assert 'id="dimension"' in html
    assert "字段来源单元格可悬停查看公式" in html


def test_sidecars_publish_facts_findings_and_manifest(tmp_path):
    from lib.insight_model import write_sidecars
    report = tmp_path / "sample.insight.md"
    written = write_sidecars(report, _model())
    manifest = json.loads(written["manifest"].read_text(encoding="utf-8"))
    assert manifest["facts_manifest"] == "sample.insight.facts.json"
    assert manifest["insight"] == "sample.insight.insight.json"
    assert json.loads(written["facts"].read_text(encoding="utf-8"))["facts"]


def test_shared_qc_accepts_a_complete_insight_and_rejects_missing_sidecars(tmp_path):
    from lib.render_insight import render_insight_html, render_insight_markdown
    from lib.insight_model import write_sidecars
    shared_lib = Path(__file__).resolve().parents[2] / "lib"
    sys.path.insert(0, str(shared_lib))
    try:
        from report_qc import qc_file
    finally:
        sys.path.remove(str(shared_lib))

    report = tmp_path / "600176-测试股份" / "sample.insight.md"
    report.parent.mkdir()
    model = _model()
    report.write_text(render_insight_markdown(model), encoding="utf-8")
    html = report.with_suffix(".html")
    html.write_text(render_insight_html(model), encoding="utf-8")
    write_sidecars(report, model, html_path=html)
    result = qc_file(report, fail_on="error")
    assert next(layer for layer in result.layers if layer.layer == "insight-contract").status == "pass"
    report.with_suffix(".facts.json").unlink()
    failed = qc_file(report, fail_on="error")
    assert next(layer for layer in failed.layers if layer.layer == "insight-contract").status == "fail"


def test_qc_rejects_html_that_is_not_from_same_findings(tmp_path):
    from lib.render_insight import render_insight_markdown
    from lib.insight_model import write_sidecars
    shared_lib = Path(__file__).resolve().parents[2] / "lib"
    sys.path.insert(0, str(shared_lib))
    try:
        from report_qc import qc_file
    finally:
        sys.path.remove(str(shared_lib))
    model = _model()
    report = tmp_path / "600176-测试股份" / "sample.insight.md"
    report.parent.mkdir()
    report.write_text(render_insight_markdown(model), encoding="utf-8")
    html = report.with_suffix(".html")
    html.write_text("<html>stale</html>", encoding="utf-8")
    write_sidecars(report, model, html_path=html)
    result = qc_file(report, fail_on="error")
    layer = next(layer for layer in result.layers if layer.layer == "insight-contract")
    assert layer.status == "fail"
    assert any(item["id"] == "insight-html-pair-mismatch" for item in layer.details)


@pytest.mark.parametrize("tamper", ["missing", "null", "empty", "remove-referenced", "duplicate-id",
                                    "finding", "counter-fact", "string-refs", "chain", "tension",
                                    "status-object", "status-list", "findings-int", "findings-bool"])
def test_qc_rejects_missing_or_unresolved_insight_evidence(tmp_path, tamper):
    from lib.insight_model import write_sidecars
    from lib.render_insight import render_insight_html, render_insight_markdown
    from report_qc import qc_file

    report = tmp_path / "600176-测试" / "sample.insight.md"
    report.parent.mkdir()
    report.write_text(render_insight_markdown(_model()), encoding="utf-8")
    html = report.with_suffix(".html")
    html.write_text(render_insight_html(_model()), encoding="utf-8")
    paths = write_sidecars(report, _model(), html_path=html)
    facts = json.loads(paths["facts"].read_text(encoding="utf-8"))
    insight = json.loads(paths["insight"].read_text(encoding="utf-8"))
    if tamper == "missing":
        facts.pop("facts")
    elif tamper == "null":
        facts["facts"] = None
    elif tamper == "empty":
        facts["facts"] = []
    elif tamper == "remove-referenced":
        ref = insight["findings"][0]["fact_ids"][0]
        facts["facts"] = [f for f in facts["facts"] if f["id"] != ref]
    elif tamper == "duplicate-id":
        facts["facts"].append(dict(facts["facts"][0]))
    elif tamper == "finding":
        insight["findings"][0]["fact_ids"] = ["no-such-fact"]
    elif tamper == "counter-fact":
        insight["findings"][0]["counter_fact_ids"] = ["no-such-fact"]
    elif tamper == "string-refs":
        insight["findings"][0]["fact_ids"] = "financials.ocf_to_np.latest"
    elif tamper == "chain":
        insight["analysis_chains"][0]["fact_ids"] = ["no-such-fact"]
    elif tamper == "tension":
        insight["core_tension"]["fact_ids"] = ["no-such-fact"]
    elif tamper == "status-object":
        insight["completion"] = {}
    elif tamper == "status-list":
        insight["completion"] = []
    elif tamper == "findings-int":
        insight["findings"] = 1
    elif tamper == "findings-bool":
        insight["findings"] = True
    paths["facts"].write_text(json.dumps(facts), encoding="utf-8")
    paths["insight"].write_text(json.dumps(insight), encoding="utf-8")
    result = qc_file(report, fail_on="error")
    layer = next(layer for layer in result.layers if layer.layer == "insight-contract")
    assert layer.status == "fail", layer.details
    assert result.overall == "FAIL"


def test_bare_code_insight_still_requires_evidence_sidecars(tmp_path):
    from lib.render_insight import render_insight_markdown
    from report_qc import qc_file

    report = tmp_path / "600176" / "sample.insight.md"
    report.parent.mkdir()
    report.write_text(render_insight_markdown(_model()), encoding="utf-8")
    result = qc_file(report, fail_on="error")
    assert result.report_type == "stock"
    assert next(l for l in result.layers if l.layer == "insight-contract").status == "fail"
    assert result.overall == "FAIL"


def test_empty_insufficient_insight_without_fact_references_is_valid(tmp_path):
    from lib.insight_model import build_report_model, write_sidecars
    from lib.render_insight import render_insight_markdown
    from report_qc import qc_file

    model = build_report_model({"dimensions": []}, "600176")
    assert model["facts"] == [] and model["findings"] == [] and model["completion"] == "insufficient"
    report = tmp_path / "600176-未知" / "empty.insight.md"
    report.parent.mkdir()
    report.write_text(render_insight_markdown(model), encoding="utf-8")
    write_sidecars(report, model)
    assert next(l for l in qc_file(report).layers if l.layer == "insight-contract").status == "pass"


# ══════════════════════════════════════════════════════════════════
# 分析合成（analysis.json 注入）：独立分区，不污染确定性引擎块
#
# 背景：项目最有价值的分析合成只被 full 消费且渲染在文末，读者拿到的
# 「阅读面」反而没有它。此处把 analysis 接进 insight，但**不改 completion**
# ——让 AI 散文把「证据不足」抬成「分析完成」会同时违反诚实性与兼容性。
# ══════════════════════════════════════════════════════════════════

_ANALYSIS_SECTION = {
    "module": "financials",
    "title": "单位盈利下滑是扩产代价还是竞争格局",
    "facts_md": "综合毛利率 25.02% → 23.93%。",
    "analysis_md": "**结论：** 判别变量是三季报境内毛利率。",
    "evidence_tag": "B",
    "position": "financials",
}


def _analysis(**overrides):
    return [{**_ANALYSIS_SECTION, **overrides}]


def test_original_locations_remain_in_both_reading_audit_formats():
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    evidence = {
        "status": "partial_read", "source_url": "https://example.org/report.pdf",
        "fetched_at": "2026-01-01T12:00:00+08:00", "period": "2025H1",
        "location": "PDF p17，分部表",
    }
    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis(read_evidence=[evidence]))
    for text in (render_insight_markdown(model), render_insight_html(model)):
        assert "https://example.org/report.pdf" in text
        assert "PDF p17，分部表" in text and "部分读取" in text
        assert "完整读取" not in text
        assert text.index("原文定位") < text.index("</details>")


def test_synthesis_absent_without_analysis_and_contract_still_passes():
    from lib.insight_model import validate_insight

    model = _model()
    assert model["synthesis"] == {"status": "absent", "source": None,
                                  "section_count": 0, "sections": []}
    assert validate_insight(model) == []


def test_injection_does_not_change_deterministic_blocks():
    """注入分析合成不得改变任何引擎块——completion 与 synthesis 是两条独立状态轴。"""
    from lib.insight_model import build_report_model

    coll = collection_v2_minimal()
    base = build_report_model(coll, "600176")
    injected = build_report_model(coll, "600176", analysis=_analysis())
    for key in ("facts", "findings", "core_tension", "analysis_chains",
                "discoveries", "completion", "gaps"):
        assert json.dumps(base[key], sort_keys=True, ensure_ascii=False) == \
            json.dumps(injected[key], sort_keys=True, ensure_ascii=False), key


def test_invalid_payload_raises_insight_schema_error():
    import pytest
    from lib.insight_model import InsightSchemaError, build_report_model

    coll = collection_v2_minimal()
    with pytest.raises(InsightSchemaError):
        build_report_model(coll, "600176", analysis=[{"module": "x"}])
    with pytest.raises(InsightSchemaError):
        # 围栏代码不属 md 子集 → analysis_schema 拒绝，不得静默降级成 absent
        build_report_model(coll, "600176", analysis=_analysis(analysis_md="```\ncode\n```"))


def test_validate_synthesis_rejects_inconsistent_blocks():
    from lib.insight_model import _validate_synthesis

    assert _validate_synthesis(None) == []
    assert _validate_synthesis({"status": "wat", "sections": []}) != []
    assert _validate_synthesis({"status": "absent", "sections": [{}]}) != []
    assert _validate_synthesis({"status": "injected", "sections": [],
                                "section_count": 0}) != []
    assert _validate_synthesis({"status": "injected", "section_count": 2,
                                "sections": [_ANALYSIS_SECTION]}) != []
    assert _validate_synthesis({"status": "injected", "section_count": 1,
                                "sections": [{**_ANALYSIS_SECTION, "title": ""}]}) != []


def test_injected_analysis_reads_first_and_engine_material_is_audit_fold():
    """有分析注入：首风险 → 分析合成 → 引擎审计折叠；数字来源说明不得再自相矛盾。"""
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis())
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    for text in (md, html):
        assert _ANALYSIS_SECTION["title"] in text
        assert "模型撰写" in text
        # 协议已支持 facts 公式复算/来源回查，旧横幅「未经引擎来源校验」是错的。
        assert "未经引擎来源校验" not in text
        assert "AI 研究解读" in text and "依据和原文核对" in text
        # 不把引擎 complete 或 AI 散文说成整体研究完成。
        assert "分析完成" not in text
        assert "不含对本轮补充原文的阅读" in text
        assert "不等同于完整研究结论" in text
        # 没有 read_at 的段不猜测材料读取时点。
        assert "最晚材料读取时点" not in text
        # 首条完整风险声明必须在分析合成之前。
        assert text.index("不构成任何投资建议") < text.index("分析合成（模型撰写）")
    # 价值内容前置：分析合成在引擎结论与核心矛盾之前。
    assert md.index("## 分析合成（模型撰写）") < md.index("## 引擎自动检查")
    assert md.index("## 分析合成（模型撰写）") < md.index("## 核心矛盾")
    assert html.index('id="synthesis"') < html.index('id="engine-audit"')
    assert html.index('id="synthesis"') < html.index("核心矛盾")
    # 引擎结论/缺口仍在产物里，但收进审计 details；不是删除或隐藏证据。
    audit_marker = "<details><summary>展开：引擎结论"
    assert audit_marker in md
    assert md.index(audit_marker) < md.index("## 可得结论")
    assert 'id="engine-audit"' in html
    for finding in model["findings"]:
        assert finding["claim"] in md
        assert finding["claim"] in html


def test_engine_gaps_and_observations_are_preserved_inside_audit_fold():
    """旧缺口/观察节点不得消失，也不得在 AI 分析之前争夺首屏。"""
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis())
    model["gaps"] = [{
        "id": "gap.receivables", "dimension": "应收账款",
        "reason": "本轮采集未包含应收账款与存货明细", "attempted_sources": ["none"],
    }]
    model["findings"][0]["verification"] = {
        "event": "下一次定期报告", "test": "核对应收账款与存货的同口径变化",
    }
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    audit_start = md.index("<details><summary>展开：引擎结论")
    audit_end = md.index("</details>", audit_start)
    audit_block = md[audit_start:audit_end]
    assert "本轮采集未包含应收账款与存货明细" in audit_block
    assert "下一次定期报告" in audit_block
    # 分析合成在审计资料之前：旧缺口不在首屏与 AI 叙述争夺。
    assert md.index("## 分析合成（模型撰写）") < audit_start
    # HTML 同样保留（在 engine-audit 折叠内）。
    assert "本轮采集未包含应收账款与存货明细" in html
    assert html.index('id="engine-audit"') < html.index("本轮采集未包含应收账款与存货明细")


def test_all_gaps_are_rendered_in_both_formats():
    """缺口不得因折叠或格式差异被截断：MD/HTML 都保留全部条目。"""
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = _model()
    model["gaps"] = [{
        "id": f"gap.{i}", "dimension": f"维度{i}",
        "reason": f"缺口{i}：本轮未取得", "attempted_sources": ["none"],
    } for i in range(5)]
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    for i in range(5):
        assert f"缺口{i}：本轮未取得" in md
        assert f"缺口{i}：本轮未取得" in html


def test_engine_only_status_says_data_only_and_never_overall_complete():
    """无分析注入：completion=complete 只能表示引擎证据充分，不得叫「分析完成」。"""
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = _model()
    # 渲染层状态轴测试：直接置引擎完成度，不改变 completion 推导。
    model["completion"] = "complete"
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    for text in (md, html):
        assert "分析完成" not in text
        assert "研究分析尚未提供" in text
        assert "仅数据状态" in text
        assert "不能作为完整研究结论使用" in text
    assert "研究分析：** 尚未提供（仅数据与规则状态）" in md
    assert "引擎数据与规则检查：** 证据充分" in md
    assert "<b>研究分析：</b>尚未提供（仅数据与规则状态）" in html
    assert "<b>引擎数据与规则检查：</b>证据充分" in html
    # 引擎 Findings 仍可看，且在首屏（证据折叠之前）。
    for finding in model["findings"]:
        assert finding["claim"] in md
        assert finding["claim"] in html
    assert md.index("## 可得结论") < md.index("<details><summary>展开：本次新增发现")
    assert html.index("可得结论") < html.index('id="engine-audit"')
    # 下一核验与缺口也在首屏，不因「只有数据状态」而藏起。
    assert md.index("## 观察节点与更新规则") < md.index("<details><summary>展开：本次新增发现")
    assert md.index("## 已知未知与补证路径") < md.index("<details><summary>展开：本次新增发现")


def test_two_status_axes_are_independent_and_never_say_overall_complete():
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_markdown

    absent = render_insight_markdown(_model())
    injected = render_insight_markdown(
        build_report_model(collection_v2_minimal(), "600176", analysis=_analysis()))
    assert "研究分析：** 尚未提供（仅数据与规则状态）" in absent
    assert "研究分析：** 已提供（模型撰写，1 段）" in injected
    assert "分析完成" not in absent and "分析完成" not in injected

    def engine_axis(text):
        line = next(l for l in text.splitlines() if "引擎数据与规则检查" in l)
        return line.split("｜")[1].strip()

    # 同一份 collection：注入前后引擎轴显示必须一致——AI 散文不得抬高 completion。
    assert engine_axis(absent) == engine_axis(injected)


def test_synthesis_facts_are_collapsed_before_analysis_and_analysis_stays_readable():
    """facts_md 与 analysis_md 常引用同一组数字：事实核对折叠，分析直读。

    折叠块放在分析之前：真实分析正文用「上列」指代该块；折叠后首屏仍是
    分析正文，数字不在主面重复。
    """
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis())
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    md_details = md.index("<details><summary>事实与核对")
    md_details_end = md.index("</details>", md_details)
    assert md_details < md.index(_ANALYSIS_SECTION["facts_md"]) < md_details_end
    assert md.index(_ANALYSIS_SECTION["analysis_md"]) > md_details_end
    # HTML 把 **结论：** 渲染成 <strong>，用正文子串定位分析段。
    analysis_text = "判别变量是三季报境内毛利率"
    facts_text = "综合毛利率 25.02% → 23.93%。"
    html_details = html.index("<details><summary>事实与核对")
    html_details_end = html.index("</details>", html_details)
    assert html_details < html.index(facts_text) < html_details_end
    assert html.index(analysis_text) > html_details_end


_ANALYSIS_WITH_READ = {
    "module": "financials",
    "title": "材料读取时点测试",
    "facts_md": "毛利率 25.02% → 23.93%。",
    "analysis_md": "**结论：** 读取时点应与采集截止分开显示。",
    "evidence_tag": "B",
    "position": "financials",
    "facts": [
        {
            "id": "F1", "value": 25.02, "unit": "%", "period": "2026H1",
            "source_url": "https://example.com/report.pdf", "location": "p.1",
            "verification": {
                "status": "verified", "publisher": "测试公司", "as_of": "2026-06-30",
                "sample": "测试报告 毛利率", "location": "p.1",
                "read_at": "2026-10-30T00:39:09+08:00",
                "source_url": "https://example.com/report.pdf",
            },
        },
        {
            "id": "F2", "value": 23.93, "unit": "%", "period": "2026H1",
            "source_url": "https://example.com/report.pdf", "location": "p.1",
            "verification": {
                "status": "verified", "publisher": "测试公司", "as_of": "2026-06-30",
                "sample": "测试报告 毛利率", "location": "p.1",
                "read_at": "2026-10-30T00:39:09+08:00",
                "source_url": "https://example.com/report.pdf",
            },
        },
    ],
    "read_evidence": [{
        "status": "partial_read", "source_url": "https://example.com/report.pdf",
        "fetched_at": "2026-10-29T21:03:53+08:00",
        "read_at": "2026-10-30T00:39:09+08:00",
        "period": "2026H1", "location": "p.1", "fact_ids": ["F1", "F2"],
    }],
}


def test_synthesis_displays_model_recorded_read_cutoff_when_present():
    """R7：模型材料读取时点来自既有 verification/read_evidence，与采集截止分开。"""
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=[_ANALYSIS_WITH_READ])
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    for text in (md, html):
        assert "模型记录的最晚材料读取时点" in text
        assert "2026-10-30 00:39" in text
        assert "与引擎采集截止可以不同" in text
    assert md.index("最晚材料读取时点") > md.index("## 分析合成（模型撰写）")


def test_synthesis_read_label_tolerates_mixed_timezone_awareness():
    """协议未强制时区：naive 与 aware 混合不得让 max() 抛 TypeError。"""
    from lib.render_insight import _synthesis_read_label

    model = {"synthesis": {"status": "injected", "sections": [
        {"facts": [{"verification": {"read_at": "2026-10-30T00:39:09"}}]},
        {"read_evidence": [{"read_at": "2026-10-30T01:00:00+08:00"}]},
    ]}}
    label = _synthesis_read_label(model)
    assert label and "北京时间" in label


@pytest.mark.parametrize("inject", [False, True])
def test_md_and_html_share_reader_section_order(inject):
    """两格式同序：分析（如有）→ 引擎结论 → 核验/缺口 → 证据底稿 → 尾部风险。"""
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis() if inject else None)
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    markers = ["可得结论", "核心矛盾", "观察节点与更新规则",
               "已知未知与补证路径", "证据底稿", "免责声明"]
    if inject:
        markers = ["分析合成（模型撰写）", "引擎自动检查"] + markers
    for text in (md, html):
        # rindex：审计说明里也会出现「证据底稿」字样，章节标题是最后一次出现。
        positions = [text.rindex(marker) for marker in markers]
        assert positions == sorted(positions), [
            (marker, text.rindex(marker)) for marker in markers]


@pytest.mark.parametrize("inject", [False, True])
def test_head_and_tail_risk_are_complete_in_md_and_html(inject):
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html, render_insight_markdown

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis() if inject else None)
    md = render_insight_markdown(model)
    html = render_insight_html(model)
    for text in (md, html):
        head = text.index("不构成任何投资建议")
        tail = text.rindex("不构成投资建议")
        assert head < tail
        assert "买卖指令" in text and "目标价预测" in text
        assert "数据可能存在滞后、缺失或口径差异" in text
        assert tail > text.index("证据底稿")


def test_synthesis_titles_are_escaped_in_html():
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis(title="<b>x</b>"))
    html = render_insight_html(model)
    assert "&lt;b&gt;x&lt;/b&gt;" in html
    assert "<b>x</b>" not in html


def test_sidecars_bind_analysis_path_in_manifest(tmp_path):
    from lib.insight_model import write_sidecars

    report = tmp_path / "sample.insight.md"
    sidecar = tmp_path / "sample.insight.analysis.json"
    sidecar.write_text("[]", encoding="utf-8")
    written = write_sidecars(report, _model(), analysis_path=sidecar)
    manifest = json.loads(written["manifest"].read_text(encoding="utf-8"))
    assert manifest["analysis_sidecar"] == "sample.insight.analysis.json"
    assert json.loads(written["insight"].read_text(encoding="utf-8"))["synthesis"] == {
        "status": "absent", "source": None, "section_count": 0, "sections": []}
    assert written["analysis"] == sidecar


def test_qc_flags_injected_synthesis_without_same_generation_sidecar(tmp_path):
    from lib.insight_model import build_report_model, write_sidecars
    from lib.render_insight import render_insight_html, render_insight_markdown
    shared_lib = Path(__file__).resolve().parents[2] / "lib"
    sys.path.insert(0, str(shared_lib))
    try:
        from report_qc import qc_file
    finally:
        sys.path.remove(str(shared_lib))

    report = tmp_path / "600176-测试股份" / "sample.insight.md"
    report.parent.mkdir()
    model = build_report_model(collection_v2_minimal(), "600176", analysis=_analysis())
    report.write_text(render_insight_markdown(model), encoding="utf-8")
    html = report.with_suffix(".html")
    html.write_text(render_insight_html(model), encoding="utf-8")
    sidecar = report.with_suffix(".analysis.json")
    sidecar.write_text(json.dumps(_analysis(), ensure_ascii=False), encoding="utf-8")
    write_sidecars(report, model, html_path=html, analysis_path=sidecar)

    def contract_layer(path):
        return next(layer for layer in qc_file(path, fail_on="error").layers
                    if layer.layer == "insight-contract")

    assert contract_layer(report).status == "pass"

    sidecar.unlink()
    layer = contract_layer(report)
    assert layer.status == "fail"
    assert any(item["id"] == "insight-analysis-sidecar-missing" for item in layer.details)


def test_engine_audit_fold_does_not_bypass_conclusion_evidence_qc(tmp_path):
    """折叠只是阅读层：展开后的引擎结论仍须过 R-A2 结论段证据检查。"""
    from lib.insight_model import build_report_model, write_sidecars
    from lib.render_insight import render_insight_html, render_insight_markdown
    shared_lib = Path(__file__).resolve().parents[2] / "lib"
    sys.path.insert(0, str(shared_lib))
    try:
        from report_qc import qc_file
    finally:
        sys.path.remove(str(shared_lib))

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis())
    report = tmp_path / "600176-测试股份" / "fold.insight.md"
    report.parent.mkdir()
    md = render_insight_markdown(model)
    report.write_text(md, encoding="utf-8")
    html = report.with_suffix(".html")
    html.write_text(render_insight_html(model), encoding="utf-8")
    sidecar = report.with_suffix(".analysis.json")
    sidecar.write_text(json.dumps(_analysis(), ensure_ascii=False), encoding="utf-8")
    write_sidecars(report, model, html_path=html, analysis_path=sidecar)

    # 正例：新阅读顺序下必需区块仍在（structure）且契约层通过。
    result = qc_file(report, fail_on="error")
    structure = next(layer for layer in result.layers if layer.layer == "structure")
    assert not [d for d in structure.details if d["id"] == "insight-structure"]
    contract = next(layer for layer in result.layers if layer.layer == "insight-contract")
    assert contract.status == "pass"

    # 反例：在折叠的 `## 可得结论` 里塞裸断言，机器仍必须报 error。
    needle = "## 可得结论（引擎规则检查，采集截止）\n\n"
    assert needle in md
    report.write_text(
        md.replace(needle, needle + "- 该标的有望走强。\n\n", 1),
        encoding="utf-8")
    failed = qc_file(report, fail_on="error")
    conclusion = next(layer for layer in failed.layers if layer.layer == "conclusion-evidence")
    assert any(d["id"] == "wording-conclusion-evidence" for d in conclusion.details)


def test_html_is_self_contained_and_keeps_table_and_anchor_navigation():
    """HTML 必须离线可读：无外链脚本/样式，事实表与 Finding 锚点齐全。"""
    from lib.insight_model import build_report_model
    from lib.render_insight import render_insight_html

    model = build_report_model(collection_v2_minimal(), "600176",
                               analysis=_analysis())
    html = render_insight_html(model)
    assert "<script src=" not in html and "<link rel=" not in html
    assert "<table>" in html and 'id="facts"' in html and 'id="dimension"' in html
    assert "closest('details')" in html   # 锚点落到折叠内容时自动展开
    assert html.count("<details") == html.count("</details>")
    for finding in model["findings"]:
        assert f'id="evidence-{finding["id"]}"' in html
        assert f'href="#evidence-{finding["id"]}"' in html


def test_qc_ignores_legacy_insight_without_synthesis_key(tmp_path):
    """旧产物（.insight.json 无 synthesis 键）不得因新规则被误判。"""
    from lib.insight_model import write_sidecars
    from lib.render_insight import render_insight_markdown
    shared_lib = Path(__file__).resolve().parents[2] / "lib"
    sys.path.insert(0, str(shared_lib))
    try:
        from report_qc import qc_file
    finally:
        sys.path.remove(str(shared_lib))

    report = tmp_path / "600176-测试股份" / "legacy.insight.md"
    report.parent.mkdir()
    model = _model()
    report.write_text(render_insight_markdown(model), encoding="utf-8")
    written = write_sidecars(report, model)
    payload = json.loads(written["insight"].read_text(encoding="utf-8"))
    payload.pop("synthesis", None)
    written["insight"].write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    layer = next(layer for layer in qc_file(report, fail_on="error").layers
                 if layer.layer == "insight-contract")
    assert not any(str(item["id"]).startswith("insight-synthesis")
                   or "analysis-sidecar" in str(item["id"]) for item in layer.details)


def test_discovery_lines_separate_low_signal_change_from_incomparable_note():
    """低信号变化属于新增发现；口径不可比提醒独立呈现。"""
    from lib.render_insight import _discovery_lines, _event_warning_lines

    model = {"discoveries": {
        "status": "changed", "items": [],
        "events": {
            "count_change": 0, "new_types": [], "removed_types": [],
            "low_signal_change": {"procedural": -10, "unclassified": 10},
            "types_incomparable": True,
        },
    }}
    line = next(ln for ln in _discovery_lines(model) if ln.startswith("- **事件**"))
    assert "程序性公告 -10" in line and "未分类公告 +10" in line
    assert "类型未比较" not in line
    assert "类型未比较" in "\n".join(_event_warning_lines(model))
    assert "procedural" not in line and "unclassified" not in line, "英文键泄漏进中文产物"
