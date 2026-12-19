# -*- coding: utf-8 -*-
"""
剪映 UI 自动化核心工具库
=========================
封装 uiautomation / pyautogui，提供高层 API：
  - connect_jianying()   连接/唤醒剪映窗口
  - click_desc()         按 FullDescription 子串定位并点击（主武器）
  - click_ratio()        在指定矩形内按比例坐标点击（面板内开关兜底）
  - send_keys()          向窗口发送按键
  - wait_for_desc()      轮询等待某 Description 出现/消失
  - dismiss_dialogs()    清理干扰弹窗
  - get_panel_rect()     取右侧面板整体矩形（用于比例定位）
  - find_all_desc()      查找所有匹配 Description 的节点

所有坐标均以"比例坐标 × 窗口矩形"计算，自适应 DPI/分辨率/窗口大小。
"""

from __future__ import annotations

import os
import re
import sys
import time
import ctypes
import json
import traceback
from typing import Callable, Optional, TypeVar
from functools import wraps
from contextlib import contextmanager

import uiautomation as uia

# 启动共用层：exe 定位/版本校验/拉起/等待就绪/早死重拉统一走 lib/jianying_launch.py
_LIB_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'lib'))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
import jianying_launch as jl  # noqa: E402

# 实例判定唯一口径：与导出链共用 examples/jy_instance.py 的 ensure_for_export
_EXAMPLES_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', '.trae', 'skills',
    'jianying-editor', 'examples'))
if _EXAMPLES_DIR not in sys.path:
    sys.path.insert(0, _EXAMPLES_DIR)
import jy_instance  # noqa: E402
import jy_page_detect as jpd  # noqa: E402 （窗口枚举/判页/激活的唯一实现）

PROPERTY_ID_FULLDESC = 30159   # LegacyIAccessible.Description（剪映语义标记都在这）


# ================= e2e P0 框架：Deadline + poll_until + retryable =================

T = TypeVar('T')


class Deadline:
    """不可变 deadline 对象，支持 .min() 取子 budget（e2e AttemptBudget 简化版）。

    用法:
        d = Deadline(300)                    # 300s 总 budget
        sub = d.min(60)                      # 子 budget，不超过父 deadline
        sub2 = d.min(120)                    # 另一个子 budget
        poll_until(cond, deadline=sub)       # 用子 deadline 轮询
        if sub.expired(): ...                # 检查是否过期
        remaining = sub.remaining()           # 剩余秒数
    """
    __slots__ = ('_deadline',)

    def __init__(self, seconds: float):
        self._deadline = time.time() + max(0.0, seconds)

    @classmethod
    def min(cls, *deadlines: 'Deadline | float | None') -> 'Deadline':
        """从多个候选中取最早过期的那个；None/<=0 跳过。"""
        candidates = []
        for d in deadlines:
            if d is None:
                continue
            if isinstance(d, Deadline):
                candidates.append(d._deadline)
            else:
                candidates.append(time.time() + max(0.0, d))
        if not candidates:
            return cls(0)
        new = cls(0)
        new._deadline = min(candidates)
        return new

    @classmethod
    def never(cls) -> 'Deadline':
        """永不超时的 deadline（用于纯操作间隔场景）。"""
        new = cls(0)
        new._deadline = time.time() + 999_999
        return new

    def expired(self) -> bool:
        return time.time() >= self._deadline

    def remaining(self) -> float:
        return max(0.0, self._deadline - time.time())

    def __repr__(self) -> str:
        return f'Deadline(remaining={self.remaining():.1f}s)'


POLL_INTERVAL = 0.1        # 正向轮询 tick（秒）——剪映操作响应速度实测 ~50-100ms
NEGATION_GRACE = 1.0       # 反向轮询 grace（秒）——确认"确实没了"需要持续 hold


def poll_until(condition: Callable[[], bool | T],
               timeout_s: float | Deadline = 30.0,
               interval_s: float = POLL_INTERVAL,
               description: str = '',
               on_timeout: str | None = None) -> T | None:
    """正向轮询：直到 condition() 返回 truthy 或 deadline 过期。
    返回 condition() 的首次 truthy 返回值；None 表示超时。

    用法:
        win = poll_until(lambda: _find_jianying_native(), timeout_s=60,
                         description='剪映窗口出现')
        if win is None:
            raise RuntimeError('剪映启动超时')
    """
    dl = timeout_s if isinstance(timeout_s, Deadline) else Deadline(timeout_s)
    label = description or getattr(condition, '__name__', '<cond>')
    while not dl.expired():
        try:
            result = condition()
        except Exception as e:
            # retryable 异常在 retryable 装饰器层面处理，这里只打印降级
            # 让它继续 poll——UIA 树瞬态刷新导致的单次 null 不该打断整个轮询
            dprint(f"  [poll] {label}: 条件异常（继续轮询）: {str(e)[:80]}")
            time.sleep(interval_s)
            continue
        if result:
            return result
        remaining = dl.remaining()
        if remaining <= interval_s:
            break
        time.sleep(interval_s)
    if description:
        dprint(f"  ⏰ poll_until 超时: {label}（timeout={dl._deadline - (time.time() + dl.remaining()):.1f}s, "
               f"on_timeout={on_timeout or '无'}）")
    return None


def wait_until_absent(condition: Callable[[], bool],
                      timeout_s: float | Deadline = 30.0,
                      grace_s: float = NEGATION_GRACE,
                      description: str = '') -> bool:
    """反向轮询：condition() 连续 grace_s 返回 False 才算"确实没了"。
    返回 True = 成功消失；False = 超时。

    grace 的意义：剪映处理中状态文字可能瞬间闪过又回来，
    只看一次 False 会误判完成。持续 hold grace 时间才算真的消失。

    用法:
        ok = wait_until_absent(lambda: current_banner() == '人声分离处理中',
                                timeout_s=120, grace_s=1.0,
                                description='人声分离处理中 文字消失')
    """
    dl = timeout_s if isinstance(timeout_s, Deadline) else Deadline(timeout_s)
    holding_since: float | None = None
    label = description or getattr(condition, '__name__', '<absent>')
    while not dl.expired():
        try:
            result = condition()
        except Exception:
            result = True  # 异常保守处理：认为"还在"，继续等
        if not result:
            if holding_since is None:
                holding_since = time.time()
            elif time.time() - holding_since >= min(grace_s, dl.remaining()):
                return True
        else:
            holding_since = None
        remaining = dl.remaining()
        if remaining <= POLL_INTERVAL:
            break
        time.sleep(POLL_INTERVAL)
    if description:
        dprint(f"  ⏰ wait_until_absent 超时: {label}")
    return False


# ================= retryable 错误处理（e2e NODE_STALE 简化版） =================

class JianyingError(Exception):
    """剪映自动化错误基类：code（机器可读分类）+ retryable（是否可自动重试）。

    e2e 原则：错误分类比错误消息重要——上层用 code 精准处理，不解析字符串。
    """
    code: str = 'JY_UNKNOWN'
    retryable: bool = False

    def __init__(self, msg: str, cause: Exception | None = None, code: str = ''):
        super().__init__(msg)
        if code:
            self.code = code
        self.cause = cause

    def to_dict(self) -> dict:
        return {'code': self.code, 'retryable': self.retryable,
                'message': str(self), 'cause': repr(self.cause) if self.cause else None}


class StaleWindowError(JianyingError):
    """窗口瞬态不可用（UIA 树刷新 / OCR 截图失败 / 窗口重绘中）——可重试"""
    code = 'NODE_STALE'
    retryable = True


class LocatorError(JianyingError):
    """定位失败（OCR 找不到 / UIA desc 不匹配）——不可重试（策略本身错了）"""
    code = 'LOCATOR_FAILED'
    retryable = False


class WindowNotFoundError(JianyingError):
    """剪映窗口找不到（未启动/已退出）——不可重试，需冷启动"""
    code = 'WINDOW_NOT_FOUND'
    retryable = False


class ControlNotFoundError(JianyingError):
    """控件找不到（树已加载但目标可能被遮挡/未渲染）——可重试（重扫或滚动）"""
    code = 'CONTROL_NOT_FOUND'
    retryable = True


class DraftOpenError(JianyingError):
    """草稿打不开（卡片不存在/编辑页未进入）——可重试（刷新列表后重试）"""
    code = 'DRAFT_OPEN_FAILED'
    retryable = True


class VocalSeparationError(JianyingError):
    """人声分离失败（开关未生效/处理超时）——不可重试（需人工介入）"""
    code = 'VOCAL_SEPARATION_FAILED'
    retryable = False


class RecognizeError(JianyingError):
    """识别字幕/翻译失败（只出中文轨/英文 0 条）——不可重试"""
    code = 'RECOGNIZE_FAILED'
    retryable = False


class ExportFailedError(JianyingError):
    """导出失败（子进程退出码非 0 / 成品缺失）——可重试"""
    code = 'EXPORT_FAILED'
    retryable = True


class VerifyFailedError(JianyingError):
    """终检失败（轨道数/隐藏状态与预期不符）——不可重试"""
    code = 'VERIFY_FAILED'
    retryable = False


class CalibLayoutMismatchError(JianyingError):
    """布局自检失败（实测时间线与 calibration final_layout.tracks 不符）——不可重试"""
    code = 'CALIB_LAYOUT_MISMATCH'
    retryable = False


# code → 类别名（日志/报告里用人类可读分类，不解析消息）
ERROR_CATEGORY = {
    'NODE_STALE': '瞬态',
    'LOCATOR_FAILED': '定位',
    'WINDOW_NOT_FOUND': '窗口',
    'CONTROL_NOT_FOUND': '控件',
    'DRAFT_OPEN_FAILED': '草稿',
    'VOCAL_SEPARATION_FAILED': '人声分离',
    'RECOGNIZE_FAILED': '识别',
    'EXPORT_FAILED': '导出',
    'VERIFY_FAILED': '终检',
    'CALIB_LAYOUT_MISMATCH': '布局校准',
    'JY_UNKNOWN': '未知',
}


def describe_error(err: BaseException) -> str:
    """错误 → 一行可读描述（code/类别 + 是否可重试），统一日志格式。"""
    if isinstance(err, JianyingError):
        return (f"[{err.code}/{ERROR_CATEGORY.get(err.code, '未知')}] "
                f"{'可重试' if err.retryable else '不可重试'}: {err}")
    return f"[{type(err).__name__}] {err}"


