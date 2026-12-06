#!/usr/bin/env python3
"""
investment-learning CLI。

用法:
  uv run python skills/invest-a-stock/scripts/invest.py collect 600176              # 采集数据
  uv run python skills/invest-a-stock/scripts/invest.py report 600176               # Markdown 报告（默认 stdout）
  uv run python skills/invest-a-stock/scripts/invest.py report 600176 --outdir ./out # Markdown 写入目录
  uv run python skills/invest-a-stock/scripts/invest.py report 600176 --emit=html    # HTML 报告（v0.1.2 旧版，须显式指定）
  uv run python skills/invest-a-stock/scripts/invest.py report 600176 --emit=json   # JSON 报告（stdout）
  uv run python skills/invest-a-stock/scripts/invest.py compare 600176 000858        # 对比
  uv run python skills/invest-a-stock/scripts/invest.py diagnose                     # 检查数据源
  uv run python skills/invest-a-stock/scripts/invest.py store list                   # 查看存储
  uv run python skills/invest-a-stock/scripts/invest.py collect 600176               # 采集（默认自动入库；--no-store 关闭）
  uv run python skills/invest-a-stock/scripts/invest.py watchlist 000001,600519 --outdir ./out  # 批量标的摘要
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

# 确保从本项目的 lib/ 导入，排除旧归档路径
_SCRIPT_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(_SCRIPT_DIR))
# A03（v0.3.2）：市场微观结构 canonical 在共享层 skills/lib（公共 provider）。
# 经 stock lib 的路径 shim 显式引导（不再注入 journal 私有目录）；ETFs 数据
# 走 invest_path.load_invest_a_etf_module() 公共 loader（见 cmd_etf_flow）。
from lib._invest_path import ensure_skills_lib_on_path

ensure_skills_lib_on_path()

# 查找项目根目录（向上遍历直到找到 pyproject.toml）
_project_root = _SCRIPT_DIR
while _project_root != _project_root.parent:
    if (_project_root / "pyproject.toml").exists():
        break
    _project_root = _project_root.parent

from lib import collector, env, render
from lib import report_snapshot
from lib.collector import _DEFAULT_DIMS
from lib.json_util import atomic_write_text
from lib.proxy import warn_if_proxy_detected

from invest_path import load_invest_a_etf_module  # noqa: E402 — skills/lib 公共 loader

_CLI_DEFAULT_DIMS = ",".join(_DEFAULT_DIMS)
_TRACE_RUN_ID: str | None = None
_TRACE_FAILED = False  # 首次写入失败后停用本次 run 的 trace（避免逐次报错）


def _trace_run_id() -> str:
    """进程内稳定的 run id；首次使用时才解析（import 后设置环境变量同样生效）。"""
    global _TRACE_RUN_ID
    if _TRACE_RUN_ID is None:
        _TRACE_RUN_ID = os.environ.get("INVEST_RUN_ID") or uuid.uuid4().hex
    return _TRACE_RUN_ID


def _trace(stage: str, event: str, **fields: object) -> None:
    """Opt-in JSONL timing without tokens or report text.

    可观测性不得让业务挂掉：trace 路径不可写时只降级（一次性提示后停用），
    绝不把异常抛进命令主流程（实测未防护时 `INVEST_TRACE_FILE=/nonexistent-dir/x`
    会让命令完全没跑、rc=1）。
    """
    global _TRACE_FAILED
    path = os.environ.get("INVEST_TRACE_FILE")
    if not path or _TRACE_FAILED:
        return
    row = {"run_id": _trace_run_id(), "stage": stage, "event": event,
           "wall_time": datetime.now().astimezone().isoformat(),
           "monotonic_ns": time.monotonic_ns(), **fields}
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        _TRACE_FAILED = True
        print(f"⚠️ trace 写入失败（本次 run 后续不再记录 trace）：{exc}", file=sys.stderr)

try:
    from lib import store as store_mod
    _HAS_STORE = True
except ImportError as e:
    store_mod = None
    _HAS_STORE = False
    import logging
    logging.getLogger(__name__).warning("store 模块导入失败（功能降级）: %s", e)

try:
    from lib import planner as planner_mod
    _HAS_PLANNER = True
except ImportError:
    planner_mod = None
    _HAS_PLANNER = False

try:
    from lib import evidence as evidence_mod
    _HAS_EVIDENCE = True
except ImportError:
    evidence_mod = None
    _HAS_EVIDENCE = False

try:
    from lib import lint as lint_mod
    _HAS_LINT = True
except ImportError:
    lint_mod = None
    _HAS_LINT = False


def _plan_sort_key(module: dict) -> int:
    """计划模块 priority；null/非法值视为最低优先级。"""
    p = module.get("priority")
    if isinstance(p, bool):
        return 99
    if isinstance(p, int):
        return p
    if isinstance(p, float) and p == int(p):
        return int(p)
    return 99


def _collection_dimensions(cached: dict) -> list[dict]:
    dims = cached.get("dimensions")
    return dims if isinstance(dims, list) else []


def _dims_from_args(args: argparse.Namespace) -> list[str]:
    """从 --plan 文件或 --dims 解析维度列表。"""
    plan_path = getattr(args, "plan", "") or ""
    if plan_path:
        try:
            with open(plan_path, "r", encoding="utf-8") as f:
                pdata = json.load(f)
            if pdata.get("symbol") != getattr(args, "symbol", None):
                raise ValueError("计划标的与命令标的不一致")
            if pdata.get("plan_hash") and pdata["plan_hash"] != report_snapshot.plan_digest(pdata):
                raise ValueError("计划文件内容与 plan_hash 不一致")
            modules = pdata.get("modules", [])
            if modules:
                return [
                    m["module_id"]
                    for m in sorted(modules, key=_plan_sort_key)
                ]
            raise ValueError("modules 为空")
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"无法读取计划文件 {plan_path}: {exc}") from exc
    return [d.strip() for d in args.dims.split(",") if d.strip()]


def _collect_kwargs(args: argparse.Namespace) -> dict:
    deep = getattr(args, "deep", False)
    with_macro = getattr(args, "with_macro", False)
    return {
        "deep": deep,
        "with_macro": with_macro,
        "with_chain": with_macro or deep,
        "with_news_pack": getattr(args, "with_news_pack", False),
        # E1 F1：冷缓存门控绕过（--force-sector-sync 首跑预热板块成分股缓存）
        "force_sector_sync": getattr(args, "force_sector_sync", False),
    }


def _try_resume_collection(symbol: str) -> dict | None:
    """--resume 时从 store 加载最近一次采集结果。"""
    if not _HAS_STORE:
        return None
    progress = store_mod.get_pipeline_progress(symbol)
    if not progress.get("collect"):
        return None
    rows = store_mod.list_collections(limit=1, symbol=symbol, kind="collect")
    if not rows:
        return None
    rec = store_mod.get_collection(rows[0]["id"])
    if rec and rec.get("raw_json"):
        return rec["raw_json"]
    return None


def _apply_deep_dims(dims: list[str], deep: bool) -> list[str]:
    out = list(dims)
    if deep:
        if "kline" not in out:
            out.append("kline")
        if "industry" not in out:
            out.append("industry")
        # Add research dim for Template C (architecture decision #4)
        if "research" not in out:
            out.append("research")
    return out


def _collection_dims_from_args(args: argparse.Namespace) -> list[str]:
    """Resolve the dimensions collected for these CLI flags."""
    dims = _apply_deep_dims(_dims_from_args(args), getattr(args, "deep", False))
    if getattr(args, "with_macro", False) and "kline" not in dims:
        dims.append("kline")
    return dims


def _normalize_collection_for_render(payload: dict) -> dict:
    """统一 credibility / credibility_scores 别名，供 render 消费。"""
    out = dict(payload)
    cred_a = out.get("credibility")
    cred_b = out.get("credibility_scores")
    if not isinstance(cred_a, dict):
        cred_a = {}
    if not isinstance(cred_b, dict):
        cred_b = {}
    cred = {**cred_b, **cred_a}
    out["credibility"] = cred
    out["credibility_scores"] = cred
    return out


def _ensure_render_ready(collection: dict, symbol: str) -> None:
    """补齐报告渲染所需字段（market_structure / phase2），写入 collection。

    每项独立降级（与 `_prepare_report_input` 同形的 availability/attempted_sources），
    不打断渲染：原 md 分支靠 `render(..., attach_extras=True)` 内部的 try/except 兜底，
    网络收敛到本函数之后必须自带同等保护，否则一次超时就会打断渲染。
    """
    if report_snapshot.is_sealed(collection):
        return
    if not collection.get("market_structure"):
        try:
            collector.attach_market_structure(collection, symbol)
        except Exception as exc:
            collection["market_structure"] = {
                "availability": {"market_structure": f"unavailable: {exc}"},
                "attempted_sources": ["collect_market_structure"],
            }
    try:
        collector.attach_phase2_extras(collection, symbol)
    except Exception as exc:  # 该函数内部已逐项降级；此处兜住意料外异常
        collection.setdefault("_meta", {})["phase2_error"] = str(exc)
    # events 回填（原由 render(attach_extras=True) 兼任，收敛后必须在这里重试）
    collector.attach_events_for_report(collection, symbol)


def _plan_hash(args: argparse.Namespace, *, symbol: str | None = None) -> str | None:
    path = getattr(args, "plan", "") or ""
    if not path:
        return None
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    if plan.get("symbol") != (symbol or getattr(args, "symbol", None)):
        raise ValueError("计划标的与命令标的不一致")
    actual = report_snapshot.plan_digest(plan)
    if plan.get("plan_hash") and plan["plan_hash"] != actual:
        raise ValueError("计划文件内容与 plan_hash 不一致")
    return actual


def _seal_benchmark_series(result: dict) -> None:
    """封存沪深300 基准序列（`market_structure.benchmark_hs300`）。

    `render_dcf._dcf_compute_beta` 原先在**渲染期**现场抓取沪深300 日线——这是渲染链上
    唯一的真联网点，不封存则「同输入重渲零网络」不成立。这里按与渲染完全相同的口径
    （同一个 `_akshare_hs300_dated_closes`）前移到采集期，故 beta 数值不变。

    窗口取 `max(160, 有效交易日数 + 30)`：渲染只用「个股 ∩ 基准」的公共交易日，多给历史
    不改变结果；有效交易日与 beta 计算使用同一判定口径。
    """
    market_structure = result.get("market_structure")
    if not isinstance(market_structure, dict) or "benchmark_hs300" in market_structure:
        return
    stock_days = 0
    try:
        from lib.render_utils import _get_dim_data, _index_dims
        from lib.render_dcf import _dcf_stock_by_date
        kline = _get_dim_data(_index_dims(result), "kline") or []
        stock_days = len(_dcf_stock_by_date(kline)) if isinstance(kline, list) else 0
    except Exception:  # 数据格式异常也不能让可选基准采集阻断封存
        stock_days = 0
    if stock_days < 12:
        market_structure["benchmark_hs300"] = {
            "availability": "unavailable: 个股有效 K 线不足 12 个交易日，未请求 HS300",
            "attempted_sources": [],
            "closes": [],
        }
        _trace("benchmark", "skipped", availability="unavailable", stock_days=stock_days)
        return
    days = max(160, stock_days + 30)
    _trace("benchmark", "start", days=days)
    try:
        from lib.collector import _akshare_hs300_dated_closes
        series = _akshare_hs300_dated_closes(days=days)
    except Exception as exc:
        market_structure["benchmark_hs300"] = {
            "availability": f"unavailable: {exc}",
            "attempted_sources": ["_akshare_hs300_dated_closes"],
            "closes": [],
        }
    else:
        market_structure["benchmark_hs300"] = {
            "availability": "available" if series else "empty",
            "attempted_sources": ["_akshare_hs300_dated_closes"],
            "closes": [[d, c] for d, c in series],
            "count": len(series),
        }
    _trace("benchmark", "end",
           availability=market_structure["benchmark_hs300"]["availability"],
           count=len(market_structure["benchmark_hs300"]["closes"]))


def _prepare_report_input(result: dict, symbol: str, plan_hash: str | None,
                          *, with_value: bool = False, options: dict | None = None) -> str:
    """Perform conditional network work before sealing the immutable input."""
    _trace("report_prepare", "start", symbol=symbol)
    if "market_structure" not in result:
        _trace("market_structure", "start")
        try:
            collector.attach_market_structure(result, symbol)
        except Exception as exc:
            result["market_structure"] = {"availability": {"market_structure": f"unavailable: {exc}"},
                                          "attempted_sources": ["collect_market_structure"]}
        _trace("market_structure", "end")
    collector.attach_events_for_report(result, symbol)
    result.setdefault("events", [])
    result.setdefault("industry_peers", {"peers": [], "availability": "unavailable",
                                         "attempted_sources": ["collect_all.phase2"]})
    result.setdefault("pe_band", None)
    result.setdefault("industry_pricing", {"status": "missing", "data": None,
                                           "attempted_sources": ["collect_all.phase2"]})
    result.setdefault("price_shock", {"has_shock": False, "shock_dates": [],
                                      "availability": "unavailable"})
    try:
        from lib.lhb import attach_limit_streak_dims
        attach_limit_streak_dims(result, symbol)
    except Exception as exc:
        result.setdefault("_meta", {})["limit_streak_error"] = str(exc)
    if with_value:
        _trace("value", "start")
        try:
            from valuation_calc import run_valuation
            result["value_result"] = run_valuation(symbol).to_dict()
        except Exception as exc:
            result["value_result"] = {"availability": "unavailable",
                                      "attempted_sources": ["valuation_calc.run_valuation"],
                                      "error": str(exc)}
        _trace("value", "end")
    else:
        result.setdefault("value_result", {"availability": "not_requested",
                                           "attempted_sources": []})
    try:
        from lib.render_utils import _get_dim_data, _index_dims
        from lib.industry.base import get_success_factors
        basic = _get_dim_data(_index_dims(result), "basic_info") or {}
        industry = str(basic.get("industry") or basic.get("行业") or "") if isinstance(basic, dict) else ""
        factors = get_success_factors(industry)
        result["success_factors"] = {"industry": industry, "covered": bool(factors), "factors": factors}
    except Exception:
        result["success_factors"] = {"industry": "", "covered": False, "factors": []}
    try:
        from lib.style_match import assemble_style_match
        result["style_match"] = assemble_style_match(result, symbol)
    except Exception:
        result["style_match"] = None
    _seal_benchmark_series(result)
    result["collection_completed_at"] = datetime.now(timezone.utc).isoformat()
    content_hash = report_snapshot.seal(result, plan_hash=plan_hash, options=options)
    _trace("report_prepare", "end", content_hash=content_hash)
    return content_hash


def _numeric_leaves(node: object, prefix: str, out: list[str], *, max_keys: int = 12) -> None:
    """收集「路径 = 数值」行（只收数值叶子；布尔不是数值来源，跳过）。

    数组下标用**点分隔**（`…data.0.close`）而不是 `data[0]`：`verify_facts` 按点切分
    并对 list 走 `int(part)`，方括号写法会被它判为「无法读取数值」——索引一旦不可被
    校验器读，就等于把作者往失败路径上引。两处词汇必须一致（见同名回归测试）。
    """
    if isinstance(node, bool):
        return
    if isinstance(node, (int, float)):
        out.append(f"{prefix} = {node}")
        return
    if isinstance(node, dict):
        for key in [k for k in node if not str(k).startswith("_")][:max_keys]:
            _numeric_leaves(node[key], f"{prefix}.{key}", out, max_keys=max_keys)
        return
    if isinstance(node, list) and node:
        for index in sorted({0, len(node) - 1}):
            _numeric_leaves(node[index], f"{prefix}.{index}", out, max_keys=max_keys)


def _fact_path_index(collection: dict, *, limit: int = 160) -> list[str]:
    """把封存快照的数值字段走成 `facts.source_path` 词表。

    与 `report_snapshot.verify_facts` 用**同一套路径词汇**
    （`dimension_by_name.<维度>.data...`），不另立第三套写法。
    """
    out: list[str] = []
    view = dict(collection)
    view["dimension_by_name"] = {
        item.get("dimension"): item for item in collection.get("dimensions") or []
        if isinstance(item, dict) and item.get("dimension")
    }
    for key in ("market_structure", "pe_band", "industry_pricing", "price_shock",
                "value_result", "industry_peers", "success_factors"):
        if key in view:
            _numeric_leaves(view[key], key, out)
    for name, item in view["dimension_by_name"].items():
        _numeric_leaves(item.get("data"), f"dimension_by_name.{name}.data", out)
    return out[:limit]


def _manifest_period_lines(collection: dict, *, limit: int = 24) -> list[str]:
    """数据时点/样本窗口：直接渲染已封存的 `_meta.manifest`（不重新推断）。"""
    manifest = (collection.get("_meta") or {}).get("manifest") or {}
    sources = manifest.get("sources") if isinstance(manifest, dict) else None
    lines: list[str] = []
    for name, src in list((sources or {}).items())[:limit]:
        if not isinstance(src, dict):
            continue
        span = src.get("date_range") or ""
        rows = src.get("row_count")
        status = src.get("status") or ""
        parts = [f"{name}"]
        if span:
            parts.append(str(span))
        if rows is not None:
            parts.append(f"{rows} 行")
        if status and status != "available":
            parts.append(f"[{status}]")
        lines.append("  ".join(parts))
    return lines


def _writing_constraints(*, limit: int = 24) -> list[str]:
    """写作约束：**从合规规则表派生**（不复制规则文本，避免与最终 QC 漂移）。

    含 warning 级——`percentile-without-median`（分位须附中位数）正是 warning，
    只筛 error 会把它漏掉。
    """
    if not _HAS_LINT:
        return []
    try:
        rules = lint_mod.load_rules()
    except Exception:
        return []
    focus = ("wording-", "percentile-", "law6-", "law16-", "law17-", "p3-")
    percentile: list[str] = []
    errors: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for rule in rules:
        rule_id = str(rule.get("id") or "")
        severity = rule.get("severity")
        if not rule_id.startswith(focus) or severity not in ("error", "warning"):
            continue
        message = str(rule.get("message") or "").strip()
        key = message[:80]
        if not message or key in seen:
            continue
        seen.add(key)
        law = str(rule.get("law_ref") or "").strip()
        line = f"[{rule_id}] {message}" + (f"（{law}）" if law else "")
        # 分位中位数是**warning**级，若与其余 warning 一起按文件序截断会被挤出清单，
        # 故单独置顶（主方案 §3.3-4 点名要求展示它）。
        if rule_id.startswith("percentile-"):
            percentile.append(line)
        elif severity == "error":
            errors.append(line)
        else:
            warnings.append(line)
    return (percentile + errors + warnings)[:limit]


def _print_writing_aids(collection: dict) -> None:
    """合成前的可见性（主方案 §3.3-3/4）：可引用字段与窗口 + 写作约束。"""
    index = _fact_path_index(collection)
    if index:
        print("📎 事实路径索引（写 facts.source_path 用；数值取自封存快照，"
              "勿按四舍五入后的展示值反推百分比）:", file=sys.stderr)
        for line in index:
            print(f"   {line}", file=sys.stderr)
    periods = _manifest_period_lines(collection)
    if periods:
        print("🗓 数据时点与样本窗口（来自封存 _meta.manifest；「近 N 年」须据此实算）:",
              file=sys.stderr)
        for line in periods:
            print(f"   {line}", file=sys.stderr)
    _print_research_context_aids(collection)
    constraints = _writing_constraints()
    if constraints:
        print("📏 写作约束（与最终 QC 同一规则表，error 优先）:", file=sys.stderr)
        for line in constraints:
            print(f"   {line}", file=sys.stderr)


def _print_research_context_aids(collection: dict) -> None:
    """W2 可比历史/问题事实的最小写作提示（不重复刷屏全部条目）。"""
    try:
        from lib.research_context import build_research_context, questions_for_role
    except Exception:
        return
    try:
        context = build_research_context(collection)
    except Exception:
        return
    coverage = context.get("coverage") or {}
    as_of = context.get("as_of") or "未判定"
    cutoff = coverage.get("cutoff") or "未判定"
    print(f"🧭 可比历史（W2 research_context；as_of={as_of}，cutoff={cutoff}）:",
          file=sys.stderr)
    wanted = ("financial.annual.", "financial.same_period.", "financial.ttm.")
    shown = 0
    for item in context.get("items") or []:
        key = str(item.get("key") or "")
        if not key.startswith(wanted) or key.endswith("_yoy"):
            continue
        label = str(item.get("label") or "")
        if not any(word in label for word in ("营收", "净利润", "经营现金流", "毛利率")):
            continue
        display = item.get("display") or item.get("value")
        if display in (None, "", []):
            continue
        print(f"   - {label}: {display}（{item.get('period') or '期间未标'}；"
              "单期/两点差不得直接当趋势）", file=sys.stderr)
        shown += 1
        if shown >= 6:
            break
    questions = questions_for_role(context, "financial", limit=3)
    if questions:
        print("   待验证问题（不含新数字；先取证再写入结论）:", file=sys.stderr)
        for q in questions:
            print(f"   - {q.get('question')}", file=sys.stderr)
    if not context.get("as_of"):
        print("   ⚠️ 研究截止不可判定：未过滤未来披露，历史/最新期结论须标未验证。",
              file=sys.stderr)
    if context.get("gaps"):
        print(f"   缺口 {len(context['gaps'])} 项（详见 research_context/gaps）",
              file=sys.stderr)


def _load_fixed_collection(args: argparse.Namespace) -> dict | None:
    if not _HAS_STORE:
        print("❌ store 模块不可用，无法读取固定快照", file=sys.stderr)
        return None
    record = store_mod.get_collection(args.collection_id)
    errors = report_snapshot.validate(record, args.symbol, plan_hash=_plan_hash(args))
    if not errors:
        sealed_options = record["raw_json"].get("_meta", {}).get("report_options") or {}
        sealed_dims = set(sealed_options.get("dims") or [])
        requested_dims = set(_collection_dims_from_args(args))
        if sealed_dims and sealed_dims != requested_dims:
            # 原实现只报「维度与封存采集不一致」，用户看不出该改哪个参数。
            # 定向提示：列出两侧差异 + 真正的修法（用采集时的 --dims / --plan）。
            only_sealed = "、".join(sorted(sealed_dims - requested_dims)) or "无"
            only_requested = "、".join(sorted(requested_dims - sealed_dims)) or "无"
            errors.append(
                f"维度与封存采集不一致（快照独有：{only_sealed}；命令独有：{only_requested}）"
                "；须用与采集时相同的 --dims，或改传采集时的 --plan"
            )
        for flag in ("deep", "with_macro", "with_news_pack", "force_sector_sync"):
            if getattr(args, flag, False) and not sealed_options.get(flag, False):
                errors.append(f"请求 --{flag.replace('_', '-')}，但快照未按该参数采集；须重新 collect --report-ready")
    if errors:
        print("❌ 固定快照校验失败: " + "; ".join(errors), file=sys.stderr)
        return None
    print(f"🔒 固定快照 id={args.collection_id} sha256={record['raw_json']['_meta']['report_input_hash']}", file=sys.stderr)
    # 不改写入参：`report_input_hash` 已按原样校验过，注入任何键都会让
    # 「哈希 vs 内容」不再自洽（`render_json` 会把整份集合连同该哈希一起输出）。
    # 「封存链不得联网」由渲染侧按 `report_snapshot.is_sealed` 判定，见 render_dcf。
    return record["raw_json"]


def _resume_cache_compatible(
    args: argparse.Namespace,
    dims: list[str],
    cached: dict,
) -> bool:
    """检查 store 快照是否与当前 CLI 标志兼容；不兼容时打印警告并返回 False。"""
    issues: list[str] = []
    symbol = getattr(args, "symbol", cached.get("symbol", ""))

    if getattr(args, "force_sector_sync", False):
        # force 语义是「强制现场计算」：恢复兼容快照（可能含冷缓存『未预热』
        # 骨架）会丢弃用户请求的预热，且无任何提示——直接判不兼容走真实采集
        issues.append("--force-sector-sync 已启用，跳过快照恢复")

    if getattr(args, "with_macro", False):
        macro = cached.get("macro_context") or {}
        indicators = macro.get("indicators") or {}
        if not any(indicators.values()):
            issues.append("--with-macro 已启用但快照无宏观数据")

    if getattr(args, "deep", False):
        dim_names = {
            d.get("dimension")
            for d in _collection_dimensions(cached)
            if d and d.get("dimension")
        }
        if "industry" not in dim_names:
            issues.append("--deep 已启用但快照无 industry 维度")
        if "research" not in dim_names:
            issues.append("--deep 已启用但快照无 research 维度")

    if _HAS_STORE:
        step = store_mod.load_pipeline_step(symbol, "collect")
        if step:
            st = step.get("state") or {}
            stored_dims = st.get("dims")
            if stored_dims and set(stored_dims) != set(dims):
                issues.append(
                    f"维度与上次 collect 不一致（快照: {stored_dims}，当前: {dims}）"
                )
            if not st.get("with_macro") and getattr(args, "with_macro", False):
                issues.append("--with-macro 已启用但上次 collect 未开启宏观")
            if not st.get("deep") and getattr(args, "deep", False):
                issues.append("--deep 已启用但上次 collect 未开启深度模式")

    for msg in issues:
        print(f"⚠️ --resume: {msg}，将重新采集", file=sys.stderr)
    return not issues


def _collect_pipeline_state(args: argparse.Namespace, dims: list[str]) -> dict:
    return {
        "dims": dims,
        "with_macro": bool(getattr(args, "with_macro", False)),
        "deep": bool(getattr(args, "deep", False)),
    }


def _warn_degraded_collection(result: dict) -> None:
    """partial 维度有数据时提示降级，避免静默使用不可靠结果。"""
    sm = result.get("summary") or {}
    degraded = sm.get("degraded", 0)
    total = sm.get("total", 0)
    if degraded > 0:
        print(
            f"⚠️ {degraded}/{total} 个维度为降级（partial）状态，部分数据源失败",
            file=sys.stderr,
        )
    if sm.get("all_partial"):
        print("⚠️ 全部有数据维度均为 partial，交叉验证与融合可靠性受限", file=sys.stderr)


def _no_sources_responded(summary: dict | None) -> bool:
    """中止条件：无任一维度有数据源响应（status 均非 available/partial）。

    与 summary.available 区分：数据源响应但返回空数据（非交易日 quote、
    节假日）不算失败——报告照常渲染为无数据区块。旧存档缺
    sources_responded 时回退 available 保持旧行为。
    """
    s = summary or {}
    return (s.get("sources_responded", s.get("available", 0)) or 0) == 0


def _add_force_sector_sync_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--force-sector-sync", action="store_true",
        help="绕过 F1 冷缓存门控强制计算板块同步性 6 字段（首次预热：成分股日线全量抓取约 5-10 分钟，之后同板块多标的秒级复用缓存）",
    )


MODE_CHOICES = ["brief", "full", "concise", "insight"]  # --mode 三处共用（根/report/synthesize）


class _ModeAction(argparse.Action):
    """记录 ``--mode`` 是否被显式传入（``args._mode_explicit``）。

    根解析器的 ``--mode`` 默认值恒为 'full'，使 ``args.mode`` **恒存在**——
    ``hasattr`` 无法判别「显式选了 full」与「默认落到 full」，而二者对事后
    审计含义完全不同（2026-09-15 实测：full 报告被误判为「当时 insight 还不
    存在」）。此处只**旁记**一个私有标记，不动任何默认值契约。
    """

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "_mode_explicit", True)


def _add_collect_flags(parser: argparse.ArgumentParser, *,
                       with_news_pack: bool = False) -> None:
    parser.add_argument(
        "--with-macro", action="store_true",
        help="采集宏观指标（中国: PMI/CPI/PPI/LPR + 全球: VIX/SOX）",
    )
    parser.add_argument(
        "--deep", action="store_true",
        help="深度模式：K线窗口从默认 400 天（~1.1年）扩展至 730 天（2年），增加行业/产业链分析 + 自动采集机构研报",
    )
    _add_force_sector_sync_flag(parser)
    # SUPPRESS：子命令后置时值进同一 dest；未给出时不覆盖主 parser 默认值。
    # 主 parser 已注册 --plan/--resume/--save-raw（默认值 ''/False），
    # 根级前置（invest.py --plan x.json report SYM）与子命令后置形式等价。
    # report 的 --resume/--save-raw 分支与 SKILL.md 文档形式一致（code-review #2/#3）
    parser.add_argument("--plan", default=argparse.SUPPRESS, help="JSON 采集计划文件路径")
    parser.add_argument("--resume", action="store_true", default=argparse.SUPPRESS,
                        help="从上次中断的步骤继续")
    parser.add_argument("--save-raw", action="store_true", default=argparse.SUPPRESS,
                        help="保存原始采集 JSON 到 ~/.local/share/investment/raw/")
    # 仅 collect/report 注册（review #12 去重；evidence/analyze/synthesize 表面不变）
    if with_news_pack:
        parser.add_argument(
            "--with-news-pack",
            action="store_true",
            help="采集新闻包（公告 + 声明式查询包 + 可选 Tavily；无 Key 时 Layer3 静默跳过）",
        )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="A股个股调研数据采集与分析")
    p.add_argument("--plan", default="", help="JSON 采集计划文件路径")
    p.add_argument("--mode", default="full", choices=MODE_CHOICES, action=_ModeAction,
                   help="报告模式: brief(简报) / full(完整九模块) / concise(对话精简) / insight(研究要点)")
    p.add_argument("--resume", action="store_true", help="从上次中断的步骤继续")
    p.add_argument("--save-raw", action="store_true",
                   help="保存原始采集 JSON 到 ~/.local/share/investment/raw/")
    sub = p.add_subparsers(dest="command", required=True)

    pc = sub.add_parser("collect", help="采集多维度数据")
    pc.add_argument("symbol")
    pc.add_argument("--dims", default=_CLI_DEFAULT_DIMS)
    pc.add_argument("--store", action="store_true", default=True, dest="store",
                   help="存入持久化存储（默认开启；--no-store 关闭）")
    pc.add_argument("--no-store", action="store_false", dest="store",
                   help="不存入持久化存储")
    pc.add_argument("--report-ready", action="store_true",
                    help="封存 full 报告所需扩展数据并输出固定快照 ID/hash")
    _add_collect_flags(pc, with_news_pack=True)

    pr = sub.add_parser("report", help="生成分析报告")
    pr.add_argument("symbol")
    pr.add_argument("--mode", default=argparse.SUPPRESS, choices=MODE_CHOICES, action=_ModeAction,
                   help="报告模式: brief(简报) / full(完整九模块) / concise(对话精简) / insight(研究要点)")
    pr.add_argument("--emit", default="md", choices=["compact", "json", "md", "html"])
    pr.add_argument("--analysis", default=None,
                    help="analysis.json 路径（R-B1）；full 替换 [待 Claude report 阶段填充] 占位，"
                         "insight 注入「分析合成」独立分区并落同代侧车")
    pr.add_argument("--draft", default=None,
                    help="首版 MD 路径；与 --analysis 合用，在采集/渲染前检查本次实际占位槽位")
    pr.add_argument("--collection-id", type=int,
                    help="只读指定 report-ready collect 快照；缺字段或不匹配即失败")
    pr.add_argument("--preflight", action="store_true",
                    help="离线生成候选 Markdown 并运行完整 lint/QC；不写正式报告")

    pv = sub.add_parser("validate-analysis", help="仅校验 analysis.json，不采集或渲染报告")
    pv.add_argument("path", help="待校验的 analysis.json 路径")
    pv.add_argument("--draft", default=None, help="首版 MD 路径；同时检查实际占位槽位")
    pv.add_argument("--collection-id", type=int,
                    help="对封存快照逐项核对 facts.source_path 数值")
    pv.add_argument("--plan", default=argparse.SUPPRESS,
                    help="绑定快照原采集计划（计划快照必填）")
    # P0-5 研究档案：记录 R12g-B 开场四问结果，落同代 profile 侧车并在 full 头部展示。
    # 只改变阅读顺序与补证优先级，不做字段过滤（不隐藏反证/缺口/风险）。
    pr.add_argument("--horizon", default=None,
                    choices=["short_term", "medium_term", "long_term"],
                    help="研究档案：持有周期（Q_周期）；落在 <report>.profile.json")
    pr.add_argument("--focus", default=None, action="append",
                    choices=["valuation", "event_catalyst", "capital_flow", "comprehensive"],
                    help="研究档案：关注焦点（Q_焦点，可重复）")
    pr.add_argument("--goal", default=None,
                    help="研究档案：本次研究目标（自由文本，≤120 字）")
    pr.add_argument("--style", default=None,
                    help="研究档案：投资风格（Q_风格）；缺省读 user_style.json")
    pr.add_argument("--already-knows-price", action="store_true",
                    dest="already_knows_price", default=None,
                    help="研究档案：已看过行情（Q_已看）")
    pr.add_argument("--no-already-knows-price", action="store_false",
                    dest="already_knows_price", default=None,
                    help="研究档案：未看过行情")
    pr.add_argument("--dims", default=_CLI_DEFAULT_DIMS)
    _add_collect_flags(pr, with_news_pack=True)
    pr.add_argument(
        "--strict-rigor",
        action="store_true",
        help="严格验算：跨源差异 >5%% 时在报告中硬标注阻断提示",
    )
    pr.add_argument(
        "--material-gap",
        action="store_true",
        help="R12c：报告生成前输出 12 题数据缺口清单（先回填再出报告）",
    )
    pr.add_argument("--outdir", default="", help="报告输出目录（指定则写 .md 或 .html 文件；默认仅 stdout）")
    pr.add_argument("--no-store", action="store_false", dest="store", default=True,
                   help="不存入持久化存储（report 默认自动入库；--resume 恒不重复入库）")

    pqc = sub.add_parser("qc-report", help="报告质量门禁：可读性指标 + 结论段证据等级（R-A1/R-A2）")
    pqc.add_argument("path", help="报告 md 路径")
    pqc.add_argument("--fail-on", default="warning", choices=["info", "warning", "error"])

    pcomp = sub.add_parser("compare", help="双标对比")
    pcomp.add_argument("symbol_a")
    pcomp.add_argument("symbol_b")
    pcomp.add_argument("--emit", default="compact", choices=["compact", "json"])
    _add_force_sector_sync_flag(pcomp)

    pdiff = sub.add_parser("diff", help="对比两次快照变化")
    pdiff.add_argument("symbol")
    pdiff.add_argument("--from", dest="from_id", type=int, help="指定旧快照 ID")
    pdiff.add_argument("--to", dest="to_id", type=int, help="指定新快照 ID")
    pdiff.add_argument("--emit", default="compact", choices=["compact", "json", "md"])

    pw = sub.add_parser(
        "watchlist",
        help="批量标的摘要（优先 store 快照；无快照时现场采集，较慢）",
    )
    pw.add_argument("symbols", help="逗号分隔股票代码（≥2）")
    pw.add_argument("--outdir", default="", help="输出目录（指定则写 watchlist_YYYY-MM-DD.md；默认 stdout）")
    _add_force_sector_sync_flag(pw)

    pd = sub.add_parser("diagnose", help="检查数据源")
    pd.add_argument("--json", action="store_true")

    pl = sub.add_parser(
        "lint",
        help="合规扫描：检查研究报告是否符合措辞、结构和证据规范",
    )
    pl.add_argument("target", help="报告文件路径或 reports/ 目录", nargs="?", default="reports")
    pl.add_argument("--profile", choices=["claude", "precommit", "engine"], default="claude",
                    help="扫描规则集（claude=全部规则，precommit=钩子阻断项，engine=仅措辞+文件名）")
    pl.add_argument("--fail-on", choices=["error", "warning", "info"], default="error",
                    help="达到该级别及以上时返回非零退出码")

    ps = sub.add_parser("store", help="管理存储")
    ps.add_argument("action", nargs="?", default="list", choices=["list", "stats", "clear", "valuations"])
    ps.add_argument("--symbol", default="", help="过滤股票代码（valuations 模式）")

    ppl = sub.add_parser("plan", help="生成采集计划")
    ppl.add_argument("symbol")
    ppl.add_argument("--intent", default="deep_analysis",
                     choices=[
                         "deep_analysis", "quick_check", "catalyst_monitor", "compare",
                         "sentiment_deep", "financials_deep", "game_theory",
                     ])
    ppl.add_argument("--emit", default="json", choices=["json"])

    pe = sub.add_parser("evidence", help="生成结构化证据表")
    pe.add_argument("symbol")
    pe.add_argument("--collection-id", type=int,
                    help="只读指定 report-ready collect 快照")
    pe.add_argument("--emit", default="md", choices=["md", "json"])
    pe.add_argument("--dims", default=_CLI_DEFAULT_DIMS)
    pe.add_argument(
        "--from-store", action="store_true",
        help="F2-3: 复用 store 最近一次 collect 快照（dims/flags 兼容时），"
             "跳过重复现场采集",
    )
    _add_collect_flags(pe)

    pa = sub.add_parser("analyze", help="分析采集结果（输出中间分析 JSON）")
    pa.add_argument("symbol")
    pa.add_argument("--input", default="", help="采集结果 JSON 文件路径（留空则现场采集）")
    pa.add_argument("--emit", default="json", choices=["json", "md"])
    _add_collect_flags(pa)

    psyn = sub.add_parser("synthesize", help="合成最终研究报告")
    psyn.add_argument("symbol")
    psyn.add_argument("--input", default="", help="分析结果 JSON 文件路径")
    psyn.add_argument("--emit", default="md", choices=["md", "json"])
    psyn.add_argument("--mode", default=argparse.SUPPRESS, choices=MODE_CHOICES, action=_ModeAction)
    psyn.add_argument("--outdir", default="", help="报告输出目录")
    psyn.add_argument("--dims", default=_CLI_DEFAULT_DIMS)
    psyn.add_argument("--no-store", action="store_false", dest="store", default=True,
                      help="不存入持久化存储（synthesize 无 --input 时委托 report，默认自动入库；--input 分支不落库）")
    _add_collect_flags(psyn)

    pp = sub.add_parser(
        "peer",
        help="行业横向对比：输出同行业公司估值与财务对比表",
    )
    pp.add_argument("symbol", help="股票代码，如 600176")
    pp.add_argument(
        "--top", type=int, default=10,
        help="对比公司数量（默认10）",
    )
    pp.add_argument(
        "--sort-by", choices=["market_cap", "revenue", "roe"],
        default="market_cap", help="排序依据（默认市值下降）",
    )

    prigor = sub.add_parser("rigor", help="财务验算：市值/估值/跨源交叉验证")
    prigor.add_argument("symbol")
    prigor.add_argument("--verify-all", action="store_true", help="运行全部验算命令")
    prigor.add_argument("--strict", action="store_true", help="严格模式：>5%% 差异视为阻断")
    prigor.add_argument("--calc", default="", help="Decimal 精确计算表达式")
    _add_force_sector_sync_flag(prigor)

    paudit = sub.add_parser("audit", help="报告审计：抽取数据点 / 准出判决")
    paudit.add_argument("report")
    paudit.add_argument("--extract", action="store_true", help="抽取 15%% 数据点到 audit_checklist.json")
    paudit.add_argument("--verdict", action="store_true", help="读取核验结果并输出 PASS/FAIL")

    pcheck = sub.add_parser(
        "check",
        help="单标的质地检查（非全市场筛选；全市场扫描 → v0.2.0）",
    )
    pcheck.add_argument("symbol")
    _add_force_sector_sync_flag(pcheck)

    pport = sub.add_parser("portfolio", help="组合风险特征（行业集中度/相关性/压力测试）")
    pport.add_argument("holdings", help="holdings.json 路径")
    pport.add_argument("--stress", action="store_true", help="指数 -10%%/-20%%/-30%% 压力测试")
    pport.add_argument("--positions", action="store_true", help="输出持仓位置状态表（纯状态，无风险分析）")

    pattr = sub.add_parser("attribution", help="价格归因分解：盈利贡献 vs 估值贡献（V-1，市值口径）")
    pattr.add_argument("symbol")
    pattr.add_argument("--snapshot", metavar="PATH", help="端点快照 JSON（start_mcap/end_mcap/start_np_ttm_visible/end_np_ttm_visible）")
    pattr.add_argument("--start", metavar="YYYY-MM", help="区间起点（记录用）")
    pattr.add_argument("--end", metavar="YYYY-MM", help="区间终点（记录用）")

    pthesis = sub.add_parser("thesis", help="投资假设追踪")
    pthesis.add_argument("symbol")
    pthesis.add_argument("--init", action="store_true", help="初始化假设模板")
    pthesis.add_argument("--update", action="store_true", help="更新假设状态")
    pthesis.add_argument("--status", action="store_true", help="查看当前状态")
    pthesis.add_argument(
        "--invalidate", action="append", default=[], metavar="ID",
        help="将指定 assumption id 标为 invalid（可重复，配合 --update）",
    )
    pthesis.add_argument(
        "--trigger-redline", action="append", default=[], metavar="ID",
        help="将指定 red_line id 标为 triggered（可重复，配合 --update）",
    )

    pshock = sub.add_parser("shock", help="价格冲击插值比例（非风险中性概率）")
    pshock.add_argument("symbol", nargs="?", default="", help="标的代码（仅标注用）")
    pshock.add_argument("--pre-price", type=float, required=True)
    pshock.add_argument("--post-price", type=float, required=True)
    pshock.add_argument("--eps-base", type=float, required=True)
    pshock.add_argument("--eps-hit", type=float, required=True)
    pshock.add_argument("--pe-normal", type=float, required=True)
    pshock.add_argument("--pe-stressed", type=float, required=True)

    prr = sub.add_parser("risk-reward", help="DCF 三情景盈亏比分析")
    prr.add_argument("symbol", help="股票代码，如 600176")
    prr.add_argument("--rf", type=float, help="无风险利率（小数），默认 2.5%%")
    prr.add_argument("--erp", type=float, help="股权风险溢价（默认 0.06）")
    prr.add_argument("--terminal-g", type=float, default=0.025, help="终端增长率（默认 0.025）")
    prr.add_argument("--store", action="store_true", help="从 store 读取最近采集结果")
    _add_force_sector_sync_flag(prr)

    pic = sub.add_parser("ic", help="投资委员会决策框架")
    pic.add_argument("symbol", help="股票代码，如 600176")
    _add_force_sector_sync_flag(pic)
    pic.add_argument("--rf", type=float, help="无风险利率（小数），默认 2.5%%")
    pic.add_argument("--erp", type=float, help="股权风险溢价（默认 0.06）")

    pcls = sub.add_parser("classify", help="R1: 收益驱动假设分类（研究路径分流）")
    pcls.add_argument("symbol", help="股票代码，如 002466")
    pcls.add_argument("--div-years", type=int, default=None, help="连续分红年数（未提供则标注证据缺失）")
    pcls.add_argument("--div-yield", type=float, default=None, help="股息率（小数，如 0.03）")
    pcls.add_argument("--refi-times", type=int, default=None, help="近 N 年再融资次数（未提供则标注证据缺失）")
    pcls.add_argument("--emit", default="text", choices=["text", "json"])

    pval = sub.add_parser("value", help="科学估值：多方法交叉（PE/PB/盈利收益/隐含增长/ROE-PB匹配）")
    pval.add_argument("symbol", help="股票代码，如 002466")
    pval.add_argument("--rf", type=float, help="无风险利率（小数），默认自动获取中国10Y国债")
    pval.add_argument("--erp", type=float, default=0.06, help="股权风险溢价（默认 0.06）")
    pval.add_argument("--store", action="store_true", help="结果存入数据库便于回溯")
    pval.add_argument("--emit", default="text", choices=["text", "json"])
    pval.add_argument("--collection-id", type=int,
                      help="读取指定快照中的估值原始字段（未封存所需字段时失败）")
    pval.add_argument("--plan", default=argparse.SUPPRESS,
                      help="绑定快照原采集计划（计划快照必填）")
    pval.add_argument("--steady", action="store_true",
                      help="R2: 追加稳态盈利估值（穿越周期视角，识别周期高点低PE陷阱）")
    pval.add_argument("--cycle-start", default=None, help="周期区间起点（YYYY1231）")
    pval.add_argument("--cycle-end", default=None, help="周期区间终点（YYYY1231）")
    pval.add_argument("--cycle-method", default="median", choices=["median", "trimmed", "range"],
                      help="稳态盈利算法（默认 median）")
    pval.add_argument("--cycle-pe", type=float, default=None, help="周期中枢 PE（默认 12）")
    pval.add_argument("--ev-ebitda", action="store_true",
                      help="R3: 追加 EV/EBITDA 企业价值桥接表（可审计逐项）+ 私有化检验研究问题")
    pval.add_argument("--industry", default=None, help="行业名（用于 R3 金融业豁免判定）")

    pms = sub.add_parser("market-status", help="市场微观结构快照：杠杆/广度/情绪/估值温度；或 R5 行业景气状态卡")
    pms.add_argument("--days", type=int, default=5, help="趋势表周期（默认 5 天）")
    pms.add_argument("--json", action="store_true", help="输出原始 JSON")
    pms.add_argument("--save", action="store_true", help="采集并保存当日快照（非交易时段跳过）")
    pms.add_argument("--industry", type=str, default="", metavar="SW_NAME",
                     help="R5 行业景气状态卡：指定申万一级行业名（如 半导体/消费/钢铁），输出五维状态卡")

    pef = sub.add_parser("etf-flow", help="ETF 份额变化趋势（需先 --save 积累历史）")
    pef.add_argument("symbol", help="6 位 ETF 代码（如 588000）")
    pef.add_argument("--days", type=int, default=60, help="回溯天数（默认 60）")
    pef.add_argument("--save", action="store_true", help="采集当日份额并存入 DB")
    pef.add_argument("--json", action="store_true", help="输出原始 JSON")

    pcat = sub.add_parser("catalyst", help="催化剂日历：分红/解禁/公告前瞻事件")
    pcat.add_argument("symbol", help="股票代码，如 600176")
    pcat.add_argument("--days", type=int, default=90, help="前瞻天数（默认 90）")

    pnb = sub.add_parser(
        "notice-body",
        help="取公告正文（东财内容接口；原文不改写，含截断提示，不做结构化抽取）")
    pnb.add_argument("target", help="公告 art_code（AN…）或公告详情页 url")
    pnb.add_argument("--no-cache", action="store_true", help="跳过缓存强制重取")
    pnb.add_argument("--json", action="store_true", help="输出完整 JSON（含状态与截断标记）")

    return p


def cmd_collect(args: argparse.Namespace) -> int:
    if getattr(args, "report_ready", False) and (not args.store or args.resume or not _HAS_STORE):
        print("❌ --report-ready 须落库且不可与 --resume 合用", file=sys.stderr)
        return 2
    dims = _collection_dims_from_args(args)
    if args.resume and _HAS_STORE:
        progress = store_mod.get_pipeline_progress(args.symbol)
        completed_steps = [s for s, done in progress.items() if done]
        if completed_steps:
            print(f"📋 已完成步骤: {', '.join(completed_steps)}", file=sys.stderr)
        cached = _try_resume_collection(args.symbol)
        if cached and _resume_cache_compatible(args, dims, cached):
            print("♻️ 从 store 恢复上次采集结果（--resume）", file=sys.stderr)
            result = cached
            _warn_degraded_collection(result)
            print(render.render(result, args.symbol, "compact"))
            if getattr(args, "save_raw", False):
                try:
                    from lib.archiver import archive_collection
                    filepath = archive_collection(args.symbol, result)
                    if filepath:
                        print(f"📦 原始数据已存档: {filepath}", file=sys.stderr)
                except Exception as exc:
                    print(f"⚠️ 存档失败: {exc}", file=sys.stderr)
            return 0
        if progress.get("collect"):
            print(
                "⚠️ --resume: 无 store 快照可恢复（需先 `collect SYMBOL --store`）",
                file=sys.stderr,
            )
    elif args.resume:
        # review #3：store 模块不可用时 --resume 静默失效 → 显式警告
        print(
            "⚠️ --resume: store 模块不可用（导入失败），无法恢复快照，将执行全新采集",
            file=sys.stderr,
        )
    if args.deep:
        print("🔬 深度模式已启用（扩大K线范围至730日 + 行业/舆情分析）", file=sys.stderr)
    if args.with_macro:
        print("🌐 宏观数据模式已启用（中国 PMI/CPI/PPI/LPR + 全球 VIX/SOX）", file=sys.stderr)
    if getattr(args, "with_news_pack", False):
        print("📰 新闻包模式已启用（公告 + 查询包 + 可选 Tavily）", file=sys.stderr)
    env.print_missing_token_warnings()
    warn_if_proxy_detected(probe=True)
    if "kline" in dims:
        try:
            from lib.collector import _kline_cache
            _kline_cache.cleanup_old()
        except Exception:
            pass
    _trace("collect_all", "start", symbol=args.symbol)
    result = collector.collect_all(
        args.symbol, dims, **_collect_kwargs(args),
        # 报告链：市场结构在采集装配末尾一次取齐（`_prepare_report_input` 随后
        # 只做封存与条件项，不再重复判断是否已有该字段）。
        prepare_for_report=bool(getattr(args, "report_ready", False)),
    )
    _trace("collect_all", "end", symbol=args.symbol)
    _warn_degraded_collection(result)
    if _no_sources_responded(result["summary"]):
        print(render.render(result, args.symbol, "compact"))
        print("⚠️ 所有维度均不可用。请运行 diagnose。", file=sys.stderr)
        return 1
    if getattr(args, "report_ready", False):
        options = {"dims": dims, **{flag: bool(getattr(args, flag, False)) for flag in (
            "deep", "with_macro", "with_news_pack", "force_sector_sync")}}
        content_hash = _prepare_report_input(result, args.symbol, _plan_hash(args),
                                             with_value=True, options=options)
        print(f"🔒 report-ready sha256={content_hash}", file=sys.stderr)
    print(render.render(result, args.symbol, "compact"))
    if args.store and _HAS_STORE:
        collection_id = store_mod.save_collection(result)
        print(f"💾 已存入持久化存储 collection_id={collection_id}", file=sys.stderr)
        if getattr(args, "report_ready", False):
            print("SNAPSHOT_JSON=" + json.dumps({
                "collection_id": collection_id,
                "symbol": args.symbol,
                "content_hash": result.get("_meta", {}).get("report_input_hash"),
                "plan_hash": result.get("_meta", {}).get("plan_hash"),
                "fetched_at": result.get("fetched_at"),
            }, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        _trace("seal", "end", collection_id=collection_id,
               content_hash=result.get("_meta", {}).get("report_input_hash"),
               dependencies=result.get("_meta", {}).get("report_dependencies"))
        _maybe_store_macro_snapshot(result, args)
    if getattr(args, "store", True) and _HAS_STORE:
        store_mod.save_pipeline_step(
            args.symbol, "collect", _collect_pipeline_state(args, dims),
        )
    # v0.3.0 D5：原为内联块（且只写在 full 分支尾），现统一走 helper——见其说明
    _maybe_save_raw(args, result)
    return 0


def _maybe_store_macro_snapshot(result: dict, args: argparse.Namespace) -> None:
    """--with-macro 采集成功后顺带写宏观日快照（best-effort，失败不阻断）。

    与报告/采集入库同一 guard 域（--no-store / --resume 时不写）。
    """
    if not getattr(args, "with_macro", False) or not _HAS_STORE:
        return
    try:
        store_mod.save_macro_snapshot(result.get("macro_context") or {})
    except Exception as exc:
        print(f"⚠️ 宏观快照入库失败: {exc}", file=sys.stderr)


def _maybe_store_report_snapshot(
    args: argparse.Namespace, result: dict, *, resumed: bool = False
) -> None:
    """report 默认自动入库；--resume（快照已恢复）与 --no-store 跳过。

    必须在 render 之后调用：diff 渲染（_load_report_key_diff）读的是 store
    最新快照，先入库会让「相对上次调研变化」退化为自比空 diff。

    resumed 由 cmd_report 传入：仅当 --resume 实际恢复了兼容快照时为 True；
    resume 被拒（快照不兼容）后重新采集的结果仍应入库（v0.2.4 review #3）。
    """
    if not _HAS_STORE:
        return
    if resumed or not getattr(args, "store", True):
        return
    try:
        # kind='report'：与 collect 快照区分，diff 自动配对优先 collect
        # （避免同会话两行互相比较，review #9 第二轮）
        store_mod.save_collection(result, kind="report")
        print("💾 已存入持久化存储", file=sys.stderr)
    except Exception as exc:
        print(f"⚠️ 报告入库失败: {exc}", file=sys.stderr)
    _maybe_store_macro_snapshot(result, args)


def _maybe_save_raw(args: argparse.Namespace, result: dict) -> None:
    """--save-raw：存档原始采集结果（best-effort，失败不阻断）。

    v0.3.0 D5：这段原只写在 full 分支尾部（render 之后），而 insight 分支在它之前
    就 `return 0`（json / compact 出口更早）→ `--mode insight --save-raw` 被**静默
    忽略**，用户以为存了档而 archiver 从未调用。抽成 helper 并在每个出口调用，
    与 `_maybe_store_report_snapshot` 同款惯例。
    """
    if not getattr(args, "save_raw", False):
        return
    try:
        from lib.archiver import archive_collection
        filepath = archive_collection(args.symbol, result)
        if filepath:
            print(f"📦 原始数据已存档: {filepath}", file=sys.stderr)
    except Exception as exc:
        print(f"⚠️ 存档失败: {exc}", file=sys.stderr)


def _insight_snapshot_diff(symbol: str, result: dict) -> tuple[dict | None, str]:
    """Insight「本次新增发现」的数据来源：当前采集 vs store 上次快照。

    与 `_maybe_store_report_snapshot` 共用同一条时序约束——**必须在入库之前读取**，
    否则 diff 退化为自比空 diff。读取本身在 `lib.insight_model.load_snapshot_diff`
    内做 try/except 降级，此处只补 store 模块整体不可用这一种情形。
    """
    if not _HAS_STORE:
        return None, "store_unavailable"
    from lib.insight_model import load_snapshot_diff

    return load_snapshot_diff(symbol, result)


def _report_basename(result: dict, symbol: str, ts: str) -> str:
    """生成报告子目录名：{symbol}-{name}（文件名用日期，如 2026-07-05.md）。"""
    name = ""
    for dim in result.get("dimensions", []):
        if dim.get("dimension") == "basic_info":
            data = dim.get("data", {})
            if isinstance(data, dict):
                name = data.get("name", "") or data.get("股票简称", "")
            break
    safe_name = re.sub(r'[\\/:*?"<>|]', "_", name) if name else ""
    return f"{symbol}-{safe_name}" if safe_name else symbol


def _report_filepath(outdir: Path, subdir: str, ts: str,
                     stage: str | None = None) -> Path:
    """生成报告路径；full 模式以 draft/final 后缀区分产物状态。"""
    report_dir = outdir / subdir
    report_dir.mkdir(parents=True, exist_ok=True)
    suffix = f".{stage}" if stage in {"draft", "final"} else ""
    return report_dir / f"{ts}{suffix}.md"


def _html_report_path(outdir: Path, subdir: str, ts: str,
                      stage: str | None = None) -> Path:
    """T5-1（R-B2）：html 产物路径 = md 路径换 .html 后缀（同目录约定）。"""
    return _report_filepath(outdir, subdir, ts, stage).with_suffix(".html")


def _report_stage(mode: str, analysis_payload: list[dict] | None) -> str | None:
    """Full reports without completed analysis are drafts, including HTML."""
    if mode != "full":
        return None
    return "final" if analysis_payload else "draft"


def _write_analysis_sidecar(report_path: Path, analysis_payload: list[dict] | None) -> Path | None:
    """将已校验的分析段原样原子写到报告同代 sidecar。

    ``report --analysis`` 的输入可在任意路径；成品必须复制一份到与 ``.md``
    同目录、同时间戳的位置，供后续 QC 与审计追溯。临时文件与目标同目录，
    ``replace`` 在同一文件系统中为原子替换，避免中断时留下半截 JSON。
    """
    # 真值判断而非 `is not None`：空数组不携带任何分析段，正文会写「分析合成未完成」
    # （lib.analysis_status.analysis_payload_status 按空=未注入处理，insight 分支同样
    # 按真值判断）。用 `is not None` 会写出空侧车 + 正文说未注入 → 审计者按侧车回查
    # 拿到自相矛盾的产物（QC 报 sidecar-invalid 而非可操作的 missing）。
    if not analysis_payload:
        return None
    sidecar = report_path.with_suffix(".analysis.json")
    payload = json.dumps(analysis_payload, ensure_ascii=False, indent=2) + "\n"
    # A05-1 R2：原子写底层委托 lib.json_util.atomic_write_text（同目录临时文件 +
    # flush/fsync + replace + 异常清理的唯一实现）；命名/内容/失败语义不变。
    atomic_write_text(sidecar, payload)
    return sidecar


def _validated_analysis(path: Path, draft_path: Path | None = None) -> list[dict] | None:
    """校验分析协议；失败时列出全部错误，供无渲染的迭代回路使用。"""
    from lib.analysis_schema import (
        AnalysisSchemaError, load_analysis_json, missing_draft_slots, validate_sections,
    )
    try:
        payload = load_analysis_json(path)
    except AnalysisSchemaError as exc:
        print(f"❌ analysis.json 校验失败: {exc}", file=sys.stderr)
        return None
    errors = validate_sections(payload)
    if draft_path is not None:
        try:
            draft_text = draft_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"❌ 首版 MD 读取失败: {exc}", file=sys.stderr)
            return None
        errors.extend(
            f"缺少就地槽位 {slot}（首版 MD 存在对应占位）"
            for slot in missing_draft_slots(payload, draft_text)
        )
    if errors:
        print(f"❌ analysis.json 校验失败（{len(errors)} 项）:", file=sys.stderr)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
        return None
    return payload


def cmd_validate_analysis(args: argparse.Namespace) -> int:
    payload = _validated_analysis(
        Path(args.path), Path(args.draft) if args.draft else None)
    if payload is None:
        return 2
    record = None
    if getattr(args, "collection_id", None) is not None:
        record = store_mod.get_collection(args.collection_id) if _HAS_STORE else None
        symbol = record.get("symbol") if record else ""
        errors = report_snapshot.validate(record, symbol,
                                          plan_hash=_plan_hash(args, symbol=symbol) if record else None)
        if not errors:
            errors = report_snapshot.verify_facts(
                payload, report_snapshot.disclosed_view(record["raw_json"]))
        if errors:
            for error in errors:
                print(f"❌ {error}", file=sys.stderr)
            return 2
    # W1：预渲染语义一致性（情景区间/现金流同期/分部完整表/未核预期/读取证据）。
    # 有封存 collection 时核数据依赖；没有时如实标未验证，但可确定的文本/事实
    # 矛盾仍为 error → rc 2。
    if not _run_report_semantics(payload, record["raw_json"] if record else None):
        return 2
    print(f"✅ analysis.json 校验通过（{len(payload)} 段）")
    return 0


def _run_report_semantics(payload: list[dict], collection: dict | None) -> bool:
    """运行 report_semantics；error → False（调用方返回 2）。

    研究截止后才公告的财务行：先以 ``disclosed_view`` 做事实校验，防止把
    未来盈利指标与旧报告期金额拼成「最新期」。封存体不改写。
    """
    try:
        from lib.report_semantics import analyze as analyze_semantics
    except Exception as exc:  # pragma: no cover — 分发缺模块时 fail loud
        print(f"❌ report_semantics 不可用: {exc}", file=sys.stderr)
        return False
    if collection is not None:
        view = report_snapshot.disclosed_view(collection)
        if view is not collection:
            fact_errors = report_snapshot.verify_facts(payload, view)
            if fact_errors:
                print("❌ analysis facts 引用了研究截止后尚未公告的报告期:", file=sys.stderr)
                for error in fact_errors:
                    print(f"  {error}", file=sys.stderr)
                return False
    findings = analyze_semantics(payload, collection)
    errors = [f for f in findings if f.get("severity") == "error"]
    warnings = [f for f in findings if f.get("severity") == "warning"]
    for finding in errors:
        loc = f"[{finding.get('section')}]" if finding.get("section") else ""
        print(f"❌ {finding.get('rule_id')}{loc}: {finding.get('message')}", file=sys.stderr)
    for finding in warnings:
        loc = f"[{finding.get('section')}]" if finding.get("section") else ""
        print(f"⚠️ {finding.get('rule_id')}{loc}: {finding.get('message')}", file=sys.stderr)
    return not errors


def _preflight_report(args: argparse.Namespace) -> int:
    """Run the real report path in a disposable directory, then QC its actual MD."""
    if getattr(args, "collection_id", None) is None:
        print("❌ --preflight 须指定 --collection-id，避免预检与最终报告使用不同采集输入", file=sys.stderr)
        return 2
    if args.emit not in ("md", "html"):
        print("❌ --preflight 仅支持 --emit md 或 html", file=sys.stderr)
        return 2
    _trace("candidate_qc", "start", emit=args.emit)
    from report_qc import format_qc_result, qc_file

    with tempfile.TemporaryDirectory(prefix="invest-preflight-") as tmp:
        candidate_args = copy.copy(args)
        candidate_args.preflight = False
        candidate_args.outdir = str(Path(tmp) / "reports")
        candidate_args.store = False
        candidate_args.save_raw = False
        captured_stdout = io.StringIO()
        captured_stderr = io.StringIO()
        with contextlib.redirect_stdout(captured_stdout), contextlib.redirect_stderr(captured_stderr):
            status = cmd_report(candidate_args)
        if status != 0:
            print(captured_stderr.getvalue(), file=sys.stderr, end="")
            return status
        reports = list(Path(candidate_args.outdir).rglob("*.md"))
        if len(reports) != 1:
            print(f"❌ 候选报告数量异常：{len(reports)}", file=sys.stderr)
            return 2
        candidate = reports[0]
        findings = lint_mod.lint_file(candidate, profile="claude") if _HAS_LINT else []
        # 与终稿同一 canonical profile：旧实现用 qc_file 默认 precommit，会跳过
        # law6-* 等 error 级规则，预检与终稿标准不一致。
        qc = qc_file(candidate, profile="claude", fail_on="error")
        print(format_qc_result(qc), file=sys.stderr)
        for finding in findings:
            print(f"lint {finding.rule_id}: {finding.message}", file=sys.stderr)
        lint_errors = sum(1 for f in findings if f.severity == "error")
        _trace("candidate_qc", "end", qc_overall=qc.overall,
               lint_findings=len(findings), lint_errors=lint_errors)
        return 2 if qc.overall == "FAIL" or lint_errors else 0


def cmd_report(args: argparse.Namespace) -> int:
    if getattr(args, "preflight", False):
        return _preflight_report(args)
    if getattr(args, "collection_id", None) and args.resume:
        print("❌ --collection-id 与 --resume 不可同时使用", file=sys.stderr)
        return 2
    dims = _collection_dims_from_args(args)
    # P0-5: ResearchProfile 校验（fail-loud，且在采集之前——参数拼错不该先跑一遍
    # 联网采集才报错）。未传任何相关参数时 profile=None，行为与既有完全一致。
    from lib.research_profile import (
        ProfileSchemaError,
        build_profile,
        draft_profile_mismatch,
        resolve_mode,
        validate_profile,
        write_profile_sidecar,
    )
    # 产物溯源：随档案侧车落盘「本次用哪个 --mode、是显式还是默认」
    # （见 research_profile.resolve_mode 的动机说明）。
    generation = resolve_mode(args)
    profile: dict | None = None
    try:
        profile = build_profile(args)
        if profile is not None:
            profile_errors = validate_profile(profile)
            if profile_errors:
                raise ProfileSchemaError("; ".join(profile_errors[:5]))
    except ProfileSchemaError as exc:
        print(f"❌ ResearchProfile 校验失败: {exc}", file=sys.stderr)
        return 2
    if profile is not None:
        print(f"📐 研究档案已加载（{len(profile)} 字段）", file=sys.stderr)
    # 输入错误必须在 store 恢复、现场采集和渲染之前暴露。
    analysis_payload: list[dict] | None = None
    if getattr(args, "draft", None) and not getattr(args, "analysis", None):
        print("❌ --draft 须与 --analysis 合用", file=sys.stderr)
        return 2
    if getattr(args, "draft", None):
        mismatch = draft_profile_mismatch(Path(args.draft), profile)
        if mismatch:
            print(f"❌ {mismatch}", file=sys.stderr)
            return 2
    if getattr(args, "analysis", None):
        analysis_payload = _validated_analysis(
            Path(args.analysis), Path(args.draft) if getattr(args, "draft", None) else None)
        if analysis_payload is None:
            return 2
        print(f"📋 analysis.json 已加载（{len(analysis_payload)} 段）", file=sys.stderr)
    result = None
    render_view: dict | None = None  # R3 二轮：渲染派生视图（封存体不改写）
    resumed_from_store = False  # 仅「恢复成功且兼容」为 True；被拒后重新采集仍须入库
    fixed_input = getattr(args, "collection_id", None) is not None
    if fixed_input:
        result = _load_fixed_collection(args)
        if result is None:
            return 2
        if analysis_payload:
            fact_errors = report_snapshot.verify_facts(
                analysis_payload, report_snapshot.disclosed_view(result))
            if fact_errors:
                print("❌ analysis facts 与固定快照不一致:", file=sys.stderr)
                for error in fact_errors:
                    print(f"  {error}", file=sys.stderr)
                return 2
        resumed_from_store = True
        # 合成前可见性（§3.3-3/4）：首版渲染或带 --draft 的渲染时给出可引用字段、
        # 数据窗口与写作约束；最终成品渲染不再重复打印。仅走固定快照链（有封存输入）。
        if not analysis_payload or getattr(args, "draft", None):
            _print_writing_aids(result)
    elif args.resume and _HAS_STORE:
        progress = store_mod.get_pipeline_progress(args.symbol)
        completed_steps = [s for s, done in progress.items() if done]
        if completed_steps:
            print(f"📋 已完成步骤: {', '.join(completed_steps)}", file=sys.stderr)
        result = _try_resume_collection(args.symbol)
        if result and _resume_cache_compatible(args, dims, result):
            resumed_from_store = True
            print("♻️ 从 store 恢复上次采集结果（--resume）", file=sys.stderr)
        elif result:
            result = None
        elif progress.get("collect"):
            print(
                "⚠️ --resume: 无 store 快照可恢复（需先 `collect SYMBOL --store`）",
                file=sys.stderr,
            )
    elif args.resume:
        # review #3：store 模块不可用时 --resume 静默失效 → 显式警告
        print(
            "⚠️ --resume: store 模块不可用（导入失败），无法恢复快照，将执行全新采集",
            file=sys.stderr,
        )
    if args.deep:
        print("🔬 深度模式已启用（扩大K线范围至730日 + 行业/舆情分析）", file=sys.stderr)
    if args.with_macro:
        print("🌐 宏观数据模式已启用（中国 PMI/CPI/PPI/LPR + 全球 VIX/SOX）", file=sys.stderr)
    collected_this_report = result is None
    if collected_this_report:
        env.print_missing_token_warnings()
        warn_if_proxy_detected(probe=True)
        # 报告链采集：在装配末尾顺带补采 market_structure（采集期一次完成，
        # 渲染期不再联网补采——旧行为是渲染入口补采且不入库，连渲四次 = 四次同量联网）。
        result = collector.collect_all(args.symbol, dims, **_collect_kwargs(args),
                                       prepare_for_report=True)
    # W1：渲染前语义一致性（固定快照/实时/续跑共用）。有 collection 时可核
    # 同报告期现金流、分部完整表与已封存事实；error 不得进入渲染。
    if analysis_payload and result is not None:
        if not _run_report_semantics(analysis_payload, result):
            return 2
    # 补挂的唯一落点：采集期已在 collect_all(prepare_for_report=True) 内完成；
    # 此处只兜 `--resume` 恢复出来的旧快照（可能缺 market_structure），且自带降级、
    # 数据已在时不重复取数。封存输入不论由 ID 还是 resume 选中，均只读。
    sealed_input = report_snapshot.is_sealed(result)
    if fixed_input or sealed_input:
        # 渲染器会登记 _enhancements / 槽位消费状态；风格装配及未来的
        # 嵌套字段变更也只能作用于派生视图。无风格覆盖时同样需要深副本，
        # 原封存体留给 JSON、原始存档和持久化，不依赖存档器剥离状态键。
        render_view = copy.deepcopy(result)
        # 风格重装配只作用于渲染派生视图，JSON 始终导出与哈希自洽的封存体。
        # ID 与 resume 使用同一口径：显式 --style 优先，再回落 user_style.json，
        # 与 build_profile 的默认档案保持一致；无档案则保留封存风格。
        eff_style = getattr(args, "style", None)
        if not eff_style:
            try:
                from lib.style_match import load_style
                eff_style = load_style()
            except Exception:  # 档案不可读 → 保持封存视图
                eff_style = None
        if eff_style:
            try:
                from lib.style_match import assemble_style_match
                sm = assemble_style_match(render_view, args.symbol, style=eff_style)
                if sm is not None:
                    render_view["style_match"] = sm
            except Exception:  # 装配失败不阻断报告（同 R10 装配点）
                pass
    if resumed_from_store and not fixed_input and not sealed_input:
        # issue #35 E（2026-10-02 用户裁决）：未封存快照保留现场补采兼容路线，
        # 但必须显式提示——补采仅本次有效、不写回快照，重复渲染会重复联网。
        print(
            "⚠️ --resume: 快照未封存（非固定输入链），渲染期将按需现场补采缺失数据"
            "（仅本次、不写回快照）；如需可复现/零联网渲染，请先执行 "
            "`collect <SYMBOL> --report-ready`，再用 `--collection-id <ID>` 渲染。",
            file=sys.stderr,
        )
        _ensure_render_ready(result, args.symbol)
    # R4: 行业成功关键因素装配（未覆盖行业 → covered=False，披露移入附录「覆盖缺口」）
    if not fixed_input and not sealed_input:
        try:
            from lib.render_utils import _get_dim_data, _index_dims
            from lib.industry.base import get_success_factors
            basic = _get_dim_data(_index_dims(result), "basic_info") or {}
            industry = ""
            if isinstance(basic, dict):
                industry = str(basic.get("industry") or basic.get("行业") or "")
            factors = get_success_factors(industry)
            result["success_factors"] = {
                "industry": industry,
                "covered": bool(factors),
                "factors": factors,
            }
        except Exception:  # 装配失败不阻断报告
            result["success_factors"] = {"industry": "", "covered": False, "factors": []}
    # R12g-A: 连板触发 → 龙虎榜/涨停池采集（仅触发时执行，未触发零额外网络调用）
    if not fixed_input and not sealed_input:
        try:
            from lib.lhb import attach_limit_streak_dims
            if attach_limit_streak_dims(result, args.symbol):
                print("⚡ 近 5 日 ≥2 涨停，已附加连板结构数据（龙虎榜/涨停池）", file=sys.stderr)
        except Exception:  # 采集失败不阻断报告
            pass
    # R10/R12g-B: 风格-标的匹配三态（风格档案 + 同标的 journal Q1 代理）
    if not fixed_input and not sealed_input:
        try:
            from lib.style_match import assemble_style_match
            # C2-c：本次 --style 优先于 user_style.json——与 profile 侧车同源
            result["style_match"] = assemble_style_match(
                result, args.symbol, style=getattr(args, "style", None))
        except Exception:  # 装配失败不阻断报告
            pass
        # 恢复的快照即使在报告阶段装配本地派生字段，原始采集窗口也不延伸。
        # 只对本次新采集的结果更新终点；旧快照保留其封存时刻。
        if collected_this_report and result.get("collection_started_at"):
            result["collection_completed_at"] = datetime.now(timezone.utc).isoformat()
    # `--strict-rigor` 是**渲染期选项**，不是采集数据：写进 `_meta` 会让封存体
    # 在哈希校验之后被改写（`--emit json` 输出的载荷因此与自带哈希不自洽）。
    # 改为随渲染调用显式下传；`_meta.strict_rigor` 仍作为回退读法保留。
    strict_rigor = bool(getattr(args, "strict_rigor", False))
    # 封存输入统一走深复制的渲染视图（含本次风格重装配）；未封存路径仍
    # 使用 result 本体。`--emit json` 导出原封存体，见渲染分支。
    view = render_view if render_view is not None else result
    _warn_degraded_collection(result)
    if getattr(args, "material_gap", False):
        try:
            from lib.render_utils import format_material_gap, material_gap_report
            print(format_material_gap(material_gap_report(result)), file=sys.stderr)
        except Exception as exc:  # 缺口检查失败不阻断报告
            print(f"⚠️ material-gap 检查失败: {exc}", file=sys.stderr)
    if _no_sources_responded(result["summary"]):
        print("⚠️ 所有维度均不可用，无法生成报告", file=sys.stderr)
        return 1
    if _HAS_STORE and getattr(args, "store", True):
        store_mod.save_pipeline_step(args.symbol, "report", {"dims": dims, "mode": getattr(args, "mode", "full")})

    fmt = args.emit
    report_stage = _report_stage(getattr(args, "mode", "full"), analysis_payload)
    # Insight 是 reader-first 的独立产物：不复用 full 模式九模块渲染器，避免
    # Markdown/HTML 各自从 collection 推导一套结论。旧模式的输出契约不变。
    if getattr(args, "mode", "full") == "insight":
        from lib.insight_model import InsightSchemaError, build_report_model, write_sidecars
        from lib.render_insight import render_insight_html, render_insight_markdown
        # 必须在 _maybe_store_report_snapshot 之前读取，否则 diff 自比为空。
        key_diff, diff_reason = ((None, "fixed_snapshot") if fixed_input
                                 else _insight_snapshot_diff(args.symbol, result))
        try:
            insight_model = build_report_model(view, args.symbol, profile,
                                               key_diff=key_diff, diff_reason=diff_reason,
                                               analysis=analysis_payload)
        except InsightSchemaError as exc:
            print(f"❌ Insight 模型校验失败: {exc}", file=sys.stderr)
            return 2
        if fmt == "json":
            print(json.dumps(insight_model, ensure_ascii=False, indent=2))
            _maybe_store_report_snapshot(args, result, resumed=resumed_from_store)
            _maybe_save_raw(args, result)
            return 0
        markdown = render_insight_markdown(insight_model)
        if fmt == "compact":
            print(markdown)
            _maybe_store_report_snapshot(args, result, resumed=resumed_from_store)
            _maybe_save_raw(args, result)
            return 0
        from lib.shared_dates import shanghai_now
        timestamp = shanghai_now().strftime("%Y-%m-%d-%H-%M-%S")
        subdir = _report_basename(result, args.symbol, timestamp)
        outdir = (Path(args.outdir).resolve() if getattr(args, "outdir", None)
                  else (Path.cwd() / "reports").resolve())
        report_dir = outdir / subdir
        report_dir.mkdir(parents=True, exist_ok=True)
        mdpath = report_dir / f"{timestamp}.insight.md"
        # 分析侧车必须先于主体产物落盘：Markdown 一旦写出就「自称已注入」，
        # 侧车若后写或写失败，会留下一个声称有合成、实际无从追溯的成品
        # （P0-5：任何失败都 fail-loud，不静默降级成正常成品）。
        analysis_sidecar: Path | None = None
        # 真值判断而非 `is not None`：空数组不携带任何分析段，insight_model 会判
        # status=absent（full 的 analysis_payload_status 同样按空=未注入处理）。
        # 若此处用 `is not None`，会写出空侧车 + 登记 manifest，而报告写着「未注入」
        # ——审计者按 manifest 回查会拿到一份自相矛盾的产物。
        if analysis_payload:
            try:
                analysis_sidecar = _write_analysis_sidecar(mdpath, analysis_payload)
            except OSError as exc:
                print(f"❌ 分析侧车写入失败: {exc}", file=sys.stderr)
                return 2
        mdpath.write_text(markdown, encoding="utf-8")
        htmlpath = None
        if fmt == "html":
            htmlpath = mdpath.with_suffix(".html")
            htmlpath.write_text(render_insight_html(insight_model), encoding="utf-8")
            print(f"📄 Insight HTML 报告: {htmlpath.resolve()}", file=sys.stderr)
        sidecars = write_sidecars(mdpath, insight_model, html_path=htmlpath,
                                  analysis_path=analysis_sidecar)
        profile_sidecar = write_profile_sidecar(mdpath, profile, generation)
        print(f"📝 Insight Markdown 报告: {mdpath.resolve()}", file=sys.stderr)
        print(f"📋 Facts 侧车: {sidecars['facts'].resolve()}", file=sys.stderr)
        print(f"📋 Findings 侧车: {sidecars['insight'].resolve()}", file=sys.stderr)
        if analysis_sidecar:
            print(f"📋 分析侧车: {analysis_sidecar.resolve()}", file=sys.stderr)
        if profile_sidecar:
            print(f"📐 研究档案侧车: {profile_sidecar.resolve()}", file=sys.stderr)
        if not getattr(args, "outdir", None) and fmt == "md":
            print(markdown)
        _maybe_store_report_snapshot(args, result, resumed=resumed_from_store)
        _maybe_save_raw(args, result)
        return 0

    if fmt == "html":
        # 渲染所需字段已在上面统一补齐（补挂在获取 result 之后、两分支之前各一次），
        # 此处不再重复补采。
        # 全量审查 P0-3：伴随 .md 改九模块 v3（与 --emit md 同代）+ analysis
        # 注入——旧实现 render_report_v2（v0.1.2 旧模板）与 html 侧 v3 结构
        # 不同代，且 analysis 只进 html、md 静默缺失（同目录两代 md 产物）。
        _trace("final_render", "start", fmt="html")
        md_v2 = render.render_report_v3(
            view, args.symbol, mode=getattr(args, "mode", "full"),
            analysis=analysis_payload, profile=profile, strict_rigor=strict_rigor)
        output = render.render_html(
            view, args.symbol, mode=getattr(args, "mode", "full"),
            analysis=analysis_payload, profile=profile)
        _trace("final_render", "end", fmt="html", md_chars=len(md_v2), html_chars=len(output))
        from lib.shared_dates import shanghai_now
        now = shanghai_now()  # F2-4 口径：文件路径时间戳统一北京时间
        ts = now.strftime("%Y-%m-%d-%H-%M-%S")

        subdir = _report_basename(result, args.symbol, ts)
        # T5-1：outdir 默认与 md 分支一致（cwd/reports），落 reports/{sym}/ 约定
        outdir = Path(args.outdir).resolve() if args.outdir \
            else (Path.cwd() / "reports").resolve()
        htmlpath = _html_report_path(outdir, subdir, ts, report_stage)
        mdfile = _report_filepath(outdir, subdir, ts, report_stage)
        # 侧车必须先于主体产物落盘（同 insight 分支）：正文一旦写出就「自称已注入」，
        # 侧车后写或写失败会留下一个声称有合成、实际无从追溯的孤儿成品
        # （P0-5：任何失败都 fail-loud，不静默降级成正常成品）。
        try:
            sidecar = _write_analysis_sidecar(mdfile, analysis_payload)
            profile_sidecar = write_profile_sidecar(mdfile, profile, generation)
        except OSError as exc:
            print(f"❌ 侧车写入失败: {exc}", file=sys.stderr)
            return 2
        htmlpath.parent.mkdir(parents=True, exist_ok=True)
        htmlpath.write_text(output, encoding="utf-8")
        mdfile.write_text(md_v2, encoding="utf-8")

        print(render.render(view, args.symbol, "compact"))
        print(f"📄 HTML 报告: {htmlpath.resolve()}", file=sys.stderr)
        print(f"📝 Markdown 报告: {mdfile.resolve()}", file=sys.stderr)
        if sidecar:
            print(f"📋 分析侧车: {sidecar.resolve()}", file=sys.stderr)
        if profile_sidecar:
            print(f"📐 研究档案侧车: {profile_sidecar.resolve()}", file=sys.stderr)
        _maybe_store_report_snapshot(args, result, resumed=resumed_from_store)
        _maybe_save_raw(args, result)
        return 0

    # 补挂已收敛到「获取 result 之后」的单一落点（见上）；此处渲染函数不再联网。
    _trace("final_render", "start", fmt=fmt)
    # R3 二轮：`json` 导出必须保留**原封存体**（与 _meta.report_input_hash 自洽）；
    # 其余呈现格式走渲染派生视图。
    output = render.render(result if fmt == "json" else view, args.symbol, fmt,
                           mode=getattr(args, 'mode', 'full'),
                           attach_extras=False,
                           analysis=analysis_payload, profile=profile,
                           strict_rigor=strict_rigor)
    _trace("final_render", "end", fmt=fmt, chars=len(output))
    _maybe_store_report_snapshot(args, result, resumed=resumed_from_store)

    # v0.3.0 D5：原为内联块（且只写在 full 分支尾），现统一走 helper——见其说明
    _maybe_save_raw(args, result)

    if fmt == "md":
        # F2-4: 报告文件名时间戳显式北京时（ZoneInfo Asia/Shanghai），
        # 不再依赖机器本地时区。shared_dates 是 scripts/lib 的引导 re-export
        # 模块（lib.dates 不存在，直接 import 会 ModuleNotFoundError 崩掉
        # 整个 report --outdir 主流程）。
        from lib.shared_dates import shanghai_now
        ts = shanghai_now().strftime("%Y-%m-%d-%H-%M-%S")
        subdir = _report_basename(result, args.symbol, ts)
        # P1-2：无 --outdir 时默认落盘 ./reports/{symbol}-{name}/{ts}.md——
        # 之前静默只 stdout + 入库，用户看不到报告文件（2026-08-23 现场）。
        # 显式 --outdir 仍优先（兼容既有调用方与自定义路径）。
        outdir = (Path(args.outdir).resolve() if getattr(args, "outdir", None)
                  else (Path.cwd() / "reports").resolve())
        mdpath = _report_filepath(outdir, subdir, ts, report_stage)
        # 侧车先于正文落盘（同 insight 分支）：见 html 分支同款说明。
        try:
            sidecar = _write_analysis_sidecar(mdpath, analysis_payload)
            profile_sidecar = write_profile_sidecar(mdpath, profile, generation)
        except OSError as exc:
            print(f"❌ 侧车写入失败: {exc}", file=sys.stderr)
            return 2
        mdpath.write_text(output, encoding="utf-8")
        print(f"📝 Markdown 报告: {mdpath.resolve()}", file=sys.stderr)
        if sidecar:
            print(f"📋 分析侧车: {sidecar.resolve()}", file=sys.stderr)
        if profile_sidecar:
            print(f"📐 研究档案侧车: {profile_sidecar.resolve()}", file=sys.stderr)
        if not getattr(args, "outdir", None):
            print(output)  # 默认路径下保留 stdout 契约（skill 流程读 stdout）
        return 0

    print(output)
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    env.print_missing_token_warnings()
    warn_if_proxy_detected(probe=True)
    ra = collector.collect_all(args.symbol_a,
                               force_sector_sync=getattr(args, "force_sector_sync", False))
    rb = collector.collect_all(args.symbol_b,
                               force_sector_sync=getattr(args, "force_sector_sync", False))
    da = {d["dimension"]: d for d in ra["dimensions"]}
    db = {d["dimension"]: d for d in rb["dimensions"]}
    lines = [f"# 对比: {args.symbol_a} vs {args.symbol_b}", ""]
    for dn in sorted(set(list(da.keys()) + list(db.keys()))):
        lines.append(f"## {da.get(dn, db.get(dn, {})).get('display', dn)}\n")
        if dn == "financials":
            lines.append("| 期间 | 标的A ROE | 标的B ROE | 标的A EPS | 标的B EPS |\n|------|-----------|-----------|-----------|-----------|")
            ra_ = {r["end_date"]: r for r in (da.get(dn, {}).get("data") or [])}
            rb_ = {r["end_date"]: r for r in (db.get(dn, {}).get("data") or [])}
            for d in sorted(set(list(ra_.keys()) + list(rb_.keys())), reverse=True)[:8]:
                lines.append(f"| {d} | {ra_.get(d,{}).get('roe','-')}% | {rb_.get(d,{}).get('roe','-')}% | {ra_.get(d,{}).get('eps','-')} | {rb_.get(d,{}).get('eps','-')} |")
            lines.append("")
    print("\n".join(lines))
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    warn_if_proxy_detected(probe=True)
    d = env.diagnose()
    if args.json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 0
    proxy_hint = ""
    if d.get("proxy_detected"):
        if d.get("proxy_bypass_effective") and not d.get("proxy_user_action_needed"):
            proxy_hint = "代理环境: 已检测 — 采集器已自动绕过 HTTP 代理\n"
        elif d.get("proxy_hint_kind") == "tun_or_cdn":
            proxy_hint = (
                "代理环境: 已检测 — 已自动绕过 HTTP 代理，但东方财富 push2 接口不可达"
                "（可能为 TUN 劫持或 CDN 限制）\n"
            )
        elif d.get("proxy_user_action_needed"):
            proxy_hint = "代理环境: 已检测 — 无法自动绕过，请配置 Clash DIRECT 规则\n"
            if d.get("clash_rules_hint"):
                proxy_hint += f"\n{d['clash_rules_hint']}\n"
        else:
            proxy_hint = "代理环境: 已检测\n"
    print(f"=== 数据源诊断 ===\n配置: {d['config_source']}\n{proxy_hint}可用: {d['available_count']}/{d['total_count']}\n")
    for s, a in d["sources"].items():
        if isinstance(a, dict):
            em = a
            icon = "✅" if em.get("reachable") else "❌"
            detail = f" (HTTP {em.get('http_status') or 'N/A'})" if em.get("error") else ""
            print(f"  {icon} {s}{detail}")
            if em.get("error"):
                from lib.render import sanitize_error
                print(f"      ↳ {sanitize_error(em['error'], 80)}")
        else:
            print(f"  {'✅' if a else '❌'} {s}")
    print()
    return 0 if d["available_count"] > 0 else 1


def cmd_store(args: argparse.Namespace) -> int:
    if not _HAS_STORE:
        print("⚠️ store 模块不可用", file=sys.stderr)
        return 1
    if args.action == "list":
        from lib.shared_dates import fmt_fetched_at  # P2-2 收尾：UTC → 北京时间+(北京时间)，同采集时间标注口径
        for r in store_mod.list_collections(20):
            print(f"  #{r['id']}: {r['symbol']} | {fmt_fetched_at(r.get('fetched_at',''))} | {r.get('dimensions_ok','?')}/{r.get('dimensions_total','?')}")
        return 0
    if args.action == "stats":
        for k, v in store_mod.get_stats().items():
            print(f"  {k}: {v}")
        return 0
    if args.action == "clear":
        store_mod.clear_all()
        print("✅ 已清空")
        return 0
    if args.action == "valuations":
        sym = args.symbol.strip() if args.symbol else None
        rows = store_mod.list_valuations(symbol=sym, limit=20)
        if not rows:
            print("  (暂无估值记录)")
            return 0
        print(f"  {'ID':<5} {'symbol':<8} {'日期':<20} {'价格':>8} {'TTM PE':>8} {'PB':>7} {'中性区间':>16}")
        print(f"  {'─' * 5} {'─' * 8} {'─' * 20} {'─' * 8} {'─' * 8} {'─' * 7} {'─' * 16}")
        for r in rows:
            base_lo = f"{r.get('base_low', 0):.0f}" if r.get("base_low") is not None else "?"
            base_hi = f"{r.get('base_high', 0):.0f}" if r.get("base_high") is not None else "?"
            print(f"  {r['id']:<5} {r['symbol']:<8} {r.get('created_at', '')[:19]:<20} "
                  f"{r.get('price', 0) or 0:>8.2f} {r.get('ttm_pe', 0) or 0:>8.1f} "
                  f"{r.get('pb', 0) or 0:>7.2f} {base_lo}~{base_hi}")
        return 0
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    """生成采集计划并输出 JSON。"""
    if not _HAS_PLANNER:
        print("⚠️ planner 模块不可用", file=sys.stderr)
        return 1
    plan = planner_mod.generate_plan(args.symbol, args.intent,
                                     mode=getattr(args, "mode", None) or "full")
    if args.emit == "json":
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        if _HAS_STORE:
            store_mod.save_pipeline_step(args.symbol, "plan", plan.to_dict())
        return 0
    return 1


def cmd_evidence(args: argparse.Namespace) -> int:
    """生成结构化证据表。"""
    if not _HAS_EVIDENCE:
        print("⚠️ evidence 模块不可用", file=sys.stderr)
        return 1
    if not getattr(args, "collection_id", None):
        env.print_missing_token_warnings()
    # 与 cmd_collect 的 save_pipeline_step 同口径：--with-macro 会补 kline，
    # 否则 `_resume_cache_compatible` 会判「维度不一致」而静默转现场重采（吃回 F2-3）。
    dims = _collection_dims_from_args(args)
    # F2-3: --from-store 复用 collect 快照（兼容性校验同 --resume），
    # 避免 evidence 与 collect 双重现场采集（实测两轮合计 ~2 倍网络负载）。
    result: dict | None = None
    if getattr(args, "collection_id", None) is not None:
        result = _load_fixed_collection(args)
        if result is None:
            return 2
    elif getattr(args, "from_store", False) and _HAS_STORE:
        cached = _try_resume_collection(args.symbol)
        if cached and _resume_cache_compatible(args, dims, cached):
            print("♻️ 复用 store 采集快照（--from-store），跳过现场采集", file=sys.stderr)
            result = cached
    if result is None:
        result = collector.collect_all(args.symbol, dims, **_collect_kwargs(args))
    _warn_degraded_collection(result)
    if _no_sources_responded(result["summary"]):
        print("⚠️ 所有维度均不可用，无法生成证据表", file=sys.stderr)
        return 1
    rows = evidence_mod.build_evidence_table(result["dimensions"])
    output = evidence_mod.render_evidence_table(rows, args.emit)
    print(output)
    if _HAS_STORE:
        store_mod.save_pipeline_step(args.symbol, "evidence", {"dims": dims})
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    """中间分析步骤。采集数据并输出结构化分析 JSON。

    v0.1.5 中为占位实现：输出采集 + 证据表 + 可信度评分的综合 JSON。
    完整分析由 Claude 在 Skill 调用时完成。
    """

    # 采集或加载
    if args.input:
        try:
            with open(args.input, "r", encoding="utf-8") as f:
                result = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            print(f"❌ 无法读取输入文件: {exc}", file=sys.stderr)
            return 1
    else:
        dims = _apply_deep_dims(list(_DEFAULT_DIMS), getattr(args, "deep", False))
        result = collector.collect_all(args.symbol, dims, **_collect_kwargs(args))

    if _no_sources_responded(result.get("summary")):
        print("⚠️ 所有维度均不可用", file=sys.stderr)
        return 1

    _warn_degraded_collection(result)
    _ensure_render_ready(result, args.symbol)

    cred = result.get("credibility", {})
    # 构建分析输出（保留 dimensions + 渲染快照供 synthesize --input 离线使用）
    analysis = {
        "symbol": args.symbol,
        "analyzed_at": result.get("fetched_at", ""),
        "fetched_at": result.get("fetched_at", ""),
        "dimensions": result.get("dimensions", []),
        "summary": result.get("summary", {}),
        "evidence_table": None,
        "credibility": cred,
        "credibility_scores": cred,
        "fusion": result.get("fusion", {}),
        "macro_context": result.get("macro_context", {}),
        "chain_context": result.get("chain_context", {}),
        "market_structure": result.get("market_structure"),
        "industry_peers": result.get("industry_peers"),
        "pe_band": result.get("pe_band"),
    }
    if result.get("phase2_extras_errors"):
        analysis["phase2_extras_errors"] = result["phase2_extras_errors"]

    # 证据表
    if _HAS_EVIDENCE:
        try:
            rows = evidence_mod.build_evidence_table(result["dimensions"])
            analysis["evidence_table"] = [
                {"dimension": r.dimension, "channel": r.channel,
                 "value": r.value_summary, "confidence": r.confidence,
                 "cross_validation": r.cross_validation}
                for r in rows
            ]
        except Exception as exc:
            print(f"⚠️ 证据表构建失败: {exc}", file=sys.stderr)

    # Fusion 结果（collect_all 已序列化为 dict）
    if result.get("fusion"):
        analysis["fusion"] = result["fusion"]

    if args.emit == "md" and _HAS_EVIDENCE and analysis.get("evidence_table"):
        print(evidence_mod.render_evidence_table(
            evidence_mod.build_evidence_table(result["dimensions"]), "md",
        ))
        if _HAS_STORE:
            store_mod.save_pipeline_step(args.symbol, "analyze", {"emit": "md"})
        return 0

    from lib.json_util import dumps_json
    print(dumps_json(analysis))
    if _HAS_STORE:
        store_mod.save_pipeline_step(args.symbol, "analyze", {"emit": args.emit})
    return 0


def cmd_synthesize(args: argparse.Namespace) -> int:
    """合成最终研究报告。

    若提供 --input（analyze 输出 JSON），从中恢复采集结果并渲染报告。
  否则等同于 report（现场采集+渲染）。
    """

    if args.input:
        if getattr(args, "mode", "full") == "insight":
            print(
                "❌ synthesize --input 尚不生成 Insight 同代 sidecar；请使用 "
                "`report SYMBOL --mode insight` 以保持 Facts/Findings 契约。",
                file=sys.stderr,
            )
            return 2
        try:
            with open(args.input, "r", encoding="utf-8") as f:
                analysis = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"❌ 无法读取分析文件: {exc}", file=sys.stderr)
            return 1
        # analyze 输出不含完整 dimensions 时回退现场采集
        if analysis.get("dimensions"):
            result = _normalize_collection_for_render(analysis)
            attach_extras = (not report_snapshot.is_sealed(result)
                             and not result.get("market_structure"))
        else:
            print(
                "ⓘ analyze 输出缺少 dimensions，将补充现场采集",
                file=sys.stderr,
            )
            dims = _apply_deep_dims(list(_DEFAULT_DIMS), getattr(args, "deep", False))
            result = collector.collect_all(
                args.symbol, dims, **_collect_kwargs(args),
            )
            result = _normalize_collection_for_render({
                **result,
                "credibility": analysis.get(
                    "credibility_scores", result.get("credibility", {}),
                ),
                "fusion": analysis.get("fusion", result.get("fusion", {})),
                "macro_context": analysis.get("macro_context", {}),
                "chain_context": analysis.get("chain_context", {}),
            })
            attach_extras = True

        fmt = args.emit if args.emit != "json" else "md"
        output = render.render(
            result, args.symbol, fmt,
            mode=getattr(args, "mode", "full"),
            attach_extras=attach_extras,
        )
        if fmt == "md" and args.outdir:
            from lib.shared_dates import shanghai_now
            ts = shanghai_now().strftime("%Y-%m-%d-%H-%M-%S")
            subdir = _report_basename(result, args.symbol, ts)
            outdir = Path(args.outdir).resolve()
            mdpath = _report_filepath(outdir, subdir, ts)
            mdpath.write_text(output, encoding="utf-8")
            print(f"📝 Markdown 报告: {mdpath.resolve()}", file=sys.stderr)
            return 0
        print(output)
        return 0

    # 无 --input 时委托 cmd_report（dims 由 parser 默认 _CLI_DEFAULT_DIMS）
    if not hasattr(args, "with_macro"):
        args.with_macro = False
    if not hasattr(args, "deep"):
        args.deep = False

    return cmd_report(args)


def cmd_peer(args: argparse.Namespace) -> int:
    """行业横向对比 CLI：输出 Markdown 对比表。"""
    env.print_missing_token_warnings()
    try:
        result = collector.collect_peer_comparison(
            args.symbol, top_n=args.top, sort_by=args.sort_by,
        )
    except Exception as exc:
        print(f"❌ 同行对比采集失败: {exc}", file=sys.stderr)
        return 1

    if result.get("error"):
        print(f"❌ {result['error']}", file=sys.stderr)
        return 1

    peers = result.get("peers", [])
    target = result.get("target")
    industry_name = result.get("industry_name", "")
    peer_source = result.get("peer_source", "")
    sort_by = result.get("sort_by", "market_cap")

    target_name = target.get("name", "") if target else ""

    lines = [f"## 行业横向对比: {args.symbol} {target_name}"]
    if industry_name:
        lines.append(f"\n行业: {industry_name}")
    lines.append("")

    # 排序标签
    sort_labels_map = {
        "market_cap": "总市值", "revenue": "营收增速", "roe": "ROE",
    }
    sort_label = sort_labels_map.get(sort_by, sort_by)

    # Markdown 表头
    lines.append(
        "| 排名 | 代码 | 名称 | 总市值(亿) | PE(TTM) | PB | ROE(%) | 营收增速(%) |"
    )
    lines.append(
        "|------|------|------|-----------|---------|-----|--------|------------|"
    )

    sort_field_map = {
        "market_cap": "total_mv",
        "revenue": "revenue_yoy",
        "roe": "roe",
    }
    sf = sort_field_map.get(sort_by, "total_mv")

    def _fmt_row(code: str, name: str, entry: dict, bold: bool = False) -> str:
        """Format a single table row."""
        mv = entry.get("total_mv")
        pe = entry.get("pe_ttm")
        pb = entry.get("pb")
        roe = entry.get("roe")
        rev = entry.get("revenue_yoy")

        mv_s = f"{mv:.1f}" if mv is not None else "-"
        pe_s = f"{pe:.1f}" if pe is not None else "-"
        pb_s = f"{pb:.2f}" if pb is not None else "-"
        roe_s = f"{roe:.1f}" if roe is not None else "-"
        rev_s = f"{rev:+.1f}" if rev is not None else "-"

        if bold:
            code = f"**{code}**"
            name = f"**{name}**"
        return f"{code} | {name} | {mv_s} | {pe_s} | {pb_s} | {roe_s} | {rev_s} |"

    target_code = (target or {}).get("symbol", "")
    all_entries: list[dict] = []
    if target:
        all_entries.append(target)
    for p in peers:
        if target_code and p.get("symbol") == target_code:
            continue
        all_entries.append(p)

    ranked = sorted(
        all_entries, key=lambda p: (p.get(sf) is None, -(p.get(sf) or 0)),
    )

    for rank, entry in enumerate(ranked, start=1):
        code = entry.get("symbol", "")
        name = entry.get("name", "")
        is_target = bool(target_code and code == target_code)
        lines.append(f"| {rank} | {_fmt_row(code, name, entry, bold=is_target)}")

    lines.append("")

    # 数据来源标注
    source_labels = {
        "tushare_sw_member_all": (
            "Tushare index_member_all（申万成分整表，需2000+积分）"
        ),
        "tushare_5000": "Tushare index_member（申万L3，需5000+积分）",
        "tushare_2000": (
            "Tushare stock_basic（申万粗分类，需2000+积分）"
        ),
        "akshare_fallback": (
            "akshare 东方财富行业板块"
            " [⚠️ 非申万 L3 精确成分，仅供参考]"
        ),
    }
    source_note = source_labels.get(peer_source, peer_source)
    lines.append(f"> 数据来源: {source_note}")
    lines.append(
        f"> 排序: {sort_label}降序 | "
        f"共 {len(ranked)} 行（含标的）",
    )

    print("\n".join(lines))
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    """对比同一股票两次快照的变化。"""
    if not _HAS_STORE:
        print("⚠️ store 模块不可用，diff 功能无法执行", file=sys.stderr)
        return 1

    # 参数校验
    partial_ids = (args.from_id is not None) != (args.to_id is not None)
    if partial_ids:
        print("❌ --from 和 --to 必须同时指定，或都不指定（使用自动最近两次）",
              file=sys.stderr)
        return 1

    if args.from_id is not None and args.to_id is not None:
        old = store_mod.get_collection(args.from_id)
        new = store_mod.get_collection(args.to_id)
        if old is None:
            print(f"❌ 快照 #{args.from_id} 不存在", file=sys.stderr)
            return 1
        if new is None:
            print(f"❌ 快照 #{args.to_id} 不存在", file=sys.stderr)
            return 1
        # 校验 symbol 一致性
        old_sym = (old.get("raw_json") or old).get("symbol", "")
        new_sym = (new.get("raw_json") or new).get("symbol", "")
        if old_sym != args.symbol or new_sym != args.symbol:
            print(f"⚠️ 快照 symbol 不匹配: #{args.from_id}={old_sym}, #{args.to_id}={new_sym}, CLI={args.symbol}",
                  file=sys.stderr)
        # 确保 old 早于 new
        if (old.get("fetched_at", "") > new.get("fetched_at", "")):
            old, new = new, old
            print(f"ⓘ 已自动交换顺序（#{args.to_id} → #{args.from_id}）", file=sys.stderr)
    else:
        pair = store_mod.get_latest_two(args.symbol)
        if pair is None:
            print(f"❌ {args.symbol} 至少需要 2 次 --store 采集才能 diff（当前不足）", file=sys.stderr)
            return 1
        old, new = pair

    diff_result = store_mod.diff_collections(old, new)
    key_diff = store_mod.diff_key_snapshots(old, new)
    diff_result["key_changes"] = key_diff

    # 数据源变化检测（基于 manifest 指纹，向后兼容）
    manifest_diff = _compare_store_manifests(old, new)
    diff_result["source_changes"] = manifest_diff

    if args.emit == "json":
        from lib.json_util import dumps_json
        print(dumps_json(diff_result))
        return 0

    if args.emit == "md":
        _print_diff_text(key_diff, diff_result)
        return 0

    _print_diff_text(key_diff, diff_result)
    return 0


def _unwrap_raw(raw: dict) -> dict:
    """从 store 记录中提取 raw_json（兼容两种结构）。"""
    r = raw.get("raw_json")
    if isinstance(r, dict):
        return r
    if "dimensions" in raw:
        return raw
    return {}


def _compare_store_manifests(old: dict, new: dict) -> dict | None:
    """对比两次 store 记录的 manifest，返回源级变化摘要。

    向后兼容：旧版无 manifest 的快照返回 None。
    """
    old_raw = _unwrap_raw(old)
    new_raw = _unwrap_raw(new)
    old_manifest = old_raw.get("_meta", {}).get("manifest")
    new_manifest = new_raw.get("_meta", {}).get("manifest")
    if not old_manifest or not new_manifest:
        return None
    try:
        from lib.manifest import compare_manifests
        return compare_manifests(old_manifest, new_manifest)
    except Exception as exc:
        print(f"⚠️ manifest 对比失败: {exc}", file=sys.stderr)
        return None


def _print_source_changes(manifest_diff: dict | None) -> bool:
    """输出数据源变化摘要，返回是否有变化输出。"""
    if manifest_diff is None:
        return False

    added = manifest_diff.get("sources_added", [])
    removed = manifest_diff.get("sources_removed", [])
    changed = manifest_diff.get("sources_changed", [])
    status_changes = manifest_diff.get("status_changes", [])

    if not (added or removed or changed or status_changes):
        return False

    print("## 数据源变化")
    print()
    if added:
        print(f"- 新增源: {', '.join(added)}")
    if removed:
        print(f"- 移除源: {', '.join(removed)}")
    for sc in status_changes:
        print(f"- 状态变化: {sc['source']}: {sc['from']} → {sc['to']}")
    for sc in changed:
        parts = [f"{sc['source']}"]
        if sc.get("fields_added"):
            parts.append(f"新增字段: {', '.join(sc['fields_added'])}")
        if sc.get("fields_removed"):
            parts.append(f"移除字段: {', '.join(sc['fields_removed'])}")
        if sc.get("row_count"):
            rc = sc["row_count"]
            parts.append(f"行数: {rc['from']} → {rc['to']}")
        if sc.get("date_range"):
            dr = sc["date_range"]
            parts.append(f"日期范围: {dr['from']} → {dr['to']}")
        print(f"- 字段变化: {' | '.join(parts)}")
    print()
    return True


_CATEGORY_LABELS = {
    "valuation": "估值",
    "financials": "财务",
    "capital_flow": "资金",
    "technical": "技术",
    "risk": "风险",
}


def _category_label(cat: str) -> str:
    if _HAS_STORE:
        from lib.store import CATEGORY_LABELS
        return CATEGORY_LABELS.get(cat, cat)
    return _CATEGORY_LABELS.get(cat, cat)


def _diff_interval_str(old_at: str, new_at: str) -> str:
    old_s, new_s = old_at[:19], new_at[:19]
    try:
        old_dt = datetime.fromisoformat(old_s.replace("Z", "+00:00"))
        new_dt = datetime.fromisoformat(new_s.replace("Z", "+00:00"))
        days = (new_dt - old_dt).days
        return f" ({days}天)"
    except (ValueError, TypeError):
        return ""


def _print_key_changes(key_diff: dict) -> bool:
    """输出关键字段变化摘要，返回是否有变化。"""
    categories = key_diff.get("categories") or {}
    if not categories:
        return False
    print("## 关键字段变化")
    print()
    for cat, items in categories.items():
        label = _category_label(cat)
        print(f"### {label}")
        for item in items:
            field = item.get("field", "?")
            old_v, new_v = item.get("old"), item.get("new")
            pct = item.get("pct")
            pct_str = f" ({pct:+.1f}%)" if pct is not None else ""
            print(f"- {field}: {old_v} → {new_v}{pct_str}")
        print()
    return True


def _print_diff_events(key_diff: dict) -> None:
    """输出事件变化摘要。"""
    events_diff = key_diff.get("events")
    if not events_diff:
        return
    count_change = events_diff.get("count_change", 0)
    new_types = events_diff.get("new_types", [])
    removed_types = events_diff.get("removed_types", [])
    window_changed = events_diff.get("window_days_changed")

    parts: list[str] = []
    if window_changed:
        parts.append(
            f"事件窗口: {window_changed.get('old')}日 → {window_changed.get('new')}日",
        )
    if count_change != 0:
        sign = "+" if count_change > 0 else ""
        parts.append(f"事件数量变化: {sign}{count_change}")
    if new_types:
        parts.append(f"新增类型: {', '.join(new_types)}")
    if removed_types:
        parts.append(f"消失类型: {', '.join(removed_types)}")
    low_signal = events_diff.get("low_signal_change")
    if isinstance(low_signal, dict) and low_signal:
        # 两桶语义不同（源标注程序性 vs 源未分类），分列而非只报合计
        from lib.store import LOW_SIGNAL_DIFF_LABELS

        parts.append("低信号变化: " + "、".join(
            f"{LOW_SIGNAL_DIFF_LABELS.get(k, k)} {v:+d}" for k, v in low_signal.items()))
    if events_diff.get("types_incomparable"):
        reason = events_diff.get("incomparable_reason")
        if reason == "events_data_missing":
            parts.append("（其中一次采集没有事件数据，本次未比较事件数量与类型）")
        elif reason == "window_changed":
            parts.append("（事件窗口不同，本次未比较事件数量、类型与低信号计数）")
        elif reason == "type_ranking_truncated":
            parts.append("（事件类型榜单仅保留前 5，本次未比较类型集合）")
        else:
            parts.append("（旧快照 top_types 口径不同，本次未比较类型集合）")

    if parts:
        print("## 事件变化")
        print()
        for p in parts:
            print(f"- {p}")
        print()


def _print_diff_text(key_diff: dict, diff: dict) -> None:
    """diff 文本输出（按类别分组）。

    md 与 compact 两个 --emit 选项共用同一输出（历史实现 _print_diff_md /
    _print_diff_compact 函数体逐字节相同，已合并）；json 走独立分支。
    """
    old_at = key_diff.get("old_at", diff.get("old_at", ""))[:19]
    new_at = key_diff.get("new_at", diff.get("new_at", ""))[:19]
    interval = _diff_interval_str(old_at, new_at)
    symbol = key_diff.get("symbol", diff.get("symbol", "?"))

    print(f"# {symbol} 变化摘要")
    print(f"采集间隔: {old_at} → {new_at}{interval}")
    print()

    if not _print_key_changes(key_diff):
        print("关键字段无显著变化。")
        print()

    _print_diff_events(key_diff)

    _print_source_changes(diff.get("source_changes"))

    _print_diff_dimension_supplement(diff)


def _print_diff_dimension_supplement(diff: dict) -> None:
    """维度级 diff 补充输出。"""
    changed = diff.get("changed", [])
    if changed:
        print("## 维度级变化（补充）")
        print()
        # 按维度分组
        by_dim: dict[str, list[dict]] = {}
        for c in changed:
            dim = c["path"].split(".")[0]
            by_dim.setdefault(dim, []).append(c)

        for dim, items in sorted(by_dim.items()):
            display = dim
            print(f"### {display}")
            for item in items:
                field = item["path"].split(".", 1)[1] if "." in item["path"] else item["path"]
                old_v = item.get("old")
                new_v = item.get("new")
                if old_v is None and new_v is None:
                    # 描述型变更（如新增记录数）
                    desc = item.get("description", "")
                    if desc:
                        print(f"- {field}: {desc}")
                    continue
                pct = item.get("pct")
                pct_str = f" ({pct:+.1f}%)" if pct is not None else ""
                print(f"- {field}: {old_v} → {new_v}{pct_str}")
            print()

    unchanged = diff.get("unchanged", [])
    if unchanged:
        print("## 未变化")
        for dim in unchanged[:10]:
            print(f"- {dim}")
        if len(unchanged) > 10:
            print(f"  ... 共 {len(unchanged)} 个维度")
        print()

    skipped = diff.get("skipped", [])
    if skipped:
        print("## 跳过")
        for s in skipped:
            print(f"- {s.get('dimension', '?')}: {s.get('reason', '?')}")
        print()


def _watchlist_get_result(symbol: str, *, force_sector_sync: bool = False) -> dict:
    """优先读 store 最新快照，否则现场采集（结果自动入库，第三采集入口接入默认落库）。

    全维度失败（_no_sources_responded）不入库——与 cmd_collect/cmd_report
    同守卫，避免空快照被 list_collections 永久复用（review #5 第二轮）。
    """
    if _HAS_STORE:
        rows = store_mod.list_collections(limit=1, symbol=symbol)
        if rows:
            rec = store_mod.get_collection(rows[0]["id"])
            if rec and rec.get("raw_json"):
                return rec["raw_json"]
    result = collector.collect_all(symbol, force_sector_sync=force_sector_sync)
    if _HAS_STORE:
        if _no_sources_responded(result.get("summary")):
            print(
                f"⚠️ {symbol} 全部数据源不可用，快照未入库（请运行 diagnose）",
                file=sys.stderr,
            )
            return result
        try:
            store_mod.save_collection(result)
        except Exception as exc:
            print(f"⚠️ 快照入库失败（{symbol}）: {exc}", file=sys.stderr)
    return result


def _watchlist_summary_fields(result: dict) -> dict:
    dims = {d["dimension"]: d for d in result.get("dimensions", [])}
    name = ""
    bi = dims.get("basic_info", {}).get("data", {})
    if isinstance(bi, dict):
        name = bi.get("name") or bi.get("股票简称") or ""
    price, change_pct = None, None
    quote = dims.get("quote", {}).get("data", {})
    if isinstance(quote, dict):
        price = quote.get("price") or quote.get("close")
        change_pct = quote.get("change_pct")
    pe_pct = pb_pct = None
    if _HAS_STORE:
        val = store_mod.extract_key_snapshot(result).get("valuation", {})
        pe_pct, pb_pct = val.get("pe_pct"), val.get("pb_pct")
    return {"name": name, "price": price, "change_pct": change_pct,
            "pe_pct": pe_pct, "pb_pct": pb_pct}


def _watchlist_key_changes_lines(key_diff: dict) -> list[str]:
    if _HAS_STORE:
        from lib.store import format_key_diff_markdown_lines
        return format_key_diff_markdown_lines(key_diff)
    categories = key_diff.get("categories") or {}
    if not categories:
        return ["- 关键字段无显著变化"]
    lines: list[str] = []
    for cat, items in categories.items():
        label = _category_label(cat)
        for item in items:
            field = item.get("field", "?")
            old_v, new_v = item.get("old"), item.get("new")
            pct = item.get("pct")
            pct_str = f" ({pct:+.1f}%)" if pct is not None else ""
            lines.append(f"- **{label}** {field}: {old_v} → {new_v}{pct_str}")
    return lines


def _watchlist_needs_live_collect(symbols: list[str]) -> bool:
    """是否有标的缺少 store 快照、将触发现场采集。"""
    if not _HAS_STORE:
        return True
    for sym in symbols:
        if not store_mod.list_collections(limit=1, symbol=sym):
            return True
    return False


def _watchlist_symbol_section(symbol: str, *, force_sector_sync: bool = False) -> list[str]:
    result = _watchlist_get_result(symbol, force_sector_sync=force_sector_sync)
    info = _watchlist_summary_fields(result)
    title = f"## {symbol}"
    if info["name"]:
        title += f" {info['name']}"
    lines = [title, ""]
    if info["name"]:
        lines.append(f"- **名称:** {info['name']}")
    if info["price"] is not None:
        chg_s = f" ({info['change_pct']:+.2f}%)" if info["change_pct"] is not None else ""
        lines.append(f"- **最新价:** {info['price']}{chg_s}")
    if info["pe_pct"] is not None:
        lines.append(f"- **PE 历史分位:** {info['pe_pct']:.1f}%")
    if info["pb_pct"] is not None:
        lines.append(f"- **PB 历史分位:** {info['pb_pct']:.1f}%")
    if _HAS_STORE:
        pair = store_mod.get_latest_two(symbol)
        if pair:
            old, new = pair
            key_diff = store_mod.diff_key_snapshots(old, new)
            old_at = key_diff.get("old_at", "")[:19]
            new_at = key_diff.get("new_at", "")[:19]
            interval = _diff_interval_str(old_at, new_at)
            lines.extend(["", f"### 相对上次快照变化 ({old_at} → {new_at}{interval})", ""])
            lines.extend(_watchlist_key_changes_lines(key_diff))
    lines.append("")
    return lines


def cmd_watchlist(args: argparse.Namespace) -> int:
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if len(symbols) < 2:
        print("❌ watchlist 至少需要 2 只标的（逗号分隔）", file=sys.stderr)
        return 1
    warn_if_proxy_detected(probe=True)
    today = datetime.now().strftime("%Y-%m-%d")
    body: list[str] = [f"# 观察列表摘要 — {today}", "", f"> 共 {len(symbols)} 只标的"]
    if _watchlist_needs_live_collect(symbols):
        body.append(
            "> ⚠️ 部分标的缺少历史快照，将触发现场采集（较慢）；"
            "采集结果会自动入库，下次直接复用。"
        )
    body.append("")
    failures = 0
    for sym in symbols:
        try:
            body.extend(_watchlist_symbol_section(
                sym, force_sector_sync=getattr(args, "force_sector_sync", False)))
        except Exception as exc:
            failures += 1
            body.extend([f"## {sym} ❌ 采集失败", "", f"> {exc}", ""])
    output = "\n".join(body).rstrip() + "\n"
    if args.outdir:
        outdir = Path(args.outdir).resolve()
        outdir.mkdir(parents=True, exist_ok=True)
        mdpath = outdir / f"watchlist_{today}.md"
        mdpath.write_text(output, encoding="utf-8")
        print(f"📝 Watchlist: {mdpath.resolve()}", file=sys.stderr)
        if failures:
            print(f"⚠️ {failures}/{len(symbols)} 只标的采集失败", file=sys.stderr)
        return 1 if failures == len(symbols) else 0
    print(output, end="")
    return 1 if failures == len(symbols) else 0


def cmd_lint(args: argparse.Namespace) -> int:
    """合规扫描入口。"""
    if not _HAS_LINT:
        print("❌ lint 模块不可用（lib/lint.py 缺失）", file=sys.stderr)
        return 1

    target = Path(args.target)

    if not target.exists():
        print(f"❌ 目标不存在: {target}", file=sys.stderr)
        return 1

    if target.is_file():
        try:
            findings = lint_mod.lint_file(target, profile=args.profile)
        except lint_mod.RulesLoadError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        exit_code = lint_mod.print_results(target.name, findings, fail_on=args.fail_on)
        return exit_code

    if target.is_dir():
        try:
            results = lint_mod.lint_directory(target, profile=args.profile)
        except lint_mod.RulesLoadError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        if not results:
            return 0
        total_blocking = 0
        for fname, findings in results.items():
            lint_mod.print_results(fname, findings, fail_on=args.fail_on)
            total_blocking += lint_mod._count_by_severity(findings, args.fail_on)
        # 全局汇总
        print("---")
        blocking_files = sum(
            1 for findings in results.values()
            if lint_mod._count_by_severity(findings, args.fail_on) > 0
        )
        label = {"warning": "违规（含警告）", "error": "错误"}.get(args.fail_on, "违规")
        print(f"共扫描 {len(results)} 个文件，{blocking_files} 个文件存在{label}")
        return 1 if total_blocking > 0 else 0

    return 0


def cmd_qc_report(args: argparse.Namespace) -> int:
    """统一 QC 入口——与第 0 层准出（skills/lib/report_qc.py）同实现。

    v0.3.0 A3：此前这里走 `lib.report_qc`，而 `lib` 在本进程已绑定
    invest-a-stock/scripts/lib → 解析到旧的 228 行模块（无 lint/completion/
    derived/sourcing 任何闸门），与规范要求的第 0 层通道对同一文件可给出相反
    裁决。现改为经 compat shim 把 skills/lib 入 sys.path 后按**顶层名**导入：
    不能再写 `import lib.report_qc`——`lib` 的绑定已固定，插 path 不改变它。
    """
    from lib._invest_path import ensure_skills_lib_on_path
    ensure_skills_lib_on_path()
    from report_qc import format_qc_result, qc_file

    p = Path(args.path).resolve()
    if not p.exists():
        print(f"❌ 文件不存在: {p}", file=sys.stderr)
        return 1
    result = qc_file(p, profile="claude", fail_on=args.fail_on)
    print(format_qc_result(result, verbose=True))
    # 退出码对齐 delivery-qc.md §2 第 0 层契约（0=PASS / 1=WARN 可交付 / 2=FAIL 不得交付）。
    # 语义变更：旧实现对 FAIL 只返回 1，现按契约返回 2。
    return {"PASS": 0, "WARN": 1, "FAIL": 2}[result.overall]


def cmd_rigor(args: argparse.Namespace) -> int:
    from lib.financial_rigor import has_blocking_failures, run_rigor

    env.print_missing_token_warnings()
    dims = _CLI_DEFAULT_DIMS.split(",")
    result = collector.collect_all(args.symbol, [d.strip() for d in dims if d.strip()],
                                   force_sector_sync=getattr(args, "force_sector_sync", False))
    cmds: list[str] = []
    if args.verify_all or not args.calc:
        cmds.extend(["verify-market-cap", "verify-valuation", "cross-validate"])
    if args.calc:
        cmds.append("calc")
    reports = run_rigor(result, cmds, calc_expr=args.calc or None)
    for r in reports:
        icon = {"pass": "✅", "warn": "⚠️", "fail": "❌"}.get(r.status, "?")
        print(f"{icon} [{r.command}] {r.field}: {r.detail} (偏差 {r.deviation_pct:.1f}%)")
    if has_blocking_failures(reports, strict=args.strict):
        print("❌ 严格模式：存在 >5% 验算失败", file=sys.stderr)
        return 1
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    from lib.report_audit import extract_report, verdict_report
    from pathlib import Path

    path = Path(args.report)
    if not path.exists():
        print(f"❌ 文件不存在: {path}", file=sys.stderr)
        return 1
    if args.extract:
        out = extract_report(path)
        print(f"✅ 已抽取 {out['sampled_points']}/{out['total_points']} 点到 {out['output']}")
        return 0
    if args.verdict:
        v = verdict_report(path)
        print(f"判决: {v['verdict']} (已核验 {v.get('verified', 0)}, 失败 {v.get('failed', 0)}, 待填 {v.get('pending', 0)})")
        return 0 if v["verdict"] == "PASS" else 1
    print("请指定 --extract 或 --verdict", file=sys.stderr)
    return 1


def cmd_check(args: argparse.Namespace) -> int:
    from lib.quality_check import format_quality_check, run_quality_check

    env.print_missing_token_warnings()
    dims = ["basic_info", "financials", "quote", "valuation", "kline"]
    result = collector.collect_all(args.symbol, dims,
                                   force_sector_sync=getattr(args, "force_sector_sync", False))
    qc = run_quality_check(result)
    print(format_quality_check(qc))
    return 1 if qc["summary"]["overall"] == "fail" else 0


def cmd_portfolio(args: argparse.Namespace) -> int:
    from lib.portfolio_review import load_holdings
    from pathlib import Path

    holdings = load_holdings(Path(args.holdings))
    if args.positions:
        from lib.positions import build_position_rows_from_holdings, position_table
        if args.stress:
            print("⚠️ --stress 与 --positions 互斥，已按 --positions 输出")
        print(position_table(build_position_rows_from_holdings(holdings)))
        return 0
    from lib.portfolio_review import format_portfolio_review, review_portfolio
    result = review_portfolio(holdings, stress=args.stress)
    print(format_portfolio_review(result))
    return 0


def cmd_attribution(args: argparse.Namespace) -> int:
    import json
    from pathlib import Path
    from lib.attribution import decompose_move

    if not args.snapshot:
        print("⚠️ 实时归因暂不可用：K 线为统一前复权，不复权收盘与历史股本无公开数据通道（A3/C4 三态：不可得）。")
        print("请以 --snapshot PATH 提供端点快照（总市值 + 当时可见 TTM 归母净利，口径见调研 v-domain-attribution-methodology §3）。")
        return 1
    try:
        snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
        # review2 A-7：快照内容与命令 symbol 绑定校验——防拷贝错快照后把 A 标的
        # 分解打印成 B 标的（catl fixture 曾可挂在任意 symbol 下）
        snap_sym = str(snap.get("symbol") or "").strip()
        if snap_sym and snap_sym.replace(".SZ", "").replace(".SH", "") != str(args.symbol).strip():
            print(f"⚠️ 快照 symbol={snap_sym} 与命令标的 {args.symbol} 不符——拒绝输出（防错配）")
            return 1
        d = decompose_move(
            start_price_ratio=1.0,
            end_price_ratio=snap["end_mcap"] / snap["start_mcap"],
            start_eps=snap["start_np_ttm_visible"],
            end_eps=snap["end_np_ttm_visible"],
        )
    except json.JSONDecodeError as exc:
        print(f"⚠️ 快照 JSON 解析失败：{exc}")
        return 1
    except KeyError as exc:
        print(f"⚠️ 快照缺必需字段：{exc}（需要 start_mcap/end_mcap/start_np_ttm_visible/end_np_ttm_visible）")
        return 1
    except TypeError as exc:
        print(f"⚠️ 快照字段类型错误：{exc}（mcap/净利须为数值，字符串/NaN 请检查导出源）")
        return 1
    except ZeroDivisionError:
        print("⚠️ 快照 start_mcap 为 0，市值比无法计算")
        return 1
    except OSError as exc:
        print(f"⚠️ 快照文件读取失败：{exc}")
        return 1
    if "error" in d:
        print(f"⚠️ {d['error']}")
        return 1
    span = f"（{args.start or snap.get('start_date', '?')} → {args.end or snap.get('end_date', '?')}）"
    print(f"# 价格归因分解 {args.symbol} {span}")
    print(f"- 价格贡献：{d['g_price'] * 100:+.1f}%（总市值口径：不复权收盘 × 当时总股本）")
    print(f"- 盈利贡献：{d['g_earnings'] * 100:+.1f}%")
    print(f"- 估值贡献：{d['g_multiple'] * 100:+.1f}%")
    print(f"- 恒等式校验：(1+g_p)=(1+g_E)(1+g_M) 残差 {d['g_check']:.2e}")
    print(f"- 口径注记：{d['eps_note']}")
    if snap.get("source_notes"):
        print(f"- 数据来源注记：{snap['source_notes']}")
    print("\n*多情景参考：本分解为历史区间事实描述，不构成投资建议。*")
    return 0


def _format_thesis_status(t: dict) -> str:
    """thesis --status 人读输出（E4）：失效/触发日期戳展示。

    日期存于 assumptions_json[i].invalidated_at / red_lines_json[i].triggered_at
    （YYYY-MM-DD，上海口径）。存量数据无这些字段时展示「日期未记录」，读取不得报错
    （E4 验收标准 2）。
    """
    lines = [f"# thesis: {t['symbol']}", ""]
    lines.append(f"健康度 {t['health_score']} · 状态 {t['state']}")
    lines.append(
        f"创建 {t.get('created_at') or '未记录'} · 更新 {t.get('updated_at') or '未记录'}")
    lines.append("")
    lines.append("假设 (assumptions):")
    for a in t.get("assumptions") or []:
        aid = a.get("id") or "?"
        stmt = a.get("statement") or ""
        conf = a.get("confidence")
        conf_s = f"{conf:.2f}" if isinstance(conf, (int, float)) else "-"
        last = a.get("last_check_date") or "-"
        if a.get("valid", True):
            tag = "有效"
        else:
            inv = a.get("invalidated_at")
            tag = f"失效于 {inv}" if inv else "失效 · 日期未记录"
        lines.append(f"- {aid} {stmt} | 置信 {conf_s} | 上次检查 {last} | {tag}")
    lines.append("")
    lines.append("红线 (red_lines):")
    for r in t.get("red_lines") or []:
        rid = r.get("id") or "?"
        cond = r.get("condition") or ""
        if r.get("triggered"):
            trig = r.get("triggered_at")
            tag = f"触发于 {trig}" if trig else "触发 · 日期未记录"
        else:
            tag = "未触发"
        lines.append(f"- {rid} {cond} | {tag}")
    return "\n".join(lines)


def cmd_thesis(args: argparse.Namespace) -> int:
    if not _HAS_STORE:
        print("❌ store 模块不可用", file=sys.stderr)
        return 1
    if args.init:
        r = store_mod.thesis_init(args.symbol)
        print(f"✅ 已初始化 thesis: {args.symbol} · 健康度 {r['health_score']} · {r['state']}")
        return 0
    if args.update:
        existing = store_mod.thesis_get(args.symbol)
        if not existing:
            r = store_mod.thesis_init(args.symbol)
            print(f"✅ 已初始化 thesis: {args.symbol} · 健康度 {r['health_score']} · {r['state']}")
            existing = store_mod.thesis_get(args.symbol)
        assumptions = list(existing.get("assumptions") or [])
        red_lines = list(existing.get("red_lines") or [])
        # E4: --invalidate / --trigger-redline 写入时打日期戳（上海口径 YYYY-MM-DD）
        from lib.shared_dates import shanghai_now

        today = shanghai_now().strftime("%Y-%m-%d")
        for aid in getattr(args, "invalidate", None) or []:
            for a in assumptions:
                if a.get("id") == aid:
                    a["valid"] = False
                    a["invalidated_at"] = today
        for rid in getattr(args, "trigger_redline", None) or []:
            for rline in red_lines:
                if rline.get("id") == rid:
                    rline["triggered"] = True
                    rline["triggered_at"] = today
        r = store_mod.thesis_update(args.symbol, assumptions=assumptions, red_lines=red_lines)
        print(f"✅ 已更新 thesis: {args.symbol} · 健康度 {r['health_score']} · {r['state']}")
        return 0
    if args.status or not (args.init or args.update):
        t = store_mod.thesis_get(args.symbol)
        if not t:
            print(f"⚠️ 未找到 {args.symbol} 的 thesis 记录，请先 --init", file=sys.stderr)
            return 1
        print(_format_thesis_status(t))
        return 0
    return 0


def cmd_shock(args: argparse.Namespace) -> int:
    from lib.events import calc_price_impact_interpolation

    r = calc_price_impact_interpolation(
        pre_price=args.pre_price,
        post_price=args.post_price,
        eps_base=args.eps_base,
        eps_hit=args.eps_hit,
        pe_normal=args.pe_normal,
        pe_stressed=args.pe_stressed,
    )
    sym = args.symbol or "—"
    print(f"# 价格冲击插值 — {sym}")
    print(f"场景: {r['scenario']} · 插值比例: {r['ratio']:.2%} · p_range: {r['p_range']}")
    print(f"V_真={r['v_true']} · V_假={r['v_false']}")
    if r.get("warn"):
        print(f"⚠️ {r['warn']}")
    print(r["disclaimer"])
    return 0


def cmd_risk_reward(args: argparse.Namespace) -> int:
    """DCF 三情景盈亏比分析。"""
    from lib.risk_reward import compute_dcf_risk_reward, format_risk_reward_table

    # 优先从 store 读取最近采集结果
    if args.store and _HAS_STORE:
        rows = store_mod.list_collections(limit=1, symbol=args.symbol)
        if rows:
            collection = _unwrap_raw(store_mod.get_collection(rows[0]["id"]) or {})
            if not collection:
                print(f"❌ store 中 {args.symbol} 的采集快照缺少有效 raw_json",
                      file=sys.stderr)
                return 1
        else:
            print(f"⚠️ store 中无 {args.symbol} 的采集记录，请先运行 collect --store",
                  file=sys.stderr)
            return 1
    else:
        # 实时采集最小维度集
        from lib.collector import collect_all
        print(f"采集 {args.symbol} 数据...", file=sys.stderr)
        collection = collect_all(args.symbol, dims=["kline", "financials", "basic_info",
                                                      "valuation"],
                                 force_sector_sync=getattr(args, "force_sector_sync", False))
        if _no_sources_responded(collection.get("summary")):
            print("❌ 采集失败，无可用数据", file=sys.stderr)
            return 1

    result = compute_dcf_risk_reward(
        collection,
        rf_override=args.rf,
        erp_override=args.erp,
        terminal_g_override=args.terminal_g,
    )

    print(format_risk_reward_table(result))
    return 0 if "error" not in result else 1


def cmd_ic(args: argparse.Namespace) -> int:
    """投资委员会决策框架。"""
    from lib.risk_reward import compute_dcf_risk_reward, format_risk_reward_table
    from lib.quality_check import run_quality_check, format_quality_check
    from lib.risk_scanner import risk_report
    from lib.collector import collect_all
    from lib.version import get_package_version  # canonical 源 pyproject.toml（v0.2.7 review：去掉硬编码版本）

    # 采集数据
    collection = None
    if _HAS_STORE:
        rows = store_mod.list_collections(limit=1, symbol=args.symbol)
        if rows:
            collection = _unwrap_raw(store_mod.get_collection(rows[0]["id"]) or {}) or None

    if collection is None:
        print(f"采集 {args.symbol} 数据...", file=sys.stderr)
        collection = collect_all(args.symbol, dims=["kline", "financials",
                                                      "basic_info", "valuation",
                                                      "quote"],
                                 force_sector_sync=getattr(args, "force_sector_sync", False))

    if (collection.get("summary") or {}).get("available", 0) == 0:
        print("❌ 采集失败，无可用数据", file=sys.stderr)
        return 1

    # 获取基本信息
    from lib.schema import index_dimensions
    dims = index_dimensions(collection)
    basic = (dims.get("basic_info") or {}).get("data") or {}
    name = (basic.get("name") or basic.get("名称") or args.symbol) if isinstance(basic, dict) else args.symbol
    date_str = datetime.now().strftime("%Y-%m-%d")

    # 调用各引擎
    rr = compute_dcf_risk_reward(collection, rf_override=args.rf, erp_override=args.erp)
    qc = run_quality_check(collection)
    risks = risk_report((dims.get("financials") or {}).get("data") or [])

    # 查询假设追踪（thesis）
    verifiable_assumptions = 0
    thesis_info = None
    if _HAS_STORE:
        thesis_info = store_mod.thesis_get(args.symbol)
    if thesis_info:
        assumptions = thesis_info.get("assumptions") or []
        # 可验证假设：valid=True 的假设（存在且被认为成立）
        verifiable_assumptions = sum(1 for a in assumptions if a.get("valid", True))
    else:
        # 无 thesis 数据 → 假设数为 0
        verifiable_assumptions = 0

    # 渲染 IC 决策模板
    # 决策规则（ic-framework.md §决策规则）：
    #   通过: 盈亏比 ≥ 2:1 + 质量检查无否决项 + 关键假设 ≥2 个可验证
    #   否决: 盈亏比 < 1:1 或 质量检查有否决项
    #   灰色: 其余情况（1:1~2:1 或 假设不足）
    rr_ok = "error" not in rr
    qc_pass = (qc.get("summary") or {}).get("overall", "fail") != "fail"
    rr_ratio = rr.get("risk_reward_ratio", 0) if rr_ok else 0
    rr_meets = rr.get("meets_threshold", False) if rr_ok else False
    assumptions_sufficient = verifiable_assumptions >= 2

    if not qc_pass:
        verdict = "❌ 否决"
        veto_reason = "质量检查存在否决项"
    elif rr_ok and rr_ratio < 1.0:
        verdict = "❌ 否决"
        veto_reason = f"盈亏比 {rr_ratio:.1f}:1 < 1:1"
    elif rr_ok and qc_pass and rr_meets and assumptions_sufficient:
        verdict = "✅ 通过"
        veto_reason = ""
    else:
        verdict = "灰色（需补充信息）"
        veto_reason = ""

    print(f"# 投资委员会决策备忘录 — {name} ({args.symbol})")
    print(f"> 决策日期: {date_str} | 引擎: invest-a-stock v{get_package_version()}")
    print(f"> ⚠️ 本备忘录为自动化引擎输出，不构成投资建议。")
    print()

    # 质量检查
    print("## 质量速查")
    qc_output = format_quality_check(qc)
    print(qc_output)
    print()

    # 风险信号
    triggered = [s for s in risks if s.get("triggered")]
    if triggered:
        print(f"## 风险信号（{len(triggered)} 个触发）")
        for s in triggered:
            print(f"- {'🔴' if s.get('severity') == 'critical' else '🟡'} "
                  f"**{s.get('name', '?')}**: {s.get('detail', '')}")
    else:
        print("## 风险信号")
        print("✅ 无触发信号")
    print()

    # 盈亏比
    print(format_risk_reward_table(rr))
    print()

    # 关键假设
    print("## 关键假设")
    if thesis_info:
        print(f"可验证假设: **{verifiable_assumptions}** 个"
              f"（{'≥2 ✓' if assumptions_sufficient else '<2 ✗，需补充'}）")
        for a in (thesis_info.get("assumptions") or []):
            status = "✅" if a.get("valid", True) else "❌"
            checked = a.get("last_check_date") or "未验证"
            print(f"- {status} {a.get('statement', '?')}（置信度: {a.get('confidence', '?')}, "
                  f"上次检查: {checked}）")
    else:
        print(f"可验证假设: **0** 个（<2 ✗，需补充）")
        print(f"> 使用 `invest.py thesis {args.symbol} --update` 初始化假设追踪")
    print()

    # 判决
    print("## 判决")
    print(f"**{verdict}**")
    if verdict.startswith("✅"):
        print("> 盈亏比 ≥ 2:1，质量检查无否决项，关键假设 ≥2 个可验证。")
        print("> 请在深入验证关键假设后自行决策。")
    elif verdict.startswith("❌"):
        print(f"> 否决原因: {veto_reason}")
        print("> 建议等待条件改善后重新评估。")
    else:
        print("> 关键数据不完整或盈亏比处于灰色区间（1:1 ~ 2:1）。")
        print("> 建议补充以下信息后重新评估：")
        if not rr_ok:
            print(f">  - 估值数据: {rr.get('error', '未知错误')}")
        if rr_ok and not rr_meets:
            print(f">  - 盈亏比 {rr_ratio:.1f}:1，未达 2:1 阈值")
        if not qc_pass:
            print(f">  - 质量检查存在否决项")
        if not assumptions_sufficient:
            print(f">  - 关键假设仅 {verifiable_assumptions} 个（需 ≥2 个可验证）")

    print()
    print("> ⚠️ 免责声明：本备忘录由 invest-a-stock 自动化引擎生成。"
          "所有估值数据基于规则代理（非分析师预测）。不构成投资建议。")
    return 0


def cmd_classify(args: argparse.Namespace) -> int:
    """R1: 收益驱动假设分类（研究路径分流）。"""
    try:
        from lib.income_driver import classify_income_driver, format_classify_result
        from valuation_calc import _fmt_code, get_annual_net_profit
        from lib.tushare_client import TushareClient
    except ImportError as exc:
        print(f"⚠️ classify 依赖模块不可用: {exc}", file=sys.stderr)
        return 1
    ts = TushareClient()
    # v0.2.7 review：`if "_fmt_code" in globals()` 恒 False（该名从未在
    # invest.py 模块级定义），首分支是死代码——直接走 valuation_calc 导入。
    ts_code = _fmt_code(args.symbol)
    annual = get_annual_net_profit(ts, ts_code)
    if not annual:
        print("⚠️ 年度净利序列不可得（income 表查询为空），无法分类", file=sys.stderr)
        return 1
    # fina_indicator（fcff 等）由 collector 同款查询补入
    fin_rows: list[dict] = []
    try:
        from lib.collector import _q_tushare_financials
        fin_rows = _q_tushare_financials(args.symbol) or []
    except Exception:
        pass
    # F2-1: 行业传入（金融行业成长分支减权）；查询失败不影响分类
    industry: str | None = None
    try:
        from lib.collector import _q_tushare_basic
        basic = _q_tushare_basic(args.symbol)
        if basic:
            industry = str(basic.get("industry") or "") or None
    except Exception:
        pass
    result = classify_income_driver(
        annual, fin_rows,
        div_years=args.div_years,
        div_yield=args.div_yield,
        refi_times=args.refi_times,
        industry=industry,
    )
    if args.emit == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_classify_result(result))
    return 0


def cmd_value(args: argparse.Namespace) -> int:
    """科学估值：多方法交叉估值（PE/PB/盈利收益/隐含增长/ROE-PB 匹配）。"""
    try:
        from valuation_calc import (ValuationResult, run_valuation, format_output,
                                    _format_steady_block, _format_ev_ebitda_block)
    except ImportError:
        print("⚠️ valuation_calc 模块不可用", file=sys.stderr)
        return 1

    if getattr(args, "collection_id", None) is not None:
        if (args.rf is not None or args.erp != 0.06 or args.steady or args.ev_ebitda
                or args.cycle_start or args.cycle_end or args.cycle_pe is not None):
            print("❌ 固定快照估值仅支持封存时的默认参数；其他参数须开启新采集", file=sys.stderr)
            return 2
        record = store_mod.get_collection(args.collection_id) if _HAS_STORE else None
        errors = report_snapshot.validate(record, args.symbol, plan_hash=_plan_hash(args))
        if errors:
            print("❌ 固定快照校验失败: " + "; ".join(errors), file=sys.stderr)
            return 2
        stored = record["raw_json"].get("value_result") or {}
        if stored.get("availability") or "symbol" not in stored:
            print("❌ 快照未封存可用的估值结果: " + str(stored), file=sys.stderr)
            return 2
        result = ValuationResult(**stored)
    else:
        result = run_valuation(
            symbol=args.symbol,
            rf_override=args.rf,
            erp_override=args.erp,
            steady=getattr(args, "steady", False),
            cycle_start=getattr(args, "cycle_start", None),
            cycle_end=getattr(args, "cycle_end", None),
            cycle_method=getattr(args, "cycle_method", "median"),
            cycle_pe=getattr(args, "cycle_pe", None),
            ev_ebitda=getattr(args, "ev_ebitda", False),
            ev_ebitda_industry=getattr(args, "industry", None),
        )

    if args.emit == "json":
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(format_output(result))
        if result.steady:
            print(_format_steady_block(result.steady))
        if result.ev_ebitda:
            print(_format_ev_ebitda_block(result.ev_ebitda))

    if args.store:
        if not _HAS_STORE:
            print("⚠️ store 模块不可用，无法存储", file=sys.stderr)
        else:
            val_id = store_mod.save_valuation(result.to_dict())
            print(f"💾 已存入估值记录 (id={val_id})", file=sys.stderr)

    if result.errors:
        critical = [e for e in result.errors if "失败" in e or "不可得" in e]
        if len(critical) >= 3:
            return 1
    return 0


def cmd_market_status(args: argparse.Namespace) -> int:
    """市场微观结构快照：杠杆/广度/情绪/估值温度；或 R5 行业景气状态卡（--industry）。

    --save  采集并保存当日快照
    --days  趋势表周期（默认 5 天）
    --json  输出原始 JSON
    --industry  输出行业景气状态卡（独立输出，不进入 snapshot 流程）
    """
    if getattr(args, "industry", ""):
        try:
            from lib.climate import build_industry_climate, format_climate_card
            card = build_industry_climate(args.industry)
            if args.json:
                print(json.dumps(card, ensure_ascii=False, indent=2, default=str))
                return 0
            print(format_climate_card(card))
            return 0
        except Exception as exc:
            print(f"⚠️ 行业景气状态卡失败: {exc}", file=sys.stderr)
            return 1
    try:
        from market_microstructure import snapshot, save_snapshot, latest_snapshot, load_history
    except ImportError:
        print("⚠️ market_microstructure 模块不可用", file=sys.stderr)
        return 1

    if args.save:
        # 确保 market_snapshots 表已创建（首次运行需要）
        if _HAS_STORE:
            store_mod.init_db()
        snap = save_snapshot()
        if snap is None:
            print("⚠️ 非交易日或数据缺失，已跳过保存", file=sys.stderr)
            return 0
        if args.json:
            print(json.dumps(snap, ensure_ascii=False, indent=2, default=str))
            return 0
        print("✅ 市场快照已保存")
        _print_env_labels(snap)
        return 0

    # 读取模式：优先最新持久化快照，降级当日实时快照
    latest = latest_snapshot()
    if latest and not args.save:
        snap = latest
    else:
        snap = snapshot()

    errors = snap.pop("_errors", [])
    if errors:
        for e in errors:
            print(f"⚠️ {e}", file=sys.stderr)

    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2, default=str))
        return 1 if len(errors) >= 5 else 0

    # 环境标签
    _print_env_labels(snap)
    print()

    # 关键指标
    print("━━━ Tier 1 原始指标 ━━━")
    print(f"  两融余额:   {_fmt(snap.get('margin_balance'), '亿')}")
    print(f"  融资买入额: {_fmt(snap.get('margin_buy_amount'), '亿')}")
    print(f"  涨跌比:     {_fmt(snap.get('ad_ratio'))}")
    print(f"  涨停/跌停:  {snap.get('limit_up_count', '-')} / {snap.get('limit_down_count', '-')}")
    print(f"  全市场成交: {_fmt(snap.get('total_turnover'), '亿')}")
    print()

    # Tier 2
    print("━━━ Tier 2 衍生指标 ━━━")
    mtm = snap.get("margin_to_mcap")
    print(f"  两融/流通市值: {_fmt(mtm, '%') if mtm is not None else '待积累'}")
    mbt = snap.get("margin_buy_to_turnover")
    print(f"  融资买入/成交: {_fmt(mbt, '%') if mbt is not None else '待积累'}")
    m20 = snap.get("margin_20d_change")
    print(f"  融资20日变化:  {_fmt_pct(m20)}")
    ad5 = snap.get("ad_ratio_5d_ma")
    print(f"  涨跌比5日均值: {_fmt(ad5)}")
    ld_pct = snap.get("limit_down_20d_pct")
    print(f"  跌停20日分位:  {_fmt(ld_pct, '%') if ld_pct is not None else '待积累'}")
    print()

    # Tier 3
    print("━━━ Tier 3 估值温度 ━━━")
    print(f"  ERP (股权风险溢价): {_fmt(snap.get('erp'), '%')}")
    print(f"  50ETF PCR:          {_fmt(snap.get('pcr'))}")
    bb = snap.get("below_book_pct")
    print(f"  破净率:             {_fmt(bb, '%') if bb is not None else '—'}")
    print()

    # 近 N 日趋势 mini-table
    history = load_history(args.days)
    if history:
        print(f"━━━ 近 {args.days} 日趋势 ━━━")
        print(f"  {'日期':<12} {'两融(亿)':>10} {'涨跌比':>8} {'涨停':>5} {'跌停':>5} {'成交(亿)':>10}")
        for h in history[-args.days:]:
            print(
                f"  {h['date']:<12} "
                f"{h.get('margin_balance') or '—':>10} "
                f"{h.get('ad_ratio') or '—':>8} "
                f"{h.get('limit_up_count') or 0:>5} "
                f"{h.get('limit_down_count') or 0:>5} "
                f"{h.get('total_turnover') or '—':>10}"
            )
    else:
        print("⚠️ 历史数据为空（首次使用？运行 market-status --save 积累首条记录）")

    return 0


def _print_env_labels(snap: dict) -> None:
    """打印环境标签条。

    优先从独立字段读取（实时快照），
    缺失时从 env_label JSON 降级解析（DB 持久化快照）。
    """
    lev = snap.get("label_leverage") or ""
    brd = snap.get("label_breadth") or ""
    sent = snap.get("label_sentiment") or ""
    cap = snap.get("label_capital_flow") or ""
    summary = ""
    env_str = snap.get("env_label")
    if env_str:
        try:
            env = __import__("json").loads(env_str)
            # 独立字段缺失时从 JSON 解析
            if not lev:
                lev = env.get("leverage", "")
            if not brd:
                brd = env.get("breadth", "")
            if not sent:
                sent = env.get("sentiment", "")
            if not cap:
                cap = env.get("capital_flow", "")
            if not summary:
                summary = env.get("summary", "")
        except Exception:
            pass

    # issue #34：历史 env_label 里的 IC 基差子句在不可引用时（无数据日期/滞后）
    # 不得随标签展示——字段过滤与标签文本必须同一日期规则。
    if cap and "IC 基差" in cap:
        try:
            from market_microstructure import basis_is_current, strip_basis_clause

            if not basis_is_current(snap)[0]:
                cap = strip_basis_clause(cap)
        except ImportError:
            pass

    print()
    print("┌──────────────────────────────────────────────────┐")
    print(f"│ 🧊 杠杆: {lev or '—'}")
    print(f"│ 🌤  广度: {brd or '—'}")
    print(f"│ ⚠️  情绪: {sent or '—'}")
    print(f"│ 💵 资金: {cap or '—'}")
    if summary:
        print(f"│ → 综合: {summary}")
    print("└──────────────────────────────────────────────────┘")


def _fmt(val, unit: str = "") -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.2f}{unit}"
    return f"{val}{unit}"


def _fmt_pct(val) -> str:
    if val is None:
        return "待积累"
    arrow = "↑" if val > 0 else ("↓" if val < 0 else "→")
    return f"{arrow} {abs(val):.1f}%"


def cmd_etf_flow(args: argparse.Namespace) -> int:
    """ETF 份额变化趋势 CLI。"""
    symbol = args.symbol.strip().zfill(6)

    if args.save:
        _save = load_invest_a_etf_module().save_etf_share_snapshot
        snap = _save(symbol)
        if snap is None:
            print(f"⚠️ {symbol} 非交易日或数据不可得，跳过保存", file=sys.stderr)
            return 1
        msg = f"✅ {symbol} 份额快照已保存: {snap['shares']:.0f} 份, AUM {snap['aum']} 亿"
        if args.json:
            print(msg, file=sys.stderr)
            return 0
        else:
            print(msg)
            return 0

    _flow = load_invest_a_etf_module().etf_share_flow
    flow = _flow(symbol, days=args.days)

    if args.json:
        import json
        print(json.dumps(flow, ensure_ascii=False, default=str))
    else:
        hc = flow.get("history_count", 0)
        if hc == 0:
            note = flow.get("note", "无历史数据")
            print(f"⚠️ {symbol}: {note}（运行 etf-flow {symbol} --save 积累首条记录）")
            return 1

        print(f"\n📊 {symbol} ETF 份额变化趋势（近 {hc} 条采集快照）\n")
        print(f"  最新份额: {flow['shares_current']:.0f} 份")
        print(f"  最新 AUM: {flow['aum_current']} 亿")
        print()
        print(f"  {'窗口':<8} {'份额变动':>14} {'估算资金流':>14}")
        print(f"  {'-' * 8} {'-' * 14} {'-' * 14}")
        for w, label in [(5, "5 日"), (20, "20 日"), (60, "60 日")]:
            sc = flow.get(f"share_change_{w}d")
            fe = flow.get(f"flow_est_{w}d")
            status = (flow.get("window_status") or {}).get(f"{w}d") or {}
            blocked = status.get("confirmable") is False and bool(status.get("start"))
            placeholder = "不可确认" if blocked else "待积累"
            sc_str = f"{sc:+.0f}" if sc is not None else placeholder
            fe_str = f"{fe:+.2f} 亿" if fe is not None else placeholder
            print(f"  {label:<8} {sc_str:>14}  {fe_str:>14}")
            if blocked:
                print(f"    ⚠️ {status.get('note', '窗口变化及流量不可确认')}")

        lag_note = flow.get("lag_note")
        if lag_note:
            print(f"\n  ⚠️ {lag_note}")

    return 0


def cmd_catalyst(args: argparse.Namespace) -> int:
    """催化剂日历 CLI。"""
    from lib.catalyst import collect_catalyst_events, format_catalyst_calendar

    print(f"采集 {args.symbol} 未来 {args.days} 天催化剂...", file=sys.stderr)
    try:
        events, unavailable = collect_catalyst_events(args.symbol, days=args.days)
    except Exception as e:
        print(f"❌ 催化剂采集失败: {e}", file=sys.stderr)
        return 1

    if not events and unavailable:
        print("⚠️ 未获取到催化剂事件——部分或全部数据源取数失败", file=sys.stderr)

    print(format_catalyst_calendar(events, symbol=args.symbol, days=args.days,
                                   unavailable=unavailable))
    return 0



def cmd_notice_body(args: argparse.Namespace) -> int:
    """取公告正文（管道，不做结构化抽取）。

    存在的意义：让 `lib.notice_body` 有一条**真实运行路径**——否则它只被测试引用，
    构建器按 import 闭包打包时会把它排除在外，分发形态拿不到该能力。
    """
    from lib.notice_body import describe, extract_art_code, fetch_notice_body

    code = extract_art_code(args.target) or str(args.target).strip()
    body = fetch_notice_body(code, use_cache=not args.no_cache)

    if args.json:
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 0 if body.get("status") == "ok" else 1

    from lib.shared_dates import fmt_fetched_at

    print(f"# 公告正文 {code}")
    print()
    print(f"> {describe(body)}")
    # 取数时刻走统一口径（UTC → 北京时间）。缓存命中时 fetched_at 是**首次**取数
    # 时刻，直接展示会让旧正文冒充新取——本命令的全部意义就是溯源，必须标注。
    stamp = fmt_fetched_at(body.get("fetched_at")) or "—"
    cache_note = "（本地缓存，非本次取数）" if body.get("cached") else ""
    print(f"> 来源：{body.get('source') or '—'}｜取数时刻：{stamp}{cache_note}")
    if body.get("status") != "ok":
        print()
        print(f"原因：{body.get('error') or '未知'}")
        return 1
    print()
    print(body["text"])
    return 0


# 命令分发表：与 build_parser 的 sub.add_parser 一一对应（新增子命令须同步两处）。
# 数量不写死在此处——由 tests/test_cli_dispatch.py 实测断言，避免手数漂移
# （历史上这里先后写过 27 与 29，真实值两次都不是它）。
CMD_DISPATCH = {
    "collect": cmd_collect, "report": cmd_report, "compare": cmd_compare,
    "validate-analysis": cmd_validate_analysis,
    "diff": cmd_diff, "watchlist": cmd_watchlist, "diagnose": cmd_diagnose,
    "lint": cmd_lint, "qc-report": cmd_qc_report, "peer": cmd_peer, "store": cmd_store, "plan": cmd_plan,
    "evidence": cmd_evidence, "analyze": cmd_analyze, "synthesize": cmd_synthesize,
    "rigor": cmd_rigor, "audit": cmd_audit, "check": cmd_check,
    "portfolio": cmd_portfolio, "thesis": cmd_thesis, "shock": cmd_shock,
    "risk-reward": cmd_risk_reward, "ic": cmd_ic, "value": cmd_value,
    "classify": cmd_classify, "market-status": cmd_market_status,
    "attribution": cmd_attribution,
    "etf-flow": cmd_etf_flow, "catalyst": cmd_catalyst,
    "notice-body": cmd_notice_body,
}


def main() -> int:
    env.ensure_env_loaded()
    # 全局 socket 兜底超时：必须在任何网络调用之前（.env 注入后读取才生效）。
    # 覆盖 baostock/tickflow/akshare 无 timeout 参数的接口，防无限挂起。
    env.configure_socket_timeout()
    from lib._invest_path import ensure_skills_lib_on_path
    ensure_skills_lib_on_path()
    from logutil import setup_logging
    setup_logging(skill="invest-a-stock")  # INVEST_DEV=1 时启用开发日志；release 零文件 I/O
    args = build_parser().parse_args()
    # 显式成员检查而非裸 KeyError（review #9）：与 build_parser 失步（新增子命令
    # 只加一处）时打印指向 CMD_DISPATCH 的友好错误并 exit 1——开发者仍 fail-loud，
    # 终端用户不再看到无指向的崩溃栈；也不用 try/except 包整个调用（避免掩盖
    # cmd_* 内部的 KeyError）
    if args.command not in CMD_DISPATCH:
        print(
            f"错误: 子命令 '{args.command}' 未注册 CMD_DISPATCH 分发表"
            "（新增子命令须同步 build_parser 与 CMD_DISPATCH 两处）",
            file=sys.stderr,
        )
        return 1
    _trace(args.command, "start", symbol=getattr(args, "symbol", None))
    try:
        status = CMD_DISPATCH[args.command](args)
    except ValueError as exc:
        print(f"❌ 输入无效: {exc}", file=sys.stderr)
        status = 2
    except BaseException:
        _trace(args.command, "end", status="exception")
        raise
    _trace(args.command, "end", status=status)
    if os.environ.get("INVEST_TRACE_FILE"):
        # 网络可观测性（复核 §5「先可观测」）：逐接口调用/空返回/失败/等待与
        # 生效预算。额度语义官方未明说，只能靠实测数据裁决共享方式。
        try:
            from lib.tushare_client import rate_limit_stats
            _trace("network", "stats", **rate_limit_stats())
        except Exception as exc:  # 统计失败不得影响命令退出码
            _trace("network", "stats_error", error=str(exc))
    return status


if __name__ == "__main__":
    sys.exit(main())
