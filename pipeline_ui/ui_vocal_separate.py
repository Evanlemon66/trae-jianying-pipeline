# -*- coding: utf-8 -*-
"""
人声分离（剪映 VIP 云功能，异步处理）
====================================
流程：
  0. Ctrl+F 全屏基准态（ui_fullscreen.ensure_fullscreen，尺寸漂移自动重进）
  1. 预设轨整理：主轨双重校验(M1最底video+M2封面) → 非主轨 锁定+隐藏
  2. Home 回首帧 → 点主视频片段 → Ctrl+A 全选
  3. 点顶部"音频"Tab（UIA 滚动条锚定，比例兜底）
  4. 滚动面板到底 → UIA 找 PanelSettingsGroup(含 VEComboBox) → 开关在组头部左侧
  5. 像素判状态（蓝=开）→ 关则点击，点击后验证+重试
  6. 轮询：按 End 跳最后一帧 + scan_tracks，新轨道出现即完成
  7. 成功后【不恢复】预设轨（保持锁定+隐藏，恢复会污染后续识别/分离步骤；
     统一恢复点 = [5] 分离音频收尾的 restore_all_tracks）

跨机器说明：
  - 开关/ComboBox 全部走 UIA BoundingRectangle，与分辨率无关
  - 音频Tab 不在 UIA 树：优先用面板右侧 ScrollBar 的 UIA 位置锚定，失败退回比例坐标
  - 点击后像素验证（蓝对勾 (0,193,205)），失败自动重试
"""

from __future__ import annotations

import time
import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pyautogui
pyautogui.FAILSAFE = False
from PIL import Image

from ui_core import (
    dprint, connect_jianying,
    send_keys, capture_region, get_window_rect, op_mark, op_stage,
    _resolve_prop, PROPERTY_ID_FULLDESC, select_main_track,
)
from ui_track_ops import (scan_tracks, find_main_track, hide_preset_tracks,
                          unhide_all_tracks, _ui_scale)
from ui_fullscreen import ensure_fullscreen
from lib.jianying_launch import poll_with_timeout


# ================= 卡死防护：UI 调用超时 + 假死检测 =================
# 点击人声分离开关后剪映进入高负载，UI 线程可能假死；此时 OCR/截图的 BitBlt
# 会阻塞主线程（实测卡死 6.5min+，直到窗口崩溃才恢复）。两道防线：
#   ① _safe_ui_call：daemon 线程 + join 超时，单次 OCR/截图永不拖死主线程；
#   ② _check_hung_and_raise：Win32 IsHungAppWindow 主动检测假死，连续命中
#      则 raise JianyingHungError，由上层重开草稿自愈（不等窗口崩溃）。
def _tuning(key, default):
    """读「策略参数」（presets.ui_tuning > calibration > DEFAULTS）；失败用 default。"""
    try:
        from ui_calibration import get_tuning
        v = get_tuning(key, default)
        return default if v is None else v
    except Exception:
        return default


_UI_CALL_TIMEOUT = float(_tuning('ui_call_timeout', 8.0))   # 单次 OCR/截图超时阈值（s）
_HUNG_STREAK = int(_tuning('hang_streak', 2))               # 连续命中次数才认定假死（防抖）
_HUNG_MIN_INTERVAL = float(_tuning('hang_min_interval', 3.0))  # 两次检测的最小间隔（s）
_STALL_SECS = int(_tuning('vocal_stall_secs', 300))         # 产物连续无增长多久判定分离线程已死（s）
_UIA_CONNECT_TIMEOUT = float(_tuning('uia_connect_timeout', 10))   # 单次连接 UIA 超时（s）
_UIA_RECT_TIMEOUT = float(_tuning('uia_rect_timeout', 8))          # 取窗口矩形超时（s）
_CONFIRM_GRACE_RATIO = float(_tuning('confirm_unresponsive_grace_ratio', 3))
_HANG_CPU_QUIET_S = float(_tuning('hang_cpu_quiet_s', 60))         # 无响应多久后判「忙/假死」
_HANG_CPU_SAMPLE_S = float(_tuning('hang_cpu_sample_s', 1.0))      # CPU 采样时长
_UIA_PROBE_TIMEOUT = float(_tuning('uia_probe_timeout', 15))        # 终局复核/唤醒前探测超时
_FREEZE_SAMPLES = int(_tuning('hang_freeze_samples', 5))            # 假死判定采样次数
_FREEZE_GAP_S = float(_tuning('hang_freeze_sample_s', 3))           # 假死判定采样间隔（秒）
_FREEZE_PROBE_AFTER_S = float(_tuning('hang_freeze_after_s', 10))   # 无响应多久后开始假死采样（秒）
# 画面冻结但剪映 CPU 仍在活跃时，最多再等多久才认定假死（秒）。
# 2026-12-17 破庙(268集)事故：点开人声分离开关后剪映要建 268 条分离任务，
# 界面/UIA 会真卡 10-30s，而「处理中 xx.x%」每 1% 要走 ~100s → 画面 12s 不变是正常的，
# 旧逻辑 13s 就判假死强杀 → 白杀两次健康实例（重试时还连带出 None 解包异常）。
_FREEZE_KILL_AFTER_S = float(_tuning('hang_freeze_kill_after_s', 300))


def _progress_frozen():
    """播放器顶部「人声分离处理中 xx.x%」区域像素指纹连续不变 → 判定假死。

    2026-12-16 事故：剪映死锁时 CPU 仍能打满 102%，用 CPU 判「忙」会漏判真卡死。
    该区域约在窗口宽度 44%~62%、高度 1%~7%（2560x1368 实测），取画面不依赖 UIA，
    UIA 阻塞时照样能采到；真卡死时画面完全静止（实测 20.0% 连采 5 次全等）。
    """
    try:
        import hashlib
        import win32gui
        from PIL import ImageGrab
        hwnd = _win32_jianying_hwnd()
        if not hwnd:
            return False
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        w, h = int(r - l), int(b - t)
        if w < 200 or h < 100:
            return False
        box = (int(l + w * 0.44), int(t + h * 0.01),
               int(l + w * 0.62), int(t + h * 0.07))
        sigs = []
        for i in range(_FREEZE_SAMPLES):
            im = ImageGrab.grab(bbox=box, all_screens=True)
            sigs.append(hashlib.md5(im.tobytes()).hexdigest())
            if i < _FREEZE_SAMPLES - 1:
                time.sleep(_FREEZE_GAP_S)
        same = len(set(sigs)) == 1
        dprint(f"  🧊 进度区域采样 {_FREEZE_SAMPLES} 次 → {'完全一致（疑似假死）' if same else f'{len(set(sigs))} 种画面（仍在刷新）'}")
        return same
    except Exception as e:
        dprint(f"  ⚠️ 假死采样失败（忽略本轮）: {e}")
        return False
_REVIVE_TASK_TIMEOUT = float(_tuning('revive_task_timeout', 40))    # 唤醒分离任务超时
_VOCAL_DONE_TIMEOUT = int(_tuning('vocal_done_timeout', 600))       # 等分离完成最长（秒）
_VOCAL_APPEAR_TIMEOUT = int(_tuning('vocal_appear_timeout', 120))   # 等「处理中」出现最长（秒）
_TIMELINE_READY_TIMEOUT = int(_tuning('timeline_ready_timeout', 90))  # 等时间线渲染（秒）
                            # 实测正常情况最长一次停顿 123.9s（524 产物、混沌灵根），
                            # 取 300s 留 2.4 倍余量；真实死锁是无限的，5 分钟足够识别。
_hung_streak = 0
_hung_last_check = 0.0


def _reset_hung_guard():
    """run_vocal_separate 入口调用：重试时清掉上一轮的假死计数。"""
    global _hung_streak, _hung_last_check
    _hung_streak = 0
    _hung_last_check = 0.0


def _safe_ui_call(fn, timeout=_UI_CALL_TIMEOUT, default=None):
    """在 daemon 线程执行 fn，超时或异常返回 default。防 UI 假死拖死主线程。"""
    ok, val = poll_with_timeout(fn, timeout)
    return val if ok else default


class JianyingHungError(Exception):
    """检测到剪映窗口假死：立即停止 UI 交互，交由上层重开草稿自愈。"""
    pass


def _win_hwnd(win):
    try:
        return int(getattr(win, 'NativeWindowHandle', 0) or 0)
    except Exception:
        return 0


def _is_jianying_hung(win):
    """Win32 IsHungAppWindow：目标窗口线程 5s 不处理消息即判假死。"""
    hwnd = _win_hwnd(win)
    if not hwnd:
        return False
    try:
        import ctypes
        u32 = ctypes.windll.user32
        u32.IsHungAppWindow.argtypes = [ctypes.c_void_p]
        u32.IsHungAppWindow.restype = ctypes.c_bool
        return bool(u32.IsHungAppWindow(ctypes.c_void_p(hwnd)))
    except Exception:
        return False


def _is_jianying_hung_any():
    """不依赖 UIA 的假死探测：枚举 JianyingPro 进程的顶层窗口，全部未响应即判假死。

    产物等待循环里可能已经跑了几十分钟，期间剪映崩溃重启过 → 旧 UIA 句柄失效，
    IsHungAppWindow(旧 hwnd) 会返回 False 造成漏判。这里每次重新枚举。

    ⚠️ 必须按**进程 PID** 过滤，不能按窗口标题含「剪映」：浏览器标签页标题
    「剪映工作流 Console - Google Chrome」也含「剪映」且永不卡死，按标题过滤
    会让 all() 永远为 False（2026-12-15 实测踩到）。
    """
    try:
        import ctypes
        import ctypes.wintypes as wt
        import psutil
        pids = {p.pid for p in psutil.process_iter(['name'])
                if 'jianyingpro' in (p.info.get('name') or '').lower()}
        if not pids:
            return False
        u = ctypes.windll.user32
        u.IsHungAppWindow.argtypes = [ctypes.c_void_p]
        u.IsHungAppWindow.restype = ctypes.c_bool
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
        hits = []
        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        # windll.user32 是进程内共享缓存：jpd/jianying_launch 先前调用会把
        # EnumWindows.argtypes 设成它们自己的 _Proc 类型，这里必须重置为本模块的
        # CB，否则 isinstance 校验抛 "expected WinFunctionType instance instead of
        # WinFunctionType"，导致枚举为空、退化全屏截取。
        u.EnumWindows.argtypes = [CB, wt.LPARAM]
        u.EnumWindows.restype = ctypes.c_bool

        def _cb(h, _l):
            try:
                pid = wt.DWORD()
                u.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(pid))
                if pid.value in pids:
                    hits.append(bool(u.IsHungAppWindow(ctypes.c_void_p(h))))
            except Exception:
                pass
            return True

        u.EnumWindows(CB(_cb), 0)
        return bool(hits) and all(hits)
    except Exception:
        return False


def _check_hung_and_raise(win=None):
    """轮询点调用：限频检测假死，连续命中则 raise JianyingHungError。

    win 可为 None：产物等待循环没有窗口对象，改用窗口枚举探测。
    """
    global _hung_streak, _hung_last_check
    now = time.time()
    if now - _hung_last_check < _HUNG_MIN_INTERVAL:
        return
    _hung_last_check = now
    hung = _is_jianying_hung(win) if _win_hwnd(win) else _is_jianying_hung_any()
    if hung:
        _hung_streak += 1
        dprint(f"  ⚠️ 检测到剪映窗口未响应（连续 {_hung_streak}/{_HUNG_STREAK}）")
        if _hung_streak >= _HUNG_STREAK:
            raise JianyingHungError(
                f"剪映窗口假死（连续 {_hung_streak} 次检测未响应）")
    else:
        if _hung_streak:
            dprint("  ✅ 剪映窗口恢复响应，假死计数清零")
        _hung_streak = 0


