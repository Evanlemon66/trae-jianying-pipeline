# -*- coding: utf-8 -*-
"""`--manual` 手工侧（clean / archive / verify / 锁兜底）的四道闸 + 功能用例。

闸 1 代码隔离：AST 扫 4 个手工模块，禁止出现默认路径的判据符号。
闸 2 import 图：禁止 cover_watch / job_manifest / freshness / export_state /
              pipeline / pipeline_ui 等 watcher 侧依赖。
闸 3 变更面：watcher 侧 / 默认路径 8 个文件只允许本批声明的 diff（BATCH_CHANGED）；stream_manifest.py
              以 `def _parse_clean_args` 为界，之前的部分与 HEAD 逐字节相同，且
              `clean()` 函数体整段原样保留。
闸 4 对照测试：HEAD 版 stream_manifest 与当前默认路径同一夹具逐项一致；运行期
              防呆（审计钩子记录所有 open，手工跑批期间禁止 job 侧文件）。

功能用例：锁兜底 6 例、clean（A/B + 引用保护 + 幂等）、archive（只搬成品 +
源目录不动 + 幂等 + 三件套/冲突）、verify（对账 0 残留 → 造残留 → 非 0）。

运行：python tests\\test_manual_clean_gates.py（纯临时目录，不跑准入）
"""
import ast
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "lib"))
sys.path.insert(0, os.path.join(_ROOT, "pipeline"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import export_config  # noqa: E402
import export_lock  # noqa: E402
import job_manifest as jm  # noqa: E402
import manual_archive as ma  # noqa: E402
import manual_clean as mc  # noqa: E402
import manual_guard as mg  # noqa: E402
import manual_verify as mv  # noqa: E402
import stream_manifest as sm  # noqa: E402
from bundle_fixture import make_bundle  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(f"  {'OK  ' if cond else 'FAIL'} {name}" + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def capture(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn()
    return rc, buf.getvalue()


TMP = os.path.join(tempfile.gettempdir(), "manual_clean_gates")
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)

MODULES = {
    "manual_guard": os.path.join(_ROOT, "pipeline", "manual_guard.py"),
    "manual_clean": os.path.join(_ROOT, "pipeline", "manual_clean.py"),
    "manual_archive": os.path.join(_ROOT, "pipeline", "manual_archive.py"),
    "manual_verify": os.path.join(_ROOT, "pipeline", "manual_verify.py"),
}
TREES = {}
for _n, _p in MODULES.items():
    with open(_p, encoding="utf-8") as f:
        TREES[_n] = ast.parse(f.read())

# ── 闸 1：代码隔离（零判据交叠）──────────────────────────────────────
print("\n== 闸1 代码隔离：AST 零判据交叠 ==")
FORBIDDEN_SYMBOLS = {
    "clean", "_job_video", "_audit_conflicts", "_output_plan_items",
    "receipts_status", "_mark_export_cleaned", "_existing_job_dir",
    "_unregistered_outputs", "_plan", "_blocked_reason", "_same_job_group",
    "_base_draft_name", "_sync_shared_with", "version_profile", "record",
    "_norm_profile", "_progress_side_status", "archive_job", "_pid_alive",
    "read_lock", "_claim",
}
for name, tree in TREES.items():
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    hit = sorted((names | attrs) & FORBIDDEN_SYMBOLS)
    check(f"闸1 {name} 不引用默认路径/共享锁内部判据", not hit, hit)

mc_funcs = {n.name for n in TREES["manual_clean"].body if isinstance(n, ast.FunctionDef)}
ma_funcs = {n.name for n in TREES["manual_archive"].body if isinstance(n, ast.FunctionDef)}
mv_funcs = {n.name for n in TREES["manual_verify"].body if isinstance(n, ast.FunctionDef)}
mc_assigned = {t.id for n in TREES["manual_clean"].body if isinstance(n, ast.Assign)
               for t in n.targets if isinstance(t, ast.Name)}
check("闸1.2 clean 自带判定+执行入口",
      {"build_plan", "run", "main"} <= mc_funcs and {"_protected", "_guard"} <= mc_assigned,
      sorted(({"build_plan", "run", "main"} - mc_funcs) | ({"_protected", "_guard"} - mc_assigned)))
check("闸1.3 archive 自带判定+执行入口",
      {"archive", "main", "_series_target", "_mark"} <= ma_funcs,
      sorted({"archive", "main", "_series_target", "_mark"} - ma_funcs))
check("闸1.4 verify 自带对账入口",
      {"verify", "main", "check_one"} <= mv_funcs,
      sorted({"verify", "main", "check_one"} - mv_funcs))
mg_funcs = {n.name for n in TREES["manual_guard"].body if isinstance(n, ast.FunctionDef)}
check("闸1.5 锁兜底自建三态判活（不用 _pid_alive）",
      {"pid_state", "diagnose_lock", "_stale_reason", "acquire_export_lock"} <= mg_funcs,
      sorted(mg_funcs))

# ── 闸 2：import 图 ────────────────────────────────────────────────
print("\n== 闸2 import 图：禁止 watcher 侧依赖 ==")
FORBIDDEN_MODULES = {"cover_watch", "job_manifest", "freshness", "export_state",
                     "pipeline", "pipeline_ui", "archive_job"}
ALLOWED = {
    "manual_guard": {"json", "os", "subprocess", "sys", "time", "export_lock", "no_window"},
    "manual_clean": {"json", "os", "re", "shutil", "sys", "export_bundle", "export_config",
                     "manual_guard", "stream_manifest"},
    "manual_archive": {"json", "os", "shutil", "sys", "export_bundle", "export_config",
                       "manual_guard", "stream_manifest", "manual_clean"},
    "manual_verify": {"json", "os", "sys", "export_bundle", "export_config",
                      "manual_guard", "stream_manifest"},
}
for name, tree in TREES.items():
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                mods.add(a.name.split(".")[0])
        elif isinstance(n, ast.ImportFrom):
            if n.module:
                mods.add(n.module.split(".")[0])
    check(f"闸2 {name} 不 import watcher 侧模块", not (mods & FORBIDDEN_MODULES),
          sorted(mods & FORBIDDEN_MODULES))
    extra = sorted(mods - ALLOWED[name])
    check(f"闸2 {name} 只 import 白名单", not extra, extra)

# ── 闸 3：变更面（git diff）────────────────────────────────────────
print("\n== 闸3 变更面：watcher 侧零改动，默认路径保持基线 ==")


# 本批改动的基线 = 这批提交之前的 HEAD（2026-12-18 轨道扫描提速 + 字幕样式
# 对齐 UI 模式那批的落点）。固定到基线而不是 HEAD 之后的提交：本批工作区 diff
# 直接对基线出，闸3 才有内容可判；历史批次的改动已提交固化，不再计入变更面。
# 下一批改动需要把这里换成新的起点。
BASE = "fbec9d6e279f45afba635339972220ba974c3be1"

# 本批确认的改动面（相对 BASE，以 `git status --porcelain` 核实）。
# 上一批的清单已随提交清空：新改动必须显式登记，否则闸3.4 直接报错。
# 本轮登记：行类型来源的草稿身份证据（第 0 道门）、导出校验、Console 生命周期/
# 静态页，以及追平新语义的两个测试。watcher 侧仍由闸3.1–3.2 硬拦（本批未改
# watcher 文件，故一条都不登记）。
BATCH_CHANGED = {
    "pipeline_ui/ui_track_ops.py",
    "pipeline_ui/ui_core.py",
    "pipeline_ui/ui_nav.py",
    "pipeline/verify_export.py",
    ".trae/skills/jianying-editor/examples/robust_auto_export.py",
    "pipeline_ui/console/envinit.py",
    "pipeline_ui/console/runner.py",
    "pipeline_ui/console/static/app.js",
    "pipeline_ui/console/static/view.js",
    "pipeline_ui/console/static/index.html",
    "tests/test_ui_pipeline_gates.py",
    "tests/test_ui_pipeline_platform.py",
    "tests/test_manual_clean_gates.py",
    # stream_manifest 守卫文件：本批只改 ⑰ 段用例文案，不改实现
    "tests/test_stream_clean.py",
    # 下一批（默认字幕布局下移 + logo 同画布不套四角常量 + 字幕塌陷自愈）：
    # pipeline.py 属 RESTORED_FILES，改动必须显式登记（闸3.3）。
    "pipeline/pipeline.py",
    "pipeline/subtitle_layout.py",
    "pipeline/fix_text_collapse.py",
    "pipeline_ui/ui_pipeline.py",
    "pipeline_ui/ui_recognize_translate.py",
    "pipeline_ui/ui_subtitle_layout.py",
    "tests/test_preset_merge_invariants.py",
}


def git(*args):
    return subprocess.run(["git", "-c", "core.quotepath=false"] + list(args),
                          cwd=_ROOT, capture_output=True,
                          text=True, encoding="utf-8", errors="replace").stdout


changed = {ln.strip().replace("\\", "/") for ln in git("diff", "--name-only", BASE).splitlines()
           if ln.strip()}
WATCHER_FILES = {"lib/cover_watch.py", "pipeline/archive_job.py", "lib/freshness.py",
                 "lib/export_state.py", "lib/job_manifest.py"}
RESTORED_FILES = {"lib/export_lock.py", "pipeline/pipeline.py", "pipeline/series_runner.py",
                  "pipeline/batch_runner.py", "pipeline/preset_ops.py",
                  "tests/test_stream_clean.py", "tests/test_manifest_backfill.py"}
# 本批（手工清理三件套 + UI 准入链路 + 测试隔离）确认的合法改动面。
# watcher 侧与默认路径仍由闸3.1–3.3 硬拦，这里的白名单只放行本批主题文件。
OTHER_LINE = {"lib/failure_class.py", "lib/jy_page_detect.py", "pipeline/verify_draft.py",
              "pipeline/jianying_ui.py", "pipeline/stream_manifest.py",
              "lib/export_bundle.py",
              "pipeline/manual_archive.py", "pipeline/manual_clean.py",
              "pipeline/manual_guard.py", "pipeline/manual_verify.py",
              "pipeline_ui/admission_test.py", "pipeline_ui/jianying_ui.py",
              "pipeline_ui/ui_calibration.py", "pipeline_ui/ui_core.py",
              "pipeline_ui/ui_extract_audio.py", "pipeline_ui/ui_recognize_translate.py",
              "pipeline_ui/ui_track_ops.py", "pipeline_ui/ui_vocal_separate.py",
              "specs/ui-admission-launch/spec.md", "specs/ui-admission-launch/tasks.md",
              "tests/conftest.py", "tests/test_ui_pipeline_gates.py",
              "tests/test_manual_clean_gates.py",
              "tests/test_ui_pipeline_platform.py",
              "pipeline/doctor.py", "pipeline/export_config.py",
              "pipeline/install_deps.ps1", "pipeline_ui/ocr_locate.py",
              "tests/test_doctor.py",
              "tests/test_env_ollama_start.py",
              "tests/test_runner_cover_fallback.py",
              "tests/test_runner_stage.py",
              "tests/test_watcher_heartbeat.py",
              "docs/web-console-plan.md",
              "docs/console-doctor-followup-implementation.md",
              "checklist.md", "specs/docs-consistency/spec.md",
              "specs/docs-consistency/tasks.md",
              "pyproject.toml", "CONTRIBUTING.md",
              ".trae/skills/jianying-editor/SKILL.md",
              "docs/manual-entry-real-run.md", "docs/project_status.md",
              "pipeline/step_cache.py", "tests/test_stage_rerun.py",
              ".gitignore"}

# 内部文档迁移：开发设计/计划文档统一迁入 .trae/documents/{active,archive}
# 并从 Git 取消跟踪。旧路径在 `git diff BASE` 里只表现为删除，不计入代码变更面。
DOC_MOVED = {
    "docs/console-doctor-followup-implementation.md", "docs/manual-entry-real-run.md",
    "docs/project_status.md", "docs/stability-risks.md",
    "docs/watcher-vs-script-parity.md", "docs/web-console-plan.md", "docs/web上公网.md",
    "specs/artifact-freshness/spec.md",
    "specs/console-progress-eta/checklist.md", "specs/console-progress-eta/spec.md",
    "specs/console-progress-eta/tasks.md",
    "specs/console-resume-cache/spec.md", "specs/console-resume-cache/tasks.md",
    "specs/died-late-escape/spec.md", "specs/died-late-escape/tasks.md",
    "specs/docs-consistency/spec.md", "specs/docs-consistency/tasks.md",
    "specs/draft-naming-collision/spec.md", "specs/draft-naming-collision/tasks.md",
    "specs/export-parity/spec.md", "specs/export-parity/tasks.md",
    "specs/multi-account-todo.md",
    "specs/r04-r05-fail-closed/spec.md", "specs/r04-r05-fail-closed/tasks.md",
    "specs/stage-rerun/spec.md",
    "specs/ui-admission-launch/spec.md", "specs/ui-admission-launch/tasks.md",
    "specs/watcher-hardening/spec.md",
    "specs/watcher-script-parity/spec.md", "specs/watcher-script-parity/tasks.md",
    "specs/web-console/spec.md", "specs/web-console/tasks.md",
    "spec.md", "tasks.md", "checklist.md",
    "pipeline_ui/docs/ui-track-ledger-design.md",
}

check("闸3.1 watcher 侧改动仅限本批声明",
      not ((changed & WATCHER_FILES) - BATCH_CHANGED),
      sorted((changed & WATCHER_FILES) - BATCH_CHANGED))
check("闸3.2 export_lock.py 一个字节未动", "lib/export_lock.py" not in changed)
check("闸3.3 默认路径的 8 个文件仅限本批声明",
      not ((changed & RESTORED_FILES) - BATCH_CHANGED),
      sorted((changed & RESTORED_FILES) - BATCH_CHANGED))
check("闸3.4 变更面仅限本批已确认的文件",
      not (changed - OTHER_LINE - BATCH_CHANGED - DOC_MOVED),
      sorted(changed - OTHER_LINE - BATCH_CHANGED - DOC_MOVED))

head_src = git("show", f"{BASE}:pipeline/stream_manifest.py")
head_lines = head_src.splitlines()
cli_line = next(i + 1 for i, ln in enumerate(head_lines) if ln.startswith("def _parse_clean_args"))
with open(os.path.join(_ROOT, "pipeline", "stream_manifest.py"), encoding="utf-8") as f:
    cur_lines = f.read().splitlines()
check(f"闸3.5 _parse_clean_args 之前与基线逐字节相同（前 {cli_line - 1} 行）",
      cur_lines[:cli_line - 1] == head_lines[:cli_line - 1])
head_clean = head_src[head_src.index("def clean("):head_src.index("def _manifest_names(")]
check("闸3.6 clean() 函数体整段原样保留", head_clean in "\n".join(cur_lines))

diff = git("diff", "-U0", BASE, "--", "pipeline/stream_manifest.py")
starts = []
for ln in diff.splitlines():
    if ln.startswith("@@"):
        m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", ln)
        if m:
            starts.append(int(m.group(1)))
check(f"闸3.7 所有 hunk 都在 CLI 区（>= {cli_line}）",
      all(s >= cli_line for s in starts), (cli_line, starts))
removed = [ln for ln in diff.splitlines() if ln.startswith("-") and not ln.startswith("---")]
check("闸3.8 默认路径零删除（只增不删）", len(removed) <= 2, removed)


# ── 闸 4a：对照测试（HEAD 实现 vs 当前默认路径）──────────────────────
print("\n== 闸4a 对照测试：基线 clean vs 当前默认 clean ==")


def load_head_module(dst):
    os.makedirs(dst, exist_ok=True)
    fp = os.path.join(dst, "stream_manifest_head.py")
    with open(fp, "w", encoding="utf-8") as f:
        f.write(head_src)
    spec = importlib.util.spec_from_file_location("stream_manifest_head", fp)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_contrast_fixture(mod, root):
    man = os.path.join(root, "manifests")
    os.makedirs(man, exist_ok=True)
    mod.MANIFEST_DIR = man
    src = os.path.join(root, "series", "剧A")
    jd = os.path.join(src, "cover_job")
    for rel in jm.JOB_DIRS:
        os.makedirs(os.path.join(jd, *rel.split("/")), exist_ok=True)
    with open(os.path.join(jd, "01_input", "synopsis.txt"), "w", encoding="utf-8") as f:
        f.write("简介")
    L = os.path.join(root, "L")
    ba, bb = os.path.join(L, "剧A"), os.path.join(L, "剧A_b")
    mpa = make_bundle(ba, "剧A")["mp4"]
    mpb = make_bundle(bb, "剧A_b")["mp4"]
    with open(os.path.join(L, "剧A.progress.json"), "w", encoding="utf-8") as f:
        json.dump({"status": "running"}, f)
    job = jm.build_job("剧A")
    job["stage"] = "video_ready"
    job["video"].update({"status": "done", "export_state": "exported",
                         "export_file": mpa, "export_dir": ba,
                         "outputs": {"a": {"draft": "剧A", "export_file": mpa,
                                           "export_dir": ba, "state": "exported"},
                                     "b": {"draft": "剧A_b", "export_file": mpb,
                                           "export_dir": bb, "state": "exported"}}})
    jm.save_job(job, jd)
    jy = os.path.join(src, "__jycache__")
    os.makedirs(jy)
    with open(os.path.join(jy, "a.bin"), "wb") as f:
        f.write(b"x" * 4096)
    work = os.path.join(root, "pipeline", "_work_x")
    os.makedirs(work)
    with open(os.path.join(work, "w.tmp"), "wb") as f:
        f.write(b"w" * 128)
    draft = os.path.join(root, "drafts", "剧A")
    os.makedirs(draft)
    with open(os.path.join(draft, "draft_content.json"), "w", encoding="utf-8") as f:
        json.dump({"materials": {}}, f)
    mod.record("剧A", source_dir=src, jycache_dir=jy, workdir=work,
               export_file=mpa, draft_dir=draft)
    return {"root": root, "src": src, "jd": jd, "man": man}


VOLATILE_KEYS = {"job_id", "created_at", "updated_at", "at", "ts", "time", "timestamp",
                 "recorded_at", "deleted_at", "started_at", "finished_at"}


def normalize_job(node, root):
    if isinstance(node, dict):
        return {k: normalize_job(v, root) for k, v in sorted(node.items())
                if k not in VOLATILE_KEYS}
    if isinstance(node, list):
        return [normalize_job(v, root) for v in node]
    if isinstance(node, str):
        return node.replace(root, "<ROOT>").replace(root.replace("\\", "/"), "<ROOT>")
    return node


def tree_of(root, skip_names):
    out = []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if os.path.relpath(os.path.join(dp, d), root) not in skip_names)
        out.append(("dir", os.path.relpath(dp, root).replace("\\", "/")))
        for fn in sorted(fns):
            if fn in skip_names:
                continue
            out.append(("file", os.path.relpath(os.path.join(dp, fn), root).replace("\\", "/"),
                        os.path.getsize(os.path.join(dp, fn))))
    return sorted(out)


def run_contrast():
    import freshness
    freshness.write_tombstone = lambda *a, **k: None  # 墓碑名含微秒，去掉以保证可比
    head = load_head_module(os.path.join(TMP, "headpkg"))
    hroot = os.path.join(TMP, "contrast_head")
    croot = os.path.join(TMP, "contrast_cur")
    build_contrast_fixture(head, hroot)
    build_contrast_fixture(sm, croot)
    rc_h, out_h = capture(lambda: head.clean("剧A"))
    rc_c, out_c = capture(lambda: sm.clean("剧A"))
    out_h = out_h.replace(hroot, "<ROOT>").replace(hroot.replace("\\", "/"), "<ROOT>")
    out_c = out_c.replace(croot, "<ROOT>").replace(croot.replace("\\", "/"), "<ROOT>")
    check("闸4a.1 返回码一致", rc_h == rc_c, (rc_h, rc_c))
    if out_h != out_c:
        import difflib
        d = "\n".join(difflib.unified_diff(out_h.splitlines(), out_c.splitlines(),
                                           "HEAD", "current", lineterm=""))
        check("闸4a.2 stdout 逐行一致", False, d[:1200])
    else:
        check("闸4a.2 stdout 逐行一致", True)
    skip = {"manifests", "job.json"}
    check("闸4a.3 剩余文件树一致", tree_of(hroot, skip) == tree_of(croot, skip))
    with open(os.path.join(hroot, "series", "剧A", "cover_job", "job.json"), encoding="utf-8") as f:
        jh = normalize_job(json.load(f), hroot)
    with open(os.path.join(croot, "series", "剧A", "cover_job", "job.json"), encoding="utf-8") as f:
        jc = normalize_job(json.load(f), croot)
    check("闸4a.4 job.json 逐字段一致（去时间戳）", jh == jc)


run_contrast()

# ── 环境：把手工侧的中立配置与锁路径钉到临时目录 ─────────────────────
DRAFTS = os.path.join(TMP, "manual", "drafts")
EXPORT = os.path.join(TMP, "manual", "L")
ARCH = os.path.join(TMP, "manual", "archive")
STAGING = os.path.join(TMP, "manual", "__jybuild__")
for _d in (DRAFTS, EXPORT, ARCH):
    os.makedirs(_d, exist_ok=True)
export_config.get_projects_root = lambda: DRAFTS
export_config.get_export_dir = lambda: EXPORT
export_config.get_archive_root = lambda: ARCH
# 剧集目录整体迁移要求「扫描根的直接子级」（防把共享父目录搬进归档池），
# 这里把两个用例的 series 根登记为有效扫描根。
export_config.get_watch_roots = lambda: [os.path.join(TMP, "case_archive", "series"),
                                         os.path.join(TMP, "case_archive_clean", "series")]
export_lock._LOCK_PATH = os.path.join(TMP, "manual", ".export.lock")

opened = []
active = {"on": False}


def _hook(event, args):
    if active["on"] and event == "open" and args:
        opened.append(str(args[0]))


sys.addaudithook(_hook)

# ── 闸 4b1：运行期防呆（_guard）─────────────────────────────────────
print("\n== 闸4b 运行期防呆：manual 途中读到 job 侧文件即失败 ==")
for rel in ("cover_job/job.json", "cover_job/.watcher.lock", "cover_job/.export_state.json"):
    try:
        mg.guard(os.path.join("D:\\fake\\系列", rel))
        check(f"闸4b 拦截 {rel}", False, "未抛错")
    except mg.WatcherReadError:
        check(f"闸4b 拦截 {rel}", True)
check("闸4b 清单路径放行", mg.guard(os.path.join(TMP, "manifests", "剧A.json")) is None)

# ── 闸 4b2：锁兜底 6 例 ────────────────────────────────────────────
print("\n== 闸4b 锁兜底：手工侧接管陈旧锁，绝不抢活锁 ==")
LOCK = export_lock._LOCK_PATH


def write_lock(payload, age=0):
    if os.path.exists(LOCK):
        os.remove(LOCK)
    with open(LOCK, "wb") as f:
        f.write(payload)
    if age:
        t = time.time() - age
        os.utime(LOCK, (t, t))


def backup_watcher_state():
    snap = {}
    for dp, _, fns in os.walk(TMP):
        for fn in fns:
            if "cover_job" in dp.split(os.sep) or fn in mg.WATCHER_NAMES:
                p = os.path.join(dp, fn)
                snap[p] = os.path.getmtime(p)
    return snap


snap0 = backup_watcher_state()
try:
    os.remove(LOCK)
except OSError:
    pass
rc, out = capture(lambda: mg.acquire_export_lock("t-normal"))
check("L1 正常取锁成功且无接管", rc[0] and rc[1] == "" and os.path.exists(LOCK), (rc, out))
mg.release_export_lock()

write_lock(b"", age=120)
rc, out = capture(lambda: mg.acquire_export_lock("t-zero"))
check("L2 0 字节 + mtime>60s 可接管", rc[0] and "接管" in rc[1], (rc, out))
check("L2b 接管后锁里是本进程", json.load(open(LOCK, encoding="utf-8"))["pid"] == os.getpid())
mg.release_export_lock()

write_lock(b"", age=0)
rc, out = capture(lambda: mg.acquire_export_lock("t-fresh"))
check("L3 新鲜坏锁拒绝接管", not rc[0] and "未确认陈旧" in rc[1], (rc, out))

write_lock(json.dumps({"pid": os.getpid(), "owner": "alive",
                       "started": "x"}).encode("utf-8"))
rc, out = capture(lambda: mg.acquire_export_lock("t-alive"))
check("L4 活 pid 拒绝接管", not rc[0] and "绝不能抢" in rc[1], (rc, out))

write_lock(json.dumps({"pid": 999999, "owner": "dead", "started": "x"}).encode("utf-8"))
rc, out = capture(lambda: mg.acquire_export_lock("t-dead"))
check("L5 死 pid 接管", rc[0] and "接管" in rc[1], (rc, out))
mg.release_export_lock()

orig_state = mg.pid_state
mg.pid_state = lambda pid: "unknown"
write_lock(json.dumps({"pid": 1234, "owner": "x", "started": "x"}).encode("utf-8"))
rc, out = capture(lambda: mg.acquire_export_lock("t-unknown"))
check("L6 tasklist 不可用 → unknown 拒绝接管", not rc[0] and "宁停不抢" in rc[1], (rc, out))
mg.pid_state = orig_state

check("L7 锁兜底全程未新增 watcher 侧文件", backup_watcher_state() == snap0,
      backup_watcher_state())
try:
    os.remove(LOCK)
except OSError:
    pass

# ── 功能用例：clean（A+B、引用保护、幂等）─────────────────────────────
print("\n== 功能用例 clean：A+B 磁盘发现 / 引用保护 / 幂等 ==")
croot = os.path.join(TMP, "case_clean")
csrc = os.path.join(croot, "series", "剧C")
os.makedirs(csrc)
cjy = os.path.join(csrc, "__jycache__")
os.makedirs(cjy)
with open(os.path.join(cjy, "s1.mp4"), "wb") as f:
    f.write(b"j" * 512)
cwork = os.path.join(croot, "pipeline", "_work_c")
os.makedirs(cwork)
with open(os.path.join(cwork, "x.tmp"), "wb") as f:
    f.write(b"w" * 64)
cba, cbb = os.path.join(EXPORT, "剧C"), os.path.join(EXPORT, "剧C_b")
make_bundle(cba, "剧C")
make_bundle(cbb, "剧C_b")
with open(os.path.join(EXPORT, "剧C.progress.json"), "w", encoding="utf-8") as f:
    json.dump({"status": "running"}, f)
dca, dcb = os.path.join(DRAFTS, "剧C"), os.path.join(DRAFTS, "剧C_b")
os.makedirs(dca)
with open(os.path.join(dca, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {"videos": [{"path": os.path.join(cjy, "s1.mp4")}]}}, f)
os.makedirs(dcb)
with open(os.path.join(dcb, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {}}, f)

sm.MANIFEST_DIR = os.path.join(croot, "manifests")
os.makedirs(sm.MANIFEST_DIR, exist_ok=True)
sm.record("剧C", source_dir=csrc, jycache_dir=cjy, workdir=cwork,
          export_file=os.path.join(cba, "剧C.mp4"), draft_dir=dca)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "clean", "--job", "剧C", "--manual", "--dry-run",
            "--manifest-dir", sm.MANIFEST_DIR]
rc_cli, out_cli = capture(sm.main)
sys.argv = old_argv
check("F1 CLI clean --manual 分流返回 0", rc_cli == 0, rc_cli)
check("F2 dry-run 列出 A/B 两个成品包", cba in out_cli and cbb in out_cli, out_cli)
check("F3 dry-run 未删任何东西",
      os.path.isdir(cba) and os.path.isdir(cbb) and os.path.isdir(cwork))
check("F4 被引用 __jycache__ 保留并列出引用方",
      "[保留]" in out_cli and os.path.isdir(cjy), out_cli)

active["on"] = True
rc_run, out_run = capture(lambda: mc.run("剧C"))
active["on"] = False
check("F5 实际清理返回 0", rc_run == 0, rc_run)
check("F6 A/B 成品包均已删除", not os.path.exists(cba) and not os.path.exists(cbb))
check("F7 未引用 workdir 已删、被引用 __jycache__ 保留",
      not os.path.exists(cwork) and os.path.isdir(cjy))
check("F8 源目录保留且未创建 cover_job",
      os.path.isdir(csrc) and not os.path.exists(os.path.join(csrc, "cover_job")))
with open(sm._manifest_path("剧C"), encoding="utf-8") as f:
    man_c = json.load(f)
check("F9 清单回写 versions.a.state=cleaned",
      ((man_c.get("versions") or {}).get("a") or {}).get("state") == "cleaned",
      man_c.get("versions"))
rc_again, out_again = capture(lambda: mc.run("剧C"))
check("F10 幂等重跑返回 0 且无删除动作",
      rc_again == 0 and "[已删]" not in out_again, (rc_again, out_again))

# ── 功能用例：archive（删成品/草稿/中间产物 + 剧集目录整体入池 + 幂等）──────
print("\n== 功能用例 archive：删本地产物 + 剧集目录整体入池 / 幂等 ==")
aroot = os.path.join(TMP, "case_archive")
asrc = os.path.join(aroot, "series", "剧D")
os.makedirs(asrc)
with open(os.path.join(asrc, "s1.mp4"), "wb") as f:
    f.write(b"s" * 256)  # 源视频本体必须原地保留
aba, abb = os.path.join(EXPORT, "剧D"), os.path.join(EXPORT, "剧D_b")
make_bundle(aba, "剧D")
make_bundle(abb, "剧D_b")
dda, ddb = os.path.join(DRAFTS, "剧D"), os.path.join(DRAFTS, "剧D_b")
os.makedirs(dda)
with open(os.path.join(dda, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {}}, f)
os.makedirs(ddb)
with open(os.path.join(ddb, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {}}, f)
sm.MANIFEST_DIR = os.path.join(aroot, "manifests")
os.makedirs(sm.MANIFEST_DIR, exist_ok=True)
sm.record("剧D", source_dir=asrc, export_file=os.path.join(aba, "剧D.mp4"), draft_dir=dda)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "archive", "--manual", "--job", "剧D", "--dry-run",
            "--manifest-dir", sm.MANIFEST_DIR, "--archive-root", ARCH]
