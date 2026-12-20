"""本地 Web Console 后端（stdlib http.server，零第三方依赖）。

启动：
    python pipeline_ui/console/app.py
访问：
    http://127.0.0.1:8765/

只监听 127.0.0.1；不访问外网、不引 CDN。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs

# 服务进程输出统一锁 UTF-8：Windows 下 stdout/stderr 被重定向到文件或管道时会回落到
# 系统 ANSI（GBK），日志里的 emoji 与含 emoji 的 traceback 会抛 UnicodeEncodeError，
# 表现为前端「加载失败：'gbk' codec can't encode character ...」。
# 必须放在项目模块 import 之前，保证 import 阶段的输出同样安全；
# 不依赖启动方式（启动器会另行注入 PYTHONIOENCODING=utf-8 作双保险）。
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None:
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

import doctor
import envinit
import paths
import runner as runner_mod
import status

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUNNER = runner_mod.Runner()
PLANS = {}
_BOOT_TS = round(time.time(), 3)   # 本进程启动时刻，/api/health 用它区分重启前后

_UPLOAD_MAX = 20 * 1024 * 1024
_IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}


def _supervisor_alive():
    """supervisor 是否真的活着（不只是锁文件还在）。

    锁文件只在 supervisor 正常退出时删除；它被强杀时会留下残骸，
    此时写 restart.flag 没人消费，必须提前拒绝，避免「点了没反应」。
    """
    lock = os.path.join(paths.CONSOLE_ROOT, "supervisor.json")
    try:
        with open(lock, encoding="utf-8-sig") as fh:
            pid = int(json.load(fh).get("pid") or 0)
    except (OSError, ValueError, TypeError):
        return False
    if not pid:
        return False
    try:
        import psutil
    except ImportError:
        return True   # 没有 psutil 时退回「锁文件在即认为守护中」
    try:
        cmd = " ".join(psutil.Process(pid).cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False
    return "console_supervisor" in cmd


def _console_busy_reason(verb):
    """停/重启都会打断这些子进程：返回拒绝原因，空串表示没有作业在跑。

    剪辑任务 / 依赖安装 / UI 准入校准都在跑独立子进程，停服务或重启会
    一并打断，一律拒绝并说明。
    """
    run = RUNNER.snapshot().get("run")
    if run and run.get("status") in ("running", "queued"):
        return f"有剪辑任务在跑，{verb}会中断任务；请先停止或等它结束"
    if envinit.is_busy():
        return f"依赖安装正在进行，{verb}会中断安装；请等它结束或先停止安装"
    try:
        import ui_admission
        if ui_admission.collect().get("running"):
            return f"UI 准入校准正在运行，{verb}会中断校准；请等它结束或先停止"
    except Exception:
        pass   # 准入状态读不到时不因此拒绝
    return ""


def _console_restart_blocked():
    """重启前置检查：返回拒绝原因，空串表示可以重启。

    除作业保护外，supervisor 不在时写标记没人消费，也不能假装成功。
    """
    reason = _console_busy_reason("重启")
    if reason:
        return reason
    if not _supervisor_alive():
        return ("当前 Console 不是由 supervisor 守护启动（或守护进程已退出），"
                "无法自动重启；请关闭后重新运行启动器")
    return ""


def _console_stop_blocked():
    """停止前置检查：与重启同源（都会打断子进程），额外要求 supervisor 在，
    否则 stop.flag 无人消费，页面点了也没反应。"""
    reason = _console_busy_reason("停止服务")
    if reason:
        return reason
    if not _supervisor_alive():
        return ("当前 Console 不是由 supervisor 守护启动（或守护进程已退出），"
                "无法在页面内停止；请双击仓库根 停止Console.bat")
    return ""


def _git(*args, timeout=30):
    return subprocess.run(["git", *args], cwd=paths.REPO, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=NO_WINDOW)


def _git_pull_latest():
    """「更新并重启」用：只在安全时快进拉取最新代码。

    仅在 main 分支、工作区干净、远程可达、可快进时执行；任何一步不满足都
    只返回原因，不阻断重启（重启始终照做，只是可能仍是旧代码）。
    """
    def out(detail, updated=False, behind=0, branch=""):
        return {"updated": updated, "behind": behind, "branch": branch, "detail": detail}

    try:
        branch = _git("rev-parse", "--abbrev-ref", "HEAD", timeout=10).stdout.strip()
    except subprocess.TimeoutExpired:
        return out("读取分支超时，未拉取")
    except (OSError, subprocess.SubprocessError) as exc:
        return out(f"未执行 git（{exc}），未拉取")
    if branch != "main":
        return out(f"当前分支 {branch or '未知'}，不是 main，未拉取", branch=branch)
    try:
        dirty = _git("status", "--porcelain", timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return out(f"工作区状态读取失败（{exc}），未拉取", branch=branch)
    if dirty:
        return out(f"工作区有 {len(dirty.splitlines())} 处未提交改动，未拉取", branch=branch)
    try:
        fetch = _git("fetch", "--prune", "origin", "main", timeout=60)
    except subprocess.TimeoutExpired:
        return out("拉取超时（远程 60 秒无响应），未拉取", branch=branch)
    except (OSError, subprocess.SubprocessError) as exc:
        return out(f"无法连接远程（{exc}），未拉取", branch=branch)
    if fetch.returncode != 0:
        lines = (fetch.stderr or fetch.stdout or "").strip().splitlines()
        return out("拉取失败：" + (lines[-1] if lines else f"git fetch exit {fetch.returncode}"),
                   branch=branch)
    try:
        behind = int(_git("rev-list", "--count", "HEAD..origin/main", timeout=20).stdout.strip() or 0)
    except (ValueError, OSError, subprocess.SubprocessError):
        behind = 0
    if behind <= 0:
        return out("已是最新代码", branch=branch)
    try:
        merge = _git("merge", "--ff-only", "origin/main", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return out(f"有 {behind} 个新提交但无法快进（{exc}），未更新", behind=behind, branch=branch)
    if merge.returncode != 0:
        lines = (merge.stderr or merge.stdout or "").strip().splitlines()
        return out(f"有 {behind} 个新提交但本地已分叉，未更新"
                   + ("：" + lines[-1] if lines else ""), behind=behind, branch=branch)
    return out(f"已拉取 {behind} 个新提交", updated=True, behind=behind, branch=branch)


def _schedule_flag(name):
    """先把响应回给前端，再落标记文件：supervisor 每 2 秒轮询一次，
    若先写标记，极端情况下进程会在回包前被杀，前端只看到网络错误。"""
    flag = os.path.join(paths.CONSOLE_ROOT, name)

    def _touch():
        time.sleep(0.4)
        try:
            with open(flag, "w", encoding="utf-8") as fh:
                fh.write("%.0f\n" % time.time())
        except OSError:
            pass

    threading.Thread(target=_touch, daemon=True).start()


def _cover_warnings(w, h):
    """封面校验（只提示不阻断，最终以 pipeline 行为为准）。"""
    out = []
    if h < w:
        out.append("不是竖版：宽 %d ≥ 高 %d" % (w, h))
    if h:
        target = 9.0 / 16.0
        if abs(w / h - target) / target > 0.02:
            out.append("比例 %d:%d 偏离 9:16 超过 2%%" % (w, h))
    short = min(w, h)
    if short < 720:
        out.append("短边 %dpx < 720px" % short)
    return out

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def _list_drafts(limit=800):
    """只读扫描草稿根（projects_root），返回 {name, mtime} 列表。"""
    root = paths.known_roots().get("projects") or ""
    if not root or not os.path.isdir(root):
        return []
    out = []
    try:
        with os.scandir(root) as it:
            for e in it:
                if not e.is_dir():
                    continue
                try:
                    if not any(os.path.isfile(os.path.join(e.path, f))
                               for f in ("draft_content.json", "draft_meta_info.json")):
                        continue
                    out.append({"name": e.name, "mtime": int(e.stat().st_mtime)})
                except OSError:
                    continue
    except OSError:
        return []
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:limit]


def _presets_info():
    p = os.path.join(paths.REPO, "pipeline", "presets.json")
    try:
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return {"profiles": [], "default": "", "error": "presets.json 不可读"}
    # 只有「数组」才是预设组；jy_presets_root（剪映预设库目录）是字符串，不是组。
    profiles = [k for k, v in cfg.items()
                if (str(k).lower() == "presets"
                    or str(k).lower().startswith("presets_"))
                and isinstance(v, list)]
    return {"profiles": profiles,
            "default": cfg.get("default_preset_profile") or "",
            "names": {k: [x.get("name") for x in (cfg.get(k) or [])] for k in profiles}}


def _run_manifest_cli(args, timeout=900):
    cmd = [sys.executable, os.path.join(paths.REPO, "pipeline", "stream_manifest.py")] + args
    proc = subprocess.run(cmd, cwd=paths.REPO, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=NO_WINDOW)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), cmd


_LINE_RE = re.compile(
    r"^\s*\[(计划|待搬|待删|保留|受保护|skip|冲突|错误|warn)\]\s*([^:：]+)[:：]\s*(.*)$")
_SIZE_RE = re.compile(r"\(([\d.]+\s*[KMGT]?B)\)\s*$")
_STEP_RE = re.compile(r"步骤\s*(\d+)\s*/\s*(\d+)\s*[:：]\s*(.+)$")
_PLAN_ACTIONS = ("archive", "clean", "archive_clean")
AUDIT_FILE = os.path.join(paths.CONSOLE_ROOT, "audit.jsonl")


def _audit(entry):
    """归档/清理审计：动作、选项、步骤、退出码按行追加，可回溯。"""
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    rec.update(entry)
    try:
        os.makedirs(paths.CONSOLE_ROOT, exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _manual_op_key(rec):
    """单条归档/清理记录的稳定标识：时间 + 动作 + 草稿集合。"""
    ds = rec.get("drafts") or ([rec.get("draft")] if rec.get("draft") else [])
    return "|".join([str(rec.get("ts") or ""), str(rec.get("action") or ""),
                     ",".join(sorted(str(d) for d in ds))])


_LEGACY_SKIP = "[skip] 剧集目录迁移"


def _normalize_legacy(rec):
    """旧记录（当时还没有 [state] 行）补齐归档步骤状态。

    退出码 0 的老记录里，日志出现「[skip] 剧集目录迁移」就说明归档被跳过，
    这里补成 skipped，否则前端会当成归档已完成，只给「重新执行」而不是「补归档」。
    """
    def patch(steps, tail):
        if not tail or _LEGACY_SKIP not in tail:
            return
        for s in steps:
            if s.get("step") == "archive" and s.get("status") in (None, "", "done"):
                s["status"] = "skipped"
                s["reason"] = s.get("reason") or "no_source_dir"
                s.setdefault("detail", "")

    results = rec.get("results") or []
    if rec.get("steps"):
        patch(rec["steps"], " ".join(str((r or {}).get("log_tail") or "") for r in results))
    for res in results:
        patch(res.get("steps") or [], str((res or {}).get("log_tail") or ""))


def _record_status(rec):
    """记录级状态：ok / partial（有一步没做成）/ fail。

    旧记录没有步骤状态，只能按退出码看；但「归档被跳过、只清了产物」这种
    伪成功在旧日志里留有 `[skip] 剧集目录迁移`，也要识别成未完成，
    否则历史里那几条失败永远显示为「成功」、也无法重新执行。
    """
    steps = rec.get("steps") or []
    if not steps:
        for res in rec.get("results") or []:
            steps = res.get("steps") or []
            if steps:
                break
    if rec.get("exit_code") == 0:
        tails = [str(res.get("log_tail") or "") for res in (rec.get("results") or [])]
        if any("[skip] 剧集目录迁移" in t for t in tails):
            return "partial"
        return "ok"
    if any(s.get("status") == "done" or s.get("exit_code") == 0 for s in steps):
        return "partial"
    return "fail"


def _read_manual_ops(limit=100):
    """从 audit.jsonl 读取手工归档/清理执行记录（event==execute），倒序。"""
    if not os.path.isfile(AUDIT_FILE):
        return []
    out = []
    try:
        with open(AUDIT_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("event") != "execute":
                    continue
                rec["id"] = _manual_op_key(rec)
                _normalize_legacy(rec)
                rec["status"] = _record_status(rec)
                out.append(rec)
    except OSError:
        return []
    out.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    return out[:limit]


def _delete_manual_ops(ids, all_=False):
    """删除 audit.jsonl 中指定的 execute 记录（all_=True 清空全部），返回删除条数。

    只删 event=="execute" 的行，plan 等其他审计行原样保留，保证可回溯。
    """
    want = {str(x) for x in (ids or []) if str(x).strip()}
    if (not all_ and not want) or not os.path.isfile(AUDIT_FILE):
        return 0
    kept, removed = [], 0
    try:
        with open(AUDIT_FILE, encoding="utf-8") as f:
            for line in f:
                s = line.rstrip("\r\n")
                if not s.strip():
                    continue
                try:
                    rec = json.loads(s)
                except ValueError:
                    kept.append(s)
                    continue
                if rec.get("event") == "execute" and (
                        all_ or _manual_op_key(rec) in want):
                    removed += 1
                    continue
                kept.append(s)
        if removed:
            tmp = AUDIT_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for s in kept:
                    f.write(s + "\n")
            os.replace(tmp, AUDIT_FILE)
    except OSError:
        return 0
    return removed


def _plan_args(action, draft, *, intermediates_only=False, include_drafts=False,
               extra_drafts=None, dry_run=False):
    # CLI 的子命令只有 archive / clean；组合动作是 archive 加 --clean-after。
    cmd = "archive" if action == "archive_clean" else action
    args = [cmd, "--manual", "--job", draft]
    if action == "archive_clean":
        args.append("--clean-after")
        # archive_clean 默认只清中间产物（成品已归档进池）；连成品才是显式开关。
        if not intermediates_only:
            args.append("--clean-artifacts")
    elif intermediates_only:
        args.append("--intermediates-only")
    if include_drafts:
        args.append("--include-drafts")
    for name in extra_drafts or []:
        args.extend(["--extra-draft", name])
    if dry_run:
        args.append("--dry-run")
    return args


_STATE_RE = re.compile(r"^\s*\[state\]\s+([a-z_]+)=([a-z_]+)\s*(.*)$")
_ERR_LINE_RE = re.compile(r"\[(?:错误|失败|冲突)\]|⛔|Traceback|失败:")
_STEP_OK = ("done", "already", "planned")
_STEP_BAD = ("failed", "conflict", "missing")


def _parse_states(text):
    """解析 CLI 的 `[state] archive=skipped reason=... detail=...` 行。

    归档到底做没做，只认这行机器可读状态；中文日志仅用于人读与失败原因展示。
    """
    out = {}
    for raw in (text or "").splitlines():
        m = _STATE_RE.match(raw)
        if not m:
            continue
        step, status, rest = m.group(1), m.group(2), (m.group(3) or "").strip()
        mr = re.search(r"reason=([\w\-]+)", rest)
        md = re.search(r"detail=(.*)$", rest)
        out[step] = {"status": status,
                     "reason": mr.group(1) if mr else "",
                     "detail": md.group(1).strip() if md else ""}
    return out


def _first_error(text):
    """取日志里第一条真正的错误行；比末尾截断的 log_tail 更能说明根因。"""
    for raw in (text or "").splitlines():
        s = raw.strip()
        if s and _ERR_LINE_RE.search(s):
            return s
    return ""


def _steps_result(action, rc, text):
    """把一次 CLI 的返回码 + [state] 行拆成步骤结论。

    2026-12-21 改动前：无 source_dir 时 archive 只打印「本次只执行清理」却
    返回 0，Console 把它记成整体成功，「重新执行」也被禁用——归档没做、
    清理做了，记录上看不出来。现在每个步骤各自带 status/reason：
      done / already / planned = 达成；skipped / conflict / failed = 未达成。
    有步骤未达成的记录整体退出码不为 0，从而可被「重新执行」。
    """
    order = ["archive", "clean"] if action == "archive_clean" else [action]
    states = _parse_states(text)
    steps = []
    for name in order:
        st = states.get(name)
        if st is None:
            # 旧版 CLI 没有状态行：沿用退出码推断（宁严勿松）。
            steps.append({"step": name, "status": "done" if rc == 0 else "failed",
                          "reason": "" if rc == 0 else "exit_%s" % rc,
                          "detail": "", "exit_code": 0 if rc == 0 else (rc or 1)})
            continue
        status = st["status"]
        steps.append({"step": name, "status": status, "reason": st["reason"],
                      "detail": st["detail"], "exit_code": 0 if status in _STEP_OK
                      else (rc or 1)})
    return steps


def _overall_rc(rc, steps):
    """整体退出码：清理成功但归档跳过，也算没完成（返回 1）。"""
    if rc:
        return rc
    for s in steps:
        if s.get("status") in _STEP_BAD:
            return 1
        if s.get("step") == "archive" and s.get("status") == "skipped":
            return 1
    return 0


def _parse_plan(action, text):
    items = {"delete": [], "move": [], "keep": [], "blocked": [], "skip": [],
             "notes": [], "steps": []}
    total = ""
    step = ""
    metas = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.strip().startswith("[plan-meta]"):
            try:
                metas.append(json.loads(line.strip()[len("[plan-meta]"):]))
            except ValueError:
                pass
            continue
        ms = _STEP_RE.search(line.strip())
        if ms:
            title = ms.group(3).strip()
            step = "clean" if "清理" in title else "archive"
            items["steps"].append({"index": int(ms.group(1)),
                                   "total": int(ms.group(2)),
                                   "name": step, "title": title})
            continue
        if line.strip().startswith("[模式]"):
            items["notes"].append(line.strip())
            continue
        if line.strip().startswith("合计"):
            total = line.strip()
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        kind, label, rest = m.group(1), m.group(2).strip(), m.group(3).strip()
        size = ""
        sm = _SIZE_RE.search(rest)
        if sm:
            size = sm.group(1)
            rest = _SIZE_RE.sub("", rest).strip()
        item = {"label": label, "detail": rest, "size": size, "raw": line.strip()}
        if kind == "计划":
            # 「计划」是 dry-run 中性前缀，不代表搬运：manual_clean 的
            # export_bundle/draft_dir/workdir 都是待删除；manual_archive 只有
            # series_dir 是待搬运。按条目语义分类，不能只依赖步骤标题——
            # 无 source_dir 等回退路径没有「步骤 1/2：清理」标题。
            if label == "series_dir":
                items["move"].append(item)
            else:
                items["delete"].append(item)
        elif kind == "待搬":
            items["move"].append(item)
        elif kind == "待删":
            items["delete"].append(item)
        elif kind == "保留":
            items["keep"].append(item)
        elif kind in ("受保护", "冲突", "错误"):
            items["blocked"].append({**item, "type": kind})
        elif kind in ("skip", "warn"):
            items["skip"].append({**item, "type": kind})
    # 引用依赖元数据按路径回贴到对应计划项，供前端拆分“引用中/受保护”并复选引用者。
    for meta in metas:
        p = meta.get("path") or ""
        if not p:
            continue
        for group in ("delete", "keep", "skip", "blocked"):
            for item in items[group]:
                if item.get("detail", "").startswith(p):
                    item["meta"] = meta
                    break
    items["total"] = total
    return items


class QuietServer(ThreadingHTTPServer):
    """浏览器关页/SSE 断开是常态，不打印连接重置堆栈。"""
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "JianyingConsole/0.1"
    protocol_version = "HTTP/1.1"

    # ── 基础响应 ────────────────────────────────────────────────────
    def log_message(self, fmt, *args):  # 不刷屏
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, msg, code=400):
        self._json({"error": str(msg)}, code)

    def _text(self, msg, code=404):
        body = (str(msg) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("请求体不是合法 JSON")

    def _static(self, rel):
        rel = rel.lstrip("/") or "index.html"
        p = os.path.normpath(os.path.join(paths.STATIC_DIR, rel))
        if not p.startswith(os.path.normpath(paths.STATIC_DIR) + os.sep):
            return self._err("非法路径", 404)
        if not os.path.isfile(p):
            return self._err("文件不存在", 404)
        ext = os.path.splitext(p)[1].lower()
        with open(p, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ── GET ─────────────────────────────────────────────────────────
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            # 浏览器自动请求的图标：直接 204，避免落到「未知接口」
            if path in ("/favicon.ico", "/apple-touch-icon.png",
                        "/apple-touch-icon-precomposed.png"):
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/api/health":
                # boot：进程启动时刻。前端重启 Console 后靠它判断「已经是新进程」，
                # 不必等抓到断连那一瞬间（supervisor 重启往往 1 秒内完成）。
                return self._json({"ok": True, "boot": _BOOT_TS,
                                   "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            if path == "/api/config":
                roots = paths.known_roots()
                return self._json({
                    "roots": roots, "presets": _presets_info(),
                    "modes": [{"key": "batch", "label": "标准串流（batch_runner）"},
                              {"key": "ui", "label": "UI 自动剪辑（ui_pipeline）"}],
                    "resolutions": ["", "480P", "720P", "1080P", "2K", "4K"],
                    "stages": [{"key": s[0], "label": s[1], "percent": s[2]}
                               for s in runner_mod.STAGES],
                    "ui_stages": [{"key": s[0], "label": s[1], "percent": s[2]}
                                  for s in runner_mod.UI_STAGES],
                    "runs_file": paths.RUNS_FILE, "log_dir": paths.LOG_DIR,
                })
            if path == "/api/series":
                return self._json({"series": status.list_series(),
                                   "roots": paths.known_roots()})
            if path == "/api/drafts":
                return self._json({"drafts": _list_drafts(),
                                   "project_root": paths.known_roots().get("projects") or ""})
            if path == "/api/ui/admission":
                import ui_admission
                return self._json(ui_admission.collect())
            if path == "/api/doctor":
                return self._json(doctor.run_all(self.server.server_address[0],
                                                 self.server.server_address[1]))
            if path == "/api/lock":
                return self._json({"lock": status.lock_diag(),
                                   "watcher": status.watcher_info()})
            if path == "/api/external":
                cur = RUNNER.snapshot().get("run") or {}
                return self._json(status.external_tasks(
                    exclude_pids=(cur.get("_pid"),) if cur.get("_pid") else ()))
            if path == "/api/run/current":
                return self._json(RUNNER.snapshot())
            if path == "/api/events":
                return self._sse()
            if path == "/api/runs":
                runs = RUNNER.history()
                drafts = {r.get("draft_name") for r in runs if r.get("draft_name")}
                return self._json({
                    "runs": runs,
                    "external": status.external_history(exclude_drafts=drafts),
                    "pipeline_runs": status.latest_runs(10),
                    "manual_ops": _read_manual_ops(),
                })
            if path.startswith("/api/runs/"):
                rid = path[len("/api/runs/"):]
                rec = RUNNER.get_run(rid)
                if not rec:
                    return self._err("记录不存在", 404)
                log = ""
                lp = rec.get("log_path")
                if lp and os.path.isfile(lp):
                    try:
                        with open(lp, encoding="utf-8", errors="replace") as f:
                            log = "".join(f.readlines()[-300:])
                    except OSError:
                        log = ""
                response = {"run": rec, "log_tail": log}
                if rec.get("schema_version") == 2:
                    query = parse_qs(urlparse(self.path).query)
                    child_id = (query.get("child") or [""])[0]
                    child = next((j for j in rec.get("jobs") or []
                                  if j.get("id") == child_id or j.get("job_id") == child_id), None)
                    if child_id and not child:
                        return self._err("子任务不存在", 404)
                    if child:
                        child_log = ""
                        cp = child.get("log_path")
                        if cp and os.path.isfile(cp):
                            try:
                                with open(cp, encoding="utf-8", errors="replace") as f:
                                    child_log = "".join(f.readlines()[-300:])
                            except OSError:
                                pass
                        response.update({"child": child, "child_log_tail": child_log})
                return self._json(response)
            if path == "/api/manifests":
                return self._json({"manifests": status.manifest_list()})
            # ── 环境初始化 ──
            if path == "/api/env/check/latest":
                return self._json(envinit.latest_full_report())
            if path == "/api/env/check":
                return self._json(envinit.full_report(self.server.server_address[0],
                                                      self.server.server_address[1]))
            if path == "/api/env/inventory":
                return self._json(envinit.inventory())
            if path == "/api/env/deps":
                return self._json(envinit.deps_report())
            if path == "/api/env/job":
                return self._json(envinit.job_status())
            if path == "/api/env/presets":
                return self._json(envinit.read_presets())
            if path == "/api/env/jianying":
                return self._json(envinit.redetect_jianying())
            if path == "/api/env/presets/detect":
                qs = parse_qs(urlparse(self.path).query)
                return self._json(envinit.detect_presets((qs.get("root") or [""])[0]))
            if path == "/api/console/autostart":
                return self._json(envinit.autostart_status())
            if path.startswith("/api/"):
                return self._err("未知接口", 404)
            return self._text("Not Found", 404)
        except runner_mod.batch_contract.BatchContractError as e:
            return self._json({"error": str(e), "contract": e.to_dict()}, 400)
        except ValueError as e:
            return self._err(e, 400)
        except Exception as e:
            return self._err(f"{type(e).__name__}: {e}", 500)

    # ── POST ────────────────────────────────────────────────────────
    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/upload/cover":
                return self._handle_upload_cover()
            body = self._body()
            if path == "/api/preview":
                return self._json(RUNNER.preview(body))
            if path == "/api/run/start":
                if envinit.is_busy():
                    return self._err("依赖安装进行中，请先等待完成或停止安装", 409)
                return self._json(RUNNER.start(body))
            if path == "/api/run/stop":
                return self._json(RUNNER.stop())
            if path == "/api/ui/admission/run":
                import ui_admission
                ok, msg = ui_admission.start()
                return self._json({"ok": ok, "message": msg})
            if path == "/api/ui/admission/stop":
                import ui_admission
                ok, msg = ui_admission.stop()
                return self._json({"ok": ok, "message": msg})
            if path == "/api/manual-ops/delete":
                n = _delete_manual_ops(body.get("ids") or [],
                                       all_=bool(body.get("all")))
                return self._json({"ok": True, "deleted": n})
            if path == "/api/runs/purge":
                out = RUNNER.purge_old()
                return self._json({"ok": True, "purged": out})
            if path.startswith("/api/runs/") and path.endswith("/delete"):
                rid = path[len("/api/runs/"):-len("/delete")].strip("/")
                out = RUNNER.delete_run(rid)
                if out == "active":
                    return self._err("运行中或排队中的记录不能删除", 409)
                if not out:
                    return self._err("记录不存在", 404)
                return self._json({"ok": True, "id": rid})
            if path.startswith("/api/runs/") and path.endswith("/clean"):
                rid = path[len("/api/runs/"):-len("/clean")].strip("/")
                out = RUNNER.clean_run(
                    rid, include_drafts=bool(body.get("include_drafts")),
                    job_id=(body.get("job_id") or "").strip() or None)
                if out == "active":
                    return self._err("运行中或排队中的任务不能清理", 409)
                if not out:
                    return self._err("记录不存在", 404)
                return self._json({"ok": not (out["blocked"] or out["failed"]), "id": rid,
                                   "job_id": (body.get("job_id") or "").strip(),
                                   "removed": out["removed"], "freed": out["freed"],
                                   "planned": out["planned"], "blocked": out["blocked"],
                                   "failed": out["failed"], "warnings": out["warnings"],
                                   "notes": out["notes"], "include_drafts": out["include_drafts"],
                                   "residual": out.get("residual"),
                                   "audit_path": out["audit_path"]})
            if path == "/api/external/delete":
                rid = str((body or {}).get("id") or "").strip()
                if not rid:
                    return self._err("缺少记录 id", 400)
                status.hide_external(rid)
                return self._json({"ok": True, "id": rid})
            if path.startswith("/api/runs/") and path.endswith("/rerun"):
                rid = path[len("/api/runs/"):-len("/rerun")].strip("/")
                rec = RUNNER.get_run(rid)
                if not rec:
                    return self._err("记录不存在", 404)
                return self._json(RUNNER.rerun(rid, scope=(body or {}).get("scope") or "all",
                                                job_id=(body or {}).get("job_id")))
            if path == "/api/run/export-only":
                items = body.get("items")
                if items:
                    if not isinstance(items, list):
                        return self._err("items 必须是数组", 400)
                    if any(not isinstance(it, dict) or not (it.get("draft") or "").strip()
                           for it in items):
                        return self._err("items 中存在空草稿名", 400)
                elif not (body.get("draft_name") or "").strip():
                    return self._err("缺少 draft_name 或 items", 400)
                return self._json(RUNNER.export_only(body))
            if path == "/api/plan":
                return self._handle_plan(body)
            if path == "/api/execute":
                return self._handle_execute(body)
            # ── 环境初始化：白名单动作（二次确认由前端负责）──
            if path == "/api/env/presets/fill":
                return self._json(envinit.fill_defaults(body.get("config")))
            if path == "/api/env/presets/validate":
                return self._json(envinit.validate_presets(body.get("config")))
            if path == "/api/env/presets/save":
                return self._json(envinit.save_presets(body.get("config")))
            if path == "/api/env/pick-dir":
                return self._json(envinit.pick_directory(body.get("initial") or ""))
            if path == "/api/env/mkdir-deps":
                return self._json(envinit.ensure_deps_root())
            if path == "/api/env/action":
                return self._handle_env_action(body)
            if path == "/api/console/autostart":
                return self._json(envinit.set_autostart(bool(body.get("enabled"))))
            if path.startswith("/api/"):
                return self._err("未知接口", 404)
            return self._text("Not Found", 404)
        except runner_mod.RerunConflictError as e:
            return self._json({"error": str(e),
                               "conflict_run_id": e.conflict_run_id,
                               "position": e.position, "running": e.running}, 409)
        except runner_mod.batch_contract.BatchContractError as e:
            return self._json({"error": str(e), "contract": e.to_dict()}, 400)
        except ValueError as e:
            return self._err(e, 400)
        except Exception as e:
            return self._err(f"{type(e).__name__}: {e}", 500)

    # ── 封面上传 ────────────────────────────────────────────────────
    def _handle_upload_cover(self):
        raw = self.headers.get("X-Filename") or "cover.png"
        name = os.path.basename(unquote(raw).replace("\\", "/"))
        ext = os.path.splitext(name)[1].lower()
        if ext not in _IMG_EXT:
            return self._err("只支持 PNG / JPG / WEBP", 400)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return self._err("文件为空", 400)
        if n > _UPLOAD_MAX:
            return self._err("图片不能超过 20 MB", 413)
        data = self.rfile.read(n)
        if len(data) != n:
            return self._err("上传不完整，请重试", 400)
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(data))
            img.load()
            w, h = img.size
            fmt = (img.format or "").upper()
        except Exception:
            return self._err("不是可解析的图片文件", 400)
        if fmt not in ("PNG", "JPEG", "WEBP"):
            return self._err("只支持 PNG / JPG / WEBP", 400)
        stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        dest_dir = os.path.join(paths.UPLOAD_DIR, stamp)
        os.makedirs(dest_dir, exist_ok=True)
        safe = re.sub(r"[^\w.\-]+", "_", name) or ("cover" + ext)
        dest = os.path.join(dest_dir, safe)
        with open(dest, "wb") as f:
            f.write(data)
        return self._json({"path": dest, "name": name, "size": n,
                           "width": w, "height": h,
                           "warnings": _cover_warnings(w, h)})

    # ── 归档 / 清理 ─────────────────────────────────────────────────
    def _handle_plan(self, body):
        action = (body.get("action") or "").strip()
        if action not in _PLAN_ACTIONS:
            raise ValueError("action 只能是 archive、clean 或 archive_clean")
        # 兼容单草稿（draft）；非空 drafts 是批量范围的唯一事实源，不能与旧主项求并集。
        drafts = [str(x).strip() for x in (body.get("drafts") or []) if str(x).strip()]
        draft = (body.get("draft") or "").strip()
        if not drafts and draft:
            drafts = [draft]
        seen = set()
        drafts = [d for d in drafts if not (d in seen or seen.add(d))]
        if not drafts:
            raise ValueError("缺少草稿名")
        # 清理强度三档（由前端「清理范围」单选映射而来，彼此不再互斥）：
        #   连成品清理 = intermediates_only False + include_drafts True
        #   连草稿清理 = intermediates_only True  + include_drafts True
        #   普通清理   = intermediates_only True  + include_drafts False
        if action == "archive":
            intermediates_only = False
            include_drafts = False
        else:
            intermediates_only = bool(body.get("intermediates_only"))
            include_drafts = bool(body.get("include_drafts"))
        extra = [str(x).strip() for x in (body.get("extra_drafts") or [])
                 if str(x).strip()]
        if extra and not include_drafts:
            raise ValueError("添加引用者必须与“连同剪映草稿删除”一起使用")
        if extra and len(drafts) > 1:
            raise ValueError("批量操作暂不支持添加引用者，请单独操作该草稿")
        steps = (["archive"] if action in ("archive", "archive_clean") else []) \
            + (["clean"] if action in ("clean", "archive_clean") else [])
        per_draft = []
        totals = {"delete": 0, "move": 0, "blocked": 0, "skip": 0}
        actionable = False
        for d in drafts:
            args = _plan_args(action, d, intermediates_only=intermediates_only,
                              include_drafts=include_drafts, extra_drafts=extra,
                              dry_run=True)
            rc, text, cmd = _run_manifest_cli(args)
            plan = _parse_plan(action, text)
            entry = {"draft": d, "exit_code": rc, "plan": plan,
                     "cmd": subprocess.list2cmdline(cmd), "log": text}
            # 归档固定连草稿全量清理，但「草稿已不存在」是正常状态（幂等收尾），
            # 不能像彻底清理那样强制要求可核验草稿路径，否则这类剧永远无法归档。
            if include_drafts and action == "clean":
                draft_items = [
                    item for group in ("delete", "move", "keep", "blocked", "skip")
                    for item in plan[group] if item.get("label") == "draft_dir"
                ]
                if not draft_items:
                    if len(drafts) == 1:
                        raise ValueError(
                            "这条清单没有可核验的草稿路径，不能连草稿清理；"
                            "请取消“连同剪映草稿删除”后仅清理其他产物。"
                            "未生成执行计划，也未删除任何文件")
                    entry["skip_reason"] = "no_draft_items"
                    plan["blocked"].append({
                        "label": "错误",
                        "detail": "无可核验的草稿路径，已跳过该草稿的连草稿清理",
                        "type": "错误", "size": "", "raw": ""})
            per_draft.append(entry)
            actionable = actionable or bool(plan["move"] or plan["delete"])
            totals["delete"] += len(plan["delete"])
            totals["move"] += len(plan["move"])
            totals["blocked"] += len(plan["blocked"])
            totals["skip"] += len(plan["skip"])
        first = per_draft[0] if per_draft else {}
        token = uuid.uuid4().hex
        PLANS[token] = {"action": action, "draft": drafts[0], "drafts": drafts,
                        "intermediates_only": intermediates_only,
                        "include_drafts": include_drafts, "extra_drafts": extra,
                        "steps": steps, "created": time.time(),
                        "batch": len(drafts) > 1}
        audit_rec = {"event": "plan", "token": token[:8], "action": action,
                     "intermediates_only": intermediates_only,
                     "include_drafts": include_drafts, "extra_drafts": extra,
                     "steps": steps, "drafts": drafts}
        if len(drafts) == 1:
            audit_rec["draft"] = drafts[0]
        audit_rec["exit_code"] = first.get("exit_code", 0)
        _audit(audit_rec)
        return self._json({
            "token": token, "action": action,
            "draft": drafts[0], "drafts": drafts,
            "intermediates_only": intermediates_only, "include_drafts": include_drafts,
            "extra_drafts": extra, "steps": steps,
            "cmd": first.get("cmd", ""), "plan": first.get("plan", {}),
            "log": first.get("log", ""), "exit_code": first.get("exit_code", 0),
            "per_draft": per_draft, "totals": totals,
            "actionable": actionable, "expires_in": 900,
        })

    def _handle_execute(self, body):
        token = (body.get("token") or "").strip()
        p = PLANS.get(token)
        if not p:
            raise ValueError("计划不存在或已执行，请重新生成计划")
        if time.time() - p["created"] > 900:
            PLANS.pop(token, None)
            raise ValueError("计划已过期（>15 分钟），请重新生成")
        # 活动任务阻断：剪辑任务在跑或有排队任务时不允许执行归档/清理
        snap = RUNNER.snapshot()
        cur = snap.get("run")
        if (cur and cur.get("status") in ("running", "queued")) or snap.get("pending"):
            return self._err("有剪辑任务在跑或排队，请先停止/等待，再执行归档/清理", 409)
        PLANS.pop(token, None)
        drafts = p.get("drafts") or [p["draft"]]
        results = []
        log_parts = []
        agg_rc = 0
        for d in drafts:
            args = _plan_args(p["action"], d,
                              intermediates_only=p.get("intermediates_only", False),
                              include_drafts=p.get("include_drafts", False),
                              extra_drafts=p.get("extra_drafts") or [], dry_run=False)
            rc, text, cmd = _run_manifest_cli(args)
            steps = _steps_result(p["action"], rc, text)
            eff_rc = _overall_rc(rc, steps)
            results.append({"draft": d, "exit_code": eff_rc, "steps": steps,
                            "cmd": subprocess.list2cmdline(cmd),
                            "error_line": _first_error(text),
                            "log_tail": text[-20000:]})
            log_parts.append("=== %s (exit %d) ===\n%s" % (d, eff_rc, text))
            if eff_rc and not agg_rc:
                agg_rc = eff_rc
        audit_rec = {"event": "execute", "token": token[:8], "action": p["action"],
                     "intermediates_only": p.get("intermediates_only", False),
                     "include_drafts": p.get("include_drafts", False),
                     "extra_drafts": p.get("extra_drafts") or [],
                     "drafts": drafts, "results": results, "exit_code": agg_rc}
        if len(drafts) == 1:
            audit_rec["draft"] = drafts[0]
            audit_rec["steps"] = results[0]["steps"] if results else []
            # 归档这一步的结论单独落审计：跳过的原因不再只活在日志里。
            arc = next((s for s in (results[0]["steps"] if results else [])
                        if s.get("step") == "archive"), None)
            if arc:
                audit_rec["archive_state"] = {"state": arc.get("status", ""),
                                              "reason": arc.get("reason", ""),
                                              "detail": arc.get("detail", "")}
            audit_rec["error_line"] = results[0].get("error_line", "") if results else ""
        _audit(audit_rec)
        first = results[0] if results else {}
        single = len(drafts) == 1
        return self._json({
            "exit_code": agg_rc, "log": "\n".join(log_parts),
            "status": _record_status({"exit_code": agg_rc, "results": results}),
            "action": p["action"], "draft": drafts[0], "drafts": drafts,
            "extra_drafts": p.get("extra_drafts") or [],
            "include_drafts": bool(p.get("include_drafts")),
            "results": results,
            "steps": first.get("steps") if single else [],
            "cmd": first.get("cmd", "") if single else "",
        })

    # ── 环境初始化动作 ──────────────────────────────────────────────
    def _handle_env_action(self, body):
        action = (body.get("action") or "").strip()
        if action in ("deps.install", "deps.install.ui"):
            run = RUNNER.snapshot().get("run")
            if run and run.get("status") in ("running", "queued"):
                return self._err("有剪辑任务在跑，请先停止或等它结束再安装依赖", 409)
            return self._json(envinit.start_install(
                "ui" if action == "deps.install.ui" else "full"))
        if action == "install.stop":
            return self._json(envinit.stop_install())
        if action == "dirs.ensure":
            return self._json(envinit.ensure_dirs())
        if action == "presets.init":
            return self._json(envinit.init_presets())
        if action == "task.register":
            return self._json(envinit.register_task(enable=body.get("enable", True)))
        if action == "task.pause":
            return self._json(envinit.pause_watcher(reason=body.get("reason") or "Console 手动暂停"))
        if action == "task.resume":
            return self._json(envinit.resume_watcher())
        if action == "task.stop":
            return self._json(envinit.request_watcher_stop(
                reason=body.get("reason") or "Console 手动停止"))
        if action == "task.stop-cancel":
            return self._json(envinit.cancel_watcher_stop())
        if action == "ollama.start":
            return self._json(envinit.start_ollama())
        if action == "config.migrate":
            try:
                res = envinit.migrate_config(write=bool(body.get("write", True)))
            except ValueError as exc:
                return self._err(str(exc), 400)
            changes = res.get("changes") or {}
            res["changes"] = [f"{k} = {v}" for k, v in changes.items()]
            res["detail"] = "迁移完成" if res["changes"] else "无需迁移"
            return self._json(res)
        if action in ("console.restart", "console.update_restart"):
            # 重启由 supervisor 执行：这里落 restart.flag，守护进程发现标记后
            # 结束当前进程并用当前解释器重新拉起。
            reason = _console_restart_blocked()
            if reason:
                return self._err(reason, 409)
            update = None
            if action == "console.update_restart":
                # 先尝试拉取（可能耗时几秒），再接重启；拉不到也照常重启，
                # 由前端把 update.detail 如实提示给用户。
                update = _git_pull_latest()
            _schedule_flag("restart.flag")
            detail = "已请求重启，服务将在数秒内自动重启"
            if update and update.get("detail"):
                detail = f"{update['detail']}；{detail}"
            return self._json({"ok": True, "requested": True,
                               "update": update, "detail": detail})
        if action == "console.stop":
            # 停止同样交给 supervisor：落 stop.flag，守护进程结束服务后自行退出。
            reason = _console_stop_blocked()
            if reason:
                return self._err(reason, 409)
            _schedule_flag("stop.flag")
            return self._json({"ok": True, "requested": True,
                               "detail": "已请求停止，服务将在数秒内关闭；"
                                         "恢复请双击仓库根 启动Console.bat"})
        return self._err(f"未知动作: {action}", 400)

    # ── SSE ─────────────────────────────────────────────────────────
    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last = None
        beat = 0
        try:
            while True:
                snap = RUNNER.snapshot()
                payload = json.dumps({"type": "state", **snap}, ensure_ascii=False)
                if payload != last:
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last = payload
                beat += 1
                if beat % 15 == 0:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                time.sleep(1.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def _open_log():
    """启动横幅与异常落到 pipeline_ui/_console/console.log（也兼容无控制台运行）。"""
    paths.ensure_runtime_dirs()
    path = os.path.join(paths.CONSOLE_ROOT, "console.log")
    fh = open(path, "a", encoding="utf-8", buffering=1)

    def log(msg):
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        try:
            if sys.stdout:
                print(msg)
        except Exception:
            pass
        fh.write(line + "\n")
    return log, path


def main():
    ap = argparse.ArgumentParser(description="本地 Web Console（仅 127.0.0.1）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    # pythonw 启动时 sys.stdout/stderr 为 None：下游模块（batch_runner 等）在导入或
    # print 时会 AttributeError，这里统一兜成 devnull，保证「仅导出」在无控制台下可用。
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    log, log_path = _open_log()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log("✗ 只允许监听 127.0.0.1")
        return 2
    paths.ensure_runtime_dirs()
    httpd = None
    port = args.port
    for cand in range(args.port, args.port + 10):
        try:
            httpd = QuietServer((args.host, cand), Handler)
            httpd.daemon_threads = True
            port = cand
            break
        except OSError:
            continue
    if httpd is None:
        log(f"✗ 端口 {args.port}–{args.port + 9} 均被占用")
        return 1
    try:
        with open(os.path.join(paths.CONSOLE_ROOT, "server.pid"), "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    log("=" * 56)
    log("  本地 Web Console 已启动")
    log(f"  访问地址: http://{args.host}:{port}/")
    log(f"  前端入口: {os.path.join(paths.STATIC_DIR, 'index.html')}")
    log(f"  运行数据: {paths.CONSOLE_ROOT}")
    log(f"  服务日志: {log_path}  pid={os.getpid()}")
    log("  仅监听本机回环")
    log("=" * 56)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("已退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
