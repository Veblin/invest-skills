"""Reader-first Markdown and offline HTML renderers for Insight ReportModel.

阅读顺序（C01/C02，v0.3.3）：
- 首尾各一条完整风险声明；
- 两条独立状态轴用读者语言分开：``研究分析``（analysis.json 是否提供）与
  ``引擎数据与规则检查``（completion 决定）——**不把 completion=complete 叫
  「分析完成」**；
- 有分析注入时，风险声明后先给模型撰写的分析合成，引擎结论/规则链/自动缺口/
  明细收进可展开的审计资料，并标明来自原采集截止，不是本轮已读全部原文的
  完整研究结论；
- 无分析注入时，明确「仅数据与规则状态，研究分析尚未提供」，旧 Finding 仍可
  查看，但不冒充实质研究完毕；
- MD 与 HTML 同顺序、同内容；证据、反证与降级事实全部保留，折叠不绕机器检查。

两个补充区块只做「如实呈现」：``本次新增发现`` 的数字原样来自 store 快照对比
（不重算），``分析链`` 只描述事实之间的同向/不同向关系并给出替代解释，**不写因果**。
"""
from __future__ import annotations

from html import escape
from typing import Any

# 「无新增发现」有两种情形，对读者含义不同，必须分开表述：
#   · 有基线且无变化 → 给出对比窗口与无变化项数，**可核验**
#   · 无基线（首次运行 / store 不可用）→ 说明「无可对比快照」，不假装「无变化」
_NO_BASELINE_LINE = "- 本次无可对比的历史快照，未生成新增发现。"
# status=changed 但每条都被过滤掉时的兜底：**有**基线、**有**变化，只是无可渲染行。
# 与 _NO_BASELINE_LINE 语义相反，不得混用（原实现引用了一个从未定义的
# _NO_DISCOVERY_LINE，走到该分支即 NameError）。
_NO_RENDERABLE_LINE = (
    "- 本次记录到关键字段变化，但无可展示的变化条目（明细见同代 .insight.json）。"
)
_NO_CHAIN_LINE = (
    "- 当前 Facts 不足以构成可验证的分析链（需两个以上事实并列出替代解释）；"
    "不预置机制叙述。"
)
_CHAIN_STATUS_LABEL = {
    "consistent": "一致性证据（不代表因果）",
    "mechanism_unconfirmed": "机制未证实",
}
_CHAIN_SECTION_TITLE = "研究问题与证伪条件"
_CHAIN_SECTION_NOTE = "每条给出一个当前证据尚不能回答的问题、竞争解释与可观测的证伪条件；一致不等于因果。"

# 首尾风险声明：两格式逐字共用，避免 MD/HTML 尾部免责不一致。
_HEAD_RISK_TEXT = (
    "⚠️ 风险提示：本报告是基于可追溯数据的研究整理，"
    "不构成任何投资建议、买卖指令或目标价预测。"
)
_TAIL_RISK_TEXT = (
    "⚠️ 免责声明：数据可能存在滞后、缺失或口径差异；请以公司公告和原始来源为准。"
    "本报告不构成投资建议。"
)

# 分析合成（analysis.json 注入）：读者面向的最深内容。有注入时它紧跟首条风险
# 声明和状态轴，不再落到引擎结论与核心矛盾之后；引擎材料整体下沉为审计资料。
_SYNTHESIS_SECTION_TITLE = "分析合成（模型撰写）"
# 纯文本，md/html 逐字共用：HTML 侧走 escape()，任何 markdown 标记都会显示成
# 字面星号；两格式各写一份带标记的版本又会漂移（见下方同源注释）。
#
# 2026-10-30 更正：旧注「数字与判断未经引擎来源校验」已落后于协议——analysis.json
# 的 facts 会做公式复算、`[事实: F…]` 引用检查，并在 validate-analysis 中按封存
# 快照/来源回查。这里只承诺协议真正保证的事，不把「判断」写成已由引擎证实。
_SYNTHESIS_SECTION_NOTE = (
    "以下为基于所列资料的 AI 研究解读。事实、推测与尚待核验的环节分别标注，"
    "请结合各段依据和原文核对。"
)

# 引擎审计资料：有分析注入时，这些内容不与模型分析争夺首屏，但全部保留。
_ENGINE_AUDIT_TITLE = "引擎自动检查（采集截止时的资料）"
_ENGINE_AUDIT_SUMMARY = "展开：引擎结论、研究问题、缺口与证据底稿"
_ENGINE_AUDIT_NOTE = (
    "以下为引擎在采集截止 {time} 的确定性规则检查、自动缺口与证据底稿；"
    "不含对本轮补充原文的阅读，也不等同于完整研究结论。分析合成可能已覆盖或"
    "修正其中条目；全部证据与反证仍保留在此供审计。"
)
# 无分析注入时：首屏必须先把「只有数据状态」说清楚，再展示旧 Finding。
_ENGINE_ONLY_NOTE = (
    "本产物只有采集截止时的数据与确定性规则检查，研究分析尚未提供，"
    "不能作为完整研究结论使用。"
)
_ENGINE_ONLY_DETAILS_SUMMARY = "展开：本次新增发现、研究问题、证据底稿与审计信息"