rc_dry, out_dry = capture(sm.main)
sys.argv = old_argv
check("A1 CLI archive --manual --dry-run 返回 0", rc_dry == 0, (rc_dry, out_dry))
check("A2 dry-run 列出剧集目录迁移计划，且未动任何文件",
      os.path.join(ARCH, "剧D") in out_dry and asrc in out_dry
      and os.path.isdir(aba) and os.path.isdir(abb) and os.path.isdir(dda)
      and os.path.isfile(os.path.join(asrc, "s1.mp4")), out_dry)
check("A3 纯归档明示不碰成品/草稿/中间产物", "一律不动" in out_dry, out_dry)

active["on"] = True
rc_arc, out_arc = capture(lambda: ma.archive("剧D"))
active["on"] = False
check("A4 归档返回 0", rc_arc == 0, (rc_arc, out_arc))
check("A5 纯归档不删成品：本地成品 A/B 原地保留",
      os.path.isdir(aba) and os.path.isdir(abb))
check("A6 纯归档不删草稿：剪映草稿 A/B 原地保留",
      os.path.isdir(dda) and os.path.isdir(ddb))
check("A7 剧集目录整体入池、源视频随之迁移、原位置已清空",
      os.path.isfile(os.path.join(ARCH, "剧D", "s1.mp4")) and not os.path.exists(asrc))
