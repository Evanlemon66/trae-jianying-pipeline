# -*- coding: utf-8 -*-
"""剪映导航：回首页 / 草稿存在性 / 打开草稿（UIA，从 _run_vocal_draft2 提升复用）"""
import time

import uiautomation as uia

from ui_core import (connect_jianying, dprint, jl, launch_and_connect, op_mark,
                     enum_jianying_windows, op_stage, launch_via_manager)


def switch_to_home(max_wait=30):
    win, pt = connect_jianying()
    if pt == 'home':
        return True
    btn = win.GroupControl(searchDepth=1, ClassName='TitleBarButton', foundIndex=3)
    if btn.Exists(1):
        op_mark('点击', '标题栏「回首页」按钮')
        btn.Click(simulateMove=False)
        for _ in range(max_wait // 2):
            time.sleep(2)
            # 首页/编辑页标题都叫「剪映专业版」，不能用 ClassName 判页（Qt6 下恒不匹配）
            _, pt2 = connect_jianying(retry=False)
            if pt2 == 'home':
                dprint('已回首页')
                return True
    return False


def refresh_home_list(win=None, rounds=2):
    """主动刷新首页草稿列表（切「模板」→切回「首页」）。
    剪映热发布后列表不会立即出现新卡片，延迟刷新可能超过 open_draft 的轮询窗口。"""
    if win is None:
        win, pt = connect_jianying()
        if pt != 'home':
            return False
    for _ in range(rounds):
        try:
            tpl = win.TextControl(SubName='模板', searchDepth=15)
            if tpl.Exists(1):
                op_mark('点击', '模板Tab（刷新草稿列表）')
                tpl.Click(simulateMove=False)
                time.sleep(1.2)
                home = win.TextControl(SubName='首页', searchDepth=15)
                if home.Exists(1):
                    op_mark('点击', '首页Tab（刷新草稿列表）')
                    home.Click(simulateMove=False)
                    time.sleep(1.5)
                    dprint('已刷新首页草稿列表')
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def _find_draft_ctrl(win, name):
    """在首页草稿列表找指定草稿控件，返回 (控件, 是否找到)"""
    target = f'HomePageDraftTitle:{name}'
    found = []

    def scan(ctrl, d=0):
        if d > 10 or found:
            return
        try:
            if (ctrl.GetPropertyValue(30159) or '') == target:
                found.append(ctrl)
                return
        except Exception:
            pass
        try:
            for c in ctrl.GetChildren():
                scan(c, d + 1)
        except Exception:
            pass

    scan(win)
    return found[0] if found else None


def _find_draft_ctrl_any(name):
    """跨所有剪映顶层窗口（首页+编辑页）找草稿卡片。
    Win32 枚举窗口句柄（毫秒级，不受 UIA 枚举卡顿影响）→ 逐个绑定后扫子树。
    修 bug：connect_jianying 可能返回编辑页窗口，其子树没有首页卡片，
    导致卡片明明在屏幕上却扫不到、白白等满 12 轮后误触发冷启动。"""
    for hwnd, cls, title in enum_jianying_windows():
        try:
            win = uia.ControlFromHandle(hwnd)
            if win is not None:
                ctrl = _find_draft_ctrl(win, name)
                if ctrl:
                    return ctrl
        except Exception:
            continue
    return None


def draft_exists(name):
    win, pt = connect_jianying()
    if pt != 'home':
        return False
    return _find_draft_ctrl(win, name) is not None


def _jianying_running():
    # 探测统一走 lib/jianying_proc.py（唯一进程入口）
    import jianying_proc as jp
    return jp.running()


# 本轮是否由本进程拉起/重启过剪映：准入收尾据此决定"要不要替用户关掉"
JIANYING_LAUNCHED = False


def _graceful_close(graceful_timeout=20):
    """正常关闭剪映并等待退出：WM_CLOSE → 超时结束进程树兜底。

    返回是否已确认进程退出。只在需要换窗口/收尾时调用；调用方自行决定是否等 2s 静默。
    优雅关闭会让剪映自己删掉 .locked 并落盘 autosave，避免下次打开弹恢复提示。
    具体关闭动作统一走 lib/jianying_proc.py（唯一入口），本函数只负责收尾缓存。
    """
    import jianying_proc as jp
    t0 = time.time()
    exited = jp.stop_jianying(grace_s=graceful_timeout, force=False, log_fn=dprint)
    dprint(f'[剪映] 进程已退出（{time.time()-t0:.1f}s）' if exited
           else '[剪映] 进程仍在运行')
    try:
        from ui_core import invalidate_hwnd_cache
        invalidate_hwnd_cache()   # 进程已退出，清 HWND 缓存避免 attach 死句柄
    except Exception:
        pass
    return exited


def close_jianying(graceful_timeout=20):
    """收尾关闭剪映（策略统一走共用层 finish_run）。

    留窗 / 关闭 / 只关本轮拉起的实例三种策略由 finish_run 判定：
    非本轮拉起（JIANYING_LAUNCHED=False）时不会误杀用户自己的剪映。
    返回 True 表示已确认退出（或按策略本就不该关）；False 表示仍在运行。
    """
    global JIANYING_LAUNCHED
    ok = jl.finish_run(
        keep_window=False, launched_this_run=JIANYING_LAUNCHED,
        close_fn=lambda: _graceful_close(graceful_timeout),
        is_running_fn=_jianying_running, log_fn=dprint)
    if ok:
        JIANYING_LAUNCHED = False
    return ok


def _cold_restart():
    """关闭剪映并等其真正退出：先 WM_CLOSE 优雅关闭（正常退出可跳过崩溃恢复，
    下次冷启动显著更快），20s 未退再强杀。仅在首页状态调用（无草稿打开，无保存风险）。"""
    _graceful_close(20)
    time.sleep(2)


def _wait_draft_card(name, seconds):
    """轮询找同名草稿卡片；进程中途退出立即返回，避免对着死进程空等。
    返回 (ctrl|None, reason)，reason ∈ {'found','dead','timeout'}。"""
    deadline = time.time() + seconds
    while True:
        ctrl = _find_draft_ctrl_any(name)
        if ctrl:
            return ctrl, 'found'
        if not _jianying_running():
            return None, 'dead'
        if time.time() >= deadline:
            return None, 'timeout'
        time.sleep(2)


def _launch_until_card(name, cold_wait=90, max_launch=2, ready_timeout=120.0):
    """冷启动拉起并找卡片：拉起统一走实例管理器（首页可交互才算就绪）。

    每轮调用 `ui_core.launch_via_manager`（内部即 `ensure_for_export`）：
      - 进程不在 → 拉起；进程在但首页假死 → 管理器自行干净重启，不再带病复用；
      - 就绪口径固定 home，不再有"窗口出现即就绪"的第二套判定；
      - 失败异常保留 `[launch_failed:…]` / `[window_missing]` /
        `[window_activate_timeout]` 标记，便于分类与台账。
    外层 max_launch 仍是本函数的重拉上限（管理器内部另有自己的早死预算）。
    """
    global JIANYING_LAUNCHED
    for attempt in range(1, max_launch + 1):
        try:
            launch_via_manager(force_clean=False, timeout=ready_timeout)
            JIANYING_LAUNCHED = True   # 本轮确实拉起过剪映，收尾时由准入决定是否关闭
        except Exception as e:
            dprint(f'  [cold] 第{attempt}次拉起失败: {e}')
            time.sleep(3)
            continue
        # 管理器已保证可交互首页；若仍停在编辑页（极端情况）先回首页，否则卡片扫不到
        _, pt = connect_jianying(retry=False)
        if pt == 'edit':
            dprint('  [cold] 启动后停在编辑页，先回首页再找卡片')
            switch_to_home(max_wait=20)
        ctrl, reason = _wait_draft_card(name, cold_wait)
        if ctrl:
            return ctrl
        if reason == 'dead':
            dprint(f'  [cold] 第{attempt}次拉起后进程退出（启动即死）')
            time.sleep(3)
            continue
        return None   # 进程存活但卡片始终未出现
    return None


def _real_click_ctrl(ctrl):
    """用真实鼠标事件点击控件中心。返回 True/False（拿不到几何返回 False，不抛异常）。

    剪映首页是 Qt Quick（卡片类名 QQuickText），UIA 的 Click(simulateMove=False)
    只投递消息、不产生真实鼠标输入，实测点击后仍停留首页 → open_draft 60s 超时。
    SetCursorPos + mouse_event 的真实单击实测 2s 内即进入编辑页。

    2026-12-18：卡片可能因滚动/窗口未就绪拿不到 BoundingRectangle，旧实现直接
    `r = ctrl.BoundingRectangle` 会抛 AttributeError 打断整条 open_draft。现在先
    尝试 ScrollIntoView 后重读几何，仍不可用就返回 False，交给上层"重定位再点"
    的重试逻辑（不吞异常，也不假装点过）。
    """
    import ctypes
    r = None
    for attempt in range(2):
        try:
            r = ctrl.BoundingRectangle
        except Exception:
            r = None
        try:
            w = int(r.right) - int(r.left) if r is not None else 0
            h = int(r.bottom) - int(r.top) if r is not None else 0
        except Exception:
            w = h = 0
        if w > 0 and h > 0:
            break
        if attempt == 0:
            try:
                ctrl.ScrollIntoView()
            except Exception:
                pass
            time.sleep(0.3)
    if r is None or w <= 0 or h <= 0:
        dprint('  ⚠️ 草稿卡片没有可点击几何（BoundingRectangle 不可用）'
               '→ 本次点击跳过，交给上层重试')
        return False
    cx, cy = int((r.left + r.right) / 2), int((r.top + r.bottom) / 2)
    u32 = ctypes.windll.user32
    u32.SetCursorPos(cx, cy)
    time.sleep(0.3)
    u32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
    u32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
    return True


def _window_rect_now():
    """当前剪映顶层窗口的真实矩形（Win32 虚拟屏坐标）。

    UIA 的窗口矩形在窗口被挪屏/最大化后会短暂滞后，不能作为点击校验基准。
    """
    import ctypes
    from ctypes import wintypes

    class _RECT(ctypes.Structure):
        _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                    ('right', wintypes.LONG), ('bottom', wintypes.LONG)]

    wins = enum_jianying_windows()
    if not wins:
        return None
    r = _RECT()
    if not ctypes.windll.user32.GetWindowRect(wins[0][0], ctypes.byref(r)):
        return None
    return (r.left, r.top, r.right, r.bottom)


