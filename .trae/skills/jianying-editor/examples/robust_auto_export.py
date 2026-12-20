# -*- coding: utf-8 -*-
import os
import re
import sys
import json
import time
import shutil
import argparse
import traceback
import ctypes
import threading
import psutil
import subprocess
import winreg

# pythonw 托管下每起一个控制台子进程都会弹黑框：ffprobe 一律隐藏
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 输出流统一 UTF-8：重定向到文件/GBK 控制台时，打印 emoji 不再抛 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ========== 1. 环境与依赖修复 (打包关键) ==========
def _init_frozen_env():
    """修复 PyInstaller 打包后的环境问题"""
    if getattr(sys, 'frozen', False):
        os.chdir(os.path.dirname(sys.executable))
        try:
            import comtypes.client
            _ = comtypes.client.CreateObject
        except ImportError: pass
        if hasattr(sys, '_MEIPASS'):
            os.environ['PATH'] = sys._MEIPASS + os.pathsep + os.environ.get('PATH', '')

_init_frozen_env()

import uiautomation as uia

# ========== 1b. 失败分类器（第 3 项，lib/failure_class.py）==========
# 从仓库 lib 目录导入分类器；导入失败时退化为旧的关键词重试行为，保证脚本独立可用。
_HERE_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(_HERE_DIR))))
_LIB_DIR = os.path.join(_REPO_ROOT, "lib")
_PIPE_DIR = os.path.join(_REPO_ROOT, "pipeline")


def _require_repo_layout():
    """上探仓库依赖层；找不到时给出布局说明，而不是裸 ModuleNotFoundError。"""
    missing = [rel for rel in ("lib/jianying_launch.py", "lib/jianying_proc.py",
                               "pipeline/export_config.py", "pipeline/draft_io.py")
               if not os.path.isfile(os.path.join(_REPO_ROOT, *rel.split("/")))]
    if missing:
        raise ImportError(
            "未找到仓库依赖层，robust_auto_export.py 不能脱离仓库单独使用。\n"
            "支持的唯一布局：<repo>/.trae/skills/jianying-editor/examples/robust_auto_export.py\n"
            f"本次按上探推算的仓库根：{_REPO_ROOT}\n"
            f"缺失：{', '.join(missing)}\n"
            "请把整个仓库（含 lib/ 与 pipeline/）一起 clone/解压后再运行。"
        )


_require_repo_layout()
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
try:
    import failure_class as fc  # noqa: E402
except Exception:  # 分类器不可用时退回旧逻辑
    fc = None

# ========== 1c. 草稿写盘原语（串流恢复的唯一写回入口）==========
# 恢复必须走 pipeline/draft_io.write_draft_content：原子写 + 不变量校验 + 写时留痕。
if _PIPE_DIR not in sys.path:
    sys.path.insert(0, _PIPE_DIR)
import draft_io  # noqa: E402
from export_config import get_projects_root  # noqa: E402
import jianying_launch as jl  # noqa: E402  版本预检/候选枚举

# ========== 1c. 实例生命周期管理器（第 2 项，同目录 jy_instance.py）==========
# 四套拉起/回首页逻辑收敛到该管理器；只有它的 kill() 允许 taskkill。
import jy_instance  # noqa: E402

# ========== 2. 核心辅助类 ==========

def dprint(msg):
    print(f"[*] {msg}")


# ========== 2b. 前台归属断言（键盘兜底的前置条件）==========
# Ctrl+E / Enter 都是**全局前台**按键：剪映不在前台时，按键会落到别人窗口
# （编辑器/浏览器/资源管理器），既唤不起导出弹窗也可能造成误操作。所以发键前
# 必须先断言「前台窗口属于剪映进程」，不满足就不发、直接失败交上层重试。
_JIANYING_IMAGE = 'jianyingpro.exe'


def _fg_hwnd():
    """当前前台窗口句柄（取不到返回 0）。"""
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _pid_of_hwnd(hwnd):
    """窗口所属进程 pid（取不到返回 0）。"""
    try:
        pid = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _fg_title(hwnd=0):
    """窗口标题前 30 字符（只用于日志）。"""
    try:
        h = int(hwnd or _fg_hwnd())
        n = int(ctypes.windll.user32.GetWindowTextLengthW(h) or 0)
        if n <= 0:
            return 'unknown'
        buf = ctypes.create_unicode_buffer(n + 1)
        ctypes.windll.user32.GetWindowTextW(h, buf, n + 1)
        return (buf.value or 'unknown')[:30]
    except Exception:
        return '?'


def _feng_ok(hwnd=0):
    """归属断言：前台是否真的是剪映窗口。返回 (ok, 说明)。

    判据用「前台窗口所属进程镜像名」，不用句柄相等 —— 导出弹窗是剪映自己的
    顶层窗口，句柄与主窗口不同，但同属 JianyingPro.exe；用句柄比较会把
    「弹窗在前台」误判成「剪映不在前台」。
    """
    fg = _fg_hwnd()
    if not fg:
        return False, '取不到前台窗口句柄'
    if hwnd and fg == int(hwnd):
        return True, f'前台=剪映主窗口 hwnd={fg}'
    pid = _pid_of_hwnd(fg)
    name = ''
    try:
        name = (psutil.Process(pid).name() or '').lower() if pid else ''
    except Exception:
        name = ''
    if name == _JIANYING_IMAGE:
        return True, f'前台=剪映窗口 hwnd={fg} pid={pid}'
    return False, (f'前台不是剪映: hwnd={fg} pid={pid} 进程={name or "?"} '
                   f'标题={_fg_title(fg)}')


def _get_manager(exporter):
    """每个 Exporter 绑定一个实例管理器（懒加载）。find_exe 复用 Exporter 的路径定位。"""
    mgr = getattr(exporter, "_manager", None)
    if mgr is None:
        mgr = jy_instance.JyInstance(find_exe=exporter._find_jianying_path, log=dprint)
        exporter._manager = mgr
    return mgr


def _rebind_from_manager(exporter, required=True):
    """管理器操作后把 exporter.window 重新绑到剪映主窗口。

    教训：回退用的搜索条件不是窗口——`Name='导出'` 只是查询描述，未校验存在性
    就当成主窗口，会让后续每次读 ClassName 白等 10s 超时（看起来像剪映假死）。
    任何 rebind 路径都不能跳过存在性校验：拿不到主窗口（None）时**不覆盖**已有
    绑定；required=True 直接报错，False 只告警（自愈/收尾等允许继续的场景）。
    """
    try:
        w = _get_manager(exporter).backend.rebind_window()
    except Exception as e:
        if required:
            raise Exception(f"重绑主窗口失败（UIA 读取异常）：{e}")
        dprint(f"⚠️ 重绑窗口异常（保留旧绑定）: {e}")
        return None
    if w is None:
        msg = "未找到【剪映专业版】主窗口（保留旧绑定，不用搜索条件冒充窗口）"
        if required:
            raise Exception(f"[window_missing] 重绑主窗口失败：{msg}")
        dprint(f"⚠️ {msg}")
        return None
    exporter.window = w
    return w


def _presets_jianying_dir():
    """向上查找 pipeline/presets.json 的 jianying_dir（可选配置，读不到返回空串）。"""
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        d = os.path.dirname(d)
        if not d:
            break
        preset = os.path.join(d, "pipeline", "presets.json")
        if os.path.isfile(preset):
            try:
                with open(preset, encoding="utf-8") as f:
                    return (json.load(f).get("jianying_dir") or "").strip()
            except (OSError, ValueError):
                return ""
    return ""


def _presets_deps_root():
    """向上查找 pipeline/presets.json 的 deps_root（可选配置，读不到返回空串）。"""
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        d = os.path.dirname(d)
        if not d:
            break
        preset = os.path.join(d, "pipeline", "presets.json")
        if os.path.isfile(preset):
            try:
                with open(preset, encoding="utf-8") as f:
                    return (json.load(f).get("deps_root") or "").strip()
            except (OSError, ValueError):
                return ""
    return ""


def _find_ffprobe():
    """定位 ffprobe：JY_DEPS_ROOT → presets.json deps_root → PATH；找不到返回 None。"""
    exe = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    for base in (os.environ.get("JY_DEPS_ROOT", "").strip(), _presets_deps_root()):
        if not base:
            continue
        for rel in (os.path.join("tools", "ffmpeg", "bin", exe), os.path.join("bin", exe), exe):
            candidate = os.path.join(base, rel)
            if os.path.isfile(candidate):
                return candidate
    return shutil.which("ffprobe")


def _ffprobe_duration(path):
    """用 ffprobe 读视频真实时长（秒）；失败返回 None。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, creationflags=_NO_WINDOW)
        return float((r.stdout or "").strip())
    except Exception:
        return None


def _ffprobe_has_audio(path):
    """是否含音轨。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", path],
            capture_output=True, text=True, creationflags=_NO_WINDOW)
        return bool((r.stdout or "").strip())
    except Exception:
        return False


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _preflight_media(draft_name):
    """导出预检：把草稿引用的音视频源文件逐个校验，提前暴露损坏/缺失素材。

    剪映遇到坏素材会弹「导出文件缺失/损坏 10011」并卡在 0%，肉眼难查；
    这里在动剪映之前就校验完，返回 (可解码数量, [(路径, 原因), ...])。
    fail-closed：ffprobe 缺失只降级「解码检查」，文件存在性/大小检查恒执行，
    缺失素材不会被带进剪映。
    """
    import json
    import concurrent.futures as futures

    root = get_projects_root()
    content = os.path.join(root, draft_name, "draft_content.json")
    if not os.path.isfile(content):
        raise Exception(f"素材预检无法读取内容文件: {content}")

    ffprobe = _find_ffprobe()
    if not ffprobe:
        dprint("⚠️ 未找到 ffprobe：仅校验文件存在性/大小，跳过解码检查")

    with open(content, encoding="utf-8") as f:
        data = json.load(f)
    materials = data.get("materials") or {}
    paths = set()
    for key in ("videos", "audios"):
        for m in materials.get(key) or []:
            p = (m.get("path") or "").strip()
            if not p or p.startswith("http"):
                continue  # 网络素材/空占位不参与本地校验
            paths.add(os.path.normpath(p.replace("/", os.sep)))
    if not paths:
        return 0, []

    def check(p):
        if not os.path.isfile(p):
            return (p, "文件不存在")
        if os.path.getsize(p) < 1024:
            return (p, "文件过小/空文件")
        if not ffprobe:
            return None
        try:
            r = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", p],
                capture_output=True, text=True, timeout=90, creationflags=_NO_WINDOW)
        except Exception as e:
            return (p, f"ffprobe 调用失败: {e}")
        if r.returncode != 0 or not (r.stdout or "").strip():
            errs = [l for l in (r.stderr or "").strip().splitlines() if l.strip()]
            last = errs[-1] if errs else "无法解码"
            if last.startswith(p + ":"):
                last = last[len(p) + 1:]  # ffprobe 的错误行自带路径，去掉避免重复
            return (p, last.strip()[:120])
        return None

    problems = []
    with futures.ThreadPoolExecutor(max_workers=8) as pool:
        for res in pool.map(check, sorted(paths)):
            if res:
                problems.append(res)
    return len(paths) - len(problems), problems


# ========== 进度可见性（进度文件 + 定时 toast + 任务流程记录） ==========
_last_progress_write = [0.0]
_last_progress_toast = [0.0]
# 进度采样（只留最近 60s）：用于算 MB/s；分片合并/改名导致体积回零时自动重置基线
_PROGRESS_SAMPLES = []
# 通知两条机制并存：时间驱动每 300s 一条 + 里程碑 25%/50%/75% 各一条（同档不重复）；
# 里程碑估算不出百分比时直接跳过不弹（宁可少报，也不发假百分比）
_PROGRESS_TOAST_EVERY_S = 300.0
_PROGRESS_TOAST_AT = (25, 50, 75)
_PROGRESS_TOASTED = set()

# 本次任务上下文 + 主流程记录：全部写进 <output>.progress.json
# 查进度时先看这个 json：status/stage/attempt/flow/errors 就能还原整个任务
_TASK = {"draft": None, "output": None, "move": False, "attempt": 1, "attempts_max": 1,
         "status": "running", "stage": None, "start_time": None, "expected_duration": None,
         "real_file": None, "errors": [],
         # 预期成品体积（上一版成品 size，任务启动时采样一次）；拿不到为 None
         "expected_bytes": None, "total_source": None,
         "phase": None, "failure_class": None, "recovery_action": None}
_FLOW = []
_PREFLIGHT_DONE = [False]


def _flow(step):
    """记录一条主流程节点并立刻落盘（不打印，调用处自行 dprint）。"""
    _FLOW.append({"t": time.strftime("%H:%M:%S"), "step": str(step)})
    _flush_task()


def _flush_task(done=False, final_file=None, duration=None, cover=None):
    """按当前上下文刷新进度 json（失败静默，不影响导出）。"""
    if not _TASK.get("output"):
        return
    _write_progress(_TASK["output"], _TASK.get("real_file"),
                    _TASK.get("expected_duration"),
                    _TASK.get("start_time") or time.time(),
                    done=done, final_file=final_file, duration=duration, cover=cover)


def _archived_exports(output_path, limit=5):
    """同目录历史归档成品 [(版号, 尺寸)]，v1 最新；供预期体积回退。"""
    if not output_path:
        return []
    stem, ext = os.path.splitext(os.path.abspath(output_path))
    out = []
    for n in range(1, limit + 1):
        p = f"{stem}.v{n}{ext}"
        try:
            if os.path.isfile(p):
                size = os.path.getsize(p)
                if size > 0:
                    out.append((n, size))
        except OSError:
            continue
    return out


_CALIB_FILE = os.path.join(_PIPE_DIR, "_export_calibration.json")
_CALIB_KEEP = 30      # 每个分辨率键保留最近样本数
_CALIB_MIN = 1        # 同分辨率样本达到该数量就用自校准码率（体积/时长与编码速度无关，一条即可信）


def _draft_canvas_key(draft_name):
    """草稿画布尺寸 "1080x1920"，作为自校准样本的分组键（导出分辨率≈画布）。

    canvas_config 是 draft_content.json 的第一个字段，只读文件头 64KB；
    整份文件动辄几十 MB，全量解析太贵。
    """
    if not draft_name:
        return "unknown"
    try:
        p = os.path.join(get_projects_root(), draft_name, "draft_content.json")
        with open(p, encoding="utf-8-sig", errors="ignore") as f:
            head = f.read(65536)
    except Exception:
        return "unknown"
    m = re.search(r'"canvas_config"\s*:\s*\{([^{}]*)\}', head)
    if not m:
        return "unknown"
    w = re.search(r'"width"\s*:\s*(\d+)', m.group(1))
    h = re.search(r'"height"\s*:\s*(\d+)', m.group(1))
    return f"{w.group(1)}x{h.group(1)}" if (w and h) else "unknown"


