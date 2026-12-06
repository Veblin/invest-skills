"""invest-a-etf HTML 报告渲染器 — 仪表盘 + md 全文原样嵌入。

设计约束（与 render_html.py 同族，但仅 ETF 专属节）：
- 零依赖零网络：Chart.js 本地 vendored（skills/invest-a-etf/scripts/lib/assets/），
  file:// 直开离线可用（opaque origin 下 fetch 被拦，故资产必须内联本地文件）；
- 渲染层不做任何计算：只直映引擎字段（格式化/排序/转义），无聚合、无派生推导
  （MA 序列引擎未输出 → 不重算）——P0 红线；
- md artifact 原样嵌入（etf_md.render_markdown），不重新撰写、不摘要、不修正
  目录锚点小瑕疵；
- 单字面量 _CHART_JS_REL = "assets/chart.umd.min.js" —— 供 build_skillhub_packages
  的 "assets/" 扫描触发资产复制（L355 机制，多 harness 闭包契约）。
"""

from __future__ import annotations

import html as _html_mod
import json
import logging
import re
from pathlib import Path
from typing import Any

from _invest_path import (  # noqa: E402
    ensure_invest_a_scripts_on_path,
    ensure_skills_lib_on_path,
)

ensure_invest_a_scripts_on_path()
ensure_skills_lib_on_path()

from snapshot_core import default_serializer  # noqa: E402
from lib.nums import safe_float  # noqa: E402
from etf_md import MarkdownSubsetError, render_markdown  # noqa: E402
from etf_research import render_research_section  # noqa: E402

logger = logging.getLogger(__name__)

_CHART_JS_REL = "assets/chart.umd.min.js"
_CHART_JS_CACHE: str | None = None

_ONE_CN = "资产"  # placeholder 未使用，保持命名空间干净

# ── 渲染辅助（仅格式化/直映，无计算） ──


def _fmt(v, nd: int = 2, dash: str = "—") -> str:
    """引擎数值格式化；None → '—'。"""
    f = safe_float(v)
    return dash if f is None else f"{f:.{nd}f}"


def _fmt_signed(v, nd: int = 1, dash: str = "—") -> str:
    """带符号格式化（百分比类）；None → '—'。"""
    f = safe_float(v)
    return dash if f is None else f"{f:+.{nd}f}"


def _fmt_grouped(v, dash: str = "—") -> str:
    """整数千分位（金额类，元原样直映）。"""
    f = safe_float(v)
    return dash if f is None else f"{f:,.0f}"


def _pos_var(v, neutral: str = "var(--tx)") -> str:
    """正负 → 涨/跌色（0 → 中性）。A 股惯例：正=红（涨），负=绿（跌）。
    仅颜色直映，非判断。"""
    f = safe_float(v)
    if f is None:
        return neutral
    if f > 0:
        return "var(--rise)"
    if f < 0:
        return "var(--fall)"
    return neutral


def _esc(v) -> str:
    return _html_mod.escape("" if v is None else str(v), quote=True)


def _scale_value(profile: dict) -> tuple[float | None, str]:
    """规模字段：`share_price_mv_est.value_yi`（B02 代理口径，正名）优先；
    仅旧 payload 缺该块时回退 `aum`（兼容一版，来源标注注明代理语义）。"""
    est = profile.get("share_price_mv_est")
    if isinstance(est, dict) and est.get("value_yi") is not None:
        return safe_float(est["value_yi"]), "profile.share_price_mv_est.value_yi"
    aum = profile.get("aum")
    if aum is not None:
        return safe_float(aum), "profile.aum（旧键＝份额×交易价代理）"
    return None, ""


def _badge(text: str | None, cls: str = "b-ok") -> str:
    if not text:
        return ""
    return f'<span class="badge {cls}">{_esc(text)}</span>'


#: 工程/接线状态类徽章（静态映射未收录工具、未接线、PCF 未接入等）不属金融风险，
#: 不进读者展示（仅保留于 payload 原始数据与诊断记录）；金融风险的真实提示仍保留。
_ENGINEERING_FLAG_RE = re.compile(
    r"静态表未收录|未收录.{0,10}(?:期货|期权|对冲)|对冲工具|引擎未实现|未接线"
    r"|PCF|未接入")


def _flags_badges(flags) -> str:
    """profile.flags 列表 → 徽章行。过滤工程状态类文案，只保留金融风险真实提示。"""
    if not isinstance(flags, list):
        return ""
    out = []
    for fl in flags:
        if _ENGINEERING_FLAG_RE.search(str(fl)):
            continue
        cls = "b-wn" if "⚠" in str(fl) else "b-ok"
        out.append(f'<span class="badge {cls}">{_esc(fl)}</span>')
    return "".join(out)


# ── Chart.js 加载（本地资产，失败回退空串——图表禁用，余下照常） ──


def _load_chart_js() -> str:
    """读取本地 chart.umd.min.js（缓存）。资产缺失 → ''（图表禁用不阻断）。"""
    global _CHART_JS_CACHE
    if _CHART_JS_CACHE is not None:
        return _CHART_JS_CACHE
    p = Path(__file__).resolve().parent / _CHART_JS_REL
    try:
        _CHART_JS_CACHE = p.read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning("chart.umd.min.js not found at %s; charts disabled: %s", p, exc)
        _CHART_JS_CACHE = ""
    return _CHART_JS_CACHE


# ── CSS（app-shell 同族：主题变量 / 卡片 / 仪表盘 / md-body） ──