def _window_hwnd_now():
    wins = enum_jianying_windows()
    return wins[0][0] if wins else 0


def _top_hwnd_at(x, y):
    """该点最上层窗口的顶层 HWND（用于识别云电脑/桌面围栏等遮挡）。"""
    import ctypes
    from ctypes import wintypes

    class _POINT(ctypes.Structure):
        _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]

    u32 = ctypes.windll.user32
    h = u32.WindowFromPoint(_POINT(x, y))
    if not h:
        return 0
    return int(u32.GetAncestor(h, 2) or h)   # GA_ROOT


def _set_topmost(hwnd, on):
    if not hwnd:
        return
    import ctypes
    insert_after = -1 if on else -2   # HWND_TOPMOST / HWND_NOTOPMOST
    ctypes.windll.user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, 0x0003)  # NOSIZE|NOMOVE


def _click_card(target):
    """置顶→点击→恢复，避免副屏桌面围栏/云电脑窗口抢走点击。返回是否真的点出去。"""
    hwnd = _window_hwnd_now()
    _set_topmost(hwnd, True)
    try:
        time.sleep(0.15)
        sent = _real_click_ctrl(target)
    finally:
        time.sleep(0.2)
        _set_topmost(hwnd, False)
    return sent


def _click_card_and_confirm(name, ctrl, confirm_s=6.0, attempts=3):
    """点击卡片并短确认进入编辑页；没进去就重定位再点，避免偶发点击丢失。"""
    for i in range(attempts):
        if i:
            fresh = _find_draft_ctrl_any(name)
            if fresh:
                ctrl = fresh
            time.sleep(0.5)
        target = _wait_card_clickable(ctrl, name)
        if not _click_card(target):
            # 卡片暂无几何/点击没送出去：不要当成"点过但没进去"，直接下一轮重定位
            continue
        t_end = time.time() + confirm_s
        while time.time() < t_end:
            time.sleep(0.8)
            try:
                _win, pt = connect_jianying(retry=False)
            except Exception:
                pt = None
            if pt == 'edit':
                return True
    return False