def _load_calibration():
    try:
        with open(_CALIB_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _calibrated_bytes_per_sec(draft_name):
    """同分辨率历史导出的 bytes/s 中位数；样本不足返回 (None, 已有样本数)。"""
    key = _draft_canvas_key(draft_name)
    if key == "unknown":
        return None, 0
    vals = []
    for s in (_load_calibration().get("samples") or []):
        try:
            if s.get("key") == key:
                v = float(s.get("bytes_per_s") or 0)
                if v > 0:
                    vals.append(v)
        except (TypeError, ValueError):
            continue
    vals = vals[-_CALIB_KEEP:]
    if len(vals) < _CALIB_MIN:
        return None, len(vals)
    vals.sort()
    mid = len(vals) // 2
    return (vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0), len(vals)


def _record_calibration(draft_name, duration_s, size_bytes):
    """成品落盘后记一条「分辨率/时长/体积」样本：下次首次导出就有真实码率基准。"""
    try:
        duration_s = float(duration_s or 0)
        size_bytes = int(size_bytes or 0)
    except (TypeError, ValueError):
        return
    if duration_s <= 0 or size_bytes <= 0:
        return
    key = _draft_canvas_key(draft_name)
    if key == "unknown":
        return
    groups = {}
    for s in (_load_calibration().get("samples") or []):
        if isinstance(s, dict) and s.get("key"):
            groups.setdefault(s["key"], []).append(s)
    groups.setdefault(key, []).append({
        "key": key, "duration_s": round(duration_s, 1),
        "mb": round(size_bytes / 1048576.0, 1),
        "bytes_per_s": round(size_bytes / duration_s, 1),
        "draft": draft_name,
        "t": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    samples = []
    for arr in groups.values():
        samples.extend(arr[-_CALIB_KEEP:])
    try:
        tmp = _CALIB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"samples": samples}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _CALIB_FILE)
    except OSError:
        pass


def _expected_export_bytes(output_path, expected_duration=None, draft_name=None):
    """预期成品体积（字节, 来源）：上一版成品 > 归档副本 > 上次完成记录 > 时长估算。

    上一版成品就是 job.json → video.outputs[].size_bytes 记的那个文件本身（同一个数），
    直接量文件即可，不为导出链新增 job 目录依赖。同版本重跑前旧成品会被改名成
    `<stem>.v1.mp4`（archive_stale_outputs），输出路径上就没有旧文件了；归档副本
    就在同目录、体积同样可靠，所以排在第二优先。都拿不到返回 (None, "无估算")。
    """
    try:
        if output_path and os.path.isfile(output_path):
            size = os.path.getsize(output_path)
            if size > 0:
                return size, "上一版成品"
    except OSError:
        pass
    for n, size in _archived_exports(output_path):
        return size, f"归档副本 .v{n}"
    # 上次完成时的进度记录（只认 done，避免把本次运行中的半成品 MB 当总量）
    try:
        final_path, side_path = _progress_paths(output_path)
        for p in (final_path, side_path):
            if not os.path.isfile(p):
                continue
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
            if not rec.get("done"):
                continue
            mb = rec.get("final_mb") or rec.get("exported_mb")
            if mb and float(mb) > 0:
                return float(mb) * 1048576, "上次进度记录"
    except Exception:
        pass
    # 同系列其它账号的成品（_a/_b/_c 只换预设层，时长一致）：体积最接近的估算源。
    # 重导同一条时上一版已删、也没有归档，靠这条兜住，避免长期「无估算」拿不到百分比。
    try:
        bundle = os.path.dirname(os.path.abspath(output_path))
        base = os.path.basename(bundle)
        root = os.path.dirname(bundle)
        stem = re.sub(r"_[a-z]$", "", base)
        for name in sorted(os.listdir(root)):
            if name == base or not re.fullmatch(re.escape(stem) + r"(_[a-z])?", name):
                continue
            p = os.path.join(root, name, name + ".mp4")
            if os.path.isfile(p):
                size = os.path.getsize(p)
                if size > 0:
                    return size, f"同系列成品 {name}"
    except OSError:
        pass
    if expected_duration and expected_duration > 0:
        # 首次导出：优先用同分辨率历史成品算出的真实码率（自校准），再退经验常数
        bps, n = _calibrated_bytes_per_sec(draft_name)
        if bps:
            return expected_duration * bps, f"自校准码率（同分辨率 {n} 次样本）"
        est = expected_duration * _EST_BYTES_PER_SEC
        if est > 0:
            return est, "时长估算"
    return None, "无估算"


def _progress_rate_mbps(size, now, window=60.0):
    """最近 window 秒的平均写入速率（MB/s）；体积回落（分片→正式文件）时重置基线。"""
    if size <= 0:
        return None
    if _PROGRESS_SAMPLES and size < _PROGRESS_SAMPLES[-1][1]:
        _PROGRESS_SAMPLES.clear()
    _PROGRESS_SAMPLES.append((now, size))
    cutoff = now - window
    while len(_PROGRESS_SAMPLES) > 2 and _PROGRESS_SAMPLES[0][0] < cutoff:
        _PROGRESS_SAMPLES.pop(0)
    base_t, base_size = _PROGRESS_SAMPLES[0]
    dt = now - base_t
    if dt < 5 or size <= base_size:
        return None
    return (size - base_size) / 1048576.0 / dt


def _progress_snapshot(real_export_file, expected_duration=None, size=None):
    """统一进度口径：复用体积采样与 `_TASK["expected_bytes"]`，不另起一套数据源。

    `size` 可由调用方传入：剪映 5.9 导出中途写的是 UUID 临时名，
    只 stat `real_export_file` 会一直读到 0，必须用看门狗统计的总体积。
    """
    if size is None:
        size = _export_progress_size(real_export_file)
    total = _TASK.get("expected_bytes")
    pct = min(99, int(size / total * 100)) if (total and total > 0 and size > 0) else None
    rate = _progress_rate_mbps(size, time.time())
    eta_s = None
    if pct is not None and rate and rate > 0 and total > size:
        eta_s = int((total - size) / 1048576.0 / rate)
    return {"size": size, "total": total, "percent": pct, "rate": rate, "eta_s": eta_s}


def _fmt_progress(snap):
    """`4.2/8.7 GB（48%）约剩 12 分钟`；算不出来时明确写「无估算」，绝不留空。

    尾段索引一次性写入会让速度失真，所以剩余时间一律标「约」，不装精确。
    """
    size_gb = snap["size"] / 1073741824
    if not snap.get("total"):
        return f"{size_gb:.1f} GB（无估算）"
    total_gb = snap["total"] / 1073741824
    if snap.get("percent") is None:
        return f"{size_gb:.1f}/{total_gb:.1f} GB（无估算）"
    text = f"{size_gb:.1f}/{total_gb:.1f} GB（{snap['percent']}%）"
    if snap.get("eta_s") is not None:
        text += f" 约剩 {max(1, int(round(snap['eta_s'] / 60)))} 分钟"
    return text


def _estimate_percent(real_export_file, expected_duration):
    """体积估算百分比（封顶 99%）；无法估算时返回「无估算」，不再返回空值。"""
    snap = _progress_snapshot(real_export_file, expected_duration)
    return "无估算" if snap["percent"] is None else f"约 {snap['percent']}%"


def _progress_toast_due(snap):
    """跨过 25%/50%/75% 各通知一次；百分比算不出来时不通知（不发假百分比）。"""
    pct = snap.get("percent")
    crossed = [th for th in _PROGRESS_TOAST_AT
               if pct is not None and pct >= th and th not in _PROGRESS_TOASTED]
    if not crossed:
        return False
    _PROGRESS_TOASTED.update(crossed)  # 一次跨多档（如 20%→60%）只弹一条
    return True


def _progress_toast_text(draft_name, snap, output_path):
    """通知正文：草稿名 + 体积/百分比/约剩时间 + 成品路径。"""
    return f"{draft_name}  {_fmt_progress(snap)}\n{output_path}"


def _progress_paths(output_path):
    """进度 json 的两个落点（都返回绝对路径）。

    运行中 → `L\\<剧名>.progress.json`（与剧名目录同级）
        不预建剧名目录，剪映才会把成品直接写进 `L\\<剧名>\\`，而不是 `剧名(1)`。
    完成   → `L\\<剧名>\\<剧名>.mp4.progress.json`（与 mp4、封面同目录）
    """
    out = os.path.abspath(output_path)
    bundle = os.path.dirname(out)
    side = os.path.join(os.path.dirname(bundle), os.path.basename(bundle) + ".progress.json")
    return out + ".progress.json", side


def _write_progress(output_path, real_export_file, expected_duration, start_time,
                    done=False, final_file=None, duration=None, cover=None, snap=None):
    """任务进度 + 主流程 json，关键节点即时刷新。

    运行中写同级 `<剧名>.progress.json`，完成时改写到剧名目录内并与 mp4/封面同目录。
    进度口径统一走 `_progress_snapshot`（体积/预期总量/速率一次算），不另造一套。
    """
    import json
    if not output_path:
        return
    # 草稿不存在时一律不落盘：测试/探测用假草稿跑导出，不应在真实导出根留下
    # `__fake__.progress.json` 这类残留（导出结果仍由退出码/日志上报）。
    _draft = _TASK.get("draft")
    if _draft:
        try:
            if not os.path.isfile(os.path.join(get_projects_root(), _draft,
                                               "draft_content.json")):
                return
        except Exception:
            # 草稿根解析失败（ConfigError 等）时同样不落盘，导出结果仍由退出码上报
            return
    if snap is None:
        snap = _progress_snapshot(real_export_file, expected_duration)
    rec = {
        "task": "剪映导出",
        "draft": _TASK.get("draft"),
        "output": output_path,
        "move": bool(_TASK.get("move")),
        "status": "success" if done else (_TASK.get("status") or "running"),
        "stage": _TASK.get("stage"),
        "attempt": _TASK.get("attempt"),
        "attempts_max": _TASK.get("attempts_max"),
        "done": done,
        "exported_mb": round(snap["size"] / 1048576, 1),
        "total_mb": round(snap["total"] / 1048576, 1) if snap.get("total") else None,
        "total_source": _TASK.get("total_source"),
        "elapsed_s": int(time.time() - start_time) if start_time else 0,
        "percent": "无估算" if snap.get("percent") is None else f"约 {snap['percent']}%",
        "percent_value": snap.get("percent"),
        "rate_mbps": round(snap["rate"], 1) if snap.get("rate") else None,
        "eta_s": snap.get("eta_s"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "flow": list(_FLOW),
        "errors": list(_TASK.get("errors") or []),
        "phase": _TASK.get("phase"),
        "failure_class": _TASK.get("failure_class"),
        "recovery_action": _TASK.get("recovery_action"),
    }
    if done and final_file:
        try:
            rec["final_mb"] = round(os.path.getsize(final_file) / 1048576, 1)
        except OSError:
            pass
        rec["percent"] = "100%"
        if duration:
            rec["duration_s"] = round(duration, 1)
        if cover:
            rec["cover"] = cover
    final_path, side_path = _progress_paths(output_path)
    target = final_path if (done and final_file) else side_path
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        if target == final_path and os.path.isfile(side_path):
            os.remove(side_path)  # 收尾后只留成品目录里那一份
    except Exception:
        pass


def _toast_safe(title, msg):
    """toast 通知（失败静默，不影响导出主流程）。"""
    try:
        _scripts = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")
        if _scripts not in sys.path:
            sys.path.insert(0, os.path.abspath(_scripts))
        from utils.notifier import toast
        toast(title, msg)
    except Exception:
        pass


def _export_progress_size(path):
    """导出中产物体积（字节）：文件=自身大小；文件夹=内含文件总大小；不存在=0。
    供看门狗判断导出是否仍在推进。path 可能无 .mp4 后缀，两种形态都试。
    """
    if not path:
        return 0
    cands = [path] if path.lower().endswith(".mp4") else [path, path + ".mp4"]
    total = 0
    for c in cands:
        if os.path.isfile(c):
            try: total += os.path.getsize(c)
            except OSError: pass
        elif os.path.isdir(c):
            for root_dir, _dirs, files in os.walk(c):
                for f in files:
                    try: total += os.path.getsize(os.path.join(root_dir, f))
                    except OSError: pass
    return total


def _find_export_in_dir(search_dir, safe_name, min_mtime=None):
    """在目录中定位导出成品，兼容剪映「同名文件夹包裹 mp4」的落地方式。
    优先级：同名 .mp4 文件 → <name>.mp4 文件夹内的 <name>.mp4 → 最新 .mp4。
    min_mtime: 提供时，候选文件修改时间必须 ≥ 该值（防拿到上次导出的残留）。
    """
    def fresh(fp):
        return min_mtime is None or _mtime(fp) >= min_mtime

    if not os.path.isdir(search_dir):
        return None
    direct = os.path.join(search_dir, safe_name + ".mp4")
    if os.path.isfile(direct) and fresh(direct):
        return direct
    folder = os.path.join(search_dir, safe_name + ".mp4")
    if os.path.isdir(folder):
        inner = os.path.join(folder, safe_name + ".mp4")
        if os.path.isfile(inner) and fresh(inner):
            return inner
        for f in os.listdir(folder):
            fp = os.path.join(folder, f)
            if f.lower().endswith(".mp4") and fresh(fp):
                return fp
    newest, newest_t = None, 0.0
    cutoff = min_mtime if min_mtime is not None else time.time() - 300
    for f in os.listdir(search_dir):
        if not f.lower().endswith(".mp4"):
            continue
        fp = os.path.join(search_dir, f)
        mt = _mtime(fp)
        if mt > cutoff and mt > newest_t:
            newest, newest_t = fp, mt
    return newest


# 最近一次探测里被吞掉的异常原因：用于把「激活超时 / 窗口缺失」带到最终报错，
# 不再让所有打开草稿失败都只剩一句「超时/卡死」。
_LAST_PROBE_ERROR = [None]


def _poll_with_timeout(fn, timeout):
    """在 daemon 线程里执行一次 UI 探测，超时判定为失败。

    剪映假死时 UIA 调用会无限阻塞（实测：名义 60s 的等待循环实挂 41 分钟），
    所以每次探测必须有独立的墙钟上限；daemon 线程不阻塞进程退出。
    探测内抛出的异常记录到 _LAST_PROBE_ERROR，供调用方区分失败原因。
    """
    result = {}

    def _runner():
        try:
            result["value"] = fn()
        except Exception as e:
            result["error"] = e
            # 线程可能在 join 超时后才抛错，这里立刻记下原因，下一次轮询就能看到
            # （实测：SetActive 的 10s 超时晚于 8s 轮询上限，不在线程内记就丢原因）。
            _LAST_PROBE_ERROR[0] = str(e) or None

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive() or "value" not in result:
        err = result.get("error")
        if err is not None:
            _LAST_PROBE_ERROR[0] = str(err) or None
        # 线程还在跑时不抹掉已记录的原因：假死时异常要 10s 才抛出，
        # 8s 的轮询上限会先到，清掉就丢失"激活超时"这一关键分类。
        return False, None
    _LAST_PROBE_ERROR[0] = None
    return True, result["value"]


def _proc_alive(exporter):
    """剪映进程是否仍存活。探测异常按 True（宁可继续等，也不因 psutil 抖动误判死亡）。"""
    try:
        return bool(_get_manager(exporter).backend.process_running())
    except Exception:
        return True


def _died_during_open_error(phase, elapsed):
    """构造可被 failure_class 归为 launch_failed 的快速失败异常。"""
    return Exception(
        f"[launch_failed:died_during_open alive={elapsed:.1f}s attempt=0 env_check=0] "
        f"{phase}期间剪映进程退出")


def _wait_edit_page(exporter, editor_s, *, alive_fn=None, now_fn=time.time,
                    sleep_fn=time.sleep, poll_fn=None):
    """等编辑页：墙钟内轮询 UIA，但进程一消失立刻判拉起失败（不再把墙钟耗满）。

    剪映可能拉起成功后活约 118s 自退（died_late）；旧实现只按墙钟空等到
    editor_s（约 210s）才报“打开草稿超时”。这里每轮先判进程存活，进程没了
    立即抛 [launch_failed:died_during_open]，由 failure_class → watcher 跨轮重拉
    （重拉前 manager.launch 会先枚举进程，存活则只重连，绝不双开）。

    返回进入编辑页的耗时（秒）；进程存活但墙钟耗尽仍抛原“打开草稿超时”，
    并带上最后一次探测的具体原因（窗口缺失 / 激活超时），不再一律归成 ui_hang。
    """
    alive_fn = alive_fn or (lambda: _proc_alive(exporter))
    capture_error = poll_fn is None
    if poll_fn is None:
        def _default_poll():
            def _probe():
                exporter.connect(retry=False)
                return exporter.is_edit_page()
            return _poll_with_timeout(_probe, timeout=8)
        poll_fn = _default_poll

    start = now_fn()
    activate_failures = 0
    while now_fn() - start < editor_s:
        sleep_fn(1)
        if not alive_fn():
            raise _died_during_open_error("等待编辑页", now_fn() - start)
        ok, is_edit = poll_fn()
        if ok and is_edit:
            elapsed = now_fn() - start
            sleep_fn(3)  # 额外等待渲染完成
            return elapsed
        # 窗口在但连续两次激活超时：继续轮询只会重复同一个 10s 超时。
        # 只容忍一次，避免把"加载大草稿时短暂无响应"误判成假死。
        err = _LAST_PROBE_ERROR[0] if capture_error else None
        if err and "[window_activate_timeout]" in err:
            activate_failures += 1
            if activate_failures >= 2:
                raise Exception(
                    err + "（打开草稿失败：窗口在但不可交互，疑似 UI 假死）")
        else:
            activate_failures = 0
    detail = _LAST_PROBE_ERROR[0]
    prefix = f"{detail} " if detail else ""
    raise Exception(prefix + "打开草稿超时，未能进入编辑界面。请确认是否手动干预或程序卡死。")


class ControlFinder:
    """控件查找逻辑 (移植自 pyJianYingDraft)"""
    
    @staticmethod
    def desc_matcher(target_desc: str, exact: bool = False):
        """根据 LegacyIAccessible.Description (ID:30159) 查找"""
        target_desc = target_desc.lower()
        def matcher(control: uia.Control, depth: int) -> bool:
            try:
                # 30159 = UIA_FullDescriptionPropertyId
                full_desc = control.GetPropertyValue(30159)
                if not full_desc: return False
                full_desc = full_desc.lower()
                return (target_desc == full_desc) if exact else (target_desc in full_desc)
            except:
                return False
        return matcher

    @staticmethod
    def class_matcher(class_name: str, exact: bool = False):
        """根据 ClassName 查找"""
        class_name = class_name.lower()
        def matcher(control: uia.Control, depth: int) -> bool:
            try:
                curr = control.ClassName.lower()
                return (class_name == curr) if exact else (class_name in curr)
            except:
                return False
        return matcher

# ========== 3. 导出控制器 ==========

class Exporter:
    def __init__(self, auto_connect=True):
        self.window = None
        self._setup_dpi()
        # auto_connect=False 供 --cold-start：先判冷启动、kill→launch，再连接窗口。
        # 否则构造时就 connect() 抢跑拉起一次，冷机变成"拉起→立刻杀→再拉起"。
        if auto_connect:
            self.connect()

    def _setup_dpi(self):
        """强制开启高 DPI 感知"""
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            dprint("DPI: 系统级感知已开启")
        except:
            ctypes.windll.user32.SetProcessDPIAware()
            dprint("DPI: 基础感知已开启")

    def _find_jianying_path(self):
        """定位剪映执行文件：JY_JIANYING_DIR → presets.json → 注册表 → 常用路径。"""
        # 0. 显式配置优先（环境变量 / pipeline/presets.json 的 jianying_dir）
        for base in (os.environ.get("JY_JIANYING_DIR", "").strip(), _presets_jianying_dir()):
            if not base:
                continue
            for rel in ("JianyingPro.exe", os.path.join("Apps", "JianyingPro.exe")):
                candidate = os.path.join(base, rel)
                if os.path.exists(candidate):
                    return candidate
        # 1. 尝试从注册表查找卸载项
        try:
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    subkey_name = winreg.EnumKey(key, i)
                    with winreg.OpenKey(key, subkey_name) as subkey:
                        try:
                            name = winreg.QueryValueEx(subkey, "DisplayName")[0]
                            if "剪映专业版" in name:
                                ico = winreg.QueryValueEx(subkey, "DisplayIcon")[0]
                                apps_dir = os.path.dirname(ico)
                                # 优先尝试根目录的入口程序
                                main_exe = os.path.join(apps_dir, "JianyingPro.exe")
                                if os.path.exists(main_exe):
                                    return main_exe
                        except: continue
        except: pass

        # 2. 常用路径兜底
        paths = [
            os.path.join(os.environ.get('USERPROFILE', ''), r"AppData\Local\JianyingPro\Apps\JianyingPro.exe"),
            os.path.join(os.environ.get('LOCALAPPDATA', ''), r"JianyingPro\Apps\JianyingPro.exe"),
        ]
        for p in paths:
            if p and os.path.exists(p): return p

        return None

    def connect(self, retry=True):
        """连接或唤醒剪映窗口"""
        # 1. 查找窗口（UIA 退化时搜索不存在窗口会阻塞数十秒，加独立超时）
        self.window = uia.WindowControl(searchDepth=1, Name='剪映专业版')
        ok, found = _poll_with_timeout(lambda: self.window.Exists(0), timeout=5)
        if not (ok and found):
            # 尝试通过导出窗口定位
            export_win = uia.WindowControl(searchDepth=1, Name='导出')
            ok, found = _poll_with_timeout(lambda: export_win.Exists(0), timeout=5)
            if ok and found:
                self.window = export_win
            else:
                if retry:
                    mgr = _get_manager(self)
                    # 找窗口/拉起这件事同样只走实例管理器的统一判定：
                    # 能交互的首页就复用，进程在但假死就重启，不再各自维护默认值。
                    dprint("未找到【剪映专业版】，交由实例管理器判定（复用/拉起/重启）...")
                    try:
                        ok = mgr.ensure_for_export()
                    except jy_instance.JyInstanceError as e:
                        raise Exception(f"[window_missing] 无法自动启动【剪映专业版】：{e}")
                    if ok:
                        # 就绪才重绑；拿不到主窗口在这里就明确失败，
                        # 不再像旧实现那样先塞一个搜索条件、之后白等 10s。
                        _rebind_from_manager(self)
                        dprint("程序已就绪。")
                        return
                    # 给上层一个可判别的标记：只有"拉起本身 died/timeout"才进跨轮重拉，
                    # 其余启动失败仍按原 UI 假死退避处理。
                    out = getattr(mgr, "last_outcome", None)
                    tag = ""
                    if out is not None and getattr(out, "outcome", "") in (
                            "died", "died_late", "died_after_ready", "timeout"):
                        tag = (f"[launch_failed:{out.outcome} alive={out.alive_s:.1f}s "
                               f"attempt={out.attempt} "
                               f"env_check={int(bool(out.env_check_seen))}] ")
                    raise Exception(tag + "[window_missing] 无法自动启动【剪映专业版】，"
                                    "请手动启动后重试。")
                else:
                    raise Exception("[window_missing] 未找到【剪映专业版】窗口，请确保它已启动。")

        # 2. 激活窗口：激活失败不是"警告"，而是"窗口在但不可交互"的明确信号。
        #    旧实现把它降级成 warning 继续跑，后续所有失败都被误报成 ui_hang，
        #    这也是本次排查被误导的直接原因。这里按独立类别上报。
        try:
            self.window.SetActive()
            self.window.SetTopmost(True) # 临时置顶确保不被遮挡
            time.sleep(0.2)
            self.window.SetTopmost(False)
        except Exception as e:
            raise Exception(
                f"[window_activate_timeout] 已找到【剪映专业版】窗口但激活失败"
                f"（窗口在但不可交互，疑似 UI 假死）：{e}")

    def dismiss_blocking_dialogs(self):
        """尝试关闭可能阻挡界面的弹窗 (如环境检测、媒体丢失、版本更新等)"""
        dialogs = [
            {"Name": "环境检测", "CloseBtn": "确定"},
            {"Name": "链接媒体", "CloseBtn": "取消"},
            {"Name": "提示", "CloseBtn": "确定"},
            {"Name": "更新", "CloseBtn": "以后再说"}
        ]
        for dlg in dialogs:
            try:
                # 检查是否存在名为该名称的窗口
                win = uia.WindowControl(searchDepth=1, Name=dlg["Name"])
                # UIA 退化时搜索不存在的顶层窗口会阻塞数十秒（实测 ~94s），
                # 必须加独立超时，否则 open_draft 会卡死在 dismiss 阶段。
                ok, found = _poll_with_timeout(lambda: win.Exists(0), timeout=5)
                if not (ok and found):
                    continue
                dprint(f"检测到干扰弹窗【{dlg['Name']}】，正在尝试关闭...")
                # 尝试定位按钮 (可能是 Button 或 Text 类型)
                close_btn = win.ButtonControl(Name=dlg["CloseBtn"])
                ok, found = _poll_with_timeout(lambda: close_btn.Exists(0), timeout=5)
                if not (ok and found):
                    close_btn = win.TextControl(Name=dlg["CloseBtn"])
                    ok, found = _poll_with_timeout(lambda: close_btn.Exists(0), timeout=5)
                if ok and found:
                    close_btn.Click(simulateMove=False)
                else:
                    win.SendKeys('{Esc}')
                time.sleep(1)
            except: pass

    def is_home_page(self):
        """首页是否「真能用」：与实例管理器同一判据（ClassName + 可交互控件）。

        旧实现只看 ClassName：UI 假死时类名仍是 HomePage_QMLTYPE_*，自愈据此
        判定"已在首页，无需软关"而 skip 掉重启，三次重试都在复用卡死实例。
        """
        try:
            return bool(_get_manager(self).backend.is_home())
        except Exception:
            return False

    def is_edit_page(self):
        """是否在编辑页。窗口缺失/解析异常一律 False，不裸等 10s 搜索超时。"""
        try:
            return "MainWindow" in (self.window.ClassName or "")
        except Exception:
            return False

    def switch_to_home(self):
        """从编辑页返回首页（第 2 项：薄封装转调实例管理器 go_home）。

        2026-10-25 实测（剪映 5.9）：编辑页右上角"关闭"按钮（TitleBarButton foundIndex=3）
        = 退出编辑页回首页，进程保留不杀。管理器先软关（该按钮），失败再重启兜底；
        全程墙钟 deadline，每次 UIA 探测带独立线程超时。杀进程仅经管理器 kill()。
        """
        dprint("正在切换回首页（实例管理器）...")
        if self.is_home_page():
            dprint("已在首页.")
            return
        try:
            ok = _get_manager(self).go_home(
                timeout=jy_instance.SOFT_HOME_TIMEOUT_S, allow_restart=True,
                restart_timeout=jy_instance.HOME_READY_TIMEOUT_S)
        except jy_instance.JyInstanceError as e:
            raise Exception(f"重启后仍未回到首页：{e}")
        _rebind_from_manager(self)
        if not ok or not self.is_home_page():
            raise Exception("重启后仍未回到首页，请手动检查剪映状态。")
        dprint("✅ 已回到首页")

    def open_draft(self, draft_name):
        """在首页查找并打开草稿"""
        # 1. 自动处理首页干扰弹窗
        self.dismiss_blocking_dialogs()
        
        dprint(f"正在查找草稿: {draft_name}...")
        if not self.is_home_page():
            self.switch_to_home()

        # 使用 Description 查找草稿标题
        target_desc = f"HomePageDraftTitle:{draft_name}"
        
        # 2. 增强查找循环（墙钟 40s 上限；每次 UIA 探测另有独立超时）
        draft_card = None
        dprint("开始进入草稿查找轮询...")

        def _find_card():
            # 策略 A: 精确 Description 匹配
            draft_text = self.window.TextControl(searchDepth=6, Compare=ControlFinder.desc_matcher(target_desc, exact=True))
            if draft_text.Exists(0):
                return draft_text.GetParentControl(), "Desc"
            # 策略 B: Name 精确匹配
            draft_text = self.window.TextControl(searchDepth=6, Name=draft_name)
            if draft_text.Exists(0):
                return draft_text.GetParentControl(), "Name"

            # 策略 C: 部分匹配 (包含)
            def partial_matcher(control, depth):
                try: return draft_name in control.Name
                except: return False

            draft_text = self.window.TextControl(searchDepth=6, Compare=partial_matcher)
            if draft_text.Exists(0):
                return draft_text.GetParentControl(), f"模糊:{draft_text.Name}"
            return None, ""

        find_start = time.time()
        find_s, editor_s = _open_draft_timeouts(draft_name)
        dprint(f"打开草稿墙钟：找卡片 {find_s:.0f}s / 等编辑页 {editor_s:.0f}s")
        attempt = 0
        while time.time() - find_start < find_s:
            if not _proc_alive(self):
                raise _died_during_open_error("查找草稿", time.time() - find_start)
            attempt += 1
            ok, found = _poll_with_timeout(_find_card, timeout=10)
            if ok and found and found[0] is not None:
                draft_card, how = found
                dprint(f"✅ 匹配成功 ({how}): {draft_name}")
                break
            time.sleep(2)
            if attempt == 6:
                # 尝试点击一下首页空白处，激活列表滚动
                dprint("尝试刷新首页状态...")
                try:
                    self.window.Click(ratioX=0.5, ratioY=0.5, simulateMove=False)
                except Exception:
                    pass

        if not draft_card:
             # 打印首页前 10 个文本块帮助调试
             try:
                 dprint("未找到草稿，首页可见文本如下:")
                 all_texts = [child.Name for child in self.window.GetChildren() if child.ControlType == uia.ControlType.TextControl][:10]
                 dprint(f"DEBUG: {all_texts}")
             except: pass
             raise Exception(f"未找到名为【{draft_name}】的草稿。")

        # 点击草稿卡片
        dprint(f"正在打开草稿...")
        # 剪映首页草稿通常在点击后会有短暂的“正在打开”状态
        draft_card.Click(simulateMove=False)
        
        # 等待加载编辑页（墙钟按草稿规模放宽；每次 UIA 探测另有 8s 超时）
        # 进程退出立即判拉起失败，不再把墙钟空耗满（died_late 止血层）。
        dprint("正在加载编辑器 (可能需要较长时间)...")
        elapsed = _wait_edit_page(self, editor_s)
        dprint(f"成功进入编辑页 (耗时 {int(elapsed)}s)。")

    def _snap_fail(self, tag=""):
        """导出按钮定位失败时落一张全屏截图，补上「没有现场」的排查盲区。"""
        ts = time.strftime('%Y%m%d_%H%M%S')
        name = f"export_btn_fail_{ts}{tag}.png"
        here = os.path.dirname(os.path.abspath(__file__))
        cands = [os.path.join(here, '..', '..', '..', '..', 'pipeline_ui', 'logs'),
                 os.path.join(os.getcwd(), 'logs'),
                 os.environ.get('TEMP', '.')]
        try:
            from PIL import ImageGrab
        except Exception as e:
            dprint(f"  ⚠️ 失败现场截图不可用（PIL 缺失）: {e}")
            return None
        for d in cands:
            try:
                d = os.path.abspath(d)
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, name)
                ImageGrab.grab(all_screens=True).save(p)
                dprint(f"  📸 导出按钮失败现场已存: {p}")
                return p
            except Exception:
                continue
        dprint("  ⚠️ 失败现场截图未能保存（所有候选目录均失败）")
        return None

    def _find_export_btn(self, timeout=15, reconnect_every=3):
        """轮询定位【导出】按钮：desc 优先、Name 兜底，期间定期重连 UIA。

        2026-12-17：旧逻辑 desc 只等 1 秒、Name 兜底 0 秒。复用长时间运行的
        实例（跑完整套流水线近 1 小时）时 UIA 元素树会陈旧，一次探测失败就
        直接抛「找不到【导出】按钮」，白付一次强杀 + 80s 冷启动。
        """
        t0 = time.time()
        n = 0
        while time.time() - t0 < timeout:
            n += 1
            try:
                btn = self.window.TextControl(
                    searchDepth=5,
                    Compare=ControlFinder.desc_matcher("MainWindowTitleBarExportBtn"))
                if btn.Exists(0.5):
                    dprint(f"  ✅ 导出按钮已定位（desc，第 {n} 次探测）")
                    return btn
                btn = self.window.TextControl(searchDepth=5, Name="导出")
                if btn.Exists(0.5):
                    dprint(f"  ✅ 导出按钮已定位（Name，第 {n} 次探测）")
                    return btn
            except Exception as e:
                dprint(f"  ⚠️ 导出按钮探测异常（第 {n} 次）: {type(e).__name__}: {e}")
            if reconnect_every and n % reconnect_every == 0:
                try:
                    self.connect(retry=False)
                    dprint(f"  🔄 已重连 UIA（第 {n} 次探测后），刷新元素树")
                except Exception as e:
                    dprint(f"  ⚠️ 重连 UIA 失败: {type(e).__name__}: {e}")
            time.sleep(1)
        return None

    def _hotkey_export(self):
        """Ctrl+E 唤起导出弹窗（剪映原生快捷键，实测可用）。

        返回 True=已发出；False=归属断言未通过、**没有发键**。
        Ctrl+E 走全局前台，剪映不在前台时按键会落到别的窗口，所以发键前先断言
        前台属于剪映进程（_feng_ok）；不满足就返回 False，由调用方快速失败重试，
        绝不静默继续。
        """
        try:
            self.window.SetFocus()
        except Exception:
            pass
        hwnd = int(getattr(self.window, 'NativeWindowHandle', 0) or 0)
        fg_ok, fg_why = _feng_ok(hwnd)
        if not fg_ok:
            dprint(f"  ⛔ 未发送 Ctrl+E（{fg_why}）")
            return False
        try:
            import pyautogui
            pyautogui.hotkey('ctrl', 'e')
            dprint(f"  ⌨️ 已发送 Ctrl+E（{fg_why}）")
            return True
        except Exception as e:
            self._snap_fail("_hotkey")
            raise Exception(f"Ctrl+E 唤起导出失败: {type(e).__name__}: {e}")

    def _export_dialog_present(self):
        """导出弹窗是否在屏上：返回 (ok, 说明)。

        Enter 兜底的准入前提（2026-12-18）。此刻确认按钮恰好定位不到（所以才要走
        Enter），不能再拿它当弹窗证据；改用本弹窗独有的 desc 控件：
        ExportPath / ExportSharpnessInput / FrameRateInput —— 编辑页主界面没有这些
        控件，命中任一即证明导出弹窗真的开着（UIA 枚举成功一次）。
        """
        for desc in ("ExportPath", "ExportSharpnessInput", "FrameRateInput"):
            try:
                if self.window.TextControl(
                        searchDepth=8, Compare=ControlFinder.desc_matcher(desc)).Exists(0.3):
                    return True, f'导出弹窗在屏（命中控件 {desc}）'
            except Exception:
                continue
        return False, '未见导出弹窗独有控件（ExportPath/ExportSharpnessInput/FrameRateInput 均未命中）'

    def export(self, output_path, draft_name, resolution="1080P", framerate=None,
               expected_duration=None, move_output=False):
        """执行导出流程。

        resolution/framerate: 提供时才在导出弹窗中修改对应设置；None 表示沿用剪映当前值。
        expected_duration: 草稿预期时长（秒），提供时会校验成品时长与草稿差 < 2s，
                          否则抛异常（由调用方判定是否重试）。
        move_output: 是否把成品和封面搬运到 output_path（安全搬运）。
                          默认 False：保留剪映原生目录结构（同名文件夹内含 mp4+封面）。
        """
        dprint("=== 开始导出流程 ===")
        
        if not self.is_edit_page():
            raise Exception("当前不在编辑页，无法导出。")

        safe_name = "".join([c for c in draft_name if c not in r'\/:*?"<>|']).strip()
        output_dir = os.path.dirname(os.path.abspath(output_path))

        # 2. 点击顶部【导出】按钮
        #    三段式（2026-12-17 改）：①15s 内轮询 + 每 3 次重连 UIA；
        #    ②仍取不到 → Ctrl+E 原生快捷键兜底；③彻底失败先截图再抛异常。
        export_btn = self._find_export_btn(timeout=15)
        if export_btn is not None:
            export_btn.Click(simulateMove=False)
        else:
            dprint("  ⌨️ UIA 未取到导出按钮 → 改用 Ctrl+E 快捷键兜底")
            self._snap_fail("_before_hotkey")
            if not self._hotkey_export():
                # 没发键就不能假装"已唤起导出"继续往下走：直接失败，交上层重试
                raise Exception("导出唤起失败：Ctrl+E 兜底未执行（剪映不在前台，见上一条日志）")
        time.sleep(2)

        # 3. 定位导出弹窗并抓取导出路径
        self.connect(retry=False)
        real_export_file = None
        
        try:
            # 参考源代码逻辑：通过 ExportPath 抓取真实导出位置
            export_path_sib = self.window.TextControl(searchDepth=8, Compare=ControlFinder.desc_matcher("ExportPath"))
            if export_path_sib.Exists(2):
                # 兄弟节点往往包含真实的绝对路径文本
                path_ctrl = export_path_sib.GetSiblingControl(lambda ctrl: True)
                if path_ctrl:
                    real_export_file = path_ctrl.GetPropertyValue(30159) # 抓取 FullDescription
                    _TASK["real_file"] = real_export_file
                    dprint(f"检测到剪映真实导出位置: {real_export_file}")
                    _flow(f"剪映实际导出位置: {real_export_file}")
        except Exception as e:
            dprint(f"路径抓取失败 (尝试保底): {e}")

        # 3.5 磁盘预检（真实盘）：剪映写到它自己记住的导出目录，不是 output_path 所在盘
        if real_export_file:
            _check_disk_space(real_export_file, expected_duration)

        # 4. 设置分辨率 (参考源代码逻辑)
        if resolution:
            try:
                res_map = {"480P": "480", "720P": "720", "1080P": "1080", "2K": "2K", "4K": "4K"}
                target_val = res_map.get(resolution, resolution)
                
                # 点击分辨率下拉框
                res_btn = self.window.TextControl(searchDepth=10, Compare=ControlFinder.desc_matcher("ExportSharpnessInput"))
                if res_btn.Exists(1):
                    res_btn.Click(simulateMove=False)
                    time.sleep(0.5)
                    # 在弹出的列表中查找目标分辨率
                    res_item = self.window.TextControl(searchDepth=5, Name=target_val)
                    if not res_item.Exists(0.5):
                        # 尝试通过 FullDescription 查找
                        res_item = self.window.TextControl(searchDepth=5, Compare=ControlFinder.desc_matcher(target_val))
                    
                    if res_item.Exists(0.5):
                        res_item.Click(simulateMove=False)
                        dprint(f"已设置分辨率为: {resolution}")
                        time.sleep(0.5)
            except Exception as e:
                dprint(f"分辨率设置失败: {e}")

        # 4.5 设置帧率（提供时才改动，否则沿用剪映当前值）
        if framerate:
            try:
                fr_map = {"24fps": "24", "25fps": "25", "30fps": "30",
                          "50fps": "50", "60fps": "60"}
                target_fr = fr_map.get(str(framerate).lower(), str(framerate))
                fr_btn = self.window.TextControl(searchDepth=10, Compare=ControlFinder.desc_matcher("FrameRateInput"))
                if fr_btn.Exists(1):
                    fr_btn.Click(simulateMove=False)
                    time.sleep(0.5)
                    fr_item = self.window.TextControl(searchDepth=5, Name=target_fr)
                    if not fr_item.Exists(0.5):
                        fr_item = self.window.TextControl(searchDepth=5, Compare=ControlFinder.desc_matcher(target_fr))
                    if fr_item.Exists(0.5):
                        fr_item.Click(simulateMove=False)
                        dprint(f"已设置帧率为: {framerate}")
                        time.sleep(0.5)
            except Exception as e:
                dprint(f"帧率设置失败: {e}")

        # 5. 点击【导出】确认按钮
        #    2026-12-17：三次尝试全死在「找不到确认按钮」，而循环内零日志，
        #    无法区分"弹窗没开"和"控件没匹配"。改为：
        #      ① 四种匹配（Text/Button × desc≈ExportOk / Name≈导出 / Name≈开始导出）
        #      ② 循环内每 3s 打一条（剩余时间 + 前台窗口标题）
        #      ③ 等不到 → Enter 兜底（前提：导出弹窗在屏 + 剪映在前台，缺一不按，
        #         见 _export_dialog_present / _feng_ok）
        #      ④ 抛异常前落截图
        def _pick_confirm():
            makers = (
                lambda: self.window.TextControl(
                    searchDepth=8, Compare=ControlFinder.desc_matcher("ExportOk")),
                lambda: self.window.ButtonControl(
                    searchDepth=8, Compare=ControlFinder.desc_matcher("ExportOk")),
                lambda: self.window.ButtonControl(searchDepth=8, Name="导出"),
                lambda: self.window.ButtonControl(searchDepth=8, Name="开始导出"),
            )
            for maker in makers:
                try:
                    c = maker()
                    if c.Exists(0.3):
                        return c
                except Exception:
                    continue
            return None

        deadline = time.time() + 15
        confirm_btn = None
        t_last = 0.0
        while time.time() < deadline:
            confirm_btn = _pick_confirm()
            if confirm_btn is not None:
                dprint(f"  ✅ 确认按钮已定位（剩余 {max(0, int(deadline - time.time()))}s）")
                break
            if time.time() - t_last >= 3:
                t_last = time.time()
                dprint(f"  ...等待导出弹窗/确认按钮（剩余 {max(0, int(deadline - time.time()))}s）"
                       f" 前台={_fg_title()}")
            time.sleep(0.5)

        if confirm_btn is not None:
            dprint("确认导出...")
            confirm_btn.Click(simulateMove=False)
        else:
            # Enter 兜底的准入前提（2026-12-18 收紧）：Enter 是全局前台按键，
            # 必须同时满足 ① 导出弹窗真的开着（_export_dialog_present）② 剪映在
            # 前台（_feng_ok）。任一不满足就**不按 Enter**，直接失败交上层快速
            # 重试 —— 否则一次 Enter 会落到别的窗口（如正在编辑的文档），且旧日志
            # 还会把没按下的键写成"视为已确认导出"，把假成功写进现场。
            dialog_ok, dialog_why = self._export_dialog_present()
            fg_ok, fg_why = _feng_ok(int(getattr(self.window, 'NativeWindowHandle', 0) or 0))
            if not (dialog_ok and fg_ok):
                _why = '；'.join(x for x in (
                    '' if dialog_ok else f'导出弹窗不存在（{dialog_why}）',
                    '' if fg_ok else f'剪映不在前台（{fg_why}）') if x)
                dprint(f"  ⛔ 跳过 Enter（{_why}）→ 确认按钮未定位且不能安全兜底，"
                       f"快速失败交上层重试")
                _snap_fail("_confirm_no_enter")
                raise Exception(f"导出确认失败：确认按钮未定位且不允许 Enter 兜底（{_why}）")
            dprint(f"  ⌨️ 未能取到确认按钮 → 发送 Enter 兜底（{dialog_why}；{fg_why}）")
            try:
                import pyautogui
                pyautogui.press('enter')
                time.sleep(3)
            except Exception as e:
                dprint(f"  ⚠️ Enter 兜底失败: {type(e).__name__}: {e}")
            # Enter 若生效，弹窗会关闭；若 6s 后弹窗仍在则再点一次确认按钮。
            # 两种情况都不抛异常 —— 归属/弹窗前提已在上面校验过，后续导出进度还有
            # 停滞看门狗兜底，误杀代价更大。
            still = None
            t_end = time.time() + 6
            while time.time() < t_end:
                still = _pick_confirm()
                if still is None:
                    break
                time.sleep(0.5)
            if still is not None:
                dprint("  ⚠️ Enter 后弹窗仍在 → 再点一次确认按钮")
                try:
                    still.Click(simulateMove=False)
                    time.sleep(2)
                except Exception as e:
                    dprint(f"  ⚠️ 二次点击确认失败: {type(e).__name__}: {e}")
                    _snap_fail("_confirm")
            else:
                dprint("  ✅ Enter 已发出（弹窗存在 + 剪映在前台已校验）且确认控件已消失")
                _snap_fail("_confirm_ok")
        _TASK["stage"] = "导出中"
        _flow(f"确认导出，开始编码（分辨率 {resolution or '沿用当前设置'}）")

        # 6. 等待导出完成（成功检测 + 失败弹窗检测 + 体积停滞看门狗 + 窗口丢失检测）
        dprint("正在导出中，请勿操作剪映...")
        start_time = time.time()
        completed = False
        last_size, last_growth = -1, time.time()
        saw_bytes = False  # 是否曾检测到产物字节（用于区分「还没开始」与「合并中归零」）
        win_lost = 0

        while time.time() - start_time < 43200: # 最长 12 小时（长剧集导出可达数小时）
            try:
                close_btn = self.window.TextControl(searchDepth=8, Compare=ControlFinder.desc_matcher("ExportSucceedCloseBtn"))
                if close_btn.Exists(0):
                    dprint("✅ 导出完成检测成功！")
                    close_btn.Click(simulateMove=False)
                    completed = True
                    break
                # 失败弹窗检测
                if (self.window.TextControl(searchDepth=8, Name="导出失败").Exists(0)
                        or self.window.TextControl(searchDepth=8, Compare=ControlFinder.desc_matcher("ExportFailed")).Exists(0)
                        or self.window.TextControl(searchDepth=8, Compare=ControlFinder.desc_matcher("ExportFail")).Exists(0)):
                    raise Exception("剪映提示导出失败（检测到失败弹窗）。")
                win_lost = 0
            except Exception as e:
                if "导出失败" in str(e):
                    raise
                win_lost += 1
                if win_lost >= 15:  # 连续约30秒无法访问窗口，判定剪映已崩溃/被关闭
                    raise Exception("导出过程中剪映窗口丢失（疑似崩溃或被关闭）。")

            # 体积看门狗：优先盯 UI 抓到的路径；剪映会把同名目录去重成「剧名(1)/(2)」，
            # 此时 UI 路径可能指向不存在的旧位置，改用实际在增长的 mp4 接管，避免误判卡死
            now = time.time()
            cur = _watchdog_size(real_export_file, output_dir, safe_name)
            # 体积变化（含回落）都算有进度：剪映长草稿会分段导出，分片转正式文件时总量会掉
            if cur != last_size:
                last_size, last_growth = cur, now
                if cur > 0:
                    saw_bytes = True
            else:
                adopted = _adopt_growing_mp4(output_dir, safe_name, start_time - 5,
                                             current=real_export_file)
                if adopted:
                    adopted_size = _export_progress_size(adopted)
                    if adopted_size > last_size:
                        dprint(f"看门狗接管实际产物: {adopted}（{adopted_size/1048576:.1f}MB）")
                        real_export_file = adopted
                        _TASK["real_file"] = adopted
                        last_size, last_growth = adopted_size, now
                        saw_bytes = True
            # 首字节宽限：无预期时长时 420s；有时按 60% 时长动态（420~1800s）。
            # 已开始写盘后 180s 无增长才判卡死；曾写过分片又归零（合并/改名中）给 600s
            if last_size > 0:
                stall_limit = 180
            elif saw_bytes:
                stall_limit = 600
            elif expected_duration:
                stall_limit = max(420, min(1800, int(expected_duration * 0.6)))
            else:
                stall_limit = 420
            if now - last_growth > stall_limit:
                shot = None
                try:
                    shot = os.path.join(output_dir, safe_name + ".stall.png")
                    self.window.CaptureToImage(shot)
                    dprint(f"已保存卡死现场截图: {shot}")
                except Exception:
                    shot = None
                _TASK["stage"] = "卡死"
                _flow(f"看门狗判定卡死：{stall_limit}s 产物无增长（{last_size/1048576:.1f}MB）"
                      + (f"，现场截图 {os.path.basename(shot)}" if shot else ""))
                raise Exception(
                    f"导出卡死：产物 {stall_limit}s 无增长（{last_size/1048576:.1f}MB）: {real_export_file}")
            time.sleep(2)

            # 进度可见性：每 30s 写进度文件 + 日志一行（体积/百分比/速率，不等通知也能查）；
            # 通知：时间驱动 300s 一条 + 跨 25%/50%/75% 各一条；无百分比时跳过里程碑
            now = time.time()
            snap = _progress_snapshot(real_export_file, expected_duration, size=cur)
            if now - _last_progress_write[0] >= 30:
                _last_progress_write[0] = now
                _write_progress(output_path, real_export_file, expected_duration,
                                start_time, done=False, snap=snap)
                rate_txt = f"  {snap['rate']:.1f} MB/s" if snap.get("rate") else ""
                skip_txt = ("" if snap.get("percent") is not None
                            else "  （无百分比估算，跳过 25/50/75 里程碑通知）")
                dprint(f"📤 导出进度 {_fmt_progress(snap)}{rate_txt}{skip_txt}")
            text = _progress_toast_text(draft_name, snap, output_path)
            if _progress_toast_due(snap):
                _last_progress_toast[0] = now  # 刚发过里程碑，不紧接着重复一条定时通知
                _toast_safe("📤 导出进行中", text)
            elif now - _last_progress_toast[0] >= _PROGRESS_TOAST_EVERY_S:
                _last_progress_toast[0] = now
                _toast_safe("📤 导出进行中", text)

        if not completed:
            raise Exception("导出超时或未检测到完成状态。")
        time.sleep(2)  # 等剪映收尾写盘、释放文件句柄

        # 7. 定位导出成品（UI 真实路径优先 + 文件夹感知 + 兜底扫描 + ffprobe 校验）
        #    时效校验：候选文件 mtime 必须晚于本次导出开始时间，防止命中上次导出的残留
        dprint("定位导出成品...")
        min_mtime = start_time - 5  # 5s 容差，抵御文件系统时间粒度
        found_file = None

        # A. UI 抓到的真实路径（可能无 .mp4 后缀、可能是文件夹）
        if real_export_file:
            p = real_export_file
            if os.path.isfile(p):
                found_file = p
            elif os.path.isdir(p):
                inner = os.path.join(p, safe_name + ".mp4")
                found_file = inner if os.path.isfile(inner) else None
                if not found_file:
                    for f in os.listdir(p):
                        if f.lower().endswith(".mp4"):
                            found_file = os.path.join(p, f)
                            break
            elif not p.lower().endswith(".mp4"):
                p2 = p + ".mp4"
                if os.path.isfile(p2):
                    found_file = p2
                elif os.path.isdir(p2):
                    inner = os.path.join(p2, safe_name + ".mp4")
                    found_file = inner if os.path.isfile(inner) else None

        # A 时效校验：UI 路径命中的文件若早于本次导出开始，判定为上次残留，弃用转兜底
        if found_file and _mtime(found_file) < min_mtime:
            dprint(f"⚠️ UI路径命中的文件早于本次导出开始，疑似上次残留，弃用: {found_file}")
            found_file = None

        # B. 兜底：在目标输出目录和常见目录扫描
        if not found_file:
            up = os.environ.get("USERPROFILE", "")
            for d in set([output_dir, os.path.join(up, "Videos"),
                          os.path.join(up, "Desktop"),
                          os.path.join(up, "Videos", "Jianying")]):
                found_file = _find_export_in_dir(d, safe_name, min_mtime=min_mtime)
                if found_file:
                    break

        # B2. 剪映去重目录（剧名(1)/(2)…）：成品名带 (n) 后缀，按「任意新 mp4」匹配
        if not found_file:
            found_file = _adopt_growing_mp4(output_dir, safe_name, min_mtime)
            if found_file:
                dprint(f"⚠️ 在剪映去重目录中找到成品: {found_file}")

        if not found_file:
            raise Exception(f"未找到导出成品（UI路径={real_export_file}，扫描={output_dir}）")

        dprint(f"找到导出原始文件: {found_file}")
        _flow(f"定位到成品: {found_file}（{os.path.getsize(found_file)/1048576:.0f}MB）")
        _write_progress(output_path, real_export_file, expected_duration,
                        start_time, done=True, final_file=found_file)
        _toast_safe("📤 导出成功", f"{draft_name}（{os.path.getsize(found_file)/1073741824:.2f}GB）")

        # 8. 校验：可读 + 有音轨 + 时长与草稿一致
        dur = _ffprobe_duration(found_file)
        if dur is None:
            raise Exception(f"成品无法读取（ffprobe 失败）: {found_file}")
        if not _ffprobe_has_audio(found_file):
            raise Exception(f"成品无音轨: {found_file}")
        if expected_duration is not None:
            # 截断判定只认「短」：成品比草稿短 >2s 才算截断；
            # 偏长是编码器 GOP 对齐填充（常见 +2~5s），属正常成品
            if dur < expected_duration - 2.0:
                raise Exception(f"成品时长 {dur:.1f}s 短于草稿 {expected_duration:.1f}s，疑似截断")
            if dur > expected_duration + 10.0:
                raise Exception(f"成品时长 {dur:.1f}s 异常偏长（草稿 {expected_duration:.1f}s），"
                                f"疑似草稿/导出内容不符")
        _flow(f"成品校验通过：时长 {dur:.1f}s，音轨=有")
        # 自校准：把「真实时长 + 成品体积」沉淀成该分辨率的码率样本，供下次首导估总量
        _record_calibration(draft_name, dur, os.path.getsize(found_file))

        # 9. 搬运开关：默认保留剪映原生结构（同名文件夹内含 mp4+封面），开启后才搬到目标路径
        if move_output:
            os.makedirs(output_dir, exist_ok=True)
            if os.path.abspath(found_file) != os.path.abspath(output_path):
                if os.path.isfile(output_path):
                    os.remove(output_path)
                shutil.move(found_file, output_path)
            # 封面归位：封面名跟随剪映去重后的目录名（剧名(2)-封面.jpg），需模糊匹配
            src_dir = os.path.dirname(found_file)
            if os.path.abspath(src_dir) != os.path.abspath(output_dir):
                covers = _cover_candidates(src_dir, found_file, safe_name)
                dst_cover = os.path.join(output_dir, safe_name + "-封面.jpg")
                if covers:
                    if os.path.isfile(dst_cover):
                        os.remove(dst_cover)
                    shutil.move(covers[0], dst_cover)
                    dprint(f"封面已归位: {dst_cover}")
                else:
                    dprint("⚠️ 未找到封面（剪映未生成或命名异常）")
                # 搬空后清理剪映生成的同名空壳文件夹（仅当确实已空）
                if os.path.isdir(src_dir) and not os.listdir(src_dir):
                    os.rmdir(src_dir)
            # 清理剪映去重产生的空壳目录，保证只留唯一剧名目录
            _prune_bundle_dups(output_dir, safe_name)
            cover_path = os.path.join(output_dir, safe_name + "-封面.jpg")
            cover_path = cover_path if os.path.isfile(cover_path) else None
            dprint(f"🎉 导出完成（已搬运）: {output_path} 时长 {dur:.1f}s 音轨=有")
            _record_export_manifest(draft_name, output_path)
            _TASK.update(status="success", stage="完成")
            _flow(f"搬运归位完成：mp4、封面、进度文件均在 {output_dir}")
            _flush_task(done=True, final_file=output_path, duration=dur, cover=cover_path)
        else:
            src_dir = os.path.dirname(found_file)
            cover = os.path.join(src_dir, safe_name + "-封面.jpg")
            cover_note = f"，封面: {cover}" if os.path.isfile(cover) else ""
            dprint(f"🎉 导出完成（未搬运，保留剪映原生结构）: {found_file}{cover_note} 时长 {dur:.1f}s 音轨=有")
            _record_export_manifest(draft_name, found_file)
            _TASK.update(status="success", stage="完成")
            _flow(f"导出完成（未搬运）: {found_file}")
            _flush_task(done=True, final_file=found_file, duration=dur,
                        cover=cover if os.path.isfile(cover) else None)
        return True


# 移植自老脚本 auto_exporter.py（2026-10-25）——第 3 项后仅作分类器不可用时的兜底
_UI_RETRY_KEYWORDS = ("剪映窗口未找到", "导出按钮", "编辑窗口", "草稿", "未找到", "卡死", "超时")


def _is_uia_com_error(e: BaseException) -> bool:
    """UIA 句柄失效判定：剪映在打开大草稿/切换页面时会重建 UIA 树，
    缓存的 Element 再调 GetFirstChildElement 等接口抛 _ctypes.COMError
    （str 里没有类型名，关键字匹配抓不到，必须按类型判）。"""
    return type(e).__name__ == "COMError"
_EST_BYTES_PER_SEC = 1.05 * 1024 * 1024  # 1080P 导出码率经验估值（字节/秒）

# ── 打开草稿墙钟（第 3 条稳定性修复）─────────────────────────────
# 旧实现写死 40s 找卡片 + 60s 等编辑页（合计 100s）；84~183 集的大草稿在冷盘上
# 常超过 100s，首轮因此必然"打开草稿超时"。改为：基础 120s（40 找卡片 + 80 等编辑页），
# 90 集之后每集 +0.5s，上限 240s；基础值可用 presets.json 的 watch.draft_open_timeout_s 覆盖。
_OPEN_DRAFT_BASE_S = 120.0
_OPEN_DRAFT_PER_EP_S = 0.5
_OPEN_DRAFT_MAX_S = 240.0
_OPEN_DRAFT_FIND_S = 40.0   # 首页找草稿卡片的墙钟（不超过总预算一半）


def _draft_episodes(draft_name):
    """从草稿名解析集数（第01-146集串流 → 146；第50集 → 50）；解析不了返回 0。"""
    name = str(draft_name or "")
    m = re.search(r"第\s*\d+\s*[-–—~]\s*(\d+)\s*集", name) or re.search(r"第\s*(\d+)\s*集", name)
    try:
        return int(m.group(1)) if m else 0
    except (TypeError, ValueError):
        return 0


def _open_draft_timeouts(draft_name, config=None):
    """返回 (找卡片秒, 等编辑页秒)。

    config: 可注入 {"draft_open_timeout_s": 秒} 便于测试；None 时读 presets watch 段。
    默认基础 120s（找卡片 40s + 等编辑页 80s）；集数 >90 时每集 +0.5s，总预算封顶 240s。
    """
    base = _OPEN_DRAFT_BASE_S
    cfg = config
    if cfg is None:
        try:
            import export_config as _pc
            cfg = _pc.get_watch_config()
        except Exception:
            cfg = {}
    try:
        v = (cfg or {}).get("draft_open_timeout_s")
        if v:
            base = max(30.0, float(v))
    except (TypeError, ValueError):
        pass
    eps = _draft_episodes(draft_name)
    total = min(_OPEN_DRAFT_MAX_S, base + _OPEN_DRAFT_PER_EP_S * max(0, eps - 90))
    find_s = min(_OPEN_DRAFT_FIND_S, total * 0.5)
    return find_s, total - find_s


def _window_kind(exporter):
    """当前剪映窗口类：home / edit / other / none（探测异常按 none）。

    第 2 条稳定性修复：自愈前先判窗口类，避免对"启动画面/弹窗/未就绪窗口"
    盲目软关（soft_home 在非编辑页会点空，反而拖长恢复时间）。
    """
    try:
        if exporter.is_home_page():
            return "home"
        if exporter.is_edit_page():
            return "edit"
        return "other"
    except Exception:
        return "none"


def _classify_failure(reason):
    """第 3 项：把错误串 + 当前阶段分类，返回 (类别, 策略 dict)。

    分类器（lib/failure_class.py）不可用时退回旧关键词逻辑（视为可重试 restart）。
    """
    phase = _TASK.get("phase")
    if fc is not None:
        category, _action = fc.classify(reason, phase)
        return category, fc.strategy_of(category)
    ui_fail = any(k in str(reason) for k in _UI_RETRY_KEYWORDS)
    return ("unknown", {"retryable": ui_fail, "action": "restart", "counts": True})


def _do_recovery(action, exporter=None):
    """按策略动作自愈，返回实际执行的动作。

    返回值：soft_home / kill_restart / dismiss / dismiss_then_kill / none。
    - kill_retry（export_timeout）：**强制经管理器 kill → launch → wait_ready(home)**，
      不走软关按钮路径；仅在确已判定 export_timeout 且需重试时才杀进程。
    - restart / unknown：软关优先（switch_to_home，只在关闭按钮失败时才重启兜底）。
    - dismiss_retry（version_dialog）：先关阻挡弹窗，再做就绪判断（墙钟上限 40s，
      软关优先、不重启）；到期仍未就绪则**当轮直接升级为强杀重启**，记
      dismiss_then_kill，不拖到下一轮。

    杀进程只经 jy_instance.kill()（管理器），本函数不直接 taskkill。
    实际动作写入 _TASK["recovery_action"] → progress sidecar + 日志行，供追溯/统计。
    """
    try:
        # auto_connect=False：自愈本身就是要处理"窗口/UI 有问题"的状态，构造时再
        # connect() 会先把激活超时抛出来，导致自愈根本没机会重启卡死实例。
        exporter = exporter or Exporter(auto_connect=False)
    except Exception as e:
        dprint(f"⚠️ 自愈实例创建失败（仍将继续重试）: {e}")
        _TASK["recovery_action"] = "none"
        return "none"
    executed = "soft_home"
    try:
        if action == "kill_retry":
            dprint("自愈动作：kill_restart（强制杀进程 → 拉起 → 等首页）")
            _get_manager(exporter).restart(jy_instance.HOME_READY_TIMEOUT_S)
            # 自愈场景允许拿不到主窗口：只告警、保留旧绑定，由后续重试继续判定。
            _rebind_from_manager(exporter, required=False)
            executed = "kill_restart"
        elif action == "dismiss_retry":
            dprint("自愈动作：dismiss（先关阻挡弹窗，再做就绪判断）")
            try:
                exporter.dismiss_blocking_dialogs()
            except Exception:
                pass
            mgr = _get_manager(exporter)
            # 就绪判断：墙钟上限，软关优先且不重启；到期未就绪则当轮升级强杀
            ready = mgr.go_home(timeout=40, allow_restart=False)
            if ready:
                _rebind_from_manager(exporter, required=False)
                executed = "dismiss"
            else:
                dprint("⚠️ 关闭弹窗后仍未就绪，当轮升级强杀重启（dismiss_then_kill）")
                mgr.restart(jy_instance.HOME_READY_TIMEOUT_S)
                _rebind_from_manager(exporter, required=False)
                executed = "dismiss_then_kill"
        else:
            # restart / unknown：先判窗口类，再决定软关还是强杀（第 2 条稳定性修复）
            kind = _window_kind(exporter)
            if kind == "home":
                # is_home_page 已含交互性校验：能走到这里说明首页真能用，
                # 不是"ClassName=HomePage 的假死壳"。
                dprint("自愈动作：skip（首页可交互，无需软关/重启）")
                executed = "none"
            elif kind == "edit":
                dprint("自愈动作：soft_home（当前在编辑页，点关闭按钮回首页）")
                exporter.switch_to_home()
                executed = "soft_home"
            else:
                dprint(f"自愈动作：kill_restart（窗口类={kind}，非编辑页/首页，跳过盲目软关）")
                _get_manager(exporter).restart(jy_instance.HOME_READY_TIMEOUT_S)
                _rebind_from_manager(exporter, required=False)
                executed = "kill_restart"
    except Exception as e2:
        dprint(f"⚠️ 自愈恢复失败（仍将继续重试）: {e2}")
    _TASK["recovery_action"] = executed
    _flow(f"自愈动作执行: {executed}（策略动作={action}）")
    return executed


def _record_export_manifest(draft_name, export_file):
    """导出成功后把成品路径补进串流产物清单（失败不影响导出流程）。"""
    try:
        _pipeline_dir = os.path.normpath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..", "..", "..", "..", "pipeline"))
        if os.path.isdir(_pipeline_dir):
            if _pipeline_dir not in sys.path:
                sys.path.insert(0, _pipeline_dir)
            import stream_manifest
            stream_manifest.record(draft_name, export_file=export_file)
    except Exception as _e:
        dprint(f"[warn] 记录成品到串流清单失败: {_e}")


def _check_disk_space(output_path, expected_duration):
    """磁盘余量预检：目标盘剩余不足预估成品 1.2 倍时直接拒绝启动（不占用重试）。"""
    if not expected_duration or expected_duration <= 0:
        return
    est_bytes = expected_duration * _EST_BYTES_PER_SEC * 1.2
    drive = os.path.splitdrive(os.path.abspath(output_path))[0] + "\\"
    free = shutil.disk_usage(drive).free
    if free < est_bytes:
        raise Exception(
            f"磁盘空间不足: {drive} 剩余 {free / 2**30:.1f}GB，预估需 {est_bytes / 2**30:.1f}GB"
        )
    dprint(f"磁盘预检通过: {drive} 剩余 {free / 2**30:.1f}GB，预估需 {est_bytes / 2**30:.1f}GB")


def _cover_candidates(src_dir, found_file, safe_name):
    """封面候选名：剪映封面跟随「实际文件夹名」，目录被去重成 剧名(2) 时封面也叫 剧名(2)-封面.jpg。"""
    stem = os.path.splitext(os.path.basename(found_file))[0]
    cands = [os.path.join(src_dir, safe_name + "-封面.jpg"),
             os.path.join(src_dir, stem + "-封面.jpg")]
    try:
        for f in os.listdir(src_dir):
            if f.lower().endswith((".jpg", ".jpeg", ".png")) and "封面" in f:
                p = os.path.join(src_dir, f)
                if p not in cands:
                    cands.append(p)
    except OSError:
        pass
    return [p for p in cands if os.path.isfile(p)]


def _sibling_bundle_dirs(output_dir, safe_name):
    """输出目录 + 剪映去重产生的同级「剧名(1)/(2)…」目录。"""
    output_dir = os.path.abspath(output_dir)
    dirs = [output_dir]
    parent = os.path.dirname(output_dir)
    base = os.path.basename(output_dir)
    # 只认「剧名(n)」形式，避免剧名本身带括号时误伤其它目录
    dup_pattern = re.compile(r"^" + re.escape(base) + r"\(\d+\)$")
    try:
        for name in os.listdir(parent):
            p = os.path.join(parent, name)
            if os.path.isdir(p) and name != base and dup_pattern.match(name):
                dirs.append(p)
    except OSError:
        pass
    return dirs


def _temp_export_dirs(output_dir, *extra_roots):
    """剪映导出临时目录：导出中的字节先落在 .__jianying_export_temp_folder__ 里，
    导出结束才落到最终路径。返回输出目录、其父目录以及 extra_roots 下存在的临时目录。"""
    out = os.path.abspath(output_dir)
    bases = [out, os.path.dirname(out)]
    for r in extra_roots:
        if r:
            bases.append(os.path.dirname(os.path.abspath(r)))
    dirs = []
    for base in bases:
        if not base:
            continue
        p = os.path.join(base, ".__jianying_export_temp_folder__")
        if os.path.isdir(p) and p not in dirs:
            dirs.append(p)
    return dirs


# 剪映导出中的临时产物名：UUID.mp4，编码完成才改名为正式文件
_UUID_MP4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.mp4$", re.I)


def _parent_temp_mp4s(output_dir):
    """导出根目录（output_dir 的父级）下属于本剧的 mp4：
    剪映在导出根目录先写 UUID.mp4 临时文件，完成后再改名为 <剧名>.mp4。
    目标目录是 <export_dir>/<剧名> 时，这些文件落在父级，必须单独盯，
    否则看门狗统计不到进度会误判卡死并把正常导出 kill 掉。"""
    out = os.path.abspath(output_dir)
    parent = os.path.dirname(out)
    if not parent or not os.path.isdir(parent):
        return []
    out_base = os.path.basename(out)
    res = []
    try:
        for name in os.listdir(parent):
            p = os.path.join(parent, name)
            if not os.path.isfile(p) or not name.lower().endswith(".mp4"):
                continue
            if _UUID_MP4_RE.match(name) or os.path.splitext(name)[0] == out_base:
                res.append(p)
    except OSError:
        pass
    return res


def _watchdog_size(real_export_file, output_dir, safe_name):
    """看门狗读取的总体积：只统计剪映真正在写盘的地方——
    UI 路径文件 + 同目录下同名/去重 mp4 + 该目录与其父目录下的临时分片目录，
    以及剪映去重兄弟目录、导出根目录下本剧的临时/成品 mp4。任一处在长即视为有进度。
    ⚠️ 已知真实导出文件时不能把 output_dir 整个递归算进去：那是本仓库代码目录
    （pylibs 恒定 253MB），体积永远不变，会立刻被判成“卡死”。"""
    out = os.path.abspath(output_dir)
    targets = []
    if real_export_file:
        targets.append(real_export_file)
        exp_dir = os.path.dirname(os.path.abspath(real_export_file))
        try:
            for name in os.listdir(exp_dir):
                p = os.path.join(exp_dir, name)
                # 剪映 5.9 编码期间写的是 UUID 临时名（如 e47af899-xxxx.mp4），
                # 完成时才 rename 成「剧名.mp4」。旧逻辑只认 startswith(safe_name)，
                # 会在长剧集导出中途看不到任何增长 → 1800s 误判卡死并杀掉剪映。
                if name.lower().endswith(".mp4") and os.path.isfile(p):
                    targets.append(p)
        except OSError:
            pass
        targets.extend(_temp_export_dirs(exp_dir))
        targets.extend(_temp_export_dirs(out))
    else:
        targets.append(out)
    targets.extend(_sibling_bundle_dirs(out, safe_name)[1:])
    targets.extend(d for d in _temp_export_dirs(out) if os.path.abspath(d) != out)
    targets.extend(_parent_temp_mp4s(out))
    seen, total = set(), 0
    for p in targets:
        ap = os.path.abspath(p)
        if ap in seen:
            continue
        seen.add(ap)
        total += _export_progress_size(ap)
    return total


def _adopt_growing_mp4(output_dir, safe_name, min_mtime, current=None):
    """UI ExportPath 失效时接管真实产物：在输出目录、去重兄弟目录、导出临时目录
    以及导出根目录（含剪映的 UUID 临时文件）里找本次新生成的 mp4，取最大者。"""
    best, best_size = None, 0
    candidates = []
    for d in _sibling_bundle_dirs(output_dir, safe_name) + _temp_export_dirs(output_dir):
        if not os.path.isdir(d):
            continue
        for root, _subdirs, files in os.walk(d):
            for name in files:
                if name.lower().endswith(".mp4"):
                    candidates.append(os.path.join(root, name))
    candidates.extend(_parent_temp_mp4s(output_dir))
    for p in candidates:
        if current and os.path.abspath(p) == os.path.abspath(current):
            continue
        if _mtime(p) < min_mtime:
            continue
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        if size > best_size:
            best, best_size = p, size
    return best


def _prune_bundle_dups(output_dir, safe_name):
    """删除剪映去重留下的空壳目录（无 mp4、无封面）；含成品/封面的一律保留并提醒。"""
    output_dir = os.path.abspath(output_dir)
    for d in _sibling_bundle_dirs(output_dir, safe_name):
        if os.path.abspath(d) == output_dir:
            continue
        keep = False
        for _root, _dirs, files in os.walk(d):
            for name in files:
                if name.lower().endswith((".mp4", ".jpg", ".jpeg", ".png", ".webp")) or "封面" in name:
                    keep = True
        if keep:
            dprint(f"⚠️ 保留非空去重目录（含成品/封面）: {d}")
            continue
        shutil.rmtree(d, ignore_errors=True)
        dprint(f"🧹 已清理空壳去重目录: {d}")


def _salvage_existing_output(draft_name, output_path, expected_duration, min_mtime=None, extra_dirs=None):
    """导出报错后的成品抢救：剪映可能在报错前已写出成品（含同名文件夹形态）。
    搜索范围：目标目录、目标目录的父目录（兼容「导出根目录/剧名子目录」与平铺两种布局）、
    以及调用方通过 extra_dirs 指定的额外目录；校验（时长+音轨）通过则归位为最终文件并视为成功。"""
    out_dir = os.path.dirname(os.path.abspath(output_path))
    if not expected_duration:
        dprint("⚠️ 无预期时长，跳过成品抢救（无法校验完整性，避免搬错上次残留）")
        return False
    search_dirs = [out_dir, os.path.dirname(out_dir)]
    for d in (extra_dirs or []):
        search_dirs.append(os.path.abspath(d))
    seen, uniq_dirs = set(), []
    for d in search_dirs:
        if d not in seen:
            seen.add(d)
            uniq_dirs.append(d)
    for search_dir in uniq_dirs:
        cand = _find_export_in_dir(search_dir, draft_name, min_mtime=min_mtime)
        if not cand:
            continue
        # 校验：时长 + 音轨
        dur = _ffprobe_duration(cand)
        if dur is None or abs(dur - expected_duration) > 2:
            continue
        if not _ffprobe_has_audio(cand):
            continue
        try:
            stem = os.path.splitext(os.path.basename(output_path))[0]
            if os.path.abspath(cand) != os.path.abspath(output_path):
                shutil.move(cand, output_path)
            for cover_src in _cover_candidates(os.path.dirname(cand), cand, draft_name):
                dst_cover = os.path.join(out_dir, stem + "-封面.jpg")
                if os.path.abspath(cover_src) != os.path.abspath(dst_cover):
                    shutil.move(cover_src, dst_cover)
                break
            leftover = os.path.dirname(cand)
            if leftover != out_dir and os.path.isdir(leftover) and not os.listdir(leftover):
                os.rmdir(leftover)
        except OSError:
            continue
        dprint(f"✅ 抢救到已完成成品: {cand}（校验通过）")
        return True
    return False


def _restart_jianying_to_home(exporter):
    """导出成功后重启剪映回首页（第 2 项：薄封装转调管理器 restart，唯一 kill 入口）。

    仅在关闭按钮失效时使用：导出已完成落盘或导出任务未开始，杀进程安全。
    """
    dprint("重启剪映以回到首页（实例管理器）...")
    try:
        ok = _get_manager(exporter).restart(jy_instance.HOME_READY_TIMEOUT_S)
    except jy_instance.JyInstanceError as e:
        dprint(f"⚠️ 重启失败（不影响导出结果）: {e}")
        return
    # 收尾步骤：重启后窗口可能仍在启动中，拿不到主窗口只告警，不影响导出结果。
    _rebind_from_manager(exporter, required=False)
    if ok:
        dprint("✅ 剪映已重启并回到首页")
    else:
        dprint("⚠️ 剪映已重启，但未检测到首页（可能仍在启动中，不影响导出结果）")


def _find_draft_dir(draft_name):
    """定位剪映草稿目录（统一草稿根解析：环境变量 > presets.json > 自动探测 > 默认）。"""
    root = get_projects_root()
    candidate = os.path.join(root, draft_name)
    if os.path.isdir(candidate):
        return candidate
    return None


def _draft_material_ids(d):
    """draft_content.materials 下所有素材 id 集合（串流恢复的前置条件之一）。"""
    ids = set()
    for lst in (d.get("materials") or {}).values():
        if not isinstance(lst, list):
            continue
        for m in lst:
            if isinstance(m, dict) and m.get("id"):
                ids.add(str(m["id"]))
    return ids


def _restore_streams_from_backup(draft_name):
    """导出前检查草稿是否被剪映合并了串流 segments，有的话用 pipeline 备份恢复。

    剪映 5.9 打开草稿时会自动把同轨首尾相连的 video segments 合并成 1 个大段
    （"串流视频"优化），合并时丢失 crop 后的 source_timerange.duration，
    导致音画不同步。pipeline 发布时会在草稿目录写一份 _pipeline_backup.json，
    本函数在打开草稿前比对，如果发现 video/audio 轨段数骤降则恢复。

    恢复门槛：duration 与素材 id 集合必须同时相等才允许覆盖 live。段数骤降只说明
    「像被合并」，若 duration 或素材集合已变，备份对应的不是当前这份时间线，
    覆盖会把别的内容写回去，所以宁可跳过并说明原因。
    写回统一走 draft_io.write_draft_content（writer=stream_restore），
    让 E1 认这次写入、不被误判成 externally_modified；不变量失败必须上抛。
    """
    import json
    draft_dir = _find_draft_dir(draft_name)
    if not draft_dir:
        return False
    content_path = os.path.join(draft_dir, "draft_content.json")
    backup_path = os.path.join(draft_dir, "_pipeline_backup.json")
    if not os.path.exists(backup_path):
        return False

    try:
        with open(content_path, "r", encoding="utf-8") as f:
            cur = json.load(f)
        with open(backup_path, "r", encoding="utf-8") as f:
            bak = json.load(f)
    except Exception as e:
        dprint(f"⚠️ 读取草稿/备份失败: {e}")
        return False

    # 恢复门槛：duration 与素材 id 集合必须同时相等，任一不满足就跳过并说明原因
    cur_duration = int(cur.get("duration") or 0)
    bak_duration = int(bak.get("duration") or 0)
    cur_ids = _draft_material_ids(cur)
    bak_ids = _draft_material_ids(bak)
    if cur_duration != bak_duration or cur_ids != bak_ids:
        ids_desc = "相等" if cur_ids == bak_ids else (
            f"不等（仅当前 {len(cur_ids - bak_ids)} 个、仅备份 {len(bak_ids - cur_ids)} 个）")
        dprint(
            f"⚠️ 跳过串流恢复：duration 当前={cur_duration} 备份={bak_duration}"
            f"（{'相等' if cur_duration == bak_duration else '不等'}），"
            f"素材 id 集合 {ids_desc}；需 duration 与素材 id 集合同时相等才允许备份覆盖 live")
        return False

    def _seg_counts(d):
        cnts = {}
        for t in d.get("tracks", []):
            if t.get("type") in ("video", "audio"):
                cnts[t["type"]] = cnts.get(t["type"], 0) + len(t.get("segments") or [])
        return cnts

    cur_cnt = _seg_counts(cur)
    bak_cnt = _seg_counts(bak)
    needs_restore = False
    for k in bak_cnt:
        # 段数 + 总时长双指标：时长相等已在内容门槛校验过，这里只判段数。
        # 剪映 5.9 的合并不一定是"腰斩"，部分合并（如 117→70）同样会丢
        # source_timerange，所以只要段数变少就触发恢复；内容门槛保证备份
        # 对得上当前时间线（duration 与素材 id 集合都相等）。
        if cur_cnt.get(k, 0) < bak_cnt[k]:
            needs_restore = True
            break

    if not needs_restore:
        dprint(f"🛡️ 草稿轨道正常: 当前 {cur_cnt} vs 备份 {bak_cnt}，无需恢复")
        return False

    # 恢复 video + audio tracks（字幕轨/贴纸轨/材质等保持当前版本）
    # 把当前 draft 里所有 video/audio tracks 整体替换成备份里的对应 tracks
    restore_types = {"video", "audio"}
    bak_tracks_by_type = {t.get("type", ""): [] for t in bak.get("tracks", [])
                          if t.get("type") in restore_types}
    for t in bak.get("tracks", []):
        if t.get("type") in restore_types:
            bak_tracks_by_type[t["type"]].append(t)

    cur_tracks = cur.get("tracks", [])
    new_tracks = []
    restored = 0
    bak_idx = {t: 0 for t in bak_tracks_by_type}
    for t in cur_tracks:
        ttype = t.get("type", "")
        if ttype in restore_types and bak_tracks_by_type.get(ttype):
            bi = bak_idx[ttype]
            if bi < len(bak_tracks_by_type[ttype]):
                cur_n = len(t.get("segments") or [])
                bak_n = len(bak_tracks_by_type[ttype][bi].get("segments") or [])
                if cur_n < bak_n:
                    new_tracks.append(bak_tracks_by_type[ttype][bi])
                    restored += 1
                else:
                    new_tracks.append(t)
                bak_idx[ttype] = bi + 1
            else:
                new_tracks.append(t)
        else:
            new_tracks.append(t)
    cur["tracks"] = new_tracks

    # 写回统一走 draft_io：不变量断言 → .before_restore.bak 备份 → 原子替换 → E1 留痕。
    # DraftInvariantError 不在这里捕获，必须上抛（调用方也不得降级成继续导出）。
    draft_io.write_draft_content(
        cur, content_path, writer="stream_restore",
        backup_suffix=".before_restore.bak")
    dprint(f"🛡️ 草稿轨道已恢复: {restored} 条轨 从备份还原，"
           f"当前 video/audio segments: {_seg_counts(cur)}")
    return True


def _restore_streams_before_export(draft_name):
    """导出前恢复检查的包装：草稿不变量失败必须上抛，其它异常只告警继续导出。"""
    try:
        return _restore_streams_from_backup(draft_name)
    except draft_io.DraftInvariantError:
        raise
    except Exception as e:
        dprint(f"⚠️ 恢复检查失败（继续导出）: {e}")
        _flow(f"导出前轨道检查失败（继续导出）: {e}")
        return False


def run(draft_name, output_path, move_output=False, expected_duration=None,
        keep_open=False, fallback_dir=None, cold_start=False, resolution=None,
        reuse_edit=False):
    # 进度上下文每次任务重来：采样/已通知档位清零；预期总量在导出开始前采样一次
    # （旧成品此刻还在原地，量到的就是上一版 size，等价于 job outputs 里那个数）
    _PROGRESS_SAMPLES.clear()
    _PROGRESS_TOASTED.clear()
    _last_progress_write[0] = 0.0
    total_bytes, total_source = _expected_export_bytes(output_path, expected_duration,
                                                       draft_name)
    _TASK.update(draft=draft_name, output=output_path, move=move_output,
                 status="running", stage="准备", start_time=time.time(),
                 expected_duration=expected_duration, real_file=None,
                 expected_bytes=total_bytes, total_source=total_source)
    _last_progress_toast[0] = _TASK["start_time"]  # 定时通知从任务开始计时（首次 300s）
    dprint(f"进度口径：预期成品 {total_bytes/1073741824:.2f} GB（{total_source}）"
           if total_bytes else "进度口径：无预期成品体积，百分比将显示「无估算」")
    dprint(f"任务: 导出【{draft_name}】 -> {output_path}（搬运={'开' if move_output else '关'}）")
    _flow(f"任务启动：导出【{draft_name}】→ {output_path}（搬运={'开' if move_output else '关'}，"
          f"最多 {_TASK['attempts_max']} 次尝试）")

    # 1. 预检：先卡剪映版本，再验素材；两者都在启动剪映之前，不进重试。
    #    只有两项都通过才置 _PREFLIGHT_DONE——预检失败时下一轮会重跑预检，
    #    不会因为提前置位而跳过检查直接启剪映。
    if not _PREFLIGHT_DONE[0]:
        _TASK["stage"] = "环境预检"
        try:
            _jy_exe = jl.resolve_jianying_exe(log_fn=dprint)
        except jl.JianyingLaunchError as exc:
            msg = f"剪映版本预检不通过（仅支持 {jl.REQUIRED_JY_VERSION}）：{exc}"
            _TASK["errors"].append(msg)
            _TASK["stage"] = "环境预检失败"
            _flow(msg)
            raise Exception(msg)
        dprint(f"✅ 剪映版本预检通过: {_jy_exe}")

        _TASK["stage"] = "素材预检"
        ok_n, problems = _preflight_media(draft_name)
        if problems:
            brief = "、".join(os.path.splitext(os.path.basename(p))[0]
                             for p, _why in problems[:12])
            tail = f" 等 {len(problems)} 个" if len(problems) > 12 else ""
            _TASK["errors"].append(
                "素材预检不通过：\n" + "\n".join(
                    f"  - {p}  {why}" for p, why in problems))
            _TASK["stage"] = "素材预检失败"
            _flow(f"素材预检不通过：{len(problems)} 个源文件损坏（{brief}{tail}）")
            raise Exception(f"素材预检不通过：{len(problems)} 个源文件损坏或缺失（{brief}{tail}）")
        dprint(f"✅ 素材预检通过: {ok_n} 个源文件（缺失/损坏=0）")
        _flow(f"素材预检通过：{ok_n} 个源文件通过校验")
        _PREFLIGHT_DONE[0] = True

    # 2. 确保实例可用：reuse_edit 时草稿已在编辑页且刚操作完，直接绑定窗口导出，
    #    跳过「软关回首页 → 重开草稿」（剪映 5.9 上软关后立即重开同一草稿，
    #    is_edit_page 会长时间 False，触发 80s 打开草稿超时反复失败）；
    #    其余入口仍由实例管理器判定复用/重启，前提是首页真能用。
    _TASK["phase"] = "cold_start"
    exporter = Exporter(auto_connect=False)
    reused_edit = False
    if reuse_edit:
        try:
            exporter.connect(retry=True)
            reused_edit = bool(exporter.is_edit_page())
        except Exception as e:
            dprint(f"⚠️ 复用编辑页探测失败，回退常规流程: {e}")
        if reused_edit:
            dprint("✅ 复用当前编辑页（跳过软关回首页/重开草稿），开始导出流程")
            _flow("实例就绪：复用当前编辑页")
        else:
            dprint("⚠️ 声明复用但当前不在编辑页，回退到常规「首页→打开草稿」流程")
    if not reused_edit:
        try:
            ok = _get_manager(exporter).ensure_for_export(force_clean=cold_start)
        except jy_instance.JyInstanceError as e:
            raise Exception(f"冷启动失败：{e}")
        if not ok:
            raise Exception("冷启动失败：剪映未能停在可交互首页")
        _rebind_from_manager(exporter)
        dprint("✅ 实例就绪（可交互首页），开始导出流程")
        _flow("实例就绪：可交互首页（复用/重启由管理器判定）")

    # 3. 导出前修复：剪映可能在 pipeline 发布后打开过草稿，
    #    自动合并串流 video segments 导致 crop 元数据丢失 → 音画不同步
    restored = _restore_streams_before_export(draft_name)
    _flow("导出前轨道检查：已从备份恢复串流片段" if restored else "导出前轨道检查：轨道正常，无需恢复")

    if not reused_edit:
        # 打开草稿：reuse_edit 时已在编辑页，跳过
        _TASK["stage"] = "打开草稿"
        _TASK["phase"] = "open_draft"
        exporter.open_draft(draft_name)
        _flow("已进入编辑页")

    # 2.4 导出前闸门：必须先确认停在编辑页，否则后续导出与产物检查必然失败。
    #     3 次机会：不在编辑页就回首页重开草稿；3 次都不行则重启一次剪映再检查，
    #     重启后仍进不去编辑页才中止导出。
    def _on_edit_page():
        try:
            return bool(exporter.is_edit_page())
        except Exception:
            return False

    _reached_edit = _on_edit_page()
    for _attempt in range(1, 4):
        if _reached_edit:
            break
        dprint(f"⚠️ 导出前检查：当前不在编辑页（第 {_attempt}/3 次），重新打开草稿 {draft_name} ...")
        _flow(f"导出前检查：不在编辑页，重开草稿（{_attempt}/3）")
        try:
            exporter.switch_to_home()
        except Exception as _e:
            dprint(f"⚠️ 回首页失败，仍尝试重开草稿: {_e}")
        exporter.open_draft(draft_name)
        _reached_edit = _on_edit_page()

    if not _reached_edit:
        dprint("⚠️ 导出前检查：3 次重开草稿仍未进入编辑页，重启剪映后再检查一次 ...")
        _flow("导出前检查：3 次未进编辑页，重启剪映后重试")
        try:
            ok = _get_manager(exporter).ensure_for_export(force_clean=True)
        except Exception as e:
            raise Exception(f"导出前检查：重启剪映失败（{e}），已中止导出")
        if not ok:
            raise Exception("导出前检查：重启剪映后未能停在可交互首页，已中止导出")
        _rebind_from_manager(exporter)
        exporter.open_draft(draft_name)
        if not _on_edit_page():
            raise Exception("导出前检查：重启剪映后仍未进入编辑页，已中止导出")
        dprint("✅ 导出前检查：重启剪映后已进入编辑页")
        _flow("导出前检查：重启剪映后已进入编辑页")

    # 2.5 磁盘预检（移植自老脚本）：目标盘余量不足预估成品 1.2 倍时直接拒绝启动
    _check_disk_space(output_path, expected_duration)

    # 3. 导出（剪映导出到它自己记住的路径，脚本负责定位与校验；
    #    move_output=True 时再把成品+封面搬到 output_path）
    _TASK["phase"] = "export"
    export_started = time.time()
    try:
        exporter.export(output_path, draft_name, resolution=resolution,
                        expected_duration=expected_duration, move_output=move_output)
    except Exception as e:
        # 异常抢救（移植自老脚本）：剪映可能在报错前已写出完整成品，校验通过则视为成功
        dprint(f"⚠️ 导出流程异常: {e}，尝试抢救成品...")
        _TASK["errors"].append(f"导出流程异常: {e}")
        if _salvage_existing_output(draft_name, output_path, expected_duration,
                                    min_mtime=export_started - 5,
                                    extra_dirs=[fallback_dir] if fallback_dir else None):
            dprint("✅ 成品已抢救归位，本次导出视为成功")
            _TASK.update(status="success", stage="抢救成功")
            _flow("异常抢救成功：成品已归位，本次导出视为成功")
            _flush_task(done=True, final_file=output_path)
        else:
            raise

    # 4. 收尾：先回首页把草稿关掉，再决定是否保留实例。
    #    keep_open（批内复用）：实例留着，但必须停在首页——下一份导出会直接在
    #    同一个实例里打开新草稿，停在编辑页会把上一份状态带过去。
    #    单份导出：回首页后 WM_CLOSE 关闭，保持"用完就关"。
    #    回首页失败时关实例兜底，下一次导出重新拉起一个干净的。
    #    失败都不影响导出结果（成品已落盘校验）。
    # 收尾要走 UIA（回首页/关剪映），当前桌面 UIA 退化时单次探测可达数十秒；
    # 必须写一条 flow 落盘，否则 Console 的 last_line 会一直停在「搬运归位完成」，
    # 前端看似卡住没结束（实际在静默收尾）。
    _flow("成品已归位，正在收尾：返回首页并关闭剪映（UIA 操作，可能耗时数十秒）…")
    home_ok = False
    try:
        exporter.switch_to_home()
        home_ok = True
    except Exception as e:
        dprint(f"⚠️ 导出后回首页失败（不影响导出结果）: {e}")
    if not keep_open:
        try:
            if _get_manager(exporter).shutdown():
                dprint("✅ 剪映已正常关闭（WM_CLOSE），实例不再空转")
            else:
                dprint("⚠️ 剪映未能在时限内关闭（不影响导出结果）")
        except Exception as e:
            dprint(f"⚠️ 导出后关闭剪映失败（不影响导出结果）: {e}")
    elif not home_ok:
        try:
            _get_manager(exporter).shutdown()
            dprint("⚠️ 回首页失败，已关闭实例；下一份导出会重新拉起")
        except Exception as e:
            dprint(f"⚠️ 回首页失败且关闭实例失败，下一份可能受影响: {e}")
    _flow("✅ 收尾完成（剪映已关闭/已回首页）")

def subtitle_gate(draft_name, roots=None):
    """缺字幕导出闸门：返回 cover_job 的缺字幕集号（空列表=放行）。

    roots 为空时读 export_config.get_watch_roots()（series_root + watch.roots 额外根）；
    找不到 job.json 时返回 []
    （独立手敲本脚本、无任务目录时不误拦）。与 series_runner._job_dir_for 同规则。
    """
    try:
        import job_manifest as jm
    except Exception:
        return []
    if roots is None:
        try:
            _pipeline_dir = os.path.join(_REPO_ROOT, "pipeline")
            if _pipeline_dir not in sys.path:
                sys.path.insert(0, _pipeline_dir)
            import export_config as pc
            roots = pc.get_watch_roots()
        except Exception:
            roots = []
    hits = []
    for root in roots:
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for d in names:
            if not draft_name.startswith(d):
                continue
            cand = os.path.join(root, d, "cover_job")
            if os.path.isfile(os.path.join(cand, "job.json")):
                hits.append((len(d), cand))
    if not hits:
        return []
    hits.sort(reverse=True)
    best = [c for n, c in hits if n == hits[0][0]]
    if len(best) > 1:
        return []
    return jm.subtitle_missing(best[0])


def _post_export_gate(draft_name, output_path, require_cover=True, cover_fallback_image=None):
    """直调本脚本的收尾守卫：无 job 上下文，只跑 4/5/6（三件套→质检→收尾证据）。

    require_cover=False 表示本次没有 cover_job（如准入）：三件套只验 mp4 + progress，
    封面缺失只记录不判失败；mp4 / progress 缺失仍照常失败。

    cover_fallback_image：剪映 5.9 导出不再自动落 `<剧名>-封面.jpg`，但用户上传过自定义封面
    （已写进草稿 draft_cover.jpg）。门禁前用它补位，避免「视频完整导出却因缺封面判失败」。

    前置三项守卫（reap / 配置覆盖 / 归档旧产物）需要 job 目录，直调没有落点，
    这里**显式**打印跳过说明——静默略过会让排查误以为守卫已经跑过。
    由 series_runner 拉起时（JY_GUARD_PARENT=1）不重复执行，守卫由父进程统一跑。
    """
    import export_guard as eg
    if require_cover and cover_fallback_image and os.path.isfile(cover_fallback_image):
        dst_cover = os.path.splitext(output_path)[0] + "-封面.jpg"
        if not os.path.isfile(dst_cover):
            try:
                shutil.copyfile(cover_fallback_image, dst_cover)
                dprint(f"封面已用自定义封面补位: {dst_cover}")
            except OSError as e:
                dprint(f"⚠️ 封面补位失败（已忽略）: {e}")
    print("[guard] 无 job 上下文，跳过 reap / 配置覆盖 / 归档旧产物")
    mp4 = _TASK.get("real_file") or output_path
    if not os.path.isfile(mp4):
        mp4 = output_path
    # done 进度固定写在 output_path 旁（--move 与否都一样），显式传进去
    res = eg.gate_after_export(
        draft_name, mp4, job_dir=None, started_at=_TASK.get("start_time"),
        verify=True, verify_script=os.path.join(_REPO_ROOT, "pipeline", "verify_export.py"),
        creationflags=_NO_WINDOW, progress_path=output_path + ".progress.json",
        require_cover=require_cover,
        log=lambda m: dprint(f"[guard] {m}"))
    return res["ok"], res["brief"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="剪映自动化导出工具")
    parser.add_argument("draft_name", help="草稿名称")
    parser.add_argument("output_path", help="目标文件路径")
    parser.add_argument("--move", action="store_true",
                        help="导出后把成品+封面搬运到目标路径（默认关闭，保留剪映原生目录结构）")
    parser.add_argument("--expect-duration", type=float, default=None, metavar="秒",
                        help="草稿预期时长（秒），提供时校验成品时长误差<2s，不符则判失败")
    parser.add_argument("--keep-open", action="store_true",
                        help="导出成功后保持剪映当前页面（默认重启剪映回首页）")
    parser.add_argument("--fallback-dir", default=None, metavar="目录",
                        help="成品抢救时的额外搜索目录（默认自动包含目标目录的父目录）")
    parser.add_argument("--retries", type=int, default=2,
                        help="UI 类失败重试次数（默认 2，即共 3 次尝试；非 UI 错误不重试）")
    parser.add_argument("--cold-start", action="store_true",
                        help="显式强制干净启动（杀进程→拉起→等可交互首页）；"
                             "默认由实例管理器判定复用还是重启")
    parser.add_argument("--resolution", default=None, choices=["480P", "720P", "1080P", "2K", "4K"],
                        help="导出分辨率（默认 None=沿用剪映当前值）")
    parser.add_argument("--no-cover", action="store_true",
                        help="本次无 cover_job：导出后门禁只校验 mp4 + progress，"
                             "封面缺失仅记录不判失败（显式声明，不靠文件存在性推断）")
    parser.add_argument("--cover-fallback-image", default=None, metavar="图片",
                        help="剪映未生成 <剧名>-封面.jpg 时用它补位（通常是草稿里的 draft_cover.jpg，"
                             "即用户上传的自定义封面），避免导出成功却因缺封面判失败")
    parser.add_argument("--reuse-edit", action="store_true",
                        help="复用当前已打开的编辑页直接导出（跳过软关回首页/重开草稿）；"
                             "仅当草稿确实在编辑页时生效，否则自动回退常规流程。准入场景使用")

    args = parser.parse_args()

    # 缺字幕策略：直调本脚本也要拦（不依赖调用方是否已检查）
    _missing = subtitle_gate(args.draft_name)
    if _missing:
        print("⛔ 缺字幕未修复：第" + "、".join(str(n) for n in _missing) + "集")
        print("   请重剪这些集，确认字幕非空后重跑；未修复前不会导出。")
        sys.exit(2)

    # 重试循环（移植自老脚本）：UI 类失败 → 回首页（内含关闭按钮/重启兜底）→ 重试
    attempts = 1 + max(0, args.retries)
    _TASK.update(draft=args.draft_name, output=args.output_path, move=args.move,
                 attempts_max=attempts, start_time=time.time())
    for attempt in range(1, attempts + 1):
        _TASK["attempt"] = attempt
        try:
            if attempt > 1:
                _flow(f"开始第 {attempt}/{attempts} 次尝试")
            run(args.draft_name, args.output_path,
                move_output=args.move, expected_duration=args.expect_duration,
                keep_open=args.keep_open, fallback_dir=args.fallback_dir,
                cold_start=args.cold_start and attempt == 1,
                resolution=args.resolution,
                reuse_edit=args.reuse_edit)
            if os.environ.get("JY_GUARD_PARENT") != "1":
                gate_ok, gate_brief = _post_export_gate(
                    args.draft_name, args.output_path, require_cover=not args.no_cover,
                    cover_fallback_image=args.cover_fallback_image)
                if not gate_ok:
                    print(f"⛔ 导出后校验未通过: {gate_brief}")
                    sys.exit(3)
            sys.exit(0)
        except Exception as e:
            reason = str(e)
            category, strat = _classify_failure(reason)
            _TASK["failure_class"] = category
            retryable = bool(strat.get("retryable"))
            action = strat.get("action", "restart")
            if (not retryable) or attempt >= attempts:
                _TASK["errors"].append(f"[尝试 {attempt}] [{category}] {reason}")
                _TASK.update(status="failed", stage="失败")
                _flow(f"任务失败（{category}，动作={action}，第 {attempt}/{attempts} 次后停止）："
                      f"{reason[:160]}")
                dprint(f"❌ 错误[{category}/{action}]: {reason}")
                if not retryable:
                    dprint(f"⛔ 类别 {category} 不可重试，直接终止（避免空转）。")
                dprint("-" * 40)
                dprint("💡 建议：如果脚本无法定位窗口或草稿，请尝试【手动重启剪映程序】后再运行。")
                dprint("-" * 40)
                dprint(traceback.format_exc())
                _flush_task()
                # 非交互环境（pipeline 子进程 stdin 已关闭）input 会抛 EOFError，
                # 把真实堆栈顶掉、还让退出码看起来是 input 的错而不是导出失败
                try:
                    if sys.stdin.isatty():
                        input("按回车键退出...")
                except (EOFError, OSError):
                    pass
                sys.exit(1)
            _TASK["errors"].append(f"[尝试 {attempt}] [{category}] {reason}")
            _flow(f"第 {attempt} 次尝试失败（{category}，动作={action}）：{reason[:160]}，自愈后重试")
            dprint(f"⚠️ 导出失败[{category}]（{reason}），执行 {action} 后重试"
                   f"（{attempt}/{attempts - 1}）...")
            _do_recovery(action)
            time.sleep(5)
