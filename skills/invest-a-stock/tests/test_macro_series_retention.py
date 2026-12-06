"""W2：已请求的 FRED 序列保留到同代宏观输入（不新增联网/源）。

D13：patch 打在 lib.macro 定义模块；mock 值带独特标记，patch 失效时断言失败。
"""
from __future__ import annotations

import datetime as dt

import pytest

from lib import env, macro


@pytest.fixture(autouse=True)
def _macro_cache_tmp(tmp_path, monkeypatch):
    from cache import DataCache
    monkeypatch.setattr(macro, "_macro_cache", DataCache(cache_dir=tmp_path / "cache"))


def _points(n: int, base: float = 4.0) -> list[tuple[str, float]]:
    start = dt.date(2026, 1, 1)
    return [((start + dt.timedelta(days=i)).isoformat(), base + i * 0.01)
            for i in range(n)]


def _patch(monkeypatch):
    monkeypatch.setattr(env, "get_config", lambda: {"FRED_API_KEY": "a" * 32})
    monkeypatch.setattr(env, "is_fred_available", lambda cfg: True)
    monkeypatch.setattr(env, "is_akshare_available", lambda: False)
    monkeypatch.setattr(macro, "_fetch_sox_via_yahoo", lambda: 12345.0)
    monkeypatch.setattr(macro, "_fetch_acm_term_premia_cached",
                        lambda: (0.55, "2026-10-27"))

    def fake_cached(series_id, config, lookback_days, ttl_seconds):
        n = 100
        pts = _points(n)
        return pts[-1][1], pts

    def fake_direct(series_id, config, lookback_days=90):
        pts = _points(40, base=18.0)
        return pts[-1][1], pts

    monkeypatch.setattr(macro, "_fetch_fred_series_cached", fake_cached)
    monkeypatch.setattr(macro, "_fetch_fred_series", fake_direct)


class TestSeriesRetention:
    def test_daily_series_kept_to_90_points(self, monkeypatch):
        _patch(monkeypatch)
        ctx = macro.collect_macro_context("999999")
        ind = ctx["indicators"]["dgs10"]
        assert ind["series_frequency"] == "daily"
        assert len(ind["series"]) == macro._SERIES_KEEP_DAILY == 90
        assert ind["series"][0][0] == "2026-01-11"   # 100 点保留末 90
        assert ind["series"][-1][1] == pytest.approx(4.99)
        assert isinstance(ind["series"][0], list)

    def test_vix_series_kept_and_as_of_filled(self, monkeypatch):
        _patch(monkeypatch)
        ctx = macro.collect_macro_context("999999")
        vix = ctx["indicators"]["vix"]
        assert len(vix["series"]) == 40
        assert vix["as_of"] == "2026-02-09"
        assert vix["series"][-1][1] == pytest.approx(18.39)

    def test_monthly_series_kept_to_36_points(self, monkeypatch):
        _patch(monkeypatch)
        ctx = macro.collect_macro_context("999999")
        sov = ctx["indicators"]["sovereign_gb10y"]
        assert sov["series_frequency"] == "monthly"
        assert len(sov["series"]) == 36

    def test_series_payload_does_not_mutate_input(self):
        src = [("2026-01-01", 1.0), ("2026-01-02", 2.0)]
        before = list(src)
        out = macro._series_payload(src, 2)
        assert src == before
        assert out == [["2026-01-01", 1.0], ["2026-01-02", 2.0]]

    def test_series_payload_skips_invalid_values_but_keeps_zero(self):
        out = macro._series_payload(
            [("2026-01-01", 0.0), ("2026-01-02", None), ("2026-01-03", float("nan"))], 10)
        assert out == [["2026-01-01", 0.0]]
