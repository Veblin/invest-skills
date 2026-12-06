"""W1/W2 交界：财务报告期截止、修订选择与派生视图的唯一实现。

覆盖：
- UTC 23:xx → Asia/Shanghai 次日（不能按 UTC 日期截断）；
- 截止前同 end_date 选最新 ann_date；同 ann_date 选字段最全（零值算已填）；
- 未来公告期排除并留痕；无 ann_date 可见但标未核；截止不可判定不过滤；
- 保留下标；disclosed_view 标记未来/未选中修订；verify_facts 拒绝两类行；
- 封存 collection 不被改写。
"""

from __future__ import annotations

import copy

import pytest

from lib import financial_periods as fp


def _coll(rows, *, fetched_at: str | None = "2026-10-29T13:00:00+00:00"):
    coll = {"dimensions": [{"dimension": "financials", "data": rows}]}
    if fetched_at is not None:
        coll["fetched_at"] = fetched_at
    return coll


def test_utc_late_evening_uses_shanghai_next_day():
    # UTC 2026-10-29 23:30 = 上海 2026-10-30 07:30
    coll = _coll([
        {"end_date": "20260930", "ann_date": "20261030", "revenue": 1},
        {"end_date": "20260930", "ann_date": "20261031", "revenue": 2},
    ], fetched_at="2026-10-29T23:30:00+00:00")
    assert fp.cutoff_date(coll) == "20261030"
    sel = fp.select_financial_rows(coll)
    assert [row["ann_date"] for _idx, row in sel["rows"]] == ["20261030"]
    assert any(s["ann_date"] == "20261031" for s in sel["skipped"])


def test_revision_selection_before_and_after_cutoff():
    rows = [
        {"end_date": "20260630", "ann_date": "20260822", "revenue": 100},
        {"end_date": "20260630", "ann_date": "20260825", "revenue": 200},
    ]
    before = fp.select_financial_rows(_coll(rows, fetched_at="2026-08-23T00:00:00+08:00"))
    assert [row["revenue"] for _idx, row in before["rows"]] == [100]
    # 截止前只有一个可见版本 → 无修订组；较晚公告被排除
    assert before["revisions"] == []
    assert any(s["ann_date"] == "20260825" for s in before["skipped"])

    after = fp.select_financial_rows(_coll(rows, fetched_at="2026-08-26T00:00:00+08:00"))
    assert [row["revenue"] for _idx, row in after["rows"]] == [200]
    assert after["revisions"][0]["selected_ann"] == "20260825"
    assert after["revisions"][0]["unselected_idxs"] == [0]


def test_same_ann_picks_most_complete_and_zero_counts_as_filled():
    rows = [
        {"end_date": "20260630", "ann_date": "20260822", "revenue": 0},
        {"end_date": "20260630", "ann_date": "20260822", "revenue": 0,
         "n_income_attr_p": 0},
    ]
    sel = fp.select_financial_rows(_coll(rows))
    assert len(sel["rows"]) == 1
    idx, row = sel["rows"][0]
    assert idx == 1  # 第二个字段更全（零值算已填）
    assert row.get("n_income_attr_p") == 0


def test_missing_ann_is_visible_but_flagged():
    sel = fp.select_financial_rows(_coll([
        {"end_date": "20260630", "revenue": 100},
    ]))
    assert len(sel["rows"]) == 1
    assert sel["missing_ann"] == ["20260630"]


def test_unknown_cutoff_does_not_filter_but_flags():
    sel = fp.select_financial_rows(_coll([
        {"end_date": "20991231", "ann_date": "21000101", "revenue": 1},
    ], fetched_at=None))
    assert sel["cutoff_known"] is False
    assert len(sel["rows"]) == 1
    assert not sel["skipped"]


def test_indices_are_preserved():
    rows = [
        {"end_date": "20250630", "ann_date": "20250820", "revenue": 1},
        {"end_date": "20260630", "ann_date": "20260820", "revenue": 2},
    ]
    sel = fp.select_financial_rows(_coll(rows))
    assert [idx for idx, _row in sel["rows"]] == [0, 1]