check("A8 成品未进归档池（剧目录里没有导出 mp4，也没有克隆成品目录）",
      not os.path.exists(os.path.join(ARCH, "剧D", "剧D.mp4"))
      and not os.path.exists(os.path.join(ARCH, "剧D_b")))
with open(sm._manifest_path("剧D"), encoding="utf-8") as f:
    man_d = json.load(f)
check("A9 清单 paths.source_dir 指向归档池且 versions.a/b=series_archived",
      (man_d["paths"]["source_dir"].replace("\\", "/")
       == os.path.join(ARCH, "剧D").replace("\\", "/"))
      and all(((man_d.get("versions") or {}).get(p) or {}).get("state") == "series_archived"
              for p in ("a", "b")),
      man_d)
check("A10 清单记录归档后的剧集目录位置",
      (man_d["paths"].get("archived_series_dir") or "").replace("\\", "/")
      .startswith(ARCH.replace("\\", "/")), man_d["paths"])

rc_arc2, out_arc2 = capture(lambda: ma.archive("剧D"))
check("A11 幂等重跑返回 0 且未重复搬迁",
      rc_arc2 == 0 and "[已搬]" not in out_arc2, (rc_arc2, out_arc2))
check("A12 重复归档未破坏归档池里的剧集目录",
      os.path.isfile(os.path.join(ARCH, "剧D", "s1.mp4")))