def _name(model: dict[str, Any]) -> str:
    return next((str(f["value"]) for f in model["facts"] if f["id"] == "basic.name"), model["symbol"])


def _beijing(timestamp: Any) -> str:
    """UTC/ISO → 北京时间标签；失败截断回退，不 ISO 直出（防同报告混时区）。"""
    if not timestamp:
        return "不可得"
    text = str(timestamp)
    try:
        from lib.shared_dates import fmt_fetched_at

        return fmt_fetched_at(text)
    except Exception:  # noqa: BLE001 - 格式化失败不该阻断渲染
        return text[:16]


# 审查意见 #7：`valuation.tushare.daily_basic` 这类 source ID 对系统有用、对读者无用。
# 转为可读来源名；未收录的回退原始 ID（不隐藏，只是不美化）。
_SOURCE_LABELS = {
    "tushare.daily_basic": "Tushare·日线指标",
    "tushare.daily": "Tushare·日线行情",
    "tushare.fina_indicator": "Tushare·财务指标",
    "tushare.fina_mainbz": "Tushare·主营构成",
    "tushare.stock_basic": "Tushare·股票基础信息",
    "tushare.top10_floatholders": "Tushare·十大流通股东",
    "akshare.stock_individual_notice_report": "东财·个股公告",
    "tencent_finance": "腾讯财经",
    "test.fixture": "测试夹具",
}
# 按长度降序匹配，避免 "tushare.daily" 抢先命中 "tushare.daily_basic"
_SOURCE_KEYS = sorted(_SOURCE_LABELS, key=len, reverse=True)


def _source_human(source_id: str) -> str:
    for key in _SOURCE_KEYS:
        if key in source_id:
            return _SOURCE_LABELS[key]
    return source_id


def _format_date(as_of: Any) -> str:
    text = str(as_of or "")
    if len(text) == 8 and text.isdigit():          # 20260630
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10]


def _format_value(fact: dict[str, Any]) -> str:
    """按 unit 格式化数值——底稿里 276916580000.0 对读者没有意义。"""
    value = fact.get("value")
    unit = fact.get("unit")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if unit == "CNY/share":
            return f"{value:,.2f} 元"
        if unit == "CNY":
            return f"{value / 1e8:,.2f} 亿元"
        if unit == "percent":
            return f"{value:.1f}%" if "分位" in str(fact.get("basis") or "") else f"{value:+.2f}%"
        if unit == "ratio":
            return f"{value:.3f}"
        if unit == "x":
            return f"{value:.2f}x"
        if unit == "count":
            return f"{int(value)} 条"
    return str(value)


def _source_label(model: dict[str, Any], fact_ids: list[str]) -> str:
    facts = {fact["id"]: fact for fact in model["facts"]}
    labels: list[str] = []
    for fact_id in fact_ids:
        fact = facts.get(fact_id)
        if not fact:
            continue
        source = "、".join(_source_human(s) for s in (fact.get("source_ids") or ["unknown"]))
        labels.append(f"{fact.get('basis') or fact_id}｜{source}｜{_format_date(fact.get('as_of'))}")
    return "；".join(labels) or "来源不可得"


def _fmt_number(value: Any) -> str:
    return "-" if value is None else str(value)


def _discovery_lines(model: dict[str, Any]) -> list[str]:
    """「本次新增发现」的 markdown 行（不含章节标题）。"""
    block = model.get("discoveries") or {}
    if block.get("status") != "changed":
        if block.get("reason") == "no_material_change":
            old_label = block.get("old_at_label")
            unchanged = block.get("unchanged_count")
            if old_label and isinstance(unchanged, int):
                return [f"- 相对 {old_label} 快照，{unchanged} 项关键字段无显著变化。"]
        # 无基线（无历史 / store 不可用）——不暴露内部 reason，也不声称「无变化」
        return [_NO_BASELINE_LINE]
    lines: list[str] = []
    old_label, new_label = block.get("old_at_label"), block.get("new_at_label")
    if old_label and new_label:
        lines.append(f"[来源: store 快照对比 {old_label} → {new_label}]")
    for item in block.get("items") or []:
        pct = item.get("pct")
        pct_text = f" ({pct:+.1f}%)" if isinstance(pct, (int, float)) else ""
        lines.append(
            f"- **{item.get('category_label')}** {item.get('label')}: "
            f"{_fmt_number(item.get('old'))} → {_fmt_number(item.get('new'))}{pct_text}"
        )
    events = block.get("events")
    if isinstance(events, dict) and events:
        parts: list[str] = []
        count_change = events.get("count_change")
        if isinstance(count_change, int) and count_change:
            parts.append(f"窗口内事件数 {count_change:+d}")
        if events.get("new_types"):
            parts.append("新增类型: " + "、".join(str(t) for t in events["new_types"]))
        if events.get("removed_types"):
            parts.append("消失类型: " + "、".join(str(t) for t in events["removed_types"]))
        low = events.get("low_signal_change")
        if isinstance(low, dict) and low:
            # 两桶语义不同（源标注程序性 vs 源未分类），分列而非只报合计
            from lib.store import LOW_SIGNAL_DIFF_LABELS

            parts.append("低信号 " + "、".join(
                f"{LOW_SIGNAL_DIFF_LABELS.get(k, k)} {v:+d}" for k, v in low.items()))
        if parts:
            lines.append("- **事件** " + "；".join(parts))
    unchanged = block.get("unchanged_count")
    if isinstance(unchanged, int) and unchanged > 0:
        lines.append(f"（另有 {unchanged} 项关键字段无显著变化）")
    return lines or [_NO_RENDERABLE_LINE]