def _wait_card_clickable(ctrl, name, timeout=8.0):
    """等草稿卡片坐标与当前窗口对齐、且点击点确实被剪映窗口接收后再返回控件。

    窗口放置（挪主屏 + 最大化）后，UIA 子控件坐标会残留旧屏位置约 1-2 秒；
    直接点击会把鼠标打到副屏的桌面围栏/云电脑窗口上，剪映停留首页直到 90s 超时。
    """
    deadline = time.time() + timeout
    stale_logged = False
    while True:
        target = ctrl.GetParentControl() or ctrl
        rect = _window_rect_now()
        hwnd = _window_hwnd_now()
        if rect:
            r = target.BoundingRectangle
            cx, cy = int((r.left + r.right) / 2), int((r.top + r.bottom) / 2)
            if rect[0] <= cx <= rect[2] and rect[1] <= cy <= rect[3]:
                hit = _top_hwnd_at(cx, cy)
                if not hwnd or hit == hwnd:
                    if stale_logged:
                        dprint('  [open_draft] 卡片坐标/层叠已就绪')
                    return target
                if not stale_logged:
                    stale_logged = True
                    dprint(f'  [open_draft] 点击点 {cx},{cy} 被其他窗口遮挡'
                           f'（hit={hit}，剪映={hwnd}），置顶后重试…')
                    _set_topmost(hwnd, True)
            elif not stale_logged:
                stale_logged = True
                dprint(f'  [open_draft] 卡片坐标滞后（点击点 {cx},{cy} 不在窗口 {rect} 内），'
                       f'等待重定位…')
        if time.time() >= deadline:
            dprint('  [open_draft] 卡片坐标仍未同步，按最新坐标置顶点击')
            return target
        time.sleep(0.5)
        fresh = _find_draft_ctrl_any(name)
        if fresh:
            ctrl = fresh