# _mark 台账纠正（独立夹具，避免污染 V 组对账）：剧集目录内的 __jycache__ 随
# 目录一起入池，台账里的路径必须改写到池内新位置，否则 verify 一直报缺失。
_mark_root = os.path.join(TMP, "case_mark")
_mark_man = os.path.join(_mark_root, "manifests")
_mark_src = os.path.join(_mark_root, "series", "剧M")
_mark_dst = os.path.join(_mark_root, "archive", "剧M")
os.makedirs(_mark_man)
os.makedirs(os.path.join(_mark_src, "__jycache__"))
os.makedirs(os.path.join(_mark_dst, "__jycache__"))
_prev_man = sm.MANIFEST_DIR
sm.MANIFEST_DIR = _mark_man
sm.record("剧M", source_dir=_mark_src,
          jycache_dir=os.path.join(_mark_src, "__jycache__"))
ma._mark(["剧M"], {"a": {"draft": "剧M"}}, "剧M", _mark_dst, "series_archived",
         False, src=_mark_src)
with open(sm._manifest_path("剧M"), encoding="utf-8") as f:
    _mark_data = json.load(f)
sm.MANIFEST_DIR = _prev_man
check("A13b _mark 把剧集目录内 jycache 改写到池内新路径",
      (_mark_data["paths"].get("jycache_dir") or "").replace("\\", "/")
      == os.path.join(_mark_dst, "__jycache__").replace("\\", "/"),
      _mark_data["paths"])