def retryable(max_tries: int = 3,
              retry_delay: float = 0.2,
              retry_on: tuple[type, ...] = (StaleWindowError,),
              re_raise: bool = True):
    """装饰器：对 retryable 错误自动重试 N 次。

    只在异常类型匹配 retry_on 时重试；非 retryable 错误立即 re-raise。
    和 poll_until 配合使用：poll_until 负责 deadline 管理，retryable 负责单次调用的容错。

    用法:
        @retryable(max_tries=3)
        def _ocr_find_text(win, text):
            result = ocr.screenshot_and_find(win, text)
            if result is None:
                raise StaleWindowError(f'OCR 返回空: {text}')
            return result
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            last_err = None
            for attempt in range(1, max_tries + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as e:
                    if not isinstance(e, retry_on):
                        raise  # 非 retryable 错误直接抛出
                    last_err = e
                    if attempt < max_tries:
                        dprint(f"  [retry] {fn.__name__} 第 {attempt}/{max_tries} 次"
                               f" 因 {type(e).__name__} 重试: {str(e)[:60]}")
                        time.sleep(retry_delay)
                    else:
                        if re_raise:
                            raise
                        return None
            return None
        return wrapper
    return decorator


# ================= PipelineBudget 层级预算（e2e AttemptBudget 简化版）=================

class PipelineBudget:
    """层级超时预算：pipeline 总预算 → step 子预算 → 动作子预算。

    核心规则（e2e AttemptBudget 语义）：
      - 任何子预算都比父预算早或相同过期（Deadline.min 自动取早的那个）
      - teardown 有**独立预算**：即使主体已超时，清理仍能跑自己的 N 秒
      - 任一子预算过期 → 后续步骤 expired() 为 True，可提前跳过而不是继续硬跑

    用法:
        budget = PipelineBudget(total_s=3600, teardown_s=10)
        for step in steps:
            with budget.capped(300) as dl:      # 该 step 最多 300s，且不超过总预算
                run_step(deadline=dl)
        # 即使上面超时，这里仍可用 teardown_deadline()
        with budget.teardown() as dl:
            cleanup(deadline=dl)
    """

    def __init__(self, total_s: float, teardown_s: float = 10.0):
        self._root = Deadline(total_s)
        self._teardown_s = teardown_s
        self._current = self._root
        self._t0 = time.time()

    # ---------- 查询 ----------
    def expired(self) -> bool:
        return self._current.expired()

    def remaining(self) -> float:
        return self._current.remaining()

    def elapsed(self) -> float:
        return time.time() - self._t0

    def step_deadline(self, max_s: float) -> Deadline:
        """取当前 step 的 deadline（不改变当前层）。"""
        return Deadline.min(self._current, max_s)

    # ---------- 作用域 ----------
    @contextmanager
    def capped(self, max_s: float):
        """进入子预算作用域（with 块内 budget.remaining() 反映子预算）。"""
        parent = self._current
        self._current = Deadline.min(parent, max_s)
        try:
            yield self._current
        finally:
            self._current = parent   # 退出恢复父预算（teardown 不受子预算影响）

    @contextmanager
    def teardown(self):
        """teardown 独立预算：不受主体超时影响，仍有 teardown_s 秒清理。"""
        parent = self._current
        self._current = Deadline(self._teardown_s)
        try:
            yield self._current
        finally:
            self._current = parent

    def __repr__(self) -> str:
        return f'PipelineBudget(elapsed={self.elapsed():.1f}s remaining={self.remaining():.1f}s)'


# ================= DPI 感知 =================
def setup_dpi():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return True
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
            return True
        except Exception:
            return False


setup_dpi()


# ================= 日志 =================
_DPRINT_T0 = None   # 设为 time.time() 时，dprint 每行加 [+耗时s] 前缀


def _emit(line):
    """编码安全的 stdout 输出。

    中文 Windows 下 Console 服务被重定向到文件/管道时 stdout 编码是 GBK，
    日志里的 ✅ / ⚠️ 等字符直接 print 会抛 UnicodeEncodeError，
    把整条调用链（如准入页 collect）打断成「加载失败」。
    这里对不可编码字符降级为 '?'，保证日志永不中断；stdout 为 None（pythonw）时静默跳过。
    """
    out = sys.stdout
    if out is None:
        return
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = getattr(out, "encoding", None) or "utf-8"
        print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)


def dprint(msg):
    if _DPRINT_T0 is not None:
        _emit(f"[*] [+{time.time() - _DPRINT_T0:6.2f}s] {msg}")
    else:
        _emit(f"[*] {msg}")


# 运行期可热设（准入/排障时 os.environ['DEBUG']='1'）
_DEBUG = os.environ.get('DEBUG') == '1'


def ddebug(msg):
    """仅 DEBUG=1 时输出的详细调试日志。

    用于高频、对正常跑流程无价值的噪声（窗口句柄复用、面板边缘计算等）。
    默认静默，排障时 `set DEBUG=1` 再跑即可看到。
    """
    if _DEBUG:
        dprint(msg)


class _StampStdout:
    """给每行 stdout 加 [HH:MM:SS.mmm] 墙钟前缀（已带时间戳的行不重复加）。"""

    def __init__(self, orig):
        self._orig = orig
        self._buf = ''

    def write(self, s):
        self._buf += s
        while '\n' in self._buf:
            line, self._buf = self._buf.split('\n', 1)
            self._emit(line)
        return len(s)

    def _emit(self, line):
        import re
        now = time.time()
        wall = time.strftime('%H:%M:%S', time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"
        if line.strip() and not re.match(r'^\[\d{2}:\d{2}:\d{2}\.\d{3}\]', line):
            self._orig.write(f"[{wall}] {line}\n")
        else:
            self._orig.write(line + '\n')

    def flush(self):
        if self._buf:
            line, self._buf = self._buf, ''
            self._emit(line)
        self._orig.flush()

    def __getattr__(self, name):
        return getattr(self._orig, name)


def install_timestamp_stdout():
    """所有 print 输出统一加墙钟毫秒前缀（幂等）。在流程入口调用一次即可。"""
    import sys as _sys
    if isinstance(_sys.stdout, _StampStdout):
        return
    _sys.stdout = _StampStdout(_sys.stdout)


def enable_timing():
    """开启 dprint 计时前缀（每行显示相对流程起点的耗时）。"""
    global _DPRINT_T0
    _DPRINT_T0 = time.time()
    return _DPRINT_T0


# ================= 操作级打点（recognize/extract 等模块共用）=================
# 每个鼠标/键盘操作一条记录，结束后 op_timeline() 输出逐操作耗时表；
# 阶段分组（哪个操作属于哪个大阶段）由用户定义后映射，自动汇总每阶段耗时。
_OP_MARKS = []   # [(name, t, detail)]

# ---------- P3 trace-feed：每条操作实时落盘 JSONL（崩溃也不丢现场）----------
_OP_TRACE = {'path': None, 'f': None}


def start_op_trace(path=None):
    """开始 trace-feed：之后每次 op_mark / op_event 实时 append 到 JSONL。返回文件路径。"""
    if _OP_TRACE.get('f'):
        return _OP_TRACE['path']
    if path is None:
        logs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
        try:
            os.makedirs(logs_dir, exist_ok=True)
        except Exception:
            logs_dir = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(logs_dir, time.strftime('op_trace_%Y%m%d_%H%M%S.jsonl'))
    try:
        _OP_TRACE['path'] = path
        _OP_TRACE['f'] = open(path, 'a', encoding='utf-8')
        dprint(f"  📝 trace-feed → {path}")
    except Exception:
        _OP_TRACE['path'] = None
        _OP_TRACE['f'] = None
    return path


def op_trace_write(event: dict):
    """写一条结构化 trace 事件（type/ts/name/status/duration_ms/...）。"""
    f = _OP_TRACE.get('f')
    if not f:
        return
    try:
        f.write(json.dumps(event, ensure_ascii=False) + '\n')
        f.flush()
    except Exception:
        pass


def stop_op_trace():
    """关闭 trace 文件（幂等）。"""
    f = _OP_TRACE.get('f')
    if f:
        try:
            f.close()
        except Exception:
            pass
    _OP_TRACE['f'] = None


def op_event(kind, name, status='ok', duration_ms=None, **extra):
    """结构化事件：失败原因/重试次数/OCR 耗时等写入 trace-feed。

    用法:
        op_event('ocr', '定位音频Tab', status='ok', duration_ms=620, score=0.97)
        op_event('step', '导出', status='fail', duration_ms=732000, code='EXPORT_FAILED')
    """
    ev = {'type': kind, 'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
          't': round(time.time(), 3), 'name': name, 'status': status}
    if duration_ms is not None:
        ev['duration_ms'] = round(duration_ms, 1)
    ev.update(extra)
    op_trace_write(ev)


def op_mark(name, detail=''):
    """操作级打点：一次鼠标点击 / 一次按键 = 一条。独立毫秒墙钟行（全局时间戳器不重复盖）。"""
    if _OP_TRACE.get('path') is None:
        start_op_trace()   # 懒启动：任一链首次操作即开始记录
    t = time.time()
    _OP_MARKS.append((name, t, detail))
    wall = time.strftime('%H:%M:%S', time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
    print(f"[{wall}] ⚡ {name}" + (f"  {detail}" if detail else ''), flush=True)
    op_trace_write({'type': 'op', 't': round(t, 3),
                    'ts': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(t)),
                    'name': name, 'detail': detail})
    return t


def op_timeline(title='操作时间线', wall_t0=None):
    """输出操作时间线表：每操作 与上一步间隔(Δ) + 相对首个操作累计。返回打点列表。
    wall_t0：步骤起始墙钟时刻。单操作步骤「合计 0.0s」没有信息量，
    传入后额外打印步骤墙钟总耗时，避免误以为该步骤不耗时。"""
    if not _OP_MARKS:
        return []
    t0 = _OP_MARKS[0][1]
    print('-' * 64)
    print(f'⏱ {title}（{len(_OP_MARKS)} 个操作）')
    prev = t0
    for i, (name, t, detail) in enumerate(_OP_MARKS):
        print(f'  {i + 1:>2}. +{t - t0:6.1f}s (Δ{t - prev:5.1f}s) {name}'
              + (f'  {detail}' if detail else ''))
        prev = t
    print(f'  合计 {_OP_MARKS[-1][1] - t0:.1f}s（首个操作起）')
    if wall_t0:
        _wall = _OP_MARKS[-1][1] - wall_t0
        _before = t0 - wall_t0
        print(f'  步骤墙钟 {_wall:.1f}s（其中首个操作前 {_before:.1f}s 为非 UI 工作）')
    print('-' * 64)
    out = [(n, t, d) for n, t, d in _OP_MARKS]
    op_trace_write({'type': 'timeline', 'title': title,
                    'ops': [{'seq': i + 1, 'name': n,
                             't_rel': round(t - t0, 3), 'detail': d}
                            for i, (n, t, d) in enumerate(out)],
                    'total_s': round(out[-1][1] - t0, 1) if out else 0})
    return out


def take_op_marks():
    """取走并清空操作打点（供准入报告落盘 / 模块间分段）。"""
    out = list(_OP_MARKS)
    _OP_MARKS.clear()
    return out


# ================= 阶段耗时（用户定义 8 大阶段，按流水线执行顺序）=================
# 1 生成草稿（含预设+时间线裁剪） → 2 UI初始化 → 3 人声分离 → 4 识别中文字幕+翻译
# → 5 分离音频 → 6 草稿最终形态(只隐藏中文轨,其余解除隐藏) → 7 终检（UI 自动化检查） → 8 导出
_OP_STAGES = []   # [name, t_start, t_end|None]


def op_stage(name):
    """阶段边界标记（幂等：当前段同名则跳过）。admission 与 ui_pipeline 共用，
    模块入口和编排层都可打标，重复打同名标只生效第一个。"""
    if _OP_STAGES and _OP_STAGES[-1][0] == name and _OP_STAGES[-1][2] is None:
        return
    op_stage_end()
    t = time.time()
    _OP_STAGES.append([name, t, None])
    wall = time.strftime('%H:%M:%S', time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
    print(f"\n[{wall}] ⏱ ——— 阶段 {name} 开始 ———", flush=True)


def op_stage_end():
    """手动闭合当前阶段段（此后的时间不计入该段）。"""
    if _OP_STAGES and _OP_STAGES[-1][2] is None:
        _OP_STAGES[-1][2] = time.time()


def stage_timeline():
    """输出阶段耗时汇总表。返回 [(name, seconds)]。"""
    t = time.time()
    if _OP_STAGES and _OP_STAGES[-1][2] is None:
        _OP_STAGES[-1][2] = t
    rows = [(n, e - s) for n, s, e in _OP_STAGES if e and e > s]
    if rows:
        print('\n⏱ 阶段耗时汇总', flush=True)
        for n, sec in rows:
            print(f"  {n:<26} {sec:8.1f}s", flush=True)
        op_trace_write({'type': 'stages',
                        'stages': [{'name': n, 'duration_s': round(sec, 1)}
                                   for n, sec in rows]})
    stop_op_trace()   # 阶段汇总即流程收尾 → 关闭 trace 文件
    return rows


# ================= 属性读取 =================
def _resolve_prop(ctrl, prop_id):
    """安全读取 UIA 属性，失败返回 None"""
    try:
        return ctrl.GetPropertyValue(prop_id)
    except Exception:
        return None


def _ctrl_desc(ctrl):
    """Description 小写口径（唯一实现在 jy_page_detect.ctrl_desc）。"""
    return jpd.ctrl_desc(ctrl)


def _ctrl_name(ctrl):
    try:
        return (ctrl.Name or "").strip()
    except Exception:
        return ""


def _ctrl_class(ctrl):
    try:
        return ctrl.ClassName or ""
    except Exception:
        return ""


def _ctrl_rect(ctrl):
    try:
        r = ctrl.BoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return None


# ================= 窗口连接 =================
# 窗口枚举 / 类名匹配 / 判页 统一在 lib/jy_page_detect.py（启动链与业务链共用一份）。
# 本模块保留同名函数作为薄封装，既有调用方与测试不用改。
def _enum_top_windows():
    """EnumWindows 枚举可见顶层窗口 → [(hwnd, class_name, title)]（实现在 jpd）。"""
    return jpd.enum_top_windows()


def _good_class_native(cls):
    """剪映主窗口类名匹配（可配置集合，含 Qt*QWindowIcon；实现在 jpd）。"""
    return jpd.window_class_ok(cls)


def find_jianying_native():
    """Win32 找剪映真窗口（按类名过滤假窗口）。返回 (hwnd, cls, title) 或 None。"""
    hits = enum_jianying_windows()
    return hits[0] if hits else None


def enum_jianying_windows():
    """所有剪映真窗口（首页+编辑页可能同时存在）→ [(hwnd, cls, title)]（实现在 jpd）。"""
    return jpd.enum_jianying_windows()


# ================= HWND 持久化恢复（e2e cdp-recovery 模式）=================
# 第一次绑定成功后缓存 HWND；下次优先 attach 到这个句柄（省掉 Win32 枚举 + UIA 搜索）。
# 恢复前必须验证 identity（标题含剪映 + 类名合法）——连到错误的窗口比不连更糟。
_LAST_HWND = {'hwnd': 0, 'cls': '', 'title': '', 'page': None}

# 连接路径计时开关（纯观测）：JY_NAV_TRACE=1 时打印每次 connect 的各步耗时
_NAV_TRACE = os.environ.get('JY_NAV_TRACE') == '1'


def _nvtrace(stage: str, t0: Optional[float] = None, extra: str = '') -> None:
    if not _NAV_TRACE:
        return
    now = time.time()
    dur = '' if t0 is None else f' dur={now - t0:.3f}s'
    hms = time.strftime('%H:%M:%S', time.localtime(now)) + f'.{int(now * 1000) % 1000:03d}'
    print(f'[nav-trace] {hms} {stage}{dur} {extra}'.rstrip(), flush=True)


def hwnd_identity_ok(hwnd):
    """校验句柄仍是**可见**的剪映窗口。返回 (title, cls) 或 None。

    实测（2026-11）：打开草稿会新建顶层窗口，旧首页窗口随即销毁/隐藏；
    不可见窗口的 UIA 树为空，若误复用会一直判不出页（42s 空转）。
    """
    if not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return None
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return None
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        cls = cls_buf.value
        if '剪映' not in title or not _good_class_native(cls):
            return None
        return title, cls
    except Exception:
        return None


def _try_reattach_cached_hwnd():
    """优先复用上次成功绑定的 HWND。
    复用条件：句柄可见 + 标题/类名合法 + 能判出页类型。
    实测（2026-11）：打开草稿会新建顶层窗口（旧首页窗口随即消失），
    只校验 IsWindow 会一直 attach 到已空的旧窗口，导致判不出页、后续全失败。"""
    hwnd = _LAST_HWND.get('hwnd') or 0
    if not hwnd:
        return None
    _t = time.time()
    ident = hwnd_identity_ok(hwnd)
    _nvtrace('cache-identity', _t, f'hwnd={hwnd} ok={bool(ident)}')
    if not ident:
        ddebug(f"  [hwnd] 缓存句柄 {hwnd} 已失效/不可见 → 重新查找")
        invalidate_hwnd_cache()
        return None
    title, cls = ident
    _t = time.time()
    bound = _bind_uia_by_hwnd(hwnd, cls)
    _nvtrace('cache-bind', _t, f'hwnd={hwnd} page={bound[1] if bound else None}')
    if not bound or bound[0] is None:
        return None
    win, pt = bound
    if pt is None:
        # 树未建好（编辑页加载中）或旧窗口残留 → 交给原生全量扫描
        ddebug(f"  [hwnd] 缓存句柄 {hwnd} 判不出页 → 重新查找")
        invalidate_hwnd_cache()
        return None
    # 缓存的是首页窗口，但同时还有别的剪映窗口 → 编辑页可能已在新窗口打开
    if pt != 'edit' and len(enum_jianying_windows()) > 1:
        ddebug(f"  [hwnd] 存在多个剪映窗口（缓存为 {pt}）→ 重新判定")
        return None
    ddebug(f"  [hwnd] 复用缓存窗口 hwnd={hwnd} cls={cls} page={pt}")
    _LAST_HWND['page'] = pt
    return win, pt


def _bind_uia_by_hwnd(hwnd, known_cls=None, cache=True, activate=True):
    """按句柄直绑 UIA 控件（单元素绑定，不走树枚举）。
    cache=False 用于候选窗口探测（只有最终选中的窗口才写缓存）。
    activate=False 用于探测（避免反复抢焦点/置顶）。"""
    try:
        _t = time.time()
        win = uia.ControlFromHandle(hwnd)
        _nvtrace('from-handle', _t, f'hwnd={hwnd} ok={win is not None}')
        if win is not None:
            bound = _activate_and_classify(win, known_cls, activate=activate)
            if bound and bound[0] is not None and cache:
                _LAST_HWND['hwnd'] = hwnd
                _LAST_HWND['cls'] = known_cls or ''
                _LAST_HWND['page'] = bound[1]
            return bound
    except Exception:
        pass
    return None


def invalidate_hwnd_cache():
    """剪映退出/重启/窗口重建后清空 HWND 缓存（避免 attach 到已死句柄）。"""
    _LAST_HWND['hwnd'] = 0
    _LAST_HWND['cls'] = ''
    _LAST_HWND['title'] = ''
    _LAST_HWND['page'] = None


def _select_best_native():
    """原生枚举所有剪映窗口 → 逐个判页 → edit 优先，其次 home。
    打开草稿会在**新窗口**打开编辑页，所以必须全量扫描而不能只认一个句柄。"""
    hits = enum_jianying_windows()
    _nvtrace('enum-windows', extra='; '.join(
        f'hwnd={h} cls={c} title={t!r}' for h, c, t in hits) or 'none')
    if not hits:
        return None, None
    best_edit = best_home = None
    for hwnd, cls, title in hits:
        _t = time.time()
        bound = _bind_uia_by_hwnd(hwnd, cls, cache=False, activate=False)
        _nvtrace('bind-candidate', _t,
                 f'hwnd={hwnd} page={bound[1] if bound else None}')
        if not bound or bound[0] is None:
            continue
        win, pt = bound
        if pt == 'edit' and best_edit is None:
            best_edit = (hwnd, cls, win, pt)
        elif pt == 'home' and best_home is None:
            best_home = (hwnd, cls, win, pt)
    chosen = best_edit or best_home
    if not chosen:
        # 所有窗口都判不出页（编辑页加载中）：先绑第一个可见窗口，page=None
        hwnd, cls, title = hits[0]
        ddebug(f"  [hwnd] {len(hits)} 个剪映窗口均判不出页（加载中）→ 绑定 hwnd={hwnd}")
        _t = time.time()
        _bound = _bind_uia_by_hwnd(hwnd, cls)
        _nvtrace('bind-first-loading', _t,
                 f'hwnd={hwnd} page={_bound[1] if _bound else None}')
        return _bound or (None, None)
    hwnd, cls, win, pt = chosen
    # 选中窗口后置前：记录真实激活结果（失败只告警，不影响选窗/判页）
    _t = time.time()
    jpd.activate_window(win, hwnd=hwnd, log=ddebug)
    _nvtrace('activate-selected', _t, f'hwnd={hwnd} page={pt}')
    _LAST_HWND['hwnd'] = hwnd
    _LAST_HWND['cls'] = cls
    _LAST_HWND['page'] = pt
    ddebug(f"  [hwnd] 选定窗口 hwnd={hwnd} cls={cls} page={pt}（候选 {len(hits)} 个）")
    return win, pt


# 枚举为空时的短等重枚举（切草稿会先销毁旧窗、后建新窗，中间有可见性空档）
_WINDOW_REAPPEAR_WAIT_S = 2.0
_WINDOW_REAPPEAR_STEP_S = 0.3


def _wait_jianying_window(timeout: float = _WINDOW_REAPPEAR_WAIT_S):
    """枚举为空时短等：每 300ms 重枚举一次，返回 (hits, pid_alive)。

    pid_alive=True 表示按剪映进程 pid 枚举到了不可见顶层窗口：实例还在，
    只是窗口尚未可见/标题未就绪 —— 这是瞬态，继续轮询即可，不是「没窗口」。
    """
    deadline = time.time() + max(0.0, float(timeout))
    pid_alive = False
    while True:
        hits = enum_jianying_windows()
        if hits:
            return hits, pid_alive
        try:
            pids = jpd.jianying_pids()
            if pids:
                pid_alive = pid_alive or any(
                    jl.window_pid(h) in pids and jpd.window_class_ok(c)
                    for h, c, _t in jpd.enum_top_windows(visible_only=False))
        except Exception:
            pass
        if time.time() >= deadline:
            return [], pid_alive
        time.sleep(_WINDOW_REAPPEAR_STEP_S)


def connect_jianying(retry=True, max_wait=60):
    """
    连接剪映窗口。返回 (window, page_type)
    page_type: 'edit' / 'home' / None

    过滤规则：只认 ClassName 以 HomePage_QMLTYPE / MainWindow_QMLTYPE / Jianying /
    Qt*QWindowIcon 开头的窗口（标题必须含「剪映」），排除 Chrome_WidgetWin_1 假窗口。
    """
    # ⓪ HWND 持久化恢复：句柄有效且能判页才复用（最快路径）
    _t_all = time.time()
    _t = time.time()
    cached = _try_reattach_cached_hwnd()
    _nvtrace('cache', _t, f'hit={bool(cached)} page={cached[1] if cached else None}')
    if cached:
        _nvtrace('connect-total', _t_all, f'page={cached[1]} via=cache')
        return cached

    # ① Win32 原生全量扫描（毫秒级）：枚举所有剪映窗口 → 判页 → edit 优先
    _t = time.time()
    _hits = enum_jianying_windows()
    win, pt = _select_best_native()
    _nvtrace('native', _t, f'hits={len(_hits)} page={pt}')
    if win is not None:
        _nvtrace('connect-total', _t_all, f'page={pt} via=native')
        return win, pt

    # ①b 枚举为空：先短等重枚举，不再直接走 UIA 兜底。
    # 打开草稿会「销毁首页窗口 → 再建编辑页窗口」，中间有 <1s 的可见性空档；
    # 实测此时 UIA 按名搜索固定 20.3s（exists=False），随后的
    # GetRootControl().GetChildren() 还要 22.0s，合计 40s+ 全是白等。
    _t = time.time()
    _hits2, _pid_seen = _wait_jianying_window()
    _nvtrace('wait-window', _t, f'hits={len(_hits2)} pid_alive={_pid_seen}')
    if _hits2:
        win, pt = _select_best_native()
        _nvtrace('native-retry', _t, f'hits={len(_hits2)} page={pt}')
        if win is not None:
            _nvtrace('connect-total', _t_all, f'page={pt} via=native-retry')
            return win, pt

    # 短等后仍无窗口：按 pid 能看到不可见窗口（_pid_seen=True）说明实例还在、
    # 窗口没建好，直接返回让调用方按自己的节奏再试；进程根本没在跑则走拉起。
    # 非标准类名的窗口由实例管理器里的按名兜底负责，不在这里用 20s 级 UIA 搜索。
    _nvtrace('uia-fallback', extra=f'skip pid_alive={_pid_seen}')
    if retry and not _pid_seen:
        dprint("未找到剪映窗口，尝试启动...")
        return launch_and_connect(max_wait=max_wait)
    _nvtrace('connect-total', _t_all, 'page=None')
    return None, None


# ================= 剪映可执行文件解析（版本强校验，实现已并入共用启动层） =================
# 5.9 是 UI 自动化唯一适配版本；本机若还装了新版（如 8.9/11.x），注册表命中
# 往往是新版 —— 解析结果必须校验 exe 文件版本，绝不静默拉起错误版本。
REQUIRED_JY_VERSION = jl.REQUIRED_JY_VERSION
_JY_EXE_NAME = jl.EXE_NAME
# 让剪映脱离调用方所在的作业对象：终端/父进程结束时不会把剪映连带回收
# （否则会留下 .locked / template.tmp 等残留，下次打开触发恢复提示）。
_BREAKAWAY_FROM_JOB = jl.BREAKAWAY_FROM_JOB


def _launch_flags(breakaway=True):
    """剪映启动参数：隐藏控制台窗口 +（默认）脱离当前作业（实现在共用层）。"""
    return jl.launch_flags(breakaway=breakaway)


def _exe_file_version(path):
    return jl.exe_file_version(path)


def _jy_version_of(exe_path):
    return jl.jianying_version_of(exe_path)


def _registry_jianying_exes():
    return jl.registry_jianying_exes()


def resolve_jianying_exe(required=REQUIRED_JY_VERSION):
    """解析剪映可执行文件并强制校验版本（实现在共用层，带来源清单）。"""
    return jl.resolve_jianying_exe(required, log_fn=dprint)


def _wmi_launch(exe_path):
    """用 WMI 在终端作业之外拉起剪映（实现在共用层，保留本函数供既有测试/调用方）。"""
    return jl.wmi_launch(exe_path, log_fn=dprint)


def launch_and_connect(exe_path=None, max_wait=60, retries=0, readiness='window'):
    """拉起/复用剪映并等到首页，返回已绑定的 (win, page)。

    统一入口：本函数不再自己拉起，直接转调 `launch_via_manager`
    （内部即 `JyInstance.ensure_for_export`）。原先的 readiness='window'
    "有窗口就算就绪"口径已废弃——它会把初始化中的半成品窗口当成可用实例，
    也是探针脚本绕过重试预算的来源。

    保留形参只为兼容既有调用方：
      max_wait  冷启动就绪墙钟（小于 120s 时按 120s 处理，避免冷启动被截断）
      retries   已失效（重拉预算统一在实例管理器的 LaunchBudget 里）
      readiness 已失效（就绪口径固定为「首页真能枚举出可交互控件」）
    """
    if readiness != 'home':
        dprint(f"  [launch] readiness={readiness!r} 已废弃，统一按首页可交互判就绪")
    return launch_via_manager(force_clean=False,
                              timeout=max(jl.HOME_READY_TIMEOUT_S, float(max_wait)),
                              exe_path=exe_path)



def launch_via_manager(readiness='home', force_clean=False, timeout=120.0,
                       exe_path=None):
    """准入冷启动：复用导出链的实例判定（`JyInstance.ensure_for_export`）。

    与 `launch_and_connect` 的区别：就绪口径固定为 home（首页真能枚举出可交互
    控件），复用/软关/宽限/干净重启全部由实例管理器判定，准入不再自己维护
    "窗口出现即就绪"的第二套口径。失败时原样抛出管理器异常，保留
    `[launch_failed:…]` / `[window_missing]` / `[window_activate_timeout]` 标记，
    供失败分类与台账使用。

    返回 `_activate_and_classify` 的 `(win, page)`。
    """
    if readiness != 'home':
        raise ValueError(f"准入只支持 readiness='home'（收到 {readiness!r}）")
    exe = exe_path or resolve_jianying_exe()
    mgr = jy_instance.JyInstance(find_exe=lambda: exe, log=dprint)
    mgr.ensure_for_export(force_clean=force_clean, timeout=timeout, entry='admit')
    win = mgr.backend.rebind_window()
    if win is None:
        raise RuntimeError('[window_missing] 实例已就绪但绑定主窗口失败')
    return _activate_and_classify(win)


_PAGE_FEATS = tuple(jpd.PAGE_FEATS)


def _detect_page(win):
    """按 Description 特征判页（唯一实现在 jy_page_detect.detect_page）。

    首页与编辑页标题都叫「剪映专业版」，Qt 通用窗口类名也判不出页；
    特征：MainTimeLineRoot/VESettingPanel → edit，HomePageDraftTitle → home。
    """
    return jpd.detect_page(win)


# ================= S3-A2：窗口放置策略（参数化） =================
# primary（默认，向后兼容= S0 放置补丁行为）/ keep（不挪动）/
# match-calibration（未在"已有 calibration 的屏"上则挪过去）/
# target（挪到指定屏，配合 set_screen_policy 的 target：primary|secondary|<index>）
_SCREEN_POLICY = {'policy': 'primary', 'target': None}


def set_screen_policy(policy='primary', target=None):
    """设置窗口放置策略。必须在 connect_jianying 之前调用（每次窗口绑定都会校验）。"""
    _SCREEN_POLICY['policy'] = policy
    _SCREEN_POLICY['target'] = target
    ddebug(f'  [窗口放置] 策略={policy} target={target}')


def get_screen_policy():
    return dict(_SCREEN_POLICY)


def _enum_monitors():
    """枚举显示器 → [{'hmon','rect','primary','size'}]，primary 优先、再按 x 排序。"""
    from ctypes import wintypes
    user32 = ctypes.windll.user32

    class _RECT(ctypes.Structure):
        _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                    ('right', wintypes.LONG), ('bottom', wintypes.LONG)]

    class _MI(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', _RECT),
                    ('rcWork', _RECT), ('dwFlags', wintypes.DWORD)]

    out = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
        ctypes.POINTER(_RECT), wintypes.LPARAM)

    def _cb(hmon, hdc, lprect, lp):
        mi = _MI()
        mi.cbSize = ctypes.sizeof(_MI)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            out.append({'hmon': int(hmon),
                        'rect': (r.left, r.top, r.right, r.bottom),
                        'primary': bool(mi.dwFlags & 1),
                        'size': (r.right - r.left, r.bottom - r.top)})
        return True

    cb = MONITORENUMPROC(_cb)
    # 防御：windll.user32 是进程内共享缓存，先重置 EnumDisplayMonitors.argtypes
    # 为本模块回调类型，避免被其他模块先前设置污染后抛
    # "expected WinFunctionType instance instead of WinFunctionType"。
    user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(_RECT),
                                           MONITORENUMPROC, wintypes.LPARAM]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL
    user32.EnumDisplayMonitors(None, None, cb, 0)
    out.sort(key=lambda m: (not m['primary'], m['rect'][0]))
    return out


def _resolve_target_monitor(target, monitors):
    """target: 'primary' | 'secondary' | <int index（primary-first, x 排序）>"""
    if not monitors:
        return None
    if target in (None, 'primary'):
        return next((m for m in monitors if m['primary']), monitors[0])
    if target == 'secondary':
        return next((m for m in monitors if not m['primary']), None)
    try:
        return monitors[int(target)]
    except Exception:
        return None


def _calibration_screens():
    """已有 calibration 的屏分辨率 [(w,h)]（直接读 JSON，避免 ui_core↔ui_calibration 循环依赖）。"""
    import glob
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'calibrations')
    sizes = []
    for p in glob.glob(os.path.join(d, '*.json')):
        try:
            with open(p, encoding='utf-8') as f:
                sc = (json.load(f).get('env') or {}).get('screen')
            if sc and len(sc) == 2:
                sizes.append((int(sc[0]), int(sc[1])))
        except Exception:
            continue
    return sizes


def _window_monitor(win, monitors):
    """窗口当前所在显示器（与 env_fingerprint 同口径：MONITOR_DEFAULTTONEAREST）。"""
    hwnd = win.NativeWindowHandle
    if not hwnd:
        return None
    hmon = ctypes.windll.user32.MonitorFromWindow(hwnd, 2)
    for m in monitors:
        if m['hmon'] == int(hmon):
            return m
    return None


def _move_window_to_monitor(win, mon, label):
    """整窗挪到目标显示器原点并最大化（SWP_NOSIZE|SWP_NOZORDER|SWP_SHOWWINDOW + SW_MAXIMIZE）。"""
    hwnd = win.NativeWindowHandle
    user32 = ctypes.windll.user32
    user32.SetWindowPos(hwnd, 0, mon['rect'][0], mon['rect'][1], 0, 0,
                        0x0001 | 0x0004 | 0x0040)
    user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE（pipeline 全屏基准态）
    time.sleep(0.5)
    msg = f"[窗口放置] 窗口已移至{label}({mon['rect'][0]},{mon['rect'][1]}) 并最大化"
    print(f'[*]   {msg}', flush=True)
    op_event('placement', f'窗口移至{label}',
             to=f"{mon['rect'][0]},{mon['rect'][1]}")


def _ensure_window_placement(win):
    """按 _SCREEN_POLICY 保证剪映窗口位于目标屏（calibration 绝对坐标为屏坐标系）。

    实测（2026-11）：剪映不持久化窗口位置，新窗口跟随光标所在屏；
    且打开草稿会新建顶层窗口（首页窗口销毁）——因此必须在每次窗口绑定时校验，
    而非启动后挪一次。判定口径与 ui_calibration.env_fingerprint 一致：
    MonitorFromWindow(MONITOR_DEFAULTTONEAREST) + GetMonitorInfoW。
    注意：不用 Win+Shift+←（实测三次全部无效）。"""
    try:
        policy = _SCREEN_POLICY['policy']
        if policy == 'keep':
            ddebug('  [窗口放置] 策略=keep，不挪动')
            return
        monitors = _enum_monitors()
        cur = _window_monitor(win, monitors)
        if cur is None:
            return

        if policy == 'target':
            mon = _resolve_target_monitor(_SCREEN_POLICY['target'], monitors)
            label = f"目标屏[{_SCREEN_POLICY['target']}]"
        elif policy == 'match-calibration':
            sizes = _calibration_screens()
            if cur['size'] in sizes:
                ddebug(f'  [窗口放置] 已在校准屏 {cur["size"]}')
                return
            mon = next((m for m in monitors if m['size'] in sizes), None)
            if mon is None:
                ddebug(f'  [窗口放置] 无校准屏可匹配 {sizes}，回落主屏')
                mon = next((m for m in monitors if m['primary']), None)
            label = f'校准屏{mon["size"] if mon else "?"}'
        else:  # primary（默认）
            mon = next((m for m in monitors if m['primary']), None)
            label = '主屏'

        if mon is None or mon is cur:
            ddebug(f'  [窗口放置] 已在{label}')
            return
        from_rect = cur['rect']
        _move_window_to_monitor(win, mon, label)
        ddebug(f'  [窗口放置] 从({from_rect[0]},{from_rect[1]})移出')
    except Exception as e:
        dprint(f'  [窗口放置] 校验/移动失败: {e}')   # 失败才保留 dprint


def ensure_window_geometry(win, strict=False):
    """标准化剪映窗口几何：最大化 + 客户区尺寸与 calibration 对齐。

    calibration 里所有坐标（main_ymid / eye / ymid…）都是**绝对像素**，
    窗口客户区一旦不是录制时的尺寸，整条链路就会错位。这里在每次窗口
    绑定时强制最大化并核对尺寸：
      - strict=False：只自动修复 + 告警（运行期每次绑定窗口用）
      - strict=True ：尺寸仍不符则中止（初检用，避免带错坐标跑完整条链路）
    返回 (ok, message)。
    """
    try:
        import ctypes
        from ctypes import wintypes
        import ui_calibration
    except Exception as e:
        return True, f'窗口几何校验跳过（依赖不可用: {e}）'
    calib = ui_calibration.load_calibration(win)
    if not calib:
        return True, '窗口几何校验跳过（无匹配 calibration，由初检负责阻断）'
    want = (calib.get('env') or {}).get('fullscreen_rect')
    tol = int((calib.get('env') or {}).get('rect_tolerance') or 5)
    if not want or len(want) != 4:
        return True, '窗口几何校验跳过（calibration 未记录 fullscreen_rect）'
    ww, wh = want[2] - want[0], want[3] - want[1]
    try:
        hwnd = win.NativeWindowHandle
        user32 = ctypes.windll.user32
        SW_MAXIMIZE = 3
        if not user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
            time.sleep(0.4)

        class _RECT(ctypes.Structure):
            _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                        ('right', wintypes.LONG), ('bottom', wintypes.LONG)]
        rc = _RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        cw, ch = rc.right - rc.left, rc.bottom - rc.top
    except Exception as e:
        return True, f'窗口几何校验跳过（Win32 调用失败: {e}）'
    if abs(cw - ww) <= tol and abs(ch - wh) <= tol:
        ddebug(f'  [窗口几何] 客户区 {cw}x{ch} 与校准一致')
        return True, f'窗口 {cw}x{ch} 与校准一致'
    msg = (f'窗口尺寸与校准不符：实际客户区 {cw}x{ch}，期望 {ww}x{wh}'
           f'（容差 {tol}px）；请把剪映窗口最大化后重试，'
           f'或环境确实变了则重跑准入校准')
    dprint(f'  [窗口几何] ⚠️ {msg}')
    if strict:
        return False, msg
    return False, msg


def _activate_and_classify(win, known_cls=None, activate=True):
    _t_act = _t_page = None
    if activate:
        # 激活是独立动作：记录图标化/前台窗口/SetActive/SetForegroundWindow 的真实
        # 结果，失败只告警（日志 [activate] … [warn]），不影响下面的判页与成败。
        _t_act = time.time()
        jpd.activate_window(win, log=dprint)
        _ensure_window_placement(win)
        try:
            ensure_window_geometry(win)   # 自动最大化；不符只告警，初检会严格阻断
        except Exception as _ge:
            dprint(f'  [窗口几何] 校验异常（忽略）: {_ge}')
        _nvtrace('activate', _t_act, f'hwnd={getattr(win, "NativeWindowHandle", 0)}')

    # 判页统一走 jy_page_detect（Description 特征优先，类名仅兜底提示）
    cls = known_cls or (getattr(win, "ClassName", "") or "")
    _t_page = time.time()
    pt = jpd.detect_page(win, known_cls=cls)
    _nvtrace('detect-page', _t_page, f'page={pt} cls={cls!r}')
    return win, pt


def ensure_maximized(win):
    """
    确保剪映窗口最大化（比例坐标定位的前提，每次进编辑页都应调用）。
    最大化后窗口矩形变化，返回重绑后的新窗口对象。
    注意：不做跨屏移动——所有坐标均已按窗口矩形相对计算，副屏负坐标也能正常工作。
    """
    try:
        if win.IsMaximized():
            return win
    except Exception:
        pass
    try:
        win.Maximize()
        time.sleep(0.8)
    except Exception:
        try:
            import pyautogui
            win.SetActive()
            time.sleep(0.3)
            pyautogui.hotkey('win', 'up')
            time.sleep(0.8)
        except Exception:
            pass
    new_win, _ = connect_jianying(retry=False)
    return new_win if new_win else win


# ================= PopupRouter 弹窗路由（e2e DialogRouter 简化版）=================

class PopupRouter:
    """弹窗路由器：按注册顺序匹配 → 处理 → 重新扫描，直到没有可处理弹窗。

    handler = (name, match_fn, handle_fn)：
      match_fn(dlg) -> bool   该窗口是否属于这个弹窗
      handle_fn(dlg) -> bool  处理动作（True=已处理，继续扫描）
    """

    def __init__(self, handlers=None):
        self._handlers = list(handlers or [])

    def register(self, name, match, handle):
        self._handlers.append((name, match, handle))
        return self

    def _find_dialog(self, title):
        try:
            dlg = uia.WindowControl(searchDepth=1, Name=title)
            return dlg if dlg.Exists(0) else None
        except Exception:
            return None

    def handle_all(self, max_rounds=5):
        """扫描并处理所有已注册弹窗，返回已处理名称列表。"""
        handled = []
        for _ in range(max_rounds):
            hit = None
            for name, match, handle in self._handlers:
                dlg = self._find_dialog(name)
                if dlg and match(dlg):
                    hit = (name, dlg, handle)
                    break
            if not hit:
                break
            name, dlg, handle = hit
            try:
                if not handle(dlg):
                    break
                handled.append(name)
                dprint(f"  弹窗已处理: {name}")
                time.sleep(0.3)
            except Exception as e:
                dprint(f"  弹窗处理失败 {name}: {e}")
                break
        return handled


def _make_button_handler(text):
    """生成「点某个按钮，找不到就 Esc」的 handler。"""
    def _handle(dlg):
        for finder in (lambda: dlg.ButtonControl(searchDepth=3, Name=text),
                       lambda: dlg.TextControl(searchDepth=3, Name=text)):
            try:
                c = finder()
                if c.Exists(0):
                    c.Click(simulateMove=False)
                    return True
            except Exception:
                continue
        try:
            dlg.SendKeys('{Esc}')
            return True
        except Exception:
            return False
    return _handle


def default_popup_router() -> PopupRouter:
    """剪映常见干扰弹窗默认路由表。"""
    r = PopupRouter()
    for title, btn in (('环境检测', '确定'), ('链接媒体', '取消'),
                       ('提示', '确定'), ('更新', '以后再说')):
        r.register(title, lambda dlg: True, _make_button_handler(btn))
    return r


def dismiss_blocking_dialogs(win=None):
    """关闭剪映顶部常见干扰弹窗（PopupRouter 驱动，路由表可扩展）。"""
    return default_popup_router().handle_all()


# ================= Description 定位 =================
def _find_nodes_by_desc(win, desc_substr, max_depth=15, results=None):
    """递归收集所有 FullDescription 包含子串的节点"""
    if results is None:
        results = []
    target = desc_substr.lower()

    def recurse(ctrl, depth):
        if depth > max_depth:
            return
        if target in _ctrl_desc(ctrl):
            results.append(ctrl)
        try:
            for child in ctrl.GetChildren():
                recurse(child, depth + 1)
        except Exception:
            pass

    recurse(win, 0)
    return results


def click_desc(win, desc_substr, timeout=10, simulate_move=False):
    """
    按 FullDescription 子串定位并点击。
    返回 True=成功，False=失败。
    优先点目标节点本身；失败时尝试点其父容器（UI 经常把事件绑在父层）。
    """
    end_t = time.time() + timeout
    while time.time() < end_t:
        nodes = _find_nodes_by_desc(win, desc_substr)
        if nodes:
            for node in nodes:
                # 方案 A: 点自己
                try:
                    node.Click(simulateMove=simulate_move)
                    return True
                except Exception:
                    pass
                # 方案 B: 点父容器
                try:
                    parent = node.GetParentControl()
                    if parent:
                        parent.Click(simulateMove=simulate_move)
                        return True
                except Exception:
                    pass
        time.sleep(0.3)
    return False


def wait_for_desc(win, desc_substr, appear=True, timeout=30, poll=0.5):
    """轮询等待 Description 出现/消失（用 poll_until / wait_until_absent 实现）。
    appear=True: 等出现 → 找到节点返回
    appear=False: 等消失 → 返回 True
    """
    def _check():
        nodes = _find_nodes_by_desc(win, desc_substr)
        if appear:
            return nodes[0] if nodes else None
        return not nodes  # True = 已经消失

    if appear:
        return poll_until(_check, timeout_s=timeout, interval_s=poll,
                          description=f'Desc 出现: {desc_substr}')
    else:
        ok = wait_until_absent(lambda: bool(_find_nodes_by_desc(win, desc_substr)),
                               timeout_s=timeout, description=f'Desc 消失: {desc_substr}')
        return ok or None  # True → True, False → None 保持原有返回值语义


# ================= 比例坐标点击 =================
def click_ratio(rect, rx, ry, simulate_move=True):
    """
    在给定矩形内按比例坐标点击 (0~1)。
    rect = (left, top, right, bottom)
    rx, ry = 0.5 表示中心
    """
    if not rect:
        raise ValueError("rect 为空")
    x = rect[0] + int((rect[2] - rect[0]) * rx)
    y = rect[1] + int((rect[3] - rect[1]) * ry)
    return click_abs(x, y, simulate_move)


def click_abs(x, y, simulate_move=True):
    try:
        if simulate_move:
            import pyautogui
            pyautogui.click(x, y)
        else:
            # uiautomation 的 Click(simulateMove=False) 是 SendInput
            pass
        return True
    except Exception:
        # 兜底：uiautomation Click
        return False


def get_panel_rect(win, desc_substr=None, fallback_ratio=(0.60, 0.55, 0.98, 0.98)):
    """
    取剪映右侧属性面板的矩形（绝对坐标）。
    优先按 Description 找面板容器；找不到则用窗口内比例估算。
    """
    # 方案 A: 直接找面板 Tab 所在控件取矩形
    if desc_substr:
        nodes = _find_nodes_by_desc(win, desc_substr)
        for n in nodes:
            rect = _ctrl_rect(n)
            if rect:
                return rect

    # 方案 B: 估算——右侧 38% 区域
    try:
        wr = win.BoundingRectangle
        # S5.5：四元组必须解到四个变量（旧代码 `ww, wh = 四元组` 必抛 ValueError，
        # 被本层 except 吞掉 → 兜底恒为 None，调用方只能吃 None 再自行兜底）
        wl, wt, wright, wbottom = int(wr.left), int(wr.top), int(wr.right), int(wr.bottom)
        wr_w = wright - wl
        wr_h = wbottom - wt
        left = wl + int(wr_w * fallback_ratio[0])
        top = wt + int(wr_h * fallback_ratio[1])
        right = wl + int(wr_w * fallback_ratio[2])
        bottom = wt + int(wr_h * fallback_ratio[3])
        return (left, top, right, bottom)
    except Exception:
        return None


def get_timeline_rect(win):
    """取时间线区域矩形"""
    nodes = _find_nodes_by_desc(win, "maintimelineroot")
    for n in nodes:
        rect = _ctrl_rect(n)
        if rect:
            return rect
    return None


def get_window_rect(win):
    try:
        r = win.BoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return None


# DPI_AWARENESS_CONTEXT_*（Win10 1703+）
_DPI_CTX_UNAWARE = -1
_DPI_CTX_PER_MONITOR_V2 = -4


def ui_content_scale(win=None):
    """窗口内容缩放比 = 物理尺寸 / 逻辑尺寸（实测，不依赖 monitor dpi_scale）。

    做法：同一 hwnd 在「PerMonitorV2」与「Unaware」两个**线程** DPI 上下文里各读一次
    GetWindowRect——前者是物理像素，后者是系统虚拟化后的逻辑像素，比值即窗口的实际
    渲染缩放（100%=1.0，150%=1.5）。只改当前线程，读完立刻还原。

    为什么不用 monitor dpi_scale：DPI 虚拟化下屏幕尺寸会被读成逻辑值（历史上出现过
    2560×1440 被当成 3840×2160），而窗口自身两读的比值不受这条链影响。

    返回 (scale, source)；测不到或两次读数自相矛盾 → (None, 原因)。
    调用方拿到 None 必须显式处理（报"不可测"或显式标记降级），不许用猜测系数。
    """
    if win is None:
        return None, 'no_window'
    try:
        hwnd = win.NativeWindowHandle
    except Exception:
        return None, 'no_hwnd'
    if not hwnd:
        return None, 'hwnd=0'

    u32 = ctypes.windll.user32
    if not hasattr(u32, 'SetThreadDpiAwarenessContext'):
        return None, 'no_SetThreadDpiAwarenessContext'

    class _R(ctypes.Structure):
        _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                    ('right', ctypes.c_long), ('bottom', ctypes.c_long)]

    def _read():
        r = _R()
        if not u32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r)):
            return None
        return (r.right - r.left, r.bottom - r.top)

    def _in_ctx(ctx):
        prev = u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(ctx))
        try:
            return _read()
        finally:
            if prev:
                u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(prev))

    phys = _in_ctx(_DPI_CTX_PER_MONITOR_V2)
    logi = _in_ctx(_DPI_CTX_UNAWARE)
    if not phys or not logi or logi[0] <= 0 or logi[1] <= 0:
        return None, f'GetWindowRect_failed phys={phys} logical={logi}'
    sx = phys[0] / float(logi[0])
    sy = phys[1] / float(logi[1])
    if abs(sx - sy) > 0.02:
        return None, f'w/h_inconsistent {sx:.3f}/{sy:.3f}'
    if not (0.5 <= sx <= 4.0):
        return None, f'out_of_range {sx:.3f}'
    return sx, f'win_ratio phys={phys} logical={logi}'


# ================= 键盘 =================
def send_keys(win, keys):
    """向窗口发送按键（SendKeys 格式：^=Ctrl, +=Shift, %=Alt）"""
    try:
        win.SendKeys(keys)
        return True
    except Exception:
        return False


# ================= 窗口最大化前提（准入）：所有操作都在最大化窗口下执行 =================
def _is_zoomed(hwnd):
    """IsZoomed：窗口当前是否最大化。句柄无效/调用失败一律返回 False。"""
    try:
        return bool(ctypes.windll.user32.IsZoomed(int(hwnd)))
    except Exception:
        return False


def _maximize_hwnd(hwnd):
    """SW_MAXIMIZE 恢复最大化。

    **不用 SW_RESTORE(9)**：它的语义是"按还原尺寸显示"，对最大化窗口就是取消最大化
    （2026-11-15 准入事故根因：2560×1368 最大化 → 1920×1080 居中）。
    """
    try:
        ctypes.windll.user32.ShowWindow(int(hwnd), 3)   # SW_MAXIMIZE
        return _is_zoomed(hwnd)
    except Exception:
        return False


def require_maximized(win, expect_rect=None):
    """把"最大化"当断言而不是假设（准入前提）。

    已最大化 → 完全不碰窗口状态；未最大化（被最小化/被还原）→ SW_MAXIMIZE 恢复，
    再复测 IsZoomed 与窗口 rect。返回 (ok, rect, fixed)：
      ok=False  恢复后仍非最大化，或恢复后 rect 与 expect_rect 不一致
                → 调用方必须中止（此前按旧 rect 算出的坐标已失配）
    """
    try:
        hwnd = int(getattr(win, 'NativeWindowHandle', 0) or 0)
    except Exception:
        hwnd = 0
    rect = get_window_rect(win)
    if not hwnd:
        dprint("  ⚠️ 最大化断言：拿不到窗口句柄，按当前 rect 继续（不可测）")
        return True, rect, False
    if _is_zoomed(hwnd):
        return True, rect, False
    dprint(f"  ⚠️ 最大化断言：窗口未最大化（IsZoomed=0, rect={rect}）→ SW_MAXIMIZE 恢复")
    try:
        op_event('window', '窗口未最大化，恢复为最大化', before=list(rect) if rect else None)
    except Exception:
        pass
    _maximize_hwnd(hwnd)
    time.sleep(0.5)
    rect2 = get_window_rect(win)
    if not _is_zoomed(hwnd):
        dprint(f"  ⛔ 最大化断言失败：SW_MAXIMIZE 后 IsZoomed 仍为 0（rect={rect2}），中止")
        return False, rect2, True
    if expect_rect is not None and tuple(expect_rect) != tuple(rect2):
        dprint(f"  ⛔ 最大化断言：恢复后 rect {rect2} 与预期 {tuple(expect_rect)} 不一致，"
               f"此前坐标已失配，中止")
        return False, rect2, True
    dprint(f"  ✅ 最大化已恢复：rect {rect}→{rect2}")
    return True, rect2, True


def ensure_keyboard_focus(win=None):
    """把**键盘焦点**（不是"窗口置前"）强制落到剪映窗口，并复核 hwndFocus 归属。

    实测过这种态：GetForegroundWindow 已经是剪映，但键盘焦点在桌面
    （UIA 焦点控件 = PaneControl '桌面 1'）。此时鼠标点击照常生效，
    Home / Ctrl+A / Ctrl+Shift+S 全部被丢弃（2026-11-15 准入实测：只有点中的
    那 1 段是选中态、播放头停在 End 位置）。所以"窗口在前台"不能当键能用的证据，
    必须用 GetGUIThreadInfo 的 hwndFocus 复核它属于剪映进程。
    返回 True = 复核通过（键可以正常送达）。
    """
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    if win is None:
        win, _page = connect_jianying(retry=False)
    if not win:
        dprint("  ❌ 键盘焦点守卫：找不到剪映窗口")
        return False
    try:
        hwnd = int(getattr(win, 'NativeWindowHandle', 0) or 0)
    except Exception:
        hwnd = 0
    if not hwnd:
        dprint("  ❌ 键盘焦点守卫：拿不到剪映窗口句柄")
        return False

    def _focus_owner():
        """返回 (hwndFocus, 是否属于剪映进程)。"""
        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [('cbSize', wintypes.DWORD), ('flags', wintypes.DWORD),
                        ('hwndActive', wintypes.HWND), ('hwndFocus', wintypes.HWND),
                        ('hwndCapture', wintypes.HWND), ('hwndMenuOwner', wintypes.HWND),
                        ('hwndMoveSize', wintypes.HWND), ('hwndCaret', wintypes.HWND),
                        ('rcCaret', wintypes.RECT)]
        gti = GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(GUITHREADINFO)
        tid = u.GetWindowThreadProcessId(hwnd, None)
        if not u.GetGUIThreadInfo(tid, ctypes.byref(gti)) or not gti.hwndFocus:
            return 0, False
        fpid = wintypes.DWORD()
        u.GetWindowThreadProcessId(gti.hwndFocus, ctypes.byref(fpid))
        jpid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(jpid))
        return int(gti.hwndFocus), fpid.value == jpid.value

    fhwnd, ok = _focus_owner()
    if not ok:
        try:
            if u.GetForegroundWindow() != hwnd:
                u.SetForegroundWindow(hwnd)
        except Exception:
            pass
        try:
            win.SetActive()
        except Exception:
            pass
        try:
            win.SetFocus()
        except Exception:
            pass
        time.sleep(0.2)
        fhwnd, ok = _focus_owner()
    if not ok:
        # 前台锁（SetForegroundWindow 被系统拒绝）的标准绕法：
        # 先 Alt 轻点解除前台锁，再走 AttachThreadInput 把输入队列挂到当前线程。
        k32 = ctypes.windll.kernel32
        for _ in range(2):
            try:
                u.keybd_event(0x12, 0, 0, 0)
                u.keybd_event(0x12, 0, 2, 0)
                time.sleep(0.15)
                # 只在"没最大化"时恢复最大化；已最大化则完全不碰窗口状态。
                # 不能用 SW_RESTORE(9)：它会把最大化窗口按还原尺寸显示=取消最大化。
                if not _is_zoomed(hwnd):
                    u.ShowWindow(hwnd, 3)      # SW_MAXIMIZE
                u.BringWindowToTop(hwnd)
                u.SetForegroundWindow(hwnd)
                fg = u.GetForegroundWindow()
                cur = k32.GetCurrentThreadId()
                fg_tid = u.GetWindowThreadProcessId(fg, None)
                if fg_tid and fg_tid != cur:
                    u.AttachThreadInput(cur, fg_tid, True)
                u.SetForegroundWindow(hwnd)
                u.SetActiveWindow(hwnd)
                u.SetFocus(hwnd)
                if fg_tid and fg_tid != cur:
                    u.AttachThreadInput(cur, fg_tid, False)
                try:
                    u.SwitchToThisWindow(hwnd, True)
                except Exception:
                    pass
            except Exception:
                pass
            time.sleep(0.3)
            fhwnd, ok = _focus_owner()
            if ok:
                break
    dprint(f"  ⌨️ 键盘焦点守卫: hwndFocus={fhwnd} 属于剪映进程={ok}")
    return ok


_TC_RE = re.compile(
    r'^\s*(\d{2})\s*[:：;]\s*(\d{2})\s*[:：;]\s*(\d{2})(?:\s*[:：;]\s*(\d{2}))?\s*$')


def _read_playhead_timecode(win):
    """读播放器控制条左下的「当前时间码」（紧挨着右侧那个是总时长，取最左的）。

    返回 (原始文本, 纯数字串, 错误说明)；读不到时前两项为 None/''。
    """
    reg = (0, 0, 0, 0)
    try:
        from ocr_locate import _ocr_window
        _wl, _wt, _ww, _wh = get_window_rect(win)
        # 播放器控制条（当前时间 / 总时长）在预览区左下，按窗口比例取，避免分辨率耦合
        reg = (int(_ww * 0.395), int(_wh * 0.470), int(_ww * 0.620), int(_wh * 0.570))
        items = _ocr_window(win, region=reg)
    except Exception as e:
        return None, '', f'OCR 异常 {type(e).__name__}: {e}'
    cand = []
    for text, (cx, _cy), _score, _box in items:
        m = _TC_RE.match(str(text))
        if not m:
            continue
        cand.append((cx, str(text).strip(), ''.join(g for g in m.groups() if g)))
    if not cand:
        texts = [str(t) for t, *_ in items]
        return None, '', f'区域 x[{reg[0]},{reg[2]}] y[{reg[1]},{reg[3]}] 未识别到时间码（OCR={texts}）'
    cand.sort(key=lambda c: c[0])
    return cand[0][1], cand[0][2], ''


def _verify_home_timecode(win, retries=2):
    """读时间码验证 Home 是否生效（分层早停 + 严格校验，不拼接多次结果）。

    2026-12-01 实测：OCR 偶尔读到首页文案/噪声而非时间码（窗口切页瞬态或
    弹层覆盖），单次"未识别"就按不确定=不通过中止整条 pipeline 过于脆弱。

    判定三态：
      • 'zero'    —— 读到全零时间码（≥6 位全 0）→ Home 确认，立即返回。
      • 'nonzero' —— 读到合法但非零时间码 → Home 未生效，**硬失败，不重试**
                     （它不会自己变回零，重试只会放大噪声，参考 246078 教训）。
      • 'uncertain' —— 没匹配到任何时间码（OCR 噪声/首页文案）→ 重试 retries 次，
                       每次间隔 0.4s；耗尽仍无匹配才返回，交由调用方用白描边
                       证据降级判定。
    返回 (kind, info)。
    """
    last_info = ''
    for attempt in range(retries + 1):
        tc_text, tc_digits, tc_err = _read_playhead_timecode(win)
        if tc_digits and len(tc_digits) >= 6:
            if set(tc_digits) == {'0'}:
                return 'zero', tc_text or tc_digits
            return 'nonzero', tc_text or tc_digits
        last_info = tc_err or tc_text or '未识别到时间码'
        if attempt < retries:
            time.sleep(0.4)
    return 'uncertain', last_info


def _main_outline_segments(win, ymid, half_h=40):
    """数主轨片段的白描边 → (段数, 竖线 x 列表, 失败原因)。

    口径（2026-11-15 用 2560×1368 实测截图校准）：选中片段有白色竖边框；
    在主轨条带 ymid±40 内，某列 ≥55% 高度是近白色（min(R,G,B) ≥ 200）即一条白边线，
    相邻列合并成一条。主轨是连续选中，线数 = 段数 + 1。
    实测：Ctrl+A 全选 → 6 条线（5 段）；只选中第 01 集 → 2 条线（1 段）。
    """
    import numpy as np
    tr = _find_timeline_rect(win)
    if not tr:
        return None, [], '取不到时间线矩形'
    _wl, _wt, ww, _wh = get_window_rect(win)
    y0, y1 = int(ymid) - int(half_h), int(ymid) + int(half_h) + 1
    x0 = int(tr[0]) + int(0.075 * ww)      # 跳过轨道头图标列，保留第一段左边框
    x1 = int(tr[2]) - 4
    try:
        img = np.array(capture_region(x0, y0, max(1, x1 - x0), max(1, y1 - y0)))
    except Exception as e:
        return None, [], f'条带截图失败 {type(e).__name__}: {e}'
    if img.ndim != 3 or img.shape[2] < 3:
        return None, [], f'条带截图通道异常 shape={tuple(img.shape)}'
    band = img[:, :, :3].astype(int)
    white = band.min(axis=2) >= 200
    need = int(round(band.shape[0] * 0.55))
    cols = [x for x in range(band.shape[1]) if int(white[:, x].sum()) >= need]
    lines = []
    for x in cols:
        if lines and x - lines[-1][1] <= 2:
            lines[-1][1] = x
        else:
            lines.append([x, x])
    xs = [x0 + (a + b) // 2 for a, b in lines]
    return max(0, len(lines) - 1), xs, ''


def _outline_covers_view(win, line_xs):
    """白描边线是否铺满可视时间线宽度（缩放漏数兜底的判据之一）。

    返回 (是否铺满, 说明)。口径与 _main_outline_segments 一致：
    截图区 x ∈ [tr0 + 0.075*ww, tr2 - 4]。Ctrl+A 生效会让描边覆盖整轨；
    若只选中开头几段，白线只会聚在左端，跨度比例明显偏低。

    ⚠️ 此函数已**降级为辅助日志**，不再作为放行判据使用。2026-12-01 两次
    失败（b514c-j01/j02）显示：整轨短于可视区时白线只到 74%，被判成
    "未铺满"，实则完整全选。新判据见 _borders_hug_content。
    """
    try:
        tr = _find_timeline_rect(win)
        if not tr:
            return False, '取不到时间线矩形'
        _wl, _wt, ww, _wh = get_window_rect(win)
        x0 = int(tr[0]) + int(0.075 * ww)
        x1 = int(tr[2]) - 4
        view_w = x1 - x0
        if view_w <= 0 or len(line_xs) < 2:
            return False, f'可视区异常 view_w={view_w} 或白线不足'
        lo, hi = min(line_xs), max(line_xs)
        ratio = (hi - lo) / view_w
        ok = ratio >= 0.80
        return ok, f'白线跨度 {hi - lo}/{view_w}={ratio:.0%}'
    except Exception as e:
        return False, f'判定异常 {type(e).__name__}: {e}'


def _main_track_content_bounds(win, ymid, half_h=40):
    """测主轨条带里"有素材"的左右端点（未选中态截图，Ctrl+A 之前调用）。

    思路：未选中时轨道底是均匀深灰（实测极差=4、亮度中位数 50.3），素材缩略图
    既有色彩离散（极差 >40）也更亮（80~190）。按列判「极差 ≥24 或 亮度中位数
    ≥65」= 有素材，再按 ≤24px 间隙聚成区段，取**最右且宽 ≥40px** 的区段作为
    cx0/cx1，并返回全部宽 ≥40px 的区段供漏选判定。
    返回 (cx0, cx1, 说明, segs)，cx0/cx1/segs 均为绝对屏幕坐标（px）。
    退化时返回 (None, None, 原因, None)。

    设计约束：
      - 必须在 Ctrl+A **之前**截屏（选中后轨道底变高亮条，离散度基准漂移）；
      - 与 _main_outline_segments 用**同一条带坐标**（x0 = tr0+0.075*ww，
        x1 = tr2-4，ymid±half_h），避免两套口径对不齐；
      - **cx0 不可信**：x0 落在轨道头图标列（锁定/眼睛图标在深底上极差同样很高），
        实测 cx0 恒偏左 ~49px。调用方只应使用 cx1；
      - 取"最右可信段"而不是"最长段"：暗场缩略图列会把素材切成多段，
        实测最长段会停在素材中间（1482），而最右可信段才是真实右端（1970）；
      - 条带最右缘重绘假命中只有 5 列宽，被 ≥40px 门槛滤掉（它会把右端拉到 2536）；
      - 素材未填满视图时，最右可信段可能是视图右端的固定 UI 元素（实测 40px 恰好
        过门槛）。这里不做剔除（按宽度比例剔试过，会误杀真实右端），改由
        _borders_hug_content 用「白线右端以右是否还有宽 ≥100px 的素材段」判定。
    """
    import numpy as np
    tr = _find_timeline_rect(win)
    if not tr:
        return None, None, '取不到时间线矩形', None
    _wl, _wt, ww, _wh = get_window_rect(win)
    y0, y1 = int(ymid) - int(half_h), int(ymid) + int(half_h) + 1
    x0 = int(tr[0]) + int(0.075 * ww)
    x1 = int(tr[2]) - 4
    time.sleep(0.2)   # 窗口刚最大化/切换草稿后 QML 可能仍在重绘，等一拍再截
    try:
        img = np.array(capture_region(x0, y0, max(1, x1 - x0), max(1, y1 - y0)))
    except Exception as e:
        return None, None, f'条带截图失败 {type(e).__name__}: {e}', None
    if img.ndim != 3 or img.shape[2] < 3:
        return None, None, f'条带截图通道异常 shape={tuple(img.shape)}', None
    band = img[:, :, :3].astype(int)
    # 列判据 = 「色彩离散」或「够亮」：
    #   空轨道底实测 极差=4、亮度中位数≈50.3；素材列极差普遍 >40、亮度 80~190；
    #   暗场缩略图列可能极差 <24 → 用亮度兜住。
    #   注：试过改成「垂直覆盖率 ≥0.6」区分素材与 UI 元素，实测反而更差——
    #   素材占条带大部时 np.median 估出的"底色"偏向素材色，右侧空白轨道被判成素材，
    #   右端从 1970 拉到 2450。故保留本判据，漏选判定交给 _borders_hug_content。
    col_range = band.max(axis=(0, 2)) - band.min(axis=(0, 2))   # [width]
    col_lum = np.median(band.mean(axis=2), axis=0)              # [width]
    hits = (col_range >= 24) | (col_lum >= 65)
    basis = '极差≥24或亮度≥65'
    cols = [x for x in range(band.shape[1]) if hits[x]]
    if not cols:
        return None, None, '无素材列（极差<24 且亮度<65）', None
    # 区段合并：允许 ≤24px 间隙（一个缩略图宽度），把内部暗帧/白描边切断的段接回来。
    runs = []
    start = prev = cols[0]
    for x in cols[1:]:
        if x - prev <= 24:
            prev = x
            continue
        runs.append((start, prev))
        start = prev = x
    runs.append((start, prev))
    # 全部可信素材段（绝对坐标）交给 _borders_hug_content 做"漏选"判定；
    # 这里不再剔除右缘窄段 —— 是否算漏选由段宽 ≥100px 的语义判据决定。
    segs = [(x0 + a, x0 + b) for a, b in runs if b - a >= 40]
    if not segs:
        return None, None, f'无可信素材段（区段 {runs}）', None
    cx0, cx1 = segs[-1]
    return cx0, cx1, (f'内容 x=[{cx0},{cx1}] 宽 {cx1 - cx0}px '
                      f'（{basis}，段 {runs}）'), segs


def _borders_hug_content(line_xs, bounds, right_tol=16):
    """判断 Ctrl+A 是否真把主轨素材选全了。

    判据 B（语义判定）：**白描边右端以右，是否还存在"像样的素材段"**。
    有 → 有素材没被选中（漏选）；没有 → 全选成立。

    相比旧版「内容右端 - 白线右端 ≤ 容差」：
      - 不再需要精确的内容右端，边界噪声不会把右差拉飞（实测 +534px 误杀）；
      - 窄小 UI 元素段（宽 <100px）天然不算素材，无需额外的剔除规则。

    bounds = (cx0, cx1, why, segs)，segs 为绝对坐标素材段列表；
    缺 segs 时回退旧的右差判据。左端不参与判定（轨道头图标列不可信）。
    """
    if not line_xs:
        return False, '无白描边线'
    if not bounds or bounds[0] is None or bounds[1] is None:
        return False, '内容端点不可用（无 bounds）'
    cx0, cx1 = bounds[0], bounds[1]
    segs = bounds[3] if len(bounds) > 3 else None
    hi = max(line_xs)
    if segs:
        beyond = [(l, r) for (l, r) in segs if r > hi + right_tol]
        leaked = [(l, r) for (l, r) in beyond if (r - l) >= 100]
        if not leaked:
            extra = f'（右缘窄段 {beyond} 不计为素材）' if beyond else ''
            return True, (f'白线右端 {hi} 以右无漏选素材段{extra}；'
                          f'素材段 {segs}；左端 {min(line_xs)}（仅日志）')
        return False, (f'白线右端 {hi} 以右仍有素材段 {leaked}（宽≥100px）→ 存在漏选')
    dR = cx1 - hi
    ok = dR <= right_tol
    return ok, (f'白线右端 {hi} vs 内容右端 {cx1} → 右差 {dR:+d}px (tol={right_tol})'
                f'；左端 {min(line_xs)}（仅日志，轨道头图标列不可信）')


def _read_draft_main_segments():
    """延迟读当前草稿主轨视频段数（缩放漏数兜底用）。读不到/异常返回 None。

    复用 ui_vocal_separate._draft_video_segment_count（取 segments 最多的 video
    轨 = 主轨），不在这里重写草稿解析，避免双份口径。函数体内延迟 import 规避
    ui_core ↔ ui_vocal_separate 的循环依赖。
    """
    try:
        from ui_vocal_separate import _draft_video_segment_count
        n = _draft_video_segment_count()
        return int(n) if n else None
    except Exception:
        return None


# ================= 主轨选中态「颜色判据」（2026-12-16 新方案） =================
# 实测依据（本机 2560x1368，破庙 268 集草稿）：
#   全选后主轨整条被高亮覆盖：RGB=(248,248,248)，三通道差 ≈0（中性白）
#   未选中素材：缩略图本色，三通道差 >14（青绿/彩色）
#   时间线末尾空白：中性深灰 RGB=(49,49,53)，三通道差 ≈0
# 所以只要主轨行内出现「成片彩色列」，就说明有片段没被选中；
# 空白与选中色同属中性，天然不会误判（此前用几何右端对齐，
# 会把末尾空白/边缘重绘当成素材右端，268 集下误报"存在漏选"）。
# 基准亮度按当前画面**自适应采样**，不写死 248，浅色/深色主题都适用。
_SEL_NEUTRAL_CHROMA = 14     # 三通道最大差 ≤ 此值视为中性（选中白 / 空轨灰）
_SEL_MIN_RUN_PX = 30         # 连续多少列才算「成片未选中」


def _judge_selection_by_color(band, header_skip=0, seg_width=None):
    """纯像素判定：主轨条带里是否存在成片「未选中素材」。

    band: np.ndarray (h, w, 3+) —— 主轨行条带
    header_skip: 左侧要跳过的像素列数（调用方已用 x0=tr0+0.075*ww 排除轨道头时为 0）
    seg_width: 仅作日志/诊断上下文保留，**不再参与 min_run 判定**（见下方 2026-12-18 回退说明）。
    返回 (ok, detail, meta)，meta 供日志与调参用；不依赖任何 UI 句柄，可离线单测。
    """
    import numpy as np
    a = np.asarray(band)
    skip = max(0, int(header_skip))
    if a.ndim != 3 or a.shape[2] < 3 or a.shape[1] < (skip + 240):
        return False, '条带不可用（尺寸/通道不足）', {}
    a = a[:, skip:, :3].astype(int)
    col = a.mean(axis=0)                        # (w,3) 逐列均值
    lum = col.mean(axis=1)
    chroma = col.max(axis=1) - col.min(axis=1)
    neutral = chroma <= _SEL_NEUTRAL_CHROMA
    colored = ~neutral

    # 2026-12-18 回退「段宽联动 min_run」（原式 max(30, 3×段宽)）：
    # 实测证明这条联动既无效又有害 ——
    #   ① 无效：段宽 14.5px 时门槛只有 44px，现场 70px 的窄彩色条（白描边与缩略图
    #      混叠）照样超门槛，误判一条都没救回来；
    #   ② 有害：段宽 85px 时门槛被抬到 255px，而「漏选一段 85px」产生的彩色条只有
    #      85px，颜色判据直接判"已全选"，几何兜底（narrow_only）也就不会触发，
    #      真正的漏选被静默放过 —— 这是安全判据被放宽，必须收回。
    # 结论：min_run 固定为 _SEL_MIN_RUN_PX（30px），段宽只进日志不进判定；
    # 段边界窄条噪声继续由 select_main_track 的 narrow_only + 几何兜底救援。
    _min_px = int(_SEL_MIN_RUN_PX)

    def _runs(mask, min_px=_min_px):
        out, i, n = [], 0, len(mask)
        while i < n:
            if mask[i]:
                j = i
                while j < n and mask[j]:
                    j += 1
                if j - i >= min_px:
                    out.append((i, j, j - i))
                i = j
            else:
                i += 1
        return out

    # 选中基准亮度：中性列里的高分位（选中块是画面中最亮的中性区域）。
    # 不写死 248 —— 浅色主题下空轨底色也可能偏亮，但选中块始终是最高分位，
    # 因此两套主题共用同一套采样口径，只把推断出的主题写进日志便于核对。
    sel_ref = float(np.percentile(lum[neutral], 90)) if neutral.any() else float(np.percentile(lum, 90))
    theme = 'light' if float(np.median(lum)) > 150 else 'dark'
    runs = _runs(colored)
    # 灰白素材保护：中性但亮度明显低于选中基准的成片列，可能是黑白缩略图
    # （未选中却不带色相）。只记 warn 不判失败——空轨道同为中性暗灰，
    # 判失败会把"内容比视口短"的正常情况误杀。
    dim_runs = _runs(neutral & (lum < sel_ref - 40))
    sel_ratio = float(neutral.mean())
    meta = {'sel_ref_lum': round(sel_ref, 1),
            'neutral_ratio': round(sel_ratio, 3),
            'theme_guess': theme,
            'colored_runs': runs[:5],
            'dim_neutral_runs': dim_runs[:5],
            'min_run_px': int(_min_px),
            'seg_width_px': (round(float(seg_width), 1) if seg_width else None),
            'worst_run_px': int(max([w for _s, _e, w in runs], default=0)),
            'width': int(len(col))}
    if runs:
        desc = '，'.join('x%d-%d(%dpx)' % (s, e, w) for s, e, w in runs[:3])
        return False, (f'主轨有 {len(runs)} 段未选中素材色（{desc}），'
                       f'中性占比 {sel_ratio:.0%}，选中基准亮度 {sel_ref:.0f}，'
                       f'主题推断={theme}'), meta
    warn = ''
    if dim_runs:
        w0, w1, ww_ = dim_runs[0]
        warn = (f'；⚠️另有 {len(dim_runs)} 段中性偏暗区（x{w0}-{w1} {ww_}px）'
                f'可能是灰白素材或内容末尾空白，未判失败')
    return True, (f'主轨整条均为选中色（中性占比 {sel_ratio:.0%}，'
                  f'选中基准亮度 {sel_ref:.0f}，主题推断={theme}），无色块残留{warn}'), meta


def _main_track_selection_state(win, ymid, half_h=18, seg_width=None):
    """截主轨行条带 → 颜色判定。返回 (ok, detail, meta)。

    seg_width：主轨平均段宽（内容宽/段数），只作诊断上下文（写进 meta）——
    2026-12-18 起不再参与 min_run 判定，min_run 固定为 _SEL_MIN_RUN_PX（30px），
    否则段宽大时「漏选单段」永远达不到门槛（见 _judge_selection_by_color 注释）。
    """
    import numpy as np
    tr = _find_timeline_rect(win)
    if not tr:
        return False, '取不到时间线矩形', {}
    _wl, _wt, ww, _wh = get_window_rect(win)
    x0 = int(tr[0]) + int(0.075 * ww)
    x1 = int(tr[2]) - 4
    y0, y1 = int(ymid) - int(half_h), int(ymid) + int(half_h) + 1
    try:
        band = np.array(capture_region(x0, y0, max(1, x1 - x0), max(1, y1 - y0)))
    except Exception as e:
        return False, f'条带截图失败 {type(e).__name__}: {e}', {}
    return _judge_selection_by_color(band, seg_width=seg_width)


def select_main_track(settle=0.5, win=None, main_row=None, expect_segments=None):
    """Home 回时间线首 → Ctrl+A 全选主轨片段，并用分层取证判定选中是否成立。

    判据分三档（2026-12-01 重写，替代旧的"数白线段数 + 视宽 80%"）：
      exp == 1 → 不数段数（单段缩略图白内容会虚增白线），改用"白描边右端是否贴住
                 主轨素材右端"判定；
      exp ≥ 2  → 事后 JSON 对账才是唯一真相（分离后 audio 段数 == 主轨段数），
                 事前只留"有描边 + 右端对齐" + 时间码归零两道廉价闸门；
      exp=None → 再读一次草稿；仍 None **中止，不放行**（不确定=不通过）。

    任何档位下，素材右端（_main_track_content_bounds 的 cx1）都作为**主判据**；
    左端不可用（轨道头图标列会被误判成素材），只做日志输出。视宽 80% 判据
    （_outline_covers_view）同样降级为日志，不再放行。

    不变的安全屏障：最大化窗口断言 + 键盘焦点守卫前后 rect 不变 + Home 后
    播放器时间码归零。
    """
    import pyautogui
    pyautogui.FAILSAFE = False
    if win is None:
        win, _page = connect_jianying(retry=False)
    if not win:
        dprint("  ❌ 选中主轨失败：找不到剪映窗口")
        return False
    if main_row is None:
        from ui_track_ops import scan_tracks, find_main_track
        rows, img, _wl, _wt, _ww, _eye = scan_tracks(win)
        main_row, _m2 = find_main_track(win, rows, img)
    if not main_row:
        dprint("  ❌ 选中主轨失败：未定位主轨（M1/M2 双校验未过）")
        return False
    ymid = int(main_row['ymid'])

    # 准入前提：所有操作都在最大化窗口下执行。先断言（未最大化 → SW_MAXIMIZE 恢复）；
    # 恢复导致 rect 变化 = 之前按旧 rect 算出的 ymid 已失配 → 直接中止。
    rect0 = get_window_rect(win)
    zoom_ok, rect0, _zoom_fixed = require_maximized(win, expect_rect=rect0)
    if not zoom_ok:
        return False

    # 焦点守卫只允许在不改变窗口几何的前提下操作：前后 rect 一变，后续所有
    # 按窗口 rect 算出的坐标都失配 → 立刻中止，不许带着错坐标继续。
    focus_ok = ensure_keyboard_focus(win)
    rect1 = get_window_rect(win)
    if rect0 != rect1:
        dprint(f"  ⛔ 键盘焦点守卫前后窗口 rect 变化 {rect0}→{rect1}，坐标已失配，中止本轮")
        return False
    if not focus_ok:
        dprint("  ⚠️ 键盘焦点守卫未通过（Home/Ctrl+A 可能被丢弃），仍按键，交给下面取证判定")

    # ===== Ctrl+A 前：测主轨素材端点（未选中态，缩略图正常） =====
    bounds = _main_track_content_bounds(win, ymid)

    op_mark('按键', 'Home（回时间线首）')
    pyautogui.press('home')
    time.sleep(0.3)
    op_mark('组合键', 'Ctrl+A（全选主轨片段）')
    pyautogui.hotkey('ctrl', 'a')
    time.sleep(settle)

    segs, line_xs, seg_err = _main_outline_segments(win, ymid)
    tc_kind, tc_info = _verify_home_timecode(win, retries=2)
    tc_text = tc_info if isinstance(tc_info, str) and tc_info else None

    # 时间码判定（含 OCR 不确定时的降级）：
    #   zero     → 通过；
    #   nonzero  → 硬失败（Home 真没生效，不重试不降级）；
    #   uncertain→ 时间码读不到（首页文案/噪声），用白描边最左线是否贴轨道头
    #              交叉验证"时间线在起点"。贴 → 降级放行并显式打 ⚠️；不贴 → 中止。
    if tc_kind == 'zero':
        tc_ok, tc_why = True, '00:00:00 通过'
    elif tc_kind == 'nonzero':
        tc_ok, tc_why = False, f'Home 未生效，读到非零时间码 {tc_info}'
    else:
        tr = _find_timeline_rect(win)
        x0 = (int(tr[0]) + int(0.075 * get_window_rect(win)[2])) if tr else None
        left_at_start = bool(line_xs) and x0 is not None and (min(line_xs) - x0) <= 60
        if left_at_start:
            tc_ok, tc_why = (True, f'时间码不确定（{tc_info}），降级放行：'
                                   f'最左白线 x={min(line_xs)} 贴轨道头 x0={x0}')
        else:
            tc_ok, tc_why = (False, f'时间码不确定且最左白线未贴轨道头 '
                                   f'（{tc_info}）→ 中止（不确定=不通过）')

    # ===== 分档判据 =====
    draft_n = _read_draft_main_segments()  # 读 draft 真实段数，所有档共用
    if expect_segments is None:
        dprint("  ⚠️ expect_segments=None：再读一次草稿主轨段数")
        if draft_n is None:
            dprint("  ❌ expect_segments=None 且草稿读不到主轨段数，中止不放行（不确定=不通过）")
            seg_ok, seg_why = False, 'exp=None 且 draft 段数 None'
        else:
            exp = int(draft_n)
            dprint(f"  ℹ️ 用 draft 主轨段数补全 expect_segments={exp}")
            expect_segments = exp
            seg_ok, seg_why = _grade_borders(segs, line_xs, exp, bounds, draft_n, win)
    else:
        exp = int(expect_segments)
        seg_ok, seg_why = _grade_borders(segs, line_xs, exp, bounds, draft_n, win)

    # ===== 放行判据：时间码 + 主轨整条是否为「选中色」（+ 窄条噪声时几何兜底）=====
    # 段宽 = 内容宽 / 期望段数；只进日志/诊断，不参与颜色判据（min_run 固定 30px）
    seg_w = None
    try:
        if exp > 0 and bounds and bounds[0] is not None and bounds[1] is not None:
            seg_w = max(1.0, (float(bounds[1]) - float(bounds[0])) / float(exp))
    except Exception:
        seg_w = None
    sel_ok, sel_why, sel_meta = _main_track_selection_state(win, ymid, seg_width=seg_w)
    ok = tc_ok and sel_ok

    # 几何兜底放行（2026-12-18 方案 B）：仅当颜色失败属于「窄条噪声」时才用几何证据
    # 放行，两个条件必须同时成立：
    #   ① 几何自身通过（白描边数 == 期望段数 + 右端对齐，_grade_borders）；
    #   ② 颜色失败是窄条性质：中性占比 ≥50%，且最宽彩色条 ≤ 视宽 10%。
    # 真漏选（整条青绿，中性≈0）或大片漏选（彩色条 >10% 视宽）仍然判失败。
    narrow_only = ((not sel_ok)
                   and float(sel_meta.get('neutral_ratio') or 0) >= 0.5
                   and int(sel_meta.get('worst_run_px') or 0)
                   <= max(80, int(0.10 * int(sel_meta.get('width') or 0))))
    geom_ok = bool(seg_ok) and len(line_xs) >= 2
    if (not ok) and narrow_only and geom_ok:
        # 段宽只在 bounds 可用时才算得出（exp=61 且 bounds=None 时 seg_w 为 None），
        # 不能直接按浮点格式打印，否则兜底放行这一行会 TypeError 打断整轮选中判定。
        dprint(f"  ✅ 几何兜底放行：段宽≈{seg_w if seg_w is None else round(seg_w, 1)}px "
               f"时颜色判据把段边界当漏选"
               f"（min_run={sel_meta.get('min_run_px')}px，最宽彩色条="
               f"{sel_meta.get('worst_run_px')}px，中性占比={sel_meta.get('neutral_ratio')}）；"
               f"几何证据=白描边 {len(line_xs)} 条 / exp={exp} 右端对齐通过")
        ok = True

    # ---- 旧几何判据：只保留作对照日志，不再参与放行（证实新方案后可整段删除）----
    bounds_why = bounds[2] if bounds else 'bounds=None'
    cover_ok, cover_detail = _outline_covers_view(win, line_xs) if len(line_xs) >= 2 else (False, '白线不足')
    dprint(f"  {'✅' if ok else '⚠️'} 选中取证(颜色): 时间码={tc_text or '未读到'}（{tc_why}）；"
           f"{sel_why}；基准亮度={sel_meta.get('sel_ref_lum')} "
           f"中性占比={sel_meta.get('neutral_ratio')} "
           f"段宽≈{seg_w if seg_w is None else round(seg_w, 1)}px "
           f"min_run={sel_meta.get('min_run_px')}px "
           f"最宽彩色条={sel_meta.get('worst_run_px')}px")
    dprint(f"  ℹ️ 对照(几何·不参与放行): 主轨白描边 {len(line_xs)} 条 → {segs} 段；"
           f"内容端点 {bounds_why}；覆盖视图 {cover_ok} {cover_detail}；"
           f"分段判据={seg_why}；键盘焦点={focus_ok}")
    return ok


def _grade_borders(segs, line_xs, exp, bounds, draft_n, win):
    """按 expect_segments 分档判定白描边是否合格。返回 (ok, 理由字符串)。

    三档策略（详见 select_main_track docstring）：
      exp == 1 → 右端对齐（单段时数量不可信）
      exp >= 2 → 右端对齐 + segs>=2（事后 JSON 对账才是真相）
      bounds is None → 仅降级到 segs 数量（不看视宽 80%），并标注降级

    为什么不算左端：实测轨道头图标列会被 _main_track_content_bounds 当成素材，
    左端恒偏左 ~49px，作为判据会误杀完整全选。
    """
    # 端点对齐：所有档位下都是主判据（若 bounds 可用）
    hug_ok, hug_detail = _borders_hug_content(line_xs, bounds)
    if exp == 1:
        # 单段：不数 segs（缩略图白内容会虚增），右端对齐是唯一主判据
        if bounds is None:
            return False, (f'exp=1 但内容端点不可用 → 不放行（单段无可用像素判据）')
        return hug_ok, (f'exp=1 右端对齐 {"通过" if hug_ok else "未通过"} '
                       f'({hug_detail})')
    # exp >= 2
    min_segs = 2
    if segs is None or segs < min_segs or len(line_xs) < 2:
        return False, f'exp={exp} segs={segs}<{min_segs} → 无有效描边'
    # 右端对齐作为主判据
    if bounds is not None:
        if hug_ok:
            # 合并比保险（防伪通过：内容端误测得窄 + 白线又少）。
            # 但大集数草稿缩放后会视觉合并：268 段在 ~1700px 里每段仅 ~6px，
            # 段间白描边低于 55% 高度阈值，_main_outline_segments 只数到 5~6 段，
            # exp/segs 可达 50+ —— 这是已知缩放假象，不是漏选。
            # 故仅当 draft JSON 地面真值（_draft_video_segment_count）与 exp 不一致
            # 时才硬拦截；一致时像素漏数不可信，合并比降为 ⚠️ 日志，仍放行。
            ratio = exp / segs
            draft_ok = draft_n is not None and draft_n == exp
            if ratio > 3.0 and not draft_ok:
                return False, (f'exp={exp} segs={segs} 合并比 {ratio:.2f}>3.0 → '
                               f'疑似内容端测窄或白描边过少，不放行')
            extra = '' if draft_ok else f'（draft 段数 {draft_n} != {exp}）'
            warn = (f' ⚠️合并比 {ratio:.2f}>3.0（大集数缩放漏数），'
                    f'靠 draft={draft_n}=={exp} 真值兜底放行') if (ratio > 3.0 and draft_ok) else ''
            return True, (f'exp={exp} segs={segs} 右端对齐通过 ({hug_detail}) '
                          f'合并比 {ratio:.2f}{extra}{warn}')
        return False, f'exp={exp} 右端对齐未通过 ({hug_detail})'
    # bounds is None → 降级：只看 segs≥min_segs + draft 对得上
    draft_ok = draft_n is not None and draft_n == exp
    if draft_ok:
        return True, (f'exp={exp} bounds=None 降级 → segs={segs}≥{min_segs} '
                      f'+ draft={draft_n}=={exp}')
    return False, (f'exp={exp} bounds=None 降级 → segs={segs}≥{min_segs} '
                   f'但 draft={draft_n}!={exp}，不放行')


# ================= 截图 =================
def capture_region(x, y, w, h):
    """
    截取虚拟屏任意区域（支持多显示器/负坐标/副屏），返回 PIL Image。
    用 BitBlt(GetDC(NULL))，pyautogui.screenshot 在副屏会截出全黑。
    """
    import ctypes
    from ctypes import wintypes
    from PIL import Image

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    # 64 位句柄修正
    user32.GetDC.restype = ctypes.c_void_p
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.BitBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
                                ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]

    src_dc = user32.GetDC(0)
    mem_dc = gdi32.CreateCompatibleDC(src_dc)
    bmp = gdi32.CreateCompatibleBitmap(src_dc, w, h)
    gdi32.SelectObject(mem_dc, bmp)
    SRCCOPY = 0x00CC0020
    gdi32.BitBlt(mem_dc, 0, 0, w, h, src_dc, x, y, SRCCOPY)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # 负数 = 自上而下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0  # BI_RGB

    buf = (ctypes.c_ubyte * (w * h * 4))()
    gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)

    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(0, src_dc)

    img = Image.frombuffer("RGBA", (w, h), bytes(buf), "raw", "BGRA")
    return img.convert("RGB")


def save_screenshot(win, path):
    """截取剪映窗口区域保存（多显示器安全）"""
    try:
        rect = get_window_rect(win)
        if rect:
            img = capture_region(rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1])
        else:
            # 兜底：主屏物理分辨率（不再硬编码 1920×1080，副屏/4K 会截错区域）
            _u = ctypes.windll.user32
            img = capture_region(0, 0, _u.GetSystemMetrics(0), _u.GetSystemMetrics(1))
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        img.save(path)
        return path
    except Exception as e:
        dprint(f"截图失败: {e}")
        return None


# ================= 轨道操作 =================
def select_segment(win, desc_substr, timeout=10):
    """选中时间线上片段（按 Description 匹配）。选中后右侧面板会切换。"""
    return click_desc(win, desc_substr, timeout=timeout)


def select_all_timeline(win):
    """全选时间线 Ctrl+A（警告：会选所有轨道）"""
    return send_keys(win, '^a')


def _find_timeline_rect(win):
    """MainTimeLineRoot 的屏幕 rect（宽 > 400 才算命中时间线）。"""
    for n in _find_nodes_by_desc(win, 'maintimelineroot'):
        try:
            r = n.BoundingRectangle
            if r.right - r.left > 400:
                return int(r.left), int(r.top), int(r.right), int(r.bottom)
        except Exception:
            pass
    return None


_CLIP_PANEL_KW = {'变速', '美颜美体', '抠像', '蒙版', '动画', '调节'}
# 草稿属性面板实测 OCR：30.00帧/秒、Rec.709 SDR、适应、保留在原有位置、草稿名/路径
_DRAFT_PANEL_KW = {'草稿参数', '草稿', '帧/秒', '帧率', '色彩空间', 'Rec.709',
                   '适应', '保留在原有位置', '备份'}


def _panel_prop_kind(win):
    """右侧属性面板当前形态：'clip'（片段属性）/ 'draft'（草稿属性）/ 'unknown'。

    用现有 OCR 面板识别（ocr_locate._ocr_window），不看像素差：
    片段属性有 变速/美颜美体/抠像/蒙版/动画 这类页签；草稿属性是 草稿参数/比例/裁剪。
    返回 (kind, evidence)。
    """
    try:
        from ocr_locate import _ocr_window
        _wl, _wt, _ww, _wh = get_window_rect(win)
        reg = [int(_ww * 0.78), 60, _ww, min(_wh, 560)]
        texts = {str(t).strip() for t, *_ in _ocr_window(win, region=reg)}
    except Exception as e:
        return None, f'{type(e).__name__}: {e}'
    clip_hit = sorted(texts & _CLIP_PANEL_KW)
    draft_hit = sorted(texts & _DRAFT_PANEL_KW)
    if clip_hit:
        return 'clip', clip_hit
    if draft_hit:
        return 'draft', draft_hit
    return 'unknown', sorted(texts)[:10]


def _is_bg_pixel(px, x, y):
    """时间线背景灰：近中性灰（通道差 ≤10）且亮度落在 22~60。"""
    r, g, b = px[x, y][:3]
    return (max(r, g, b) - min(r, g, b) <= 10) and 22 <= (r + g + b) / 3 <= 60


def _blank_candidates(win, tr, max_cands=5):
    """在时间线矩形内按背景色挑空白落点（屏幕绝对坐标）。

    不写死任何坐标：每次调用都现截图、现取色。候选 x 从时间线右缘往左取
    （右侧轨道片段之外的空白更多、也远离左侧轨道头图标列），y 取该列上最长的
    一段连续背景色的中心；同时量出四个方向的余量（距最近按钮/片段的像素距离）。
    返回 [{'point','rgb','margin','run'}]，按纵向余量从大到小。
    """
    left, top, right, bottom = (int(v) for v in tr[:4])
    w, h = right - left, bottom - top
    if w < 200 or h < 120:
        return []
    img = capture_region(left, top, w, h).convert('RGB')
    px = img.load()
    xs = []
    for k in (40, 120, 260, 460, 700, 1000, 1400):
        x = w - 26 - k          # 右缘留 26px 避开竖向滚动条
        if 220 <= x < w - 26:
            xs.append(x)
    out = []
    for x in xs:
        runs, y = [], 0
        while y < h:
            if _is_bg_pixel(px, x, y):
                y2 = y
                while y2 + 1 < h and _is_bg_pixel(px, x, y2 + 1):
                    y2 += 1
                if y2 - y + 1 >= 14:
                    runs.append((y, y2))
                y = y2 + 1
            else:
                y += 1
        for a, b in runs:
            yc = (a + b) // 2
            mleft = 0
            while mleft < 300 and x - mleft - 1 >= 0 and _is_bg_pixel(px, x - mleft - 1, yc):
                mleft += 1
            mright = 0
            while mright < 300 and x + mright + 1 < w and _is_bg_pixel(px, x + mright + 1, yc):
                mright += 1
            margin = {'left': mleft, 'right': mright,
                      'up': yc - a, 'down': b - yc}
            if min(mleft, mright) < 20:
                continue
            out.append({'point': [left + x, top + yc],
                        'rgb': list(px[x, yc][:3]),
                        'margin': margin,
                        'run': [top + a, top + b]})
    out.sort(key=lambda c: min(c['margin']['up'], c['margin']['down']), reverse=True)
    return out[:max_cands]


def _ruler_anchor_candidates(win, tr, max_cands=3):
    """退一步的纵向锚：取像素可测的「标尺下沿分割线」，从它往下找第一段背景色。

    不回落成「窗口顶边 + 常数偏移」：锚点来自 _timeline_top_bands 的像素分割线。
    """
    try:
        from ui_track_ops import _timeline_top_bands
        bands = _timeline_top_bands(win, tr)
    except Exception as e:
        dprint(f"  ⚠️ 清选择: 标尺分割线检测失败 {type(e).__name__}: {e}")
        return []
    if not bands.get('ok'):
        return []
    left, top, right, bottom = (int(v) for v in tr[:4])
    w, h = right - left, bottom - top
    img = capture_region(left, top, w, h).convert('RGB')
    px = img.load()
    y0 = int(bands.get('ruler_bottom') or 0) - top
    out = []
    for x in (w - 26 - 40, w - 26 - 260):
        if not (220 <= x < w - 26):
            continue
        y = max(0, min(h - 2, y0))
        while y < h - 2:
            if _is_bg_pixel(px, x, y):
                y2 = y
                while y2 + 1 < h and _is_bg_pixel(px, x, y2 + 1):
                    y2 += 1
                if y2 - y + 1 >= 10:
                    yc = (y + y2) // 2
                    out.append({'point': [left + x, top + yc],
                                'rgb': list(px[x, yc][:3]),
                                'margin': {'left': 0, 'right': 0,
                                           'up': yc - y, 'down': y2 - yc},
                                'run': [top + y, top + y2],
                                'anchor': f'ruler_bottom={bands.get("ruler_bottom")}'})
                    break
                y = y2 + 1
            else:
                y += 1
    return out[:max_cands]


def deselect_all(win, tr=None):
    """点时间线背景空白取消片段选中（Esc 在剪映 5.9 实测无效，面板不切换）。

    落点不写死：每次调用现截图、按背景灰（实测 RGB≈35,35,35）在时间线矩形内挑点，
    优先取右侧轨道片段之外的连续空白带；挑不到才退到「像素分割线（标尺下沿）」
    作为纵向锚，再往下找背景带。两种都挑不到 → ok=False，不盲点、不回落固定坐标。
    点击后用现有面板识别复核：右侧属性面板应从片段属性（变速/美颜…)切到草稿属性；
    仍是片段属性则换下一点重试。
    返回 {'ok','point','rgb','margin','panel_before','panel_after','fallback','tried','reason'}。
    """
    import pyautogui
    if not tr:
        tr = _find_timeline_rect(win)
    if not tr:
        dprint('  ⚠️ deselect_all: 拿不到时间线 rect，放弃清选择')
        return {'ok': False, 'point': None, 'reason': 'no_timeline_rect', 'tried': []}
    kind0, ev0 = _panel_prop_kind(win)
    cands = _blank_candidates(win, tr)
    fallback = None
    if not cands:
        fallback = 'ruler_divider'
        cands = _ruler_anchor_candidates(win, tr)
        dprint(f"  ⚠️ 清选择: 片段外无稳定背景带，退到标尺下沿分割线锚点（{len(cands)} 个候选）")
    if not cands:
        dprint('  ⚠️ 清选择: 挑不到背景空白点，不点击')
        return {'ok': False, 'point': None, 'reason': 'no_background_point',
                'panel_before': kind0, 'tried': []}
    tried = []
    for c in cands[:3]:
        x, y = c['point']
        pyautogui.click(x, y)
        time.sleep(0.4)
        kind1, ev1 = _panel_prop_kind(win)
        tried.append({'point': [x, y], 'rgb': c['rgb'], 'margin': c['margin'],
                      'panel_after': kind1, 'panel_evidence': ev1})
        # 片段属性面板常驻「变速/动画/抠像…」页签；这些消失即已切到草稿属性。
        cleared = kind1 != 'clip'
        dprint(f"  清选择: 点时间线背景空白 ({x},{y}) RGB={c['rgb']} "
               f"余量 {c['margin']} 面板 {kind0}→{kind1}({ev1}) "
               f"{'✅已取消选中' if cleared else '⚠️仍是片段属性'}"
               + (f" 锚点={c.get('anchor')}" if c.get('anchor') else ''))
        if cleared:
            return {'ok': True, 'point': [x, y], 'rgb': c['rgb'],
                    'margin': c['margin'], 'panel_before': kind0,
                    'panel_after': kind1, 'fallback': fallback,
                    'tried': tried, 'reason': 'ok'}
    return {'ok': False, 'point': None, 'panel_before': kind0,
            'fallback': fallback, 'tried': tried, 'reason': 'panel_still_clip'}


# ================= 面板渲染关键 =================
def ensure_panel_rendered(win, max_retries=5):
    """
    剪映 5.9 UIA 树懒加载：右侧面板控件（VESwitchButton / VESpinBox 等）
    只有在"左键选片段 → Ctrl+A 全选 → 重绑"序列后才完整出现在 UIA 树里。
    返回 (new_win, rendered_bool)。rendered=False 表示未能确保完整渲染。
    """
    for attempt in range(max_retries):
        # 找任何一个视频片段
        nodes = _find_nodes_by_desc(win, 'mtlsvideop')
        if not nodes:
            dprint(f"ensure_panel_rendered: 没找到 mtlsvideop 片段 (尝试 {attempt+1})")
            return win, False

        target = nodes[0]
        try:
            r = target.BoundingRectangle
            import pyautogui
            cx, cy = (int(r.left) + int(r.right)) // 2, (int(r.top) + int(r.bottom)) // 2
            pyautogui.click(cx, cy)
        except Exception:
            pass
        time.sleep(0.5)
        win.SendKeys('^a')
        time.sleep(0.6)

        # 重绑 + 检查面板 Tab 是否出现
        win2, _ = connect_jianying()
        tabs = _find_nodes_by_desc(win2, 'vesettingpanelsubtabcontrol:')
        if tabs:
            return win2, True

        win = win2
    dprint(f"ensure_panel_rendered: 重试 {max_retries} 次仍未能确保完整渲染")
    return win, False


def get_timeLINE_track_header_rect(win):
    """
    取时间线轨道头区域（包含眼睛图标、锁定图标、轨道标题的左侧竖条）矩形。
    基于 MainTimeLineRoot 左边界向左延伸估算。
    返回绝对坐标 (left, top, right, bottom) 或 None。
    """
    nodes = _find_nodes_by_desc(win, 'maintimelineroot')
    for n in nodes:
        try:
            r = n.BoundingRectangle
            tr_left = int(r.left)
            tr_top = int(r.top) - 80    # 向上延伸包含播放控制栏
            tr_right = tr_left + 180    # 轨道头大约 180px 宽
            tr_bottom = int(r.bottom)
            return (tr_left - 20, tr_top, tr_right, tr_bottom)
        except Exception:
            pass
    # 兜底：估算窗口右侧 40%-45% 是轨道头
    wr = get_window_rect(win)
    if wr:
        ww = wr[2] - wr[0]
        wh = wr[3] - wr[1]
        return (wr[0] + int(ww * 0.40), wr[1] + int(wh * 0.55),
                wr[0] + int(ww * 0.46), wr[3] - int(wh * 0.05))
    return None


def get_right_panel_rect(win):
    """取右侧属性面板区域矩形（估算，用于面板内控件比例定位）"""
    wr = get_window_rect(win)
    if not wr:
        return None
    ww = wr[2] - wr[0]
    wh = wr[3] - wr[1]
    return (wr[0] + int(ww * 0.58), wr[1] + int(wh * 0.28),
            wr[2] - 20, wr[3] - int(wh * 0.08))


# ===== 面板边缘（4K 多栏布局的 x 锚定基准） =====
# 1920 逻辑基准（不折叠字幕面板）：
#   左面板左缘=0，左面板右缘=816（= VEComboBox.right），右面板内容左缘=1394
_PANEL_L_LEFT_LOGICAL = 0
_PANEL_COMBO_LEFT_LOGICAL = 118      # 左面板内 VEComboBox 左缘（1920 实测）
_PANEL_RIGHT_RIGHT_LOGICAL = 816     # 左面板右缘 = VEComboBox 右缘（1920 实测）
_PANEL_R_CONTENT_LEFT_LOGICAL = 1394  # 右面板内容左缘（1920「草稿参数」OCR 框左缘）
_PANEL_L3_RATIO = (0.0, 0.425, 0.726) # 三级兜底比例（WW 归一）：左缘/左面板右缘/右面板内容左缘


def panel_edges(win=None, s=None):
    """左/右面板边缘（屏幕物理 px）。**x 锚定唯一基准，不许其它地方再按窗口原点推。**

    优先级（必须显式记录用了哪一级，禁止静默降级）：
      一级 UIA：左面板右缘 = VEComboBox.right；左缘 = combo.left − 118×s；
                右面板内容左缘 = 右面板内容组 rect.left（宽>200 且贴窗口右缘的最左者）
      二级 OCR：UIA 缺项时不可用（本函数不跑 OCR，由调用方按自己的 OCR 命中框补）
      三级 比例：仅前两级拿不到时用，返回 src='ratio' 且 warn 非空，调用方必须 WARN

    返回 dict：left_left / left_right / right_left / src{...} / warn[str]
             left_combos（左面板 VEComboBox 物理 rect 列表，供"组合框右缘 − k×s"绑定）
             degraded（True = 至少一边来自三级比例，调用方用它/其它级别交叉校验）
    任一边拿不到 → 对应值为 None（调用方按"不可测"处理，不许猜）。
    """
    out = {'left_left': None, 'left_right': None, 'right_left': None,
           'left_combos': [], 'degraded': False, 'src': {}, 'warn': []}
    wr = get_window_rect(win)
    if not wr:
        out['warn'].append('窗口矩形不可用 → 面板边缘不可测')
        return out
    WL, WT, WW, WH = wr[0], wr[1], wr[2] - wr[0], wr[3] - wr[1]
    if not s:
        try:
            s, _why = ui_content_scale(win)
        except Exception:
            s = None
    s = float(s or 1.0)

    combos, groups = [], []
    from ui_calibration import get_param as _gp

    def walk(ctrl, depth=0):
        if depth > 15:
            return
        try:
            cls = ctrl.ClassName or ''
        except Exception:
            cls = ''
        r = _ctrl_rect(ctrl)
        if r:
            if 'VEComboBox' in cls:
                combos.append(r)
            elif r[2] - r[0] >= 200 and r[2] >= WL + WW - 40 \
                    and r[0] >= WL + WW * 0.6 and r[1] < WT + WH * 0.5:
                groups.append(r)
        try:
            for ch in ctrl.GetChildren():
                walk(ch, depth + 1)
        except Exception:
            pass

    try:
        walk(win)
    except Exception as e:
        out['warn'].append(f'UIA 遍历失败: {e}')

    # 左面板：右缘 = 左半屏 VEComboBox 的右缘最大值
    left_combos = [r for r in combos if r[2] <= WL + WW * 0.6]
    combo_left_logical = int(_gp('panel_edges', 'combo_left_logical'))
    if left_combos:
        out['left_right'] = max(r[2] for r in left_combos)
        out['left_left'] = (min(r[0] for r in left_combos)
                            - int(round(combo_left_logical * s)))
        out['left_combos'] = sorted(left_combos, key=lambda r: (r[1], r[0]))
        out['src']['left_right'] = 'uia:VEComboBox.right'
        out['src']['left_left'] = f'uia:VEComboBox.left-{combo_left_logical}×s'
    else:
        out['warn'].append('左面板 VEComboBox 未暴露 → 左边缘降级')

    # 右面板内容左缘：贴右缘的最左内容组
    if groups:
        out['right_left'] = min(r[0] for r in groups)
        out['src']['right_left'] = 'uia:Group.left'
    else:
        out['warn'].append('右面板内容组未暴露 → 右面板边缘降级')

    # 三级：比例兜底（显式 WARN，绝不静默）
    fallback_ratio = list(_gp('panel_edges', 'fallback_ratio'))
    if out['left_right'] is None:
        out['left_right'] = WL + int(round(fallback_ratio[1] * WW))
        out['left_left'] = WL + int(round(fallback_ratio[0] * WW))
        out['src']['left_right'] = out['src']['left_left'] = 'ratio(1920比例)'
        out['warn'].append(
            f"三级降级：左面板边缘用 1920 比例估算 → 右缘 {out['left_right']} "
            f"（4K 实测 2101，偏差约 -469；1920 下比例=实测无偏差）")
    if out['right_left'] is None:
        out['right_left'] = WL + int(round(fallback_ratio[2] * WW))
        out['src']['right_left'] = 'ratio(1920比例)'
        out['warn'].append(
            f"三级降级：右面板内容左缘用 1920 比例估算 → {out['right_left']} "
            f"（4K 实测 3019，偏差约 -231；1920 下=1394 无偏差）")
    out['degraded'] = any(str(v).startswith('ratio') for v in out['src'].values())
    return out
