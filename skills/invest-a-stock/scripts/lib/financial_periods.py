"""财务报告期披露截止与修订选择的**唯一内部实现**（v0.3.3 W1/W2 交界）。

纯标准库；供 `research_context.select_financial_rows`、`report_semantics`、
`report_snapshot.disclosed_view` 与渲染/卡片消费共用，避免三套规则漂移：

- 截止 = `fetched_at`（缺失 → `collection_completed_at` → `collection_started_at`）
  按 **Asia/Shanghai** 取日期。UTC 23:xx 会跨到上海次日，不能直接用 UTC 日期。
- `end_date` 或 `ann_date` 晚于截止 → 排除并留痕；
- 同一 `end_date` 多行：只在截止前版本中选 `ann_date` 最新者；同 `ann_date`
  选字段最全者（**零值算已填**，不是缺失）；
- 无 `ann_date` 的可见行保留但进 `missing_ann`（标「公告时点未核」，不是已核）；
- 截止不可判定 → 不过滤，`cutoff_known=false`，调用方须显式留「无法验证未来
  披露」状态，不得当作已知最新期。
- 返回的 `rows` 保留**原始下标**，供事实 source_path 与派生视图对齐；封存
  collection 不被改写。
"""

from __future__ import annotations

import datetime as _dt
from collections import defaultdict
from typing import Any
from zoneinfo import ZoneInfo

_CUTOFF_KEYS = ("fetched_at", "collection_completed_at", "collection_started_at")
_DATE_KEYS = ("end_date", "trade_date", "date", "ann_date")


def date_key(row: dict) -> str:
    for key in _DATE_KEYS:
        value = row.get(key)
        if value:
            return str(value)
    return ""


def to_ymd(raw: Any) -> str | None:
    """任意日期/ISO/YYYYMMDD → YYYYMMDD；带时区按 Asia/Shanghai 转日。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(ZoneInfo("Asia/Shanghai"))
        return dt.strftime("%Y%m%d")
    except ValueError:
        pass
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) == 8:
        try:
            _dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
            return digits
        except ValueError:
            return None
    return None


def cutoff_date(collection: dict) -> str | None:
    """生成研究截止（上海日历）；不可判定 → None。"""
    if not isinstance(collection, dict):
        return None
    for key in _CUTOFF_KEYS:
        got = to_ymd(collection.get(key))
        if got:
            return got
    return None


def _filled(value: Any) -> bool:
    """零值/False 是已填值；只有 None/空串/NaN 视为缺失（D1）。"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    try:
        return value == value  # NaN -> False
    except Exception:
        return True


def _is_internal_marker(row: dict) -> bool:
    """派生视图的内部状态行（_undisclosed/_unselected），不是业务数据行。"""
    return bool(row.get("_undisclosed") or row.get("_unselected"))


def _business_completeness(row: dict) -> int:
    """只数业务字段：内部 `_` 状态与日期键不增加完整度。"""
    return sum(
        1 for key, value in row.items()
        if not str(key).startswith("_")
        and key not in ("end_date", "ann_date")
        and _filled(value)
    )


def _indexed_rows(collection: dict, name: str) -> list[tuple[int, dict]]:
    for dim in collection.get("dimensions") or []:
        if isinstance(dim, dict) and dim.get("dimension") == name:
            data = dim.get("data")
            if not isinstance(data, list):
                return []
            rows = [(i, row) for i, row in enumerate(data) if isinstance(row, dict)]
            rows.sort(key=lambda item: date_key(item[1]))
            return rows
    return []


def select_financial_rows(collection: dict) -> dict:
    """按研究截止返回可见财务行（同一 end_date 只留截止前最新版本）。

    Returns:
        ``{"rows": [(idx, row)], "skipped": [{idx,period,ann_date,reason}],
        "revisions": [{period,n,ann_dates,selected_ann,selected_idx,
        unselected_idxs}], "missing_ann": [...], "cutoff": "YYYYMMDD"|None,
        "cutoff_known": bool, "raw_count": int}``
    """
    if not isinstance(collection, dict):
        collection = {}
    raw = _indexed_rows(collection, "financials")
    cutoff = cutoff_date(collection)
    visible: list[tuple[int, dict, str, str | None]] = []
    skipped: list[dict] = []
    for idx, row in raw:
        # 可见派生视图的标记行不得重新参与竞争（幂等关键）。忽略即可，
        # 不写进 skipped——它们是内部状态，不是业务缺口。
        if _is_internal_marker(row):
            continue
        end = to_ymd(row.get("end_date"))
        ann = to_ymd(row.get("ann_date"))
        if not end:
            skipped.append({
                "idx": idx, "period": str(row.get("end_date") or ""),
                "ann_date": str(row.get("ann_date") or ""),
                "reason": "end_date 不可识别",
            })
            continue
        if cutoff:
            if end > cutoff:
                skipped.append({
                    "idx": idx, "period": end, "ann_date": ann or "",
                    "reason": f"报告期末晚于研究截止 {cutoff}",
                })
                continue
            if ann and ann > cutoff:
                skipped.append({
                    "idx": idx, "period": end, "ann_date": ann,
                    "reason": f"公告日晚于研究截止 {cutoff}",
                })
                continue
        visible.append((idx, row, end, ann))

    missing_ann = [end for _idx, _row, end, ann in visible if not ann]
    by_end: dict[str, list[tuple[int, dict, str, str | None]]] = defaultdict(list)
    for item in visible:
        by_end[item[2]].append(item)
    selected: list[tuple[int, dict, str, str | None]] = []
    revisions: list[dict] = []
    for end, group in sorted(by_end.items()):
        def _key(item):
            _idx, row, _end, ann = item
            return (1 if ann else 0, ann or "", _business_completeness(row))

        pick = max(group, key=_key)
        if len(group) > 1:
            revisions.append({
                "period": end, "n": len(group),
                "ann_dates": sorted({a or "缺失" for _, _, _, a in group}),
                "selected_ann": pick[3] or "缺失",
                "selected_idx": pick[0],
                "unselected_idxs": [idx for idx, _row, _end, _ann in group
                                    if idx != pick[0]],
            })
        selected.append(pick)
    selected.sort(key=lambda item: item[2])
    return {
        "rows": [(idx, row) for idx, row, _end, _ann in selected],
        "skipped": skipped,
        "revisions": revisions,
        "missing_ann": missing_ann,
        "cutoff": cutoff,
        "cutoff_known": bool(cutoff),
        "raw_count": len(raw),
    }