def _event_warning_lines(model: dict[str, Any]) -> list[str]:
    """事件差分的可比性提醒，与「本次新增发现」分开呈现。"""
    block = model.get("discoveries") or {}
    events = block.get("events")
    if not isinstance(events, dict) or not (events.get("types_incomparable")
                                            or events.get("window_days_changed")):
        return []
    reason = events.get("incomparable_reason")
    if reason == "events_data_missing":
        note = "事件数据缺失，未比较数量与类型"
    elif reason == "window_changed" or events.get("window_days_changed"):
        window = events.get("window_days_changed") or {}
        note = (f"事件窗口不同（{window.get('old')} → {window.get('new')} 日），"
                "未比较数量、类型与低信号计数")
    elif reason == "type_ranking_truncated":
        note = "事件类型榜单仅保留前 5，未比较类型"
    else:
        note = "类型未比较（旧快照口径不同）"
    lines: list[str] = []
    old_label, new_label = block.get("old_at_label"), block.get("new_at_label")
    if old_label and new_label:
        lines.append(f"[来源: store 快照对比 {old_label} → {new_label}]")
    lines.append(f"- ⚠️ {note}。")
    return lines


def _chain_lines(model: dict[str, Any]) -> list[str]:
    """「分析链」的 markdown 行（不含章节标题）。"""
    chains = model.get("analysis_chains") or []
    if not chains:
        return [_NO_CHAIN_LINE]
    lines: list[str] = []
    for chain in chains:
        status = _CHAIN_STATUS_LABEL.get(chain.get("association_status"), "关联边界未标注")
        # 首屏先给「该研究什么」——问题 → 事实 → 机制 → 竞争解释 → 证伪条件。
        # 原实现以链 ID 开头、以「方向不一致」这类工程陈述为主，读者看完
        # 知道了一堆事实却不知道下一步该验证什么。
        lines += [
            "",
            f"- **待回答的问题：** {chain.get('question') or chain.get('relation')}",
            f"  - 当前事实：{chain.get('relation')}（{status}）",
            f"  - {chain.get('mechanism')}",
        ]
        alternatives = chain.get("alternatives") or []
        if alternatives:
            marks = "①②③④⑤"
            joined = " ".join(f"{marks[i] if i < len(marks) else '-'} {text}" for i, text in enumerate(alternatives))
            lines.append(f"  - 竞争解释：{joined}")
        verification = chain.get("verification") or {}
        if verification:
            lines.append(f"  - 证伪条件与窗口：**{verification.get('event')}** — {verification.get('test')}")
        lines.append(f"  - 涉及事实：{'、'.join(f'`{fid}`' for fid in chain.get('fact_ids') or [])}")
        # chain["note"]（"本条为工程约定，无同行评审先例；不得作为核心论证。"）刻意
        # **不渲染**：它是给审计与维护者看的，属程序规则说明，对读者无信息量。
        # 该约束保留在 model 侧车与 insight_model 模块 docstring 中。
    return lines


# ── 两条独立状态轴（读者语言） ──────────────────────────────────────────

def _synthesis_sections(model: dict[str, Any]) -> list[dict[str, Any]]:
    """仅当 status 为 injected 时返回段列表；否则空列表（渲染层零 diff）。"""
    block = model.get("synthesis") or {}
    if block.get("status") != "injected":
        return []
    return [sec for sec in (block.get("sections") or []) if isinstance(sec, dict)]


def _analysis_axis_value(model: dict[str, Any]) -> str:
    """研究分析轴：analysis.json 是否提供。与 completion 不互相推导。"""
    block = model.get("synthesis") or {}
    if block.get("status") == "injected":
        count = block.get("section_count")
        suffix = f"，{count} 段" if isinstance(count, int) and count > 0 else ""
        return f"已提供（模型撰写{suffix}）"
    return "尚未提供（仅数据与规则状态）"


def _engine_axis_value(model: dict[str, Any]) -> str:
    """引擎轴：completion 只表示引擎证据是否足够形成规则结论，不叫「分析完成」。"""
    if model["completion"] == "complete":
        return "证据充分"
    return "证据不足"


def _status_line(model: dict[str, Any]) -> str:
    return (
        f"**研究分析：** {_analysis_axis_value(model)} ｜ "
        f"**引擎数据与规则检查：** {_engine_axis_value(model)} ｜ "
        f"**采集截止：** {_beijing(model.get('fetched_at'))}"
    )


def _engine_audit_note(model: dict[str, Any]) -> str:
    return _ENGINE_AUDIT_NOTE.format(time=_beijing(model.get("fetched_at")))


