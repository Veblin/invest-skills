"""v0.3.3 W2 research_context 测试（纯离线，合成数据，不含真实公司数据）。

锚点：
- R1：collection 研究截止前不得使用未来 ann_date 的财务行；派生视图留痕；
- 可比口径：年报/同报告期/单季差分/TTM 分列，不把累计值混成趋势；
- 零值/负值/缺失/重述版本选择；
- 宏观序列只有两点、无 as_of、未来 as_of 的边界。
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import agent_facts as af  # noqa: E402
from lib import research_context as rc  # noqa: E402


# ---------------------------------------------------------------------------
# 合成 collection
# ---------------------------------------------------------------------------

def _row(period: str, ann: str | None, **kw) -> dict:
    r = {"end_date": period, "ann_date": ann}
    r.update(kw)
    return r


def _fin_rows() -> list[dict]:
    # 累计口径：Q1 < H1 < Q3 < FY；金额为任意合成值。
    rows = [
        _row("20260630", "20260820", revenue=130e8, net_profit=12e8,
             n_cashflow_act=5e8, profit_dedt=11e8,
             grossprofit_margin=21.0, netprofit_margin=9.2, roe=6.0,
             debt_to_assets=40.0),
        _row("20260331", "20260420", revenue=60e8, net_profit=5e8,
             n_cashflow_act=2e8, profit_dedt=4e8,
             grossprofit_margin=20.5, netprofit_margin=8.3, roe=2.5,
             debt_to_assets=39.0),
        _row("20251231", "20260320", revenue=220e8, net_profit=22e8,
             n_cashflow_act=20e8, profit_dedt=20e8,
             grossprofit_margin=21.0, netprofit_margin=10.0, roe=10.0,
             debt_to_assets=41.0),
        _row("20250930", "20251025", revenue=160e8, net_profit=16e8,
             n_cashflow_act=14e8, profit_dedt=15e8,
             grossprofit_margin=20.8, netprofit_margin=10.0, roe=7.0,
             debt_to_assets=41.0),
        _row("20250630", "20250820", revenue=100e8, net_profit=10e8,
             n_cashflow_act=8e8, profit_dedt=9e8,
             grossprofit_margin=20.0, netprofit_margin=10.0, roe=5.0,
             debt_to_assets=42.0),
        _row("20250331", "20250420", revenue=40e8, net_profit=4e8,
             n_cashflow_act=2e8, profit_dedt=3.5e8,
             grossprofit_margin=19.5, netprofit_margin=10.0, roe=2.0,
             debt_to_assets=42.0),
        _row("20241231", "20250320", revenue=180e8, net_profit=18e8,
             n_cashflow_act=15e8, profit_dedt=16e8,
             grossprofit_margin=19.0, netprofit_margin=10.0, roe=9.0,
             debt_to_assets=43.0),
        # R1 反例：报告期 2026Q3 尚未结束、公告日在截止之后；只有盈利字段。
        _row("20260930", "20261030", revenue=None, net_profit=None,
             n_cashflow_act=None, profit_dedt=None,
             grossprofit_margin=99.0, netprofit_margin=99.0, roe=99.0,
             debt_to_assets=30.0),
    ]
    # 默认 fixture 模拟显式归母字段（producer 可能由 income 回填）；
    # legacy-only 反例在 TestProfitBasis 中单独构造。
    for r in rows:
        if r.get("net_profit") is not None:
            r["n_income_attr_p"] = r["net_profit"]
    return rows


def _coll(fin: list[dict] | None = None, *, fetched: str = "2026-10-29T13:00:00+00:00",
          macro: dict | None = None, **top) -> dict:
    c = {
        "symbol": "999999",
        "fetched_at": fetched,
        "dimensions": [{"dimension": "financials", "data": _fin_rows() if fin is None else fin}],
    }
    if macro is not None:
        c["macro_context"] = macro
    c.update(top)
    return c


def _items(context: dict) -> dict[str, dict]:
    return {it["key"]: it for it in context["items"]}


def _series_values(values: list[float], start: str = "2026-01-01") -> list[list]:
    import datetime as dt
    base = dt.date.fromisoformat(start)
    return [(base + dt.timedelta(days=i)).isoformat() for i in range(len(values))], values


# ---------------------------------------------------------------------------
# R1 截止 / 未来披露
# ---------------------------------------------------------------------------

class TestPublicationCutoff:
    def test_future_ann_row_is_excluded_and_recorded(self):
        sel = rc.select_financial_rows(_coll())
        assert sel["cutoff"] == "20261029"
        assert [r["end_date"] for _, r in sel["rows"]][-1] == "20260630"
        assert any(s["period"] == "20260930" and "公告日" in s["reason"]
                   for s in sel["skipped"])
        ctx = rc.build_research_context(_coll())
        items = _items(ctx)
        assert items["financial.cutoff"]["value"] == "20261029"
        assert items["financial.skipped_future"]["value"] == 1
        assert "20260930" in items["financial.skipped_future"]["display"]

    def test_latest_period_is_not_mixed_with_future_profitability(self):
        biz, _ctx = af.build_role("business", _coll())
        biz_labels = {it["label"]: it for it in biz.items}
        assert biz_labels["最新报告期"]["value"] == "20260630"
        fin, _ctx2 = af.build_role("financial", _coll())
        labels = {it["label"]: it for it in fin.items}
        assert labels["同报告期基准期"]["value"] == "20250630"
        # 未来行的 99% 毛利率/ROE 不得进入年报或同报告期序列。
        joined = "\n".join(it["text"] for it in fin.items)
        assert "99.00" not in joined
        assert "20260930" not in labels["趋势窗口报告期"]["value"]

    def test_future_revision_is_not_used_even_if_fields_complete(self):
        rows = [
            _row("20260630", "20260820", revenue=130.0, net_profit=12.0,
                 n_cashflow_act=5.0),
            _row("20260630", "20261101", revenue=999.0, net_profit=999.0,
                 n_cashflow_act=999.0),
        ]
        sel = rc.select_financial_rows(_coll(rows))
        assert len(sel["rows"]) == 1
        assert sel["rows"][0][1]["revenue"] == 130.0
        assert any(s["ann_date"] == "20261101" for s in sel["skipped"])

    def test_revision_before_cutoff_prefers_newest_ann_date(self):
        rows = [
            _row("20260630", "20260801", revenue=100.0, net_profit=float("nan")),
            _row("20260630", "20260822", revenue=100.0, net_profit=12.0),
        ]
        sel = rc.select_financial_rows(_coll(rows))
        assert len(sel["rows"]) == 1
        assert sel["rows"][0][1]["net_profit"] == 12.0
        assert sel["revisions"][0]["selected_ann"] == "20260822"

    def test_same_ann_date_prefers_more_complete_row(self):
        rows = [
            _row("20260630", "20260822", revenue=100.0, net_profit=float("nan")),
            _row("20260630", "20260822", revenue=100.0, net_profit=12.0,
                 n_cashflow_act=5.0),
        ]
        sel = rc.select_financial_rows(_coll(rows))
        assert sel["rows"][0][1]["net_profit"] == 12.0

    def test_missing_ann_before_cutoff_is_included_but_flagged(self):
        rows = [_row("20260630", None, revenue=130e8, net_profit=12e8,
                     n_cashflow_act=5e8)]
        sel = rc.select_financial_rows(_coll(rows))
        assert len(sel["rows"]) == 1
        assert sel["missing_ann"] == ["20260630"]
        items = _items(rc.build_research_context(_coll(rows)))
        assert items["financial.missing_ann"]["kind"] == "unavailable"
        assert "公告时点未核" in items["financial.missing_ann"]["reason"]

    def test_missing_cutoff_is_explicit_and_does_not_claim_filtering(self):
        c = _coll(fetched="")
        c.pop("fetched_at")
        ctx = rc.build_research_context(c)
        items = _items(ctx)
        assert items["financial.cutoff"]["kind"] == "unavailable"
        assert "无法验证未来披露" in items["financial.cutoff"]["reason"]

    def test_wrapper_collection_is_unwrapped(self):
        wrapper = {"raw_json": _coll()}
        sel = rc.select_financial_rows(rc.unwrap_collection(wrapper))
        assert sel["cutoff"] == "20261029"

    def test_selection_does_not_mutate_sealed_rows(self):
        """R1：源封存只读；过滤/取舍只发生在派生视图。"""
        data = _fin_rows()
        before = [dict(r) for r in data]
        rc.select_financial_rows(_coll(data))
        assert data == before


# ---------------------------------------------------------------------------
# 可比财务：同报告期 / 单季 / TTM
# ---------------------------------------------------------------------------

class TestComparableFinancials:
    def test_same_period_uses_exact_same_mmdd_only(self):
        ctx = rc.build_research_context(_coll())
        items = _items(ctx)
        sp = items["financial.same_period.revenue"]
        assert sp["value"] == [100.0, 130.0]
        assert "2025H1" in sp["display"] and "2026H1" in sp["display"]
        assert items["financial.same_period.ocf_ni_ratio_change"]["value"] == pytest.approx(
            round(5.0 / 12.0 - 8.0 / 10.0, 3), abs=1e-9)
        assert items["financial.same_period.grossprofit_margin_change"]["value"] == 1.0

    def test_quarterly_is_derived_from_cumulative_not_mixed(self):
        ctx = rc.build_research_context(_coll())
        items = _items(ctx)
        q = items["financial.quarterly.revenue"]
        # Q2 2026 = H1 130 - Q1 60 = 70；不是 H1 的 130 也不是 Q1 的 60。
        assert 70.0 in q["value"]
        assert q["value"][-1] == 70.0
        assert "差分重建" in q["label"]

    def test_ttm_uses_fy_plus_current_minus_prior_same_period(self):
        ctx = rc.build_research_context(_coll())
        items = _items(ctx)
        assert items["financial.ttm.revenue"]["value"] == pytest.approx(250.0)
        assert "FY2025" in items["financial.ttm.revenue"]["formula"]

    def test_missing_prior_same_period_does_not_substitute_other_period(self):
        rows = [r for r in _fin_rows() if r["end_date"] != "20250630"]
        ctx = rc.build_research_context(_coll(rows))
        items = _items(ctx)
        assert items["financial.same_period"]["kind"] == "unavailable"
        assert "无历史对照" in items["financial.same_period"]["reason"]
        assert "financial.same_period.ocf_ni_ratio_change" not in items

    def test_annual_and_same_period_are_separate_series(self):
        ctx = rc.build_research_context(_coll())
        items = _items(ctx)
        assert items["financial.annual.revenue"]["value"] == [180.0, 220.0]
        assert items["financial.same_period.revenue"]["value"] == [100.0, 130.0]

    def test_zero_is_legal_value_not_missing(self):
        rows = [
            _row("20250630", "20250820", revenue=100e8, net_profit=10e8,
                 n_cashflow_act=8e8, profit_dedt=9e8,
                 grossprofit_margin=20.0, roe=5.0),
            _row("20260630", "20260820", revenue=0.0, net_profit=0.0,
                 n_cashflow_act=0.0, profit_dedt=0.0,
                 grossprofit_margin=0.0, roe=0.0),
        ]
        facts = af.build_business(_coll(rows))
        labels = {it["label"]: it for it in facts.items}
        assert labels["最新期 营收"]["value"] == 0.0
        assert labels["最新期 净利润"]["value"] == 0.0
        assert rc.num(0) == 0.0
        # 基期为 0 的同比不可定义，必须 None/不可得，不得写 0%。
        assert rc.pct(10.0, 0.0) is None
        ctx = rc.build_research_context(_coll(rows))
        items = _items(ctx)
        assert items["financial.same_period.revenue"]["value"] == [100.0, 0.0]
        # 最新净利 0 → 覆盖比无定义，不得产出 0 倍或猜测方向。
        assert items["financial.same_period.ocf_ni_ratio_change"]["kind"] == "unavailable"


class TestProfitBasis:
    """R3：利润字段/口径必须显式，不能按 legacy 字段名猜合并/非归母。"""

    @staticmethod
    def _two(np1, attr1, np2, attr2, **extra):
        rows = [
            _row("20250630", "20250820", revenue=100e8, net_profit=np1,
                 n_income_attr_p=attr1, n_cashflow_act=80e8,
                 profit_dedt=95e8, grossprofit_margin=20.0),
            _row("20260630", "20260820", revenue=130e8, net_profit=np2,
                 n_income_attr_p=attr2, n_cashflow_act=50e8,
                 profit_dedt=110e8, grossprofit_margin=21.0),
        ]
        for key, val in extra.items():
            for r in rows:
                r[key] = val
        return _coll(rows)

    def test_explicit_parent_basis_and_matching_deducted_share(self):
        ctx = rc.build_research_context(self._two(100e8, 100e8, 120e8, 120e8))
        items = _items(ctx)
        basis = items["financial.profit_basis"]
        assert basis["value"] == "parent"
        assert "n_income_attr_p" in basis["display"]
        assert "归母" in basis["display"]
        assert "非归母" not in basis["display"]
        assert items["financial.same_period.net_profit"]["value"] == [100.0, 120.0]
        assert all(".n_income_attr_p" in p for p in
                   items["financial.same_period.net_profit"]["source_paths"])
        assert items["financial.same_period.deducted_share"]["value"] == pytest.approx(
            round(110e8 / 120e8 * 100, 2))

    def test_explicit_parent_is_preferred_when_net_profit_differs(self):
        """net_profit 与 n_income_attr_p 不同：用显式归母，不猜合并。"""
        ctx = rc.build_research_context(self._two(100e8, 90e8, 130e8, 120e8))
        items = _items(ctx)
        assert items["financial.profit_basis"]["value"] == "parent"
        assert items["financial.same_period.net_profit"]["value"] == [90.0, 120.0]
        assert items["financial.same_period.ocf_ni_ratio"]["value"] == pytest.approx(
            [round(80e8 / 90e8, 3), round(50e8 / 120e8, 3)])
        assert items["financial.same_period.deducted_share"]["value"] == pytest.approx(
            round(110e8 / 120e8 * 100, 2))

    def test_legacy_only_net_profit_is_unspecified_not_nonparent(self):
        ctx = rc.build_research_context(self._two(100e8, None, 120e8, None))
        items = _items(ctx)
        basis = items["financial.profit_basis"]
        assert basis["value"] == "unspecified"
        assert "口径未核" in basis["display"]
        assert "非归母" not in basis["display"]
        assert "净利润（合并）" not in basis["display"]
        # 扣非归母与 legacy 净利不匹配 → 不计算占比
        assert items["financial.same_period.deducted_share"]["kind"] == "unavailable"
        # 覆盖比仍可算，但必须带口径未核/范围差异说明
        assert items["financial.same_period.ocf_ni_ratio"]["kind"] == "derived"
        assert "口径未核" in items["financial.same_period.ocf_ni_ratio"]["label"]
        assert "合并现金流量表" in items["financial.same_period.ocf_ni_ratio"]["note"]

    def test_cross_period_does_not_switch_basis(self):
        """一期有归母字段、一期没有 → 全序列用 net_profit，不中途换分母。"""
        rows = [
            _row("20250630", "20250820", revenue=100e8, net_profit=100e8,
                 n_income_attr_p=90e8, n_cashflow_act=80e8, profit_dedt=95e8),
            _row("20260630", "20260820", revenue=130e8, net_profit=130e8,
                 n_cashflow_act=50e8, profit_dedt=110e8),
        ]
        ctx = rc.build_research_context(_coll(rows))
        items = _items(ctx)
        assert items["financial.profit_basis"]["value"] == "unspecified"
        assert items["financial.same_period.net_profit"]["value"] == [100.0, 130.0]
        assert all(".net_profit" in p for p in
                   items["financial.same_period.net_profit"]["source_paths"])

    def test_parent_zero_denominator_is_unavailable_not_zero_ratio(self):
        ctx = rc.build_research_context(self._two(10e8, 10e8, 0.0, 0.0))
        items = _items(ctx)
        assert items["financial.same_period.ocf_ni_ratio_change"]["kind"] == "unavailable"
        assert items["financial.same_period.deducted_share"]["kind"] == "unavailable"

    def test_ratio_source_paths_include_both_operands(self):
        ctx = rc.build_research_context(self._two(100e8, 100e8, 120e8, 120e8))
        paths = _items(ctx)["financial.same_period.ocf_ni_ratio"]["source_paths"]
        assert any(".n_cashflow_act" in p for p in paths)
        assert any(".n_income_attr_p" in p for p in paths)
        assert len(paths) == 4  # 2 期 × (OCF + 利润)

    def test_agent_facts_old_net_profit_outputs_carry_basis(self):
        coll = self._two(100e8, 90e8, 130e8, 120e8)
        biz = af.build_business(coll)
        latest_np = next(it for it in biz.items if it["label"] == "最新期 净利润")
        assert latest_np["value"] == 120e8
        assert "n_income_attr_p" in latest_np["source"]
        assert "归母" in latest_np["source"]

        fin = af.build_financial(coll)
        labels = {it["label"]: it for it in fin.items}
        assert "n_income_attr_p" in labels["净利润 同报告期同比(%)"]["source"]
        assert "口径未核" not in labels["OCF/净利润 最新期"]["source"]
        assert "n_income_attr_p" in labels["OCF/净利润 最新期"]["source"]

    def test_agent_facts_legacy_does_not_label_consolidated(self):
        coll = self._two(100e8, None, 120e8, None)
        fin = af.build_financial(coll)
        text = "\n".join(it["text"] for it in fin.items)
        assert "非归母" not in text
        assert "净利润（合并）" not in text
        assert "口径未核" in text


# ---------------------------------------------------------------------------
# 宏观序列边界
# ---------------------------------------------------------------------------

def _macro_ctx(indicators: dict, *, failed: list[str] | None = None) -> dict:
    return {"status": "ok", "failed_indicators": failed or [],
            "indicators": indicators}


class TestMacroSeries:
    def test_two_point_series_cannot_claim_trend(self):
        dates, vals = _series_values([4.0, 4.2])
        ctx = rc.build_research_context(_coll(macro=_macro_ctx({
            "dgs10": {"value": 4.2, "as_of": "2026-01-02",
                      "series": [[d, v] for d, v in zip(dates, vals)]},
        })))
        items = _items(ctx)
        assert "macro.dgs10.20" not in items
        assert items["macro.dgs10.window"]["kind"] == "unavailable"
        assert "序列仅 2 点" in items["macro.dgs10.window"]["reason"]

    def test_20_observation_window_uses_n_plus_one_points(self):
        dates, vals = _series_values([4.0 + i * 0.01 for i in range(21)])
        ctx = rc.build_research_context(_coll(macro=_macro_ctx({
            "dgs10": {"value": vals[-1], "as_of": dates[-1],
                      "series": [[d, v] for d, v in zip(dates, vals)]},
        })))
        items = _items(ctx)
        assert "macro.dgs10.20" in items
        assert items["macro.dgs10.20"]["value"] == pytest.approx(0.20)
        assert "macro.dgs10.60" not in items

    def test_missing_as_of_is_flagged_not_current(self):
        ctx = rc.build_research_context(_coll(macro=_macro_ctx({
            "pmi": {"value": 50.1},
        })))
        items = _items(ctx)
        assert "as_of 缺失" in items["macro.latest"]["display"]
        assert "pmi" in items["macro.latest"]["note"]

    def test_future_as_of_is_excluded_and_recorded(self):
        ctx = rc.build_research_context(_coll(macro=_macro_ctx({
            "dgs10": {"value": 4.9, "as_of": "2026-12-01"},
            "pmi": {"value": 50.1, "as_of": "2026-10-01"},
        })))
        items = _items(ctx)
        assert "dgs10" not in items["macro.latest"]["value"]
        assert any("dgs10" in s for s in ctx["coverage"]["macro"]["future_dropped"])
        ctx2 = rc.build_research_context(_coll(macro=_macro_ctx({
            "dgs10": {"value": 4.9, "as_of": "2026-12-01"},
        })))
        assert _items(ctx2)["macro.latest"]["kind"] == "unavailable"

    def test_series_points_after_cutoff_are_dropped(self):
        dates = ["2026-10-28", "2026-10-29", "2026-10-30"]
        ctx = rc.build_research_context(_coll(macro=_macro_ctx({
            "dgs10": {"value": 4.3, "as_of": "2026-10-29",
                      "series": [[d, 4.0 + i * 0.1] for i, d in enumerate(dates)]},
        })))
        # 截止后只去掉 1 点 → 剩 2 点，仍不足 21 点窗口。
        assert _items(ctx)["macro.dgs10.window"]["kind"] == "unavailable"


# ---------------------------------------------------------------------------
# 代理 CLI / 角色过滤 / 来源契约
# ---------------------------------------------------------------------------

class TestAgentFactsIntegration:
    def test_cli_accepts_store_wrapper_and_reports_cutoff(self, tmp_path, capsys):
        p = tmp_path / "coll.json"
        p.write_text(json.dumps({"raw_json": _coll()}, ensure_ascii=False), encoding="utf-8")
        assert af.main([str(p), "--for", "financial", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["role"] == "financial"
        assert payload["research_context"]["cutoff"] == "20261029"
        assert payload["facts"]

    def test_role_filter_includes_context_and_questions(self):
        facts, ctx = af.build_role("financial", _coll())
        labels = {it["label"]: it for it in facts.items}
        assert "研究截止与未来披露过滤" in labels
        assert any("覆盖比变化" in label for label in labels)
        assert any("口径" in q["question"] or "现金流" in q["question"]
                   for q in rc.questions_for_role(ctx, "financial"))

    def test_all_context_items_have_source_or_reason(self):
        ctx = rc.build_research_context(_coll(macro=_macro_ctx({
            "pmi": {"value": 50.0},
        })))
        for it in ctx["items"]:
            if it["kind"] == "unavailable":
                assert it["reason"]
                assert it["formula"] is None and it["field"] is None
            else:
                assert bool(it["formula"]) != bool(it["field"])
                assert it["source_paths"] or it["source_path"] or it["formula"] or it["field"]

    def test_direct_source_path_points_to_collection_scalar(self):
        ctx = rc.build_research_context(_coll())
        item = _items(ctx)["financial.annual.grossprofit_margin"]
        assert item["source_path"] is None  # 序列走 source_paths
        assert item["source_paths"]
        for path in item["source_paths"]:
            assert path.startswith("dimension_by_name.financials.data.")
            parts = path.split(".")
            idx = int(parts[3])
            assert isinstance(_coll()["dimensions"][0]["data"][idx], dict)

    def test_empty_collection_does_not_crash(self):
        facts, ctx = af.build_role("risk", {"dimensions": [], "events": []})
        assert facts.items
        assert ctx["items"]
        assert any(it["kind"] == "unavailable" for it in ctx["items"])
