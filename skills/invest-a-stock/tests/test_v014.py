"""v0.1.4 测试：模块 4/5/7 模板升级、5c 分歧逻辑、collector 边界。"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from test_v013_phase3 import _collection_phase3


class TestBullBearDivergence:
    """REV-03 消费链（2026-10-07 主线收尾）：5c 估值分歧文本只列
    位置/同比事实 + 待验证读法，不作「偏悲观/修复空间/估值透支/尚未完全定价」
    的二值裁决（最小反例覆盖低/高/中三分支）。"""

    _VERDICTS = ("定价偏悲观", "修复空间", "估值透支", "尚未完全定价", "均值回归风险上升")

    def test_high_pe_no_exhaustion_verdict(self):
        from lib.render import _bull_bear_valuation_divergence_text

        text = _bull_bear_valuation_divergence_text(92.0, "偏高", 15.0)
        assert "92.0%" in text and "偏高" in text and "+15.0%" in text  # 事实保留
        assert "市场含义待验证" in text and "仅凭这两个读数尚未验证该解释" in text
        assert "不在快照内" not in text  # 不得由两个输入断言全快照缺哪些数据
        assert all(v not in text for v in self._VERDICTS)

    def test_low_pe_no_pessimism_verdict(self):
        from lib.render import _bull_bear_valuation_divergence_text

        text = _bull_bear_valuation_divergence_text(12.0, "偏低", 8.0)
        assert "12.0%" in text and "偏低" in text and "+8.0%" in text
        assert "市场含义待验证" in text
        assert all(v not in text for v in self._VERDICTS)

    def test_mid_pe_no_pricing_verdict(self):
        from lib.render import _bull_bear_valuation_divergence_text

        text = _bull_bear_valuation_divergence_text(45.0, None, 3.0)
        assert "45.0%" in text and "中间带" in text and "+3.0%" in text
        assert all(v not in text for v in self._VERDICTS)

    def test_section_5c_high_pe_no_verdict_claims(self):
        from lib.render import _section_bull_bear, _v3_build_risk_report

        c = _collection_phase3()
        # 人为抬高 PE 分位：构造高 PE 序列
        for dim in c["dimensions"]:
            if dim["dimension"] == "valuation":
                dim["data"] = [
                    {"trade_date": f"20240{i:02d}01", "pe_ttm": 20.0, "pb": 2.0}
                    for i in range(1, 40)
                ] + [{"trade_date": "20240601", "pe_ttm": 80.0, "pb": 5.0}]
        dims = {d["dimension"]: d for d in c["dimensions"]}
        ms = c["market_structure"]
        c["industry_peers"]["target"]["revenue_yoy"] = 12.0
        val_cache: dict = {}
        risk = _v3_build_risk_report(c, dims, ms, val_cache=val_cache)
        mod5 = _section_bull_bear(c, "600176", dims, ms, risk, val_cache=val_cache)
        assert "5c." in mod5
        assert "估值低估" not in mod5
        line = next(ln for ln in mod5.splitlines() if "事实并列：PE 历史区间位置" in ln)
        assert "市场含义待验证" in line
        assert all(v not in line for v in self._VERDICTS)


class TestFundamentalsP0:
    def test_core_judgment_and_panorama(self):
        from lib.render import _section_fundamentals_layered

        c = _collection_phase3()
        dims = {d["dimension"]: d for d in c["dimensions"]}
        text = _section_fundamentals_layered(dims, c, "600176")
        assert "核心判断摘要" in text
        assert "[结论]" in text
        assert "[事实]" in text
        assert "[分析]" in text
        assert "业绩全景（近8期）" in text
        assert "| EPS |" in text
        assert "12题回答状态" in text

    def test_ocf_status_does_not_walk_back_across_periods(self):
        """W1-2：最新期缺 OCF 时不得回退到更早一期拼跨期比值。

        旧实现 `_coalesce_fin_field(fin_list, ...)` 会在最新行缺 OCF 时取更早
        一期的 OCF，与最新期利润组成不存在于任何报告期的覆盖比。修复后最新
        行缺 OCF → 该块标数据不足；同报告期口径由各自行提供。
        """
        from lib.render import _section_fundamentals_layered

        c = _collection_phase3()
        for dim in c["dimensions"]:
            if dim["dimension"] == "financials":
                rows = dim["data"]
                rows[-1] = dict(rows[-1])
                rows[-1]["ocf"] = None
                rows[-1]["n_cashflow_act"] = None
        dims = {d["dimension"]: d for d in c["dimensions"]}
        text = _section_fundamentals_layered(dims, c, "600176")
        assert "OCF/净利=" not in text
        assert "数据不足" in text or "现金流覆盖比不可得" in text


class TestCoreTension:
    """v0.3.1 A4：核心分歧变量就地进 `## 0.`，不再单出一段「核心矛盾小结」。

    原实现是一段无 `##` 宿主的结论复述（挂在 DCF 之后），与 §0/§1/§3 讲同一件事；
    去重后三个变量由 `_core_variables` 产出、在 `## 0.` 节内一次说完。
    """

    def test_core_variables_live_in_section_zero(self):
        from lib.render import render_report_v3

        c = _collection_phase3()
        report = render_report_v3(c, "600176")
        assert "**核心变量：**" in report
        assert "核心矛盾小结" not in report, "去重后不得再出结论复述段"
        sec0 = report.split("## 0.")[1].split("\n## ")[0]
        assert "**核心变量：**" in sec0, "核心变量须落在 `## 0.` 节内"

    def test_core_variables_helper_requires_two(self):
        from lib.render import _core_variables

        c = _collection_phase3()
        dims = {d["dimension"]: d for d in c["dimensions"]}
        variables = _core_variables(dims, c)
        assert len(variables) >= 2, "phase3 夹具应有 ≥2 个分歧变量"
        # 无市场结构数据时仍须能产出（相对行业超额变量缺席，不抛异常）
        assert isinstance(_core_variables(dims, {}), list)

    def test_implied_growth_reuses_render_cache(self, monkeypatch):
        from lib import render_risk

        c = _collection_phase3()
        dims = {d["dimension"]: d for d in c["dimensions"]}
        calls = 0
        original = render_risk.sort_kline_asc

        def counted(rows):
            nonlocal calls
            calls += 1
            return original(rows)

        monkeypatch.setattr(render_risk, "sort_kline_asc", counted)
        cache = {}
        first = render_risk._v3_bull_bear_implied_growth(
            dims, c["market_structure"], val_cache=cache,
        )
        assert calls > 0
        before = calls
        second = render_risk._v3_bull_bear_implied_growth(
            dims, c["market_structure"], val_cache=cache,
        )
        assert second == first
        assert calls == before


class TestRiskModule7:
    def test_known_unknowns_slots(self):
        from lib.render import _section_risk_uncertainty, _v3_build_risk_report

        c = _collection_phase3()
        dims = {d["dimension"]: d for d in c["dimensions"]}
        ms = c["market_structure"]
        risk = _v3_build_risk_report(c, dims, ms)
        mod7 = _section_risk_uncertainty(c, "600176", dims, ms, risk)
        assert "订单可见度" in mod7
        assert "技术路线时间表" in mod7
        assert "政策/贸易变量" in mod7
        assert "报表风险（Financial Statement）" in mod7


class TestCollectorEdgeCases:
    def test_inverted_price_range_swapped(self):
        from lib.collector import _aggregate_sellside_price_range

        result = _aggregate_sellside_price_range([(55.0, 45.0)])
        assert result is not None
        assert result["min"] <= result["max"]
        assert result["min"] == 45.0
        assert result["max"] == 55.0

    def test_forecast_summary_without_pct(self):
        from lib.collector import _summarize_research

        fc = [{"end_date": "20261231", "type": "预增"}]
        summary = _summarize_research(None, fc, None)
        assert "None" not in summary["summary_text"]


class TestRenderEdgeCases:
    def test_coalesce_fin_field_preserves_zero(self):
        from lib.render import _coalesce_fin_field

        rows = [
            {"end_date": "20231231", "grossprofit_margin": 0.0, "gross_margin": 5.0},
        ]
        assert _coalesce_fin_field(rows, "grossprofit_margin", "gross_margin") == 0.0

    def test_get_safe_numpy_float(self):
        import numpy as np
        from lib.render import _fmt_num, _get_safe

        rows = [{"end_date": "20231231", "roe": np.float64(42.5)}]
        roe = _get_safe(rows, "roe")
        assert _fmt_num(roe) == "42.50"
        assert f"{roe:.2f}" == "42.50"

    def test_cash_flow_negative_np_positive_ocf(self):
        from lib.render import _conclude_cash_flow_quality

        text = _conclude_cash_flow_quality(None, None, None, 3.0, np_v=-5.0)
        assert "覆盖比不适用" in text
        assert "严重背离" not in text

    def test_cash_flow_negative_cf_ratio(self):
        from lib.render import _conclude_cash_flow_quality

        text = _conclude_cash_flow_quality(-0.6, None, None, 3.0, np_v=5.0)
        assert "不适用" in text
        assert "严重背离" not in text

    def test_evidence_strength_empty_vs_weak(self):
        from lib.render import _evidence_strength_label

        assert _evidence_strength_label([]) == "数据不足"
        assert _evidence_strength_label([False, False]) == "❓ 弱"
        assert _evidence_strength_label([True, True]) == "✅ 强"


class TestNetMarginZeroPreserved:
    """缺陷2: 净利率 0.0（合法值）不得被 `or` 链降级到备用 key 或 None。"""

    def test_net_margin_zero_rendered_as_zero(self):
        from lib.render import _section_fundamentals_layered

        c = _collection_phase3()
        for dim in c["dimensions"]:
            if dim["dimension"] == "financials":
                rows = dim["data"]
                rows[-1] = dict(rows[-1])  # 不污染 fixture
                # netprofit_margin=0.0 合法（净利率 0%）；np_margin=0.05 是诱饵——
                # 修复前 `or` 会把 0.0 判为缺失回退到 np_margin → 跨 key 混值
                rows[-1]["netprofit_margin"] = 0.0
                rows[-1]["np_margin"] = 0.05
                rows[-1]["asset_turnover"] = 0.8
                rows[-1]["equity_multiplier"] = 2.0
        dims = {d["dimension"]: d for d in c["dimensions"]}
        text = _section_fundamentals_layered(dims, c, "600176")
        assert "- **净利润率：** 0.00%（" in text  # 净利率 0% 被如实渲染
        assert "- **净利润率：** 0.05%（" not in text  # 未回退到 np_margin 诱饵值
        assert "净利润率" in text  # 非"数据不足/未知"
