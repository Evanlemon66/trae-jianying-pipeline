"""单队列执行器：spawn batch_runner / ui_pipeline，维护实时状态与历史。

硬约束：
- 固定追加 --no-watch；不构造 --force / --fresh / --clean-workdir / --kill-jianying；
- 不做排队抢占，全局导出锁被占时任务会失败并如实上报；
- 只写 pipeline_ui/_console/（runs.jsonl + logs/ + workdir/）。
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import re
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid

import batch_contract
import paths
import status

_LIB_DIR = os.path.join(paths.REPO, "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
import job_manifest as jm

from cleanup import engine as _cleanup_engine
from cleanup import manifest as _cleanup_manifest
from cleanup import ui_source as _cleanup_ui_source

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 终态任务在「实时状态」卡停留的最长时间（秒）。超过后 snapshot 隐藏，
# 仅影响展示：不清空 _current（重跑/审计仍可用），新任务提交会自然覆盖。
_TERMINAL = ("succeeded", "failed", "stopped")
_CURRENT_RETENTION_SEC = 30 * 60

# 清扫残留子进程时认的脚本名（见 Runner._is_pipeline_script_proc）
_PIPELINE_SCRIPT_FILES = ('ui_pipeline.py', 'batch_runner.py', 'robust_auto_export.py')
_PIPELINE_SCRIPT_STEMS = ('ui_pipeline', 'batch_runner', 'robust_auto_export')


def _parse_iso_ts(ts):
    """解析 ended_at（本地 ISO，无 tz）→ 时间戳；失败返回 None。"""
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ts)).timestamp()
    except (ValueError, TypeError):
        return None


def _is_retention_expired(run):
    """终态且 ended_at 超过 _CURRENT_RETENTION_SEC → 应从实时状态卡收起。"""
    if not run:
        return False
    if run.get("status") not in _TERMINAL:
        return False
    ended = _parse_iso_ts(run.get("ended_at"))
    if ended is None:
        return False
    return (time.time() - ended) > _CURRENT_RETENTION_SEC

# 串流/标准链路（batch_runner → pipeline.run_pipeline）的真实执行顺序：
#   建稿（逐集转封装 + 注入主轨）→ 人声分离 → 合并预设 → 裁剪 → 识别翻译
#   → 隐藏中文 → VAD → 终检 → 补翻 → 帧对齐 → 导出
# 注意：`🧩 预设来源:` 只是配置回显，打印在注入之前，绝不能用它推进阶段。
STAGES = [
    ("build", "建稿 · 注入视频 + 草稿初始化", 0,
     ["单草稿串流:", "暂存区构建草稿:", "🎬 往已有草稿注入", "初始化草稿", "🎬 草稿:"]),
    ("demucs", "人声分离 + 音频提取", 1,
     ["人声分离 (demucs)", "🎬 先从视频提取音频"]),
    ("presets_cut", "预设合并 + 裁剪", 27,
     ["加预设:", "[6] 裁剪 ", "→ 裁剪后"]),
    ("asr", "识别字幕 + 音频提取", 28,
     ["提取音频 → 识别字幕 → 翻译", "逐段识别", "✅ 提取到:"]),
    ("translate", "翻译字幕", 44,
     ["翻译全链失败", "翻译修复轮"]),
    ("cleanup", "隐藏中文字幕 + VAD 门控", 85,
     ["[10] 隐藏中文字幕", "[10.2] VAD"]),
    ("verify", "终检 + 残缺集补翻 + 帧对齐", 88,
     ["字幕/音频终检", "终检通过", "[10.8]", "📐 帧对齐", "帧对齐:"]),
    ("export", "导出（含多账号）", 90,
     ["[11] 导出", "后台导出 →", "多账号串行导出"]),
]

# UI 自动剪辑链路（ui_pipeline）阶段与串流不同：按 STEP_ORDER 的步骤名单独建表，
# 避免两条链路的同名片段互相误匹配（如 [1] 预设合并 是 UI 的步骤、串流里没有）。
UI_STAGES = [
    ("precheck", "校准初检", 0, ["[P] 校准初检"]),
    ("init_draft", "初始化草稿", 2, ["[0] 初始化草稿"]),
    ("presets", "预设合并", 10, ["[1] 预设合并"]),
    ("cut_timeline", "时间线裁剪", 18, ["[2] 时间线裁剪"]),
    ("vocal", "人声分离", 25, ["[3] 人声分离"]),
    ("asr", "识别翻译", 40, ["[4] 识别+翻译字幕"]),
    ("finalize", "收尾终检", 75, ["[5] 分离音频+收尾+终检"]),
    ("export", "导出", 90, ["[6] 导出 MP4"]),
]
_STAGE_BY_KEY = {s[0]: s for s in STAGES}
_UI_STAGE_BY_KEY = {s[0]: s for s in UI_STAGES}


def stages_for(mode):
    """按链路返回阶段表：UI 自动剪辑与串流各自一套。"""
    return UI_STAGES if mode == "ui" else STAGES


_DRAFT_PATTERNS = [
    re.compile(r"单草稿串流:.*?→\s*(.+?)\s*$"),
    re.compile(r"暂存区构建草稿:\s*(.+?)\s*$"),
    re.compile(r"🎬 草稿:\s*(.+?)\s*$"),
]
# 串流建稿：`🎬 往已有草稿注入 N 个视频:` 给总数，每行 `📼 ...` 表示一集注入完成
# （注入前会按需转封装成 __jy_norm__.mp4，这是整季最耗时的一段）。
_INJECT_TOTAL_RE = re.compile(r"🎬 往已有草稿注入\s*(\d+)\s*个视频")
_EXPORT_PATH_RE = re.compile(r"后台导出 →\s*(.+?)\s*$")
# ── 多账号（--profile a,b）日志识别 ──
_CLONE_OK_RE = re.compile(r"账号预设草稿就绪:\s*(.+?)\s*（(.+?)）")
_CLONE_FAIL_RE = re.compile(r"克隆账号预设草稿失败（(.+?)）:\s*(.*)$")
_SEQ_EXPORT_RE = re.compile(r"串行导出\s*(\d+)/(\d+):\s*(.+?)\s*→\s*(.+?)\s*$")
_SEQ_FAIL_LIST_RE = re.compile(r"以下账号草稿导出失败:\s*(.+?)\s*$")
_EXPORT_EXC_RE = re.compile(r"导出异常:\s*(.+?):\s*(.*)$")
_MISSING_MP4_RE = re.compile(r"成品未落盘:\s*(.+?)\s*$")


def _is_failure_semantic_line(line):
    """该行是否属于「失败语义」（成功终态时应被清除的中间噪音）。

    成功终态仍挂着 error_line 时，只有失败语义的行才是噪音（前端会当失败读）；
    「导出超时（>120min），不阻塞继续」「封面回退」「降级」「warn」这类是降级/
    回退证据，抹掉等于销毁现场 —— 这类行改存 notice_line（2026-12-18 修正）。
    """
    s = str(line or "")
    if not s:
        return False
    low = s.lower()
    return ("❌" in s or "失败" in s or "traceback" in low
            or "error:" in low or "异常" in s)


def _error_score(line):
    """错误行优先级：校验/阻断类 > 异常类 > 普通 ❌ 汇总行。"""
    s = str(line or "")
    if not s:
        return 0
    # [vc-asr]/[vc-tr] 的「<引擎> 失败:」是可恢复的逐引擎降级噪音
    # （剪映云 403 后由 bijian / 本地 ASR 接住）；终态失败走
    # 「✗ ASR 全链失败」，不含此前缀，故直接降权，避免盖住真正根因。
    if "[vc-asr]" in s or "[vc-tr]" in s:
        return 0
    if "未通过" in s or "⛔" in s:
        return 3
    if ("traceback" in s.lower() or "[错误]" in s or "✗" in s
            or "失败:" in s):
        return 2
    if "❌" in s:
        return 1
    return 0


def _failure_line_info(line):
    """从一行失败文本提取 (信息量分, 根因类)。

    统一口径，供三处共用：
      1) _derive_failure_reason 从日志尾部挑最有信息量的根因行；
      2) _finalize 决定是否用根因行覆盖实时 tailing 写入的泛泛 error_line；
      3) _finalize 把 error_class 从泛泛的 subprocess_exit_nonzero 细化到具体类。
    信息量越大越像真实根因（可操作）；泛泛汇总行（停止 pipeline/部分失败/子任务结束）
    降权，绝不优先于具体根因。
    """
    s = str(line or "")
    if not s:
        return 0, None
    low = s.lower()
    score = 0
    cls = None
    # 噪声行：堆栈头/栈帧/波浪线本身不含任何可操作信息，绝不能当根因展示
    # （此前 "traceback" 被加 4 分，导致前端把 "Traceback (most recent call last):" 当失败原因）。
    if (re.match(r'^\s*Traceback \(most recent call last\)', s)
            or re.match(r'^\s*File "[^"]*", line \d+', s)
            or re.match(r'^\s*\^+\s*$', s)):
        return 0, None
    # 可操作硬信息：产物数/大小/判据/堆栈 → 高分
    if re.search(r"\d+/\d+|\d+\s*MB|\d+\s*个文件|\d+MB", s) or "判据" in s or "产物" in s:
        score += 4
    # 异常末行（`XxxError: message`）：最常见、最可信的根因行，取其消息与异常类
    m_exc = re.match(
        r'^\s*(?:[\w.]+\.)?([A-Za-z_]\w*(?:Error|Exception|TimeoutExpired))\s*:\s*(\S.*)$', s)
    exc_name = None
    cls_forced = None
    if m_exc:
        exc_name = m_exc.group(1)
        score += 6
        # 异常类名比消息关键词更可靠（消息可能被截断或不含关键词）
        cls_forced = {
            'CalibLayoutMismatchError': 'layout_drift',
            'JianyingHungError': 'jianying_crash',
            'TimeoutExpired': 'step_timeout',
            'TimeoutError': 'step_timeout',
        }.get(exc_name)
    # 根因类关键词（按优先级，先命中先定类）
    if any(k in s for k in ("崩溃", "窗口消失", "窗口已消失", "进程已退出", "假死", "未响应")):
        score += 5
        cls = "jianying_crash"
    elif any(k in s for k in ("漂移", "dx=", "锚点", "布局自检", "坐标偏")):
        score += 5
        cls = "layout_drift"
    elif any(k in s for k in ("产物超时", "产物停滞", "未满足 30s", "分离产物", "产物连续无增长")):
        score += 4
        cls = "vocal_artifact_stall"
    elif "uia_unresponsive" in low or ("UIA" in s and "无响应" in s):
        # 剪映在忙（大草稿全量扫描）导致 UIA 连不上——不是崩溃、也不是没点上
        score += 4
        cls = "uia_unresponsive"
    elif any(k in s for k in ("未通过", "校验未过", "verify", "门禁", "质检")):
        score += 3
        cls = "verify_failed"
    elif "超时" in s or "timeout" in low:
        score += 3
        cls = cls or "step_timeout"
    elif any(k in low for k in ("traceback", "exception", "error", "[错误]")):
        score += 3
        cls = cls or "pipeline_exception"
    elif any(k in s for k in ("找不到", "不存在", "未找到", "未发现")):
        score += 2
        cls = cls or "artifact_missing"
    elif "失败" in s:
        score += 1
    if cls_forced:
        cls = cls_forced
    # 泛泛汇总行：降权
    if any(g in s for g in ("停止 pipeline", "部分失败", "子任务结束", "失败，停止")):
        score -= 3
    return score, cls


def _export_percent(index, total, frac=0.0):
    """串行导出阶段的全局进度：90→99 按账号数均分，绝不回退。"""
    if not total or total <= 1:
        return 90
    frac = max(0.0, min(1.0, float(frac or 0)))
    pct = 90 + 10.0 * ((max(1, index) - 1) + frac) / total
    return max(90, min(99, int(round(pct))))


# `_progress.json` 的 stage → 计时表里的中文阶段名（只用于有 done/total 的阶段）
_HIST_STAGE_KEY = {
    "demucs": ("人声分离",),
    "asr_translate": ("ASR", "翻译"),
}
_TIMING_HISTORY = {}


def _hist_per_ep(workdir, stage, max_runs=3):
    """从 `<workdir>/_timings.jsonl` 最近 N 条记录估当前阶段的每集耗时。

    只读、无样本返回 None；文件按 mtime 缓存解析结果，避免每秒重读。
    """
    keys = _HIST_STAGE_KEY.get(stage) or ()
    if not keys or not workdir:
        return None
    path = os.path.join(workdir, "_timings.jsonl")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    cached = _TIMING_HISTORY.get(path)
    if not cached or cached[0] != mt:
        rows = []
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            return None
        cached = (mt, rows[-max_runs:])
        _TIMING_HISTORY[path] = cached
    vals = []
    for rec in cached[1]:
        stages = rec.get("stages") if isinstance(rec, dict) else None
        if not isinstance(stages, dict):
            continue
        secs, count = 0.0, 0
        for k in keys:
            ent = stages.get(k) or {}
            secs += float(ent.get("total_s") or 0)
            count = max(count, int(ent.get("count") or 0))
        if secs > 0 and count > 0:
            vals.append(secs / count)
    if not vals:
        return None
    vals.sort()
    return vals[len(vals) // 2]


def _new_accounts(profiles, draft):
    """多账号运行记录：每个预设组一行，顺序即导出顺序。"""
    return [{"profile": p, "draft": draft if i == 0 else None, "status": "pending",
             "artifact": None, "export_s": None, "reason": None}
            for i, p in enumerate(profiles)]


def _account_by(run, profile=None, draft=None, artifact=None):
    for a in run.get("accounts") or []:
        if profile and a.get("profile") == profile:
            return a
        if draft and a.get("draft") == draft:
            return a
        if artifact and a.get("artifact") == artifact:
            return a
    return None


def _export_view(prog):
    return {"status": prog.get("status"),
            "percent_value": prog.get("percent_value"),
            "rate_mbps": prog.get("rate_mbps"),
            "eta_s": prog.get("eta_s"),
            "phase": prog.get("phase"),
            "exported_mb": prog.get("exported_mb"),
            "total_mb": prog.get("total_mb")}


def _mb_text(mb):
    """体积文案：>=1GB 用 GB，其余 MB。"""
    if not mb:
        return "0 MB"
    return f"{mb / 1024:.2f} GB" if mb >= 1024 else f"{round(mb)} MB"


def _loads(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _norm_profiles(payload):
    """预设组列表：去重保序、归一化 presets_ 前缀，顺序即账号顺序。

    payload["profiles"]（前端多选，列表）优先，兼容旧的 payload["profile"]（逗号串）。
    """
    raw = payload.get("profiles")
    if raw in (None, ""):
        raw = payload.get("profile")
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,;，；\s]+", str(raw or ""))
    out = []
    for item in items:
        name = str(item or "").strip()
        if name.lower().startswith("presets_"):
            name = name[len("presets_"):].strip()
        name = name.lower()
        if name and name not in out:
            out.append(name)
    return out


class RerunConflictError(ValueError):
    """已有同源重跑在排队/运行中，拒绝重复提交。"""

    def __init__(self, message, conflict_run_id=None, position=0, running=False):
        super().__init__(message)
        self.conflict_run_id = conflict_run_id
        self.position = position
        self.running = running


class Runner:
    # 过期数据清理：文件（日志/截图/workdir）留 30 天，runs.jsonl 记录留 90 天；
    # 自动清理需记录总数超过 _PURGE_MIN_RECORDS 才触发（数量少时保留历史），
    # 且节流 24h 一次（进程级），不引入调度器。手动按钮不受数量门槛限制。
    _FILE_RETENTION_DAYS = 30
    _RECORD_RETENTION_DAYS = 90
    _PURGE_MIN_RECORDS = 500
    _PURGE_INTERVAL = 86400.0
    _last_purge_ts = 0.0
    _purge_lock = threading.Lock()

    def __init__(self):
        self._lock = threading.RLock()
        self._current = None
        self._queue = queue.Queue()
        self._pending = []  # 已提交但尚未开始执行的 run（FIFO，含即将执行的队首）
        self._worker = None
        self._proc = None
        self._stop_requested = False
        # 仅 v2 调度异常使用：子进程停止未确认时，任何排队/新任务都不得再 spawn。
        self._queue_halted = False
        self._queue_halted_reason = ""
        # Console 重启时对撞孤儿记录：running/queued 但进程已死 → 标失败；
        # running 且进程仍活 → 续跑日志（任务本身不中断）。
        try:
            self._reconcile()
        except Exception:
            pass
        # 启动时顺手清一次过期数据（节流控制频率，不会每次启动都重扫）
        try:
            Runner.maybe_purge_old()
        except Exception:
            pass

    # ── 参数校验 / 命令构造 ──────────────────────────────────────────
    @staticmethod
    def normalize(payload):
        if not isinstance(payload, dict):
            raise ValueError("参数格式错误")
        # v2 多剧批量剪辑：先走冻结的结构契约，再做路径/选剧/预设等运行时物化。
        sv = payload.get("schema_version")
        if sv == 2 or "jobs" in payload:
            return Runner._normalize_v2(payload)
        if sv not in (None, 1):
            raise ValueError(f"不支持的 schema_version: {sv!r}")
        mode = payload.get("mode") or "batch"
        if mode not in ("batch", "ui"):
            raise ValueError("mode 只能是 batch 或 ui")
        series = paths.check(payload.get("series_dir"), kind="dir")
        sel = payload.get("selection") or {"mode": "all"}
        sel_mode = sel.get("mode") or "all"
        if sel_mode not in ("range", "first", "all"):
            raise ValueError("选集方式非法")
        sel_norm = {"mode": sel_mode}
        if sel_mode == "range":
            a, b = int(sel.get("from") or 0), int(sel.get("to") or 0)
            if a < 1 or b < a:
                raise ValueError("集数区间非法")
            sel_norm.update({"from": a, "to": b})
        elif sel_mode == "first":
            n = int(sel.get("n") or 0)
            if n < 1:
                raise ValueError("前 N 集必须是正整数")
            sel_norm["n"] = n

        cut = payload.get("cut")
        if cut in (None, ""):
            cut = None
        else:
            try:
                cut = float(cut)
            except (TypeError, ValueError):
                raise ValueError("裁剪秒数必须是数字")
            if cut != cut:  # NaN
                raise ValueError("裁剪秒数必须是数字")
            if cut < 0:
                raise ValueError("裁剪秒数不能为负")
            if cut > 3600:
                raise ValueError("裁剪秒数应在 0–3600 秒之间")
            cut = round(cut, 3)
            if cut == 0:
                cut = None  # 0 = 不裁剪：命令行不出现 --cut
        cover = (payload.get("cover_image") or "").strip()
        if cover:
            cover = paths.check(cover, kind="file")
        cover_source = ("upload" if cover and paths.within(cover, paths.UPLOAD_DIR)
                        else "path" if cover else "auto")

        prefix = (payload.get("draft_prefix") or "").strip()
        if prefix and re.search(r'[<>:"/\\|?*]', prefix):
            raise ValueError("草稿前缀含非法字符")

        retries = int(payload.get("retries") if payload.get("retries") not in (None, "")
                      else 2)
        if not 0 <= retries <= 5:
            raise ValueError("重试次数应在 0–5")
        raw_to = payload.get("export_timeout")
        timeout = None if raw_to in (None, "") else float(raw_to)
        if timeout is not None and not 1 <= timeout <= 600:
            raise ValueError("导出超时应在 1–600 分钟")
        delay = payload.get("delay")
        delay = None if delay in (None, "") else float(delay)
        if delay is not None and delay < 0:
            raise ValueError("间隔秒数不能为负")

        profiles = _norm_profiles(payload)
        resolution = payload.get("export_resolution") or None
        if resolution and resolution not in ("480P", "720P", "1080P", "2K", "4K"):
            raise ValueError("导出分辨率非法")
        vocal = payload.get("vocal_mode") or "none"
        if vocal not in ("none", "vocal", "background"):
            raise ValueError("人声模式非法")
        cb = str(payload.get("cover_fallback") or "").strip().lower()
        cover_fallback = "source" if cb in ("1", "true", "source", "yes", "on") else "abort"

        return {
            "mode": mode, "series_dir": series, "selection": sel_norm,
            "cut": cut, "cover_image": cover, "cover_source": cover_source,
            "profiles": profiles,
            "profile": profiles[0] if profiles else "",
            "cover_fallback": cover_fallback,
            "export": bool(payload.get("export", True)),
            "draft_prefix": prefix, "retries": retries,
            "export_timeout": timeout, "delay": delay,
            "export_resolution": resolution if mode == "ui" else None,
            "vocal_mode": vocal if mode == "ui" else "none",
            "normalize": bool(payload.get("normalize")) if mode == "ui" else False,
            # 英文字幕位置对齐串流：默认开启，仅 UI 剪辑模式生效
            "subtitle_align": bool(payload.get("subtitle_align", True)) if mode == "ui" else True,
            # 封面兜底：默认关闭（只认 cover_job 契约图 / 封面.*，无则抽帧）；UI 与串流均支持
            "cover_any_image": bool(payload.get("cover_any_image")),
        }

    @staticmethod
    def _default_profile():
        path = os.path.join(paths.REPO, "pipeline", "presets.json")
        try:
            with open(path, encoding="utf-8") as f:
                raw = (json.load(f).get("default_preset_profile") or "")
        except (OSError, ValueError):
            return ""
        profiles = _norm_profiles({"profiles": [raw]}) if raw else []
        return profiles[0] if profiles else ""

    @staticmethod
    def _preset_text(profiles):
        """只提取业务预设名与透明度，不回显 presets.json 的其他配置。"""
        path = os.path.join(paths.REPO, "pipeline", "presets.json")
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError) as e:
            return f"配置读取失败：{e}"
        groups = list(profiles or [])
        if not groups:
            groups = [cfg.get("default_preset_profile") or ""]
        parts = []
        for profile in groups:
            name = str(profile or "").strip()
            if name.lower().startswith("presets_"):
                name = name[len("presets_"):]
            key = f"presets_{name}" if name else "presets"
            items = None
            for k, value in cfg.items():
                if isinstance(k, str) and k.lower() == key.lower():
                    items = value
                    break
            if items is None:
                if not name and not groups[0]:
                    return "自动发现 pipeline_*（建稿时解析）"
                parts.append(f"{key}=<未配置>")
                continue
            presets = []
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                label = str(item["name"])
                if item.get("alpha") is not None:
                    label += f"(alpha={item['alpha']})"
                presets.append(label)
            parts.append(f"{key}=" + ("、".join(presets) if presets else "<空组>"))
        return "；".join(parts)

    @staticmethod
    def _auto_series_cover(series, profile):
        key = str(profile or "").strip().lower()
        if key.startswith("presets_"):
            key = key[len("presets_"):]
        if key and key not in ("a", "base"):
            found = jm.resolve_profile_cover(os.path.join(series, "cover_job"), profile)
            if found:
                return found
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            found = os.path.join(series, "cover_job", "04_covers", f"cover_04_vertical{ext}")
            if os.path.isfile(found):
                return found
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            found = os.path.join(series, f"封面{ext}")
            if os.path.isfile(found):
                return found
        return None

    @staticmethod
    def _cover_plan(series, versions):
        plan = []
        for index, version in enumerate(versions):
            profile = version["profile"]
            explicit = version["cover_image"]
            if explicit:
                detail = explicit
            elif index == 0:
                detail = Runner._auto_series_cover(series, profile) or "自动封面：首集视频抽帧"
            else:
                found = jm.resolve_profile_cover(os.path.join(series, "cover_job"), profile)
                if found:
                    detail = found
                elif version["cover_fallback"] == "source":
                    detail = "组封面缺失：复用源草稿封面"
                else:
                    detail = "组封面缺失：源草稿主轨视频抽帧，失败则中止"
            plan.append({"profile": profile, "source": "explicit" if explicit else "auto",
                         "cover_fallback": version["cover_fallback"], "detail": detail})
        return plan

    @staticmethod
    def _execution_plan_lines(params):
        """确认弹窗、dry-run 与运行日志共用的最终参数摘要。"""
        cut = params.get("cut")
        lines = [f"裁剪：{f'裁掉开头 {float(cut):g} 秒' if cut is not None else '不裁剪（0）'}",
                 f"预设：{Runner._preset_text(params.get('profiles'))}"]
        cover_plan = params.get("cover_plan") or []
        if len(cover_plan) == 1:
            cover_line = f"封面：{cover_plan[0]['detail']}"
        elif cover_plan:
            cover_line = "封面：" + "；".join(
                f"{c['profile'] or '默认'}={c['detail']}" for c in cover_plan)
        else:
            cover_line = ""
        if params.get("mode") != "ui":
            if cover_line:
                lines.append(cover_line)
            return lines
        vocal = {"none": "不处理", "vocal": "仅保留人声", "background": "仅保留背景声"}
        normalize = "开启 HEVC → H.264" if params.get("normalize") else "关闭"
        lines.append(f"视频处理：转码={normalize}；人声={vocal.get(params.get('vocal_mode'), '不处理')}；"
                     f"英文字幕位置对齐={'开启' if params.get('subtitle_align', True) else '关闭'}")
        if cover_line:
            lines.append(cover_line)
        lines.append(f"导出：{'开启' if params.get('export', True) else '关闭'}；"
                     f"分辨率={params.get('export_resolution') or '跟随草稿'}；"
                     f"目录={params.get('export_dir') or 'presets.json 默认'}")
        return lines

    @staticmethod
    def _normalize_v2(payload):
        contract = batch_contract.validate_v2_request(payload)
        mode = contract["mode"]
        raw_jobs = payload.get("jobs") or []
        defaults = contract.get("defaults")
        for i, job in enumerate(contract["jobs"]):
            raw = raw_jobs[i]
            # 批量默认值只在物化时显式复制；执行期不再读取 defaults。
            if defaults:
                for key, value in defaults.items():
                    if key not in raw:
                        job[key] = copy.deepcopy(value)
            versions = job["versions"]
            if not versions[0]["profile"]:
                versions[0]["profile"] = Runner._default_profile()
            if len(versions) > 1 and not versions[0]["profile"]:
                raise batch_contract.BatchContractError(
                    "missing_default_profile",
                    "首组使用默认预设且有克隆版时，必须在 presets.json 配置 default_preset_profile",
                    i, "versions[0].profile")
            profiles = [v["profile"] for v in versions if v["profile"]]
            if len(profiles) != len(set(profiles)):
                raise batch_contract.BatchContractError(
                    "duplicate_version_profile", "默认首组解析后与克隆版预设组重复",
                    i, "versions")
            clones = versions[1:]
            if len({v["cover_fallback"] for v in clones}) > 1:
                raise batch_contract.BatchContractError(
                    "inconsistent_cover_fallback",
                    "同一剧的克隆版 cover_fallback 必须一致；当前底层只支持一个全局回退策略",
                    i, "versions")
            try:
                series = paths.check(job["series_dir"], kind="dir")
            except ValueError as e:
                raise batch_contract.BatchContractError(
                    "bad_series_dir", str(e), i, "series_dir") from e
            for vi, version in enumerate(versions):
                if version["cover_image"]:
                    try:
                        version["cover_image"] = paths.check(version["cover_image"], kind="file")
                    except ValueError as e:
                        raise batch_contract.BatchContractError(
                            "bad_cover_image", str(e), i, f"versions[{vi}].cover_image") from e
            export_dir = job["export"].get("dir") or ""
            if export_dir:
                try:
                    export_dir = paths.check(export_dir, kind="dir")
                except ValueError as e:
                    raise batch_contract.BatchContractError(
                        "bad_export_dir", str(e), i, "export.dir") from e
                job["export"]["dir"] = export_dir
            try:
                episodes, _idxs = status.select_episodes(series, job["selection"])
            except ValueError as e:
                raise batch_contract.BatchContractError(
                    "bad_selection", str(e), i, "selection") from e
            if not episodes:
                raise batch_contract.BatchContractError(
                    "empty_selection", "选区没有匹配到视频", i, "selection")
            job["series_dir"] = series
            first = versions[0]
            cover = first["cover_image"]
            # UI 剪辑任务留空 = 走 presets.json 的 export_dir（与「仅导出」同一约定），
            # 否则成品会落在批次 workdir 里，和导出根不一致。
            ui_export_dir = export_dir or (Runner._presets_export_dir() if mode == "ui" else None)
            params = {
                "mode": mode, "series_dir": series, "selection": job["selection"],
                "cut": job["cut"], "cover_image": cover,
                "cover_source": ("upload" if cover and paths.within(cover, paths.UPLOAD_DIR)
                                 else "path" if cover else "auto"),
                "profiles": profiles, "profile": profiles[0] if profiles else "",
                "version_covers": {v["profile"]: v["cover_image"] for v in clones
                                   if v["cover_image"]},
                # 底层是全局 fallback；首组只决定自己的封面，克隆组使用统一的克隆策略。
                "cover_fallback": clones[0]["cover_fallback"] if clones else first["cover_fallback"],
                "export": job["export"]["enabled"],
                "export_verify": job["export"]["verify"],
                "export_dir": ui_export_dir or None,
                "draft_prefix": job["draft_prefix"],
                "retries": job["export"]["retries"],
                "export_timeout": job["export"]["timeout_min"],
                "delay": job["export"]["delay_s"],
                "export_resolution": job["export"]["resolution"] if mode == "ui" else None,
                "vocal_mode": (job["ui"] or {}).get("vocal_mode", "none") if mode == "ui" else "none",
                "normalize": bool((job["ui"] or {}).get("normalize")) if mode == "ui" else False,
                "subtitle_align": bool((job["ui"] or {}).get("subtitle_align", True)) if mode == "ui" else True,
                "cover_any_image": False,
                "v2": True,
            }
            params["cover_plan"] = Runner._cover_plan(series, versions)
            cmd, draft = Runner.build_command(params)
            job["params"] = params
            job["preview"] = {
                "cmd": subprocess.list2cmdline(cmd), "draft_name": draft or None,
                "episode_count": len(episodes), "version_count": len(versions),
                "export_count": len(versions) if params["export"] else 0,
                "cover_plan": params["cover_plan"],
            }
            job["preview"]["plan_lines"] = Runner._execution_plan_lines(params)
        return contract

    @staticmethod
    def build_command(params, run_id=None, workdir=None):
        repo = paths.REPO
        series = params["series_dir"]
        sel = params["selection"]
        prefix = params["draft_prefix"] or os.path.basename(series.rstrip("\\/"))

        if params["mode"] == "batch":
            workdir = workdir or os.path.join(paths.WORK_ROOT, run_id or "preview")
            cmd = [sys.executable, "-u", os.path.join(repo, "pipeline", "batch_runner.py"), series,
                   "--workdir", workdir, "--register-artifacts"]
            if sel["mode"] == "range":
                cmd += ["--only", f"{sel['from']}..{sel['to']}"]
            elif sel["mode"] == "first":
                cmd += ["--limit", str(sel["n"])]
            if params["cut"] is not None:
                cmd += ["--cut", str(params["cut"])]
            if params["cover_image"]:
                cmd += ["--cover-image", params["cover_image"]]
            if params.get("cover_any_image"):
                cmd += ["--cover-any-image"]
            if params["profiles"]:
                cmd += ["--profile", ",".join(params["profiles"])]
            if params.get("cover_fallback") == "source" and len(params["profiles"]) > 1:
                cmd += ["--cover-fallback", "source"]
            for profile, cover in (params.get("version_covers") or {}).items():
                cmd += ["--version-cover", f"{profile}={cover}"]
            if params.get("v2") and params.get("export_dir"):
                cmd += ["--export-dir", params["export_dir"]]
            if not params["export"]:
                cmd += ["--no-export"]
            if params.get("v2") and not params.get("export_verify", True):
                cmd += ["--no-verify"]
            cmd += ["--retries", str(params["retries"])]
            if params.get("export_timeout") is not None:
                cmd += ["--export-timeout", str(params["export_timeout"])]
            if params["draft_prefix"]:
                cmd += ["--draft-prefix", params["draft_prefix"]]
            if params["delay"] is not None:
                cmd += ["--delay", str(params["delay"])]
            cmd += ["--no-watch"]
            return cmd, ""

        # UI 自动剪辑链路
        eps, idxs = status.select_episodes(series, sel)
        if not eps:
            raise ValueError("选区没有匹配到视频")
        draft = status.derive_draft_name(prefix, eps)
        workdir = workdir or os.path.join(paths.WORK_ROOT, run_id or "preview")
        cmd = [sys.executable, "-u", os.path.join(repo, "pipeline_ui", "ui_pipeline.py"),
               "--workdir", workdir, "--video-dir", series, "--draft-name", draft,
               "--vocal-mode", params["vocal_mode"]]
        if params["export_resolution"]:
            cmd += ["--export-resolution", params["export_resolution"]]
        if params["normalize"]:
            cmd += ["--normalize"]
        if not params.get("subtitle_align", True):
            cmd += ["--no-subtitle-align"]
        if params["cut"] is not None:
            cmd += ["--cut", str(params["cut"])]
        if params["cover_image"]:
            cmd += ["--cover-image", params["cover_image"]]
        if params.get("cover_any_image"):
            cmd += ["--cover-any-image"]
        if params["profiles"]:
            cmd += ["--profile", params["profiles"][0]]
            if len(params["profiles"]) > 1:
                # 多账号：首组剪完后复用草稿，只换预设层串行导出（不重跑 UI 步骤）
                cmd += ["--extra-profiles", ",".join(params["profiles"][1:])]
                if params.get("cover_fallback") == "source":
                    cmd += ["--cover-fallback", "source"]
        for profile, cover in (params.get("version_covers") or {}).items():
            cmd += ["--version-cover", f"{profile}={cover}"]
        if params.get("v2"):
            if params.get("export_dir"):
                cmd += ["--export-dir", params["export_dir"]]
            if params.get("export_timeout") is not None:
                cmd += ["--export-timeout", str(params["export_timeout"])]
            cmd += ["--retries", str(params["retries"])]
            if not params["export"]:
                cmd += ["--no-export"]
            # UI 链路本身没有 watcher；该显式开关用于统一批次命令契约。
            cmd += ["--no-watch"]
        if sel["mode"] == "range":
            cmd += ["--video-range", f"{idxs[0]}-{idxs[-1]}"]
        elif sel["mode"] == "first":
            cmd += ["--limit", str(sel["n"])]
        return cmd, draft

    @staticmethod
    def preview(payload):
        params = Runner.normalize(payload)
        if params.get("schema_version") == 2:
            return {"schema_version": 2, "mode": params["mode"],
                    "defaults": params.get("defaults"), "job_total": len(params["jobs"]),
                    "jobs": [{"sequence": i + 1, "series_dir": j["series_dir"],
                              "selection": j["selection"], "versions": j["versions"],
                              "export": j["export"], **j["preview"]}
                             for i, j in enumerate(params["jobs"])]}
        cmd, draft = Runner.build_command(params)
        return {"cmd": subprocess.list2cmdline(cmd), "draft_name": draft,
                "mode": params["mode"], "profiles": params["profiles"]}

    # ── 启动 / 停止 ─────────────────────────────────────────────────
    def _enqueue(self, run):
        """提交任务：空闲则立即成为当前任务，忙则按 FIFO 排队。

        先落盘 queued 记录再入内存队列，避免极快启动时 running 记录被后写的
        queued 行覆盖（runs.jsonl 以最后一条为准）。
        """
        with self._lock:
            if self._queue_halted:
                raise ValueError(self._queue_halted_reason
                                 or "上一批次子进程停止状态未确认，已阻断队列；请重启 Console")
            busy = bool(self._current
                        and self._current.get("status") in ("queued", "running")
                        and self._current.get("id") != run.get("id"))
            if not busy:
                self._current = run
                self._stop_requested = False
            self._pending.append(run)
            self._record(run)
            self._queue.put(run)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._loop, name="runner",
                                                daemon=True)
                self._worker.start()
            position = 0
            for i, p in enumerate(self._pending):
                if p.get("id") == run.get("id"):
                    position = i + 1
                    break
        snap = self.snapshot()
        snap["submitted"] = run.get("id")
        snap["queued_position"] = position if busy else 0
        return snap

    @staticmethod
    def _make_run(params, run_id, workdir=None):
        workdir = workdir or os.path.join(paths.WORK_ROOT, run_id)
        cmd, draft = Runner.build_command(params, run_id, workdir=workdir)
        return {
            "id": run_id, "status": "queued", "mode": params["mode"],
            "series_dir": params["series_dir"], "params": params,
            "cover_source": params.get("cover_source", "auto"),
            "cover_image": params.get("cover_image"),
            "cover_any_image": params.get("cover_any_image", False),
            "draft_name": draft or None, "stage": None, "percent": None,
            "progress_basis": "无估算", "error_class": None, "error_line": None,
            "exit_code": None, "started_at": None, "ended_at": None,
            "queued_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "log_path": os.path.join(paths.LOG_DIR, f"{run_id}.log"),
            "workdir": workdir,
            "cmd": subprocess.list2cmdline(cmd), "artifact": None,
            "last_line": "", "stop_requested": False,
            "accounts": (_new_accounts(params["profiles"], draft)
                         if len(params["profiles"]) > 1 else []),
            "account_total": len(params["profiles"]) if len(params["profiles"]) > 1 else 0,
            "account_index": 0, "outcome": None,
            "cleaned_drafts": [],
        }

    def _start_batch(self, params, rerun_of=None, rerun_target_job_ids=None):
        batch_id = time.strftime("%Y%m%d-%H%M%S") + "-b" + uuid.uuid4().hex[:4]
        jobs = []
        for i, job in enumerate(params["jobs"]):
            child_id = f"{batch_id}-j{i + 1:02d}"
            child_workdir = os.path.join(paths.WORK_ROOT, batch_id, "jobs", child_id)
            child = self._make_run(job["params"], child_id, workdir=child_workdir)
            child.update({
                "kind": "job", "job_id": child_id, "parent_run_id": batch_id,
                "sequence": i + 1, "not_started": True,
                "title": f"{i + 1:02d} · {os.path.basename(child['series_dir'].rstrip(chr(92) + '/'))}",
                "versions": copy.deepcopy(job["versions"]),
                "cleanup_manifest_path": os.path.join(
                    child["workdir"], _cleanup_manifest.MANIFEST_NAME),
            })
            jobs.append(child)
        run = {
            "id": batch_id, "schema_version": 2, "kind": "batch",
            "status": "queued", "mode": params["mode"], "series_dir": None,
            "params": params, "jobs": jobs, "job_total": len(jobs), "job_finished": 0,
            "current_job_id": None, "stage": None, "percent": 0,
            "progress": {"percent": 0, "job_total": len(jobs), "job_finished": 0},
            "progress_basis": "按子任务折算", "error_class": None, "error_line": None,
            "exit_code": None, "started_at": None, "ended_at": None,
            "queued_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "log_path": os.path.join(paths.LOG_DIR, f"{batch_id}.log"),
            "workdir": os.path.join(paths.WORK_ROOT, batch_id),
            "cmd": "", "artifact": None, "last_line": "", "stop_requested": False,
            "accounts": [], "account_total": 0, "account_index": 0,
            "outcome": None, "cleaned_drafts": [],
        }
        if rerun_of:
            run["rerun_of"] = rerun_of
            if rerun_target_job_ids:
                run["rerun_target_job_ids"] = list(rerun_target_job_ids)
        return self._enqueue(run)

    def start(self, payload):
        params = self.normalize(payload)
        if params.get("schema_version") == 2:
            return self._start_batch(params)
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        return self._enqueue(self._make_run(params, run_id))

    def _active_rerun_conflict(self, rerun_of, target_job_ids):
        """若已有排队/运行中的同源重跑覆盖了相同目标，返回 (run_id, position, running)。

        position=0 表示正在运行；>=1 表示排队位次。target_job_ids 为空表示整批重跑，
        与任何同源活跃重跑都视为冲突。
        """
        with self._lock:
            cur = self._current
            cur_active = bool(cur and cur.get("status") in ("queued", "running"))
            pending = list(self._pending)

        target_set = set(target_job_ids or [])

        def _conflict(r):
            if r.get("rerun_of") != rerun_of:
                return False
            existing = set(r.get("rerun_target_job_ids") or [])
            return (not target_set) or (not existing) or bool(target_set & existing)

        if cur_active and _conflict(cur):
            running = cur.get("status") == "running"
            return (cur.get("id"), 0 if running else 1, running)
        for i, r in enumerate(pending, start=1):
            if _conflict(r):
                return (r.get("id"), i, False)
        return None

    def rerun(self, run_id, scope="all", job_id=None):
        rec = self.get_run(run_id)
        if not rec:
            raise ValueError("记录不存在")
        if scope not in ("all", "failed"):
            raise ValueError("scope 只能是 all 或 failed")
        params = rec.get("params") or {}
        if rec.get("schema_version") != 2:
            # v1 重跑保持原行为；scope=failed 是 v2 父子批次的新能力。
            if params.get("mode") == "export_only":
                return self.export_only(params)
            return self.start(params)
        source = copy.deepcopy(params)
        source["schema_version"] = 2
        rec_jobs = rec.get("jobs") or []
        target_job_ids = None
        if scope == "failed":
            selected = []
            target_job_ids = []
            source_jobs = source.get("jobs") or []
            want_job = (job_id or "").strip() or None
            for i, child in enumerate(rec_jobs):
                if child.get("status") not in ("failed", "stopped"):
                    continue
                if want_job and child.get("id") != want_job:
                    continue
                if i >= len(source_jobs):
                    continue
                selected.append(source_jobs[i])
                if child.get("id"):
                    target_job_ids.append(child.get("id"))
            if want_job and not selected:
                # 指定了子任务但没命中：要么 id 不存在，要么状态不是失败/停止
                hit = any(child.get("id") == want_job for child in rec_jobs)
                raise ValueError("该子任务不是失败/停止状态，无需重跑" if hit
                                 else "指定的子任务不存在")
            if not selected:
                raise ValueError("没有失败或停止的剧可重跑")
            source["jobs"] = selected
        else:
            target_job_ids = [c.get("id") for c in rec_jobs if c.get("id")]
        # 去重闸门：同源同目标已有重跑在排队/运行中 → 拒绝，避免重复排队刷屏。
        conflict = self._active_rerun_conflict(run_id, target_job_ids)
        if conflict:
            cid, pos, running = conflict
            where = "正在运行" if running else f"排队第 {pos} 位"
            raise RerunConflictError(
                f"该剧已有重跑任务{where}（{cid}），请勿重复提交；"
                "如需重跑请先停止该任务",
                conflict_run_id=cid, position=pos, running=running)
        normalized = self.normalize(source)
        return self._start_batch(normalized, rerun_of=run_id,
                                 rerun_target_job_ids=target_job_ids)

    # ── 仅导出：草稿已存在，跳过建稿 / 帧对齐 / 分镜图 ───────────────
    def export_only(self, payload):
        items = payload.get("items")
        if not items:
            name = (payload.get("draft_name") or "").strip()
            if not name:
                raise ValueError("缺少 draft_name 或 items")
            items = [{"draft": name, "profile": ""}]
        norm = []
        for it in items:
            if not isinstance(it, dict):
                raise ValueError("items 中存在非法项")
            draft = (it.get("draft") or "").strip()
            if not draft:
                raise ValueError("items 中存在空草稿名")
            profile = (it.get("profile") or "").strip()
            norm.append({"draft": draft, "profile": profile})
        draft_name = norm[0]["draft"]
        profiles = []
        for it in norm:
            if it["profile"] and it["profile"] not in profiles:
                profiles.append(it["profile"])
        # 导出预设模式：as_is = 原样一份；multi = 原样 + 各新预设各一份；
        # switch = 只导新预设一份（换预设导出）。空 = 兼容旧请求，按 items 原样执行。
        raw_mode = str(payload.get("export_mode") or "").strip().lower()
        export_mode = raw_mode if raw_mode in ("as_is", "multi", "switch") else ""
        if export_mode == "switch":
            by_draft = {}
            for it in norm:
                by_draft.setdefault(it["draft"], []).append(it["profile"])
            for _d, _ps in by_draft.items():
                if len(_ps) != 1 or not _ps[0]:
                    raise ValueError(f"换预设导出要求每个草稿只选 1 个预设：{_d}")
        elif export_mode == "as_is" and any(it["profile"] for it in norm):
            raise ValueError("原样导出不应携带预设组")
        # 组封面缺失时的兜底：source = 复用源草稿封面；否则抽帧/中止
        cb = str(payload.get("cover_fallback") or "").strip().lower()
        cover_fallback = "source" if cb in ("1", "true", "source", "yes", "on") else "abort"
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-e" + uuid.uuid4().hex[:4]
        # 读取默认 export_dir：series_runner 同路径约定 → 用 presets.json 里的 export_dir
        export_dir = payload.get("export_dir") or self._default_export_dir()
        raw_to = payload.get("export_timeout")
        timeout_min = None if raw_to in (None, "") else float(raw_to)
        run = {
            "id": run_id, "status": "queued", "mode": "export_only",
            "series_dir": payload.get("series_dir") or "",
            "params": {"export": True, "draft_name": draft_name,
                       "items": norm, "batch": len(norm) > 1,
                       "export_dir": export_dir, "export_timeout": timeout_min,
                       "profiles": profiles or ["default"],
                       "cover_fallback": cover_fallback,
                       "export_mode": export_mode,
                       "mode": "export_only"},
            "cover_source": "", "cover_image": "",
            "draft_name": draft_name,
            "stage": {"key": "export", "label": "导出", "percent": 0}, "percent": 0,
            "progress_basis": "串行导出", "error_class": None, "error_line": None,
            "exit_code": None, "started_at": None, "ended_at": None,
            "queued_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "log_path": os.path.join(paths.LOG_DIR, f"{run_id}.log"),
            "cmd": f"export_only(draft={draft_name})", "artifact": None,
            "last_line": "", "stop_requested": False,
            "accounts": [], "account_total": 0, "account_index": 0,
            "drafts": [{"draft": it["draft"], "profile": it["profile"],
                        "status": "pending", "percent_value": None,
                        "rate_mbps": None, "eta_s": None, "exported_mb": None,
                        "total_mb": None, "artifact": None, "seconds": None}
                       for it in norm],
            "outcome": None, "cleaned_drafts": [],
        }
        return self._enqueue(run)

    @staticmethod
    def _presets_export_dir():
        """presets.json 的 export_dir（成品导出根）。只读配置，不做存在性兜底：
        目录允许尚不存在（首次导出时创建）；配置缺失返回 None，由下层落 workdir。"""
        presets_path = os.path.join(paths.REPO, "pipeline", "presets.json")
        try:
            if os.path.isfile(presets_path):
                with open(presets_path, encoding="utf-8") as f:
                    ed = json.load(f).get("export_dir")
                if ed:
                    return ed
        except Exception:
            pass
        return None

    @staticmethod
    def _default_export_dir():
        """读 presets.json 的 export_dir 作为成品根；缺失才兜底 pipeline/_artifacts。

        配置了就用配置，允许目录尚不存在（导出时自动创建）—— 原先要求 isdir，
        换盘/新根时会静默导进仓库内 _artifacts，和「留空 = presets export_dir」不符。
        """
        presets_path = os.path.join(paths.REPO, "pipeline", "presets.json")
        try:
            if os.path.isfile(presets_path):
                with open(presets_path, encoding="utf-8") as f:
                    cfg = json.load(f)
                ed = cfg.get("export_dir")
                if ed:
                    return ed
        except Exception:
            pass
        return os.path.join(paths.REPO, "pipeline", "_artifacts")

    def _track_export_process(self, proc):
        """登记真实子进程；登记前收到停止时，登记后立即补杀进程树。"""
        with self._lock:
            self._proc = proc
            run = self._current
            stop_pending = bool(proc and run and run.get("stop_requested"))
        if stop_pending:
            self.stop()

    def stop(self):
        with self._lock:
            run = self._current
            proc = self._proc
            if not run or run["status"] not in ("queued", "running"):
                return {"stopped": False, "reason": "没有在跑的任务"}
            self._stop_requested = True
            run["stop_requested"] = True
            queued_batch = run.get("schema_version") == 2 and run.get("status") == "queued"
            pid = proc.pid if proc else (run.get("_pid") if run.get("schema_version") == 2 else None)
        if queued_batch:
            self._finalize_batch(run, stopped=True)
            return {"stopped": True, "pid": None}
        if pid:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=20,
                               creationflags=_NO_WINDOW)
            except Exception as e:
                return {"stopped": False, "reason": f"终止失败: {e}"}
        # 剪映用 createprocess + BREAKAWAY 启动，脱离父子进程树，上面的 taskkill /T
        # 杀不到它（见 _reap_leftover_children 注释）。不补杀的话剪映会继续在后台把
        # 导出生成完，停止形同虚设（现场：stop_requested 但 artifact 仍有值）。
        # 这里按镜像名强杀兜底；stop_jianying 内部先查 running()，没剪映则空转返回。
        try:
            import jianying_proc
            jianying_proc.stop_jianying(
                force=True,
                log_fn=lambda m: print(f"[runner][stop] {m}", flush=True))
        except Exception as e:
            print(f"[runner][stop] 强杀剪映失败（不影响已发出的停止）: {e}", flush=True)
        return {"stopped": True, "pid": pid}

    def _terminate_batch_process(self, pid):
        """v2 调度异常后的定向停止；命令成功且 PID 确认消失才允许队列继续。"""
        failure = None
        try:
            result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                    capture_output=True, timeout=20, creationflags=_NO_WINDOW)
            rc = getattr(result, "returncode", None)
            if rc != 0:
                failure = f"taskkill 返回码 {rc!r}"
        except Exception as e:
            failure = f"taskkill 异常: {e}"
        try:
            pid_state = status.pid_state(pid)
        except Exception as e:
            pid_state = "unknown"
            failure = f"{failure}；PID 检查异常: {e}" if failure else f"PID 检查异常: {e}"
        confirmed = failure is None and pid_state == "dead"
        if confirmed:
            return True
        detail = failure or f"PID 状态 {pid_state}"
        with self._lock:
            self._queue_halted = True
            self._queue_halted_reason = (
                f"上一批次子进程停止状态未确认（PID {pid}，{detail}），"
                "已阻断队列；请检查进程并重启 Console")
            current = self._current
        if current and current.get("schema_version") == 2:
            self._batch_log(current, self._queue_halted_reason)
        return False

    # ── 工作线程 ────────────────────────────────────────────────────
    def _loop(self):
        while True:
            run = self._queue.get()
            if run is None:
                return
            with self._lock:
                rid = run.get("id")
                self._pending = [p for p in self._pending if p.get("id") != rid]
                self._current = run
                self._stop_requested = False
                self._proc = None
                halted = self._queue_halted
                halt_reason = self._queue_halted_reason
            if halted:
                # 不确定旧子进程是否仍活着时，只落失败终态，绝不执行后续任务。
                reason = halt_reason or "上一批次子进程停止状态未确认，队列已阻断"
                if run.get("schema_version") == 2:
                    self._finalize_batch(run, scheduler_error=RuntimeError(reason))
                else:
                    with self._lock:
                        run["status"] = "failed"
                        run["outcome"] = "failed"
                        run["error_class"] = "process_stop_unconfirmed"
                        run["error_line"] = reason
                        run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        run["exit_code"] = -1
                    self._record(run)
                continue
            try:
                self._execute(run)
            except Exception as e:  # 兜底：不让线程死掉
                if run.get("schema_version") == 2:
                    self._finalize_batch(run, scheduler_error=e)
                else:
                    with self._lock:
                        run["status"] = "failed"
                        run["error_class"] = "runner_internal"
                        run["error_line"] = str(e)
                        run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    self._record(run)

    def _execute(self, run, _record_run=True):
        if run.get("schema_version") == 2:
            self._execute_batch(run)
            return
        # 排队阶段没有 proc 可杀；若已收到停止，必须在 spawn/import 之前直接收官。
        if run.get("stop_requested") or self._stop_requested:
            with self._lock:
                run["status"] = "stopped"
                run["outcome"] = "stopped"
                run["stage"] = {"key": "stopped", "label": "已停止",
                                "percent": run.get("percent") or 0}
                run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            if _record_run:
                self._record(run)
            return
        if run["mode"] == "export_only":
            self._execute_export_only(run)
            return
        paths.ensure_runtime_dirs()
        params = run["params"]
        cmd, _ = self.build_command(params, run["id"], workdir=run.get("workdir"))
        with self._lock:
            run["status"] = "running"
            run["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        # 日志文件由子进程直接写入（而非经 PIPE 回传父进程），
        # 这样 Console 进程被重启/杀死时，子进程不会因管道断裂而退出。
        log = open(run["log_path"], "a", encoding="utf-8", errors="replace")
        log.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')} {run['cmd']}\n")
        log.write("# 最终执行参数：\n")
        for line in self._execution_plan_lines(params):
            log.write(f"#   {line}\n")
        log.flush()
        header_end = log.tell()
        try:
            proc = subprocess.Popen(cmd, cwd=paths.REPO,
                                    stdout=log, stderr=subprocess.STDOUT,
                                    env=env, creationflags=_NO_WINDOW)
        except Exception as e:
            try:
                log.close()
            except OSError:
                pass
            with self._lock:
                run["status"] = "failed"
                run["error_class"] = "spawn_failed"
                run["error_line"] = str(e)
                run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                run["exit_code"] = -1
            if _record_run:
                self._record(run)
            return
        with self._lock:
            self._proc = proc
            run["_pid"] = proc.pid
            run["status"] = "running"
            run["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            stop_pending = bool(run.get("stop_requested") or self._stop_requested)
        if stop_pending:
            self.stop()  # 关闭 Popen 与 _proc 登记之间的停止竞态
        if _record_run:
            self._record(run)  # 立即落盘：Console 崩溃/重启后记录不丢失
        elif run.get("parent_run_id"):
            # 父记录只保存当前子 PID，重启对账不需要把子任务另列顶层历史。
            with self._lock:
                parent = self._current
                if parent and parent.get("id") == run.get("parent_run_id"):
                    parent["_pid"] = proc.pid
            if not parent or not self._record(parent):
                run["_batch_record_failed"] = True
                run["error_class"] = "state_persist_failed"
                run["error_line"] = "子任务 PID 落盘失败"
                stop_confirmed = self._terminate_batch_process(proc.pid)
                if not stop_confirmed:
                    run["_batch_stop_unconfirmed"] = True
                try:
                    log.close()
                except OSError:
                    pass
                with self._lock:
                    if stop_confirmed:
                        self._proc = None
                self._finalize(run, -1, _record_run=False)
                return
        # 父进程不再写日志（子进程独占写入），关闭父端句柄避免占用
        try:
            log.close()
        except OSError:
            pass
        # 以只读方式 tail 日志文件，解析进度行
        tail = open(run["log_path"], "r", encoding="utf-8", errors="replace")
        tail.seek(header_end)
        try:
            while proc.poll() is None:
                line = tail.readline()
                if not line:
                    time.sleep(0.3)
                    continue
                line = line.rstrip("\r\n")
                if line:
                    self._handle_line(run, line)
            # 进程退出后，把日志里剩余的行读完
            for line in tail:
                line = line.rstrip("\r\n")
                if line:
                    self._handle_line(run, line)
            rc = proc.returncode
        finally:
            try:
                tail.close()
            except OSError:
                pass
            with self._lock:
                self._proc = None
        self._finalize(run, rc, _record_run=_record_run)

    @staticmethod
    def _batch_log(run, message):
        try:
            with open(run["log_path"], "a", encoding="utf-8", errors="replace") as f:
                f.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
        except OSError:
            pass

    @staticmethod
    def _annotate_child_manifest(child):
        path = child.get("cleanup_manifest_path") or ""
        data = _loads(path) if path else None
        if not isinstance(data, dict):
            return
        data["run_id"] = child["id"]
        data["parent_run_id"] = child.get("parent_run_id")
        data["job_id"] = child.get("job_id") or child["id"]
        data["sequence"] = child.get("sequence")
        for item in data.get("items") or []:
            if isinstance(item, dict):
                item["run_id"] = child["id"]
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    @staticmethod
    def _proc_owner_desc(p, repo):
        """判定进程是否归属本仓库：返回 (owned, 说明)。

        归属证据优先级：
          1) 进程 cwd（psutil.Process.cwd()）是否在本仓库根之下；
          2) cwd 取不到 → cmdline 里是否出现本仓库绝对路径；
          3) 两者都取不到 → 归属未知，返回 (False, 原因) 交给调用方**不杀只 warn**。
        """
        try:
            import psutil
        except Exception:
            return False, 'psutil 不可用'
        cwd = None
        try:
            cwd = psutil.Process(p.pid).cwd()
        except Exception:
            cwd = None
        if cwd:
            try:
                ncwd = os.path.normcase(os.path.normpath(os.path.abspath(cwd)))
            except Exception:
                ncwd = ''
            if ncwd:
                under = (ncwd == repo or ncwd.startswith(repo + os.sep))
                return under, (f'cwd={ncwd}（{"在本仓库下" if under else "不在本仓库下"}）')
        cmd = " ".join(p.info.get('cmdline') or [])
        if repo and repo in os.path.normcase(cmd):
            return True, 'cwd 取不到，cmdline 含本仓库绝对路径'
        return False, 'cwd 取不到且 cmdline 无本仓库路径 → 归属未知，不杀'

    @staticmethod
    def _is_pipeline_script_proc(p):
        """该进程是否是「直接跑 pipeline 脚本」的 Python 进程。

        只认 argv 里的**独立参数**（basename 完全等于脚本名），不做子串匹配：
        包装 shell 的 -c 命令文本里也常出现这些文件名（调试/回显命令），子串
        匹配会把 toolhost/bash 这类包装进程当目标杀掉（实测踩过）。镜像名要求
        以 python 开头；打包成 exe 的场景则认 argv[0] 的文件名主干。
        """
        name = (p.info.get('name') or '').lower()
        argv = [str(x) for x in (p.info.get('cmdline') or [])]
        if not argv:
            return False
        stem0 = os.path.splitext(os.path.basename(argv[0]))[0].lower()
        if stem0 in _PIPELINE_SCRIPT_STEMS:
            return True
        if not name.startswith('python'):
            return False
        for tok in argv[1:]:
            try:
                base = os.path.basename(tok).lower()
            except Exception:
                continue
            if base in _PIPELINE_SCRIPT_FILES:
                return True
        return False

    def _reap_leftover_children(self):
        """批次开跑前清理残留 pipeline 子进程，保证「严格串行、不抢剪映」。

        2026-12-17：stop 用 taskkill /T 只能杀父子链。子进程若是 WMI/breakaway
        启动（已脱离父子关系），/T 杀不到，它会继续操作剪映窗口，与新任务互抢
        —— 现场表现就是 `point_not_on_jianying`、导出按钮/确认按钮 15s 定位失败。
        这里在 spawn 之前做一次兜底清扫（此刻本批次还没有子进程，不会误伤）。

        2026-12-18 加归属校验：旧实现只按 cmdline 关键字 + 排除自身 pid，会把
        同机跑另一个仓库/手工调试的 pipeline 一起杀掉。现在只杀「属于本仓库且
        不在本进程族」的进程：
          · 归属证据 = cwd 在本仓库根之下；cwd 取不到时看 cmdline 是否含本仓库
            绝对路径（见 _proc_owner_desc）；
          · 本进程族（自身/父/子）一律跳过（子进程本来由 stop 链管）；
          · 归属信息取不到 → 不杀，只 warn（宁可少杀，不误杀）。
        每条判定都记 pid/name/cmdline 前 80 字符/归属结果，便于事后核对。
        """
        try:
            import psutil
        except Exception:
            return
        repo = os.path.normcase(os.path.normpath(os.path.abspath(paths.REPO)))
        family = {os.getpid()}
        try:
            me = psutil.Process(os.getpid())
        except Exception:
            me = None
        if me is not None:
            try:
                parent = me.parent()
                if parent is not None:
                    family.add(parent.pid)
            except Exception:
                pass
            try:
                for c in me.children(recursive=True):
                    family.add(c.pid)
            except Exception:
                pass
        for p in psutil.process_iter(['pid', 'name', 'cmdline', 'create_time']):
            try:
                pid = int(p.info.get('pid') or 0)
                if not pid or pid in family:
                    continue
                cmd = " ".join(p.info.get('cmdline') or [])
                if not self._is_pipeline_script_proc(p):
                    continue
                owned, why = self._proc_owner_desc(p, repo)
                name = p.info.get('name') or '?'
                created = p.info.get('create_time')
                if not owned:
                    _warn = ('归属未知' in why)
                    print(f"[runner] {'⚠️ ' if _warn else ''}跳过清扫 pid={pid} name={name} "
                          f"cmdline={cmd[:80]!r} 归属={why}", flush=True)
                    continue
                psutil.Process(pid).kill()
                print(f"[runner] 清理残留子进程 pid={pid} name={name} "
                      f"cmdline={cmd[:80]!r} 归属={why} create_time={created}", flush=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except Exception:
                continue

    def _execute_batch(self, run):
        if run.get("status") in _TERMINAL:
            return
        if run.get("stop_requested") or self._stop_requested:
            self._finalize_batch(run, stopped=True)
            return
        paths.ensure_runtime_dirs()
        os.makedirs(run["workdir"], exist_ok=True)
        with self._lock:
            run["status"] = "running"
            run["started_at"] = run.get("started_at") or time.strftime("%Y-%m-%dT%H:%M:%S")
        self._batch_log(run, f"父批次启动，共 {len(run.get('jobs') or [])} 剧，严格串行")
        # 严格串行硬保证：先把上一轮可能残留的 pipeline 子进程清掉再开跑
        self._reap_leftover_children()
        if not self._record(run):
            self._finalize_batch(run, scheduler_error=OSError("父批次初始状态落盘失败"))
            return
        self._run_batch_jobs(run, 0)

    def _run_batch_jobs(self, run, start_index=0):
        jobs = run.get("jobs") or []
        try:
            for index in range(start_index, len(jobs)):
                child = jobs[index]
                if run.get("stop_requested") or self._stop_requested:
                    break
                child["not_started"] = False
                run["current_job_id"] = child["id"]
                run["last_line"] = f"开始子任务 {index + 1}/{len(jobs)}: {child.get('title') or child['id']}"
                self._batch_log(run, run["last_line"])
                if not self._record(run):
                    raise OSError("子任务启动前父状态落盘失败")
                # 子任务完全复用单剧执行器；禁止子记录单独进入历史顶层。
                self._execute(child, _record_run=False)
                if child.pop("_batch_record_failed", False):
                    raise OSError("子任务 PID 落盘失败，已定向终止当前子任务")
                if child.get("status") == "stopped" and not child.get("started_at"):
                    child["not_started"] = True
                self._annotate_child_manifest(child)
                with self._lock:
                    run.pop("_pid", None)
                    child["percent"] = 100 if child.get("status") == "succeeded" else self._percent(child)
                self._batch_log(run, f"子任务结束: {child['id']} status={child.get('status')} "
                                     f"exit={child.get('exit_code')}")
                if not self._record(run):
                    raise OSError("子任务终态落盘失败，停止推进后续剧")
            self._finalize_batch(run)
        except Exception as e:
            # spawn/tail/账本等任何调度异常都不能杀死 worker；当前剧失败，后续不盲目启动。
            current = next((j for j in jobs if j.get("status") == "running"), None)
            proc = self._proc
            pid = proc.pid if proc else (current or {}).get("_pid")
            if pid and not self._queue_halted and status.pid_state(pid) == "alive":
                self._terminate_batch_process(pid)
            with self._lock:
                if not self._queue_halted:
                    self._proc = None
            if current:
                current["status"] = "failed"
                current["error_class"] = "batch_scheduler"
                current["error_line"] = str(e)
                current["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                current["exit_code"] = -1
            self._finalize_batch(run, scheduler_error=e)

    def _finalize_batch(self, run, stopped=False, scheduler_error=None):
        jobs = run.get("jobs") or []
        stopped = stopped or bool(run.get("stop_requested") or self._stop_requested)
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._lock:
            for child in jobs:
                if child.get("status") not in ("queued", "running"):
                    continue
                was_queued = child.get("status") == "queued"
                child["status"] = "stopped" if stopped else "failed"
                child["not_started"] = was_queued
                child["ended_at"] = now
                child["stage"] = {"key": "stopped" if stopped else "failed",
                                  "label": "未启动（批次停止）" if stopped else "未启动（父调度失败）",
                                  "percent": child.get("percent") or 0}
                if not stopped:
                    child["error_class"] = "batch_scheduler"
                    child["error_line"] = str(scheduler_error or "父批次未执行该子任务")
                    child["exit_code"] = -1
            for child in jobs:
                # 成功终态不留中间失败噪音：tail 实时抓取的 ❌ 行（如
                # "❌ 仍定位不到「人声分离」行 → enable 失败"）在后来自愈成功时
                # 仍挂着，前端 failureReason 会误读成失败（2026-12-18 实测 j01）。
                # 2026-12-18 修正：只清「失败语义」行；「导出超时（>120min），不阻塞
                # 继续」「封面回退」「降级」「warn」这类是降级/回退证据，全清等于
                # 销毁现场，改为移入 notice_line 保留（error_line 仍移除，前端不会
                # 当失败读）。
                if child.get("status") == "succeeded" and child.get("error_line"):
                    _line = str(child.get("error_line") or "")
                    if not _is_failure_semantic_line(_line):
                        child["notice_line"] = _line[:300]
                    child.pop("error_line", None)
                    child.pop("error_class", None)
                    child.pop("failure_reason", None)
            succeeded = sum(1 for j in jobs if j.get("status") == "succeeded")
            run["job_finished"] = sum(1 for j in jobs if j.get("status") in _TERMINAL)
            run["percent"] = 100
            run["progress"] = {"percent": 100, "job_total": len(jobs),
                               "job_finished": run["job_finished"]}
            run["ended_at"] = now
            run.pop("_pid", None)
            if stopped:
                run["status"] = "stopped"
                run["outcome"] = "stopped"
            elif scheduler_error is not None or succeeded == 0:
                run["status"] = "failed"
                run["outcome"] = "all_failed"
            else:
                run["status"] = "succeeded"
                run["outcome"] = "all_ok" if succeeded == len(jobs) else "partial"
            if scheduler_error is not None:
                run["error_class"] = "batch_scheduler"
                run["error_line"] = str(scheduler_error)
                run["exit_code"] = -1
            run["stage"] = {"key": "stopped" if stopped else run["status"],
                            "label": "已停止" if stopped else "批次完成",
                            "percent": 100}
            if run["status"] == "failed" and not run.get("error_line"):
                # 真实根因只在子任务的 error_line 里（如「AND 判据未通过：产物超时 489/536」）；
                # 不聚合的话顶层为空，前端只能显示一个光秃秃的"失败"。
                cands = [c for c in jobs if c.get("error_line")]
                if cands:
                    best = max(cands, key=lambda c: _failure_line_info(c["error_line"])[0])
                    _line = re.sub(r'^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\s*(?:\[\*\])?\s*', '',
                                   best["error_line"]).strip()
                    run["error_line"] = _line[:300]
                    run["failure_reason"] = run["error_line"]
                    if not run.get("error_class"):
                        _cls = (_failure_line_info(best["error_line"])[1]
                                or best.get("error_class"))
                        if _cls:
                            run["error_class"] = _cls
        self._batch_log(run, f"父批次终态: {run['status']}/{run['outcome']}")
        self._record(run)

    def _handle_line(self, run, line):
        with self._lock:
            run["last_line"] = line[:500]
            for pat in _DRAFT_PATTERNS:
                m = pat.search(line)
                if m:
                    name = m.group(1).strip()
                    run["draft_name"] = name
                    accs = run.get("accounts") or []
                    if len(accs) > 1 and not accs[0].get("draft"):
                        accs[0]["draft"] = name
                        accs[0]["status"] = "building"
                        # 克隆目标名可预测：<源草稿>_<组名>（与 preset_ops 命名一致）
                        for a in accs[1:]:
                            if not a.get("draft"):
                                a["draft"] = f"{name}_{a['profile']}"
                    break
            for key, label, pct, pats in stages_for(run.get("mode")):
                if any(p in line for p in pats):
                    run["stage"] = {"key": key, "label": label, "percent": pct}
                    break
            self._track_injection(run, line)
            m = _EXPORT_PATH_RE.search(line)
            if m:
                run["artifact"] = m.group(1).strip()
            self._track_accounts(run, line)
            low = line.lower()
            if ("traceback" in low or line.startswith("✗")
                    or "[错误]" in line or "❌" in line or "失败:" in line
                    or "⛔" in line or "未通过" in line):
                # 优先级：校验/阻断类（⛔ 未通过）> 异常类 > 普通 ❌ 汇总行，
                # 避免最后一行泛泛的「❌ [6] 导出 MP4 失败」覆盖真正的根因。
                # >0 守卫：可恢复降级噪音（[vc-asr]/[vc-tr]，_error_score=0）
                # 不得在没有更优行时占据 error_line。
                if _error_score(line) > 0 and _error_score(line) >= _error_score(run.get("error_line")):
                    run["error_line"] = line[:300]

    # ── 多账号日志 → 每个账号的状态 / 草稿 / 成品 / 耗时 ──────────────
    @staticmethod
    def _stamp_export_time(acc):
        t0 = acc.pop("_t0", None)
        if t0 and acc.get("export_s") is None:
            acc["export_s"] = round(time.time() - t0, 1)

    @staticmethod
    def _track_injection(run, line):
        """串流建稿：逐集推进「转封装 + 注入主轨」进度。

        这一步会为每集按需重编码成 __jy_norm__.mp4，整季耗时远超其它阶段；
        不跟踪的话阶段会一直停在注入开始前的配置回显上。
        """
        if run.get("mode") == "ui":
            return
        m = _INJECT_TOTAL_RE.search(line)
        if m:
            run["_inject_total"] = int(m.group(1))
            run["_inject_done"] = 0
        if "📼" not in line:
            return
        total = int(run.get("_inject_total") or 0)
        done = int(run.get("_inject_done") or 0) + 1
        run["_inject_done"] = done
        pct = min(7, max(1, int(round(7.0 * done / total)))) if total else 3
        label = f"建稿 · 注入视频 {done}/{total}" if total else f"建稿 · 注入视频 {done}"
        run["stage"] = {"key": "build", "label": label, "percent": pct}

    @classmethod
    def _fail_account(cls, run, draft=None, artifact=None, reason=None):
        acc = _account_by(run, draft=draft, artifact=artifact)
        if not acc or acc["status"] == "ok":
            return
        cls._stamp_export_time(acc)
        acc["status"] = "failed"
        if reason:
            acc["reason"] = reason

    @classmethod
    def _track_accounts(cls, run, line):
        """单账号时直接返回，保证改动前的行为完全不变。"""
        accounts = run.get("accounts") or []
        if len(accounts) < 2:
            return
        total = run.get("account_total") or len(accounts)

        # UI 链路：首组由 ui_pipeline 负责导出，导出成功即视为账号 1 完成
        if run.get("mode") == "ui" and "导出 MP4 ✅" in line:
            first = accounts[0]
            if first["status"] in ("pending", "building", "exporting"):
                first["status"] = "ok"

        m = _CLONE_OK_RE.search(line)
        if m:
            draft, prof = m.group(1).strip(), m.group(2).strip().lower()
            acc = _account_by(run, profile=prof) or _account_by(run, draft=draft)
            if acc:
                acc["draft"] = draft
                acc["status"] = "cloned"
            done = sum(1 for a in accounts
                       if a["status"] in ("cloned", "exporting", "ok"))
            run["stage"] = {"key": "export",
                            "label": f"账号草稿克隆 · {prof}（{max(1, done)}/{total}）",
                            "percent": 90}
            return

        m = _CLONE_FAIL_RE.search(line)
        if m:
            prof, err = m.group(1).strip().lower(), m.group(2).strip()
            acc = _account_by(run, profile=prof)
            if acc:
                acc["status"] = "failed"
                acc["reason"] = "克隆草稿失败：" + (err or "未知原因")
            return

        m = _SEQ_EXPORT_RE.search(line)
        if m:
            i, n = int(m.group(1)), int(m.group(2))
            draft, out = m.group(3).strip(), m.group(4).strip()
            prev_idx = run.get("account_index") or 0
            if 0 < prev_idx <= len(accounts):
                prev = accounts[prev_idx - 1]
                if prev["status"] == "exporting":
                    prev["status"] = "ok"  # 已切到下一份 ⇒ 上一份成功
                    cls._stamp_export_time(prev)
            run["account_index"] = i
            acc = (_account_by(run, draft=draft)
                   or (accounts[i - 1] if 1 <= i <= len(accounts) else None))
            if acc:
                acc["draft"] = draft
                acc["artifact"] = out
                acc["status"] = "exporting"
                acc["_t0"] = time.time()
            label = f"导出 · 账号 {i}/{n}（{acc['profile'] if acc else '?'}）"
            run["stage"] = {"key": "export", "label": label,
                            "percent": _export_percent(i, n, 0)}
            run["percent"] = _export_percent(i, n, 0)
            run["progress_basis"] = f"串行导出 {i}/{n}（按账号折算）"
            return

        if "导出超时" in line:
            cls._fail_account(run, draft=line.rsplit(":", 1)[-1].strip(),
                              reason="导出超时")
            return

        m = _EXPORT_EXC_RE.search(line)
        if m:
            cls._fail_account(run, draft=m.group(1).strip(),
                              reason="导出异常：" + (m.group(2).strip() or "未知"))
            return

        m = _MISSING_MP4_RE.search(line)
        if m:
            cls._fail_account(run, artifact=m.group(1).strip(),
                              reason="导出成功但成品未落盘")
            return

        m = _SEQ_FAIL_LIST_RE.search(line)
        if m:
            for dn in re.split(r"[、,，]\s*", m.group(1)):
                cls._fail_account(run, draft=dn.strip(),
                                  reason="导出失败（详见日志）")

    def _execute_export_only(self, run):
        """直接调用 batch_runner._export_drafts_sequential；
        进度通过 run.stage / run.percent / run.artifact 回写。"""
        try:
            import batch_runner  # runtime import：避免启动阶段拉整条链
        except Exception as e:
            with self._lock:
                run["status"] = "failed"
                run["error_class"] = "import_failed"
                run["error_line"] = f"无法导入 batch_runner: {e}"
                run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                run["exit_code"] = -1
            self._record(run)
            return
        params = run["params"]
        items = params.get("items") or [{"draft": params["draft_name"], "profile": ""}]
        export_dir = params["export_dir"]
        raw_to = params.get("export_timeout")
        timeout_min = None if raw_to in (None, "") else float(raw_to)
        total = max(1, len(items))
        cover_fallback = params.get("cover_fallback") or "abort"
        artifacts, failed = [], []
        log = open(run["log_path"], "w", encoding="utf-8", errors="replace")
        try:
            with self._lock:
                run["status"] = "running"
                run["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._record(run)  # 立即落盘
            log.write(f"# export_only  items={len(items)}  export_dir={export_dir}\n")
            log.flush()
            for idx, it in enumerate(items):
                draft = it["draft"]
                profile = it.get("profile") or ""
                if run.get("stop_requested"):
                    break
                label = f"导出 {draft}" + (f"（换预设 {profile}）" if profile else "")
                base = int(idx * 100 / total)
                with self._lock:
                    run["stage"] = {"key": "export",
                                    "label": f"{label} [{idx + 1}/{total}]",
                                    "percent": base + 2}
                    run["stage_label"] = f"导出 {idx + 1}/{total} · {draft}"
                    run["percent"] = base + 2
                    if idx < len(run.get("drafts") or []):
                        run["drafts"][idx]["status"] = "exporting"
                t0 = time.time()
                log.write(f"\n# [{idx + 1}/{total}] {label}\n")
                log.flush()
                cloned = None
                if profile:
                    # rebase 子进程内部自己导出：传原始值即可，
                    # 其内部同样是停滞检测（None=默认 35min 窗口，显式值作窗口下限）。
                    ok, out_mp4, cloned = self._rebase_then_export(
                        draft, profile, timeout_min, log, cover_fallback)
                else:
                    try:
                        results = batch_runner._export_drafts_sequential(
                            [draft], export_dir, timeout_min=timeout_min, verify=True,
                            on_process=self._track_export_process)
                    except Exception as e:
                        log.write(f"[error] _export_drafts_sequential 抛错: {e}\n")
                        log.flush()
                        results = {}
                    log.write(f"# 导出结果: {results}\n")
                    log.flush()
                    ok = bool(results.get(draft))
                    try:
                        from export_config import export_mp4_path
                        out_mp4 = export_mp4_path(draft, export_dir) if ok else None
                    except Exception:
                        out_mp4 = None
                # D6：仅导出成功后补写串流台账，使草稿进入归档/清理选择器
                # （batch/ui 发布草稿时会写台账，仅导出此前漏写）。失败/停止不写。
                if ok and out_mp4:
                    rec = cloned or draft
                    try:
                        from export_config import get_projects_root
                        pr = get_projects_root()
                        ddir = os.path.join(pr, rec) if pr else ""
                        self._record_manifest(rec, out_mp4, ddir, run=run)
                    except Exception as _me:
                        log.write(f"[warn] 仅导出台账写入失败（{rec}）: {_me}\n")
                        log.flush()
                stopped_now = bool(run.get("stop_requested"))
                if ok:
                    artifacts.append(out_mp4)
                elif not stopped_now:
                    failed.append(draft)  # 被停止不是导出失败
                with self._lock:
                    # 停止时只累计已完整结束的草稿，当前稿不能跳到 100%。
                    run["percent"] = (int(idx * 100 / total) if stopped_now
                                      else int((idx + 1) * 100 / total))
                    run["artifact"] = out_mp4 or run.get("artifact")
                    run["artifacts"] = list(artifacts)
                    if idx < len(run.get("drafts") or []):
                        d = run["drafts"][idx]
                        d["status"] = "ok" if ok else (
                            "stopped" if stopped_now else "failed")
                        d["artifact"] = out_mp4 or None
                        d["seconds"] = round(time.time() - t0, 1)
            stopped = bool(run.get("stop_requested"))
            ok_all = (not failed) and (not stopped)
            with self._lock:
                run["artifact"] = artifacts[-1] if artifacts else None
                run["artifacts"] = list(artifacts)
                run["percent"] = 100 if not stopped else (run.get("percent") or 0)
                run["stage"] = {"key": "export",
                                "label": "已停止" if stopped else ("导出完成" if ok_all else "导出失败"),
                                "percent": run["percent"]}
                run["status"] = "stopped" if stopped else ("succeeded" if ok_all else "failed")
                if len(items) < 2:
                    run["outcome"] = "stopped" if stopped else None
                elif stopped:
                    run["outcome"] = "stopped"
                else:
                    ok_count = sum(1 for d in run.get("drafts") or [] if d.get("status") == "ok")
                    run["outcome"] = ("all_ok" if ok_count == len(items)
                                      else "all_failed" if ok_count == 0 else "partial")
                run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                run["exit_code"] = 0 if ok_all else (None if stopped else 1)
                # 停止时还没轮到的草稿标「已停止」，别让 UI 一直停在「待导出」
                for d in run.get("drafts") or []:
                    if stopped and d.get("status") == "pending":
                        d["status"] = "stopped"
                if failed:
                    run["error_class"] = "export_failed"
                    run["error_line"] = "导出失败：" + "、".join(failed)
        finally:
            try: log.close()
            except Exception: pass
            self._track_export_process(None)
            self._record(run)

    def _rebase_then_export(self, draft, profile, timeout_min, log,
                            cover_fallback="abort"):
        """换预设导出：rebase_presets.py 克隆草稿 → 换预设组 → 立即导出。
        导出根由 presets.json 的 export_dir 决定，不受本次自定义目录影响。
        cover_fallback=source 时，组封面缺失则复用源草稿封面（默认：抽帧/中止）。"""
        try:
            from export_config import preset_profile_name
            suffix = preset_profile_name(profile) or "copy"
        except Exception:
            suffix = profile
        new_draft = f"{draft}_{suffix}"
        script = os.path.join(paths.REPO, "pipeline", "rebase_presets.py")
        cmd = [sys.executable, script, draft, "--profile", profile,
               "--export", "--overwrite"]
        if cover_fallback == "source":
            cmd += ["--cover-fallback", "source"]
        log.write(f"# rebase 命令: {' '.join(cmd)}\n")
        log.flush()
        expected_mp4 = None
        try:
            from export_config import export_mp4_path
            expected_mp4 = export_mp4_path(new_draft, self._default_export_dir())
        except Exception:
            expected_mp4 = None
        proc = None
        try:
            proc = subprocess.Popen(cmd, cwd=paths.REPO, stdout=log,
                                    stderr=subprocess.STDOUT,
                                    creationflags=_NO_WINDOW)
            self._track_export_process(proc)
            # 停滞检测（与 UI/batch 统一）：有进展就不杀，不按总时长截断。
            # None=默认 35min 窗口；显式值作窗口下限（rebase 子进程内部同样是停滞检测）。
            import batch_runner as _br   # runtime import：避免启动阶段拉整条链
            stall_min = max(35.0, float(timeout_min) if timeout_min else 0.0)
            ok = _br._wait_export_with_stall(
                proc, new_draft, expected_mp4 or "", self._default_export_dir(),
                stall_min * 60)
            if not ok:
                log.write("# rebase 导出失败或停滞\n")
                log.flush()
        finally:
            self._track_export_process(None)
        out_mp4 = None
        if ok:
            try:
                from export_config import export_mp4_path
                out_mp4 = export_mp4_path(new_draft, self._default_export_dir())
            except Exception:
                out_mp4 = None
        return ok, out_mp4, new_draft

    def _finalize(self, run, rc, _record_run=True):
        with self._lock:
            stop_req = self._stop_requested or run.get("stop_requested")
            run["exit_code"] = rc
            run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            if stop_req:
                run["status"] = "stopped"
            elif rc == 0:
                run["status"] = "succeeded"
                run["stage"] = {"key": "done", "label": "完成", "percent": 100}
            else:
                run["status"] = "failed"
                # 从日志尾部提取真实失败原因（判据/产物数/大小/异常/崩溃/漂移），
                # 覆盖实时 tailing 写入的泛泛行（如「❌ 人声分离 失败，停止 pipeline」），
                # 并把 error_class 从泛泛的 subprocess_exit_nonzero 细化到具体类。
                reason = self._derive_failure_reason(run)
                if reason:
                    cur_line = run.get("error_line")
                    if not cur_line or _failure_line_info(reason)[0] > _failure_line_info(cur_line)[0]:
                        run["error_line"] = reason
                    cur_fr = run.get("failure_reason")
                    if not cur_fr or _failure_line_info(reason)[0] > _failure_line_info(cur_fr)[0]:
                        run["failure_reason"] = reason
                    run["error"] = run.get("error") or reason
                # error_class：已有具体类（spawn_failed/batch_scheduler/export_failed/
                # console_restart 等）不覆盖；仅泛泛类按 reason 细化，仍无则回落默认。
                if (not run.get("error_class")
                        or run["error_class"] == "subprocess_exit_nonzero"):
                    if reason:
                        _sc, cls = _failure_line_info(reason)
                        if cls:
                            run["error_class"] = cls
                    if not run.get("error_class"):
                        run["error_class"] = "subprocess_exit_nonzero"
            self._close_accounts(run, rc, stop_req)
            run["outcome"] = self._outcome(run)
            run["percent"] = self._percent(run)
            run["progress_basis"] = self._basis(run)
            draft = run.get("draft_name")
        self._cleanup_lock(run)
        if not run.get("_batch_stop_unconfirmed"):
            self._cleanup_partial_accounts(run)
        if draft:
            prog = status.read_progress(draft)
            if prog and prog.get("final_mb"):
                # 取成品 mp4（output），不能取 _path——那是进度文件自身
                run["artifact"] = run.get("artifact") or prog.get("output")
        if _record_run:
            self._record(run)

    # ── 多账号收尾 ──────────────────────────────────────────────────
    @classmethod
    def _close_accounts(cls, run, rc, stopped):
        accounts = run.get("accounts") or []
        if len(accounts) < 2:
            return
        for a in accounts:
            cls._stamp_export_time(a)
            a.pop("_t0", None)
            if stopped and a["status"] in ("exporting", "cloning"):
                a["status"] = "stopped"
            elif a["status"] == "exporting":
                if rc == 0:
                    a["status"] = "ok"
                else:
                    a["status"] = "failed"
                    a["reason"] = a.get("reason") or f"导出进程退出码 {rc}"
            elif not stopped and rc == 0 and a["status"] in ("pending", "building") \
                    and a.get("draft"):
                a["status"] = "cloned"  # --no-export：草稿已就绪但未导出

    @staticmethod
    def _outcome(run):
        """整体结论三态：all_ok / partial / all_failed（停止单独一态）。"""
        accounts = run.get("accounts") or []
        if len(accounts) < 2:
            return None
        if run.get("status") == "stopped":
            return "stopped"
        ok = sum(1 for a in accounts if a["status"] in ("ok", "cloned"))
        if ok == len(accounts):
            return "all_ok"
        return "all_failed" if ok == 0 else "partial"

    def _cleanup_partial_accounts(self, run):
        """只清理「克隆到一半」的账号草稿；完整草稿一律保留（避免误删成品/用户草稿）。"""
        accounts = run.get("accounts") or []
        if len(accounts) < 2:
            return
        root = paths.known_roots().get("projects") or ""
        if not root:
            return
        base = accounts[0].get("draft") or ""
        removed = []
        for a in accounts[1:]:
            if a.get("status") not in ("pending", "building", "stopped"):
                continue
            dn = a.get("draft")
            if not dn or dn == base or os.sep in dn or "/" in dn:
                continue
            p = os.path.join(root, dn)
            if not (os.path.isdir(p) and paths.within(p, root)):
                continue
            valid = False
            try:
                with open(os.path.join(p, "draft_content.json"), encoding="utf-8") as f:
                    json.load(f)
                valid = True
            except (OSError, ValueError):
                valid = False
            if valid:
                a["status"] = "cloned"
                a["artifact"] = None  # 导出中断，成品不存在；避免历史里显示成已出片
                a["reason"] = a.get("reason") or "停止时副本已完整，已保留"
                continue
            try:
                shutil.rmtree(p)
                removed.append(dn)
                a["status"] = "cleaned"
            except OSError as e:
                a["reason"] = f"半成品草稿清理失败: {e}"
        if removed:
            run["cleaned_drafts"] = removed

    def _cleanup_lock(self, run):
        """只清理「本任务子进程自己持有、且进程已死」的陈旧锁，其它情况一律不动。"""
        try:
            import export_lock as el
            data = el.read_lock() or {}
            pid = int(data.get("pid") or 0)
            if pid and pid == run.get("_pid"):
                if status.pid_state(pid) == "dead":
                    os.remove(el._LOCK_PATH)
                    run["lock_cleaned"] = True
        except Exception:
            pass

    @staticmethod
    def _append_run_record(rec):
        """向 runs.jsonl 追加一行（只追加；同 id 的最新行在读取时覆盖旧行）。"""
        try:
            paths.ensure_runtime_dirs()
            with open(paths.RUNS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return True
        except OSError:
            return False

    def _record(self, run):
        rec = {k: v for k, v in run.items() if not k.startswith("_")}
        # pid 用于 Console 重启后判断孤儿进程是否还活着，必须落盘
        if "_pid" in run:
            rec["pid"] = run["_pid"]
        if run.get("schema_version") == 2:
            rec["jobs"] = []
            for job in run.get("jobs") or []:
                item = {k: v for k, v in job.items() if not k.startswith("_")}
                if "_pid" in job:
                    item["pid"] = job["_pid"]
                rec["jobs"].append(item)
        recorded = Runner._append_run_record(rec)
        if run.get("schema_version") == 2:
            # 父状态独立原子落盘；runs.jsonl 仍只有父批次一条顶层记录。
            try:
                os.makedirs(run["workdir"], exist_ok=True)
                state_path = os.path.join(run["workdir"], "batch_state.json")
                tmp = state_path + f".{uuid.uuid4().hex}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(rec, f, ensure_ascii=False, indent=2)
                os.replace(tmp, state_path)
            except OSError:
                recorded = False
        # 任务落盘后顺带触发过期清理（24h 节流，平时是空转）
        try:
            Runner.maybe_purge_old()
        except Exception:
            pass
        return recorded

    def _record_manifest(self, draft, export_file, draft_dir="", run=None):
        """仅导出成功后补写串流台账（D6）。抽成方法便于单测 Mock，避免写真实文件。

        必须补全 workdir / source_dir / jycache_dir：手工归档/清理只靠台账定位
        产物，缺 workdir 会让中间目录与草稿永远进不了清理计划（历史上 UI 批次
        台账只写 export_file，导致失败任务清不干净）。
        """
        import stream_manifest
        extra = {}
        ef = os.path.abspath(export_file) if export_file else ""
        if ef:
            parent = os.path.dirname(ef)
            # 只把「pipeline 工作目录」记成 workdir：以断点/清理台账文件为证，
            # 正式导出目录（如 D:\油管打猎\L\...）不会被误当成中间产物。
            if (os.path.isfile(os.path.join(parent, "_state.json"))
                    or os.path.isfile(os.path.join(parent, "cleanup_manifest.json"))):
                extra["workdir"] = parent
        r = run or {}
        series_dir = r.get("series_dir") or (r.get("params") or {}).get("series_dir") or ""
        if series_dir:
            extra["source_dir"] = series_dir
            extra["jycache_dir"] = os.path.join(series_dir, "__jycache__")
        stream_manifest.record(draft, export_file=export_file,
                               draft_dir=draft_dir, **extra)

    # ── Console 重启对撞：孤儿记录 / 续跑 ────────────────────────────
    def _reconcile(self):
        """启动时扫描 runs.jsonl，找出未结束的记录并按进程死活处理。

        - running 且 PID 存活：设为当前任务，续跑日志（任务本身不受影响）。
        - running 但 PID 已死：标失败（Console 中断），落盘。
        - queued：内存队列已丢，标失败。
        runs.jsonl 是只追加，终态靠 _record 追加新行覆盖。
        """
        if not os.path.isfile(paths.RUNS_FILE):
            return
        latest = {}
        with open(paths.RUNS_FILE, encoding="utf-8-sig") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except ValueError:
                    continue
                rid = rec.get("id")
                if rid:
                    latest[rid] = rec
        for rid, rec in latest.items():
            st = rec.get("status")
            if st not in ("running", "queued"):
                continue
            run = dict(rec)
            run["_pid"] = rec.get("pid")
            run.setdefault("accounts", [])
            run.setdefault("params", {})
            if run.get("schema_version") == 2:
                self._reconcile_batch(run)
                continue
            if st == "queued":
                with self._lock:
                    run["status"] = "failed"
                    run["error_class"] = "console_restart"
                    run["error_line"] = "Console 重启，排队任务未执行"
                    run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    run["exit_code"] = -1
                self._record(run)
                continue
            # running
            pid = run.get("_pid")
            if status.pid_state(pid) == "alive":
                with self._lock:
                    self._current = run
                    self._stop_requested = False
                if self._worker is None or not self._worker.is_alive():
                    self._worker = threading.Thread(target=self._resume_loop,
                                                    name="runner-resume",
                                                    args=(run,), daemon=True)
                    self._worker.start()
            else:
                with self._lock:
                    run["status"] = "failed"
                    run["error_class"] = "console_restart"
                    run["error_line"] = "Console 中断，子进程已不存在"
                    run["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    run["exit_code"] = -1
                self._record(run)

    def _reconcile_batch(self, run):
        jobs = run.get("jobs") or []
        if run.get("status") == "queued":
            self._finalize_batch(run, scheduler_error=RuntimeError("Console 重启，排队批次未执行"))
            return
        uncertain = next((j for j in jobs
                          if j.get("status") == "queued" and j.get("not_started") is False), None)
        if uncertain is not None:
            # 已进入启动窗口但没有持久化 PID：不能判断旧子进程是否存在，绝不重跑同剧。
            uncertain["status"] = "failed"
            uncertain["error_class"] = "console_restart_unknown_pid"
            uncertain["error_line"] = "Console 在子任务启动窗口中断，无法确认旧进程；为避免重复执行已保守中止"
            uncertain["exit_code"] = -1
            uncertain["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._finalize_batch(run, scheduler_error=RuntimeError(uncertain["error_line"]))
            return
        active_index = next((i for i, j in enumerate(jobs) if j.get("status") == "running"), None)
        queued_index = next((i for i, j in enumerate(jobs) if j.get("status") == "queued"), None)
        pid = run.get("_pid") or run.get("pid")
        alive = active_index is not None and status.pid_state(pid) == "alive"
        start_index = active_index if active_index is not None else queued_index
        if active_index is not None and not alive:
            child = jobs[active_index]
            child["_pid"] = pid
            child["error_class"] = "console_restart"
            child["error_line"] = "Console 中断，按子日志推断退出状态"
            rc = self._infer_exit_code(child.get("log_path") or "")
            self._finalize(child, rc, _record_run=False)
            self._annotate_child_manifest(child)
            run.pop("_pid", None)
            start_index = active_index + 1
        if start_index is None:
            self._finalize_batch(run)
            return
        with self._lock:
            self._current = run
            self._stop_requested = False
            if alive:
                jobs[active_index]["_pid"] = pid
                run["_pid"] = pid
        self._worker = threading.Thread(target=self._resume_batch,
                                        name="runner-batch-resume",
                                        args=(run, start_index, alive), daemon=True)
        self._worker.start()

    def _resume_batch(self, run, start_index, attached):
        if attached:
            child = (run.get("jobs") or [])[start_index]
            pid = child.get("_pid") or run.get("_pid")
            tail = None
            try:
                if os.path.isfile(child.get("log_path") or ""):
                    tail = open(child["log_path"], "r", encoding="utf-8", errors="replace")
                    tail.seek(0, 2)
                while status.pid_state(pid) == "alive":
                    if tail is not None:
                        line = tail.readline()
                        if line:
                            line = line.rstrip("\r\n")
                            if line:
                                self._handle_line(child, line)
                            continue
                    time.sleep(0.5)
                if tail is not None:
                    for line in tail:
                        line = line.rstrip("\r\n")
                        if line:
                            self._handle_line(child, line)
            finally:
                if tail is not None:
                    try:
                        tail.close()
                    except OSError:
                        pass
            rc = self._infer_exit_code(child.get("log_path") or "")
            self._finalize(child, rc, _record_run=False)
            self._annotate_child_manifest(child)
            run.pop("_pid", None)
            self._record(run)
            start_index += 1
        self._run_batch_jobs(run, start_index)

    def _resume_loop(self, run):
        """续跑：只 tail 日志 + 轮询 PID，不重新启动子进程。"""
        pid = run.get("_pid")
        log_path = run.get("log_path") or ""
        tail = None
        try:
            if os.path.isfile(log_path):
                tail = open(log_path, "r", encoding="utf-8", errors="replace")
                tail.seek(0, 2)  # 从当前末尾开始，只看新行
            while status.pid_state(pid) == "alive":
                if tail is not None:
                    line = tail.readline()
                    if line:
                        line = line.rstrip("\r\n")
                        if line:
                            self._handle_line(run, line)
                        continue
                time.sleep(0.5)
            # PID 已死，把日志末尾再扫一遍补进度
            if tail is not None:
                for line in tail:
                    line = line.rstrip("\r\n")
                    if line:
                        self._handle_line(run, line)
        except Exception:
            pass
        finally:
            if tail is not None:
                try:
                    tail.close()
                except OSError:
                    pass
        rc = self._infer_exit_code(log_path)
        self._finalize(run, rc)

    @staticmethod
    def _infer_exit_code(log_path):
        """续跑场景拿不到真实退出码，用日志末尾的成功/失败标记推断。"""
        if not log_path or not os.path.isfile(log_path):
            return -1
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-40:]
        except OSError:
            return -1
        tail = "".join(lines)
        if any(k in tail for k in ("全部完成", "导出完成", "✅ 完成", "succeeded")):
            return 0
        return -1

    @staticmethod
    def _derive_failure_reason(run):
        """从子任务日志尾部提取最有信息量的失败原因。

        子任务失败时 run.error_line 往往为空，前端 failureReason 会回退到
        last_line（通常是「防睡眠已恢复」这类心跳），导致 Console 显示错误原因。
        这里扫描日志尾部，挑出含 ❌/超时/判据/异常 等标记的行并打分，
        优先返回「判据+产物数+大小」这类可操作信息。"""
        import re
        log_path = run.get("log_path")
        if not log_path or not os.path.isfile(log_path):
            return None
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-200:]
        except OSError:
            return None
        noise = ("防睡眠", "[power]", "SetThreadExecutionState", "心跳",
                 "=================", "===")
        marker_re = re.compile(r"(❌|失败|超时|异常|Traceback|Error|报错|不存在|找不到|崩溃|消失|未通过)")
        best = None
        best_score = -1
        for line in lines:
            s = line.strip()
            if not s or any(n in s for n in noise):
                continue
            if not marker_re.search(s):
                continue
            # 信息量/根因类统一打分（与 _finalize 择优、error_class 细化共用同一口径）
            score, _cls = _failure_line_info(s)
            if score >= best_score:   # 同分取最后出现：最接近终止时刻 = 真实原因
                best_score = score
                best = s
        if not best or best_score <= 0:
            return None
        cleaned = re.sub(r"^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\s*", "", best)
        cleaned = re.sub(r"^\[\*\]\s*", "", cleaned)
        cleaned = re.sub(r"^\[\d+\]\s*", "", cleaned)
        return cleaned[:200]

    # ── 状态 ────────────────────────────────────────────────────────
    @staticmethod
    def _percent(run):
        if run["status"] == "succeeded":
            return 100
        st = run.get("stage")
        pct = st.get("percent") if st else None
        floor = run.get("_pct_floor")
        if isinstance(floor, (int, float)) and (pct is None or pct < floor):
            pct = round(floor, 1)
        return pct

    @staticmethod
    def _basis(run):
        if run["status"] == "succeeded":
            return "完成"
        if run.get("_basis_live"):
            return run["_basis_live"]
        st = run.get("stage")
        if not st:
            return "无估算"
        if st["key"] == "export":
            if (run.get("account_total") or 0) > 1:
                return f"串行导出 {run.get('account_index') or 1}/{run['account_total']}（按账号折算）"
            return "阶段权重（导出进度未落盘）"
        return "阶段权重（阶段内不插值）"

    @staticmethod
    def _eta(run, prog, workdir):
        """当前阶段剩余秒数：优先瞬时速率（≥3 集样本），退回历史每集基线。"""
        stage = prog.get("stage")
        total = int(prog.get("total") or 0)
        done = int(prog.get("done") or 0)
        if run.get("_eta_stage") != stage:
            run["_eta_stage"] = stage
            run["_eta_t0"] = None
            run["_eta_done0"] = None
            run["eta_s"] = None
        if total <= 0 or done >= total:
            return run.get("eta_s")
        now = time.time()
        if run.get("_eta_t0") is None:
            run["_eta_t0"] = now
            run["_eta_done0"] = done
        prev = run.get("eta_s")
        delta = done - int(run["_eta_done0"] or 0)
        elapsed = now - run["_eta_t0"]
        if delta >= 3 and elapsed > 0:
            eta = elapsed / delta * (total - done)
            if isinstance(prev, (int, float)) and prev > 0:
                if eta > prev * 1.2:
                    return prev
                eta = prev * 0.6 + eta * 0.4
            return round(eta, 1)
        if isinstance(prev, (int, float)):
            return prev
        per = _hist_per_ep(workdir, stage)
        if per:
            return round(per * (total - done), 1)
        return None

    def snapshot(self):
        with self._lock:
            run = json.loads(json.dumps(self._current)) if self._current else None
            raw_pending = (json.loads(json.dumps(self._pending))
                           if self._pending else [])
        # 当前任务若仍是 queued（尚未开始），它也在 _pending 队首：从排队列表里
        # 排除，避免同一条任务在「实时状态卡」与「排队列表」重复出现。
        cur_id = (run or {}).get("id")
        if run and run.get("status") == "queued":
            raw_pending = [p for p in raw_pending if p.get("id") != cur_id]
        pending = [self._snapshot_pending(p) for p in raw_pending]
        qsize = len(pending)
        if not run:
            return {"run": None, "queue": qsize, "pending": pending}
        if _is_retention_expired(run):
            return {"run": None, "queue": qsize, "pending": pending,
                    "current_dismissed": {"id": run.get("id"),
                                          "status": run.get("status"),
                                          "reason": "retention"}}
        if run.get("schema_version") == 2:
            return {"run": self._snapshot_batch(run), "queue": qsize, "pending": pending}
        if run.get("mode") == "export_only":
            # 仅导出没有剪辑阶段：进度=各草稿串行导出的整体完成度，当前草稿细看 percent_value
            return {"run": self._snapshot_export_only(run), "queue": qsize,
                    "pending": pending}
        multi = (run.get("account_total") or 0) > 1
        accounts = run.get("accounts") or []
        idx = run.get("account_index") or 0
        active = accounts[idx - 1] if 0 < idx <= len(accounts) else None
        target = (active or {}).get("draft") if multi else run.get("draft_name")
        prog = (status.read_progress(target, [os.path.join(paths.WORK_ROOT, run["id"])])
                if target else None)
        if prog:
            run["progress_file"] = prog.get("_path")
            if prog.get("status"):
                run["export_status"] = prog.get("status")
            pv = prog.get("percent_value")
            if run["status"] == "running" and isinstance(pv, (int, float)):
                if multi and active:
                    run["percent"] = _export_percent(idx, run["account_total"],
                                                     float(pv) / 100.0)
                    run["progress_basis"] = (f"串行导出 {idx}/{run['account_total']}"
                                             f"（{active.get('profile')}）")
                else:
                    run["percent"] = min(99, int(90 + float(pv) / 10))
                    run["progress_basis"] = "导出 percent_value"
            if prog.get("failure_class"):
                run["error_class"] = prog.get("failure_class")
            run["export"] = _export_view(prog)
        if run["status"] == "running" and (run.get("stage") or {}).get("key") != "export":
            # 导出前用 pipeline 写的 _progress.json 出数字（B 方案）；
            # 导出阶段 percent 完全交给上面的 percent_value 逻辑（A 兜底）。
            workdir = (run.get("workdir")
                       or (os.path.join(paths.WORK_ROOT, run["id"])
                           if run.get("mode") == "ui"
                           else status._default_workdir(run["series_dir"])
                           if run.get("series_dir") else ""))
            pprog = status.read_pipeline_progress(workdir)
            pct = status.progress_percent(pprog) if pprog else None
            if pct is not None:
                stage_pct = (run.get("stage") or {}).get("percent")
                if isinstance(stage_pct, (int, float)):
                    pct = max(float(pct), float(stage_pct))
                floor = run.get("_pct_floor") or 0
                pct = max(float(floor), float(pct))
                run["_pct_floor"] = pct
                run["percent"] = round(pct, 1)
                label = pprog.get("label") or ""
                total = int(pprog.get("total") or 0)
                done = int(pprog.get("done") or 0)
                run["stage_label"] = label
                run["_basis_live"] = f"{label} {done}/{total}" if total else (label or "阶段权重")
                run["progress_basis"] = run["_basis_live"]
                run["eta_s"] = self._eta(run, pprog, workdir)
        if run["status"] == "running":
            # snapshot 每次都是深拷贝，进度/ETA 的单调状态必须写回 _current，
            # 否则下一次快照会丢掉 _pct_floor 与 ETA 基准。
            with self._lock:
                cur = self._current
                if cur and cur.get("id") == run.get("id"):
                    for k in ("percent", "progress_basis", "stage_label", "eta_s",
                              "_pct_floor", "_basis_live", "_eta_stage",
                              "_eta_t0", "_eta_done0"):
                        if k in run:
                            cur[k] = run[k]
        run["job"] = status.job_info(run["series_dir"]) if run.get("series_dir") else None
        return {"run": run, "queue": qsize, "pending": pending}

    def _snapshot_pending(self, run):
        """排队任务快照：带 jobs 子任务清单，供前端在子任务列表下方渲染
        可展开的「排队批次」卡片（A1）。只取前端展示必需字段，避免 SSE
        每秒推送时把完整 params/versions 大图也带出去。"""
        jobs = run.get("jobs") or []
        if not jobs:
            # 旧格式单剧 run 没有 jobs：构造一个虚拟子任务，保证前端总有卡片。
            jobs = [{
                "id": run.get("id"),
                "title": run.get("draft_name") or run.get("series_dir"),
                "series_dir": run.get("series_dir"),
                "draft_name": run.get("draft_name"),
                "status": "queued",
                "sequence": 1,
                "versions": 1,
                "cover_source": run.get("cover_source"),
            }]
        snap_jobs = []
        for j in jobs:
            v = j.get("versions")
            versions = v if isinstance(v, int) else len(v or [])
            snap_jobs.append({
                "id": j.get("id"),
                "title": j.get("title") or j.get("series_dir"),
                "series_dir": j.get("series_dir"),
                "draft_name": j.get("draft_name"),
                "status": j.get("status") or "queued",
                "queued_at": j.get("queued_at") or run.get("queued_at"),
                "sequence": j.get("sequence"),
                "versions": versions or 1,
                "cover_source": j.get("cover_source") or run.get("cover_source"),
                "not_started": True,
            })
        # 多剧 batch 的顶层 series_dir/draft_name 通常为空（信息只在 jobs 里），
        # 回填供「排队中」显示剧名，避免落成「（未命名）」。
        series_dir = run.get("series_dir")
        draft_name = run.get("draft_name")
        if not series_dir and snap_jobs:
            series_dir = snap_jobs[0].get("series_dir")
        if not draft_name and snap_jobs:
            if len(snap_jobs) == 1:
                draft_name = snap_jobs[0].get("draft_name")
            else:
                first = snap_jobs[0].get("title") or snap_jobs[0].get("draft_name") or ""
                draft_name = (f"{first} 等 {len(snap_jobs)} 部" if first
                              else f"{len(snap_jobs)} 部剧")
        return {
            "id": run.get("id"),
            "mode": run.get("mode"),
            "draft_name": draft_name,
            "series_dir": series_dir,
            "queued_at": run.get("queued_at"),
            "rerun_of": run.get("rerun_of"),
            "jobs": snap_jobs,
        }

    def _snapshot_batch(self, run):
        jobs = run.get("jobs") or []
        total = max(1, len(jobs))
        active = None
        for index, child in enumerate(jobs):
            if child.get("status") == "succeeded":
                child["percent"] = 100
            if child.get("status") != "running":
                continue
            active = (index, child)
            stage_pct = (child.get("stage") or {}).get("percent") or 0
            pct = float(stage_pct)
            pprog = status.read_pipeline_progress(child.get("workdir") or "")
            file_pct = status.progress_percent(pprog) if pprog else None
            if file_pct is not None:
                pct = max(pct, float(file_pct))
            if (child.get("stage") or {}).get("key") == "export" and child.get("draft_name"):
                progress_dirs = [child.get("workdir") or ""]
                export_dir = (child.get("params") or {}).get("export_dir")
                if export_dir:
                    progress_dirs.extend([export_dir, os.path.join(export_dir, child["draft_name"])])
                prog = status.read_progress(child["draft_name"], progress_dirs)
                pv = (prog or {}).get("percent_value")
                if isinstance(pv, (int, float)):
                    pct = max(pct, min(99.0, 90 + float(pv) / 10))
            floor = float(child.get("_pct_floor") or 0)
            child["_pct_floor"] = max(floor, pct)
            child["percent"] = round(max(floor, pct), 1)
        finished = sum(1 for j in jobs if j.get("status") in _TERMINAL)
        current_fraction = (float(active[1].get("percent") or 0) / 100.0) if active else 0.0
        calculated = 100.0 * (finished + current_fraction) / total
        floor = float(run.get("_pct_floor") or 0)
        percent = 100 if run.get("status") in _TERMINAL else max(floor, calculated)
        run["_pct_floor"] = percent
        run["percent"] = round(percent, 1)
        run["job_finished"] = finished
        run["job_total"] = len(jobs)
        run["progress"] = {"percent": run["percent"], "job_total": len(jobs),
                           "job_finished": finished}
        if active:
            index, child = active
            run["current_job_id"] = child["id"]
            run["stage"] = {"key": "running", "percent": run["percent"],
                            "label": f"剧集 {index + 1}/{len(jobs)} · {child.get('title') or child['id']}"}
            run["progress_basis"] = f"子任务 {finished}/{len(jobs)} + 当前剧 {child.get('percent') or 0}%"
        # snapshot 是深拷贝；单调基准写回当前父/子，避免下一次采样回退。
        with self._lock:
            cur = self._current
            if cur and cur.get("id") == run.get("id"):
                cur["_pct_floor"] = run["_pct_floor"]
                cur["percent"] = run["percent"]
                cur["job_finished"] = finished
                cur["progress"] = run["progress"]
                for saved, fresh in zip(cur.get("jobs") or [], jobs):
                    if "_pct_floor" in fresh:
                        saved["_pct_floor"] = fresh["_pct_floor"]
                    saved["percent"] = fresh.get("percent")
        return run

    def _snapshot_export_only(self, run):
        """仅导出：逐草稿串行，整体 percent = 已完成稿数 + 当前稿百分比。

        当前草稿的百分比/速率/剩余体积直接取导出侧 `.progress.json`；
        没轮到的草稿保持 pending（前端显示「待导出」）。
        """
        drafts = run.get("drafts") or []
        if not drafts and run.get("draft_name"):
            drafts = [{"draft": run["draft_name"], "profile": "", "status": "pending"}]
        total = max(1, len(drafts))
        cur = next((d for d in drafts if d.get("status") == "exporting"), None)
        # 结束后也回读成品目录里的进度文件：历史记录能保留流程日志
        look = cur or (drafts[-1] if run.get("status") in
                       ("succeeded", "failed", "stopped") else None)
        prog = (status.read_progress(look["draft"],
                                     [os.path.join(paths.WORK_ROOT, run["id"])])
                if look and look.get("draft") else None)
        if prog and cur:
            view = _export_view(prog)
            for k in ("percent_value", "rate_mbps", "eta_s", "exported_mb", "total_mb"):
                if view.get(k) is not None:
                    cur[k] = view.get(k)
            run["export"] = view
            if run.get("status") == "running":
                run["percent"] = round(
                    100.0 * (sum(1 for d in drafts if d.get("status") == "ok")
                             + max(0.0, min(1.0, float(view.get("percent_value") or 0) / 100.0)))
                    / total, 1)
                run["stage_label"] = (f"导出 {drafts.index(cur) + 1}/{total} · {cur['draft']}")
                if view.get("total_mb"):
                    run["progress_basis"] = (f"{view.get('exported_mb')}"
                                             f"/{view.get('total_mb')} MB")
                run["eta_s"] = view.get("eta_s")
        if run.get("status") == "succeeded":
            run["percent"] = 100.0
        # 实时日志：导出侧 .progress.json 的 flow 就是流程节点流水，取末尾几条给前端；
        # 运行中再补一行当前体积/速率，避免最后一条节点停住时看起来「没有输出」。
        log_lines = []
        if prog:
            for f in (prog.get("flow") or [])[-8:]:
                if f.get("step"):
                    log_lines.append(f"[{f.get('t')}] {f['step']}")
            if run.get("status") == "running" and not prog.get("done"):
                live = []
                if prog.get("exported_mb") is not None:
                    live.append(f"已导出 {_mb_text(prog.get('exported_mb'))}")
                if prog.get("rate_mbps"):
                    live.append(f"{prog['rate_mbps']} MB/s")
                if prog.get("elapsed_s"):
                    s = int(prog["elapsed_s"])
                    live.append(f"已用 {s // 60}m {s % 60}s")
                if live:
                    log_lines.append(f"[{time.strftime('%H:%M:%S')}] " + " · ".join(live))
        if log_lines:
            run["log_lines"] = log_lines
            run["last_line"] = log_lines[-1]
        elif not run.get("last_line") and run.get("log_path"):
            # 没有进度文件（例如预检就失败）时退回日志文件末尾一行
            try:
                with open(run["log_path"], "rb") as f:
                    f.seek(0, os.SEEK_END)
                    f.seek(max(0, f.tell() - 4096))
                    tail = f.read().decode("utf-8", "ignore").strip().splitlines()
                if tail:
                    run["last_line"] = tail[-1][:300]
            except OSError:
                pass
        run["drafts"] = drafts
        run["stage"] = {"key": "export",
                        "label": run.get("stage_label") or "导出",
                        "percent": run.get("percent") or 0}
        return run

    # ── 历史 ────────────────────────────────────────────────────────
    @staticmethod
    def history(limit=200):
        if not os.path.isfile(paths.RUNS_FILE):
            return []
        rows = []
        try:
            with open(paths.RUNS_FILE, encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            return []
        # runs.jsonl 只追加：同一 run 的 running / 终态 / 重启对账各占一行。
        # 按 id 去重，保留最新一行，避免历史列表出现重复任务。
        seen = set()
        out = []
        for rec in reversed(rows):
            rid = rec.get("id")
            if rid:
                if rid in seen:
                    continue
                seen.add(rid)
            out.append(rec)
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def get_run(run_id):
        for r in Runner.history(2000):
            if r.get("id") == run_id:
                return r
        return None

    # ── 过期数据清理 ────────────────────────────────────────────────
    @staticmethod
    def _run_ts(rec):
        """记录基准时间戳：ended_at → started_at → queued_at；解析失败返回 None。"""
        for key in ("ended_at", "started_at", "queued_at"):
            v = rec.get(key)
            if not v:
                continue
            try:
                return time.mktime(time.strptime(v, "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, TypeError):
                continue
        return None

    @staticmethod
    def purge_old(file_days=None, record_days=None):
        """清理过期任务数据，返回统计。

        - 文件（logs/{rid}*.log、logs/evidence/ 截图、workdir/{rid}/）：基准时间超过
          file_days 天的终态记录删除；evidence 不关联 run_id，按文件 mtime 清理。
        - runs.jsonl 记录行：基准时间超过 record_days 天的终态记录整行移除。
        - running / queued 记录及其文件绝不碰。
        """
        file_days = file_days if file_days is not None else Runner._FILE_RETENTION_DAYS
        record_days = record_days if record_days is not None else Runner._RECORD_RETENTION_DAYS
        now = time.time()
        file_cutoff = now - file_days * 86400
        rec_cutoff = now - record_days * 86400
        stats = {"records_removed": 0, "logs_removed": 0, "workdirs_removed": 0,
                 "evidence_removed": 0, "skipped_active": 0, "freed_bytes": 0,
                 "file_days": file_days, "record_days": record_days}

        def _dir_size(p):
            total = 0
            for root, _dirs, files in os.walk(p):
                for fn in files:
                    try:
                        total += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
            return total

        # 1) 读 runs.jsonl，按 id 取最新行（只追加，越后越新）
        rows = []
        if os.path.isfile(paths.RUNS_FILE):
            try:
                with open(paths.RUNS_FILE, encoding="utf-8-sig") as f:
                    for line in f:
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            rows.append(json.loads(s))
                        except ValueError:
                            continue
            except OSError:
                rows = []
        latest = {}
        for rec in rows:
            rid = rec.get("id")
            if rid:
                latest[rid] = rec

        file_rids, rec_rids = set(), set()
        for rid, rec in latest.items():
            if rec.get("status") in ("running", "queued"):
                stats["skipped_active"] += 1
                continue
            ts = Runner._run_ts(rec)
            if ts is None:
                continue  # 无时间戳的记录保守不删
            if ts < file_cutoff:
                file_rids.add(rid)
            if ts < rec_cutoff:
                rec_rids.add(rid)

        # 2) 删日志：logs/{rid}.log 与 logs/{rid}-jXX.log
        if os.path.isdir(paths.LOG_DIR):
            for name in os.listdir(paths.LOG_DIR):
                full = os.path.join(paths.LOG_DIR, name)
                if not os.path.isfile(full) or not name.endswith(".log"):
                    continue
                base = name[:-4]
                if any(base == rid or base.startswith(rid + "-") for rid in file_rids):
                    try:
                        stats["freed_bytes"] += os.path.getsize(full)
                        os.remove(full)
                        stats["logs_removed"] += 1
                    except OSError:
                        pass

        # 3) 删 evidence 截图：按 mtime（文件名不带 run_id）
        ev_dir = os.path.join(paths.LOG_DIR, "evidence")
        if os.path.isdir(ev_dir):
            for name in os.listdir(ev_dir):
                full = os.path.join(ev_dir, name)
                try:
                    if os.path.isfile(full) and os.path.getmtime(full) < file_cutoff:
                        stats["freed_bytes"] += os.path.getsize(full)
                        os.remove(full)
                        stats["evidence_removed"] += 1
                except OSError:
                    pass

        # 4) 删 workdir 目录：workdir/{rid}/（批次父目录含子任务 jobs/，整目录删）
        if os.path.isdir(paths.WORK_ROOT):
            for name in os.listdir(paths.WORK_ROOT):
                full = os.path.join(paths.WORK_ROOT, name)
                if not os.path.isdir(full) or name not in file_rids:
                    continue
                sz = _dir_size(full)
                shutil.rmtree(full, ignore_errors=True)
                if not os.path.exists(full):
                    stats["workdirs_removed"] += 1
                    stats["freed_bytes"] += sz

        # 5) 删 runs.jsonl 记录行：批量原子重写
        if rec_rids and os.path.isfile(paths.RUNS_FILE):
            kept = []
            ok = True
            try:
                with open(paths.RUNS_FILE, encoding="utf-8-sig") as f:
                    for line in f:
                        s = line.strip()
                        drop = False
                        if s:
                            try:
                                drop = json.loads(s).get("id") in rec_rids
                            except ValueError:
                                drop = False
                        if not drop:
                            kept.append(line if line.endswith("\n") else line + "\n")
            except OSError:
                ok = False
            if ok:
                tmp = paths.RUNS_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(kept)
                os.replace(tmp, paths.RUNS_FILE)
                stats["records_removed"] = len(rec_rids)

        return stats

    @staticmethod
    def _count_runs():
        """runs.jsonl 去重后的记录总数（与历史页同口径：按 id 去重）。"""
        if not os.path.isfile(paths.RUNS_FILE):
            return 0
        seen = set()
        try:
            with open(paths.RUNS_FILE, encoding="utf-8-sig") as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rid = json.loads(s).get("id")
                    except ValueError:
                        continue
                    if rid:
                        seen.add(rid)
        except OSError:
            return 0
        return len(seen)

    @classmethod
    def maybe_purge_old(cls):
        """自动清理：记录数超阈值 且 距上次 >24h 才执行。进程级，并发安全。
        手动按钮直接调 purge_old()，不受此数量门槛限制。"""
        now = time.time()
        if now - cls._last_purge_ts < cls._PURGE_INTERVAL:
            return None
        with cls._purge_lock:
            now = time.time()
            if now - cls._last_purge_ts < cls._PURGE_INTERVAL:
                return None
            cls._last_purge_ts = now  # 先记时间戳，避免门槛不达时反复读文件统计
            # 数量门槛：记录总数未超阈值时不自动清理（保留历史查询能力）
            if cls._count_runs() <= cls._PURGE_MIN_RECORDS:
                return None
        try:
            return cls.purge_old()
        except Exception:
            return None

    @staticmethod
    def delete_run(run_id):
        """删除一条已结束的历史记录（行级重写 + 原子替换）。

        运行中/排队中的记录拒绝删除（返回 "active"），避免状态机与前端失步。
        返回 True 表示删到；False 表示 id 不存在。
        """
        if not os.path.isfile(paths.RUNS_FILE):
            return False
        rows, hit, latest = [], False, None
        try:
            with open(paths.RUNS_FILE, encoding="utf-8-sig") as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except ValueError:
                        rows.append(s)
                        continue
                    if rec.get("id") == run_id:
                        hit = True
                        latest = rec
                        continue
                    rows.append(s)
        except OSError:
            return False
        if not hit:
            return False
        # runs.jsonl 只追加；较早的 running 行不能覆盖后续 stopped/failed 终态。
        if latest and latest.get("status") in ("running", "queued"):
            return "active"
        tmp = paths.RUNS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for s in rows:
                f.write(s + "\n")
        os.replace(tmp, paths.RUNS_FILE)
        return True

    @staticmethod
    def _draft_activity(run_id):
        """连草稿删除前的活动门禁；状态不确定时保守阻断。"""
        try:
            lock = status.lock_diag()
        except Exception as e:
            return f"导出锁状态无法确认: {e}"
        if lock.get("exists"):
            return f"导出锁仍存在: {lock.get('path') or ''}"
        for other in Runner.history(2000):
            if other.get("id") != run_id and other.get("status") in ("running", "queued"):
                return f"仍有 Console 任务活动: {other.get('id')}"
        try:
            watcher = status.watcher_info()
        except Exception as e:
            return f"watcher 活动状态无法确认: {e}"
        if any(x.get("pid_state") == "alive" for x in watcher.get("locks") or []):
            return "watcher 正在处理剧集，不能删除草稿"
        return ""

    @staticmethod
    def _console_draft_references():
        """只读扫描 Console 单层与 v2 jobs/<child>/ 嵌套账本。"""
        if not os.path.isdir(paths.WORK_ROOT):
            return {}
        refs = {}
        try:
            names = os.listdir(paths.WORK_ROOT)
        except OSError:
            return None
        manifest_paths = []
        for name in names:
            root = os.path.join(paths.WORK_ROOT, name)
            manifest_paths.append(os.path.join(root, _cleanup_manifest.MANIFEST_NAME))
            jobs_root = os.path.join(root, "jobs")
            if not os.path.isdir(jobs_root):
                continue
            try:
                children = os.listdir(jobs_root)
            except OSError:
                return None
            for child in children:
                manifest_paths.append(os.path.join(
                    jobs_root, child, _cleanup_manifest.MANIFEST_NAME))
        for mp in manifest_paths:
            if not os.path.isfile(mp):
                continue
            try:
                with open(mp, encoding="utf-8") as f:
                    data = json.load(f)
                items = data.get("items") if isinstance(data, dict) else None
                if not isinstance(items, list):
                    return None
            except (OSError, ValueError, TypeError):
                return None
            owner = str(data.get("run_id") or os.path.basename(os.path.dirname(mp)))
            for it in items:
                if not isinstance(it, dict) or it.get("scope") != "draft" or not it.get("path"):
                    continue
                key = os.path.normcase(os.path.realpath(os.path.abspath(it["path"])))
                refs.setdefault(key, set()).add(str(it.get("run_id") or owner))
        return refs

    @staticmethod
    def clean_run(run_id, include_drafts=False, job_id=None):
        """清理 v1 单剧、v2 父批次，或 v2 的单个子任务（job_id）。

        父清理只汇总各子账本，不重复拥有子产物；子任务清理只动该子账本，
        并把 cleaned_* 标记写回父记录里对应的 job，供历史页子行展示。
        """
        if not re.match(r"^[A-Za-z0-9_-]+$", run_id or ""):
            return False
        rec = Runner.get_run(run_id)
        if not rec:
            return False
        if job_id:
            if rec.get("schema_version") != 2:
                return False
            child = next((j for j in rec.get("jobs") or []
                          if j.get("id") == job_id), None)
            if not child:
                return False
            if child.get("status") in ("running", "queued"):
                return "active"
            # 父批次仍在跑时不碰子产物，避免与调度器写盘交叉
            if rec.get("status") in ("running", "queued"):
                return "active"
            out = Runner._clean_record(child, include_drafts, write_back=False)
            latest = Runner.get_run(run_id) or rec
            snap = dict(latest)
            jobs = []
            for j in latest.get("jobs") or []:
                jj = dict(j)
                if jj.get("id") == job_id:
                    jj.update(out.get("cleaned") or {})
                jobs.append(jj)
            snap["jobs"] = jobs
            Runner._append_run_record(snap)
            return out
        if rec.get("status") in ("running", "queued"):
            return "active"
        if rec.get("schema_version") != 2:
            return Runner._clean_record(rec, include_drafts)
        results = [Runner._clean_record(child, include_drafts)
                   for child in rec.get("jobs") or []]
        try:
            os.rmdir(os.path.join(rec.get("workdir") or "", "jobs"))
        except OSError:
            pass
        results.append(Runner._clean_record(rec, False))
        return {
            "removed": [p for r in results for p in r["removed"]],
            "freed": sum(r["freed"] for r in results),
            "planned": [p for r in results for p in r["planned"]],
            "blocked": [p for r in results for p in r["blocked"]],
            "failed": [p for r in results for p in r["failed"]],
            "warnings": [p for r in results for p in r["warnings"]],
            "notes": [f"已按 {len(results) - 1} 个子账本分别清理"]
                     + [p for r in results for p in r["notes"]],
            "include_drafts": bool(include_drafts),
            "residual": sum(max(0, r.get("residual") or 0) for r in results),
            "residual_drafts": [p for r in results for p in r.get("residual_drafts") or []],
            "audit_path": results[-1].get("audit_path") or "",
        }

    @staticmethod
    def _draft_version_dirs(projects_root, base_name):
        """基础草稿名 → 草稿根下实际存在的所有版本目录名（基础版 + 各克隆版）。

        命名约定与 stream_manifest.version_profile / cover_watch 一致：克隆草稿叫
        「<基础名>_<版本>」（基础版 a 不带后缀）。Console 的 cleanup_manifest.draft_names
        常只登记基础名，克隆版（_b/_c…）被漏登记，导致「连草稿清理」漏删克隆版、
        还误判成无残留。这里按命名约定把实际存在的版本目录都枚举出来，归属仍由
        _clean_record 的 owner / 草稿根 / 引用校验把关。只认短英文数字版本后缀，
        排除「_备份」「_2024」这类人工目录。
        """
        out = []
        if not projects_root or not base_name:
            return out
        base = str(base_name)
        if os.path.isdir(os.path.join(projects_root, base)):
            out.append(base)
        prefix = base + "_"
        try:
            for entry in os.listdir(projects_root):
                if not entry.startswith(prefix):
                    continue
                suffix = entry[len(prefix):]
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,7}", suffix or ""):
                    continue
                if os.path.isdir(os.path.join(projects_root, entry)):
                    out.append(entry)
        except OSError:
            pass
        return out

    @staticmethod
    def _clean_record(rec, include_drafts=False, write_back=True):
        """清理一条已物化记录；始终保留 state 与 artifact。

        write_back=False 时不回写顶层记录，只把 cleaned_* 字段随返回值交给
        调用方（v2 子任务清理要把标记写进父记录的对应 job 里）。
        """
        run_id = rec["id"]
        log_path = os.path.abspath(rec.get("log_path")
                                   or os.path.join(paths.LOG_DIR, run_id + ".log"))
        work_path = os.path.abspath(rec.get("workdir")
                                    or os.path.join(paths.WORK_ROOT, run_id))
        if not paths.within(work_path, paths.WORK_ROOT) or not paths.within(log_path, paths.LOG_DIR):
            raise ValueError("记录中的日志/工作目录不在 Console 白名单内，保守停止清理")
        discovered = list(_cleanup_ui_source.discover(work_path))
        jobs_root = None
        if rec.get("schema_version") == 2:
            # 父账本不拥有任何子任务产物；尤其不能把 jobs/ 当父级 intermediate 递归删除。
            jobs_root = os.path.join(work_path, "jobs")
            discovered = [a for a in discovered if not paths.within(a.path, jobs_root)]
        arts = [a for a in discovered if a.scope != "draft"]
        known = paths.known_roots()
        projects_root = os.path.abspath(known.get("projects") or "") if known.get("projects") else ""
        raw_drafts = [a for a in discovered
                      if a.scope == "draft" and os.path.exists(a.path)] if include_drafts else []
        if include_drafts:
            # 旧版 UI 账本只写了 draft_names、没登记 scope=draft 条目。即使已有部分
            # 草稿条目，也要补齐其余明确登记版本；按 realpath 去重并保留原账本归属。
            seen_draft_paths = {os.path.normcase(os.path.realpath(a.path)) for a in raw_drafts}
            try:
                names = _cleanup_manifest.load(work_path).get("draft_names") or []
            except Exception:
                names = []
            registered = set(names)
            for nm in names:
                for cand in Runner._draft_version_dirs(projects_root, nm):
                    dp = os.path.join(projects_root, cand)
                    if os.path.basename(os.path.abspath(dp)) != cand:
                        continue
                    key = os.path.normcase(os.path.realpath(dp))
                    if key in seen_draft_paths:
                        continue
                    # draft_names 明确登记的名称才有当前 run 归属；同前缀克隆只进入
                    # 候选/残留复查，不能仅凭命名合成为当前 run 所有。
                    owned = cand in registered
                    raw_drafts.append(_cleanup_engine.Artifact(
                        os.path.abspath(dp), "draft",
                        reason="manifest draft_names" if owned else "unregistered clone",
                        source="ledger", run_id=run_id, draft=cand,
                        owner={"kind": "draft", "ref": run_id} if owned else {}))
                    seen_draft_paths.add(key)
        if os.path.isfile(log_path) and paths.within(log_path, paths.LOG_DIR):
            arts.append(_cleanup_engine.Artifact(
                os.path.abspath(log_path), "log",
                reason="console run log", source="console_log"))

        base_roots = [os.path.abspath(work_path), os.path.abspath(paths.LOG_DIR)]
        base_items, warnings = _cleanup_engine.plan(
            arts, ("log", "intermediate"), roots=base_roots)
        blocked, draft_candidates = [], []
        run_refs = Runner._console_draft_references() if raw_drafts else {}

        def block(a, reason):
            blocked.append({"path": a.path, "scope": a.scope, "reason": reason})

        for a in raw_drafts:
            owner = a.owner or {}
            if (a.source not in ("ledger", "manifest") or a.run_id != run_id
                    or owner.get("kind") != "draft" or owner.get("ref") != run_id):
                block(a, "草稿没有当前 run 的明确账本归属，保守保留")
                continue
            if not a.draft or a.draft != os.path.basename(os.path.abspath(a.path)):
                block(a, "账本草稿名与路径不一致，保守保留")
                continue
            real = os.path.realpath(a.path)
            if (not projects_root or os.path.islink(a.path) or not os.path.isdir(a.path)
                    or os.path.normcase(os.path.dirname(real))
                    != os.path.normcase(os.path.realpath(projects_root))):
                block(a, "草稿不是剪映草稿根下的直接子目录，保守保留")
                continue
            if run_refs is None:
                block(a, "无法确认其他 Console 任务的草稿归属，保守保留")
                continue
            others = run_refs.get(os.path.normcase(real), set()) - {run_id}
            if others:
                block(a, "草稿仍被其他 run 引用: " + "、".join(sorted(others)[:3]))
                continue
            draft_candidates.append(a)

        draft_items, draft_warnings = ([], [])
        if draft_candidates:
            draft_items, draft_warnings = _cleanup_engine.plan(
                draft_candidates, ("draft",), roots=[projects_root])
        warnings.extend(draft_warnings)
        try:
            import manual_guard as mg
            owners = (mg.referenced_owners(projects_root)
                      if any(a.scope in ("intermediate", "draft")
                             for a in base_items + draft_items) else {})
        except Exception:
            owners = None

        params = rec.get("params") or {}
        protected = [rec.get("series_dir") or params.get("series_dir"), known.get("series")]
        if rec.get("schema_version") == 2:
            protected.extend(j.get("series_dir") for j in rec.get("jobs") or [])
        protected = [os.path.abspath(p) for p in protected if p]
        activity = Runner._draft_activity(run_id) if draft_items else ""
        valid_drafts = []
        for a in draft_items:
            valid, stopped = _cleanup_engine.validate(
                [a], roots=[projects_root], protected_roots=protected,
                active_check=lambda _item: activity,
                reference_owners=owners, require_references=True,
                ignore_references=[a.draft], require_owner=True, run_id=run_id)
            valid_drafts.extend(valid)
            blocked.extend(stopped)

        valid_base, base_blocked = _cleanup_engine.validate(
            base_items, roots=base_roots, protected_roots=protected,
            reference_owners=owners, require_references=True,
            ignore_references=[a.draft for a in valid_drafts])
        blocked.extend(base_blocked)
        valid = valid_drafts + valid_base
        policy = "console_history+drafts" if include_drafts else "console_history"
        preview = _cleanup_engine.apply(
            valid, dry_run=True, audit_policy=policy, blocked=blocked)
        result = _cleanup_engine.apply(
            valid, dry_run=False, audit_policy=policy, blocked=blocked)
        removed = [e["path"] for e in result["deleted"]]

        # 空 workdir 才删（state、成品或账本还在则保留目录）。
        if os.path.isdir(work_path) and paths.within(work_path, paths.WORK_ROOT):
            try:
                os.rmdir(work_path)
                removed.append(work_path)
            except OSError:
                pass
        notes = []
        if include_drafts and not raw_drafts:
            notes.append("没有账本明确归属于该任务的现存草稿；未按草稿名猜测删除")

        # 清理后复查：按本次口径统计仍存在的可清理项。成品(artifact)与断点(state)不算残留。
        # 只有 residual==0 才允许界面显示「已清理」并收起清理入口；否则必须还能再清一次。
        residual, residual_drafts = 0, []
        try:
            for a in _cleanup_ui_source.discover(work_path):
                if jobs_root and paths.within(a.path, jobs_root):
                    continue
                if a.scope in ("log", "intermediate") and os.path.exists(a.path):
                    residual += 1
            if include_drafts:
                try:
                    _names = _cleanup_manifest.load(work_path).get("draft_names") or []
                except Exception:
                    _names = []
                for nm in _names:
                    for cand in Runner._draft_version_dirs(projects_root, nm):
                        residual += 1
                        residual_drafts.append(cand)
        except Exception:
            residual = -1  # 复查失败：未知，前端保留清理入口

        # 清理结果写回 run 记录（只追加最新行），前端据此展示「已清理」徽标与审计明细。
        # 即便无可删项（已无残留）或存在阻断，也记录本次动作，让用户能追溯是否清理过。
        cleaned = {
            "cleaned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "cleaned_count": len(removed),
            "cleaned_freed": result["freed"],
            "cleaned_blocked": len(result.get("blocked") or []),
            "cleaned_failed": len(result.get("failed") or []),
            "cleaned_include_drafts": bool(include_drafts),
            "cleaned_audit_path": result.get("audit_path") or "",
            "cleaned_residual": residual,
            "cleaned_residual_drafts": residual_drafts,
        }
        if write_back:
            latest = Runner.get_run(run_id)
            if latest:
                snap = dict(latest)
                snap.update(cleaned)
                Runner._append_run_record(snap)

        return {"removed": removed, "freed": result["freed"],
                "planned": preview["deleted"], "blocked": result["blocked"],
                "failed": result["failed"], "warnings": warnings, "notes": notes,
                "include_drafts": bool(include_drafts),
                "residual": residual, "residual_drafts": residual_drafts,
                "audit_path": result.get("audit_path") or "",
                "cleaned": cleaned}