_HTML_CSS = r"""
:root {
  --font-body: "Inter","PingFang SC","Noto Sans SC",system-ui,sans-serif;
  --font-mono: "IBM Plex Mono","SF Mono",monospace;
  --text-xs:clamp(.75rem,.7rem + .25vw,.875rem);
  --text-sm:clamp(.8125rem,.75rem + .3vw,.9375rem);
  --text-base:clamp(.9375rem,.88rem + .3vw,1.0625rem);
  --text-lg:clamp(1.0625rem,.95rem + .6vw,1.375rem);
  --text-xl:clamp(1.375rem,1.1rem + 1.4vw,2rem);
  --space-1:.25rem;--space-2:.5rem;--space-3:.75rem;--space-4:1rem;
  --space-5:1.25rem;--space-6:1.5rem;--space-8:2rem;--space-10:2.5rem;
  --r-sm:.25rem;--r-md:.5rem;--r-lg:.75rem;--r-xl:1.25rem;
  --trans:180ms cubic-bezier(.16,1,.3,1);
  --bg:#0d0f12;--sur:#111417;--sur2:#161a1f;--sur3:#1c2128;
  --bdr:rgba(255,255,255,.07);--bdr-hi:rgba(255,255,255,.12);
  --tx:#e2e8f0;--tx-m:#8892a4;--tx-f:#4a5568;
  --ac:#38bdf8;--ac-dim:rgba(56,189,248,.12);
  /* A 股惯例红涨绿跌（017b056 起）：方向色 = --rise 红涨/--fall 绿跌；
     状态色 = --ok 绿/--err 红。二轮 D：--up/--dn 别名已删除（零引用——
     勿再引入，方向用 rise/fall，状态用 ok/err） */
  --ok:#34d399;--ok-d:rgba(52,211,153,.12);
  --err:#f87171;--err-d:rgba(248,113,113,.12);
  --rise:#f87171;--rise-d:rgba(248,113,113,.14);
  --fall:#34d399;--fall-d:rgba(52,211,153,.14);
  --wn:#fbbf24;--wn-d:rgba(251,191,36,.1);
  --c1:#38bdf8;--c2:#818cf8;--c3:#34d399;--c4:#f87171;--c5:#fb923c;
  --sh:0 1px 3px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.3);
}
[data-theme="light"]{
  --bg:#f4f6f9;--sur:#fff;--sur2:#f8fafc;--sur3:#f1f5f9;
  --bdr:rgba(0,0,0,.07);--bdr-hi:rgba(0,0,0,.12);
  --tx:#1a2030;--tx-m:#6b7a99;--tx-f:#a8b4cc;
  --ac:#0284c7;--ac-dim:rgba(2,132,199,.08);
  --ok:#059669;--ok-d:rgba(5,150,105,.08);
  --err:#dc2626;--err-d:rgba(220,38,38,.08);
  --rise:#dc2626;--rise-d:rgba(220,38,38,.1);
  --fall:#059669;--fall-d:rgba(5,150,105,.1);
  --wn:#d97706;--wn-d:rgba(217,119,6,.08);
  --sh:0 1px 2px rgba(0,0,0,.06),0 4px 16px rgba(0,0,0,.06);
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
html{-webkit-font-smoothing:antialiased;scroll-behavior:smooth;scroll-padding-top:52px}
body{font-family:var(--font-body);font-size:var(--text-base);color:var(--tx);background:var(--bg);min-height:100dvh;line-height:1.6}
button{cursor:pointer;background:none;border:none;font:inherit;color:inherit}
table{border-collapse:collapse;width:100%}
a{color:var(--ac);text-decoration:none}

/* layout */
.app{display:grid;grid-template-columns:200px 1fr;grid-template-rows:52px 1fr;min-height:100dvh}
.topbar{grid-column:1/-1;display:flex;align-items:center;gap:var(--space-3);padding:0 var(--space-6);height:52px;border-bottom:1px solid var(--bdr);background:var(--sur);position:sticky;top:0;z-index:100}
.sidebar{grid-row:2;background:var(--sur);border-right:1px solid var(--bdr);padding:var(--space-3) 0;position:sticky;top:52px;height:calc(100dvh - 52px);overflow-y:auto}
.main{grid-row:2;padding:var(--space-6) var(--space-8);display:flex;flex-direction:column;gap:var(--space-6)}

/* topbar */
.tl{display:flex;align-items:center;gap:var(--space-2);font-size:var(--text-xs);font-weight:700;letter-spacing:.08em;color:var(--tx-m);text-transform:uppercase}
.tl svg{color:var(--ac)}
.td{width:1px;height:18px;background:var(--bdr-hi)}
.tn{font-size:var(--text-base);font-weight:700}
.tc{font-family:var(--font-mono);font-size:var(--text-xs);color:var(--tx-m);background:var(--sur3);padding:2px 8px;border-radius:var(--r-sm)}
.tp{font-family:var(--font-mono);font-size:var(--text-lg);font-weight:600;margin-left:auto}
.tch{font-family:var(--font-mono);font-size:var(--text-xs);padding:2px 8px;border-radius:var(--r-sm)}
.badge{font-size:var(--text-xs);font-family:var(--font-mono);padding:2px 8px;border-radius:var(--r-sm);border:1px solid}
.b-ok{color:var(--ok);border-color:var(--ok-d);background:var(--ok-d)}
.b-wn{color:var(--wn);border-color:var(--wn-d);background:var(--wn-d)}
.tbtn{width:32px;height:32px;display:flex;align-items:center;justify-content:center;border-radius:var(--r-md);color:var(--tx-m);transition:background var(--trans),color var(--trans)}
.tbtn:hover{background:var(--sur3);color:var(--tx)}

/* sidebar */
.sbl{font-size:var(--text-xs);font-weight:600;text-transform:uppercase;letter-spacing:.08em;color:var(--tx-f);padding:var(--space-3) var(--space-3) var(--space-1)}
.sbi{display:flex;align-items:center;gap:var(--space-2);padding:var(--space-2) var(--space-4);font-size:var(--text-sm);color:var(--tx-m);transition:background var(--trans),color var(--trans);cursor:pointer;border-left:2px solid transparent;text-decoration:none}
.sbi:hover{background:var(--sur3);color:var(--tx);text-decoration:none}
.sbi.active{color:var(--ac);background:var(--ac-dim);border-left-color:var(--ac)}
.sbi svg{flex-shrink:0;opacity:.7}

/* section */
.sh{display:flex;align-items:baseline;gap:var(--space-3);margin-bottom:var(--space-4)}
.st{font-size:var(--text-lg);font-weight:700}
.ss{font-size:var(--text-xs);color:var(--tx-f);font-family:var(--font-mono);white-space:nowrap}
.sd{flex:1;height:1px;background:var(--bdr)}

/* card */
.card{background:var(--sur);border:1px solid var(--bdr);border-radius:var(--r-lg);padding:var(--space-5);box-shadow:var(--sh);transition:border-color var(--trans)}
.card:hover{border-color:var(--bdr-hi)}
.card-sm{padding:var(--space-4)}
.g4{display:grid;grid-template-columns:repeat(4,1fr);gap:var(--space-4)}
.g3{display:grid;grid-template-columns:repeat(3,1fr);gap:var(--space-4)}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:var(--space-4)}
.g21{display:grid;grid-template-columns:2fr 1fr;gap:var(--space-4)}

/* kpi */
.kl{font-size:var(--text-xs);color:var(--tx-m);font-weight:500;text-transform:uppercase;letter-spacing:.06em;margin-bottom:var(--space-2)}
.kv{font-family:var(--font-mono);font-size:var(--text-xl);font-weight:600;line-height:1.1}
.ks{font-size:var(--text-xs);color:var(--tx-f);margin-top:var(--space-1);font-family:var(--font-mono)}

/* gauge */
.gr{display:flex;align-items:center;gap:var(--space-3);padding:var(--space-2) 0;border-bottom:1px solid var(--bdr)}
.gr:last-child{border-bottom:none}
.gn{font-size:var(--text-xs);color:var(--tx-m);width:72px;flex-shrink:0}
.gtrack{flex:1;height:6px;background:var(--sur3);border-radius:3px;overflow:visible;position:relative}
.gfill{height:6px;border-radius:3px;position:relative;transition:width 1s cubic-bezier(.16,1,.3,1)}
.gmk{position:absolute;right:-3px;top:-3px;width:12px;height:12px;border-radius:50%;border:2px solid var(--sur)}
.gval{font-family:var(--font-mono);font-size:var(--text-xs);color:var(--tx);width:72px;text-align:right;flex-shrink:0}
.gpct{font-family:var(--font-mono);font-size:var(--text-xs);width:44px;text-align:right;flex-shrink:0}

/* indicator pill */
.ipill{background:var(--sur2);border:1px solid var(--bdr);border-radius:var(--r-md);padding:var(--space-3)}
.iname{font-size:var(--text-xs);color:var(--tx-f);text-transform:uppercase;letter-spacing:.06em;margin-bottom:var(--space-1)}
.ival{font-family:var(--font-mono);font-size:var(--text-base);font-weight:600}
.isig{font-size:var(--text-xs);margin-top:var(--space-1)}
/* 强弱语义：A 股惯例 牛/强=红（涨色），熊/弱=绿（跌色） */
.sig-bear{color:var(--fall)}.sig-bull{color:var(--rise)}.sig-neutral{color:var(--wn)}

/* table (engine data / md-body) */
.ft th{font-size:var(--text-xs);font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--tx-f);padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--bdr-hi);text-align:right;white-space:nowrap}
.ft th:first-child{text-align:left}
.ft td{font-family:var(--font-mono);font-size:var(--text-xs);padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--bdr);text-align:right;color:var(--tx-m)}
.ft td:first-child{text-align:left;color:var(--tx-f)}
.ft tr:last-child td{border-bottom:none}

/* ref */
.rtog{display:flex;align-items:center;gap:var(--space-2);padding:var(--space-3) var(--space-4);background:var(--sur2);border-radius:var(--r-md);cursor:pointer;font-size:var(--text-xs);color:var(--tx-m);border:1px solid var(--bdr);user-select:none;transition:background var(--trans);flex-wrap:wrap}
.rtog:hover{background:var(--sur3)}
.rbody{display:none;margin-top:var(--space-3)}
.rbody.open{display:block}
.ref-ok{color:var(--ok)}.ref-err{color:var(--err)}
code{font-family:var(--font-mono);font-size:.85em;background:var(--sur3);padding:1px 5px;border-radius:var(--r-sm);color:var(--tx-m)}

/* verify note */
.vnote{display:flex;align-items:flex-start;gap:var(--space-2);padding:var(--space-2) var(--space-3);background:var(--wn-d);border-radius:var(--r-sm);border-left:2px solid var(--wn);font-size:var(--text-xs);color:var(--tx-m);margin-top:var(--space-3)}
.vnote svg{flex-shrink:0;margin-top:2px}

/* hero 状态要点行（引擎字段直映 + 来源标注） */
.sp{display:flex;gap:var(--space-3);align-items:baseline;padding:var(--space-2) 0;border-bottom:1px solid var(--bdr)}
.sp:last-child{border-bottom:none}
.sp-t{font-size:var(--text-sm);color:var(--tx)}
.sp-s{font-size:var(--text-xs);font-family:var(--font-mono);color:var(--tx-f);white-space:nowrap}

/* chart */
.cw{position:relative;height:220px}
.cw-sm{position:relative;height:160px}

/* md embed (etf_md 输出结构) */
.md-body{font-size:var(--text-sm);line-height:1.75;color:var(--tx-m)}
.md-body h1{font-size:var(--text-xl);color:var(--tx);margin:var(--space-5) 0 var(--space-3);padding-bottom:var(--space-2);border-bottom:1px solid var(--bdr)}
.md-body h2{font-size:var(--text-lg);color:var(--tx);margin:var(--space-5) 0 var(--space-2);padding-bottom:var(--space-2);border-bottom:1px solid var(--bdr)}
.md-body h3{font-size:var(--text-base);color:var(--tx);margin:var(--space-4) 0 var(--space-2)}
.md-body h4{font-size:var(--text-sm);color:var(--tx);margin:var(--space-4) 0 var(--space-2)}
.md-body p{margin:var(--space-2) 0}
.md-body ul,.md-body ol{margin:var(--space-2) 0;padding-left:var(--space-6)}
.md-body li{margin:var(--space-1) 0}
.md-body blockquote{margin:var(--space-3) 0;padding:var(--space-2) var(--space-4);border-left:3px solid var(--ac);background:var(--sur2);border-radius:0 var(--r-md) var(--r-md) 0;color:var(--tx-m)}
.md-body blockquote p{margin:var(--space-1) 0}
.md-body hr{margin:var(--space-4) 0;border:none;border-top:1px solid var(--bdr)}
.md-body strong{color:var(--tx)}
.md-body a{text-decoration:underline}
.md-body .mdt{margin:var(--space-3) 0;font-family:var(--font-mono);font-size:var(--text-xs)}
.md-body .mdt th{font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--tx-f);padding:var(--space-2);border-bottom:1px solid var(--bdr-hi);white-space:nowrap}
.md-body .mdt td{padding:var(--space-2);border-bottom:1px solid var(--bdr);color:var(--tx-m)}
.md-body .mdt tr:last-child td{border-bottom:none}

/* disclaimer */
.disc{font-size:var(--text-xs);color:var(--tx-f);padding:var(--space-4);background:var(--sur2);border-radius:var(--r-md);border:1px solid var(--bdr);line-height:1.8}
.disc strong{color:var(--wn)}

/* scrollbar */
::-webkit-scrollbar{width:5px;height:5px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--bdr-hi);border-radius:3px}

/* sidebar 二级子项（研究备忘 h2 大纲） */
.sbi-sub{padding-left:calc(var(--space-4) + 12px);font-size:var(--text-xs);
  color:var(--tx-f);min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sbi-sub:hover{color:var(--tx)}
.md-body h2{scroll-margin-top:64px}  /* 子项锚点跳转：顶栏 52px + 补偿 */

@media(max-width:900px){
  .app{grid-template-columns:1fr}
  .sidebar{display:none}
  .main{padding:var(--space-4)}
  .g4{grid-template-columns:repeat(2,1fr)}
  .g3,.g2,.g21{grid-template-columns:1fr}
}
"""

# ── HTML 片段构建 ──


def _html_topbar(symbol: str, name: str, price_str: str, change_str: str,
                 price_color: str, chg_color: str) -> str:
    return f'''<header class="topbar">
  <div class="tl">
    <svg width="20" height="20" viewBox="0 0 22 22" fill="none">
      <rect x="1.5" y="1.5" width="19" height="19" rx="4" stroke="currentColor" stroke-width="1.5"/>
      <path d="M4 15L8.5 9L11.5 12L18 5.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>
    invest:a-etf
  </div>
  <div class="td"></div>
  <span class="tn">{_esc(name or symbol)}</span>
  <span class="tc">{_esc(symbol)}</span>
  <span class="tp" style="color:{price_color}">{price_str}</span>
  <span class="tch" style="color:{chg_color}">{change_str}</span>
  <button class="tbtn" data-theme-toggle aria-label="切换主题">
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
  </button>
</header>'''


_H2_RE = re.compile(r'<h2 id="([^"]+)">(.*?)</h2>', re.S)
_MD_TOC_SKIP = "目录"  # md 自带「## 目录」非章节，排除