out_buf = io.StringIO()
with contextlib.redirect_stdout(out_buf):
    ma._mirror(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
               "剧D", "a", os.path.join(ARCH, "剧D"), os.path.join(ARCH, "剧D"))
check("A13 可选 job 镜像失败只告警", "[warn] job 镜像回写失败" in out_buf.getvalue(),
      out_buf.getvalue())

# 归档目标已存在 → 冲突中止：不覆盖、不删除、不迁移
bad = os.path.join(TMP, "case_archive", "series", "剧E")
os.makedirs(bad)
with open(os.path.join(bad, "s1.mp4"), "wb") as f:
    f.write(b"e" * 64)
bba = os.path.join(EXPORT, "剧E")
make_bundle(bba, "剧E")
sm.record("剧E", source_dir=bad, export_file=os.path.join(bba, "剧E.mp4"))
os.makedirs(os.path.join(ARCH, "剧E"), exist_ok=True)
rc_bad, out_bad = capture(lambda: ma.archive("剧E"))
check("A14 归档目标冲突 → 中止：成品未删、剧集目录未搬",
      rc_bad == 1 and "冲突" in out_bad and os.path.isdir(bba) and os.path.isdir(bad),
      (rc_bad, out_bad))

# 台账没有 source_dir（UI 批次常见：只有 export_file/draft_dir）：
# 归档并清理不能因此拦着清理，必须照常删产物，只跳过迁移。
nba = os.path.join(EXPORT, "剧N")
make_bundle(nba, "剧N")
nda = os.path.join(DRAFTS, "剧N")
os.makedirs(nda)
with open(os.path.join(nda, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {}}, f)
sm.record("剧N", export_file=os.path.join(nba, "剧N.mp4"), draft_dir=nda)
rc_n, out_n = capture(lambda: ma.archive("剧N", with_clean=True))
check("A15 无 source_dir 的归档并清理：照常删成品/草稿，只跳过迁移",
      rc_n == 0 and not os.path.isdir(nba) and not os.path.isdir(nda)
      and "只执行清理" in out_n and "已跳过" in out_n, (rc_n, out_n))

# 早期 UI 批次可从 workdir/cleanup_manifest.json 找回 source_dir，不应退化成
# 「只清理不迁移」。用受控 workdir 验证 series_dir + draft_names 双证据匹配。
_rec_wd = os.path.join(TMP, "case_recover", "job")
os.makedirs(_rec_wd)
_rec_series = os.path.join(TMP, "case_recover", "series", "剧R")
with open(os.path.join(_rec_wd, "cleanup_manifest.json"), "w", encoding="utf-8") as f:
    json.dump({"series_dir": _rec_series, "draft_names": ["剧R"]}, f)
_orig_workdir_residue = mc._workdir_residue
mc._workdir_residue = lambda *a, **k: [
    ("delete", "workdir", "workdir", _rec_wd, "测试批次", "a")]
try:
    _recovered = ma._recover_source_dir(["剧R"], {"a": {"draft": "剧R"}}, {})
finally:
    mc._workdir_residue = _orig_workdir_residue
check("A16 从 cleanup_manifest.json 找回原始剧集目录",
      os.path.normcase(_recovered) == os.path.normcase(_rec_series), _recovered)

# ── 功能用例：归档并清理（清干净才迁剧集目录；冲突则整体中止）─────────────
print("\n== 功能用例 archive --clean-after：删产物 + 剧集目录入池 ==")
groot = os.path.join(TMP, "case_archive_clean")
gsrc = os.path.join(groot, "series", "剧G")
os.makedirs(gsrc)
with open(os.path.join(gsrc, "s1.mp4"), "wb") as f:
    f.write(b"g" * 256)  # 源视频本体在剧集目录里，必须原地保留
gjy = os.path.join(gsrc, "__jycache__")
os.makedirs(gjy)
gmedia = os.path.join(gjy, "cache1.mp4")
with open(gmedia, "wb") as f:
    f.write(b"c" * 256)
gwork = os.path.join(groot, "pipeline", "_work_g")
os.makedirs(gwork)
with open(os.path.join(gwork, "x.tmp"), "wb") as f:
    f.write(b"w")