def open_draft(name, timeout=60, hot_wait=30, cold_wait=90, max_launch=2,
               allow_cold_restart=True, ready_timeout=120.0):
    """打开指定草稿。

    hot_wait            热复用等待秒数（首页列表已在）；0 = 只扫一次就转冷启动
    cold_wait           冷启动后每轮找卡片秒数（默认 90，与旧行为一致）
    max_launch          冷启动重拉次数（默认 2，与旧行为一致）
    allow_cold_restart  False = 禁止杀进程/重开剪映；热态做不到直接报错
    ready_timeout       冷启动就绪墙钟，直接透传给实例管理器 ensure_for_export
                        （就绪口径固定为「首页可交互」）
    """
    t_open = time.time()
    refreshed = False
    first_ready = None
    cold = False
    if not _jianying_running():
        if not allow_cold_restart:
            raise RuntimeError(
                f'剪映未运行，且已禁止冷启动（allow_cold_restart=false），无法打开草稿 {name}')
        dprint('[open_draft] 剪映未运行 → 冷启动拉起')
        cold = True
    deadline = t_open + max(0.0, float(hot_wait))
    while not cold:
        t_c = time.time()
        win, _ = connect_jianying()
        if first_ready is None:
            first_ready = time.time() - t_c
            dprint(f'[open_draft] 窗口就绪 {first_ready:.1f}s')
        ctrl = _find_draft_ctrl_any(name)   # 跨窗口扫（connect 可能返回编辑页窗口）
        if ctrl:
            dprint(f'[open_draft] 卡片出现于 +{time.time()-t_open:.1f}s → 点击')
            op_mark('点击', f'草稿卡片「{name}」')
            if not _click_card_and_confirm(name, ctrl):
                dprint('  [open_draft] 点击后短确认未进入编辑页，继续轮询…')
            dprint(f'点击草稿: {name}')
            break
        # 启动即死：进程已退出时不要再空等剩余时间，直接转冷启动重试
        if not _jianying_running():
            cold = True
            dprint(f'[open_draft] 剪映进程已退出（+{time.time()-t_open:.1f}s），转冷启动…')
            break
        # 热发布后列表可能延迟刷新：第一轮找不到就做一次主动刷新，其余轮询等待
        if not refreshed:
            refreshed = True
            refresh_home_list(win)
        # 热复用窗口（默认 30s）：剪映首页列表不会因外部改盘重载（磁盘草稿已在，
        # UIA 卡片停在旧列表，模板→首页 切换也不触发重载）→ 到点就冷启动强制重载
        if time.time() >= deadline:
            if not allow_cold_restart:
                raise RuntimeError(
                    f'热态 {float(hot_wait):g}s 内未在首页找到草稿「{name}」，'
                    f'且已禁止冷启动（allow_cold_restart=false）')
            cold = True
            dprint(f'热复用下首页未见「{name}」（已等 {time.time()-t_open:.0f}s），'
                   f'冷启动剪映强制重载草稿列表…')
            break
        time.sleep(2)
    if cold:
        _cold_restart()
        t_c = time.time()
        # 刚杀完进程，跳过「先找窗口」；内置『启动即死→重拉』与『启动后停在编辑页→回首页』
        ctrl = _launch_until_card(name, cold_wait=cold_wait, max_launch=max_launch,
                                  ready_timeout=ready_timeout)
        dprint(f'[open_draft] 冷启动窗口就绪 {time.time()-t_c:.1f}s')
        if ctrl:
            dprint(f'[open_draft] 冷启动后卡片出现于 +{time.time()-t_open:.1f}s → 点击')
            op_mark('点击', f'草稿卡片「{name}」（冷启动重载后）')
            if not _click_card_and_confirm(name, ctrl):
                dprint('  [open_draft] 点击后短确认未进入编辑页，继续轮询…')
            dprint(f'点击草稿: {name}（冷启动重载后）')
        else:
            raise RuntimeError(
                f'未找到草稿 {name}（冷启动重载后仍未出现；'
                f'窗口就绪 {time.time()-t_c:.1f}s，已重试拉起 {max_launch} 次）')
    t_editor = time.time()
    for i in range(timeout):
        time.sleep(1)
        t_p = time.time()
        win, pt = connect_jianying(retry=False)
        dur = time.time() - t_p
        if pt == 'edit':
            import ui_calibration
            ui_calibration.set_current_win(win)
            dprint(f'进入编辑页 (轮询{i + 1}次，本次检测 {dur:.1f}s，'
                   f'自 open_draft 起 {time.time()-t_open:.1f}s)')
            time.sleep(3)
            return
        # 打开草稿会新建顶层窗口，旧首页窗口随即销毁；期间可能短暂无窗口。
        # 判页已改为 MainTimeLineRoot 特征（实测编辑页 4s 内可判出），
        # 不再「轮询 10 次就假定成功」——假定错误会让后续 scan_tracks 全盘失败。
        if pt is None and i % 5 == 0:
            dprint(f'  ...页面类型未判定（第{i + 1}轮，本次检测 {dur:.1f}s，'
                   f'自 open_draft 起 {time.time()-t_open:.1f}s）')
        if dur > 10:
            dprint(f'  ...页面检测耗时 {dur:.0f}s（草稿加载中，UIA 阻塞）')
    raise RuntimeError(f'打开草稿超时（{timeout}s 内未判定为编辑页）')