def _jianying_window_diag():
    """诊断剪映窗口状态（进程数/窗口数/可见数/最大面积），截图失败时打日志用。

    进程数先用 psutil 取（最可靠），窗口枚举 win32gui→ctypes 逐级兜底；
    枚举失败也至少报出进程数，避免只打「诊断异常」无法判断是否真崩。
    """
    pids = _jianying_alive_pids()
    if pids is not None and not pids:
        return '未发现 JianyingPro 进程（已退出）'
    rows = []
    enum_err = None
    # ---- win32gui ----
    try:
        import win32gui
        import win32process

        def _cb(h, _l):
            try:
                _, pid = win32process.GetWindowThreadProcessId(h)
                if pid in pids:
                    vis = bool(win32gui.IsWindowVisible(h))
                    r = win32gui.GetWindowRect(h)
                    area = max(0, r[2]-r[0]) * max(0, r[3]-r[1])
                    rows.append((pid, vis, area))
            except Exception:
                pass
            return True
        win32gui.EnumWindows(_cb, 0)
    except Exception as e:
        enum_err = e
        # ---- ctypes 兜底 ----
        try:
            import ctypes
            import ctypes.wintypes as wt
            u = ctypes.windll.user32
            u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
            u.IsWindowVisible.argtypes = [ctypes.c_void_p]
            rows = []
            CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
            # 重置共享缓存的 EnumWindows.argtypes 为本模块 CB（详见 _is_jianying_hung_any）
            u.EnumWindows.argtypes = [CB, wt.LPARAM]
            u.EnumWindows.restype = ctypes.c_bool

            def _cb(h, _l):
                try:
                    pid = wt.DWORD()
                    u.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(pid))
                    if pid.value in pids:
                        vis = bool(u.IsWindowVisible(ctypes.c_void_p(h)))
                        r = wt.RECT()
                        u.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(r))
                        area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
                        rows.append((pid.value, vis, area))
                except Exception:
                    pass
                return True
            u.EnumWindows(CB(_cb), 0)
            enum_err = None
        except Exception as e2:
            enum_err = e2
    n_proc = len(pids) if pids is not None else '?'
    vis = [r for r in rows if r[1]]
    base = (f'进程 {n_proc} 个 / 顶层窗口 {len(rows)} 个 / 可见 {len(vis)} 个'
            f' / 最大可见面积 {max([r[2] for r in vis], default=0)}px')
    if enum_err:
        base += f'（窗口枚举异常: {enum_err}）'
    return base


def _wait_draft_warm(min_wait=20.0, max_wait=90.0, cpu_thresh=25.0):
    """等草稿预热（缩略图/波形渲染）结束，再点人声分离开关。

    2026-12-15 三次崩溃（13:07 / 14:39 / 17:40）都发生在「草稿刚打开、缩略图还在
    生成」时立刻点击开关；两次成功都发生在草稿已预热之后。预热期剪映 CPU 高企，
    此时再叠加 260+ 段的分离任务，会把界面层压垮（窗口销毁、进程残活、产物停住）。
    """
    try:
        import psutil
        procs = [p for p in psutil.process_iter(['name'])
                 if 'jianyingpro' in (p.info.get('name') or '').lower()]
        if not procs:
            return False
        for p in procs:
            try:
                p.cpu_percent(interval=None)   # 预热计数器，首次必返回 0
            except Exception:
                pass
        t0 = time.time()
        calm = 0
        cpu = 0.0
        while time.time() - t0 < max_wait:
            time.sleep(2.0)
            cpu = 0.0
            for p in procs:
                try:
                    cpu += p.cpu_percent(interval=None)
                except Exception:
                    pass
            calm = calm + 1 if cpu < cpu_thresh else 0
            elapsed = time.time() - t0
            if elapsed >= min_wait and calm >= 2:
                dprint(f"  ✅ 草稿预热完成（{elapsed:.0f}s，剪映 CPU {cpu:.0f}%）")
                return True
        dprint(f"  ⚠️ 预热等待 {max_wait:.0f}s 仍未空闲（剪映 CPU {cpu:.0f}%），继续执行")
        return False
    except Exception as e:
        time.sleep(15.0)   # 兜底：至少冷却 15s
        dprint(f"  ⚠️ 预热检测不可用（{e}），已固定冷却 15s")
        return False


def _revive_vocal_task():
    """停滞时尝试重新提交分离任务：关掉开关再打开（force_retrigger）。

    剪映崩溃重启后会恢复成「开关已开 + 等待处理」的僵尸态，产物永不增长；
    toggle 一次能逼它真正重新提交。只读判据 + 一次 toggle，不改变其它逻辑。
    """
    try:
        win, page = connect_jianying()
        if page != 'edit':
            dprint(f"  ⚠️ 复活跳过：当前不在编辑页（page={page}）")
            return False
        return bool(ensure_vocal_on(win, force_retrigger=True))
    except Exception as e:
        dprint(f"  ⚠️ 复活尝试异常: {e}")
        return False


def _evidence_dir():
    """失败现场证据目录（与日志同级，便于事后回溯）。"""
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     '_console', 'logs', 'evidence')
    os.makedirs(d, exist_ok=True)
    return d


def _jianying_alive_pids():
    """剪映进程 pid 集合（进程级存活，不依赖 UIA/ctypes 窗口探测）。
    psutil 自身异常时返回 None（未知，绝不能据此判崩溃）。"""
    try:
        import psutil
        return {p.pid for p in psutil.process_iter(['name'])
                if 'jianyingpro' in (p.info.get('name') or '').lower()}
    except Exception:
        return None


def _win32_jianying_hwnd():
    """找剪映主窗口 hwnd（可见窗口中面积最大的），不碰 UIA，绝不会阻塞。

    **只用于截图取证**，返回 0 既可能是「探测异常」也可能是「真没窗口」，
    所以调用方绝不能用它判断崩溃——崩溃只看 jianying_state()。
    优先 win32gui（pywin32，C 层回调，无 ctypes `WinFunctionType` 身份问题），
    失败退回 ctypes。2026-12-16 玄风斩魔录事故：ctypes 回调偶发抛 TypeError 被
    旧代码吞成 0 → 上层当成「窗口消失」强杀正常剪映 → 重启后锚点漂移 dx=542。
    """
    pids = _jianying_alive_pids() or set()
    if not pids:
        return 0

    # ---- 主路径：win32gui ----
    try:
        import win32gui
        import win32process
        best = [0, 0]   # area, hwnd

        def _cb(h, _l):
            try:
                _, pid = win32process.GetWindowThreadProcessId(h)
                if pid in pids and win32gui.IsWindowVisible(h):
                    r = win32gui.GetWindowRect(h)   # (l, t, r, b)
                    area = max(0, r[2] - r[0]) * max(0, r[3] - r[1])
                    if area > best[0]:
                        best[0], best[1] = area, int(h)
            except Exception:
                pass
            return True

        win32gui.EnumWindows(_cb, 0)
        return best[1]
    except Exception as e:
        dprint(f"  ⚠️ win32gui 窗口探测异常，回退 ctypes: {e}")

    # ---- 兜底：ctypes EnumWindows ----
    try:
        import ctypes
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
        u.IsWindowVisible.argtypes = [ctypes.c_void_p]
        best = [0, 0]   # area, hwnd
        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        # 重置共享缓存的 EnumWindows.argtypes 为本模块 CB（详见 _is_jianying_hung_any）
        u.EnumWindows.argtypes = [CB, wt.LPARAM]
        u.EnumWindows.restype = ctypes.c_bool

        def _cb(h, _l):
            try:
                pid = wt.DWORD()
                u.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(pid))
                if pid.value in pids and u.IsWindowVisible(ctypes.c_void_p(h)):
                    r = wt.RECT()
                    if u.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(r)):
                        area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
                        if area > best[0]:
                            best[0], best[1] = area, int(h)
            except Exception:
                pass
            return True

        u.EnumWindows(CB(_cb), 0)
        return best[1]
    except Exception as e:
        dprint(f"  ⚠️ Win32 窗口探测异常（{e}）→ 返回 0（仅影响截图取证）")
        return 0


def jianying_state(confirm=2, interval=1.5):
    """剪映实例状态：'alive' | 'gone' | 'unknown'。

    唯一权威判据是全机进程表（psutil），窗口探测一概不参与判定：
      - 还有任何 JianyingPro 进程            → 'alive'
      - 连续 confirm 次确认全机无任何剪映进程 → 'gone'（真崩溃/被关）
      - psutil 自身异常                      → 'unknown'（保守，绝不据此杀进程）

    刻意不做的事（都是已验证会误杀的路径）：
      · 不用窗口枚举结果判崩溃（ctypes 抽风、最小化到托盘都会枚举为空）；
      · 不用「曾记录的主窗口 pid」判存活（剪映重启后该 pid 过期，会把正常实例
        判成已退出——2026-12-16 09:23 破庙实况：窗口仍在激活、截图正常）。
    宁可漏判（由上层停滞/超时兜底），绝不误杀正在正常处理的剪映。
    """
    votes = 0
    for attempt in range(max(confirm, 1)):
        pids = _jianying_alive_pids()
        if pids is None:
            return 'unknown'
        if pids:
            return 'alive'
        votes += 1
        if votes >= confirm:
            return 'gone'
        if attempt < confirm - 1:
            time.sleep(interval)
    return 'gone' if votes >= confirm else 'unknown'