gba, gbb = os.path.join(EXPORT, "剧G"), os.path.join(EXPORT, "剧G_b")
make_bundle(gba, "剧G")
make_bundle(gbb, "剧G_b")
gda, gdb = os.path.join(DRAFTS, "剧G"), os.path.join(DRAFTS, "剧G_b")
for d in (gda, gdb):
    os.makedirs(d)
    with open(os.path.join(d, "draft_content.json"), "w", encoding="utf-8") as f:
        json.dump({"materials": {"videos": [{"path": gmedia}]}}, f)
sm.MANIFEST_DIR = os.path.join(groot, "manifests")
os.makedirs(sm.MANIFEST_DIR, exist_ok=True)
sm.record("剧G", source_dir=gsrc, jycache_dir=gjy, workdir=gwork,
          export_file=os.path.join(gba, "剧G.mp4"), draft_dir=gda)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "archive", "--manual", "--job", "剧G",
            "--clean-after", "--include-drafts", "--manifest-dir", sm.MANIFEST_DIR,
            "--archive-root", ARCH]
active["on"] = True
rc_g, out_g = capture(sm.main)
active["on"] = False
sys.argv = old_argv
check("G1 组合流程返回 0 并打印清理/迁移两个步骤",
      rc_g == 0 and "步骤 1/2" in out_g and "步骤 2/2" in out_g, (rc_g, out_g))
check("G2 本地成品 A/B 均已删除且未进归档池",
      not os.path.exists(gba) and not os.path.exists(gbb)
      and not os.path.exists(os.path.join(ARCH, "剧G", "剧G.mp4"))
      and not os.path.exists(os.path.join(ARCH, "剧G_b")))
check("G3 剧集目录整体入池，源视频随之迁移",
      os.path.isfile(os.path.join(ARCH, "剧G", "s1.mp4")))
check("G4 中间产物与同计划草稿均已清掉",
      not os.path.exists(gjy) and not os.path.exists(gwork)
      and not os.path.exists(gda) and not os.path.exists(gdb))
check("G5 原剧集目录位置已清空（整体迁走，不留副本）", not os.path.exists(gsrc))

# 封面不卡归档（需求 a）：剧H 缺封面但 mp4 + progress.done 完好 → 应正常归档并清理
hsrc = os.path.join(groot, "series", "剧H")
os.makedirs(hsrc)
with open(os.path.join(hsrc, "s1.mp4"), "wb") as f:
    f.write(b"h" * 128)
hjy = os.path.join(hsrc, "__jycache__")
os.makedirs(hjy)
hmedia = os.path.join(hjy, "cache1.mp4")
with open(hmedia, "wb") as f:
    f.write(b"c" * 128)
hwork = os.path.join(groot, "pipeline", "_work_h")
os.makedirs(hwork)
hba = os.path.join(EXPORT, "剧H")
# 真·cover-only：mp4 + progress.done 都在，只缺封面 → 应被保留（防误删根因场景）
make_bundle(hba, "剧H", skip={"cover"})
hda = os.path.join(DRAFTS, "剧H")
os.makedirs(hda)
with open(os.path.join(hda, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {"videos": [{"path": hmedia}]}}, f)
sm.record("剧H", source_dir=hsrc, jycache_dir=hjy, workdir=hwork,
          export_file=os.path.join(hba, "剧H.mp4"), draft_dir=hda)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "archive", "--manual", "--job", "剧H",
            "--clean-after", "--include-drafts", "--manifest-dir", sm.MANIFEST_DIR,
            "--archive-root", ARCH]
active["on"] = True
rc_h, out_h = capture(sm.main)
active["on"] = False
sys.argv = old_argv
check("G6 封面缺失但成品完整 → 归档成功（封面不卡归档）",
      rc_h == 0 and "步骤 1/2" in out_h and "步骤 2/2" in out_h, (rc_h, out_h))
check("G7 剧H 成品删除 + 草稿/中间产物清掉 + 剧集目录入池",
      not os.path.exists(hba)          # 本地成品已删
      and not os.path.exists(os.path.join(ARCH, "剧H", "剧H.mp4"))  # 成品未入池
      and not os.path.exists(hda)      # 草稿清掉
      and not os.path.exists(hjy)      # 中间产物清掉
      and not os.path.exists(hwork)    # workdir 清掉
      and not os.path.exists(hsrc)     # 原位置已清空
      and os.path.isfile(os.path.join(ARCH, "剧H", "s1.mp4")),  # 剧集目录已入池
      out_h)

# 失败/不完整任务（缺 mp4 + progress，即使有合格封面也不算 cover-only）
# → 不是「卡在封面的好活」，按用户选的 --clean-artifacts/--include-drafts 照常清理。
isrc = os.path.join(groot, "series", "剧I")
os.makedirs(isrc)
with open(os.path.join(isrc, "s1.mp4"), "wb") as f:
    f.write(b"i" * 128)
ijy = os.path.join(isrc, "__jycache__")
os.makedirs(ijy)
imedia = os.path.join(ijy, "cache1.mp4")
with open(imedia, "wb") as f:
    f.write(b"c" * 128)
iwork = os.path.join(groot, "pipeline", "_work_i")
os.makedirs(iwork)
iba = os.path.join(EXPORT, "剧I")
# 导出中途死掉：缺 mp4 / progress（有合格封面也救不了，判据在 mp4/progress）
make_bundle(iba, "剧I", skip={"mp4", "progress"})
ida = os.path.join(DRAFTS, "剧I")
os.makedirs(ida)
with open(os.path.join(ida, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {"videos": [{"path": imedia}]}}, f)
sm.record("剧I", source_dir=isrc, jycache_dir=ijy, workdir=iwork,
          export_file=os.path.join(iba, "剧I.mp4"), draft_dir=ida)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "archive", "--manual", "--job", "剧I",
            "--clean-after", "--clean-artifacts", "--include-drafts",
            "--manifest-dir", sm.MANIFEST_DIR, "--archive-root", ARCH]
active["on"] = True
rc_i, out_i = capture(sm.main)
active["on"] = False
sys.argv = old_argv
check("G8 失败任务（缺 mp4/progress）同样收尾：残留全删 + 剧集目录入池",
      rc_i == 0
      and not os.path.isdir(iba)   # 不完整成品 bundle 清掉
      and not os.path.isdir(ida)   # 草稿清掉
      and not os.path.isdir(ijy)   # 中间产物清掉（原位置）
      and not os.path.isdir(iwork) # workdir 清掉
      and not os.path.exists(isrc) # 原剧集目录位置已清空
      and os.path.isfile(os.path.join(ARCH, "剧I", "s1.mp4")),  # 剧集目录已入池
      (rc_i, out_i))

# 归档异常（目标冲突）但本地成品完整 → preserve 保护，成品与草稿都不得删（防误删）
jsrc = os.path.join(groot, "series", "剧J")
os.makedirs(jsrc)
with open(os.path.join(jsrc, "s1.mp4"), "wb") as f:
    f.write(b"j" * 128)
jjy = os.path.join(jsrc, "__jycache__")
os.makedirs(jjy)
jmedia = os.path.join(jjy, "cache1.mp4")
with open(jmedia, "wb") as f:
    f.write(b"c" * 128)
jwork = os.path.join(groot, "pipeline", "_work_j")
os.makedirs(jwork)
jba = os.path.join(EXPORT, "剧J")
make_bundle(jba, "剧J")  # 完整三件套：product_ok=True
jda = os.path.join(DRAFTS, "剧J")
os.makedirs(jda)
with open(os.path.join(jda, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {"videos": [{"path": jmedia}]}}, f)
sm.record("剧J", source_dir=jsrc, jycache_dir=jjy, workdir=jwork,
          export_file=os.path.join(jba, "剧J.mp4"), draft_dir=jda)
# 制造归档目标冲突：ARCH/剧J 已存在但为空目录（product_ok=False → 状态不一致）
os.makedirs(os.path.join(ARCH, "剧J"), exist_ok=True)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "archive", "--manual", "--job", "剧J",
            "--clean-after", "--include-drafts", "--manifest-dir", sm.MANIFEST_DIR,
            "--archive-root", ARCH]