def _md_h2_outline(md_html: str) -> list[tuple[str, str]]:
    """从 md 渲染产物提取 h2 大纲 [(slug, 纯文本)]。

    数据源用渲染产物而非 md 原文——保证侧栏 href 与最终输出 id 精确一致
    （etf_md 的 GitHub slug 规则变化不失配）。只收 h2；重复 slug 仅收首个；
    无 h2 返回空列表（降级为无子项）。
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for slug, raw in _H2_RE.findall(md_html or ""):
        if slug in seen:
            continue
        seen.add(slug)
        text = _html_mod.unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        if not text or text == _MD_TOC_SKIP:
            continue
        out.append((slug, text))
    return out


def _html_sidebar(md_html: str = "") -> str:
    sub_items = "".join(
        f'<a class="sbi sbi-sub" href="#{slug}" title="{_esc(text)}">{_esc(text)}</a>'
        for slug, text in _md_h2_outline(md_html)
    )
    return f'''<nav class="sidebar">
  <div class="sbl">概览</div>
  <a class="sbi active" href="#overview"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/></svg>产品快照</a>
  <div class="sbl">数据</div>
  <a class="sbi" href="#valuation"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 8v4l3 3"/></svg>指数估值</a>
  <a class="sbi" href="#holdings"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/></svg>持仓透视</a>
  <a class="sbi" href="#quality"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>跟踪质量</a>
  <a class="sbi" href="#history"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 17 9 11 13 15 21 7"/></svg>历史演变</a>
  <a class="sbi" href="#flows"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2v20M2 12l10-10 10 10"/></svg>资金流向</a>
  <div class="sbl">叙事</div>
  <a class="sbi" href="#research"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>研究备忘</a>
{sub_items}
  <a class="sbi" href="#refs"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>数据来源</a>
</nav>'''


def _kpi_card(label: str, value: str, sub: str = "", color: str = "",
              src: str = "") -> str:
    """KPI 卡。`sub` = 读者可见副标题（窗口/单位/估算口径等真实信息）；
    引擎字段路径用 `src` 落到 `data-source` 属性（可追溯，不进读者可见文本，
    2026-10-13 读者呈现）。"""
    color_attr = f' style="color:{color}"' if color else ""
    src_attr = f' data-source="{_esc(src)}"' if src else ""
    sub_html = f'<div class="ks">{_esc(sub)}</div>' if sub else ""
    return (f'<div class="card card-sm"{src_attr}><div class="kl">{_esc(label)}</div>'
            f'<div class="kv"{color_attr}>{value}</div>{sub_html}</div>')


def _ipill(name: str, value: str, sig: str = "", sig_cls: str = "sig-neutral",
           color: str = "") -> str:
    color_attr = f' style="color:{color}"' if color else ""
    sig_html = f'<div class="isig {sig_cls}">{_esc(sig)}</div>' if sig else ""
    return (f'<div class="ipill"><div class="iname">{_esc(name)}</div>'
            f'<div class="ival"{color_attr}>{value}</div>{sig_html}</div>')


def _gauge(label: str, val: str, pct: str, color: str) -> str:
    return (f'<div class="gr"><div class="gn">{_esc(label)}</div>'
            f'<div class="gtrack"><div class="gfill" style="width:{pct}%;background:{color}">'
            f'<div class="gmk" style="background:{color}"></div></div></div>'
            f'<div class="gval">{val}</div>'
            f'<div class="gpct" style="color:{color}">{pct}%</div></div>')


def _vnote(text: str) -> str:
    return (f'<div class="vnote"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/>'
            f'<path d="M12 8v4m0 4h.01"/></svg>{_esc(text)}</div>')


def _flow_uncertainty(summary: dict) -> str:
    """保留引擎的不确定性；旧 payload 缺标记时不推断新状态。"""
    window = summary.get("flow_window") or {}
    if window.get("confirmable") is False:
        return "窗口份额流不可确认：" + str(window.get("note") or "窗口证据未确认")
    return ""


#: category.label 的「未知」族取值（Spot 缺失时 category=unknown；不可当名称用）
_UNKNOWN_CATEGORY_LABELS = {"", "未知", "unknown", "Unknown", "none", "None"}


def _identity_display_name(profile: dict) -> str:
    """名称摘要（R8，2026-10-11 复查）：已封存身份登记优先，未知不冒充名称。

    顺序：category.label（非未知族）→ identity.fund_name（原文核验登记）→
    「身份待核」（identity 存在但无名称且未核验——如 159796 unknown）→
    旧代透明回退（label/profile.name 原样，可能为空）。
    只消费封存字段；不据名称/外部检索反推或改写身份。
    """
    cat = profile.get("category") if isinstance(profile.get("category"), dict) else {}
    label = str((cat or {}).get("label") or "").strip()
    if label not in _UNKNOWN_CATEGORY_LABELS:
        return label
    ident = profile.get("identity") or {}
    fund_name = str(ident.get("fund_name") or "").strip()
    if fund_name:
        return fund_name
    ver = str((ident.get("verification") or {}).get("status") or "")
    if ident and ver != "verified_original":
        return "身份待核"
    return label or str(profile.get("name") or "").strip()


def _html_hero(profile: dict, quote: dict, kline: dict,
               share_history: dict, history: dict) -> str:
    """头部摘要（hero，首屏快览）。全部引擎字段直映，无跨字段计算。

    每格/每句独立降级：字段缺失 → '—' 或整句丢弃。状态描述，非信号。
    hero 不注册为 scroll-spy 目标（不带 <section> 标签，main 顶部插入）。
    """
    price = safe_float(quote.get("price"))
    chg = safe_float(quote.get("change_pct"))
    price_str = _fmt(price, 3) if price is not None else "—"
    price_color = _pos_var(chg) if chg is not None else "var(--tx)"

    cat = profile.get("category") or {}
    vg = profile.get("valuation_guide") or {}

    aum, aum_src = _scale_value(profile)
    pd = profile.get("premium_discount")
    pe = profile.get("index_pe")
    pe_pct = profile.get("index_pe_pct")
    vol_ann = kline.get("volatility_annualized")
    rsi = kline.get("rsi")
    rsi_period = kline.get("rsi_period")

    sh_summary = share_history.get("summary") or {}
    total_flow = sh_summary.get("total_flow_est")
    flow_trend = sh_summary.get("trend")
    recent_days = sh_summary.get("recent_flow_days")
    recent_flow = sh_summary.get("recent_flow_est")
    inflow_days = sh_summary.get("inflow_days")
    outflow_days = sh_summary.get("outflow_days")
    # A3/A4（Codex 消费链阻塞）：窗口标签必须用实际 window_days 与共同起止，
    # 不得固定「20 日」（120/60 日报告会标错窗口）；旧 payload 无该键时回退 20。
    flow_win_days = sh_summary.get("window_days") or 20
    _fw = sh_summary.get("flow_window") or {}
    flow_warning = _flow_uncertainty(sh_summary)
    flow_win_txt = (f"{_fw.get('start')}~{_fw.get('end')}"
                    if _fw.get("start") and _fw.get("end") else "")

    stats = history.get("stats") or {}
    md_stat = stats.get("max_drawdown") or {}
    ah = stats.get("annual_high") or {}

    # ── 8 格 stat（引擎字段路径落 data-source 属性；可见副标题只留窗口/单位/估算口径） ──
    pe_sub = f"历史位置 {_fmt(pe_pct, 1)}%" if pe_pct is not None else ""
    flow_bits = []
    if flow_warning:
        flow_bits.append(str(flow_warning))
    elif flow_trend:
        flow_bits.append(str(flow_trend))
    if flow_win_txt:
        flow_bits.append(f"共同起止 {flow_win_txt}")
    flow_sub = " · ".join(flow_bits)
    rsi_sub = f"RSI({rsi_period})" if rsi_period else ""

    tiles = [
        _kpi_card("最新价", price_str, "", price_color, src="quote.price"),
        _kpi_card("规模代理（亿元）", _fmt(aum) if aum is not None else "—",
                  "份额×交易价估算，非官方资产净值" if aum is not None else "",
                  src=aum_src),
        _kpi_card("折溢价（%）", _fmt_signed(pd, 2) if pd is not None else "—",
                  "", _pos_var(pd), src="profile.premium_discount"),
        _kpi_card("指数 PE", (_fmt(pe) if pe is not None else "—") + ("x" if pe is not None else ""),
                  pe_sub, src="profile.index_pe_pct"),
        _kpi_card("年化波动（%）", _fmt(vol_ann, 1) if vol_ann is not None else "—",
                  "", src="kline.volatility_annualized"),
        _kpi_card("最大回撤（%）",
                  (_fmt_signed(md_stat.get("drawdown_pct"), 1) if md_stat.get("drawdown_pct") is not None else "—"),
                  "", _pos_var(md_stat.get("drawdown_pct")),
                  src="history.stats.max_drawdown.drawdown_pct"),
        _kpi_card(f"{flow_win_days} 日份额流可确认段小计（亿）" if flow_warning else f"{flow_win_days} 日份额流（亿）",
                  (_fmt_signed(total_flow, 2) if total_flow is not None else "—"),
                  flow_sub, _pos_var(total_flow),
                  src="share_history.summary.total_flow_est"),
        _kpi_card("RSI", _fmt(rsi, 1) if rsi is not None else "—", rsi_sub,
                  src="kline.rsi"),
    ]

    # ── 4 条状态要点（任一条件字段缺失 → 整句丢弃；无跨字段计算） ──
    points = []
    # R7（2026-10-11 复查）：窗口位置断言必须与 current_vs_high_pct **同口径**
    # ——该值由 history.history.rows 序列**末值** vs 窗口高点计算
    # （compute_history_stats），旧文案却写「最新价 quote.price」，把交易报价
    # 与净值/收盘序列的窗口距离混写（159920 现场：报价 1.421 vs 净值序列比
    # −15.6%，按报价算应为 −16.14%）。现按 history.source 标注口径、引用真正
    # 使用的历史末值（不用报价/当前 kline 最新净值顶替）；末值或来源缺失/未知
    # → 省略本句（不猜）。
    hist_block = history.get("history") or {}
    hist_rows = hist_block.get("rows") or []
    hist_last = hist_last_date = None
    for row in reversed(hist_rows):
        if isinstance(row, dict):
            v = safe_float(row.get("nav", row.get("close")))
            if v is not None:
                hist_last, hist_last_date = v, str(row.get("date") or "")
                break
    hsource = str(hist_block.get("source") or "")
    # R11（2026-10-11 复查）：复权标注只认 history 块**自身留痕**的 adj_applied。
    # 旧实现按 source 硬编码（nav→复权净值 / baostock→前复权收盘价）——若该链路
    # 实际未复权（adj_applied=False）或未留痕（缺失）就是过度断言。分派：
    # True → 复权/前复权标注；False → 未复权标注；其余（缺失/非布尔）→ 中性
    # 「净值/历史收盘价（复权状态未知）」，不猜。kline.adj_applied 是另一链路
    # 的字段，本句不消费（R7 时曾按 source 推断，属同类缺陷）。
    hadj = hist_block.get("adj_applied")
    if hadj is True:
        pos_label = {"nav": "净值位置：复权净值",
                     "baostock": "历史收盘位置：前复权收盘价"}.get(hsource)
    elif hadj is False:
        pos_label = {"nav": "净值位置：未复权净值",
                     "baostock": "历史收盘位置：未复权收盘价"}.get(hsource)
    else:
        pos_label = {"nav": "净值位置：净值（复权状态未知）",
                     "baostock": "历史收盘位置：历史收盘价（复权状态未知）"}.get(hsource)
    if (pos_label is not None and hist_last is not None
            and stats.get("current_vs_high_pct") is not None and ah.get("date") is not None):
        points.append((f"{pos_label} {_fmt(hist_last, 4)}（{_esc(hist_last_date)}），"
                       f"距窗口高点 {_fmt_signed(stats.get('current_vs_high_pct'))}%"
                       f"（{_fmt(ah.get('close'), 4)} @ {_esc(ah.get('date'))}）",
                       "history.history.rows（末值）· history.stats.current_vs_high_pct"))
    if flow_warning:
        points.append((f"份额流：可确认段小计 {_fmt_signed(total_flow, 2)} 亿；"
                       f"{_esc(flow_warning)}", "share_history.summary.flow_window"))
    elif total_flow is not None and flow_trend:
        seg = f"{flow_win_days} 日 {_fmt_signed(total_flow, 2)} 亿"
        if flow_win_txt:
            seg += f"（{flow_win_txt}）"
        if recent_days is not None and recent_flow is not None:
            seg += f"；近 {recent_days} 日 {_fmt_signed(recent_flow, 2)} 亿"
        if inflow_days is not None and outflow_days is not None:
            seg += f"；{inflow_days} 日流入 / {outflow_days} 日流出"
        points.append((f"份额流：{seg}。趋势状态：{_esc(flow_trend)}",
                       "share_history.summary.total_flow_est"))
    if vol_ann is not None and md_stat.get("drawdown_pct") is not None \
            and md_stat.get("peak_date") is not None and md_stat.get("trough_date") is not None:
        points.append((f"波动/回撤：年化波动 {_fmt(vol_ann, 1)}%；窗口最大回撤 {_fmt_signed(md_stat.get('drawdown_pct'), 1)}%"
                       f"（{_esc(md_stat.get('peak_date'))} → {_esc(md_stat.get('trough_date'))}）",
                       "kline.volatility_annualized · history.stats.max_drawdown"))
    hc = profile.get("hedge_coverage") or {}
    coverage = hc.get("coverage")
    if coverage is None:  # 兼容缺 coverage 键的旧 payload（按期货/期权降级判断）
        coverage = "partial" if (hc.get("futures") or hc.get("options")) else "unknown"
    cov_map = {"none": "无", "low": "有限", "full": "完整", "high": "完整",
               "partial": "部分", "unknown": "未核实"}
    hedges = []
    if hc.get("futures"):
        hedges.append(f"期货 {_esc(hc.get('futures'))}")
    if hc.get("options"):
        hedges.append(f"期权 {_esc(hc.get('options'))}")
    # R13（2026-10-13 复查，B03/B06 消费者缺陷）：对冲覆盖必须消费 verification 状态。
    # 旧实现直映 coverage，把 etf_data._lookup_hedge 产出的静态映射（真实 588000 现场
    # status=unverified、note=未核原文）写成「对冲覆盖：完整」，未核变肯定。
    # 分派：verified_original → 原文已核，正常显示实际覆盖与具体工具；
    # unverified / static_map_only → 待核；缺 verification / unknown / 其余未知 → 未知。
    # 未核态下覆盖度与「具体工具」一律降级为「映射线索」，不按名称或 coverage 猜核验、
    # 不伪造 verified。（本渲染路径仅此一处消费 hedge_coverage 的 coverage/工具字段，已扫描。）
    verif = hc.get("verification")
    vstatus = verif.get("status") if isinstance(verif, dict) else None
    cov_label = cov_map.get(str(coverage), str(coverage))
    hedge_tail = f"（{' / '.join(hedges)}）" if hedges else ""
    # R16（2026-10-13 读者呈现）：只有**原文已核**（verified_original）的对冲信息
    # 进入读者展示；未核/静态映射线索（含「期货 2025 上线/静态映射/覆盖完整」等）
    # 不再作为首屏状态要点——仅保留于 payload 原始数据与诊断记录，避免把未核线索
    # 写成读者断言。未知不改写成「无」：未核即不展示，也不产生已核有/无结论。
    if vstatus == "verified_original":
        points.append((f"对冲覆盖：{_esc(cov_label)}{hedge_tail}",
                       "profile.hedge_coverage.coverage"))

    points_html = "".join(
        f'<div class="sp" data-source="{_esc(s)}"><div class="sp-t">{t}</div></div>'
        for t, s in points
    )

    # ── 一句话总结（分段可选拼接；空字段不输出空段） ──
    bits = []
    display_name = _identity_display_name(profile)
    if display_name:
        bits.append(f"{_esc(display_name)}")
    # R14（2026-10-13 复查，B03/B06 消费者缺陷）：跟踪指数摘要必须优先消费
    # 已核身份 identity.tracked_index（原文核验记录），静态 hedge 映射的
    # index 仅作兜底线索。两者可不一致（510880 静态「红利指数」vs 身份
    # 「上证红利指数」；515050 静态「5G通信」vs「中证 5G 通信主题指数」），
    # 旧实现直取 hedge.index 会把未核静态映射写成产品跟踪标的。
    # R15（2026-10-13 复检，B03/B06 消费者缺陷续）：跟踪摘要**只有身份
    # verification.status=verified_original（原文已核）** 时才肯定显示「跟踪 X」。
    # 旧实现仅凭 identity.tracked_index 名称（未核身份）即肯定跟踪，或在 identity
    # 缺失时回退静态 hedge_coverage.index 也肯定跟踪；两者都不构成已核身份。
    # 其余场景一律不肯定跟踪名称，改为「标的待核 + 映射线索（未核原文）」；
    # 不凭名称或对冲 coverage 确认身份。名称与 hedge 索引两者可不一致
    # （真实 510880 静态「红利指数」vs 身份「上证红利指数」），未核态只作线索。
    _ident = profile.get("identity") or {}
    _ident_ver = str((_ident.get("verification") or {}).get("status") or "")
    _ti_name = str((_ident.get("tracked_index") or {}).get("name") or "").strip()
    _hedge_index = str(hc.get("index") or "").strip()
    _clue_name = _ti_name if (_ti_name and _ti_name != "未知") else (
        _hedge_index if (_hedge_index and _hedge_index != "未知") else "")
    if _ident_ver == "verified_original" and _ti_name and _ti_name != "未知":
        bits.append(f"跟踪 {_esc(_ti_name)}")
    elif _clue_name:
        bits.append(f"标的待核：{_esc(_clue_name)}（映射线索，未核原文）")
    else:
        bits.append("标的待核（无已核身份登记）")
    if pe is not None:
        s = f"指数 PE {_fmt(pe)}x"
        if pe_pct is not None:
            s += f"（历史位置 {_fmt(pe_pct, 1)}%）"
        bits.append(s)
    if flow_warning:
        bits.append("份额流窗口不可确认（仅显示可确认段小计）")
    elif total_flow is not None and flow_trend:
        bits.append(f"{flow_win_days} 日份额 {_esc(flow_trend)} {_fmt_signed(total_flow, 2)} 亿")
    if vg.get("industry"):
        s = f"聚焦 {_esc(vg.get('industry'))}"
        if vg.get("sub_sector") and str(vg.get("sub_sector")) != str(vg.get("industry")):
            s += f" / {_esc(vg.get('sub_sector'))}"
        bits.append(s)
    summary_html = f'<div class="sp-t" style="margin-top:var(--space-4)">{" · ".join(bits)}</div>' if bits else ""

    flags_html = _flags_badges(profile.get("flags"))
    flags_row = ""
    if flags_html:
        flags_row = (f'<div style="margin-top:var(--space-3);display:flex;gap:var(--space-2);'
                     f'flex-wrap:wrap">{flags_html}</div>')

    return f'''<div id="hero-summary" class="card">
  <div class="sh"><span class="st">摘要</span><div class="sd"></div><span class="ss">关键数据 · 市场状态</span></div>
  <div class="g4">
    {"".join(tiles[:4])}
  </div>
  <div class="g4" style="margin-top:var(--space-4)">
    {"".join(tiles[4:])}
  </div>
  {summary_html}
  {points_html}
  {flags_row}
</div>'''


def _section_overview(profile: dict, quote: dict, kline: dict) -> str:
    price = safe_float(quote.get("price"))
    chg = safe_float(quote.get("change_pct"))
    price_str = _fmt(price, 3) if price is not None else "—"
    price_color = _pos_var(chg) if chg is not None else "var(--tx)"
    chg_str = _fmt_signed(chg) + "%" if chg is not None else "—"
    chg_color = "var(--fall)" if (chg is not None and chg < 0) else ("var(--rise)" if (chg is not None and chg > 0) else "var(--tx-m)")

    aum, aum_src = _scale_value(profile)
    pd = profile.get("premium_discount")
    vol_ann = kline.get("volatility_annualized")
    derived = kline.get("derived") or {}
    daily_vol = derived.get("daily_volatility_pct")
    rsi = kline.get("rsi")
    rsi_period = kline.get("rsi_period")
    rsi_sub = f"RSI({rsi_period})" if rsi_period else "RSI"
    rsi_color = _pos_var(None)  # RSI 无正负含义，中性
    rsi_cls = "sig-neutral"
    if safe_float(rsi) is not None and safe_float(rsi) > 70:
        rsi_cls = "sig-bull"
    elif safe_float(rsi) is not None and safe_float(rsi) < 30:
        rsi_cls = "sig-bear"

    nav_ma20 = derived.get("nav_vs_ma20_pct")
    nav_ma60 = derived.get("nav_vs_ma60_pct")
    bol_pos = derived.get("boll_position_pct")

    def pos_sig(v: float | None) -> tuple[str, str]:
        f = safe_float(v)
        if f is None:
            return "—", "sig-neutral"
        if f > 0:
            return f"上方 {f:+.1f}%", "sig-bull"
        if f < 0:
            return f"下方 {f:+.1f}%", "sig-bear"
        return "附近", "sig-neutral"

    s20, c20 = pos_sig(nav_ma20)
    s60, c60 = pos_sig(nav_ma60)
    bol_color = "var(--rise)" if (safe_float(bol_pos) or 0) > 60 else (
        "var(--fall)" if (safe_float(bol_pos) or 0) < 40 else "var(--tx)")
    bol_sig = f"带内位置 {_fmt(bol_pos)}%" if bol_pos is not None else "—"

    flags_html = _flags_badges(profile.get("flags"))
    return f'''<section id="overview">
  <div class="sh"><span class="st">产品快照</span><div class="sd"></div><span class="ss">{_esc(_identity_display_name(profile))}</span></div>
  <div class="g4">
    {_kpi_card("最新价", price_str, f"较昨收 {chg_str}", price_color, src="quote.price")}
    {_kpi_card("规模代理（亿元）", _fmt(aum) if aum is not None else "—",
               "份额×交易价估算，非官方资产净值" if aum is not None else "", src=aum_src)}
    {_kpi_card("折溢价（%）", _fmt_signed(pd, 2) if pd is not None else "—", "", _pos_var(pd), src="profile.premium_discount")}
    {_kpi_card("成交额（元）", _fmt_grouped(quote.get("amount")), "", src="quote.amount")}
  </div>
  <div class="g3" style="margin-top:var(--space-4)">
    {_kpi_card("年化波动（%）", _fmt(vol_ann), "", src="kline.volatility_annualized")}
    {_kpi_card("日均波动（%）", _fmt(daily_vol), "", src="kline.derived.daily_volatility_pct")}
    {_kpi_card(rsi_sub, _fmt(rsi, 1) if rsi is not None else "—", "状态描述，非信号", rsi_color, src="kline.rsi")}
  </div>
  <div class="card" style="margin-top:var(--space-4)">
    <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">NAV 相对均线/布林带</div>
    <div class="g3">
      {_ipill("NAV vs MA20", _fmt_signed(nav_ma20) + "%" if nav_ma20 is not None else "—", s20, c20, _pos_var(nav_ma20))}
      {_ipill("NAV vs MA60", _fmt_signed(nav_ma60) + "%" if nav_ma60 is not None else "—", s60, c60, _pos_var(nav_ma60))}
      {_ipill("BOLL 位置", bol_sig, "boll_position_pct 0%=下轨 100%=上轨", "sig-neutral", bol_color)}
    </div>
    <div style="margin-top:var(--space-3);display:flex;gap:var(--space-3);flex-wrap:wrap">
      {_badge("BOLL 带宽 " + (_fmt(derived.get("boll_bandwidth_pct")) + "%"), "b-ok")}
      {_badge("NAV 距下轨 " + (_fmt_signed(derived.get("nav_to_boll_lower_pct")) + "%"), "b-ok")}
      {_badge("NAV 距上轨 " + (_fmt_signed(derived.get("nav_to_boll_upper_pct")) + "%"), "b-ok")}
    </div>
  </div>
  <div class="card card-sm" style="margin-top:var(--space-4)">
    <div class="kl">引擎自动标记（flags）</div>
    <div style="display:flex;gap:var(--space-2);flex-wrap:wrap">{flags_html or '<span class="badge b-ok">无违规旗标</span>'}</div>
  </div>
</section>'''


def _section_valuation(profile: dict) -> str:
    pe = profile.get("index_pe")
    pct = profile.get("index_pe_pct")
    status = profile.get("index_pe_status")
    vg = profile.get("valuation_guide") or {}
    pe_str = _fmt(pe) if pe is not None else "—"
    # 渲染纪律（2026-09-07 review）：分位不可得/积累中/PE 不可得时禁用
    # 「0% 红色低分位」假象——pct=None 不渲染数值与颜色，只留中性占位文案
    pct_val = safe_float(pct)
    if pe is None:
        pct_str, gauge_color = "不可得", "var(--c1)"  # 文本占位不带 %（模板 {pct_str}）
    elif pct_val is None:
        pct_str, gauge_color = "积累中", "var(--c1)"
    else:
        pct_str = _fmt(pct_val, 1) + "%"
        gauge_color = "var(--rise)" if pct_val > 80 else ("var(--fall)" if pct_val < 20 else "var(--c1)")
    width = max(0.0, min(100.0, pct_val)) if pct_val is not None else 0.0
    status_cls = "b-ok" if status == "mapped" else "b-wn"

    primary = vg.get("primary") if isinstance(vg, dict) else None
    secondary = vg.get("secondary") if isinstance(vg, dict) else None
    pe_timing = vg.get("pe_timing")
    timing_text = "true" if pe_timing else ("false" if pe_timing is not None else "未知")

    guide_rows = ""
    if isinstance(vg, dict) and vg:
        guide_rows = (f'<tr><td>行业/子环节</td><td>{_esc(vg.get("industry", ""))} / {_esc(vg.get("sub_sector", ""))}</td></tr>'
                      f'<tr><td>主要估值指标</td><td>{_esc(primary)}</td></tr>'
                      f'<tr><td>次要指标</td><td>{_esc(secondary)}</td></tr>'
                      f'<tr><td>PE 可用于择时</td><td>{_esc(timing_text)}</td></tr>')

    hint = ("分位越低代表估值越低（相对引擎历史累积窗口；累积长度有限，参考性弱于长历史序列）"
            if pe is not None else
            "该 ETF 未配置 csindex 指数映射或拉取失败——PE 与分位均不可得，勿以空值作低分位解读")
    return f'''<section id="valuation">
  <div class="sh"><span class="st">指数估值</span><div class="sd"></div><span class="ss">csindex PE · 引擎累积分位（非长历史）</span></div>
  <div class="card">
    <div style="font-size:var(--text-xs);color:var(--tx-f);margin-bottom:var(--space-4)">{hint}</div>
    <div class="gr">
      <div class="gn">指数 PE</div>
      <div class="gtrack"><div class="gfill" style="width:{width:.1f}%;background:{gauge_color}"><div class="gmk" style="background:{gauge_color}"></div></div></div>
      <div class="gval">{pe_str}</div><div class="gpct" style="color:{gauge_color}">{pct_str}</div>
    </div>
    <div style="margin-top:var(--space-3)">
      {_badge("index_pe_status: " + str(status), status_cls)}
      {_badge(index_pe_note_short(profile))}
    </div>
    {_vnote(profile.get("index_pe_note") or "指数 PE 历史分位基于引擎累积序列，参考性弱于长历史样本。")}
  </div>
  {('<div class="card" style="margin-top:var(--space-4)">'
     '<div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">估值框架（引擎 valuation_guide）</div>'
     '<table class="ft"><tbody>' + guide_rows + '</tbody></table>'
     '</div>') if guide_rows else ''}
</section>'''


def index_pe_note_short(profile: dict) -> str:
    """PE 徽章文案——按**实际取值口径**出字（R2/T9-3）。

    此前恒返回「PE(1) 股本加权口径」：当最新行「市盈率1」为 NaN、引擎静默回落到
    「市盈率2」时，徽章与数值口径不符（误标）。口径未知时不再臆断为 PE(1)。
    R3：口径文案按 AKShare 官方字段定义（市盈率1=（总股本）P/E1；
    市盈率2=（计算用股本）P/E2），不再写作「流通加权」。
    """
    if profile.get("index_pe") is None:
        return "指数 PE 不可得"
    # 口径常量从 etf_data 导入（不复制字面量）：两处硬编码曾使改名的漂移无测试可捕获
    from etf_data import _PE_CALIBER_CIRCULATING, _PE_CALIBER_SHARE

    caliber = profile.get("index_pe_caliber")
    if caliber == _PE_CALIBER_CIRCULATING:
        return "PE(2) 计算用股本口径"
    if caliber == _PE_CALIBER_SHARE:
        return "PE(1) 总股本口径"
    return "PE 加权口径未标注"


def _section_holdings(holdings: dict) -> str:
    if not holdings.get("available", True) or holdings.get("status") != "ok":
        return f'''<section id="holdings">
  <div class="sh"><span class="st">持仓透视</span><div class="sd"></div><span class="ss">R12</span></div>
  <div class="card"><div style="padding:2rem;text-align:center;color:var(--tx-f)">{_esc(holdings.get("note", "持仓数据不可得"))}</div></div>
</section>'''

    rows = holdings.get("rows") or []
    clusters = holdings.get("clusters") or []
    top1 = holdings.get("top1_pct")
    top5 = holdings.get("top5_sum_pct")
    top10 = holdings.get("top10_sum_pct")

    table_rows = ""
    for i, r in enumerate(rows, start=1):
        table_rows += (f'<tr><td>{i}</td><td style="text-align:left">{_esc(r.get("name", ""))}</td>'
                       f'<td style="text-align:left">{_esc(r.get("code", ""))}</td>'
                       f'<td>{_fmt(r.get("pct"))}</td>'
                       f'<td>{_fmt(r.get("shares"))}</td><td>{_fmt_grouped(r.get("amount"))}</td></tr>')
    cluster_li = "".join(
        f'<div class="gr"><div class="gn" style="width:auto;min-width:130px">{_esc(c.get("cluster", "未归类"))}</div>'
        f'<div class="gtrack"><div class="gfill" style="width:{max(2.0, min(100.0, safe_float(c.get("sum_pct")) or 0.0)):.0f}%;background:var(--c1)"></div></div>'
        f'<div class="gval">{_fmt(c.get("sum_pct"))}%</div></div>'
        for c in clusters
    )
    member_notes = [c.get("members") for c in clusters if c.get("members")]
    member_txt = "；".join(
        ", ".join(f"{m.get('name')} {_fmt(m.get('pct'), 1)}%" for m in ms)
        for ms in member_notes if ms
    )

    scope = holdings.get("holding_scope") or "基金披露前十大（季度报告期，非完整持仓）"
    return f'''<section id="holdings">
  <div class="sh"><span class="st">持仓透视</span><div class="sd"></div><span class="ss">{_esc(holdings.get("report_date", ""))}（{_esc(holdings.get("quarter", ""))}）</span></div>
  {_vnote(f"披露范围：{scope}；集中度分母=占基金资产净值，仅覆盖已披露范围，缺口不按 0、不重归一化。")}
  <div class="g3">
    {_kpi_card("top1", _fmt(top1) + "%" if top1 is not None else "—", "", src="holdings.top1_pct")}
    {_kpi_card("top5 合计", _fmt(top5) + "%" if top5 is not None else "—", "", src="holdings.top5_sum_pct")}
    {_kpi_card("top10 合计", _fmt(top10) + "%" if top10 is not None else "—", "", src="holdings.top10_sum_pct")}
  </div>
  <div class="g21" style="margin-top:var(--space-4)">
    <div class="card">
      <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">前十大持仓（来源: {_esc(holdings.get("source", ""))}）</div>
      <table class="ft"><thead><tr><th>#</th><th>名称</th><th>代码</th><th>占比%</th><th>持股(万股)</th><th>市值(万元)</th></tr></thead>
      <tbody>{table_rows}</tbody></table>
    </div>
    <div class="card">
      <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">子环节聚类（引擎 HOLDINGS_CLUSTER_MAP 聚合）</div>
      <div style="display:flex;flex-direction:column">
        {cluster_li or '<div style="padding:1rem;text-align:center;color:var(--tx-f)">无聚类数据</div>'}
      </div>
      {_vnote("未映射股票归入「未归类」；报告 layer 如有补充归类须标注「AI 归类」。成员: " + member_txt) if member_txt else ""}
      {_vnote(_esc(holdings.get("note", "")))}
    </div>
  </div>
</section>'''


def _section_quality(kline: dict, profile: dict, history: dict | None = None) -> str:
    # R16（2026-10-13 读者呈现）：不再把内部 tr.note / kline._error 原样当产品文案；
    # 缺同口径基准时用读者语言说明，不展示引擎实现状态的故障描述。
    tracking_note = ""
    adj = kline.get("adj_applied")
    tr = profile.get("tracking") or {}
    if tr.get("status") == "available":
        track_value = (f"TD {_fmt_signed(tr.get('td_pct'))}% / "
                       f"TE {_fmt(tr.get('te_pct_annualized'))}%")
        track_note = f"确认性指标（同收益类型）· n={tr.get('sample_n')} · 年化系数 {tr.get('annualization_factor')}"
    elif tr:
        dev = tr.get("price_benchmark_deviation") or {}
        track_value = "未判定"
        # 不回填内部 note / status enum；不知道原因时只说明暂无可比结果，不猜。
        track_note = "暂无可比跟踪结果"
        if dev:
            # 有价格偏离：原因是基金与价格指数分红处理不同；偏离值保留（研究数值，
            # 非确认跟踪误差），但不作为可确认的 TD/TE。
            track_note += ("；基金与价格指数的分红处理不同，这些偏离值用于研究，"
                           "不作为确认性跟踪误差（研究偏离："
                           f"TD {_fmt_signed(dev.get('td_pct'))}%（窗口端点累计） / "
                           f"TE {_fmt(dev.get('te_pct_annualized'))}%"
                           f"，抽样区间 n={dev.get('sample_n')}）")
    else:
        track_value = "未判定"
        track_note = "暂无可比跟踪结果"
    # 渲染修正（2026-09-07 review）：navChart 实际绘制 report.history.history.rows
    # （全年），非 kline.nav_rows（指标计算窗口 ~73 日）——标题行数须与绘制
    # 数据同源，否则「近 73 日」误导为数据只有 3.5 个月
    hist_rows = (history or {}).get("history", {}).get("rows") or []
    nav_caption = (f"近 {_fmt(len(hist_rows), 0)} 个交易日的净值历史"
                   if hist_rows else "净值历史暂不可得")
    return f'''<section id="quality">
  <div class="sh"><span class="st">跟踪质量</span><div class="sd"></div><span class="ss">NAV {_fmt(kline.get("latest_nav"), 3)} @ {_esc(kline.get("latest_nav_date", ""))}</span></div>
  <div class="card">
    <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">{nav_caption}</div>
    <div class="cw"><canvas id="navChart"></canvas></div>
    <div class="vnote"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 8v4m0 4h.01"/></svg>图示为本次净值历史走势。</div>
  </div>
  <div class="card" style="margin-top:var(--space-4)">
    <div class="g3">
      {_kpi_card("复权状态",
                 ("已复权" if adj else "未复权") if adj is not None else "—",
                 "前复权（消除分红/拆分断点）" if adj is True else "",
                 src="kline.adj_applied")}
      {_kpi_card("年化波动（%）", _fmt(kline.get("volatility_annualized")), "",
                 src="kline.volatility_annualized")}
      {_kpi_card("跟踪质量（TD/TE）", track_value, track_note)}
    </div>
    {_vnote(tracking_note) if tracking_note else ""}
  </div>
</section>'''


def _section_history(history: dict, events: dict, playbook: dict) -> str:
    hist = history.get("history") or {}
    stats = history.get("stats")
    avail = hist.get("status") == "available" and stats
    if not avail:
        return f'''<section id="history">
  <div class="sh"><span class="st">历史演变</span><div class="sd"></div><span class="ss">R11a</span></div>
  <div class="card"><div style="padding:2rem;text-align:center;color:var(--tx-f)">{_esc(hist.get("error") or "历史行情数据不可得")}</div></div>
</section>'''

    ah = stats.get("annual_high") or {}
    al = stats.get("annual_low") or {}
    md = stats.get("max_drawdown") or {}
    moves = stats.get("big_move_days") or []

    playbook_html = ""
    if playbook.get("available"):
        rows = "".join(
            f'<tr><td>{(_fmt_signed(safe_float(lv.get("level_pct")), 0) + "%") if safe_float(lv.get("level_pct")) is not None else "—"}</td>'
            f'<td>{_esc(lv.get("state") or "未知")}</td>'
            f'<td style="text-align:left">{_esc(lv.get("verification_depth", ""))}</td></tr>'
            for lv in playbook.get("drawdown_levels") or []
        )
        checklist = "".join(f'<li>{_esc(s)}</li>' for s in playbook.get("checklist") or [])
        dd = playbook.get("current_drawdown") or {}
        cv = playbook.get("current_verification") or {}
        dd_pct = safe_float(dd.get("current_drawdown_pct"))
        if (dd_pct is None or type(cv.get("reached_levels")) is not int
                or "deepest_reached_level_pct" not in cv):
            cv_text = "当前核验深度：未知（缺当前回撤或核验状态）"
        elif cv.get("deepest_reached_level_pct") is not None:
            cv_text = (f"当前核验深度 {_esc(cv.get('deepest_reached_depth', ''))}"
                       f"（已越过 {cv.get('reached_levels')} 档，最深 "
                       f"{_fmt_signed(cv.get('deepest_reached_level_pct'), 0)}%）")
        elif cv.get("reached_levels") == 0:
            cv_text = "当前核验深度：无档位触发（各档均未达）"
        else:
            cv_text = "当前核验深度：未知（核验状态不完整）"
        dd_text = (f"当前回撤（自窗口峰值）{_fmt(dd_pct)}%"
                   f"（{_esc(dd.get('peak_date') or '')} 峰值 {_fmt(dd.get('peak_close'), 4)}"
                   f" → {_esc(dd.get('latest_date') or '')} 收 {_fmt(dd.get('latest_close'), 4)}）"
                   if dd_pct is not None else "当前回撤不可得（旧数据未提供当前回撤证据）")
        playbook_html = f'''<div class="card" style="margin-top:var(--space-4)" id="playbook">
      <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-2)">情景预案（R11c · 回撤档位 → 触发核验深度）</div>
      <div style="font-size:var(--text-xs);color:var(--tx-f);margin-bottom:var(--space-3)">{dd_text} · {cv_text} · {_esc(playbook.get("basis") or "")}</div>
      <table class="ft"><thead><tr><th>回撤档位</th><th>当前状态</th><th>触发核验深度</th></tr></thead><tbody>{rows}</tbody></table>
      <ul style="margin-top:var(--space-3);padding-left:var(--space-6);font-size:var(--text-xs);color:var(--tx-m)">{checklist}</ul>
      {_vnote(playbook.get("disclaimer") or "")}
    </div>'''

    events_html = ""
    if events.get("available"):
        aligned = events.get("aligned") or []
        if aligned:
            erows = "".join(
                f'<tr><td>{_esc(r.get("date", ""))}</td><td style="text-align:left">{_esc(r.get("event", ""))}</td>'
                f'<td style="text-align:left">{_esc("；".join(r.get("同日事实") or []))}</td>'
                f'<td style="text-align:left">{_esc(r.get("可能关联（待验证）") or "")}</td></tr>'
                for r in aligned
            )
            events_html = f'''<div class="card" style="margin-top:var(--space-4)">
          <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">事件-价格对照（R11b）</div>
          <table class="ft"><thead><tr><th>日期</th><th>事件</th><th>同日事实</th><th>可能关联（待验证）</th></tr></thead><tbody>{erows}</tbody></table>
        </div>'''
        else:
            events_html = f'<div class="vnote" style="margin-top:var(--space-4)">{_esc(events.get("note") or "事件文件无对照行")}</div>'
    else:
        events_html = f'<div class="vnote" style="margin-top:var(--space-4)">{_esc(events.get("note") or "事件文件不存在，跳过（不阻断）")}</div>'

    return f'''<section id="history">
  <div class="sh"><span class="st">历史演变</span><div class="sd"></div><span class="ss">{_fmt(stats.get("rows"), 0)} 行 · {_esc(stats.get("date_range", ""))} · {_esc(hist.get("source", ""))}</span></div>
  <div class="g4">
    {_kpi_card("年度高点", _fmt(ah.get("close"), 4), _esc(ah.get("date", "")))}
    {_kpi_card("年度低点", _fmt(al.get("close"), 4), _esc(al.get("date", "")))}
    {_kpi_card("最大回撤", _fmt(md.get("drawdown_pct")) + "%", f'{_fmt(md.get("peak_close"), 4)} @ {_esc(md.get("peak_date", ""))} → {_fmt(md.get("trough_close"), 4)} @ {_esc(md.get("trough_date", ""))}')}
    {_kpi_card("当前 vs 高点", _fmt_signed(stats.get("current_vs_high_pct")) + "%", "", src="stats.current_vs_high_pct")}
  </div>
  <div class="g4" style="margin-top:var(--space-4)">
    {_kpi_card("当前 vs 低点", _fmt_signed(stats.get("current_vs_low_pct")) + "%", "", src="stats.current_vs_low_pct")}
    {_kpi_card("|±5%| 交易日", str(stats.get("big_move_days_count", len(moves))), f"上行 {stats.get('big_move_up_days', 0)} / 下行 {stats.get('big_move_down_days', 0)}")}
    {_kpi_card("MA20 / MA60 / MA120", f'{_fmt(stats.get("ma20"))} / {_fmt(stats.get("ma60"))} / {_fmt(stats.get("ma120"))}', "", src="stats.ma*")}
    {_kpi_card("ATR14", _fmt(stats.get("atr14"), 4), (f'{_fmt(stats.get("atr14_pct"), 2)}%' if stats.get("atr14_pct") is not None else ""))}
  </div>
  <div class="card" style="margin-top:var(--space-4)">
    <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">走势与大幅波动日（引擎 big_move_days · |涨跌幅|≥5%）</div>
    <div class="cw"><canvas id="historyChart"></canvas></div>
    <div class="vnote"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 8v4m0 4h.01"/></svg>NAV 序列与事件清单直接引用引擎字段；阶段划分见「研究备忘」全文。</div>
  </div>
  {playbook_html}
  {events_html}
</section>'''


def _section_flows(sector_flow: dict, peers: dict, share_history: dict, kline: dict) -> str:
    sf_block = ""
    if sector_flow.get("available"):
        rows = "".join(
            f'<tr><td style="text-align:left">{_esc(r.get("industry", ""))}</td>'
            f'<td style="color:{_pos_var(r.get("net_1d"))}">{_fmt_signed(r.get("net_1d"))}</td>'
            f'<td style="color:{_pos_var(r.get("net_3d"))}">{_fmt_signed(r.get("net_3d"))}</td>'
            f'<td style="color:{_pos_var(r.get("net_5d"))}">{_fmt_signed(r.get("net_5d"))}</td>'
            f'<td style="color:{_pos_var(r.get("net_10d"))}">{_fmt_signed(r.get("net_10d"))}</td>'
            f'<td>{_fmt_signed(r.get("chg_10d"))}</td>'
            f'<td style="text-align:left">{_esc(r.get("trend_label", ""))} · {_esc(r.get("trend_detail", ""))}</td>'
            f'<td>{_fmt_signed(r.get("trend_5d"))}</td></tr>'
            for r in sector_flow.get("industries") or []
        )
        sf_block = f'''<div class="card">
      <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">行业资金流趋势（R15 · 同花顺大单口径 · 亿元 · {_esc(sector_flow.get("sw_name", ""))}）</div>
      <table class="ft"><thead><tr><th>行业</th><th>1日</th><th>3日</th><th>5日</th><th>10日</th><th>10日涨跌%</th><th>趋势标签 / 详情</th><th>5日Δ</th></tr></thead><tbody>{rows}</tbody></table>
      <div class="cw" style="margin-top:var(--space-4)"><canvas id="sectorFlowChart"></canvas></div>
      <div class="vnote"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 8v4m0 4h.01"/></svg>as_of={_esc(sector_flow.get("as_of", ""))} · history_days={_esc(sector_flow.get("history_days", ""))} · 趋势标签为数据所示的状态（证据非信号），不做方向性预测。</div>
    </div>'''
    else:
        sf_block = f'<div class="card"><div style="padding:1.5rem;text-align:center;color:var(--tx-f)">{_esc("；".join(sector_flow.get("notes") or ["行业资金流不可得"]))}</div></div>'

    peers_block = ""
    if peers.get("available"):
        names = peers.get("names") or {}
        prow = ""
        for r in peers.get("flow", {}).get("rows") or []:
            code = r.get("symbol", "")
            # 旧 payload 兼容：无 flow_total_e 键的行回退 flow_20d_e；
            # **键存在但为 None**（长窗口别名失效/不可得行）不得回退造数。
            if "flow_total_e" in r:
                flow_cell = r.get("flow_total_e")
            else:
                flow_cell = r.get("flow_20d_e")
            row_warning = _flow_uncertainty(r)
            if not row_warning and r.get("confirmable") is False:
                row_warning = "窗口份额流不可确认：" + str(r.get("note") or "窗口证据未确认")
            partial_label = "（可确认段小计）" if row_warning else ""
            prow += (f'<tr><td style="text-align:left">{_esc(names.get(code, code))}</td>'
                     f'<td style="text-align:left">{_esc(code)}</td>'
                     f'<td style="color:{_pos_var(flow_cell)}">{_fmt_signed(flow_cell)}{partial_label}</td>'
                     f'<td style="color:{_pos_var(r.get("flow_5d_e"))}">{_fmt_signed(r.get("flow_5d_e"))}{partial_label}</td>'
                     f'<td>{_fmt_signed(r.get("share_change_pct"))}</td>'
                     f'<td style="text-align:left">{_esc(row_warning or r.get("trend", ""))}</td></tr>')
        rs = peers.get("rs") or {}
        rank = rs.get("rank_20d") or {}
        peer_note = (
            f"{_esc(peers.get('peer_source', ''))} · 窗口 "
            f"{_esc(peers.get('flow', {}).get('window_days', 20))} 日 · "
            "RS 基准=同赛道等权均值，20 日收益排名 "
            f"{_esc(rank.get('rank', '?'))}/{_esc(rank.get('total', '?'))}（20 日窗口）"
        )
        comparison_note = (peers.get("flow") or {}).get("common_window_note")
        if comparison_note:
            peer_note += " · " + _esc(comparison_note)
        peers_block = f'''<div class="card" style="margin-top:var(--space-4)">
      <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">同赛道资金流对比（R13 · Tushare 份额×均价估算 · 亿元）</div>
      <table class="ft"><thead><tr><th>名称</th><th>代码</th><th>窗口流</th><th>5日流</th><th>份额变化%</th><th>趋势</th></tr></thead><tbody>{prow}</tbody></table>
      <div class="g3" style="margin-top:var(--space-3)">
        {_ipill("RS 最新", _fmt(rs.get("rs_latest"), 1), "100 = 与基准持平（首对齐点归一化）", "sig-neutral", _pos_var(rs.get("rs_change")) if rs.get("rs_change") else "")}
        {_ipill("RS 窗口起点", _fmt(rs.get("rs_window_start"), 1), f"n={_esc(rs.get('n', ''))}", "sig-neutral")}
        {_ipill("RS 20日变化", _fmt_signed(rs.get("rs_change"), 1), "相对强弱状态参考，非信号", "sig-neutral", _pos_var(rs.get("rs_change")))}
      </div>
      {_vnote(peer_note)}
    </div>'''
    else:
        peers_block = f'<div class="card" style="margin-top:var(--space-4)"><div style="padding:1.5rem;text-align:center;color:var(--tx-f)">{_esc("；".join(peers.get("notes") or ["同赛道对比不可得"]))}</div></div>'

    sh_row = ""
    if share_history.get("available"):
        s = share_history.get("summary") or {}
        warning = _flow_uncertainty(s)
        flow_title = "份额流可确认段小计（亿）" if warning else "份额流合计（亿）"
        flow_note = _esc(warning) if warning else f"{_esc(s.get('trend', ''))}"
        segment_note = "仅可确认区段；近端流量亦为区段小计 · " if warning else ""
        sh_row = (f'<div class="g4" style="margin-top:var(--space-4)">'
                  f'{_kpi_card(flow_title, _fmt_signed(s.get("total_flow_est"), 2), flow_note, _pos_var(s.get("total_flow_est")))}'
                  f'{_kpi_card("份额变化（万份，含未确认段）" if warning else "份额变化（万份）", _fmt_grouped(s.get("share_total_change")), "", src="share_history.summary")}'
                  f'{_kpi_card("流入/流出天数", f"{s.get('inflow_days', '—')} / {s.get('outflow_days', '—')}", f"{segment_note}近端{s.get('recent_flow_days', '—')}日 {_fmt_signed(s.get('recent_flow_est'), 2)} 亿")}'
                  f'{_kpi_card("日均成交（亿）", _fmt(s.get("avg_amount_e")), f"峰值 {_fmt(s.get("max_amount_e"))}")}'
                  f'</div>')
    shares_avail = share_history.get("available") and bool(share_history.get("rows"))

    return f'''<section id="flows">
  <div class="sh"><span class="st">资金流向与趋势</span><div class="sd"></div><span class="ss">R13 / R15 · 大单口径 + 份额口径</span></div>
  {sf_block}
  {sh_row if sh_row else ""}
  <div class="card" style="margin-top:var(--space-4)">
    <div style="font-size:var(--text-sm);font-weight:600;margin-bottom:var(--space-3)">份额资金流与收盘价（近 {_esc(str((share_history.get('summary') or {}).get('window_days') or 20))} 日 · Tushare fund_share）</div>
    <div class="cw"><canvas id="shareFlowChart"></canvas></div>
    {'<div class="vnote">近 ' + _esc(str((share_history.get('summary') or {}).get('window_days') or 20)) + ' 日份额流 + 收盘价；T+1 延迟，最新 1-2 日字段可能为空；份额变化与资金流合计共同起止（flow_window）。' + _esc(share_history.get('caliber_note') or '') + '</div>' if shares_avail else ''}
  </div>
  {peers_block}
</section>'''


def _section_research(md_html: str, research: dict | None = None) -> str:
    return render_research_section(md_html, research)


def _refs_rows(payload: dict) -> list[tuple[str, str, str]]:
    """从封存数据实际 source / 来源记录生成「数据来源」表行（读者可核对）。

    只登记本次**实际使用**且能证明成功的来源（R05/B06，2026-10-13 读者呈现）：
    - 实际数据来源字段：有效 kline.source；available 且有 rows 的 share_history；
      quote.source；holdings(status=ok)+source；
    - 已核身份 ``profile.identity.evidence``（**list[dict]**）的原文 URL/定位
      （``url="同上"`` 只承接已知上一 URL 或省略，**不编造**；未核不标原文已核）；
    - index_pe：仅凭 ``profile.index_pe_note`` 明示来源（如「来源: csindex ...」）
      + 有效非空 index_pe 登记；
    - 该维度 ``status="available"`` 且 ``source_trace`` 中 ``outcome=ok``
      （兼容旧 bool ``available``）的真实成功来源。
    静态 ``source_record.channel``、``attempted_sources``、失败/未执行 trace
    **不能独自证明成功**；未知不编造。
    """
    profile = payload.get("profile") or {}
    quote = payload.get("quote") or {}
    kline = payload.get("kline") or {}
    holdings = payload.get("holdings") or {}
    research = payload.get("research") or {}
    share_history = payload.get("share_history") or {}
    dims = ((payload.get("data_status") or {}).get("dimensions") or {})

    def fmt_fee_source(src) -> str:
        """费率来源可能是 dict：格式化 title/version/url/locator，禁止 str(dict)。"""
        if isinstance(src, dict):
            title = str(src.get("source_type") or src.get("title") or "").strip()
            ver = str(src.get("version") or "").strip()
            loc = str(src.get("locator") or src.get("as_of") or "").strip()
            url = str(src.get("url") or "").strip()
            parts = [x for x in (title, ver if ver != title else "") if x]
            if loc:
                parts.append(f"定位：{loc}")
            if url:
                parts.append(url)
            return " ｜ ".join(parts)
        return str(src or "").strip()

    def dim_available(rec) -> bool:
        """维度成功性：优先实际字段 status=="available"；旧 bool available 兼容。"""
        if not isinstance(rec, dict):
            return False
        st = str(rec.get("status") or "").strip().lower()
        if st:
            return st == "available"
        return bool(rec.get("available"))

    def ok_sources(name: str) -> list[str]:
        """该维度实际 available 且 source_trace outcome=ok 的真实成功来源。"""
        rec = dims.get(name) or {}
        if not dim_available(rec):
            return []
        out: list[str] = []
        for t in (rec.get("source_trace") or []):
            if not isinstance(t, dict):
                continue
            if str(t.get("outcome") or "").lower() != "ok":
                continue
            s = str(t.get("source") or "").strip()
            if s and s not in out:
                out.append(s)
        return out

    rows: list[tuple[str, str, str]] = []

    # 行情报价：只认 producer 结构化 quote.source（键缺失/None = 来源未知）
    if str(quote.get("status") or "") == "available" and str(quote.get("source") or "").strip():
        rows.append(("行情报价", str(quote.get("source")).strip(), "查询时点快照"))

    # 净值序列：nav 的 source 仅在 kline 有效（status=available）时采纳
    if str(kline.get("status") or "") == "available":
        nav_src = str(kline.get("source") or "").strip() or " / ".join(ok_sources("nav"))
        if nav_src:
            rows.append(("净值序列", nav_src,
                         "前复权" if kline.get("adj_applied") else "复权状态未知"))

    # 份额与资金流：share_history 的 source 仅在 available 且有 rows 时采纳
    if bool(share_history.get("available")) and (share_history.get("rows") or []):
        sh_src = (str(share_history.get("source") or "").strip()
                  or " / ".join(ok_sources("share_history")))
        if sh_src:
            rows.append(("份额与资金流", sh_src, "份额估算（方向标签，非申赎）"))

    if str(holdings.get("status") or "") == "ok" and str(holdings.get("source") or "").strip():
        rows.append(("持仓披露", str(holdings.get("source")).strip(),
                     "采集渠道页面，非原披露"))

    # 指数估值：仅凭 profile.index_pe_note 明示来源 + 有效非空 index_pe 登记
    pe_src = ""
    if dim_available(dims.get("index_pe") or {}):
        idx = str(profile.get("index_pe") or "").strip()
        note = str(profile.get("index_pe_note") or "")
        m = re.match(r"\s*来源\s*[:：]\s*([^，,；;（(]+)", note)
        if idx not in ("", "None", "nan") and m:
            pe_src = m.group(1).strip()
    if not pe_src:
        pe_src = " / ".join(ok_sources("index_pe"))
    if pe_src:
        rows.append(("指数估值", pe_src, "指数公司口径"))

    # 身份/标的：优先实际 profile.identity.evidence（list[dict]）的 URL/定位
    identity = profile.get("identity") or payload.get("identity") or {}
    if isinstance(identity, dict):
        ver = identity.get("verification") or {}
        ev = identity.get("evidence")
        if str(ver.get("status") or "") == "verified_original" and isinstance(ev, list):
            last_url = ""
            seen: set[tuple[str, str]] = set()
            idx = 0
            for e in ev:
                if not isinstance(e, dict):
                    continue
                url = str(e.get("url") or "").strip()
                if url.startswith("同上"):
                    url = last_url  # 只承接已知上一 URL；无则省略，绝不编造
                elif url:
                    last_url = url
                loc = str(e.get("locator") or "").strip()
                key = (url, loc)
                if key in seen or not (url or loc):
                    continue
                seen.add(key)
                parts = [p for p in (url, f"定位：{loc}" if loc else "") if p]
                idx += 1
                dim_name = "身份/标的" if idx == 1 else f"身份/标的（证据 {idx}）"
                rows.append((dim_name, " ｜ ".join(parts), "原文已核"))

    # 费率材料：只在 producer status=ok 时登记；给材料日期/版本，不冒称现行
    fee = profile.get("fees") or {}
    fee_src = fmt_fee_source(fee.get("source"))
    if str(fee.get("status") or "") == "ok" and fee_src:
        rows.append(("费率材料", fee_src, "版本费率（材料日期/版本；非现行声明）"))

    for s in (research.get("sources") or []):
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        title = str(s.get("title") or "").strip()
        url = str(s.get("url") or "").strip()
        rows.append((f"经营原文 {sid}".strip(), f"{title} {url}".strip(), "已读原文"))
    return rows


def _section_refs(payload: dict, events: dict, playbook: dict) -> str:
    rows = _refs_rows(payload)
    if rows:
        tr_html = "".join(
            f'<tr><td>{_esc(d)}</td><td>{_esc(src)}</td><td>{_esc(note)}</td></tr>'
            for d, src, note in rows
        )
        body = f'''<table>
        <thead><tr>
          <td style="font-size:var(--text-xs);font-weight:600;color:var(--tx-f);text-transform:uppercase;padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--bdr-hi)">维度</td>
          <td style="font-size:var(--text-xs);font-weight:600;color:var(--tx-f);text-transform:uppercase;padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--bdr-hi)">实际来源（接口 / 披露）</td>
          <td style="font-size:var(--text-xs);font-weight:600;color:var(--tx-f);text-transform:uppercase;padding:var(--space-2) var(--space-3);border-bottom:1px solid var(--bdr-hi)">说明</td>
        </tr></thead>
        <tbody>{tr_html}</tbody>
      </table>'''
    else:
        body = '<div class="vnote">来源信息未随此数据提供。</div>'
    return f'''<section id="refs">
  <div class="sh"><span class="st">数据来源</span><div class="sd"></div><span class="ss">本次实际使用的来源 · 可追溯</span></div>
  <div class="rtog" onclick="this.nextElementSibling.classList.toggle('open');this.querySelector('.ra').textContent=this.nextElementSibling.classList.contains('open')?'▴':'▾'">
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>
    展开数据来源表<span class="ra" style="margin-left:auto">▾</span>
  </div>
  <div class="rbody">
    <div class="card" style="margin-top:var(--space-3)">
      {body}
    </div>
  </div>
</section>'''


def quote_ok(quote) -> bool:
    return bool(quote and quote.get("status") == "available")


def _html_risk_banner() -> str:
    return (
        '<div class="disc" style="margin-bottom:var(--space-4);border-left:3px solid var(--wn)">'
        '<strong>⚠ 风险提示</strong> — 本报告由 invest-a-etf 自动化引擎生成，'
        '仅供学习研究参考，<strong>不构成任何投资建议、买卖指令或目标价预测</strong>。'
        '</div>'
    )


def _html_disclaimer() -> str:
    return (
        '<div class="disc"><strong>⚠ 免责声明</strong> — 本报告由 invest-a-etf 自动化引擎生成，'
        '仅供学习研究参考，<strong>不构成任何投资建议、买卖指令或目标价预测</strong>。'
        '所有技术指标均为市场状态描述，非交易信号；情景参考价带为分析情景权重，'
        '假设≠预测（见「研究备忘」多情景参考节）。'
        '数据来源见上文 References 表，可能与实际公告存在差异，请以交易所公告为准。'
        '</div>'
    )


# ── JS：数据注入 + renderCharts（主题切换 destroy/rebuild） ──

_HTML_APP_SCRIPT_LOGIC = r"""
// theme
(function(){
  const btn=document.querySelector('[data-theme-toggle]'),html=document.documentElement;
  let t='dark';html.setAttribute('data-theme',t);
  btn&&btn.addEventListener('click',()=>{
    t=t==='dark'?'light':'dark';html.setAttribute('data-theme',t);
    btn.innerHTML=t==='dark'?'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>':'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="5"/><path d="M12 1v2M12 21v2M4.22 4.22l1.42 1.42M18.36 18.36l1.42 1.42M1 12h2M21 12h2M4.22 19.78l1.42-1.42M18.36 5.64l1.42-1.42"/></svg>';
    renderCharts();
  });
})();

