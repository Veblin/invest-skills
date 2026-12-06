"""build_skillhub_packages.py 单测 — v0.2.7 修订（闭包裁剪 + 单一 lib 合并重构）。

覆盖:
  (a) 模块闭包解析（ast 相对导入 / from lib.X 子模块 / import_module 字符串 /
      跨 skill 加载器 load_gap_scan_module / SKILL.md 内联 import）
  (b) shim 优先级（共享真实现覆盖 stock shim；etf canonical 覆盖 journal shim）
  (c) 包内单一 lib：无 shim 双文件、裸导入改写（engine→lib.X / lib 内→.X）、
      journal inline 保持裸导入 + 双 _invest_path 引导
  (d) 生成物：version.py 读 SKILL.md frontmatter、invest_path.py 包内版
  (e) SKILL.md 正文五类替换 + 跨 skill 路径 + pulse 内联改写
  (f) 文件数 >MAX_FILES 时非零退出
另含: 真实构建产物断言 + dry-run 六包 ≤200（显式 --out 到 tmp_path，不污染
../invest-skills-skillhub）；主仓库源文件不被回写。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))

import build_skillhub_packages as b  # noqa: E402


# ---- (a) 闭包解析 ----
def test_parse_imports_from_import_submodule():
    imports = b._parse_imports("from lib.collector import _kline_cache\n")
    assert ("lib.collector", 0) in imports
    assert ("lib.collector._kline_cache", 0) in imports


def test_parse_imports_relative_forms():
    imports = b._parse_imports("from . import _base\nfrom .._invest_path import x\n")
    assert ("_base", 1) in imports
    assert ("_invest_path", 2) in imports


def test_closure_collector_subpackage():
    """collector 子包经 __init__ 相对导入完整进入闭包（曾漏 _base/_legacy/_sources/_orchestrate）。"""
    c = b._Closure("invest-a-stock")
    c.compute([b.SKILLS_DIR / "invest-a-stock" / "scripts" / "invest.py"])
    for name in ("collector", "collector._base", "collector._legacy",
                 "collector._sources", "collector._orchestrate"):
        assert name in c.included, f"闭包缺 {name}"


def test_closure_shim_priority_shared_wins():
    """同名冲突时共享真实现覆盖 stock shim（store.py 的相对 .db_util 不得落到 shim）。"""
    c = b._Closure("invest-a-stock")
    c.compute([b.SKILLS_DIR / "invest-a-stock" / "scripts" / "invest.py"])
    key, f = c.included["db_util"]
    assert key == "shared", f"db_util 应解析到共享真实现，实际 {key}"
    text = f.read_text(encoding="utf-8")
    assert "from .db_util import" not in text, "包内 db_util 不得是 stock shim（自循环）"


def test_closure_import_module_string():
    c = b._Closure("invest-a-stock")
    c.compute([b.SKILLS_DIR / "invest-a-stock" / "scripts" / "invest.py"])
    # render_markdown/_v2.py 经 import_module('lib.render_markdown._concise') 动态加载
    assert "render_markdown._concise" in c.included


def test_closure_load_gap_scan_module():
    """pattern 引擎调 load_gap_scan_module('universe') → gap-scan 的 universe 入闭包。"""
    c = b._Closure("invest-a-pattern-scan")
    c.compute([b.SKILLS_DIR / "invest-a-pattern-scan" / "scripts" / "scan.py"])
    assert "universe" in c.included
    assert "kline_source" in c.included
    # pattern 自身的 kline_source/universe 是转发 shim → 应解析到 gap-scan canonical
    key, f = c.included["kline_source"]
    assert key == "cross:invest-a-gap-scan", f"kline_source 应来自 gap-scan，实际 {key}"


def test_closure_journal_etf_data_canonical():
    """journal 的 etf_data 是转发 shim → invest-a-etf canonical 胜出（cross 优先）。"""
    c = b._Closure("invest-a-journal")
    c.compute([b.SKILLS_DIR / "invest-a-journal" / "scripts" / "journal.py"],
              (b.SKILLS_DIR / "invest-a-journal" / "SKILL.md").read_text(encoding="utf-8"))
    key, f = c.included["etf_data"]
    assert key == "cross:invest-a-etf", f"etf_data 应来自 invest-a-etf，实际 {key}"
    assert "Canonical owner" in f.read_text(encoding="utf-8")


def test_closure_md_inline_names():
    """journal/pulse 的 SKILL.md 内联 import 名进入闭包（数据管道运行面）。"""
    md = (b.SKILLS_DIR / "invest-a-journal" / "SKILL.md").read_text(encoding="utf-8")
    names = b._md_import_names(md)
    assert "query_data" in names and "market_microstructure" in names and "db" in names


# ---- (b) 包内副本改写 ----
def test_rewrite_engine_bare_imports():
    names = {"db", "dates", "etf_data", "_invest_path", "invest_path"}
    out = b._rewrite_imports(
        "from db import x\nfrom dates import y\nfrom _invest_path import z\n"
        "from lib.nums import n\nfrom typing import T\nimport akshare as ak\n",
        "engine", names)
    assert "from lib.db import x" in out
    assert "from lib.dates import y" in out
    assert "from lib._invest_path import z" in out
    assert "from lib.nums import n" in out          # 已是包内绝对 → 保留
    assert "from typing import T" in out            # stdlib → 保留
    assert "import akshare as ak" in out            # 三方 → 保留


@pytest.mark.parametrize("kind", ["engine", "lib_root", "lib_sub", "pulse_md"])
def test_rewrite_import_preserves_local_names(kind):
    text = "import env  # config\nimport sources as src  # leaf data\nimport json\n"
    out = b._rewrite_imports(text, kind, {"env", "sources"})
    assert "import lib.env as env  # config" in out
    assert "import lib.sources as src  # leaf data" in out
    assert "import json" in out
    assert b._rewrite_imports(out, kind, {"env", "sources"}) == out


def test_rewrite_pulse_md_from_imported_name_not_double_rewritten():
    """review #8：from-import 的**被导入名**不得被裸 import 规则二次改写。

    旧两遍 re.sub 会把 `from etf_md import etf_research` 产出
    `from lib.etf_md import lib.etf_research as etf_research`（SyntaxError 行）。
    """
    names = {"etf_md", "etf_research", "data_bridge", "market_microstructure"}
    out = b._rewrite_imports("from etf_md import etf_research\n", "pulse_md", names)
    assert out == "from lib.etf_md import etf_research\n"
    compile(out, "<pulse-md>", "exec")   # 真 oracle：旧实现此处 SyntaxError

    # pulse SKILL.md 实际形态：`; ` 分隔的多语句单行——from 行之后的独立 import 仍须改写
    out2 = b._rewrite_imports(
        "from data_bridge import get_microstructure; import json;"
        " import market_microstructure\n", "pulse_md", names)
    assert "from lib.data_bridge import get_microstructure" in out2
    assert "import json" in out2
    assert "import lib.market_microstructure as market_microstructure" in out2
    compile(out2, "<pulse-md2>", "exec")

    # 多名称 import：只改第一段（固化既有行为）
    out3 = b._rewrite_imports("import _invest_path, json\n", "pulse_md",
                              names | {"_invest_path"})
    assert out3 == "import lib._invest_path as _invest_path, json\n"

    # 未登记模块的 from 行：被导入名同样不受影响（旧实现会误改）
    out4 = b._rewrite_imports("from unknown_mod import etf_research\n", "pulse_md", names)
    assert out4 == "from unknown_mod import etf_research\n"

    # 幂等
    assert b._rewrite_imports(out2, "pulse_md", names) == out2


def test_tool_file_deps_conflict_fails_loud(tmp_path):
    """review #9：file_deps 的 canonical 绑定被同名模块先占（不同文件）时，
    构建必须显式失败，而不是静默丢掉 canonical（_enqueue/module_map first-wins）。"""
    c = b._Closure("invest-a-stock")
    fake = tmp_path / "etf_md.py"
    fake.write_text("X = 1\n", encoding="utf-8")
    c.module_map["etf_md"] = ("self", fake)
    with pytest.raises(SystemExit) as exc:
        c._add_tool_dependencies("report_qc")
    assert "etf_md" in str(exc.value)


def test_tool_file_deps_same_canonical_binding_passes():
    """同一物理文件经不同 source key 先绑定（cross/self 同 canonical 情形）→ 不算冲突。"""
    canonical = b.SKILLS_DIR / "invest-a-etf" / "scripts/lib" / "etf_md.py"
    c = b._Closure("invest-a-stock")
    c.module_map["etf_md"] = ("cross:invest-a-etf", canonical)
    c._add_tool_dependencies("report_qc")   # 不抛
    assert "etf_research" in c.included and "etf_md" in c.included


def test_rewrite_lib_root_relative():
    names = {"db_util", "cache", "stats"}
    out = b._rewrite_imports(
        "from db_util import connect_db\n    from cache import default_cache\n"
        "from .schema import index_dimensions\nfrom lib.nums import safe_float\n",
        "lib_root", names)
    assert "from .db_util import connect_db" in out
    assert "    from .cache import default_cache" in out
    assert "from .schema import index_dimensions" in out   # 相对保留
    assert "from lib.nums import safe_float" in out        # 绝对保留


def test_rewrite_lib_sub_absolute():
    names = {"db_util"}
    out = b._rewrite_imports("from db_util import x\n", "lib_sub", names)
    assert "from lib.db_util import x" in out


def test_rewrite_pulse_md_inline():
    names = {"data_bridge", "market_microstructure", "_invest_path"}
    out = b._rewrite_imports(
        'import _invest_path; from data_bridge import get_microstructure; '
        'from market_microstructure import snapshot; import json',
        "pulse_md", names)
    assert "import lib._invest_path as _invest_path;" in out
    assert "from lib.data_bridge import get_microstructure" in out
    assert "from lib.market_microstructure import snapshot" in out
    assert "import json" in out                     # stdlib 保留


# ---- (c) 生成物 ----
def test_generated_invest_path_bare_import():
    """生成 _invest_path.py 用裸导入（inline 顶层加载场景 __package__ 为空）。"""
    out = b._generated_invest_path(2)
    assert "from invest_path import (" in out
    assert "from .invest_path import" not in out
    assert "ensure_skills_lib_on_path = ensure_shared_lib_on_path" in out


def test_generated_version_reads_skillmd(tmp_path):
    (tmp_path / "SKILL.md").write_text("---\nname: x\nversion: \"0.2.7\"\n---\n", encoding="utf-8")
    (tmp_path / "lib").mkdir()
    mod_file = tmp_path / "lib" / "version.py"
    mod_file.write_text(b._PACKAGE_VERSION_PY, encoding="utf-8")
    import importlib.util
    spec = importlib.util.spec_from_file_location("pkg_version_test", mod_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.get_package_version() == "0.2.7"


# ---- (d) SKILL.md 改写 ----
def test_skill_md_rewrite_rules():
    # 1. CLI 路径
    text = 'cd "${INVEST_SKILLS_ROOT:-.}" && uv run python skills/invest-a-stock/scripts/invest.py report 600176\n'
    out = b._rewrite_skill_md(text, "invest-a-stock")
    assert "scripts/invest.py report 600176" in out
    assert "skills/invest-a-stock/scripts/" not in out
    # 2. references URL + 链接文本
    out = b._rewrite_skill_md("[report-conventions.md](../../../skills/lib/references/report-conventions.md)\n",
                              "invest-a-stock")
    assert "[report-conventions.md](lib/references/report-conventions.md)" in out
    out = b._rewrite_skill_md("[skills/lib/references/report-conventions.md](../../../skills/lib/references/report-conventions.md)\n",
                              "invest-a-stock")
    assert "[lib/references/report-conventions.md](lib/references/report-conventions.md)" in out
    # 3. CLAUDE.md 章节引用 → 包内真实存在的规则文件（不再降级为 --help）
    out = b._rewrite_skill_md("子命令全清单见 CLAUDE.md「运行命令」。\n", "invest-a-stock")
    assert "见 `lib/references/delivery-qc.md`" not in out  # 运行命令不在映射表 → 原样
    out = b._rewrite_skill_md("走 CLAUDE.md「报告复检流程」三层。\n", "invest-a-stock")
    assert "`lib/references/delivery-qc.md`" in out
    assert "CLAUDE.md" not in out
    out = b._rewrite_skill_md("完整指标见 CLAUDE.md「宏观情景」。\n", "invest-a-stock")
    assert "`lib/references/report-conventions.md`" in out
    # 4. 运行目录行（含第 3 类合并改写）
    text = "> 运行目录：`code/`。必须用 `uv run python`（所有引擎命令已统一带 `${INVEST_SKILLS_ROOT:-.}` cd 前缀）。子命令全清单见 CLAUDE.md「运行命令」。\n"
    out = b._rewrite_skill_md(text, "invest-a-stock")
    assert "运行目录：skill 包根" in out
    assert "见 scripts/invest.py --help" in out
    # 5. Step 0 插入（stock ## CLI 命令 / etf ### CLI / gap-scan ## 运行 均命中一次）
    text = "## CLI 命令\n\n```bash\nuv run python scripts/invest.py --help\n```\n"
    out = b._rewrite_skill_md(text, "invest-a-stock")
    assert "Step 0（首次使用）" in out
    assert out.index("## CLI 命令") < out.index("Step 0")
    out = b._rewrite_skill_md("### CLI\n\n```bash\nuv run python scripts/etf.py --help\n```\n", "invest-a-etf")
    assert "Step 0（首次使用）" in out
    out = b._rewrite_skill_md("## 运行\n\n```bash\nuv run python scripts/scan.py\n```\n", "invest-a-gap-scan")
    assert "Step 0（首次使用）" in out
    # 无 CLI/运行 节（journal 形态）不插入
    out = b._rewrite_skill_md("## 数据查询规范\n\n### 引擎脚本\n", "invest-a-journal")
    assert "Step 0" not in out
    # 无 CLI 的 skill **同样参与**章节引用改写（旧行为是整类跳过 → 包内悬空）
    for skill in b.ENTRY_SCRIPTS:
        out = b._rewrite_skill_md("走 CLAUDE.md「报告复检流程」三层。\n", skill)
        assert "`lib/references/delivery-qc.md`" in out, skill
        assert "CLAUDE.md" not in out, skill
    # 6. 跨 skill 路径（journal → scripts/lib）
    out = b._rewrite_skill_md('cd "${INVEST_SKILLS_ROOT:-.}/skills/invest-a-journal/scripts/lib" && \\\n',
                              "invest-a-journal")
    assert 'cd "${INVEST_SKILLS_ROOT:-.}/scripts/lib" && \\' in out


def test_claude_ref_rewrites_targets_exist():
    """`CLAUDE_REF_REWRITES` 的每个目标都必须是包内真实存在的共享规范。

    映射表指向不存在的文件 = 把「悬空引用」从 SKILL.md 挪进改写结果里，比不改还糟。
    同时锁定落点不变式：共享 ref 在所有 layout 下**恒定**落 `<pkg>/lib/references/`，
    故目标必须以 `lib/references/` 开头（不能是 `scripts/lib/...`）。
    """
    assert b.CLAUDE_REF_REWRITES, "映射表为空 → 章节引用会被原样保留（悬空）"
    refs_dir = ROOT / "skills" / "lib" / "references"
    for chapter, target in b.CLAUDE_REF_REWRITES.items():
        assert target.startswith("lib/references/"), (chapter, target)
        assert (refs_dir / target.removeprefix("lib/references/")).is_file(), (
            f"CLAUDE_REF_REWRITES[{chapter!r}] 指向不存在的规范文件: {target}")


def test_check_package_refs_catches_dangling(tmp_path):
    """指令面检查对两类悬空引用必须报 error（负向验证：检查须能命中）。"""
    (tmp_path / "SKILL.md").write_text(
        "正常行\n"
        "> 详见 CLAUDE.md「运行命令」。\n"                        # A 档：章节引用
        "> 见 lib/references/no-such.md。\n"                      # B 档：规范不存在
        "> 无 CLAUDE.md 的渠道本规范自包含。\n",                   # 说明性提及 → 放行
        encoding="utf-8")
    errors, _warnings = b.check_package_refs(tmp_path)
    joined = "\n".join(errors)
    assert "悬空章节引用" in joined
    assert "共享规范不存在" in joined
    assert not any("自包含" in e for e in errors), "说明性提及被误判为缺陷"


def test_check_package_refs_accepts_workbuddy_layout(tmp_path):
    """WB / release 布局（整棵 skills/ 树未改写）不得被误判为悬空。

    回归：检查器最初只按 SkillHub 布局解析（`<pkg>/lib/references/`、
    `<pkg>/lib/`），对 WB 包报出 43 条假 error —— 正是复核 §9.1 说的「说重」。
    WB 渠道**不改写 SKILL.md、也不改写共享 ref**，故：
      ① 共享规范在 `<pkg>/skills/lib/references/`
      ② 模块在 `<pkg>/skills/lib/` 与 `<pkg>/skills/<skill>/scripts/lib/`
      ③ 共享 ref 内的 `skills/lib/` 是**正确**路径，不适用裸路径检查
    """
    refs = tmp_path / "skills" / "lib" / "references"
    refs.mkdir(parents=True)
    (refs / "delivery-qc.md").write_text(
        "> 命令：`python skills/lib/report_qc.py <报告> --fail-on error`\n"
        "> 随包携带于 skills/lib/references/。\n", encoding="utf-8")
    (tmp_path / "skills" / "lib" / "report_qc.py").write_text("", encoding="utf-8")

    stock = tmp_path / "skills" / "invest-a-stock"
    (stock / "scripts" / "lib").mkdir(parents=True)
    (stock / "scripts" / "lib" / "invest_path.py").write_text("", encoding="utf-8")
    (stock / "SKILL.md").write_text(
        "> 复检见 [delivery-qc.md](../../../skills/lib/references/delivery-qc.md)\n"
        "> 命令：`uv run python skills/lib/report_qc.py <报告> --fail-on error`\n",
        encoding="utf-8")

    errors, warnings = b.check_package_refs(tmp_path)
    assert not errors, f"WB 布局被误判：{errors}"
    assert not warnings, f"WB 布局出现无谓 warning：{warnings}"


def test_rewrite_pulse_md_cd_paths_and_imports():
    text = ('cd "${INVEST_SKILLS_ROOT:-.}/skills/invest-a-journal/scripts/lib" && \\\n'
            'uv run python -c "from market_microstructure import snapshot; import json" 2>/dev/null\n')
    names = {"market_microstructure"}
    out = b._rewrite_pulse_md(text, names)
    assert 'cd "${INVEST_SKILLS_ROOT:-.}" && \\' in out
    assert "from lib.market_microstructure import snapshot" in out
    assert "skills/invest-a-journal" not in out


# ---- (e) 真实构建产物 ----
def test_stock_package_build_single_lib_and_rewrites(tmp_path):
    total = b.build_one("invest-a-stock", b.project_version(), tmp_path, dry_run=False)
    assert 0 < total <= b.MAX_FILES
    dst = tmp_path / "invest-a-stock"
    # 单一 lib：无 shim 双文件（共享模块只出现一次，且为真实现）
    nums = (dst / "scripts/lib/nums.py").read_text(encoding="utf-8")
    assert "Shim" not in nums and "from nums import" not in nums
    assert not (dst / "lib/nums.py").exists(), "共享模块不得双份存在于 <pkg>/lib/"
    # collector 子包完整
    for sub in ("_base", "_legacy", "_sources", "_orchestrate"):
        assert (dst / "scripts/lib/collector" / f"{sub}.py").is_file()
    # 引擎改写: 裸导入已 lib. 化
    invest = (dst / "scripts/invest.py").read_text(encoding="utf-8")
    assert "from lib import collector, env, render" in invest
    # 生成物
    assert (dst / "scripts/lib/_invest_path.py").is_file()
    assert (dst / "scripts/lib/version.py").is_file()
    assert "SKILL.md frontmatter" in (dst / "scripts/lib/version.py").read_text(encoding="utf-8")
    # SKILL.md 改写
    md = (dst / "SKILL.md").read_text(encoding="utf-8")
    assert "skills/invest-a-stock/scripts/" not in md
    assert "Step 0" in md and "uv venv && uv pip install -r requirements.txt" in md
    assert "见 scripts/invest.py --help" in md
    # 共享 references 落包根 lib/references/
    assert (dst / "lib/references/report-conventions.md").is_file()
    assert (dst / "lib/references/delivery-qc.md").is_file()   # 复检规则随包可达
    # B5：共享 ref 的路径按包布局改写（script 布局 → scripts/lib/；不得残留裸仓库路径）
    dq = (dst / "lib/references/delivery-qc.md").read_text(encoding="utf-8")
    assert "skills/lib/" not in dq, "共享规范残留裸仓库路径 → 包内死链"
    assert "scripts/lib/report_qc.py" in dq
    # 仓库 references/modules.md 的 ../../lib/ 链接在独立包中须落到 ../lib/。
    modules = (dst / "references/modules.md").read_text(encoding="utf-8")
    assert "[report-conventions.md §7](../lib/references/report-conventions.md)" in modules
    assert (dst / "references" / "../lib/references/report-conventions.md").is_file()
    # 指令面检查：本包无悬空引用
    errors, _warnings = b.check_package_refs(dst)
    assert not errors, errors


def test_etf_package_build_closure(tmp_path):
    total = b.build_one("invest-a-etf", b.project_version(), tmp_path, dry_run=False)
    assert 0 < total <= b.MAX_FILES
    dst = tmp_path / "invest-a-etf"
    assert (dst / "scripts/lib/etf_data.py").is_file()          # etf 自身
    assert (dst / "scripts/lib/store.py").is_file()             # stock 闭包（etf 依赖）
    assert (dst / "scripts/lib/nums.py").is_file()              # 共享真实现（非 shim）
    # 死模块不进包（futures_data 无引用）
    assert not (dst / "scripts/lib/futures_data.py").exists()
    # 引擎无裸导入
    etf = (dst / "scripts/etf.py").read_text(encoding="utf-8")
    assert "from lib.etf_data import" in etf
    assert "_SCRIPT_PARENT" not in etf                          # 旧注入机制已移除
    # 单一 lib（无包根 lib/ 重复）
    assert not (dst / "lib/store.py").exists()


def test_journal_package_inline_layout(tmp_path):
    total = b.build_one("invest-a-journal", b.project_version(), tmp_path, dry_run=False)
    assert 0 < total <= b.MAX_FILES
    dst = tmp_path / "invest-a-journal"
    # inline 形态: lib 模块保持裸导入（不 rewrite）+ 双 _invest_path 引导
    db = (dst / "scripts/lib/db.py").read_text(encoding="utf-8")
    assert "from db_util import connect_db" in db
    assert (dst / "scripts/lib/_invest_path.py").is_file()
    assert (dst / "scripts/_invest_path.py").is_file()          # engine 上下文引导
    # journal 的 etf_data → etf canonical
    assert "Canonical owner" in (dst / "scripts/lib/etf_data.py").read_text(encoding="utf-8")
    # SKILL.md cd 路径收口
    md = (dst / "SKILL.md").read_text(encoding="utf-8")
    assert "skills/invest-a-journal/scripts/lib" not in md


def test_delivery_qc_tool_in_every_standalone_package(tmp_path):
    for skill in ("invest-a-journal", "invest-a-gap-scan", "invest-a-pattern-scan",
                  "invest-hk-stock", "invest-a-discover-scan"):
        b.build_one(skill, b.project_version(), tmp_path, dry_run=False)
        root = tmp_path / skill
        assert (root / "scripts/lib/report_qc.py").is_file(), skill
        assert (root / "scripts/references/compliance_rules.yaml").is_file(), skill
        assert "uv run python scripts/lib/report_qc.py" in (
            root / "lib/references/delivery-qc.md").read_text(encoding="utf-8")
        run = subprocess.run(
            [sys.executable, "scripts/lib/report_qc.py", "--help"],
            cwd=root, capture_output=True, text=True,
        )
        assert run.returncode == 0, (skill, run.stderr)
        errors, _ = b.check_package_refs(root)
        assert not errors, (skill, errors)


def test_pulse_package_lib_at_root(tmp_path):
    total = b.build_one("invest-a-pulse", b.project_version(), tmp_path, dry_run=False)
    assert 0 < total <= b.MAX_FILES
    dst = tmp_path / "invest-a-pulse"
    # 模块落包根 lib/（无 scripts 目录）
    assert (dst / "lib/market_microstructure.py").is_file()     # journal 合入
    assert (dst / "lib/store.py").is_file()                     # stock 合入
    assert (dst / "lib/data_bridge.py").is_file()               # 共享
    assert not (dst / "scripts").exists()
    # SKILL.md 内联改写: cd 收口 + 裸导入 lib. 化
    md = (dst / "SKILL.md").read_text(encoding="utf-8")
    assert "skills/invest-a-journal" not in md
    assert "skills/invest-a-stock" not in md
    assert "from lib.market_microstructure import" in md
    assert "import lib._invest_path" in md
    # B5：pulse 布局 → lib/（与 script 布局的 scripts/lib/ 区分）
    dq = (dst / "lib/references/delivery-qc.md").read_text(encoding="utf-8")
    assert "skills/lib/" not in dq, "共享规范残留裸仓库路径 → 包内死链"
    assert "lib/report_qc.py" in dq and "scripts/lib/report_qc.py" not in dq
    errors, _warnings = b.check_package_refs(dst)
    assert not errors, errors


def test_pattern_package_gap_modules(tmp_path):
    total = b.build_one("invest-a-pattern-scan", b.project_version(), tmp_path, dry_run=False)
    assert 0 < total <= b.MAX_FILES
    dst = tmp_path / "invest-a-pattern-scan"
    # gap canonical 合入（pattern 的 kline_source/universe 是转发 shim；gap_scanner
    # 仅 gap 自身 scan.py 使用，不进 pattern 闭包）
    kline = (dst / "scripts/lib/kline_source.py").read_text(encoding="utf-8")
    assert "Shim" not in kline
    assert not (dst / "scripts/lib/gap_scanner.py").exists()
    assert (dst / "scripts/lib/universe.py").is_file()
    # 包内 invest_path 提供 load_gap_scan_module
    ip = (dst / "scripts/lib/invest_path.py").read_text(encoding="utf-8")
    assert "import_module" in ip and "load_gap_scan_module" in ip


# ---- (e2) 闭包自闭合（发布包不得有悬空 lib.X）----
_GENERATED_MODULES = {"_invest_path", "invest_path"}


def _dangling_lib_imports(skill: str) -> set[tuple[str, str]]:
    """闭包文本中显式 `lib.X` 引用但 X 未入闭包 → {(来源, target)}。

    生成模块（_invest_path/invest_path）由 plan() 单独落包，不在 included 内，豁免。
    属性形式（from lib.X import func → target `lib.X.func`）以首段回溯判定归属。
    """
    c = b._Closure(skill)
    src = b.SKILLS_DIR / skill
    entries = [p for p in sorted((src / "scripts").glob("*.py")) if p.name != "__init__.py"]
    md = ""
    if c.layout in ("inline", "pulse"):
        md = (src / "SKILL.md").read_text(encoding="utf-8")
    c.compute(entries, md)
    texts = [(p.name, p.read_text(encoding="utf-8")) for p in entries]
    texts += [(n, f.read_text(encoding="utf-8")) for n, (_, f) in c.included.items()]
    if md:
        texts.append(("SKILL.md", md))
    out: set[tuple[str, str]] = set()
    for label, text in texts:
        for target, level in b._parse_imports(text):
            if level != 0 or not target.startswith("lib."):
                continue
            name = target[len("lib."):]
            head = name.split(".")[0]
            if name in c.included or head in c.included or head in _GENERATED_MODULES:
                continue
            out.add((label, target))
    return out


def test_published_packages_have_no_dangling_lib_imports():
    """每个发布包的闭包必须自闭合：显式 lib.X 引用不得被 _resolve 静默丢弃。

    R1 验收 H4/F3 的包内路径自适应只覆盖了路径解析，未覆盖 lib 闭包依赖——
    event-calendar 的 lib/proxy（unlock_source 东财直连）因 CROSS_LIBS 缺条目
    被丢弃，分发形态下池模式全部取数失败且错误归因到数据源，而仓库布局测试全绿。
    """
    for skill in b.PUBLISH_SKILLS:
        dangling = _dangling_lib_imports(skill)
        assert not dangling, f"{skill} 闭包悬空引用: {sorted(dangling)}"


def test_event_calendar_is_not_published(tmp_path):
    assert "invest-a-event-calendar" not in b.PUBLISH_SKILLS
    assert not (b.SKILLS_DIR / "invest-a-event-calendar" / "SKILL.md").exists()
    assert b.main(["--skills", "invest-a-event-calendar", "--out", str(tmp_path)]) == 0
    assert not (tmp_path / "invest-a-event-calendar").exists()


def test_discover_package_bundles_dynamic_hk_modules(tmp_path):
    """单独分发的 discover-scan 也必须能运行其 advertised 的 --pool hk。"""
    total = b.build_one("invest-a-discover-scan", b.project_version(), tmp_path, dry_run=False)
    assert 0 < total <= b.MAX_FILES
    dst = tmp_path / "invest-a-discover-scan"
    lib = dst / "scripts" / "lib"
    for name in ("hk_quote", "hk_financials", "hk_calendar", "hk_codes"):
        assert (lib / f"{name}.py").is_file(), f"动态 HK 依赖未随包: {name}"

    # CLI 实际把 scripts/lib 插入 sys.path 后以**顶层**导入 sources_hk；不得只测
    # ``from lib import`` 的包导入形态，否则 __package__ 非空会掩盖分发包故障。
    code = (
        f"import sys; sys.path.insert(0, r'{lib}')\n"
        "import sources_hk\n"
        "mod = sources_hk._load_hk_module('hk_quote')\n"
        "assert str(mod.__file__).endswith('/scripts/lib/hk_quote.py')\n"
        "print('OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, f"包内 HK loader 失败:\n{proc.stderr[-2000:]}"
    assert "OK" in proc.stdout


def test_generated_discover_cli_scans_renders_and_stores_offline(tmp_path):
    """Exercise module bindings through the generated CLI, beyond argparse help."""
    b.build_one("invest-a-discover-scan", b.project_version(), tmp_path, dry_run=False)
    dst = tmp_path / "invest-a-discover-scan"
    reports = tmp_path / "reports"
    snapshots = tmp_path / "snapshots"
    code = f"""