def save_evidence(tag, win=None):
    """把当前剪映窗口整屏 + 标题栏 band 存盘，供失败后回溯。

    全程纯 Win32（EnumWindows + GetWindowRect + 屏幕拷贝），不使用 UIA ——
    失败时刻剪映往往已经卡死，UIA 调用会把取证本身也卡死（2026-12-15 事故）。
    只读操作，绝不抛异常、绝不改变判定结果。
    """
    try:
        import ctypes
        import ctypes.wintypes as wt
        hwnd = _win32_jianying_hwnd()
        band_mode = False
        if hwnd:
            r = wt.RECT()
            ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r))
            WL, WT = r.left, r.top
            WW, WH = r.right - r.left, r.bottom - r.top
            band_mode = True
        else:
            # 取不到窗口句柄（探测抽风或窗口最小化）：退化全屏截取，
            # 保证失败现场总有证据可查（2026-12-16 事故中截图被跳过，无法回溯）。
            SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
            SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
            u = ctypes.windll.user32
            WL = u.GetSystemMetrics(SM_XVIRTUALSCREEN)
            WT = u.GetSystemMetrics(SM_YVIRTUALSCREEN)
            WW = u.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            WH = u.GetSystemMetrics(SM_CYVIRTUALSCREEN)
            dprint(f"  ⚠️ 未取到剪映窗口句柄（{_jianying_window_diag()}），"
                   f"退化全屏截取({tag}) {WW}x{WH}")
        if WW <= 0 or WH <= 0:
            dprint(f"  ⚠️ 现场截图跳过({tag})：矩形无效 {WW}x{WH}")
            return None
        img = np.array(capture_region(WL, WT, WW, WH))
        base = os.path.join(_evidence_dir(),
                            time.strftime('%Y%m%d-%H%M%S') + '_' + tag)
        Image.fromarray(img.astype('uint8')).save(base + '.png')
        if band_mode:
            Image.fromarray(img[25:115, WW // 3:, :3].astype('uint8')).save(base + '_band.png')
            dprint(f"  📸 现场截图已存: {base}.png（band 另存 {base}_band.png）")
        else:
            dprint(f"  📸 现场截图已存(全屏): {base}.png")
        return base + '.png'
    except Exception as e:
        dprint(f"  ⚠️ 现场截图未生成({tag}): {e}")
        return None


# ================= UIA 定位 =================

def _iter_tree(ctrl, max_depth=25, _d=0):
    """生成器：遍历 UIA 子树"""
    if _d > max_depth:
        return
    yield ctrl
    try:
        for c in ctrl.GetChildren():
            yield from _iter_tree(c, max_depth, _d + 1)
    except Exception:
        pass


def _rect(ctrl):
    try:
        r = ctrl.BoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return None


def find_panel_scrollbar(win):
    """找右侧面板滚动条（音频Tab锚点）。返回 rect 或 None。"""
    wr = get_window_rect(win)
    if not wr:
        return None
    for ctrl in _iter_tree(win, max_depth=12):
        cls = ''
        try:
            cls = ctrl.ClassName or ''
        except Exception:
            pass
        if 'ScrollBar' in cls:
            r = _rect(ctrl)
            # 面板滚动条：贴近窗口右缘、从面板顶部开始
            if r and r[2] >= wr[2] - 30 and r[1] < wr[1] + 120:
                return r
    return None


def click_audio_tab(win, dx=0):
    """
    点顶部"音频"Tab。定位链：OCR"音频"文字 → 滚动条锚定 → 右缘反推。
    dx 为重试时的横移补偿。
    """
    wr = get_window_rect(win)
    ww = wr[2] - wr[0] if wr else 0
    if not wr or ww < 800:
        dprint(f"  ⚠️ 窗口矩形异常 {wr}，重连")
        win, _ = connect_jianying()
        win = ensure_fullscreen(win)
        time.sleep(0.5)
        wr = get_window_rect(win)

    # 1) JSON 坐标优先（准入已校准 → 0ms，跳过 OCR）
    try:
        import ui_calibration
        calib = ui_calibration.load_calibration()
        if calib and ui_calibration.check_env_match(calib):
            at = calib.get('audio_tab') or {}
            if at.get('coord'):
                x, y = int(at['coord'][0]), int(at['coord'][1])
                dprint(f"  音频Tab（JSON coord）: ({x}, {y})")
                op_mark('点击', f'音频Tab({x + dx},{y})')
                pyautogui.click(x + dx, y)
                time.sleep(0.6)
                return
    except Exception:
        pass

    # 2) OCR 兜底（只扫顶部右侧带，排除 Q1 媒体面板同名「音频」）
    #    x 左界 = 右面板内容左缘 −20（4K=2999 / 1920=1374），替代 WW//2：
    #    4K 下 WW//2=1920，那条 1920×180 极端长宽比的裁切实测偶发漏检。
    try:
        from ocr_locate import find_text_in_window
        from ui_calibration import get_param
        region = get_param('audio_tab', 'ocr_region', None)
        if not region:
            from ui_core import panel_edges
            pe = panel_edges(win)
            for w in pe.get('warn') or []:
                dprint(f"  [WARN] 面板边缘: {w}")
            rl = pe.get('right_left')
            h = int(round(120 * _ui_scale(win)))
            if rl is not None:
                vx0 = max(0, int(rl) - wr[0] - 20)
                region = (vx0, 0, ww, h)
                dprint(f"  音频Tab OCR region（右面板内容左缘锚定）: {region} "
                       f"src={pe.get('src', {}).get('right_left')}")
            else:
                region = (ww // 2, 0, ww, h)
                dprint("  [WARN] 右面板内容左缘不可测 → 音频Tab OCR region 退 WW//2")
        pos = find_text_in_window(win, '音频', region=region)
        if pos:
            dprint(f"  音频Tab（OCR）: {pos}")
            op_mark('点击', f'音频Tab({pos[0] + dx},{pos[1]})')
            pyautogui.click(pos[0] + dx, pos[1])
            time.sleep(0.8)
            return
        dprint("  OCR 未找到'音频'Tab，退兜底链")
    except Exception as e:
        dprint(f"  OCR 定位异常（退兜底链）: {str(e)[:60]}")

    # 3) JSON fallback 相对窗口右缘
    try:
        import ui_calibration
        calib = ui_calibration.load_calibration()
        if calib and ui_calibration.check_env_match(calib):
            fb = (calib.get('audio_tab') or {}).get('fallback')
            if fb:
                x, y = wr[2] + int(fb['dx']), wr[1] + int(fb['dy'])
                dprint(f"  音频Tab（JSON fallback）: ({x}, {y})")
                op_mark('点击', f'音频Tab fallback({x + dx},{y})')
                pyautogui.click(x + dx, y)
                time.sleep(0.6)
                return
    except Exception:
        pass

    # 2) 滚动条 UIA 锚定（面板右贴边、固定宽度）
    #    偏移为逻辑量（100% DPI 口径）→ 实际 = 基准 + 偏移×dpi_scale（1920 下等价旧值）
    _s = _ui_scale(win)
    y = wr[1] + int(round(55 * _s))
    sb = find_panel_scrollbar(win)
    if sb:
        x = sb[0] - int(round(433 * _s))
        dprint(f"  音频Tab（滚动条锚定）: ({x}, {y})")
    else:
        # 3) 右缘反推（右面板固定宽度，不能用窗口宽比例）
        x = wr[2] - int(round(452 * _s))
        dprint(f"  音频Tab（右缘反推）: ({x}, {y})")
    op_mark('点击', f'音频Tab 滚动条锚定({x + dx},{y})')
    pyautogui.click(x + dx, y)
    time.sleep(1.0)


_AUDIO_PANEL_KEYWORDS = ('人声分离', '响度统一', '人声美化', '音频降噪', '声道配置', '变声')

# 「人声分离」行定位缓存（2026-12-17 性能改造）
# 实测一次 _vocal_row_box（右半屏 OCR）≈10s，而 ensure_vocal_on 里「点击前重扫」
# 会连做 2 次 → 开开关前白烧 ~20s（日志 10:04:10→10:04:30 就是从这来的）。
# 面板刚打开/刚滚动完时手上已经有刚测出来的框，短 TTL 内直接复用；
# 超过 TTL 或点击未生效时仍走原来的两次 OCR 重扫（防坐标过期的兜底不变）。
_ROW_BOX_CACHE = {'box': None, 'ts': 0.0}


def _remember_row_box(box):
    """记下刚测到的「人声分离」行框（绝对坐标），供短 TTL 复用。"""
    if box:
        _ROW_BOX_CACHE['box'] = tuple(int(v) for v in box)
        _ROW_BOX_CACHE['ts'] = time.time()


def _row_box_reuse(ttl=3.0):
    """取 TTL 内的行框；没有/过期/ttl<=0（显式禁用复用）返回 None。"""
    b = _ROW_BOX_CACHE.get('box')
    if not b or ttl <= 0:
        return None
    age = time.time() - float(_ROW_BOX_CACHE.get('ts') or 0)
    return b if age <= ttl else None


def _ocr_audio_panel(win):
    """一次 OCR 同时完成两件事：① 校验右侧是「音频」面板（特征词）② 取「人声分离」标签框。

    原先 panel_is_audio 与 ensure_vocal_on 各扫一次右半屏（合计 ~7s），
    其实两次扫的是同一帧同一区域——合并后 ~2s，且标签框直接复用，
    省掉 ensure_vocal_on 里那次独立 OCR。

    返回 (is_audio: bool, vocal_box or None)；vocal_box 为 (l, t, r, b)。
    """
    try:
        from ocr_locate import _ocr_window
        r = get_window_rect(win)
        if not r:
            return False, None
        WL, WT, WW, WH = r
        hits, vbox = [], None
        for text, _c, _s, b in _ocr_window(win, region=(WW // 2, 0, WW, WH)):
            if any(k in text for k in _AUDIO_PANEL_KEYWORDS):
                hits.append(text)
            if vbox is None and '人声分离' in text and b:
                vbox = b
        if hits:
            dprint(f"  [面板校验] 音频面板特征词: {hits[:4]}")
        _remember_row_box(vbox)   # 本次 OCR 已拿到行框 → 后续短 TTL 内复用
        return bool(hits), vbox
    except Exception as e:
        dprint(f"  [面板校验] 异常: {str(e)[:60]}")
        return False, None


def panel_is_audio(win) -> bool:
    """OCR 校验当前右侧面板是「音频」面板（外部调用窄封装，内部走合并扫描）。"""
    return _ocr_audio_panel(win)[0]


def find_vocal_anchor(win):
    """
    定位人声分离开关锚点 = (面板左缘 x, 声道配置下拉 top)。
    面板左缘 = 所有 VEComboBox 的最小 left（视频翻译下拉有缩进，左缘列是人声分离/声道配置）；
    声道配置的"无"下拉两种状态下都在 UIA 树且 top 稳定，取左缘列最下一个。
    返回 (left_x, anchor_top) 或 None。
    """
    combos = []
    for ctrl in _iter_tree(win):
        try:
            if 'VEComboBox' in (ctrl.ClassName or ''):
                r = _rect(ctrl)
                if r:
                    combos.append(r)
        except Exception:
            continue
    if not combos:
        return None
    left_x = min(c[0] for c in combos)
    col = sorted([c for c in combos if abs(c[0] - left_x) < 15], key=lambda r: r[1])
    if not col:
        return None
    return left_x, col[-1][1]


# ================= 像素状态判定 =================

def _count_blue(img, x0, y0, x1, y1):
    """统计区域内蓝色对勾像素数（蓝 = G>130 且 B>130 且 R<100），返回 (数量, 质心)"""
    h, w = img.shape[0], img.shape[1]
    x0, x1 = max(0, x0), min(w, x1)
    y0, y1 = max(0, y0), min(h, y1)
    if x1 <= x0 or y1 <= y0:
        return 0, None
    reg = img[y0:y1, x0:x1, :].astype(int)
    mask = (reg[:, :, 1] > 130) & (reg[:, :, 2] > 130) & (reg[:, :, 0] < 100)
    ys, xs = np.where(mask)
    if len(ys) == 0:
        return 0, None
    return len(ys), (x0 + int(xs.mean()), y0 + int(ys.mean()))


# ================= 面板滚动 =================

def _wheel_panel(x, y, notches):
    """在右侧属性面板上发滚轮（正=上滚，负=下滚，单位=1 个滚轮档）。

    为什么不用 pyautogui.scroll：2026-11-15 探针实测，同一坐标下 pyautogui.scroll
    对剪映 Qt 属性面板零位移，ctypes mouse_event(WHEEL) 立即生效；并且
    WM_MOUSEWHEEL 走焦点窗口，必须先 SetCursorPos 把鼠标指针移进面板再发。
    """
    import ctypes
    u = ctypes.windll.user32
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.12)
    n = int(notches)
    if not n:
        return
    delta = 120 if n > 0 else -120
    for _ in range(min(abs(n), 30)):
        u.mouse_event(0x0800, 0, 0, delta, 0)   # MOUSEEVENTF_WHEEL
        time.sleep(0.04)


def _scroll_panel_to_bottom(win):
    """滚动音频面板到与准入**完全一致**的终态：先回顶部 2 轮 → 再下滚 1 轮×3。

    准入 scroll_until_vocal_visible 的 37 份历史日志（1920 + 4K）全部在第 1 轮
    下滚即命中「人声分离」——它在面板上部第 3-4 行，不需要盲滚 12 轮到底。
    旧实现盲滚 12×3=36 个 scroll，把整列多压下去 ~39px，导致 calibration 里
    vocal_switch.switch_click_coord 与真实位置长期对不上（只能 OCR 优先）。
    统一终态后 scroll 事件 36 → 5，JSON 坐标偏差 ~39px → ≤2px，可作首选。
    """
    from ui_calibration import get_param
    wr = get_window_rect(win)
    mx = int((wr[0] + wr[2]) * float(get_param('vocal_switch', 'scroll_mx_ratio')))
    # y 锚点必须落在右侧面板可视区内：面板底边≈时间线上沿（本布局 ≈0.49×H），
    # 用 0.30×H 保证在面板内（旧值 0.48×H 会压到分界线/时间线，滚轮打空）。
    my = int(wr[1] + wr[3] * float(get_param('vocal_switch', 'scroll_my_ratio_search')))
    rounds_top = int(get_param('vocal_switch', 'scroll_rounds_top'))
    rounds_each = int(get_param('vocal_switch', 'scroll_rounds_each'))
    up_notches = int(get_param('vocal_switch', 'scroll_notches_top'))
    down_notches = int(get_param('vocal_switch', 'scroll_notches_each'))
    sleep_t = float(get_param('vocal_switch', 'scroll_sleep_after'))
    op_mark('滚轮', f'音频面板回顶部×{rounds_top}+下滚×{rounds_each}({mx},{my})')
    for _ in range(rounds_top):
        _wheel_panel(mx, my, up_notches)
        time.sleep(sleep_t)
    for _ in range(rounds_each):
        _wheel_panel(mx, my, -down_notches)
        time.sleep(sleep_t)


def scroll_until_vocal_visible(win, max_rounds=10):
    """
    滚动音频面板直到右半 OCR 看到「人声分离」。
    先滚回顶部再逐轮向下（否则从底部往下滚永远找不回已滚过的选项）。
    返回 (win, found: bool)
    """
    from ui_calibration import get_param
    from ocr_locate import find_text_in_window
    r = get_window_rect(win)
    if not r:
        return win, False
    WL, WT, WW, WH = r
    mx_ratio = float(get_param('vocal_switch', 'scroll_mx_ratio'))
    my_ratio = float(get_param('vocal_switch', 'scroll_my_ratio_search'))
    mx, my = int(WL + WW * mx_ratio), int(WT + WH * my_ratio)

    # ① 滚回顶部
    top_rounds = int(get_param('vocal_switch', 'scroll_rounds_top'))
    up_notches = int(get_param('vocal_switch', 'scroll_notches_top'))
    sleep_t = float(get_param('vocal_switch', 'scroll_sleep_after'))
    op_mark('滚轮', f'音频面板滚回顶部({mx},{my}) ×{top_rounds}')
    for _ in range(top_rounds):
        _wheel_panel(mx, my, up_notches)
        time.sleep(sleep_t)

    # ② 逐轮向下滚 + OCR 检查
    each_rounds = int(get_param('vocal_switch', 'scroll_rounds_each'))
    down_notches = int(get_param('vocal_switch', 'scroll_notches_each'))
    for i in range(max_rounds):
        op_mark('滚轮', f'音频面板第{i + 1}轮下滚({mx},{my}) ×{each_rounds}')
        for _ in range(each_rounds):
            _wheel_panel(mx, my, -down_notches)
            time.sleep(sleep_t)
        pos = find_text_in_window(win, '人声分离', region=(WW // 2, 0, WW, WH))
        if pos:
            dprint(f"  ✅ 面板已滚到「人声分离」{pos}（第 {i + 1} 轮滚动）")
            return win, True
    dprint(f"  ⚠️ 滚动 {max_rounds} 轮仍未看到「人声分离」")
    return win, False


# ================= 开关操作 =================

VOCAL_CONFIRMED_AT = None   # 开关确认成功时刻；wait_vocal_done 用它起算真实分离耗时


def _vocal_row_box(win, WW=None, WH=None):
    """OCR 定位「人声分离」标签框（绝对屏幕坐标），失败返回 None。

    find_text_box 返回 (left, top, right, bottom) 绝对坐标；region 是窗口相对坐标。
    """
    try:
        from ocr_locate import find_text_box
        if WW is None or WH is None:
            r = get_window_rect(win)
            if not r:
                return None
            WW, WH = r[2], r[3]
        return find_text_box(win, '人声分离', region=(WW // 2, 0, WW, WH))
    except Exception:
        return None


def _vocal_checkbox_blue(img, WL, WT, WW, WH, box, s):
    """在「人声分离」行内测蓝勾（开态）。

    搜索窗 = 标签左缘往左 45 逻辑px ~ 标签左缘往右 6 逻辑px，行中心上下 22 逻辑px。
    返回 (蓝像素数, 质心绝对坐标) —— 质心就是复选框实测中心（上一轮实测 (1860,554)）。
    """
    box_left = int(box[0])
    row_cy = (int(box[1]) + int(box[3])) // 2
    x0 = max(0, box_left - WL - int(round(45 * s)))
    x1 = min(int(WW), box_left - WL + int(round(6 * s)))
    y0 = max(0, row_cy - WT - int(round(22 * s)))
    y1 = min(int(WH), row_cy - WT + int(round(22 * s)))
    n, c = _count_blue(img, x0, y0, x1, y1)
    if n and c:
        return n, (int(WL) + c[0], int(WT) + c[1])
    return 0, None


def _vocal_row_shows_processing(win, box):
    """该行右侧是否出现「处理中」或百分比；命中返回关键词，否则 None。"""
    try:
        from ocr_locate import find_text_box
        WL, WT, WW, WH = get_window_rect(win)
        s = _ui_scale(win)
        x0 = max(0, int(box[0]) - WL + int(round(24 * s)))
        y0 = max(0, int(box[1]) - WT - int(round(8 * s)))
        y1 = min(WH, int(box[3]) - WT + int(round(8 * s)))
        if x0 >= WW or y1 <= y0:
            return None
        for kw in ('处理中', '%'):
            if find_text_box(win, kw, region=(x0, y0, WW, y1)):
                return kw
    except Exception:
        return None
    return None


def _jianying_cpu_active(sample_s=None):
    """剪映是否真在干活（CPU 采样）。用于区分「忙」与「假死」。

    UIA 无响应有两种：① 剪映在跑重活（大草稿全量音频扫描），主线程忙不过来；
    ② 真假死。判据差异在 CPU：忙 → 有明显占用；假死 → 长时间静默。
    无法采样时一律返回 True（保守当「忙」，绝不据此杀进程）。
    """
    try:
        import psutil
        if sample_s is None:
            sample_s = _HANG_CPU_SAMPLE_S
        procs = []
        for p in (_jianying_alive_pids() or ()):
            try:
                procs.append(psutil.Process(p))
            except Exception:
                continue
        if not procs:
            return True
        for p in procs:
            p.cpu_percent(None)      # 初始化采样基线
        time.sleep(sample_s)
        return any(p.cpu_percent(None) > 0.0 for p in procs)
    except Exception:
        return True


def _vocal_final_recheck(win, box, s, blue_on):
    """终局复核：判「未开启」之前再读一次开关真相，返回 (ok, 原因)。

    2026-12-16 破庙实况：点开关后剪映忙到 UIA 无响应约 40s，确认窗口耗尽被判
    「未见蓝勾」，但 UIA 恢复后一切正常——开关很可能已经开上了。这里做最后取证，
    避免把「剪映忙」误判成「没点上」而整轮失败。
    """
    try:
        rect = _safe_ui_call(lambda: get_window_rect(win), timeout=_UIA_RECT_TIMEOUT, default=None)
        if not rect:
            return False, ''
        WL, WT, WW, WH = rect
        img = _safe_ui_call(lambda: np.array(capture_region(WL, WT, WW, WH)),
                            default=None)
        if img is not None:
            nb, cb = _vocal_checkbox_blue(img, WL, WT, WW, WH, box, s)
            if nb >= blue_on and cb:
                return True, f'蓝勾 {nb}px @{cb}'
        st = _safe_ui_call(lambda: player_status_text(win), default='unknown')
        if st == 'processing':
            return True, '播放器「处理中」'
        kw = _safe_ui_call(lambda: _vocal_row_shows_processing(win, box), default=None)
        if kw:
            return True, f'该行出现「{kw}」'
    except Exception as e:
        dprint(f"  ⚠️ 终局复核异常（{e}）→ 维持原判定")
    return False, ''


def ensure_vocal_on(win, max_retries=1, vocal_box=None, force_retrigger=False,
                    duration_s=None) -> bool:
    """
    确保人声分离开关为开启状态（**单次点击 + 轮询确认**，不重复点）。

    定位（用户口径）：不再用「OCR 文字框 − 4.5px」。
      开态：在标签左侧搜蓝像素簇，取包围盒质心 = 复选框实测中心（上一轮 (1860,554)）；
      关态（灰勾）：用实测几何中心 = 标签左缘 + checkbox_offset(−8 逻辑px)×dpi。
    点击前**必须重扫该行 y**（两次取样，位移 >10 逻辑px 以新值为准），且不使用任何
    历史 JSON 坐标——上一轮 attempt1/2 的 57px 过期坐标由此杜绝。

    点击策略：只点一下。点击前已是蓝勾 → 不点，直接判已开（缓存命中同路径，
    避免把已开的开关点回去；多选下"对勾只反映首段"的风险由后续分离对账兜底）。

    确认：点击后轮询最多 confirm_poll_timeout（默认 20s），命中「蓝勾出现」
    「该行处理中/百分比」「播放器处理中」任一即成功。缓存命中的典型形态是
    "蓝勾出现但无百分比、audioAlg 不新增"——按已开处理，结果正确性交给 extract
    的分离对账三条拦截。

    保留 max_retries 形参兼容调用方，内部固定单次点击。
    """
    global VOCAL_CONFIRMED_AT

    from ui_calibration import get_param, update_param, get_tuning
    BLUE_ON = int(get_param('vocal_switch', 'blue_on_min'))
    # 确认窗口：配置值只作下限，按草稿时长自适应（封顶 240s）。
    # 2026-12-16 破庙（268 集 / 13913s）实况：点开关后剪映做全量音频扫描，
    # UIA 连续两次各阻塞 10s，墙钟 20s 配额被超时吃光 → 一次成功探测都没有
    # 就判「未见蓝勾」。大草稿必须给更长窗口；无响应的轮次另不计入（见下方计时）。
    _cfg_confirm = float(get_tuning('confirm_poll_timeout', 20))
    try:
        _dur = float(duration_s or 0)
    except (TypeError, ValueError):
        _dur = 0.0
    CONFIRM_TIMEOUT = max(_cfg_confirm, min(240.0, _dur * 0.05))
    # 始终连不上 UIA 时的总上限（仅在进程仍存活时才会走到）：窗口×3
    UNRESPONSIVE_GRACE = CONFIRM_TIMEOUT * _CONFIRM_GRACE_RATIO
    t_start = time.time()
    clicks = 0

    _rect = get_window_rect(win)
    if not _rect:
        dprint("  ❌ 取窗口矩形失败（窗口已失效）→ enable 失败")
        return False
    WL, WT, WW, WH = _rect
    s = _ui_scale(win)

    box = vocal_box or _vocal_row_box(win, WW, WH)
    if not box:
        dprint("  ⚠️ 未定位到「人声分离」行，滚动后重试")
        win, _ = scroll_until_vocal_visible(win, max_rounds=4)
        box = _vocal_row_box(win)
    if not box:
        dprint("  ❌ 仍定位不到「人声分离」行 → enable 失败")
        return False

    def _fresh_box():
        """点击前重扫：两次 OCR 取行 y，位移 >10 逻辑px 用新值并记录修正。

        2026-12-17：短 TTL 内复用刚测到的行框（_ROW_BOX_CACHE），不再白做两次
        OCR（单次 ≈10s）。过期/没有缓存 → 仍按原口径两次 OCR 重扫。
        """
        nonlocal box
        reuse_s = float(get_param('vocal_switch', 'row_box_reuse_s', 3.0))
        cached = _row_box_reuse(reuse_s)
        if cached:
            dprint(f"  📌 复用 {time.time() - _ROW_BOX_CACHE['ts']:.1f}s 前的行定位 "
                   f"{list(cached)}（跳过重复 OCR）")
            box = cached
            return box
        b1 = _vocal_row_box(win) or box
        y1 = (int(b1[1]) + int(b1[3])) // 2
        time.sleep(0.4)
        b2 = _vocal_row_box(win) or b1
        y2 = (int(b2[1]) + int(b2[3])) // 2
        if abs(y2 - y1) > int(round(10 * s)):
            dprint(f"  📍 点击前行 y 重扫修正：{y1} → {y2}（旧坐标作废）")
        box = b2
        _remember_row_box(b2)
        return b2

    box = _fresh_box()
    img = np.array(capture_region(WL, WT, WW, WH))
    n0, c0 = _vocal_checkbox_blue(img, WL, WT, WW, WH, box, s)
    if n0 >= BLUE_ON and c0:
        if force_retrigger:
            # 重试路径：剪映崩溃重启后会把开关恢复成"已开启 + 等待处理"，但分离任务
            # 并没有重新提交（僵尸态，产物永不增长）。必须先关掉再打开才能逼它重新提交。
            # 2026-12-15 破庙事故：重试时 3/536 产物停 300s 不动，就是这个原因。
            #
            # 2026-12-17 用户要求（第二次破庙事故后）：只要预览区/标题栏 OCR 到
            # 「人声分离等待处理 / 处理中」，就直接认为已开启、跳过"先关一次"，
            # 进入产物等待。理由：僵尸态下开关经常点不灭（连续 3 次蓝勾不减），
            # 旧逻辑据此直接失败，但此时任务其实已经在跑（产物在涨），属于误杀。
            if player_status_text(win) == 'processing':
                dprint("  ℹ️ 重试路径：开关已开且预览区显示「人声分离等待处理/处理中」"
                       "→ 判定任务已在跑，跳过关闭重置，直接进入产物等待")
                return True
            dprint(f"  🔁 重试路径：开关已是开启（蓝勾 {n0}px @{c0}），先关闭强制重置…")
            # 2026-12-17 破庙事故：只点一次就检查，关闭未生效时 return True 假装成功，
            # 结果分离任务根本没重提交（534/536 停 300s 才被停滞看门狗判死，白等 5 分钟）。
            # 改为最多 3 次点击，每次重扫蓝勾坐标；3 次都关不掉就交上层重启剪映自愈。
            closed = False
            for attempt in range(1, 4):
                img_off = np.array(capture_region(WL, WT, WW, WH))
                n_off, c_off = _vocal_checkbox_blue(img_off, WL, WT, WW, WH, box, s)
                if n_off < BLUE_ON:
                    dprint(f"  ✅ 已关闭（第 {attempt} 次检查），下方重新开启以强制提交分离任务")
                    closed = True
                    break
                tx, ty = (int(c_off[0]), int(c_off[1])) if c_off else (int(c0[0]), int(c0[1]))
                dprint(f"  🔁 关闭未生效（第 {attempt}/3 次，蓝勾 {n_off}px @({tx},{ty})），重新点击…")
                op_mark('点击', '人声分离开关[关闭重置]')
                pyautogui.click(tx, ty)
                time.sleep(1.5)
            if not closed:
                # 关不掉不等于没在跑：面板按钮点不灭但任务在推进的情况实测存在
                # （2026-12-17 破庙：3 次点击蓝勾 257→223→257，任务其实已提交）。
                if player_status_text(win) == 'processing':
                    dprint("  ℹ️ 开关点不灭，但预览区显示「人声分离等待处理/处理中」"
                           "→ 视为任务已在跑，进入产物等待（不再判失败）")
                    return True
                dprint("  ❌ 连续 3 次点击均未关闭开关 → 无法强制重提交，"
                       "交由上层重启剪映自愈（不再假装成功）")
                return False
        else:
            dprint(f"  ✅ 点击前已是开启状态（蓝勾 {n0}px @{c0}，点击 0 次）")
            if VOCAL_CONFIRMED_AT is None:
                VOCAL_CONFIRMED_AT = time.time()
            update_param('vocal_switch', 'switch_click_coord', [int(c0[0]), int(c0[1])])
            return True

    # 单次点击：关态没有蓝簇，用实测几何偏移（标签左缘 −8 逻辑px ≈ 复选框中心）
    dx = int(round(float(get_param('vocal_switch', 'checkbox_offset', [-8, 0])[0]) * s))
    tx = int(box[0]) + dx
    ty = (int(box[1]) + int(box[3])) // 2
    dprint(f"  点击开关 ({tx}, {ty}) [复选框中心/关态几何]（单次点击，不重试）")
    op_mark('点击', f'人声分离开关({tx},{ty})[单次]')
    pyautogui.click(tx, ty)
    clicks = 1
    try:
        time.sleep(0.15)
        shot = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_vocal_click_single.png')
        Image.fromarray(np.array(capture_region(WL, WT, WW, WH)).astype('uint8')).save(shot)
        dprint(f"  📸 点击后截图: {shot}")
    except Exception as e:
        dprint(f"  ⚠️ 点击后截图失败: {e}")

    # 轮询确认：蓝勾 / 该行处理中或百分比 / 播放器处理中，任一命中即成功。
    # 计时口径（2026-12-16 修正）：只有「成功探测到界面」的轮次才推进 effective；
    # UIA 无响应的轮次不推进——剪映在忙不是「没开启」，不能拿墙钟当失败依据。
    t0 = time.time()
    effective = 0.0          # 有效确认时长（仅成功探测的轮次累加）
    probed = False           # 是否至少成功探测过一次
    unresponsive_since = None
    last_ocr = 0.0
    while True:
        time.sleep(3.0)
        it0 = time.time()
        # 先用纯 Win32 探测窗口是否还在：剪映界面层崩掉后 UIA 调用会长时间阻塞，
        # 之前这里干等了 5 分 36 秒才发现窗口没了（2026-12-15 事故）。
        if jianying_state() == 'gone':
            dprint(f"  ❌ 剪映窗口已消失（进程级确认，点击后 {time.time() - t0:.1f}s）→ 中止确认")
            break
        got = _safe_ui_call(lambda: connect_jianying(), timeout=_UIA_CONNECT_TIMEOUT, default=None)
        if not got:
            now = time.time()
            if unresponsive_since is None:
                unresponsive_since = now
            busy_s = now - unresponsive_since
            dprint(f"  ⚠️ 连接剪映超时（UIA 无响应 {busy_s:.0f}s）→ 不计入确认窗口，继续等")
            # 忙 / 假死 区分（2026-12-16 修正）：CPU 占用不能证明活着——死锁时照样打满
            # 102%。改看「播放器进度区域是否还在刷新」：连续 N 次(3s)完全一致 → 真假死。
            if busy_s >= _FREEZE_PROBE_AFTER_S and _progress_frozen():
                # 2026-12-17 实测（破庙 268 集）：冻结 302s 期间 audioAlg 产物只多 1 个
                # （15:09:55 之后再无增长），CPU 却持续活跃 → 属于真挂死（UI 主线程阻塞），
                # 不是"建分离任务慢"。所以这里不做 CPU 宽限，维持"冻结即判死"的快速检测；
                # 之前试过的 300s 宽限只是把失败推迟 5 分钟，没有救活。
                save_evidence('vocal_frozen_progress')
                raise JianyingHungError(
                    f'剪映界面停止刷新 {busy_s:.0f}s，播放器进度连续 '
                    f'{_FREEZE_SAMPLES} 次无变化（疑似假死）')
            if not probed and now - t0 >= UNRESPONSIVE_GRACE:
                dprint(f"  ❌ 连续 {now - t0:.0f}s 无法连接剪映（进程存活，"
                       f"上限 {UNRESPONSIVE_GRACE:.0f}s）→ uia_unresponsive")
                save_evidence('vocal_uia_unresponsive')
                return False
            continue
        unresponsive_since = None
        probed = True
        win, _page = got
        _check_hung_and_raise(win)   # 假死则立即抛出，走重开草稿自愈
        rect = _safe_ui_call(lambda: get_window_rect(win), timeout=_UIA_RECT_TIMEOUT, default=None)
        if not rect:
            dprint("  ⚠️ 取窗口矩形超时（UIA 无响应），本轮跳过")
            continue
        effective += time.time() - it0   # 本轮成功探测 → 计入有效确认时长
        WL, WT, WW, WH = rect
        img = _safe_ui_call(lambda: np.array(capture_region(WL, WT, WW, WH)),
                            default=None)
        if img is None:
            continue   # 截图超时/异常（疑似假死），跳过本轮不阻塞主线程
        nb, cb = _vocal_checkbox_blue(img, WL, WT, WW, WH, box, s)
        if nb >= BLUE_ON and cb:
            dprint(f"  ✅ 已确认开启：蓝勾 {nb}px @{cb}"
                   f"（{time.time() - t0:.1f}s，点击 {clicks} 次）")
            if VOCAL_CONFIRMED_AT is None:
                VOCAL_CONFIRMED_AT = time.time()
            update_param('vocal_switch', 'switch_click_coord', [int(tx), int(ty)])
            return True
        st = _safe_ui_call(lambda: player_status_text(win), default='unknown')
        if st == 'processing':
            dprint(f"  ✅ 已确认开启：播放器「处理中」"
                   f"（{time.time() - t0:.1f}s，点击 {clicks} 次）")
            if VOCAL_CONFIRMED_AT is None:
                VOCAL_CONFIRMED_AT = time.time()
            update_param('vocal_switch', 'switch_click_coord', [int(tx), int(ty)])
            return True
        if time.time() - last_ocr >= 6.0:
            last_ocr = time.time()
            fresh = _safe_ui_call(lambda: _vocal_row_box(win), default=None)
            if fresh:
                oy = (int(box[1]) + int(box[3])) // 2
                ny = (int(fresh[1]) + int(fresh[3])) // 2
                if abs(ny - oy) > int(round(10 * s)):
                    dprint(f"  📍 确认中行 y 漂移 {oy} → {ny}，按新位置判断")
                    box = fresh
            kw = _safe_ui_call(lambda: _vocal_row_shows_processing(win, box),
                               default=None)
            if kw:
                dprint(f"  ✅ 已确认开启：该行出现「{kw}」"
                       f"（{time.time() - t0:.1f}s，点击 {clicks} 次）")
                if VOCAL_CONFIRMED_AT is None:
                    VOCAL_CONFIRMED_AT = time.time()
                update_param('vocal_switch', 'switch_click_coord', [int(tx), int(ty)])
                return True
        # 有效确认时长用尽 → 先做终局复核（UIA 恢复后常能读到「其实已开启」）
        if effective >= CONFIRM_TIMEOUT:
            ok2, why = _vocal_final_recheck(win, box, s, BLUE_ON)
            if ok2:
                dprint(f"  ✅ 终局复核确认已开启：{why}"
                       f"（{time.time() - t0:.1f}s，点击 {clicks} 次）")
                if VOCAL_CONFIRMED_AT is None:
                    VOCAL_CONFIRMED_AT = time.time()
                update_param('vocal_switch', 'switch_click_coord', [int(tx), int(ty)])
                return True
            break
    dprint(f"  ❌ 单次点击后有效确认 {int(CONFIRM_TIMEOUT)}s 内未见蓝勾/处理中/百分比"
           f"（含终局复核）→ enable 失败"
           f"（点击 {clicks} 次，总耗时 {time.time() - t_start:.1f}s）")
    save_evidence('vocal_enable_fail', win)
    return False


def find_vocal_switch(win):
    """
    定位人声分离开关对勾坐标（窗口右半部分 OCR 语义锚定，分辨率无关）。
    对勾 = 「人声分离」文字框左侧偏移（JSON vocal_switch.checkbox_offset，默认 [-25, 0]）。
    纯定位不点击——准入测试 locate 阶段专用（找到即停，等肉眼确认）。
    返回 (x, y) 绝对屏幕坐标；找不到返回 None。
    注意：人声分离文字可能在 Q2（y≈400，未滚到底）或 Q4（滚到底后下移），
    所以只用 x >= WW//2（窗口右半）约束，不限制 y。
    """
    try:
        from ocr_locate import find_text_box
        from ui_calibration import get_param
        r = get_window_rect(win)
        if not r:
            return None
        WL, WT, WW, WH = r
        # 始终实时 OCR（准入校准专用路径）：面板滚动/展开会使历史坐标漂移，不可作首选
        box = find_text_box(win, '人声分离', region=(WW // 2, 0, WW, WH))
        if not box:
            return None
        s = _ui_scale(win)
        dx, dy = get_param('vocal_switch', 'checkbox_offset', [-8, 0])
        vx = int(box[0] + int(round(dx * s)))
        vy = (box[1] + box[3]) // 2 + int(round(dy * s))
        dprint(f"  [ocr] 右半 '人声分离' box={box} → 对勾 ({vx}, {vy})")
        return (vx, vy)
    except Exception as e:
        dprint(f"  find_vocal_switch 异常: {str(e)[:60]}")
        return None


# ===== 人声模式下拉锚点（1920 物理基准；使用时 ×s，s=1 与旧值逐像素相同）=====
_VOCAL_LIST_Y = (250, 700)      # 下拉区 OCR 的窗口相对 y 范围（4K@150% → 375..1050）
_VOCAL_ARROW_DX = -148          # 箭头 x = 窗口右缘 + dx×s
_VOCAL_ARROW_DY = -4            # 箭头 y = 当前值文字 y + dy×s


def _vocal_s(win) -> float:
    try:
        return float(_ui_scale(win)) or 1.0
    except Exception:
        return 1.0


def _vocal_list_region(win):
    """下拉区 OCR 区域（窗口相对 x0,y0,x1,y1）。y 按 UI 缩放 ×s。"""
    from ui_calibration import get_param
    r = get_window_rect(win)
    if not r:
        return None
    _wl, _wt, wr, _wb = r
    s = _vocal_s(win)
    y_range = get_param('vocal_switch', 'list_region_y')
    return (wr // 2, int(round(y_range[0] * s)),
            wr, int(round(y_range[1] * s)))


def _uia_vocal_items(win, deadline_s=2.0):
    """一级判定：UIA 是否直接暴露「仅保留人声」「仅保留背景声」（= 列表真的展开）。
    返回 [(关键词, rect)]；QML 下拉未暴露时为 []。
    deadline_s：全树枚举限时。剪映 5.9 的 UIA 树随轨道增多可达 8-10s，
    超过预算就放弃一级判定、交给二级局部 OCR（更快且判定等价）。"""
    out = []
    t_end = time.time() + float(deadline_s)
    truncated = False
    for ctrl in _iter_tree(win):
        if time.time() > t_end:
            truncated = True
            break
        txt = ''
        try:
            txt = ctrl.Name or ''
        except Exception:
            pass
        try:
            txt += ' ' + (_resolve_prop(ctrl, PROPERTY_ID_FULLDESC) or '')
        except Exception:
            pass
        for kw in ('仅保留人声', '仅保留背景声'):
            if kw in txt:
                rr = _rect(ctrl)
                if rr:
                    out.append((kw, rr))
                break
    if truncated:
        dprint(f"  [uia] 枚举超 {deadline_s:.1f}s 提前结束（已命中 {len(out)} 项），转二级 OCR")
    return out


def read_vocal_mode_current(win):
    """OCR 读人声分离下拉框【当前值】。收起状态下拉区只渲染当前值一项。
    返回 'vocal' / 'background' / None（展开中或未识别）。"""
    from ocr_locate import find_all_texts
    REGION = _vocal_list_region(win)
    if not REGION:
        return None
    items = find_all_texts(win, region=REGION)
    has_v = any('仅保留人声' in txt for (_x, _y, txt, _s) in items)
    has_b = any('仅保留背景声' in txt for (_x, _y, txt, _s) in items)
    if has_v and has_b:        # 两项同现 = 下拉处于展开态，读不出当前值
        return None
    if has_v:
        return 'vocal'
    if has_b:
        return 'background'
    return None


def select_vocal_mode(win, mode='vocal', max_retry=3) -> bool:
    """
    人声分离下拉选择「仅保留人声」或「仅保留背景声」。

    职责：纯 UI 操作（展开下拉 → 点目标列表项 → 收起）。
    时序（用户明确）：勾选人声分离后**立即**调本函数选模式，选完再等分离完成。
    全程只有**一次**分离，不存在二次分离。

    参数：
      mode: 'vocal'     → 选「仅保留人声」
            'background' → 选「仅保留背景声」

    展开校验：「仅保留人声」和「仅保留背景声」同时出现（两个选项都渲染出来）。
    """
    assert mode in ('vocal', 'background'), f"mode 必须是 'vocal' 或 'background'，Got {mode!r}"
    TARGET = '仅保留人声' if mode == 'vocal' else '仅保留背景声'
    OTHER = '仅保留背景声' if mode == 'vocal' else '仅保留人声'

    from ocr_locate import find_all_texts
    from ui_calibration import get_param, update_param
    r = get_window_rect(win)
    if not r:
        return False
    WL, WT, WW, WH = r
    _sticky_win = win   # 缓存窗口句柄（不每次重连，避免 SetTopmost 关掉下拉）

    # 下拉区：只扫右半面板的窄条（全窗口 6.5s → 窄条约 0.8s；y 按 UI 缩放 ×s）
    REGION = _vocal_list_region(win)
    if not REGION:
        return False

    def _conn():
        nonlocal _sticky_win, WL, WT, WW, WH, REGION
        try:
            if _sticky_win and _sticky_win.Exists(0):
                return _sticky_win
        except Exception:
            pass
        try:
            w2, _ = connect_jianying(retry=False)
            if w2:
                _sticky_win = w2
                r2 = get_window_rect(w2)
                if r2:
                    WL, WT, WW, WH = r2
                    REGION = _vocal_list_region(w2)
                return w2
        except Exception:
            pass
        return _sticky_win

    def _scan():
        """一次 OCR 拿全部文字，本地过滤出 TARGET / OTHER 的命中点。"""
        cur = _conn()
        if cur is None:
            return [], []
        items = find_all_texts(cur, region=REGION)
        t = [(x, y) for (x, y, txt, _s) in items if TARGET in txt]
        o = [(x, y) for (x, y, txt, _s) in items if OTHER in txt]
        return t, o

    def _collapse():
        """收起下拉：点箭头 toggle（坐标已知）。
        ⚠️ 绝不能用 ESC——剪映里 ESC 会退出全屏，之后所有基于全屏 rect
        的坐标（轨道 y、面板 x）全部失效，收尾必然失败。"""
        op_mark('点击', f'人声模式下拉箭头({arrow[0]},{arrow[1]}) 收起')
        pyautogui.click(arrow[0], arrow[1])
        time.sleep(0.4)
        a2, b2 = _scan()
        if a2 and b2:                # 仍展开 → 再点一次
            pyautogui.click(arrow[0], arrow[1])
            time.sleep(0.3)
        return True

    # 等下拉框渲染：未展开时只显示当前值（默认「仅保留人声」），
    # 所以只要 TARGET / OTHER 任一出现就说明下拉框已渲染，可点箭头。
    dprint(f"  等下拉框渲染（当前值可能是「{OTHER}」）")
    t_hits, o_hits = [], []
    t0 = time.time()
    while time.time() - t0 < 30:
        t_hits, o_hits = _scan()
        if t_hits or o_hits:
            break
        time.sleep(1)
    if not (t_hits or o_hits):
        dprint("  ⚠️ 下拉框未渲染（人声/背景声文本均未见）")
        return False

    # 展开下拉（3种点击方式依次降级）
    import ctypes
    _PUL = ctypes.windll.user32
    _MOD_NAMES = ((0x11, 'Ctrl'), (0x10, 'Shift'), (0x12, 'Alt'))
    # 箭头 = 下拉行右端：dx/dy 走 JSON（1920 逻辑基准，使用时 ×s）
    s = _vocal_s(win)
    adx = int(get_param('vocal_switch', 'arrow_dx', _VOCAL_ARROW_DX))
    ady = int(get_param('vocal_switch', 'arrow_dy', _VOCAL_ARROW_DY))
    cur_hits = t_hits or o_hits
    top = min(cur_hits, key=lambda h: h[1])
    arrow = (WL + WW + int(round(adx * s)), top[1] + int(round(ady * s)))
    expanded = False
    target = None

    for attempt in range(3):
        # 修饰键卡住检查 + 强制释放
        stuck = [nm for vk, nm in _MOD_NAMES if _PUL.GetAsyncKeyState(vk) & 0x8000]
        if stuck:
            dprint(f"  [diag] 修饰键卡住={stuck}，强制 keyUp 释放")
            for vk, _nm in _MOD_NAMES:
                _PUL.keybd_event(vk, 0, 0x0002, 0)
            time.sleep(0.2)
        dprint(f"  ① 点下拉箭头展开 {arrow}（尝试 {attempt + 1}/3）")
        op_mark('点击', f'人声模式下拉箭头({arrow[0]},{arrow[1]}) 展开尝试{attempt + 1}')
        if attempt == 0:
            pyautogui.click(arrow[0], arrow[1])
        elif attempt == 1:
            _PUL.SetCursorPos(int(arrow[0]), int(arrow[1]))
            time.sleep(0.1)
            _PUL.mouse_event(0x0002, 0, 0, 0, 0)
            time.sleep(0.03)
            _PUL.mouse_event(0x0004, 0, 0, 0, 0)
        else:
            pyautogui.moveTo(arrow[0], arrow[1])
            time.sleep(0.2)
            pyautogui.click(arrow[0], arrow[1])
        time.sleep(0.8)

        # 展开成功 = 点击后列表真的出现（一级 UIA → 二级全宽带 OCR；三级降级交叉校验 ±20）
        cur_win = _conn()
        uia_items = _uia_vocal_items(cur_win) if cur_win is not None else []
        uia_t = [rr for kw, rr in uia_items if kw == TARGET]
        uia_o = [rr for kw, rr in uia_items if kw == OTHER]
        if uia_t and uia_o:
            expanded = True
            tg = max(uia_t, key=lambda rr: rr[1])
            target = ((tg[0] + tg[2]) // 2, (tg[1] + tg[3]) // 2)
            dprint(f"  ✅ 下拉已展开（一级 UIA：{TARGET}×{len(uia_t)} + {OTHER}×{len(uia_o)}）")
            break

        a, b = _scan()
        if a and b:
            # 三级降级：命中来自 OCR（箭头锚点是窗口右缘比例推导，非 UIA 实测）
            # → 列表项 x 必须与收起态当前值 x 在 ±20 内（同一列），对不上就报错，不许猜
            cur_x = top[0]
            if min(abs(a[0][0] - cur_x), abs(b[0][0] - cur_x)) > 20:
                raise RuntimeError(
                    f'下拉展开校验失败：列表项 x={a[0][0]}/{b[0][0]} 与当前值 x={cur_x} 偏差 >20')
            expanded = True
            dprint(f"  ✅ 下拉已展开（二级 OCR：{TARGET}×{len(a)} + {OTHER}×{len(b)}）")
            break
        dprint(f"  ⚠️ 展开校验未通过（{TARGET}×{len(a)} / {OTHER}×{len(b)}），收起重试")
        _collapse()
    if not expanded:
        dprint("  ⚠️ 下拉展开失败")
        return False

    # ② 点列表项：目标关键词的 y 最大命中（列表项在下方）——复用刚才那次 OCR
    if target is None:
        a, _b = _scan()
        if not a:
            a, _b = _scan()          # 展开短暂收起时再扫一次
        if not a:
            dprint("  ⚠️ 展开后目标项消失")
            return False
        target = max(a, key=lambda h: h[1])
    dprint(f"  ② 点列表项({target[0]}, {target[1]}) 选「{TARGET}」")
    op_mark('点击', f'人声模式下拉列表项({target[0]},{target[1]}) 选「{TARGET}」')
    pyautogui.click(target[0], target[1])
    time.sleep(0.8)
    # 选中结果落盘：逻辑偏移（÷s），换分辨率可直接换算
    update_param('vocal_switch', 'list_dy', int(round((target[1] - arrow[1]) / s)))

    # ③ 收起下拉（点箭头 toggle，不用 ESC——ESC 会退出全屏）
    _collapse()
    return True


def player_status_text(win, debug=False) -> str:
    """
    判断人声分离处理状态的**唯一可信信号**（用户指定）：
      处理中 → 预览区标题栏显示「人声分离等待处理...」  → 'processing'
      已完成 → 标题恢复「播放器」                      → 'idle'
      其他   → 'unknown'
    ⚠️ 只裁预览区标题栏条带（窗口右半、顶部 y∈[10,110]）做 OCR，
       避免整窗口 OCR 的噪声（时间线轨名、面板项等）误判。
    ⚠️ 禁止用「轨道数量/轨道类型」判断完成 —— 用户已明确否定。
    """
    try:
        from ocr_locate import ocr_image
        r = get_window_rect(win)
        if not r:
            return 'unknown'
        WL, WT, WW, WH = r
        img = np.array(capture_region(WL, WT, WW, WH))
        # 预览器标题（「播放器」/「人声分离处理中 x%」）固定在**预览器左上角**：
        # 属性面板展开时 x≈853，收起时 x≈1193 —— 都在窗口中央带，不能裁 x≥960（实测漏掉「播放器」）。
        # 条带取 y∈[25,115]、x∈[WW//3, WW]：覆盖两种布局，右上工具栏文字不含关键词，无干扰。
        band = img[25:115, WW // 3:, :3]
        joined = ' '.join(t for t, _c, _s, _b in ocr_image(band))
        if debug:
            dprint(f"  [status] 标题栏 OCR = {joined[:140]!r}")
        if any(k in joined for k in ('等待处理', '处理中', '正在处理', '分离中', '正在分离')):
            return 'processing'
        if '播放器' in joined:
            return 'idle'
        return 'unknown'
    except Exception as e:
        dprint(f"  player_status_text 异常: {str(e)[:60]}")
        return 'unknown'


def wait_vocal_done(win, timeout=_VOCAL_DONE_TIMEOUT,
                    appear_timeout=_VOCAL_APPEAR_TIMEOUT) -> dict:
    """
    等「人声分离等待处理」→「播放器」。
      阶段A：按 End 跳最后一帧触发刷新，轮询等 'processing' 出现（appear_timeout）
      阶段B：等 'idle'（标题栏恢复「播放器」= 处理完成）

    判据：
      - 见到「处理中」且随后恢复「播放器」→ ok=True（reason='done'）。
      - 见到「处理中」但超时仍未恢复「播放器」→ ok=False（reason='timeout'）。
      - 开关已确认开启、且在 cache_hit_window（默认 30s，上限 60s）内始终没有
        「处理中」提示 → 判定算法缓存命中，ok=True（reason='cache_hit'），
        不等满 120s。缓存命中的正确性由 extract 的分离对账三条兜底：
        草稿里没出 audio 轨时 _check_separation 会直接失败。
      - 开关未确认开启且全程无「处理中」→ ok=False（reason='never_started'）。
    返回 {'ok','seen_processing','reason','elapsed_s'}
    """
    from ui_core import send_keys
    from ui_calibration import get_param
    global VOCAL_CONFIRMED_AT
    t0 = time.time()
    # 缓存命中观察窗：足够看到「等待处理」提示（正常 1-3s 内出现），又不拖长重跑耗时
    try:
        cache_window = float(get_param('vocal_switch', 'cache_hit_window', 30))
    except Exception:
        cache_window = 30.0
    cache_window = max(10.0, min(60.0, cache_window))
    switch_on = VOCAL_CONFIRMED_AT is not None
    # 真实分离耗时从「开关确认成功」起算（含排队等待），而非等待阶段自己开始观察的时刻
    anchor = VOCAL_CONFIRMED_AT if VOCAL_CONFIRMED_AT else t0
    if VOCAL_CONFIRMED_AT:
        dprint(f"  [计时] 真实耗时自开关确认时刻起算（已过 {int(t0 - anchor)}s）")
    seen = False

    dprint(f"  验证A：按 End 跳末帧，等「人声分离等待处理」提示（最多 {appear_timeout}s）")
    while time.time() - t0 < appear_timeout:
        win, _ = connect_jianying()
        op_mark('按键', 'End（跳末帧触发刷新）')
        send_keys(win, '{End}')
        time.sleep(1.2)
        st = player_status_text(win)
        if st == 'processing':
            seen = True
            dprint(f"  ✅ 已出现「人声分离等待处理」（{int(time.time() - t0)}s）")
            try:
                r = get_window_rect(win)
                img = np.array(capture_region(r[0], r[1], r[2] - r[0], r[3] - r[1]))
                Image.fromarray(img.astype('uint8')).save(
                    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 '_vocal_processing_capture.png'))
            except Exception:
                pass
            break
        el = time.time() - t0
        if switch_on and el >= cache_window:
            dprint(f"  ✅ 判定缓存命中：开关已确认开启，{int(el)}s 内无「人声分离等待处理」"
                   f"（窗口 {int(cache_window)}s）→ 结果已在缓存，继续流程")
            dprint("     兜底：extract 分离对账三条会核验草稿是否真的新增了 audio 轨")
            return {'ok': True, 'seen_processing': False, 'reason': 'cache_hit',
                    'elapsed_s': int(time.time() - anchor)}
        time.sleep(2)
    if not seen:
        dprint(f"  ❌ {appear_timeout}s 内从未出现「人声分离等待处理」→ 判定从未开始处理，"
               f"不能按已完成处理")
        return {'ok': False, 'seen_processing': False, 'reason': 'never_started',
                'elapsed_s': int(time.time() - t0)}

    dprint(f"  验证B：等标题栏恢复「播放器」（最多 {timeout}s）")
    t1 = time.time()
    while time.time() - t1 < timeout:
        time.sleep(5)
        win, _ = connect_jianying()
        op_mark('按键', 'End（轮询末帧查完成）')
        send_keys(win, '{End}')
        time.sleep(1.0)
        st = player_status_text(win)
        if st == 'idle':
            true_elapsed = int(time.time() - anchor)
            dprint(f"  ✅ 处理完成（真实耗时 {true_elapsed}s，自开关确认起算；"
                   f"等待阶段观察耗时 {int(time.time() - t0)}s）")
            return {'ok': True, 'seen_processing': True, 'reason': 'done',
                    'elapsed_s': true_elapsed}
        el = int(time.time() - t1)
        if el % 30 < 6:
            dprint(f"  ...处理中（{el}s）status={st}")
    dprint(f"  ❌ 已确认开始处理，但 {timeout}s 内未恢复「播放器」→ 判定未完成")
    return {'ok': False, 'seen_processing': True, 'reason': 'timeout',
            'elapsed_s': int(time.time() - t0)}


def wait_timeline_ready(win, timeout=_TIMELINE_READY_TIMEOUT):
    """等时间线渲染完成（草稿刚打开时剪映懒加载，轨道行可能几十秒后才可扫到）"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            win, _ = connect_jianying()
            rows, *_ = scan_tracks(win)
            if rows:
                dprint(f"  时间线已渲染（{len(rows)} 行，{int(time.time() - t0)}s）")
                return win, True
        except Exception:
            pass
        time.sleep(2)
    dprint(f"  ⚠️ 等 {timeout}s 时间线仍未渲染")
    return win, False


# ================= 完成检测 =================

def player_processing_text(win, debug=False):
    """
    检测界面是否有"人声分离处理中"类提示文字。
    处理未完成时，按 End 跳到最后一帧，播放器上方会显示人声分离相关提示；
    处理完成后提示消失。

    纯 UIA 全树搜索，无任何坐标过滤——已实测面板的"人声分离"标签
    是 QML 直绘（QQuickText，Name 为空），不进 UIA 树，
    因此任何 Name/FullDescription 命中关键词的节点只可能是处理提示 toast。
    返回找到的文字（处理中）或 None（已完成）。
    """
    KEYWORDS = ('人声分离', '处理中', '正在处理', '分离中', '正在分离', '加载中')
    for ctrl in _iter_tree(win, max_depth=25):
        try:
            name = ctrl.Name or ''
        except Exception:
            name = ''
        if name.strip() and any(k in name for k in KEYWORDS):
            return name
        try:
            desc = ctrl.GetPropertyValue(30159) or ''
        except Exception:
            continue
        if desc and any(k in desc for k in KEYWORDS):
            return desc
    return None


# ================= 主流程 =================

def _vocal_alg_artifacts():
    """人声分离的结果侧证据：当前草稿 Resources/audioAlg 下的算法产物（文件数, 总MB）。

    剪映对每段主轨片段跑一次人声分离会在该目录落缓存文件（人声+背景声各一个，
    即每段约 2 个文件）；云缓存秒回同样命中产物。
    「处理中」提示在 2h 长草稿上可能全程不出现（旧逻辑据此直接判完成 = 假绿，
    run6 草稿 audios=0 也放行），所以完成判定必须落到这个目录上。
    """
    try:
        from ui_recognize_translate import DRAFT_ROOT, _active_draft_name
        name = _active_draft_name()
        if not name:
            return 0, 0.0
        alg_dir = os.path.join(DRAFT_ROOT, name, 'Resources', 'audioAlg')
        if not os.path.isdir(alg_dir):
            return 0, 0.0
        n, total = 0, 0
        for root_dir, _dirs, files in os.walk(alg_dir):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root_dir, f))
                    n += 1
                except OSError:
                    pass
        return n, total / 1048576.0
    except Exception:
        return 0, 0.0


def _draft_video_segment_count():
    """当前草稿主轨视频段数（人声分离的预期产物基数）。

    剪映对每段主轨视频做一次人声分离，audioAlg 产物数 ≈ 段数 × 2（人声+背景声）。
    读 draft_content.json 所有 type=video 轨道中 segments 数最多的那条（预设轨各 1 段，
    主轨 80 段，取 max 即主轨，避免把预设轨算入 expected）。
    """
    try:
        from ui_recognize_translate import DRAFT_ROOT, _active_draft_name
        name = _active_draft_name()
        if not name:
            return 0
        p = os.path.join(DRAFT_ROOT, name, 'draft_content.json')
        if not os.path.isfile(p):
            return 0
        with open(p, encoding='utf-8') as f:
            d = json.load(f)
        # 取 segments 数最多的 video 轨 = 主轨（预设轨各 1 段，主轨 80 段）
        video_segs = [len(t.get('segments', []))
                      for t in d.get('tracks', [])
                      if t.get('type') == 'video']
        if not video_segs:
            return 0
        return max(video_segs)
    except Exception:
        return 0


def _vocal_separation_progress():
    """人声分离进度（结果侧）。

    返回 (count_ok: bool, files: int, expected: int, mb: float)。
    count_ok = 文件数 ≥ 主轨视频段数（expected=0 时退化为 True，只看稳定性）。
    """
    n, mb = _vocal_alg_artifacts()
    expected = _draft_video_segment_count()
    count_ok = (expected == 0) or (n >= expected)
    return count_ok, n, expected, mb


# D: 产物数已齐但总超时到点时，再给的稳定宽限（秒）。避免「到齐瞬间 = 超时」被误判失败
#    （婆婆来养老实况：170s 到点时刚好 20/20，但还没走完 30s 稳定窗）。
_VOCAL_REACHED_GRACE = int(_tuning('vocal_reached_grace', 60))


def _wait_vocal_done_by_artifacts(timeout_sec: int, label: str = ''):
    """轮询 audioAlg 产物直到分离真正完成（30s 不再增长）或超时。

    产物停止增长 = 分离真正结束。run8 教训：13/162 就被放行 → 必须等 30s 稳定。
    expected = 主轨 video segments × 2（人声+背景声各一个产物，精确值）。

    返回 (done: bool, files: int, expected: int, mb: float)。
    """
    t_wait = time.time()
    prev_n = None
    stable_since = None
    last_n = 0
    last_mb = 0.0
    first_reached_at = None   # D: 产物数首次达到 expected 的时刻
    stall_since = time.time()  # 产物数最后一次增长的时刻（停滞看门狗）
    last_grow_n = 0
    revived = False            # 停滞时只允许复活（关→开）一次
    video_segs = _draft_video_segment_count()
    expected = video_segs * 2   # 每段产人声+背景声 2 个文件

    def _snapshot():
        nonlocal prev_n, stable_since, last_n, last_mb, first_reached_at
        n, mb = _vocal_alg_artifacts()
        if n != prev_n:
            stable_since = None   # 还在增长，重置稳定计时
        elif stable_since is None and n > 0:
            stable_since = time.time()
        prev_n = n
        last_n = n
        last_mb = mb
        if expected > 0 and n >= expected and first_reached_at is None:
            first_reached_at = time.time()
        stable_ok = (stable_since is not None) and (time.time() - stable_since >= 30)
        return n, mb, stable_ok

    # 软上限：到点只要仍在出产物就继续等（"有进展就不杀"），真正判死交给上面的停滞看门狗。
    # 2026-12-16 破庙 268 集：分离实际需 ~92 分钟，被 4964s 硬上限掐死在 489/536（只差约 8 分钟）。
    soft_next = timeout_sec
    hard_cap = max(timeout_sec * 3, timeout_sec + 1800)
    while True:
        if expected <= 0:
            video_segs = _draft_video_segment_count()
            expected = video_segs * 2
        n, mb, stable_ok = _snapshot()
        _check_hung_and_raise()   # 长等待里也必须探测假死（此前完全没检测）
        # 停滞看门狗：剪映可以"窗口有响应"但分离线程已死（2026-12-15 混沌事故：
        # 产物 1 分钟后停在 5/524，窗口仍 Responding，白等了 73 分钟才超时）。
        if n > last_grow_n:
            last_grow_n = n
            stall_since = time.time()
        elif (n < expected) and (time.time() - stall_since >= _STALL_SECS):
            stalled_s = int(time.time() - stall_since)
            if not revived:
                # 先尝试复活：僵尸态（开关开着、提示在处理、产物不动）可以靠
                # 关→开重新提交任务救回来，不必直接判死重开草稿。
                revived = True
                dprint(f"  🔁 产物停滞 {stalled_s}s（{n}/{expected}，{mb:.0f}MB），"
                       f"尝试关闭再开启以重新提交分离任务…")
                save_evidence('vocal_stalled')
                if _safe_ui_call(_revive_vocal_task, timeout=_REVIVE_TASK_TIMEOUT, default=False):
                    dprint("  ✅ 已重新提交分离任务，重置停滞计时继续等待")
                    stall_since = time.time()
                    last_grow_n = n
                    continue
                dprint("  ⚠️ 复活未成功，按停滞处理")
            dprint(f"  ⚠️ 分离产物停滞 {stalled_s}s 无增长"
                   f"（{n}/{expected} 个，{mb:.0f}MB），判定分离线程已死")
            save_evidence('vocal_stalled')
            raise JianyingHungError(
                f"人声分离产物停滞（{n}/{expected}，{stalled_s}s 无增长）")
        if stable_ok and expected > 0 and n >= expected:
            dprint(f"  ✅ 分离产物完整且稳定 30s：{n} 个文件，"
                   f"{mb:.0f}MB（expected={expected} = {video_segs}段 × 2）")
            return True, n, expected, mb
        elapsed = int(time.time() - t_wait)
        if elapsed >= hard_cap:
            dprint(f"  ⛔ 达到绝对上限（{hard_cap}s，{n}/{expected} 个，{mb:.0f}MB），放弃等待")
            break
        if elapsed >= soft_next:
            if (time.time() - stall_since) < _STALL_SECS:
                soft_next = elapsed + max(timeout_sec // 2, 600)
                dprint(f"  ⏳ 超过软上限（{elapsed}s）但产物仍在增长（{n}/{expected} 个），"
                       f"延长至 {soft_next}s 继续等待（有进展就不杀）")
            else:
                break   # 无进展的情况由上面的停滞看门狗负责判负
        if elapsed % 30 < 6:
            dprint(f"  ...等待分离产物（{elapsed}s）: {n}/{expected} 个, {mb:.0f}MB"
                   f"{'（增长中）' if stable_since is None else '（稳定中待30s）'}")
        time.sleep(10)

    # D: 主循环超时。若产物数其实已齐，只是没走完稳定窗 → 追加宽限，不立即判失败。
    if expected > 0 and last_n >= expected and first_reached_at is not None:
        dprint(f"  ⏳ 产物已齐（{last_n}/{expected}，{last_mb:.0f}MB）但未稳定，"
               f"追加 {_VOCAL_REACHED_GRACE}s 稳定宽限…")
        t_grace = time.time()
        while time.time() - t_grace < _VOCAL_REACHED_GRACE:
            if expected <= 0:
                video_segs = _draft_video_segment_count()
                expected = video_segs * 2
            n, mb, stable_ok = _snapshot()
            _check_hung_and_raise()
            if stable_ok and expected > 0 and n >= expected:
                dprint(f"  ✅ 宽限期内稳定：{n} 个文件，{mb:.0f}MB"
                       f"（expected={expected}）")
                return True, n, expected, mb
            time.sleep(10)
        last_n, last_mb = _vocal_alg_artifacts()

    dprint(f"  ⏰ 等待分离产物超时（{timeout_sec}s）: {last_n}/{expected} 个, {last_mb:.0f}MB")
    return False, last_n, expected, last_mb


def run_vocal_separate(workdir: str = ".", timeout_sec: int = 300,
                       vocal_mode: str = 'none',
                       force_retrigger: bool = False,
                       draft_duration_s: float = None) -> dict:
    from ui_calibration import get_param
    op_stage('2 UI初始化')
    t0 = time.time()
    _reset_hung_guard()   # 重试时清掉上一轮的假死计数
    os.makedirs(os.path.abspath(workdir), exist_ok=True)

    dprint("=" * 60)
    dprint("[3] 人声分离 - 开始")
    dprint("=" * 60)

    win, page = connect_jianying()
    if not win:
        return {'ok': False, 'duration_s': 0, 'error': '未找到剪映窗口'}

    win = ensure_fullscreen(win)

    from ui_verify import check_layout

    # Step 0: 等时间线渲染（草稿刚打开时控件懒加载）
    dprint("\n[0/5] 等待时间线渲染")
    win, ready = wait_timeline_ready(win, timeout=90)
    if not ready:
        # 判不出 edit 页/未渲染：布局自检只记 WARN 跳过，不改变原有失败行为
        try:
            check_layout(workdir, win=win, page=page)
        except Exception:
            pass
        return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                'error': 'timeline not rendered'}
    win = ensure_fullscreen(win)  # 渲染后窗口矩形可能变化，重回全屏基准态

    # 命中即自检：进入编辑页、动任何 UI 之前，实测布局 vs calibration final_layout。
    # 首次不通过 → 交回上层「重新进入编辑页」重试一次（面板停靠/布局状态常因此复位）；
    # 重试仍不通过 → 照旧抛出（不可重试），避免按错坐标误点。
    try:
        check_layout(workdir, win=win, page=page)
    except Exception as _le:
        if force_retrigger:
            raise
        _reason = getattr(_le, 'reason', '') or ''
        if _reason == 'left_text_panel':
            dprint("  🔄 布局自检：左侧「文本」面板展开（非基准态）→ 需关闭编辑页重新点草稿进入")
        else:
            dprint(f"  🔄 布局自检未通过 → 重新进入编辑页后重试：{str(_le)[:160]}")
        return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                'reopen_draft': True, 'error': str(_le),
                'error_class': 'calib_layout_mismatch', 'layout_reason': _reason}

    # Step 1: 预设轨整理（主轨双重校验 → 非主轨 锁定+隐藏 → 主轨保可见）
    dprint("\n[1/5] 预设轨 锁定+隐藏（双重校验主轨）")
    hide_preset_tracks(win)
    time.sleep(0.5)

    # Step 2: Home 回首帧 → Ctrl+A 全选
    # 2026-12-17：统一走 select_main_track —— 与 [4] 识别翻译、[5] 分离音频同一个入口
    # （内部含 时间码归零校验 + 主轨白描边/颜色取证）。此前这里是裸 pyautogui.hotkey
    # 且不做取证，Ctrl+A 漏选要等分离跑完才被产物数判据发现（破庙 268 集约 1 小时）。
    dprint("\n[2/5] Home 回首帧 + Ctrl+A 全选（select_main_track 统一入口）")
    try:
        _expect = _draft_video_segment_count() or None
    except Exception:
        _expect = None
    if not select_main_track(win=win, expect_segments=_expect):
        raise RuntimeError(
            "选中主轨失败：Home 后时间码未归零或主轨未全部选中（select_main_track）")

    # Step 3+4: 切"音频"Tab（点击-验证闭环：OCR校验面板含"人声分离"才算切对）
    # （阶段边界：UI初始化=连接/全屏/等渲染/轨道整理/主轨选中；从这里起=人声分离）
    op_stage('3 人声分离')
    dprint("\n[3/5] 切换到音频Tab + 开启人声分离")
    _wait_draft_warm()   # 草稿冷加载时立刻点开关会把剪映界面层压垮（见函数注释）
    enabled = False
    for k, dx in enumerate([int(round(v * _ui_scale(win)))
                            for v in (0, -70, 70, -140)]):
        if k > 0:
            dprint(f"  ⚠️ 面板校验失败，横移 {dx}px 重新点音频Tab")
        win, _ = connect_jianying()
        click_audio_tab(win, dx=dx)

        win, _ = connect_jianying()
        _scroll_panel_to_bottom(win)

        win, _ = connect_jianying()
        ok_panel, vbox = _ocr_audio_panel(win)
        if ok_panel:
            enabled = ensure_vocal_on(win, vocal_box=vbox,
                                      force_retrigger=force_retrigger,
                                      duration_s=draft_duration_s)
            break
    if not enabled:
        # 先分清"点击没生效"和"剪映崩溃重启了"：窗口消失时 connect_jianying
        # 会自动拉起新实例并停在首页，此时再点开关必然失败，错误原因不能写成
        # 「找不到 MainTimeLineRoot」这类连带异常（2026-12-15 破庙事故）。
        page = None
        if jianying_state() == 'gone':
            err = '剪映窗口消失（进程已退出），人声分离开启失败'
            dprint(f"  ❌ 剪映崩溃导致人声分离失败：{err}")
            save_evidence('vocal_crash', None)
            return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                    'error': err, 'error_class': 'jianying_crash',
                    'reopen_draft': True}
        got = _safe_ui_call(lambda: connect_jianying(), timeout=_UIA_PROBE_TIMEOUT, default=None)
        if got:
            page = got[1]
        if page and page != 'edit':
            err = f'剪映崩溃/重启（page={page}），人声分离开启失败'
            dprint(f"  ❌ 剪映崩溃导致人声分离失败：{err}")
            save_evidence('vocal_crash', None)
            return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                    'error': err, 'error_class': 'jianying_crash',
                    'reopen_draft': True}
        dprint("  ❌ 人声分离开启失败")
        try:
            got2 = _safe_ui_call(lambda: connect_jianying(), timeout=15, default=None)
            if got2:
                unhide_all_tracks(got2[0])   # 仅编辑页收尾；失败也不覆盖真因
        except Exception as _e:
            dprint(f"  ⚠️ 现场收尾跳过: {_e}")
        return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                'error': 'failed to enable vocal separation'}

    # Step 4.5: 勾选成功后【立即】选下拉模式（人声/背景声）——只有一次分离
    #   用户明确：勾选 → 选模式 → 再等分离完成；不存在二次分离。
    if vocal_mode != 'none':
        label = '仅保留人声' if vocal_mode == 'vocal' else '仅保留背景声'
        dprint(f"\n[4.5/5] 下拉选「{label}」")
        win, _ = connect_jianying()
        selected = select_vocal_mode(win, mode=vocal_mode)
        dprint(f"  下拉选择 = {selected}")
        if not selected:
            dprint("  ⚠️ 下拉选择失败，仍继续等分离完成")

    # --- 面板锚点闸门（S5.5）---
    # 音频面板此刻已滚到「人声分离」且模式下拉已收起，对比
    # calibration.panel_anchors.vocal（带 verified_at 的实测值）：
    # 音频Tab / 人声分离开关 / 模式选项行。x 绝对比，面板行的 y 只比相对偏移（防滚动假拦）。
    from ui_verify import check_anchors
    check_anchors(workdir, 'vocal', win=win)

    # Step 5: 等待分离完成（AND 判据：两条路必须都成功）
    #   产物侧（硬证据）：audioAlg 产物稳定 30s（停止增长）
    #   UI 侧：若曾看到处理提示 → 必须消失；若从没看到（云缓存秒回）→ 天然通过
    # ===== 一条路单独成功不算，必须 AND =====
    dprint(f"\n[5/5] 等待人声分离完成（超时 {timeout_sec}s，AND 判据）")

    success = False
    APPEAR_TIMEOUT = int(get_param('vocal_switch', 'appear_timeout', 90))
    POLL_INTERVAL = float(get_param('vocal_switch', 'processing_poll_interval', 15.0))

    # ---- 阶段A：可选等"处理中"出现（OCR 扫预览区标题栏，没出现=云缓存秒回）----
    # 用 player_status_text（OCR）而非 player_processing_text（UIA）：
    # 剪映 5.9 处理提示是 QML 直绘（QQuickText），不进 UIA 树，
    # 只有 OCR 扫预览区标题栏条带（y∈[25,115], x∈[WW//3,WW]）能搜到。
    processing_seen = False
    dprint(f"  验证A：可选等处理提示出现（{APPEAR_TIMEOUT}s，OCR 扫标题栏）…")
    t_appear = time.time()
    while time.time() - t_appear < APPEAR_TIMEOUT:
        try:
            win, _ = connect_jianying()
            _check_hung_and_raise(win)   # 假死则立即抛出，走重开草稿自愈
            op_mark('按键', 'End（跳最后一帧查处理提示）')
            send_keys(win, '{End}')
            time.sleep(1.0)
            st = _safe_ui_call(lambda: player_status_text(win, debug=True),
                               default='unknown')
            if st == 'processing':
                processing_seen = True
                dprint(f"  处理已开始（OCR 标题栏命中 processing）")
                try:
                    WL, WT, WW, WH = get_window_rect(win)
                    shot = _safe_ui_call(lambda: np.array(capture_region(WL, WT, WW, WH)),
                                         default=None)
                    if shot is not None:
                        shot_path = os.path.join(workdir, '_vocal_processing_capture.png')
                        Image.fromarray(shot.astype('uint8')).save(shot_path)
                        dprint(f"  已截图: {shot_path}")
                except Exception:
                    pass
                break
        except JianyingHungError:
            raise
        except Exception as e:
            dprint(f"  轮询异常: {e}")
        time.sleep(POLL_INTERVAL)
    if not processing_seen:
        dprint(f"  {APPEAR_TIMEOUT}s 内未见处理提示（可能云缓存秒回），UI 侧天然通过")

    # ---- AND 判据：产物稳定 30s 且 UI 提示消失（若出现过）----
    vocal_error = None   # 附加：失败时携带具体原因（判据/产物数/大小），供上层展示
    dprint("  AND 判据：开始等待…")
    done_artifact, n_files, exp, mb = _wait_vocal_done_by_artifacts(timeout_sec, 'AND')

    if not done_artifact:
        dprint(f"  ❌ AND 判据未通过：产物超时（最后 {n_files}/{exp} 个文件，{mb:.0f}MB）")
        success = False
        vocal_error = (f"人声分离产物超时：最后 {n_files}/{exp} 个文件，{mb:.0f}MB"
                       "（未满足 30s 稳定判据）")
    elif processing_seen:
        # 曾看到处理提示 → UI 侧必须等它消失（OCR 扫标题栏）
        dprint("  产物稳定，确认 UI 处理提示消失（OCR 扫标题栏）…")
        ui_timeout = min(timeout_sec, 180)
        ui_ok = False
        t_ui = time.time()
        dumped = False   # 首次 unknown 落盘证据（下次失败可直接看当时界面）
        while time.time() - t_ui < ui_timeout:
            try:
                # 纯 Win32 先探窗口：界面层崩掉后 UIA 会长时间阻塞，不能靠它发现。
                if jianying_state() == 'gone':
                    dprint(f"  ❌ 剪映窗口已消失（进程级确认，AND 窗 {time.time() - t_ui:.0f}s）")
                    save_evidence('vocal_window_gone')
                    raise JianyingHungError("剪映窗口消失（AND 确认窗）")
                got = _safe_ui_call(lambda: connect_jianying(), timeout=10, default=None)
                if not got:
                    dprint("  ⚠️ 连接剪映超时（UIA 无响应），本轮跳过")
                    continue
                win, _page = got
                _check_hung_and_raise(win)   # 假死则立即抛出，走重开草稿自愈
                op_mark('按键', 'End（确认处理提示消失）')
                send_keys(win, '{End}')
                time.sleep(1.0)
                # debug=True：把这轮 OCR 原文打进日志。此前该处不打日志，失败后
                # 只知道 status=unknown、不知道实际读到什么，无法定位（2026-12-15）。
                st = _safe_ui_call(lambda: player_status_text(win, debug=True),
                                   default='unknown')
                if st == 'unknown' and not dumped:
                    dumped = True
                    save_evidence('vocal_status_unknown', win)
                if st == 'idle':
                    ui_ok = True
                    dprint("  ✅ UI 处理提示已消失（标题栏恢复「播放器」）")
                    break
                elapsed = int(time.time() - t_ui)
                if elapsed % 15 < 6:
                    dprint(f"  ...UI 提示仍在（{elapsed}s）: status={st}")
            except JianyingHungError:
                raise
            except Exception as e:
                dprint(f"  UI 轮询异常: {e}")
            time.sleep(POLL_INTERVAL)
        if ui_ok:
            dprint("  ✅ AND 判据通过：产物稳定 + UI 提示消失")
            success = True
        else:
            dprint("  ❌ AND 判据未通过：产物稳定但 UI 处理提示超时未消失")
            save_evidence('vocal_and_fail')
            success = False
    else:
        # 从没看到处理提示 → UI 侧天然通过
        dprint("  ✅ AND 判据通过：产物稳定 + 无 UI 处理提示（云缓存秒回）")
        success = True

    # 终态校验：读下拉框当前值，确认与所选模式一致
    # （云缓存秒回时处理提示全程不出现，阶段A/B 都是兜底判定，这里给正向确认）
    if vocal_mode != 'none':
        try:
            win, _ = connect_jianying()
            cur = read_vocal_mode_current(win)
            dprint(f"  终态校验：下拉当前值 = {cur}（期望 {vocal_mode}）")
            if cur is None:
                dprint("  ⚠️ 终态校验读不出下拉当前值，不阻断（保留原判定）")
            elif cur != vocal_mode:
                success = False
                dprint(f"  ❌ 终态校验失败：期望「{vocal_mode}」实际「{cur}」")
            else:
                dprint("  ✅ 终态校验通过")
        except Exception as e:
            dprint(f"  ⚠️ 终态校验异常（不阻断）: {str(e)[:60]}")

    # ⚠️ 成功路径【不恢复】预设轨：保持 锁定+隐藏 交给后续步骤。
    # 根因（用户实测定位）：此前这里 unhide_all_tracks 把预设轨恢复可见，
    # 导致 [4]识别+翻译 时 Ctrl+A 全选带上预设片段、字幕轨簇被预设 text 轨污染。
    # 统一的「解除所有锁定和隐藏」由 [5] 分离音频收尾步骤执行（restore_all_tracks）。
    dprint("\n预设轨保持 锁定+隐藏（恢复动作留给 [5] 分离音频收尾）")

    elapsed = time.time() - t0
    mode_txt = {'none': '默认', 'vocal': '仅保留人声', 'background': '仅保留背景声'}[vocal_mode]
    dprint(f"\n[3] 人声分离（{mode_txt}）{'✅完成' if success else '❌失败'}  耗时 {elapsed:.1f}s")
    return {'ok': success, 'duration_s': round(elapsed, 1),
            'vocal_mode': vocal_mode,
            'error': None if success else (vocal_error or '分离未完成或终态校验不符（详见日志）')}