def _synthesis_read_label(model: dict[str, Any]) -> str | None:
    """从 analysis.json 已有的 verification/read_evidence 读取时点派生展示标签。

    只读既有字段、不新增协议：分析材料的最晚读取时点与引擎采集截止可能不同，
    读者需要看到这个差别（R7：封存/读取/研究截止分开）。无时应缺省，不猜测。
    """
    from datetime import datetime, timezone

    stamps: list[str] = []
    for sec in _synthesis_sections(model):
        for fact in sec.get("facts") or []:
            if isinstance(fact, dict):
                verification = fact.get("verification")
                if isinstance(verification, dict) and verification.get("read_at"):
                    stamps.append(str(verification["read_at"]))
        for entry in sec.get("read_evidence") or []:
            if isinstance(entry, dict) and entry.get("read_at"):
                stamps.append(str(entry["read_at"]))
    parsed: list[datetime] = []
    for stamp in stamps:
        try:
            moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        # 协议未强制时区：naive 按 UTC 处理，避免 max() 混比较抛 TypeError。
        parsed.append(moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc))
    if not parsed:
        return None
    return _beijing(max(parsed).isoformat())


# ── 分析合成：分析在前、事实核对折叠，避免同段数字重复占据首屏 ──────────

def _synthesis_meta(sec: dict[str, Any], module: str) -> str:
    evidence = str(sec.get("evidence_tag") or "").strip()
    if not evidence:
        return f"模块：{module}"
    level, _, dimensions = evidence.partition(" ")
    if dimensions:
        from evidence_tags import FOUR_DIM_TAG_RE

        tag = f"[证据强度: {dimensions.strip()}]"
        if FOUR_DIM_TAG_RE.fullmatch(tag):
            return f"模块：{module}；证据等级：{level} {tag}"
    return f"模块：{module}；证据等级：{evidence}"


def _synthesis_source_lines(sec: dict[str, Any]) -> list[str]:
    """把已有原文定位留在事实底稿，MD/HTML 共用；不把 URL 当已读证明。"""
    from urllib.parse import urlsplit

    statuses = {
        "partial_read": "部分读取", "full_read": "完整读取",
        "unread": "未读取", "not_read": "未读取",
        "downloaded_not_read": "已下载，未读取",
    }
    lines: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in sec.get("read_evidence") or []:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("source_url") or "").strip()
        location = str(entry.get("location") or "").strip()
        status = str(entry.get("status") or "").strip()
        try:
            valid_url = urlsplit(url).scheme in {"http", "https"}
        except ValueError:
            valid_url = False
        if not valid_url or not location:
            continue
        key = (url, location, status)
        if key in seen:
            continue
        seen.add(key)
        label = statuses.get(status, "读取状态见证据记录")
        period = str(entry.get("period") or "报告期见原文")
        lines.append(f"- 原文定位（{period}；{label}）：{location} [来源: {url}]")
    return lines


def _synthesis_lines(model: dict[str, Any]) -> list[str]:
    """「分析合成」的 markdown 行（不含章节标题）。

    段内先给模型分析，``facts_md`` 收进 ``<details>`` 作为事实与核对底稿——
    同一段的分析与事实经常引用同一组数字，摊平会把首屏变成重复数值列表。
    """
    lines: list[str] = []
    for i, sec in enumerate(_synthesis_sections(model)):
        mod = str(sec.get("module") or sec.get("position") or f"section-{i}")
        title = str(sec.get("title") or mod).strip()
        facts = str(sec.get("facts_md") or "").strip()
        amd = str(sec.get("analysis_md") or "").strip()
        evidence = str(sec.get("evidence_tag") or "").strip()
        lines += [f"### {title}", ""]
        meta = _synthesis_meta(sec, mod)
        if facts:
            # 事实核对折叠在分析之前：作者正文常用「上列」指代该块；折叠后
            # 首屏仍是分析正文，数字不在主面重复。
            lines += [
                "<details><summary>事实与核对</summary>",
                "",
                facts,
                "",
                *_synthesis_source_lines(sec),
                "",
                meta,
                "",
                "</details>",
                "",
            ]
        else:
            lines += [f"> {meta}", ""]
        if amd:
            lines += [amd, ""]
    return lines


def _html_synthesis(model: dict[str, Any]) -> str:
    """分析合成的 HTML 分区。未注入 → 空串。

    分析正文直接可读；段内 ``facts_md`` 折叠为事实与核对底稿。段内容走
    lib.md_subset（analysis_schema 已保证 md 子集合法），与
    render_html._html_analysis 同手法；卡片 id 用 synthesis- 前缀，与
    Finding 的 evidence- 锚点互不干扰（report_qc 依赖后者做配对校验）。
    """
    sections = _synthesis_sections(model)
    if not sections:
        return ""
    from lib.md_subset import MarkdownSubsetError, render_markdown

    cards: list[str] = []
    for i, sec in enumerate(sections):
        mod = str(sec.get("module") or sec.get("position") or f"section-{i}")
        title = str(sec.get("title") or mod).strip()
        facts = str(sec.get("facts_md") or "").strip()
        amd = str(sec.get("analysis_md") or "").strip()
        evidence = str(sec.get("evidence_tag") or "").strip()
        try:
            source_lines = _synthesis_source_lines(sec)
            facts_html = render_markdown("\n\n".join(
                part for part in (facts, "\n".join(source_lines)) if part))
            analysis_html = render_markdown(amd)
        except MarkdownSubsetError as exc:
            analysis_html = f'<div class="note">分析段 md 子集校验失败：{escape(str(exc))}</div>'
            facts_html = ""
        meta = _synthesis_meta(sec, mod)
        if facts:
            facts_block = (
                '<details><summary>事实与核对</summary>'
                f"<div>{facts_html}</div><p class=\"note\">{escape(meta)}</p></details>"
            )
        else:
            facts_block = f'<p class="note">{escape(meta)}</p>'
        cards.append(
            f'<article class="finding" id="synthesis-{escape(str(i))}">'
            f"<h3>{escape(title)}</h3>{facts_block}<div>{analysis_html}</div></article>"
        )
    read_label = _synthesis_read_label(model)
    read_note = (
        f'<p class="note">模型记录的最晚材料读取时点：{escape(read_label)}；'
        "与引擎采集截止可以不同。</p>"
        if read_label else ""
    )
    return (
        f'<section id="synthesis"><h2>{escape(_SYNTHESIS_SECTION_TITLE)}</h2>'
        f'<p class="note">{escape(_SYNTHESIS_SECTION_NOTE)}</p>'
        f"{read_note}" + "".join(cards) + "</section>"
    )