def test_disclosed_view_marks_future_and_superseded_without_mutation():
    from lib.report_snapshot import disclosed_view, verify_facts

    rows = [
        {"end_date": "20260630", "ann_date": "20260822", "revenue": 100},
        {"end_date": "20260630", "ann_date": "20260825", "revenue": 200},
        {"end_date": "20260930", "ann_date": "20261030", "revenue": 300},
    ]
    coll = _coll(rows)
    original = copy.deepcopy(coll)
    view = disclosed_view(coll)
    assert coll == original, "封存 collection 被改写"
    view_rows = view["dimensions"][0]["data"]
    assert view_rows[0].get("_unselected") is True
    assert view_rows[1].get("revenue") == 200
    assert view_rows[2].get("_undisclosed") is True

    def _fact(idx, field="revenue", value=1):
        return [{
            "module": "financials", "title": "t", "facts_md": "事实",
            "analysis_md": "分析", "evidence_tag": "B", "position": "financials",
            "facts": [{"id": "F1", "value": value,
                       "source_path": f"dimension_by_name.financials.data.{idx}.{field}"}],
        }]

    assert any("尚未公告" in e for e in verify_facts(_fact(2, value=300), view))
    assert any("修订" in e for e in verify_facts(_fact(0, value=100), view))
    assert verify_facts(_fact(1, value=200), view) == []


# ---------------------------------------------------------------------------
# R8：可见派生视图幂等；内部 marker 不参与完整度竞争
# ---------------------------------------------------------------------------

def _r8_collection(rows):
    return {"fetched_at": "2026-10-29T23:00:00+08:00",
            "dimensions": [{"dimension": "financials", "data": rows}]}


def test_marker_rows_do_not_compete_on_completeness():
    # 同公告稀疏行：row1 业务字段更全（revenue+NP）→ 选 row1，row0 标记
    coll = _r8_collection([
        {"end_date": "20260630", "ann_date": "20260801", "revenue": 100},
        {"end_date": "20260630", "ann_date": "20260801",
         "revenue": 200, "n_income_attr_p": 10},
    ])
    first = fp.select_financial_rows(coll)
    assert [(idx, row.get("revenue")) for idx, row in first["rows"]] == [(1, 200)]

    from lib.report_snapshot import disclosed_view

    view1 = disclosed_view(coll)
    view2 = disclosed_view(view1)
    view3 = disclosed_view(view2)
    assert view1 == view2 == view3, "派生视图非幂等"
    assert view1["dimensions"][0]["data"][0].get("_unselected") is True
    assert view1["dimensions"][0]["data"][1].get("revenue") == 200
    # marker 的 4 个键（含 _unselected/_reason）不得让它重新选中
    second = fp.select_financial_rows(view1)
    assert [(idx, row.get("revenue")) for idx, row in second["rows"]] == [(1, 200)]
    # 原始封存体不变
    assert "_unselected" not in coll["dimensions"][0]["data"][1]


def test_equal_completeness_tie_is_stable_and_idempotent():
    coll = _r8_collection([
        {"end_date": "20260630", "ann_date": "20260801",
         "n_income_attr_p": 100, "revenue": 100},
        {"end_date": "20260630", "ann_date": "20260801",
         "n_income_attr_p": 100, "revenue": 200},
    ])
    from lib.report_snapshot import disclosed_view

    first = fp.select_financial_rows(coll)
    assert [idx for idx, _row in first["rows"]] == [0]
    view1, view2 = disclosed_view(coll), disclosed_view(disclosed_view(coll))
    assert view1 == view2
    assert view1["dimensions"][0]["data"][1].get("_unselected") is True


def test_legal_zero_counts_as_filled_and_marker_ignored():
    coll = _r8_collection([
        {"end_date": "20260630", "ann_date": "20260801", "revenue": 0},
        {"end_date": "20260630", "ann_date": "20260801",
         "revenue": 0, "n_income_attr_p": 0},
    ])
    sel = fp.select_financial_rows(coll)
    assert [idx for idx, _row in sel["rows"]] == [1]
    from lib.report_snapshot import disclosed_view

    view = disclosed_view(coll)
    assert fp.select_financial_rows(view)["rows"][0][0] == 1
    assert view["dimensions"][0]["data"][1].get("n_income_attr_p") == 0