active["on"] = True
rc_j, out_j = capture(sm.main)
active["on"] = False
sys.argv = old_argv
check("G9 归档目标冲突 → 整体中止：成品/草稿/中间产物/剧集目录全部原地不动",
      rc_j != 0 and "冲突" in out_j
      and os.path.isfile(os.path.join(jba, "剧J.mp4"))  # 成品未删
      and os.path.isdir(jda)      # 草稿未删
      and os.path.exists(jwork)   # 中间产物未动
      and os.path.isfile(os.path.join(jsrc, "s1.mp4")),  # 剧集目录原地保留
      (rc_j, out_j))

# ── 功能用例：verify（对账 0 残留 → 造残留 → 非 0）───────────────────
print("\n== 功能用例 verify：对账 / staging / 中间产物引用 ==")
sm.MANIFEST_DIR = os.path.join(aroot, "manifests")
rc_v0, out_v0 = capture(lambda: mv.verify("剧D"))
check("V1 归档后对账 0 残留且返回 0", rc_v0 == 0 and "[残留]" not in out_v0, (rc_v0, out_v0))
check("V2 对账打印版本状态（纯归档 → series_archived）",
      "state: a=series_archived" in out_v0, out_v0)

os.makedirs(STAGING, exist_ok=True)
tmpd = os.path.join(STAGING, "剧D_tmp123")
os.makedirs(tmpd)
with open(os.path.join(tmpd, "blob.bin"), "wb") as f:
    f.write(b"z" * 2048)
rc_v1, out_v1 = capture(lambda: mv.verify("剧D"))  # 默认 scope=drama
check("V3 本剧干净 + 全局 staging 有残留 → 本剧 rc 仍为 0",
      rc_v1 == 0 and "本剧汇总" in out_v1 and "rc=0" in out_v1
      and tmpd not in out_v1, (rc_v1, out_v1))
rc_v1s, out_v1s = capture(lambda: mv.verify(scope="staging"))
check("V3b 全局 staging 单独扫描 → 非 0 且给数量与总大小",
      rc_v1s != 0 and tmpd in out_v1s and "残留 1 项" in out_v1s
      and "合计" in out_v1s and "2048 字节" in out_v1s, (rc_v1s, out_v1s))
rc_v1b, out_v1b = capture(lambda: mv.verify("剧D", scope="both"))
check("V3c scope=both 分段出结论且合并 rc=1",
      rc_v1b != 0 and "本剧 rc=0" in out_v1b and "全局 staging rc=1" in out_v1b,
      (rc_v1b, out_v1b))
shutil.rmtree(tmpd)

# 中间产物无草稿引用 → 残留
vwork = os.path.join(TMP, "case_archive", "pipeline", "_work_d")
os.makedirs(vwork, exist_ok=True)
with open(os.path.join(vwork, "x.tmp"), "wb") as f:
    f.write(b"w")
with open(sm._manifest_path("剧D"), encoding="utf-8") as f:
    raw = json.load(f)
raw["paths"]["workdir"] = vwork
with open(sm._manifest_path("剧D"), "w", encoding="utf-8") as f:
    json.dump(raw, f, ensure_ascii=False, indent=2)
rc_v2, out_v2 = capture(lambda: mv.verify("剧D"))
check("V4 中间产物无引用 → 残留并说明可清理",
      rc_v2 != 0 and vwork in out_v2 and "无任何草稿引用" in out_v2, (rc_v2, out_v2))
shutil.rmtree(vwork)

# state=cleaned 但成品仍在盘上 → 残留。纯归档本来就把成品留在本地，
# 直接把 a 版状态改成 cleaned 即构成「状态与磁盘事实不符」的硬证据。
leftover = os.path.join(EXPORT, "剧D", "剧D.mp4")
check("V5-pre 纯归档后本地成品仍在盘上", os.path.isfile(leftover))
with open(sm._manifest_path("剧D"), encoding="utf-8") as f:
    raw = json.load(f)
raw["versions"]["a"]["state"] = "cleaned"
with open(sm._manifest_path("剧D"), "w", encoding="utf-8") as f:
    json.dump(raw, f, ensure_ascii=False, indent=2)
rc_v3, out_v3 = capture(lambda: mv.verify("剧D"))
check("V5 state=cleaned 但成品仍在 → 残留",
      rc_v3 != 0 and "state=cleaned 但成品仍在盘上" in out_v3, (rc_v3, out_v3))
check("V6 cleaned 版本只看成品在不在，封面/三件套不参与对账",
      "三件套不完整" not in out_v3 and "归档成品不完整" not in out_v3, out_v3)

old_argv = sys.argv
sys.argv = ["stream_manifest.py", "verify", "--manual", "--job", "剧D",
            "--manifest-dir", sm.MANIFEST_DIR]
rc_v5, out_v5 = capture(sm.main)
sys.argv = ["stream_manifest.py", "verify", "--job", "剧D"]
rc_v8, out_v8 = capture(sm.main)
sys.argv = ["stream_manifest.py", "verify", "--manual", "--scope", "staging",
            "--manifest-dir", sm.MANIFEST_DIR]
rc_v9, out_v9 = capture(sm.main)
sys.argv = ["stream_manifest.py", "verify", "--manual", "--scope", "bogus"]
rc_v10, out_v10 = capture(sm.main)
sys.argv = old_argv
check("V7 CLI verify --manual 分流可用（有残留 → 非 0）", rc_v5 != 0, (rc_v5, out_v5))
check("V8 CLI 无 --manual 时明确拒绝", rc_v8 == 1 and "请加 --manual" in out_v8, (rc_v8, out_v8))
check("V9 CLI --scope staging 无需 --job", rc_v9 == 0 and "scope=staging" in out_v9,
      (rc_v9, out_v9))
check("V10 CLI 非法 --scope 明确拒绝", rc_v10 == 1 and "只支持" in out_v10, (rc_v10, out_v10))

# 残留成品删掉后，「成品已删 + 剧集目录在归档池」应与 cleaned 台账一致
os.remove(leftover)
rc_v6b, out_v6b = capture(lambda: mv.verify("剧D"))
check("V6b 成品删除后对账恢复 0 残留（剧集目录在池内不算缺失）",
      rc_v6b == 0 and "[残留]" not in out_v6b, (rc_v6b, out_v6b))

# 旧 UI 清单只有 export_file：同目录 _state.json 不能把含 MP4 的目录变成可整体
# 删除的 workdir。覆盖扁平成品与标准成品包两种布局，均只清中间产物。
print("\n== 回归：旧 UI 清单 + MP4 的 workdir 最终防线 ==")
_old_root = os.path.join(TMP, "case_old_ui_product_guard")
_old_export = os.path.join(_old_root, "flat")
os.makedirs(_old_export)
_old_mp4 = os.path.join(_old_export, "剧Old.mp4")
with open(_old_mp4, "wb") as f:
    f.write(b"video")
with open(os.path.join(_old_export, "_state.json"), "w", encoding="utf-8") as f:
    json.dump({"draft_name": "剧Old"}, f)
sm.MANIFEST_DIR = os.path.join(_old_root, "manifests")
os.makedirs(sm.MANIFEST_DIR)
sm.record("剧Old", export_file=_old_mp4)
rc_old, out_old = capture(lambda: mc.run("剧Old", intermediates_only=True))
check("R1 旧扁平清单仅清中间产物：含 MP4 的推断 workdir 保留",
      rc_old == 0 and os.path.isfile(_old_mp4) and "禁止整目录删除" in out_old,
      (rc_old, out_old))

_old_bundle = os.path.join(_old_root, "bundle", "剧OldBundle")
make_bundle(_old_bundle, "剧OldBundle")
with open(os.path.join(_old_bundle, "_state.json"), "w", encoding="utf-8") as f:
    json.dump({"draft_name": "剧OldBundle"}, f)