// sidebar active（click + scroll 跟随）
document.querySelectorAll('.sbi').forEach(el=>el.addEventListener('click',()=>{
  document.querySelectorAll('.sbi').forEach(e=>e.classList.remove('active'));
  el.classList.add('active');
}));
(function(){
  if(!window.IntersectionObserver)return;
  const spy=new IntersectionObserver(es=>{
    es.forEach(en=>{
      if(!en.isIntersecting)return;
      const a=document.querySelector('.sbi[href="#'+en.target.id+'"]');
      if(!a)return;
      document.querySelectorAll('.sbi').forEach(e=>e.classList.remove('active'));
      a.classList.add('active');
    });
  },{rootMargin:'-15% 0px -75% 0px'});
  document.querySelectorAll('section[id], article.md-body h2[id]').forEach(s=>spy.observe(s));
})();

// charts
let charts={};
function renderCharts(){
  Object.values(charts).forEach(c=>c.destroy());charts={};
  if(typeof Chart==='undefined')return;
  const isDark=document.documentElement.getAttribute('data-theme')!=='light';
  const tc=isDark?'#8892a4':'#6b7a99',gc=isDark?'rgba(255,255,255,.06)':'rgba(0,0,0,.06)';
  // 轴刻度用更高对比亮色（深色主题下刻度密度高，需比 tooltip 文字更亮一档）
  const tcAxis=isDark?'#a9b4c7':'#526180';
  const tt={backgroundColor:isDark?'#1c2128':'#fff',titleColor:isDark?'#e2e8f0':'#1a2030',bodyColor:tc,borderColor:isDark?'rgba(255,255,255,.1)':'rgba(0,0,0,.1)',borderWidth:1};
  // A 股惯例：涨=红 跌=绿
  const upBg=isDark?'rgba(248,113,113,.6)':'rgba(220,38,38,.6)',dnBg=isDark?'rgba(52,211,153,.6)':'rgba(5,150,105,.6)';
  const upBd=isDark?'#f87171':'#dc2626',dnBd=isDark?'#34d399':'#059669';
  const xs={ticks:{color:tcAxis,autoSkip:true,maxTicksLimit:10,font:{family:'IBM Plex Mono',size:11}},grid:{color:'transparent'}};
  const ys={ticks:{color:tcAxis,font:{family:'IBM Plex Mono',size:11}},grid:{color:gc}};
  const hoverCur=(evt,items)=>{if(evt&&evt.native){evt.native.target.style.cursor=items&&items.length?'pointer':'default';}};
  const byDate=(a,b)=>a.date<b.date?-1:1;

  // NAV 250d
  const hist=report.history&&report.history.history&&report.history.history.rows||[];
  if(hist.length>0){
    const rows=[...hist].sort(byDate);
    charts.nav=new Chart(document.getElementById('navChart'),{type:'line',data:{labels:rows.map(r=>r.date),datasets:[{label:'NAV',data:rows.map(r=>r.nav),borderColor:'#38bdf8',backgroundColor:'rgba(56,189,248,.12)',fill:true,tension:.25,pointRadius:0,borderWidth:1.5}]},options:{responsive:true,maintainAspectRatio:false,onHover:hoverCur,plugins:{legend:{display:false},tooltip:{...tt,mode:'index',intersect:false}},scales:{x:xs,y:ys}}});
  }

  // big move days bars
  const mv=report.history&&report.history.stats&&report.history.stats.big_move_days||[];
  if(mv.length>0){
    charts.mv=new Chart(document.getElementById('historyChart'),{type:'bar',data:{labels:mv.map(r=>r.date),datasets:[{label:'|涨跌幅|≥5%',data:mv.map(r=>r.change_pct),backgroundColor:mv.map(r=>r.change_pct>0?upBg:dnBg),borderColor:mv.map(r=>r.change_pct>0?upBd:dnBd),borderWidth:1,borderRadius:3}]},options:{responsive:true,maintainAspectRatio:false,onHover:hoverCur,plugins:{legend:{display:false},tooltip:{...tt}},scales:{x:xs,y:ys}}});
  }

  // share flow dual-axis
  const shRows=(report.share_history&&report.share_history.rows)||[];
  const sh=shRows.filter(r=>r.flow_est!=null);
  if(sh.length>0){
    charts.shareFlow=new Chart(document.getElementById('shareFlowChart'),{type:'bar',data:{labels:sh.map(r=>r.date),datasets:[
      {type:'bar',label:'份额净流入(亿)',data:sh.map(r=>r.flow_est),backgroundColor:sh.map(r=>r.flow_est>0?upBg:dnBg),borderColor:sh.map(r=>r.flow_est>0?upBd:dnBd),borderWidth:1,borderRadius:3,yAxisID:'yFlow',order:2},
      {type:'line',label:'收盘价',data:sh.map(r=>r.close),borderColor:isDark?'rgba(226,232,240,.9)':'rgba(30,40,60,.9)',borderWidth:1.5,pointRadius:3,pointBackgroundColor:isDark?'#e2e8f0':'#1e2840',tension:.3,yAxisID:'yPrice',order:1}
    ]},options:{responsive:true,maintainAspectRatio:false,onHover:hoverCur,interaction:{mode:'index',intersect:false},plugins:{legend:{display:true,position:'top',labels:{color:tc,font:{size:11},boxWidth:10,padding:10}},tooltip:{...tt,callbacks:{label:ctx=>{if(ctx.datasetIndex===0)return ' 净流入: '+(ctx.raw>0?'+':'')+ctx.raw.toFixed(2)+'亿';return ' 收盘价: '+ctx.raw;}}}},scales:{x:{...xs,grid:{color:'transparent'}},yFlow:{...ys,position:'left',title:{display:true,text:'净流入(亿)',color:tc,font:{size:10,family:'IBM Plex Mono'}}},yPrice:{position:'right',grid:{color:'transparent'},ticks:{color:tcAxis,font:{family:'IBM Plex Mono',size:11}},title:{display:true,text:'收盘价',color:tc,font:{size:10,family:'IBM Plex Mono'}}}}}});
  }

  // sector flow grouped bars
  const inds=(report.sector_flow&&report.sector_flow.industries)||[];
  if(inds.length>0){
    const cols=['#38bdf8','#818cf8','#34d399'];
    charts.sf=new Chart(document.getElementById('sectorFlowChart'),{type:'bar',data:{labels:inds.map(r=>r.industry),datasets:[
      {label:'1日',data:inds.map(r=>r.net_1d),backgroundColor:'rgba(56,189,248,.55)',borderColor:'#38bdf8',borderWidth:1,borderRadius:3},
      {label:'5日',data:inds.map(r=>r.net_5d),backgroundColor:'rgba(129,140,248,.55)',borderColor:'#818cf8',borderWidth:1,borderRadius:3},
      {label:'10日',data:inds.map(r=>r.net_10d),backgroundColor:'rgba(52,211,153,.55)',borderColor:'#34d399',borderWidth:1,borderRadius:3}
    ]},options:{responsive:true,maintainAspectRatio:false,onHover:hoverCur,plugins:{legend:{display:true,position:'top',labels:{color:tc,font:{size:11},boxWidth:10,padding:10}},tooltip:{...tt}},scales:{x:xs,y:ys}}});
  }

}