import runpy, sys
sys.path.insert(0, {str(dst / 'scripts')!r})
import lib.sources as sources
import requests
def no_network(*args, **kwargs):
    raise AssertionError('unexpected network request')
requests.sessions.Session.request = no_network
sources.has_token = lambda: True
sources.latest_trade_date = lambda: '20990105'
sources.fetch_stock_basic = lambda: [
    {{'ts_code': f'60000{{i}}.SH', 'name': f'BindingFixture{{i}}',
      'industry': 'Fixture', 'market': '主板'}} for i in range(8)]
sources.fetch_daily_basic = lambda date: [
    {{'ts_code': f'60000{{i}}.SH', 'pe_ttm': 5 if i == 0 else 50 + i,
      'dv_ratio': 1, 'close': 10, 'total_mv': 100000}} for i in range(8)]
sources.fetch_fina_indicator = lambda code: [
    {{'end_date': '20981231', 'roe_yearly': 15, 'profit_dedt': 1000000}}]
sources.fetch_forecast = lambda code: [{{'p_change_max': 20}}]
sources.rf_10y_pct = lambda: (2, 'offline-binding-fixture')
sources.market_form_context = lambda: {{'available': False, 'note': 'offline-binding-fixture'}}
sys.argv = ['discover_scan.py', '--out-dir', {str(reports)!r}]
runpy.run_path({str(dst / 'scripts/discover_scan.py')!r}, run_name='__main__')
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code], cwd=tmp_path,
        env={**os.environ, "TUSHARE_TOKEN": "bogus", "INVEST_DEV": "0",
             "INVEST_DISCOVERY_DIR": str(snapshots)}, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    report_files = list(reports.glob("*.md"))
    assert len(report_files) == 1
    report = report_files[0].read_text(encoding="utf-8")
    assert "BindingFixture0" in report
    assert "20990105" in report
    assert "offline-binding-fixture" in report
    assert "不构成投资建议" in report
    records = [json.loads(line) for path in snapshots.glob("*.jsonl")
               for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["trade_date"] == "20990105"
    assert [h["name"] for h in records[0]["hits"]] == ["BindingFixture0"]


def test_generated_env_token_and_trade_calendar_offline(tmp_path):
    """The generated shared modules must retain env for .env and calendar calls."""
    b.build_one("invest-a-discover-scan", b.project_version(), tmp_path, dry_run=False)
    dst = tmp_path / "invest-a-discover-scan"
    token = "offlineBindingFixture" * 3
    (dst / ".env").write_text(f"TUSHARE_TOKEN={token}\n", encoding="utf-8")
    code = f"""
import os, sys
sys.path.insert(0, {str(dst / 'scripts')!r})
os.environ.pop('TUSHARE_TOKEN', None)
import lib.env as env
env.GLOBAL_CONFIG_FILE = env.PROJECT_ROOT / 'absent-global.env'
assert str(env.PROJECT_ENV_FILE) == {str(dst / '.env')!r}
from lib.tushare_client import TushareClient
assert TushareClient()._token == {token!r}, '.env token lost in generated client'
import lib.trade_cal as calendar
import pandas as pd
import requests
def no_network(*args, **kwargs):
    raise AssertionError('unexpected network request')
requests.sessions.Session.request = no_network
calls = []
def query(self, api_name, **params):
    assert self._token == {token!r}
    calls.append(api_name)
    if api_name == 'stock_basic':
        return pd.DataFrame([{{'ts_code': '600000.SH'}}])
    assert api_name == 'trade_cal'
    return pd.DataFrame([{{'cal_date': '20990105'}}])
TushareClient.query = query
assert calendar.fetch_trade_cal('20990101', '20990110') == (['20990105'], False)
assert calls == ['stock_basic', 'trade_cal'], calls
calendar._CLIENT = None
calendar._clear_trade_cal_cache()
env.get_config = lambda: {{}}
calls.clear()
dates, estimated = calendar.fetch_trade_cal('20990101', '20990110')
assert dates and estimated is True
assert calls == [], 'missing-token fallback queried remote client'
print('offline-calendar-and-env-OK')
"""
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", code],
                          cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "offline-calendar-and-env-OK" in proc.stdout


# ---- (e3) SKILL.md 强制工具（report_qc「机器层准出」）进包 ----
def _mandating_skills() -> list[str]:
    return sorted(p.parent.name for p in b.SKILLS_DIR.glob("*/SKILL.md")
                  if "skills/lib/report_qc.py" in p.read_text(encoding="utf-8"))


def test_mandated_tool_seeded_from_skill_md():
    """强制工具须由 SKILL.md 引用驱动入闭包（含动态加载目标 lint）。

    report_qc 经 importlib.import_module("_invest_lib.lint") 与 f-string 形式动态
    加载，ast 与正则均无法静态解析 → 闭包 BFS 抓不到 lint，须显式 seed。
    """
    mandating = _mandating_skills()
    assert mandating, "未发现任何强制 report_qc 的 SKILL.md"
    for skill in mandating:
        c = b._Closure(skill)
        c.add_mandated_tools(
            (b.SKILLS_DIR / skill / "SKILL.md").read_text(encoding="utf-8"))
        assert "report_qc" in c.included, f"{skill}: report_qc 未入闭包"
        assert "lint" in c.included, f"{skill}: lint（动态加载目标）未入闭包"
        for name in ("etf_research", "etf_md"):
            assert c.included[name][1] == b.SKILLS_DIR / "invest-a-etf" / "scripts/lib" / f"{name}.py"


def test_imported_qc_closes_filename_dependencies(tmp_path):
    entry = tmp_path / "entry.py"
    entry.write_text("import report_qc\n", encoding="utf-8")
    c = b._Closure("invest-a-stock")
    c.compute([entry])
    assert {"etf_research", "etf_md", "lint", "analysis_schema"} <= c.included.keys()


def test_packaged_qc_research_equivalence_and_counterexamples(tmp_path):
    """Run both generated QC CLIs on the same sealed research MD/payload/HTML."""
    for skill in ("invest-a-stock", "invest-a-etf"):
        b.build_one(skill, b.project_version(), tmp_path, dry_run=False)
    artifact = tmp_path / "588000-离线研究测试"
    artifact.mkdir()
    original = "公司原文说明经营情况仍待验证。"
    (artifact / "original.txt").write_text(original, encoding="utf-8")
    import hashlib
    sha = hashlib.sha256(original.encode()).hexdigest()
    research = {
        "schema_version": 1, "symbol": "588000", "as_of": "2026-10-12",
        "holdings_as_of": "2026-06-30", "question": "经营变化如何解释？",
        "budget": {"max_names": 1, "target_cov_pct": 8},
        "selection": [{"code": "688008", "reason": "检验经营变化"}],
        "sources": [{"id": "S1", "url": "https://example.com/original.pdf",
                     "title": "离线原文", "source_type": "original", "sha256": sha,
                     "text_sha256": sha, "path": "original.txt", "text_path": "original.txt",
                     "locator": "第一段", "excerpt": original, "published_date": "2026-08-28",
                     "read_at": "2026-10-12T10:00:00+08:00"}],
        "facts": [{"id": "F1", "kind": "company", "code": "688008", "statement": original,
                   "source_ids": ["S1"], "period_start": "2026-01-01", "period_end": "2026-06-30"}],
        "insights": [{"id": "I1", "title": "经营解释", "fact_ids": ["F1"],
                      "codes": ["688008"], "scope": "selected_holdings",
                      "interpretation": "经营变化尚待验证。", "transmission": "行业传导尚待验证。",
                      "etf_link": "仅说明所选对象。", "conditional_conclusion": "需观察后续披露。",
                      "alternative": "可能是期间变化。", "falsifier": "后续披露与解释相反。",
                      "boundary": "所选对象未代表全组合。"}],
    }
    (artifact / "research.json").write_text(json.dumps(research, ensure_ascii=False), encoding="utf-8")
    md = artifact / "2026-10-12-11-00-00.md"
    code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lib.etf_research import attach_research, load_research_input
from lib.etf_generation import seal_etf_payload
from lib.etf_html import render_etf_html
md = Path(sys.argv[2])
p = {"symbol": "588000", "generated_at": "2026-10-12T11:00:00+08:00",
     "profile": {}, "quote": {}, "kline": {}, "share_history": {}, "history": None,
     "events": {}, "playbook": None,
     "holdings": {"status": "ok", "report_date": "2026-06-30", "top10_sum_pct": 8,
                  "holding_scope": "前十大，非全组合",
                  "rows": [{"code": "688008", "name": "离线测试", "pct": 8}]}}
r = attach_research(p, load_research_input(md.parent / "research.json", "588000"),
                    financial_getter=lambda _: {"status": "missing", "note": "离线原文验证"})
seal_etf_payload(p)
body = ("# 588000 ETF 研究备忘录\\n\\n> 本备忘录由 AI 辅助生成，不构成投资建议。\\n\\n"
        + r["narrative_md"] + "\\n\\n" + r["appendix_md"] + "\\n\\n> 不构成投资建议。\\n")
md.write_text(body, encoding="utf-8")
md.with_suffix(".payload.json").write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
md.with_suffix(".html").write_text(render_etf_html(p, md_text=body,
    generation={"payload_hash": p["_meta"]["payload_hash"]}), encoding="utf-8")
"""
    prep = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                           str(tmp_path / "invest-a-etf/scripts"), str(md)],
                          cwd=tmp_path, capture_output=True, text=True)
    assert prep.returncode == 0, prep.stderr

    def check_both():
        outputs = []
        for skill in ("invest-a-stock", "invest-a-etf"):
            qc = tmp_path / skill / "scripts/lib/report_qc.py"
            lib = qc.parent
            scripts = lib.parent
            # 隔离壳（review #10）：`-I` 禁 PYTHONPATH/user-site 且不注入脚本目录
            # （-I ⇒ -E -s -P；直跑 `python -I <qc>` 会因缺 script-dir 起不来），
            # 显式补 path 后 runpy 执行——「包自足」断言不被仓库/用户环境兜底。
            argv = [str(qc), str(md), "--json", "--profile", "engine", "--fail-on", "error"]
            code = (
                "import sys, runpy\n"
                f"sys.path.insert(0, {str(scripts)!r})\n"
                f"sys.path.insert(0, {str(lib)!r})\n"
                f"sys.argv = {argv!r}\n"
                f"runpy.run_path({str(qc)!r}, run_name='__main__')\n"
            )
            proc = subprocess.run([sys.executable, "-I", "-B", "-c", code],
                                  cwd=tmp_path, capture_output=True, text=True)
            assert proc.returncode in (0, 1, 2), proc.stderr
            assert proc.stdout, proc.stderr
            result = json.loads(proc.stdout)[0]
            findings = [f for layer in result["layers"] for f in layer["details"]]
            assert not any(f["id"] == "etf-generation-check-error" for f in findings)
            outputs.append((proc.returncode, result))
        assert outputs[0] == outputs[1]
        rc, result = outputs[0]
        return rc, result, [f for layer in result["layers"] for f in layer["details"]]

    rc, valid, findings = check_both()
    assert valid["overall"] != "FAIL", valid
    assert not any(f["id"].startswith("etf-operating-research") for f in findings)
    body = md.read_text(encoding="utf-8")
    md.write_text(body.replace("研究问题：经营变化如何解释？", "研究问题：已确认改善。"), encoding="utf-8")
    rc, invalid, findings = check_both()
    assert invalid["overall"] == "FAIL" and rc != 0
    assert any(f["id"] == "etf-operating-research" for f in findings)
    md.write_text(body, encoding="utf-8")
    html = md.with_suffix(".html")
    html.write_text(html.read_text(encoding="utf-8").replace('data-operating-research="1"', ""),
                    encoding="utf-8")
    rc, invalid_html, findings = check_both()
    assert invalid_html["overall"] == "FAIL" and rc != 0
    assert any(f["id"] == "etf-operating-research-html" for f in findings)


def test_mandated_qc_tool_packaged_and_runnable(tmp_path):
    """「机器层准出（必跑）」命令须在包内真实可运行，而非指向不存在的仓库路径。

    回归：包内既无 report_qc 也无路径改写 → 分发用户执行 SKILL.md 强制的命令直接
    can't open file …/skills/lib/report_qc.py，闸门在大多数用户收到的形态下失效。
    """
    b.build_one("invest-a-stock", b.project_version(), tmp_path, dry_run=False)
    dst = tmp_path / "invest-a-stock"
    lib = dst / "scripts" / "lib"
    assert (lib / "report_qc.py").is_file(), "report_qc 未进包"
    assert (lib / "lint.py").is_file(), "lint（动态加载目标）未进包"
    assert (lib / "codes.py").is_file(), "codes（report_qc 依赖）未进包"
    # W1/v0.3.3：report_qc 经 _invest_lib.report_semantics 动态加载语义检查，
    # 静态 import 闭包抓不到，须由 MANDATED_TOOLS.deps 显式带入。
    assert (lib / "report_semantics.py").is_file(), "report_semantics（动态加载目标）未进包"
    assert (lib / "financial_periods.py").is_file(), "financial_periods（截止/修订唯一实现）未进包"
    assert (dst / "scripts/references/compliance_rules.yaml").is_file(), "规则数据未随包"

    md = (dst / "SKILL.md").read_text(encoding="utf-8")
    assert "skills/lib/report_qc.py" not in md, "SKILL.md 路径未改写"
    assert "scripts/lib/report_qc.py" in md

    # 包内真实跑通动态加载链：report_qc → _load_lint_module → compliance_rules.yaml
    code = (
        f"import sys; sys.path.insert(0, r'{lib}')\n"
        "import report_qc\n"
        "rules = report_qc._load_lint_module().load_rules()\n"
        "sem = report_qc._load_stock_module('report_semantics')\n"
        "fp = report_qc._load_stock_module('financial_periods')\n"
        "print('OK', len(rules), isinstance(sem.analyze(None, None), list),\n"
        "      fp.cutoff_date({'fetched_at': '2026-10-29T13:00:00+00:00'}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, f"包内动态加载失败:\n{proc.stderr[-2000:]}"
    assert "OK" in proc.stdout


# ---- (f) >200 守卫非零退出 + dry-run ----
def test_overflow_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setattr(b, "MAX_FILES", 3)
    rc = b.main(["--dry-run", "--out", str(tmp_path), "--skills", "invest-a-pulse"])
    assert rc != 0


def test_within_limit_exits_zero(tmp_path):
    rc = b.main(["--dry-run", "--out", str(tmp_path), "--skills", "invest-a-stock", "invest-a-etf"])
    assert rc == 0


def test_dry_run_all_packages_within_200(tmp_path):
    """全部包 ≤200（**分发硬限制**，与历史预算断言分开）。"""
    for skill in b.PUBLISH_SKILLS:
        total = b.build_one(skill, b.project_version(), tmp_path, dry_run=True)
        assert 0 < total <= b.MAX_FILES, f"{skill}: {total} 超限"
    # ETF 包预算（**实现细节预算**，非分发硬限制）：用于拦"闭包异常膨胀"回归，
    # 数值按当轮实际闭包 + 少量余量维护；>200 的硬门禁由上面的循环与
    # test_over_max_fails（monkeypatch MAX_FILES=3）继续保证。
    #
    # 历史：v0.2.7 时代全量复制 129 → 闭包裁剪后 102（2026-09-03）→ 121
    # （2026-09-14 共享 render 面并入）→ 125（2026-09-30 report_snapshot 并入）。
    # 2026-10-08 v0.3.2 B06 实测 **130**（新增 etf_generation.py 与共享
    # snapshot_core.py/evidence_tags.py；report_qc 同代消费层随 SKILL.md
    # 「机器层准出」强制入包）——旧断言 <130 属预算未随闭包更新而失效，
    # 按实测更新为 <145（不放宽到接近硬限制，保留对异常增长的拦截能力）。
    # 注意闭包扫描是 AST 全程遍历（build_skillhub_packages.py:279-286），
    # 函数内 import 同样计入，改动态 import 只会让运行时 ImportError 而非省文件。
    etf_total = b.build_one("invest-a-etf", b.project_version(), tmp_path, dry_run=True)
    assert etf_total < 145, f"invest-a-etf 闭包 {etf_total} 超出预算 145（检查是否异常膨胀）"


# ---- 主仓库源文件不得被回写 ----
def test_source_files_untouched():
    md = (b.SKILLS_DIR / "invest-a-stock" / "SKILL.md").read_text(encoding="utf-8")
    assert "skills/invest-a-stock/scripts/invest.py" in md
    assert "../lib/references/" in md
    assert (b.SKILLS_DIR / "invest-a-stock" / "../lib/references/report-conventions.md").is_file()
    assert "Step 0" not in md
    etf_py = (b.SKILLS_DIR / "invest-a-etf" / "scripts" / "etf.py").read_text(encoding="utf-8")
    assert "from etf_data import" in etf_py                     # 源文件裸导入保留
    assert "_SCRIPT_PARENT" not in etf_py


# ---- (g) 独立包 lib 根 namespace 化：双包同解释器共存 regression ----
def test_lib_root_init_is_noop_classification(tmp_path):
    """namespace 降级前置判据：仅 docstring/``__future__``/空（注释）→ noop；含语句 → 否。

    真实共享 `skills/lib/__init__.py`（docstring + future）与 stock `scripts/lib/__init__.py`
    （仅注释）都必须判为 noop，降级才安全。
    """
    def _w(name: str, text: str) -> Path:
        p = tmp_path / name
        p.write_text(text, encoding="utf-8")
        return p

    assert b._lib_root_init_is_noop(b.LIB_DIR / "__init__.py") is True
    assert b._lib_root_init_is_noop(
        b.SKILLS_DIR / "invest-a-stock" / "scripts" / "lib" / "__init__.py") is True
    assert b._lib_root_init_is_noop(
        _w("doc.py", '"""pkg doc"""\nfrom __future__ import annotations\n')) is True
    assert b._lib_root_init_is_noop(_w("comment.py", "# bare package marker\n")) is True
    # 含执行职责（赋值 / 导入职责 / 副作用）→ 不可 namespace 化
    assert b._lib_root_init_is_noop(_w("assign.py", '"""d"""\nX = 1\n')) is False
    assert b._lib_root_init_is_noop(_w("imp.py", "from . import _legacy as _m\n")) is False
    assert b._lib_root_init_is_noop(_w("side.py", "print('boot')\n")) is False


def test_exec_duty_lib_root_init_stops_build(monkeypatch, tmp_path):
    """源 lib 根含可执行职责时，构建必须停交（SystemExit），不得静默降级丢职责。"""
    monkeypatch.setattr(b, "_lib_root_init_is_noop", lambda _p: False)
    with pytest.raises(SystemExit) as exc:
        b.build_one("invest-a-stock", b.project_version(), tmp_path, dry_run=False)
    assert "可执行职责" in str(exc.value)
    assert not (tmp_path / "invest-a-stock").exists(), "停交后不得留下半成品目录"


def _dual_import_child(sequence, *, probe: bool) -> str:
    """生成 -I -B 子进程代码：按 sequence 依次插 scripts 并 import lib.<domain>。

    **不吞 ImportError**（无 try/except）——任一导入失败进程即非零退出。probe=True 时
    追加实际 entry（etf/invest）+ 公共桥（invest_path）+ helper（data_bridge）+
    子包 collector 导入，并打印 M5JSON 结果行。
    """
    lines = ["import sys"]
    for i, (domain, scripts) in enumerate(sequence):
        lines.append(f"sys.path.insert(0, {str(scripts)!r})")
        lines.append(f"import lib.{domain} as m{i}")
    lines.append("import json")
    lines.append("out = {'domains': {}}")
    for i, (domain, _scripts) in enumerate(sequence):
        lines.append(f"out['domains'][{domain!r}] = m{i}.__file__")
    if probe:
        lines += [
            "import etf as _etf",
            "import invest as _invest",
            "out['entries'] = {'etf': _etf.__file__, 'invest': _invest.__file__}",
            "import lib.invest_path as _bridge",
            "out['bridge'] = _bridge.__file__",
            "out['etf_data'] = _bridge.load_invest_a_etf_module().__file__",
            "import lib.data_bridge as _helper",
            "out['helper'] = _helper.__file__",
            "import lib.collector as _col",
            "pub = [n for n in vars(_col) if not n.startswith('_')]",
            "assert pub, 'collector __init__ 再导出职责丢失'",
            "out['collector'] = _col.__file__",
            "out['collector_pub'] = len(pub)",
        ]
    lines.append("print('M5JSON ' + json.dumps(out))")
    return "\n".join(lines) + "\n"


def _run_dual_import(sequence, *, cwd, probe: bool = False):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", _dual_import_child(sequence, probe=probe)],
        capture_output=True, text=True, cwd=str(cwd),
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def _child_json(proc):
    for line in proc.stdout.splitlines():
        if line.startswith("M5JSON "):
            return json.loads(line[len("M5JSON "):])
    return None


def test_standalone_etf_stock_lib_namespace_merge_both_orders(tmp_path):
    """ETF + stock 两独立包构建到同根：单解释器共载不得被前包 `lib` 遮蔽。

    M5 §4 反例：两包 lib 根各带普通 `__init__.py` → 首包 `lib` 抢占顶层名，后包私有
    模块 `lib.etf_html`/`lib.market_microstructure` → ModuleNotFoundError（正逆同构）。
    本测试证明根降级 namespace 后**正逆两序**均 rc0、各 domain 解析到各自候选包，
    且 entry/桥/helper/子包 collector 均正常；并在私有副本恢复普通 marker 复现旧反例。
    """
    for skill in ("invest-a-stock", "invest-a-etf"):
        b.build_one(skill, b.project_version(), tmp_path, dry_run=False)
    stock_pkg = tmp_path / "invest-a-stock"
    etf_pkg = tmp_path / "invest-a-etf"
    stock_scripts = stock_pkg / "scripts"
    etf_scripts = etf_pkg / "scripts"
    mm_file = stock_scripts / "lib" / "market_microstructure.py"
    etf_html_file = etf_scripts / "lib" / "etf_html.py"
    etf_data_file = etf_scripts / "lib" / "etf_data.py"
    stock_etf_data_file = stock_scripts / "lib" / "etf_data.py"
    # Shared QC now bundles research's transitive ETF data dependency in stock.
    # Either namespace candidate is valid, and both must be the same canonical code.
    assert stock_etf_data_file.read_bytes() == etf_data_file.read_bytes()

    forward = [("market_microstructure", stock_scripts), ("etf_html", etf_scripts)]
    reverse = [("etf_html", etf_scripts), ("market_microstructure", stock_scripts)]

    for label, seq in (("stock->etf", forward), ("etf->stock", reverse)):
        proc = _run_dual_import(seq, cwd=tmp_path, probe=True)
        assert proc.returncode == 0, f"{label}: rc={proc.returncode}\n{proc.stderr[-2000:]}"
        data = _child_json(proc)
        assert data is not None, (label, proc.stdout)
        # 各私有 domain 解析到各自候选包（未被前包 namespace 遮蔽）
        assert Path(data["domains"]["market_microstructure"]).resolve() == mm_file.resolve(), label
        assert Path(data["domains"]["etf_html"]).resolve() == etf_html_file.resolve(), label
        # 实际 entry（etf/invest）+ 公共桥/helper 正常
        assert Path(data["entries"]["etf"]).resolve() == (etf_scripts / "etf.py").resolve(), label
        assert Path(data["entries"]["invest"]).resolve() == (stock_scripts / "invest.py").resolve(), label
        assert Path(data["etf_data"]).resolve() in {
            etf_data_file.resolve(), stock_etf_data_file.resolve()}, label
        assert data["helper"].endswith("data_bridge.py"), label
        # 子包 collector 的 __init__ 执行职责（再导出）在 namespace 化后仍保留
        assert data["collector_pub"] > 0, label

    # 反例（私有 tmp 副本，不污染生产/构建包）：恢复 lib 根普通包 marker
    reg = tmp_path / "regular-marker"
    for skill in ("invest-a-stock", "invest-a-etf"):
        shutil.copytree(tmp_path / skill, reg / skill)
        (reg / skill / "scripts" / "lib" / "__init__.py").write_text(
            "# bare package marker\n", encoding="utf-8")
    reg_stock = reg / "invest-a-stock" / "scripts"
    reg_etf = reg / "invest-a-etf" / "scripts"
    for label, seq, missing in (
        ("stock->etf", [("market_microstructure", reg_stock), ("etf_html", reg_etf)],
         "lib.etf_html"),
        ("etf->stock", [("etf_html", reg_etf), ("market_microstructure", reg_stock)],
         "lib.market_microstructure"),
    ):
        proc = _run_dual_import(seq, cwd=tmp_path)
        assert proc.returncode != 0, (
            f"{label}: 恢复普通 marker 后仍成功 → 本回归未覆盖遮蔽缺陷\n{proc.stdout}")
        assert "ModuleNotFoundError" in proc.stderr, (label, proc.stderr[-800:])
        assert missing in proc.stderr, (label, proc.stderr[-800:])