# ── 引擎资料：结论 / 核心矛盾 / 研究问题 / 缺口 / 证据 ──────────────────

def _finding_lines(model: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if not model["findings"]:
        return ["- 当前没有满足来源、反证与可解释性门槛的结论。"]
    for finding in model["findings"]:
        mark = {"strong": "✅", "medium": "⚠️", "weak": "❓"}.get(finding["evidence_strength"], "❓")
        lines.append(
            f"- {mark} **{finding['claim']}** [来源: {_source_label(model, finding['fact_ids'])}]"
        )
        if finding["counter_fact_ids"]:
            # C1-c：反证行带规范来源标签——`## 可得结论` 进入结论段扫描后，
            # 无 [来源:] 的断言行会被 R-A2 报缺标签（300750 insight 实测）。
            lines.append(f"  - 反证/限制：[来源: {_source_label(model, finding['counter_fact_ids'])}]")
    return lines


def _tension_lines(model: dict[str, Any]) -> list[str]:
    tension = model["core_tension"]
    lines = [f"**{tension['claim']}**"]
    if tension["fact_ids"]:
        lines.append(f"[来源: {_source_label(model, tension['fact_ids'])}]")
    return lines


def _observation_lines(model: dict[str, Any]) -> list[str]:
    observations = [finding.get("verification") for finding in model["findings"] if finding.get("verification")]
    if not observations:
        return ["- 等待补齐可验证数据后再建立观察节点。"]
    return [
        f"- **{observation.get('event', '后续披露')}：** {observation.get('test', '核对相关事实')}。"
        for observation in observations[:3]
    ]


def _gap_lines(model: dict[str, Any]) -> list[str]:
    if not model["gaps"]:
        return ["- 当前采集维度未报告关键缺口；这不等同于相关信息不存在。"]
    lines: list[str] = []
    for gap in model["gaps"]:
        attempted = "、".join(str(item) for item in gap.get("attempted_sources") or [] if item) or "未记录"
        lines.append(f"- **{gap['dimension']}：** {gap['reason']}；已尝试：{attempted}。")
    return lines


def _evidence_comparison_lines(model: dict[str, Any]) -> list[str]:
    """Finding 级支持/反证/未知对照（与 HTML evidence 卡片同内容）。"""
    lines: list[str] = []
    for finding in model["findings"]:
        support = (_source_label(model, finding["fact_ids"]) if finding["fact_ids"]
                   else "未列出支持事实")
        counter = (_source_label(model, finding["counter_fact_ids"]) if finding["counter_fact_ids"]
                   else "未列出反证事实")
        unknown = "、".join(finding["unknown_ids"]) or "无"
        lines += [
            f"- **{finding['id']}**",
            f"  - 支持：{support}",
            f"  - 反证/限制：{counter}",
            f"  - 未知：{unknown}",
        ]
    return lines or ["- 当前没有可对照的 Finding。"]


def _facts_lines(model: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for fact in model["facts"]:
        formula = f"；公式: `{fact['formula']}`" if fact.get("formula") else ""
        sources = "、".join(_source_human(s) for s in fact["source_ids"])
        lines.append(
            f"- **{fact['basis']}** = {_format_value(fact)}"
            f"（`{fact['id']}`；截至 {_format_date(fact['as_of'])}；来源: {sources}{formula}）")
    return lines or ["- 当前没有可列出的 Facts。"]


def _profile_text(model: dict[str, Any]) -> str:
    profile = model.get("profile") or {}
    return "；".join(f"{key}={value}" for key, value in profile.items()) or "未提供"


def _audit_metadata_lines(model: dict[str, Any]) -> list[str]:
    """协议/契约/档案信息下沉到审计资料，不占阅读面首屏。"""
    lines = [
        f"- 报告契约版本：{model.get('report_contract_version')}",
        f"- 引擎完成度字段（completion）：{model.get('completion')}"
        "（仅表示引擎证据是否足以形成规则结论，不表示研究分析已经完成）",
        f"- 数据采集截止：{_beijing(model.get('fetched_at'))}",
    ]
    if model.get("generated_at"):
        lines.append(f"- 渲染时间：{_beijing(model.get('generated_at'))}")
    lines += [
        f"- 研究档案：{_profile_text(model)}",
        f"- 事实数：{len(model.get('facts') or [])}；来源数：{len(model.get('sources') or [])}",
        "- 分析合成状态（synthesis.status）："
        f"{(model.get('synthesis') or {}).get('status') or '缺省'}",
    ]
    return lines


def _engine_audit_lines(model: dict[str, Any]) -> list[str]:
    """有分析注入时的引擎审计资料（全部保留，不与模型分析争首屏）。"""
    lines: list[str] = []
    lines += ["", "## 可得结论（引擎规则检查，采集截止）", ""]
    lines += _finding_lines(model)
    lines += ["", "## 核心矛盾", ""]
    lines += _tension_lines(model)
    lines += ["", "## 本次新增发现（引擎快照对比）", ""]
    lines += _discovery_lines(model)
    warning_lines = _event_warning_lines(model)
    if warning_lines:
        lines += ["", "## 事件数据可比性", *warning_lines]
    lines += ["", f"## {_CHAIN_SECTION_TITLE}（引擎自动生成，采集截止）", _CHAIN_SECTION_NOTE]
    lines += _chain_lines(model)
    lines += ["", "## 观察节点与更新规则（引擎自动，采集截止）", ""]
    lines += _observation_lines(model)
    lines += ["", "## 已知未知与补证路径（引擎自动缺口，采集截止）", ""]
    lines += _gap_lines(model)
    lines += ["", "## 证据与反证（Finding 对照）", ""]
    lines += _evidence_comparison_lines(model)
    lines += ["", "## 证据底稿", ""]
    lines += _facts_lines(model)
    lines += ["", "## 审计信息", ""]
    lines += _audit_metadata_lines(model)
    return lines


def _engine_only_main_lines(model: dict[str, Any]) -> list[str]:
    """无分析注入时的阅读面：先声明仅数据状态，再给旧 Finding 与下一核验。"""
    lines: list[str] = []
    lines += ["", "## 可得结论（引擎规则检查，仅数据状态）", ""]
    lines += _finding_lines(model)
    lines += ["", "## 核心矛盾", ""]
    lines += _tension_lines(model)
    lines += ["", "## 观察节点与更新规则（引擎自动，采集截止）", ""]
    lines += _observation_lines(model)
    lines += ["", "## 已知未知与补证路径（引擎自动缺口，采集截止）", ""]
    lines += _gap_lines(model)
    return lines


def _engine_only_secondary_lines(model: dict[str, Any]) -> list[str]:
    """无分析注入时下沉的辅助资料：新增发现、研究问题、证据底稿与审计信息。"""
    lines: list[str] = []
    lines += ["", "## 本次新增发现（引擎快照对比）", ""]
    lines += _discovery_lines(model)
    warning_lines = _event_warning_lines(model)
    if warning_lines:
        lines += ["", "## 事件数据可比性", *warning_lines]
    lines += ["", f"## {_CHAIN_SECTION_TITLE}（引擎自动生成，采集截止）", _CHAIN_SECTION_NOTE]
    lines += _chain_lines(model)
    lines += ["", "## 证据与反证（Finding 对照）", ""]
    lines += _evidence_comparison_lines(model)
    lines += ["", "## 证据底稿", ""]
    lines += _facts_lines(model)
    lines += ["", "## 审计信息", ""]
    lines += _audit_metadata_lines(model)
    return lines


def render_insight_markdown(model: dict[str, Any]) -> str:
    """Render concise analysis, never raw module tables as the reading surface."""
    title = f"# {_name(model)} ({model['symbol']}) — 研究要点"
    lines = [title, "", f"> {_HEAD_RISK_TEXT}", "", _status_line(model), ""]
    if _synthesis_sections(model):
        lines += [f"## {_SYNTHESIS_SECTION_TITLE}", "", _SYNTHESIS_SECTION_NOTE, ""]
        read_label = _synthesis_read_label(model)
        if read_label:
            lines += [
                f"> 模型记录的最晚材料读取时点：{read_label}；与引擎采集截止可以不同。",
                "",
            ]
        lines += _synthesis_lines(model)
        lines += [
            "", f"## {_ENGINE_AUDIT_TITLE}", "", _engine_audit_note(model), "",
            f"<details><summary>{_ENGINE_AUDIT_SUMMARY}</summary>", "",
        ]
        lines += _engine_audit_lines(model)
        lines += ["", "</details>", ""]
    else:
        lines += [f"> {_ENGINE_ONLY_NOTE}", ""]
        lines += _engine_only_main_lines(model)
        lines += [
            "", f"<details><summary>{_ENGINE_ONLY_DETAILS_SUMMARY}</summary>", "",
        ]
        lines += _engine_only_secondary_lines(model)
        lines += ["", "</details>", ""]
    lines += ["", f"> {_TAIL_RISK_TEXT}", ""]
    return "\n".join(lines)


# ── HTML 侧：与 Markdown 同顺序、同内容 ────────────────────────────────

def _html_finding_cards(model: dict[str, Any]) -> str:
    cards = "".join(
        f'<article class="finding"><h3>{escape(finding["claim"])}</h3>'
        f'<p><b>证据强度：</b>{escape(finding["evidence_strength"])} · '
        f'<a href="#evidence-{escape(finding["id"])}">查看事实与反证</a></p></article>'
        for finding in model["findings"]
    )
    return cards or '<article class="finding"><h3>暂无可交付结论</h3><p>当前证据不足，优先查看缺口与补证路径。</p></article>'


def _html_evidence_cards(model: dict[str, Any]) -> str:
    cards: list[str] = []
    for finding in model["findings"]:
        support = (_source_label(model, finding["fact_ids"]) if finding["fact_ids"]
                   else "未列出支持事实")
        counter = (_source_label(model, finding["counter_fact_ids"]) if finding["counter_fact_ids"]
                   else "未列出反证事实")
        unknown = "、".join(finding["unknown_ids"]) or "无"
        cards.append(
            f'<article class="evidence" id="evidence-{escape(finding["id"])}">'
            f'<h3>{escape(finding["id"])}</h3>'
            f"<p><b>支持：</b>{escape(support)}</p>"
            f"<p><b>反证/限制：</b>{escape(counter)}</p>"
            f"<p><b>未知：</b>{escape(unknown)}</p></article>"
        )
    return "".join(cards)


def _html_observations(model: dict[str, Any]) -> str:
    observations = [finding.get("verification") for finding in model["findings"]
                    if finding.get("verification")]
    if not observations:
        return "<ul><li>等待补齐可验证数据后再建立观察节点。</li></ul>"
    return "<ul>" + "".join(
        f"<li><b>{escape(str(item.get('event', '后续披露')))}：</b>"
        f"{escape(str(item.get('test', '核对相关事实')))}。</li>"
        for item in observations[:3]
    ) + "</ul>"


def _html_gaps(model: dict[str, Any]) -> str:
    if not model["gaps"]:
        return "<ul><li>当前采集维度未报告关键缺口；这不等同于相关信息不存在。</li></ul>"
    return "<ul>" + "".join(
        f"<li><b>{escape(str(gap['dimension']))}：</b>{escape(str(gap['reason']))}；"
        f"已尝试：{escape('、'.join(str(x) for x in gap.get('attempted_sources') or [] if x) or '未记录')}</li>"
        for gap in model["gaps"]
    ) + "</ul>"


def _html_tension_block(model: dict[str, Any]) -> str:
    tension = model["core_tension"]
    source = (
        f'<p class="note">[来源: {escape(_source_label(model, tension["fact_ids"]))}]</p>'
        if tension["fact_ids"] else ""
    )
    return (f'<h2>核心矛盾</h2><div class="finding"><p>{escape(tension["claim"])}</p>'
            f"{source}</div>")


def _html_facts_table(model: dict[str, Any]) -> str:
    fact_rows = "".join(
        f'<tr data-group="{escape(fact["id"].split(".")[0])}"><td id="fact-{escape(fact["id"])}"><code>{escape(fact["id"])}</code></td><td>{escape(_format_value(fact))}</td><td>{escape(fact["basis"])}</td><td>{escape(_format_date(fact["as_of"]))}</td><td title="公式：{escape(str(fact.get("formula") or "原始字段"), quote=True)}">{escape("、".join(_source_human(s) for s in fact["source_ids"]))}</td></tr>'
        for fact in model["facts"]
    )
    return (
        '<label>筛选事实维度 <select id="dimension"><option value="all">全部</option>'
        '<option value="valuation">估值</option><option value="financials">财务</option>'
        '<option value="technical">技术</option><option value="quote">行情</option>'
        '<option value="basic">基本信息</option></select></label>'
        '<p class="note">字段来源单元格可悬停查看公式；筛选状态始终可见，离线可用。</p>'
        '<table><thead><tr><th>Fact</th><th>数值</th><th>口径</th><th>截至</th>'
        '<th>来源 / 公式</th></tr></thead><tbody id="facts">'
        f"{fact_rows}</tbody></table>"
    )


def _html_audit_metadata(model: dict[str, Any]) -> str:
    return "<ul>" + "".join(
        f"<li>{escape(line.lstrip('- '))}</li>" for line in _audit_metadata_lines(model)
    ) + "</ul>"


def _html_discoveries_block(model: dict[str, Any]) -> str:
    return f'<div class="finding"><pre class="plain">{escape("\n".join(_discovery_lines(model)))}</pre></div>'


def _html_warning_block(model: dict[str, Any]) -> str:
    warning_lines = _event_warning_lines(model)
    if not warning_lines:
        return ""
    return (f'<h2>事件数据可比性</h2><div class="finding">'
            f'<pre class="plain">{escape("\n".join(warning_lines))}</pre></div>')


def _html_chains_block(model: dict[str, Any]) -> str:
    return (f'<h2>{escape(_CHAIN_SECTION_TITLE)}（引擎自动生成，采集截止）</h2>'
            f'<div class="finding"><p class="note">{escape(_CHAIN_SECTION_NOTE)}</p>'
            f'<pre class="plain">{escape("\n".join(_chain_lines(model)))}</pre></div>')


def _html_engine_audit(model: dict[str, Any]) -> str:
    """有分析注入时：引擎结论、规则链、缺口与明细整体折叠为审计资料。"""
    return (
        f'<section><h2>{escape(_ENGINE_AUDIT_TITLE)}</h2>'
        f'<p class="note">{escape(_engine_audit_note(model))}</p>'
        f'<details id="engine-audit"><summary>{escape(_ENGINE_AUDIT_SUMMARY)}</summary>'
        f"<h2>可得结论（引擎规则检查，采集截止）</h2>{_html_finding_cards(model)}"
        f"{_html_tension_block(model)}"
        f"<h2>本次新增发现（引擎快照对比）</h2>{_html_discoveries_block(model)}"
        f"{_html_warning_block(model)}"
        f"{_html_chains_block(model)}"
        f"<h2>观察节点与更新规则（引擎自动，采集截止）</h2>{_html_observations(model)}"
        f"<h2>已知未知与补证路径（引擎自动缺口，采集截止）</h2>{_html_gaps(model)}"
        f"<h2>证据与反证（Finding 对照）</h2>{_html_evidence_cards(model)}"
        f"<h2>证据底稿</h2>{_html_facts_table(model)}"
        f"<h2>审计信息</h2>{_html_audit_metadata(model)}"
        "</details></section>"
    )


def _html_engine_only_main(model: dict[str, Any]) -> str:
    return (
        f"<section><h2>可得结论（引擎规则检查，仅数据状态）</h2>{_html_finding_cards(model)}</section>"
        f"<section>{_html_tension_block(model)}</section>"
        f"<section><h2>观察节点与更新规则（引擎自动，采集截止）</h2>{_html_observations(model)}</section>"
        f"<section><h2>已知未知与补证路径（引擎自动缺口，采集截止）</h2>{_html_gaps(model)}</section>"
    )


def _html_engine_only_secondary(model: dict[str, Any]) -> str:
    return (
        f'<details id="engine-audit"><summary>{escape(_ENGINE_ONLY_DETAILS_SUMMARY)}</summary>'
        f"<h2>本次新增发现（引擎快照对比）</h2>{_html_discoveries_block(model)}"
        f"{_html_warning_block(model)}"
        f"{_html_chains_block(model)}"
        f"<h2>证据与反证（Finding 对照）</h2>{_html_evidence_cards(model)}"
        f"<h2>证据底稿</h2>{_html_facts_table(model)}"
        f"<h2>审计信息</h2>{_html_audit_metadata(model)}"
        "</details>"
    )


def render_insight_html(model: dict[str, Any]) -> str:
    """Single-file HTML with finding-to-evidence navigation and offline controls."""
    status_html = (
        f"<div class=\"status\"><b>研究分析：</b>{escape(_analysis_axis_value(model))} ｜ "
        f"<b>引擎数据与规则检查：</b>{escape(_engine_axis_value(model))} ｜ "
        f"<b>采集截止：</b>{escape(_beijing(model.get('fetched_at')))}</div>"
    )
    if _synthesis_sections(model):
        body = _html_synthesis(model) + _html_engine_audit(model)
    else:
        body = (
            f'<p class="note">{escape(_ENGINE_ONLY_NOTE)}</p>'
            + _html_engine_only_main(model)
            + _html_engine_only_secondary(model)
        )
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(_name(model))} — 研究要点</title>
<style>:root{{--bg:#10131a;--card:#171c26;--text:#e9edf5;--muted:#aeb9cc;--line:#303a4b;--accent:#7db1ff}}*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.6 system-ui,sans-serif}}main{{max-width:1120px;margin:auto;padding:24px}}section{{margin:24px 0}}.status,.finding,.evidence{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:10px 0}}.finding h3,.evidence h3{{margin:0 0 8px;font-size:16px}}a{{color:var(--accent)}}table{{border-collapse:collapse;width:100%;font-size:13px}}td,th{{border-bottom:1px solid var(--line);padding:9px;text-align:left;vertical-align:top}}select{{padding:7px;background:var(--card);color:var(--text);border:1px solid var(--line)}}.note{{color:var(--muted)}}.plain{{margin:0;white-space:pre-wrap;font:inherit;color:inherit}}details{{margin:12px 0}}summary{{cursor:pointer;color:var(--accent);font-weight:600}}@media print{{body{{background:white;color:black}}.status,.finding,.evidence{{border-color:#aaa;background:white}}}}</style></head><body><main>
<h1>{escape(_name(model))} ({escape(model["symbol"])}) — 研究要点</h1>
<p class="note">{escape(_HEAD_RISK_TEXT)}</p>
{status_html}
{body}
<p class="note">{escape(_TAIL_RISK_TEXT)}</p></main><script>var sel=document.getElementById('dimension');if(sel){{sel.addEventListener('change',function(){{for(const row of document.querySelectorAll('#facts tr'))row.hidden=this.value!=='all'&&row.dataset.group!==this.value;}});}}document.querySelectorAll('a[href^="#"]').forEach(function(a){{a.addEventListener('click',function(){{var h=this.getAttribute('href');if(!h||h.length<2)return;var t=document.querySelector(h);if(t){{var d=t.closest('details');if(d)d.open=true;}}}});}});if(location.hash){{var t=document.querySelector(location.hash);if(t){{var d=t.closest('details');if(d)d.open=true;}}}}</script></body></html>'''