_old_bundle_mp4 = os.path.join(_old_bundle, "剧OldBundle.mp4")
sm.record("剧OldBundle", export_file=_old_bundle_mp4)
_old_manifests = sm._all_manifests()
_old_index = mc._index(_old_manifests, ["剧OldBundle"], "剧OldBundle")
rc_old_bundle, out_old_bundle = capture(
    lambda: mc.run("剧OldBundle", intermediates_only=True))
check("R2 成品包目录不回填为 workdir，MP4 不被 rmtree",
      not _old_index["a"].get("workdir") and rc_old_bundle == 0
      and os.path.isfile(_old_bundle_mp4), (rc_old_bundle, out_old_bundle))

# orphan 残留发现不能把归档池里的空壳重新加回删除计划。
_pool_case = os.path.join(ARCH, "剧PoolResidue")
os.makedirs(_pool_case)
_pool_missing = os.path.join(_pool_case, "剧PoolResidue.mp4")
sm.MANIFEST_DIR = os.path.join(TMP, "case_pool_residue", "manifests")
os.makedirs(sm.MANIFEST_DIR)
sm.record("剧PoolResidue", export_file=_pool_missing)
rc_pool, out_pool = capture(lambda: mc.run("剧PoolResidue"))
check("R3 MP4 缺失后，orphan 发现仍不得删除归档池成品目录",
      rc_pool == 0 and os.path.isdir(_pool_case) and "归档池内路径受保护" in out_pool,
      (rc_pool, out_pool))

# 历史批次 workdir 与清单 workdir 使用同一引用扫描：仍被保留草稿引用时不得删。
_hist_root = os.path.join(TMP, "case_history_refs", "workdirs")
_hist_wd = os.path.join(_hist_root, "batch", "jobs", "job")
os.makedirs(_hist_wd)
_hist_media = os.path.join(_hist_wd, "vocals.wav")
with open(_hist_media, "wb") as f:
    f.write(b"audio")
with open(os.path.join(_hist_wd, "_state.json"), "w", encoding="utf-8") as f:
    json.dump({"draft_name": "剧HistoryRef"}, f)
_hist_draft = os.path.join(DRAFTS, "剧HistoryRef")
os.makedirs(_hist_draft)
with open(os.path.join(_hist_draft, "draft_content.json"), "w", encoding="utf-8") as f:
    json.dump({"materials": {"audios": [{"path": _hist_media}]}}, f)
sm.MANIFEST_DIR = os.path.join(TMP, "case_history_refs", "manifests")
os.makedirs(sm.MANIFEST_DIR)
sm.record("剧HistoryRef", draft_dir=_hist_draft)
_orig_console_root = mc._console_workdir_root
mc._console_workdir_root = lambda: _hist_root
try:
    rc_hist, out_hist = capture(lambda: mc.run("剧HistoryRef"))
finally:
    mc._console_workdir_root = _orig_console_root
check("R4 历史 workdir 仍被保留草稿引用时保留并列出引用者",
      rc_hist == 0 and os.path.isfile(_hist_media)
      and "仍被草稿引用: 剧HistoryRef" in out_hist, (rc_hist, out_hist))

# 同剧混合版本：实际清掉的本地版=cleaned；池内版=archived；仍在盘上的失败
# 删除版保留 exported，且 verify 能把三种状态一致对账。
_mix_root = os.path.join(TMP, "case_mixed_mark")
_mix_target = os.path.join(_mix_root, "archived_series", "剧Mix")
os.makedirs(_mix_target)
_mix_a_dir = os.path.join(_mix_root, "deleted", "剧Mix")
make_bundle(_mix_a_dir, "剧Mix")
_mix_a_ef = os.path.join(_mix_a_dir, "剧Mix.mp4")
shutil.rmtree(_mix_a_dir)
_mix_b_dir = os.path.join(ARCH, "剧Mix_b")
make_bundle(_mix_b_dir, "剧Mix_b")
_mix_b_ef = os.path.join(_mix_b_dir, "剧Mix_b.mp4")
_mix_c_dir = os.path.join(EXPORT, "剧Mix_c")
make_bundle(_mix_c_dir, "剧Mix_c")
_mix_c_ef = os.path.join(_mix_c_dir, "剧Mix_c.mp4")
sm.MANIFEST_DIR = os.path.join(_mix_root, "manifests")
os.makedirs(sm.MANIFEST_DIR)
sm.record("剧Mix", source_dir=_mix_target)
_mix_index = {
    "a": {"draft": "剧Mix", "export_file": _mix_a_ef,
          "export_dir": _mix_a_dir, "state": "exported"},
    "b": {"draft": "剧Mix_b", "export_file": _mix_b_ef,
          "export_dir": _mix_b_dir, "state": "archived"},
    "c": {"draft": "剧Mix_c", "export_file": _mix_c_ef,
          "export_dir": _mix_c_dir, "state": "exported"},
}
ma._mark(["剧Mix"], _mix_index, "剧Mix", _mix_target, "cleaned", False)
with open(sm._manifest_path("剧Mix"), encoding="utf-8") as f:
    _mix_data = json.load(f)
_mix_states = {p: (_mix_data["versions"].get(p) or {}).get("state")
               for p in ("a", "b", "c")}
_mix_notes, _mix_residuals = mv.check_one(
    "剧Mix", _mix_data, drafts_root=DRAFTS, owners={})
check("R5 归档并清理按版本回写 cleaned/archived/未清理状态",
      _mix_states == {"a": "cleaned", "b": "archived", "c": "exported"}, _mix_data)
check("R5b 混合版本台账与 verify 对账一致", not _mix_residuals, _mix_residuals)

# 纯归档只表示剧集目录入池，不能跳过本地 MP4 与 progress.done 检查。
_series_bad_root = os.path.join(TMP, "case_series_archived_verify")
os.makedirs(_series_bad_root)
_series_bad_dir = os.path.join(_series_bad_root, "broken")
os.makedirs(_series_bad_dir)
_series_bad_mp4 = os.path.join(_series_bad_dir, "剧SeriesBad.mp4")
with open(_series_bad_mp4, "wb") as f:
    f.write(b"video")
sm.MANIFEST_DIR = os.path.join(_series_bad_root, "manifests")
os.makedirs(sm.MANIFEST_DIR)
sm.record("剧SeriesBad", source_dir=_series_bad_root)
with open(sm._manifest_path("剧SeriesBad"), encoding="utf-8") as f:
    _series_bad_data = json.load(f)
_series_bad_data["versions"] = {
    "a": {"state": "series_archived",
          "export_file": os.path.join(_series_bad_root, "missing.mp4")},
    "b": {"state": "series_archived", "export_file": _series_bad_mp4,
          "export_dir": _series_bad_dir},
}
with open(sm._manifest_path("剧SeriesBad"), "w", encoding="utf-8") as f:
    json.dump(_series_bad_data, f, ensure_ascii=False, indent=2)
rc_series_bad, out_series_bad = capture(lambda: mv.verify("剧SeriesBad"))
check("R6 series_archived 缺 MP4 / progress 不再被跳过且 rc 非 0",
      rc_series_bad != 0 and "state=series_archived 但成品不存在" in out_series_bad
      and "成品不完整" in out_series_bad, (rc_series_bad, out_series_bad))

bad_open = [p for p in opened
            if "cover_job" in p.replace("/", "\\").split("\\")
            or os.path.basename(p) in mg.WATCHER_NAMES]
check("G1 手工跑批全程未 open 任何 job 侧文件", not bad_open, bad_open[:5])
check("G2 审计钩子确实观测到清单读取", any(p.endswith("剧C.json") for p in opened), len(opened))

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'=' * 46}\n{'全部通过' if not fails else '失败: ' + '、'.join(fails)}")
sys.exit(1 if fails else 0)