window.addEventListener('load',renderCharts);
"""


def _build_data_js(payload: dict) -> str:
    """报告 JSON 注入（</ 转义防 script 截断；数据行与逻辑分离）。"""
    payload_json = (json.dumps(payload, ensure_ascii=False, default=default_serializer)
                     .replace("</", "<\\/")
                     .replace("\u2028", "\\u2028")
                     .replace("\u2029", "\\u2029"))  # 全量审查 P2：U+2028/29 截断脚本
    return (
        "// data\nconst report=" + payload_json + ";\n"
        + _HTML_APP_SCRIPT_LOGIC
    )


# ── 主入口 ──


def render_etf_html(payload: dict[str, Any], *, md_text: str | None = None,
                    generation: dict | None = None) -> str:
    """生成 invest-a-etf HTML 报告（仪表盘 + md 全文原样嵌入）。

    Args:
        payload: report 形状的 dict（profile/quote/kline/share_history/history/events/
            playbook + 可选 holdings/peers/sector_flow 合并键）。
        md_text: 三层复检后的 md 研究备忘全文（原样嵌入；不支持语法 raise
            MarkdownSubsetError——由调用方决定退出码）。
        generation: 同代输入元信息（B05）：`{same_generation, payload_hash,
            frozen_at, generated_at}`（CLI 只读冻结 payload 时必有）。缺省时
            不渲染代际行（渲染器单元测试/离线重放路径）。
    """
    profile = payload.get("profile") or {}
    quote = payload.get("quote") or {}
    kline = payload.get("kline") or {}
    history = payload.get("history") or {}
    events = payload.get("events") or {}
    playbook = payload.get("playbook") or {}

    symbol = str(payload.get("symbol", ""))
    # R8：名称消费已封存身份登记（category 未知时用 identity.fund_name/待核，
    # 不再把 Spot 缺失的「未知」当名称）；缺字段旧代透明降级。
    name = _identity_display_name(profile)
    if not name:
        name = profile.get("name") or ""

    price = safe_float(quote.get("price"))
    price_str = _fmt(price, 3) if price is not None else "—"
    chg = safe_float(quote.get("change_pct"))
    chg_str = _fmt_signed(chg) + "%" if chg is not None else "—"
    price_color = _pos_var(chg) if chg is not None else "var(--tx)"
    chg_color = "var(--fall)" if (chg is not None and chg < 0) else ("var(--rise)" if (chg is not None and chg > 0) else "var(--tx-m)")

    md_html = render_markdown(md_text) if md_text else ""

    topbar = _html_topbar(symbol, name, price_str, chg_str, price_color, chg_color)
    sidebar = _html_sidebar(md_html)
    hero_html = _html_hero(profile, quote, kline,
                           payload.get("share_history") or {}, history)
    risk_banner = _html_risk_banner()
    disclaimer = _html_disclaimer()

    gen_hash = str((generation or {}).get("payload_hash") or "")
    gen_meta_tag = (f'<meta name="invest-generation" content="{_esc(gen_hash)}">'
                    if gen_hash else "")
    # R16（2026-10-13 读者呈现）：代际 hash/frozen_at 属工程调试信息，不再渲染为
    # 可见卡片；保留 <meta name="invest-generation">、完整数据 JSON 与 QC 绑定以便追溯。

    sections = [
        _section_overview(profile, quote, kline),
        _section_valuation(profile),
        _section_holdings(payload.get("holdings") or {"available": False, "note": "持仓数据未采集（可运行 etf.py holdings）"}),
        _section_quality(kline, profile, history),
        _section_history(history, events, playbook),
        _section_flows(payload.get("sector_flow") or {"available": False, "notes": []},
                       payload.get("peers") or {"available": False, "notes": []},
                       payload.get("share_history") or {},
                       kline),
        _section_research(md_html, payload.get("research")),
        _section_refs(payload, events, playbook),
    ]

    # R24（2026-10-30）：有 md 全文时，读者先读研究正文，再读 KPI/图表/仪表盘。
    # 研究正文仍是既有 _section_research(...) 的同一块（含 payload 研究覆盖
    # 卡与 md 原样嵌入），只调整既有块的阅读顺序；无 md 时保持原布局。
    if md_text:
        main_body = "\n".join([risk_banner, sections[6], hero_html,
                               *sections[:6], sections[7], disclaimer])
    else:
        main_body = "\n".join([risk_banner, hero_html, *sections, disclaimer])

    chart_js = _load_chart_js()
    data_js = _build_data_js(payload)

    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
{gen_meta_tag}
<title>{_esc(f"{symbol} {name}")} — invest:a-etf 研究报告</title>
<style>
{_HTML_CSS}
</style>
</head>
<body>
<div class="app">
{topbar}
{sidebar}
<main class="main">
{main_body}
</main>
</div>

<script>
{chart_js}
</script>
<script>
{data_js}
</script>
</body>
</html>"""
