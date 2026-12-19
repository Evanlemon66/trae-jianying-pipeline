# -*- coding: utf-8 -*-
"""
轨道操作：隐藏/恢复轨道（眼睛图标点击）
======================================
剪映 5.9 轨道头无 UIA Description 标记，采用实测验证的图像方案：

  行检测  : 轨道头图标列亮度扫描（rowmax>90 聚类成行，过滤工具栏）
  眼睛列  : JSON track_header.eye_x（逻辑偏移，锚定时间线左缘 + UI 缩放）
             —— 1920@100% / 4K@150% 均按同一逻辑偏移换算，不再依赖窗口宽比例
  状态识别: 眼睛条带蓝像素 >= blue_threshold → 隐藏（隐藏后眼睛变蓝，实测 19 个蓝像素）
            可见时眼睛为亮灰色（亮度 174-234），蓝像素=0
  类型分类: UIA 片段 (MTLSVideoP:/MTLSTextP:) Y 聚类，按 y 与亮度行最近匹配

点位/阈值统一从 ui_calibration.json 读取（ui_calibration.get_param，
环境指纹匹配才生效，否则用默认值兜底）——JSON 是点位唯一事实源。
行位置(ymid)运行时扫描，不进 JSON。
"""

from __future__ import annotations

import ctypes
import json
import os
import time
from typing import List, Optional, Tuple

import numpy as np
import pyautogui
pyautogui.FAILSAFE = False

from ui_core import (
    dprint, _find_nodes_by_desc, _resolve_prop, capture_region,
    PROPERTY_ID_FULLDESC, op_mark,
)
from ui_calibration import get_param

ICON_L_RATIO = 25 / 1920    # 图标扫描左界（旧口径：窗口宽比例，仅作兜底）
ICON_R_RATIO = 110 / 1920   # 图标扫描右界（旧口径：窗口宽比例，仅作兜底）

# S3-B1：轨道头 x 基准 = 时间线左缘（MainTimeLineRoot.left）+ 逻辑偏移×UI 缩放。
# 实测（2026-11-03）：1920@100% 图标列在窗口 x≈20..110（timeline 左缘≈0）；
# 4K@150% 图标列在 timeline_left+15..150（物理px），旧「窗口宽比例」算出的 x=[50,220)
# 落在左侧面板上 → 0 行。逻辑偏移（100% 基准，相对 time线左缘），JSON 可用
# track_header.icon_l_offset / icon_r_offset 覆盖；旧 icon_*_ratio 兼容换算为逻辑px。
ICON_L_OFF = 25     # 逻辑px
ICON_R_OFF = 110    # 逻辑px

_HDR_ORIGIN = 0     # 轨道头 x 原点（截图坐标 = 时间线左缘 - 窗口左缘）
_HDR_SCALE = 1.0    # UI 缩放（100%=1.0，4K@150%=1.5）
_HDR_INSET = 0      # 内缩物理px（时间线左缘比图标列原点右移的量）
_HDR_KEY = None     # 已缓存的几何键 (hwnd, WL, WT, WW, WH)
_SCALE_CACHE = {}
_BAND_LOG_SIG = None


def _ui_scale(win=None, WL=None, WT=None, WW=None, WH=None) -> float:
    """窗口所在屏的 UI 缩放（100%=1.0）。取不到退 1.0（等价旧逻辑，不阻塞扫描）。"""
    key = (getattr(win, 'NativeWindowHandle', 0), WL, WT, WW, WH)
    if key in _SCALE_CACHE:
        return _SCALE_CACHE[key]
    s = 1.0
    try:
        from ui_calibration import env_fingerprint
        s = float(env_fingerprint(win).get('dpi_scale') or 1.0)
    except Exception:
        s = 1.0
    if not (0.5 <= s <= 4.0):
        s = 1.0
    _SCALE_CACHE[key] = s
    return s


def _set_header_geom(win, WL, TR_L, WW, WT=None, WH=None):
    """刷新轨道头 x 基准：origin=时间线左缘（截图坐标），scale=UI 缩放。
    TR_L=None（拿不到 timeline rect）→ origin=0，等价旧口径（窗口左缘）。
    S3-B1 修正：MainTimeLineRoot 左缘比轨道头图标列右移约 9 逻辑px（内缩），
    实测 4K@150% TR_L=397 时图标列在窗口 x=40/76/112/148，扣除内缩后与 1920 同构。"""
    global _HDR_ORIGIN, _HDR_SCALE, _HDR_INSET, _HDR_KEY
    _HDR_SCALE = _ui_scale(win, WL, WT, WW, WH)
    if TR_L is not None:
        inset = float(get_param('track_header', 'timeline_inset', 9))
        _HDR_INSET = int(round(inset * _HDR_SCALE))
        _HDR_ORIGIN = int(TR_L) - int(WL) - _HDR_INSET
    else:
        _HDR_INSET = 0
        _HDR_ORIGIN = 0
    _HDR_KEY = (getattr(win, 'NativeWindowHandle', 0), WL, WT, WW, WH)
    return _HDR_ORIGIN, _HDR_SCALE


def _ensure_geom(win, WL, WT, WW, WH):
    """确保几何已按当前窗口刷新（同窗口尺寸不重复跑 UIA 查找时间线）。"""
    key = (getattr(win, 'NativeWindowHandle', 0), WL, WT, WW, WH)
    if key == _HDR_KEY:
        return _HDR_ORIGIN, _HDR_SCALE
    tr = get_timeline_rect(win)
    return _set_header_geom(win, WL, tr[0] if tr else None, WW, WT, WH)


def _hdr_x(offset) -> int:
    """逻辑偏移 → 截图 x（相对窗口左缘）= origin + offset×scale"""
    return int(_HDR_ORIGIN) + int(round(float(offset) * _HDR_SCALE))


def header_abs_x(WL, offset) -> int:
    """逻辑偏移 → 屏幕绝对 x（供轨道头/片段点击复用同一基准）"""
    return int(WL) + _hdr_x(offset)


def _eye_x_offset():
    """眼睛列逻辑偏移（相对时间线左缘，JSON track_header.eye_x，默认 74）"""
    return int(get_param('track_header', 'eye_x', 74))


# ============ 基础几何 ============
def get_window_rect(win):
    wr = win.BoundingRectangle
    WL, WT = int(wr.left), int(wr.top)
    return WL, WT, int(wr.right) - WL, int(wr.bottom) - WT


# 时间线 rect 缓存（2026-12-17 性能改造）：
# 编辑页 UIA 全树 171 节点、遍历一次实测 4.3-4.9s，而 MainTimeLineRoot 的 rect
# 在同一次编辑会话里只随窗口尺寸变化（面板是悬浮层，不改变 rect 左缘：
# 全程实测 TR_L=13）。缓存键与 _HDR_KEY 同口径（窗口矩形）。
#
# 2026-12-18 修正（面板停靠维度）：上面「面板是悬浮层」只对**悬浮**面板成立。
# 左侧素材面板**停靠展开**时时间线被右推约 541px，而停靠/收起**不改变窗口矩形**，
# 缓存键 (hwnd, 窗口矩形) 完全看不出差别 → 命中旧 rect 后整轮扫描都打在面板上。
# 这里选「廉价可用」的方案：拿不到像素/几何探针写进缓存键，就把 TTL 从 8s 降到
# 1.5s（布局变化最多 1.5s 自愈，`ui_calibration scan.timeline_rect_ttl` 仍可调），
# 并在真正消费 rect 的 _strip_scan 里做一次
# **自证**：用缓存 rect 扫不到任何行 → 作废缓存重取，新 rect 变了就重扫一次。
# 这样正常路径（扫得到行）零额外开销，异常路径（停靠切换）只付一次 UIA。
_TR_CACHE = {}
_TR_TTL_DEFAULT = 1.5
_TR_TTL_MISS = 1.0
# rect 自证节流：同一窗口 2s 内最多重取一次，避免「时间线确实空」时每轮扫描都付 UIA
_TR_REVALIDATE_GAP_S = 2.0
_TR_REVALIDATE_TS = {}


def _tr_key(win):
    """rect 缓存键：(hwnd, WL, WT, WW, WH)。取窗口矩形失败时退化为只用 hwnd。"""
    try:
        return (int(getattr(win, 'NativeWindowHandle', 0) or 0),) + tuple(get_window_rect(win))
    except Exception:
        return (int(getattr(win, 'NativeWindowHandle', 0) or 0),)


def invalidate_timeline_rect(win=None):
    """丢 rect 缓存（窗口/布局变化、连扫不到行时调用）。"""
    if win is None:
        _TR_CACHE.clear()
    else:
        _TR_CACHE.pop(_tr_key(win), None)


def get_timeline_rect(win, ttl=None) -> Optional[Tuple[int, int, int, int]]:
    """时间线 rect（MainTimeLineRoot），带缓存：见 _TR_CACHE 注释。

    ttl=0 强制重取。调用方拿到 rect 后应原样复用，别再逐次重取。
    """
    key = _tr_key(win)
    if ttl is None:
        try:
            ttl = float(get_param('scan', 'timeline_rect_ttl', _TR_TTL_DEFAULT))
        except Exception:
            ttl = _TR_TTL_DEFAULT
    now = time.time()
    hit = _TR_CACHE.get(key)
    if hit and (now - hit[0]) <= (ttl if hit[1] else _TR_TTL_MISS):
        return hit[1]
    rect = None
    nodes = _find_nodes_by_desc(win, 'maintimelineroot')
    for n in nodes:
        try:
            r = n.BoundingRectangle
            if r.right - r.left > 400:
                rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                break
        except Exception:
            pass
    _TR_CACHE[key] = (now, rect)
    return rect


def get_eye_x(WL, WW):
    # 眼睛列 = 时间线左缘 + 逻辑偏移×UI缩放（S3-B1）
    return WL + _hdr_x(_eye_x_offset())


def get_lock_x(WL, WW):
    # 锁定列 = 时间线左缘 + 逻辑偏移×UI缩放（S3-B1）
    return WL + _hdr_x(int(get_param('track_header', 'lock_x', 50)))


def _icon_offsets() -> Tuple[float, float]:
    """图标列逻辑偏移（相对时间线左缘）。优先 JSON icon_*_offset；
    兼容旧 ratio 口径（ratio × 1920 设计宽 = 逻辑px）。"""
    l = get_param('track_header', 'icon_l_offset', None)
    r = get_param('track_header', 'icon_r_offset', None)
    if l is not None and r is not None:
        return float(l), float(r)
    return (float(get_param('track_header', 'icon_l_ratio', ICON_L_RATIO)) * 1920.0,
            float(get_param('track_header', 'icon_r_ratio', ICON_R_RATIO)) * 1920.0)


# ============ 行检测（亮度扫描）============
def detect_track_rows(img, WL, WT, WW, TR_T, TR_B, TR_L=None, scale=None) -> List[Tuple[int, int]]:
    """
    图标列亮度扫描检测轨道行。
    x 基准 = 时间线左缘（TR_L）+ 逻辑偏移×UI缩放（S3-B1）；
    TR_L=None 时回退旧口径（窗口宽比例）并打日志。
    img: capture_region 截的窗口图（numpy 数组）
    返回 [(y_top, y_bot), ...] 绝对坐标，从上到下。
    """
    global _BAND_LOG_SIG
    off_l, off_r = _icon_offsets()
    if TR_L is not None:
        s = float(scale if scale is not None else _HDR_SCALE)
        x0 = int(round((int(TR_L) - int(WL)) + off_l * s))
        x1 = int(round((int(TR_L) - int(WL)) + off_r * s))
        anchor = f'时间线左缘(TR_L={int(TR_L)})'
        origin = int(TR_L) - int(WL)
    else:
        s = None
        x0 = round(WW * float(get_param('track_header', 'icon_l_ratio', ICON_L_RATIO)))
        x1 = round(WW * float(get_param('track_header', 'icon_r_ratio', ICON_R_RATIO)))
        anchor = '兜底:窗口宽比例'
        origin = 0
        dprint("  ⚠️ 未取到时间线 rect，图标列回退旧口径（窗口宽比例）")
    x0 = max(0, min(int(x0), img.shape[1]))
    x1 = max(0, min(int(x1), img.shape[1]))
    sig = (x0, x1, anchor, s)
    if sig != _BAND_LOG_SIG:
        _BAND_LOG_SIG = sig
        dprint(f"  轨道行扫描带: x=[{x0},{x1}) 锚点={anchor} origin={origin} "
               f"scale={('%.2f' % s) if s is not None else 'n/a(旧口径)'}")
    if x1 <= x0:
        dprint(f"  ⚠️ 轨道行扫描带无效 x=[{x0},{x1})，跳过行检测")
        return []
    y0, y1 = TR_T - WT, TR_B - WT
    band = img[y0:y1, x0:x1, :3].astype(int)
    rowmax = band.max(axis=(1, 2))

    rows, in_row, start = [], False, 0
    bright_thresh = int(get_param('track_header', 'row_brightness_thresh'))
    for i, v in enumerate(rowmax):
        if v > bright_thresh and not in_row:
            in_row, start = True, i
        elif v <= bright_thresh and in_row:
            in_row = False
            rows.append((y0 + start + WT, y0 + i + WT))
    if in_row:
        rows.append((y0 + start + WT, y1 + WT))

    # 合并相邻（间距<merge_gap），过滤高度>max_height 和紧贴时间线顶的工具栏
    merge_gap = int(get_param('track_header', 'row_merge_gap'))
    max_height = int(get_param('track_header', 'row_max_height'))
    top_offset = int(get_param('track_header', 'row_top_offset'))
    merged = []
    for a, b in rows:
        if merged and a - merged[-1][1] < merge_gap:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [(a, b) for a, b in merged if b - a <= max_height and a > TR_T + top_offset]


# ============ 状态识别（蓝像素，JSON 驱动）============
# 轨道头按钮布局（所有行统一，窗口相对 x）：
# 🔒锁定(50)  👁眼睛(74)  🔊关闭原声(98)  📌封面(143)  🎵工具栏(171-299)

def _strip_blue_count(img, WT, ymid, strip) -> int:
    """通用条带蓝像素计数（strip 为逻辑偏移，锚定时间线左缘+DPI 缩放）"""
    x0, x1 = _hdr_x(strip[0]), _hdr_x(strip[1])
    if x1 <= x0:
        return 0
    reg = img[ymid - WT - 12:ymid - WT + 12, x0:x1, :3].astype(int)
    return int(((reg[:, :, 2] > reg[:, :, 0] + 20) &
                (reg[:, :, 2] > reg[:, :, 1] + 10) &
                (reg[:, :, 2] > 110)).sum())


def is_row_hidden(img, WL, WT, WW, ymid) -> bool:
    """眼睛条带蓝像素 >= blue_threshold → 隐藏"""
    return count_blue(img, WL, WT, WW, ymid) >= int(
        get_param('track_header', 'blue_threshold', 8))


def count_blue(img, WL, WT, WW, ymid) -> int:
    strip = get_param('track_header', 'eye_strip', [60, 90])
    return _strip_blue_count(img, WT, ymid, strip)


# ============ 类型分类（片段颜色 + UIA 细分）============
def classify_row_color(img, WL, WT, ymid, TR_L) -> Optional[str]:
    """
    采样该行片段区域主导色调，**只用于判定字幕轨**：
      字幕轨片段 = 橙红 (R 显著大于 G/B) → 'text'
      其余一律 'nontext'（不再区分 video / audio）

    ⚠️ 2026-12-17 去掉 audio 判定：旧规则「深蓝 RGB(29,65,98) = 分离音频轨」把
    青绿色调的**视频**缩略图判成了音频轨（丹途仙路实测 RGB(1,77,82)，B-R=+81、
    G-R=+76），导致主轨丢失 + 布局自检硬失败。缩略图颜色由素材画面决定，
    本质无法反推轨道类型；类型改由 UIA 判定，猜不出就 unknown。
    """
    # S1-6：颜色判据阈值可校准（calibration track_classify.*；缺省=硬编码实测值，行为不变）
    text_margin = float(get_param('track_classify', 'text_r_over_gb', 40))
    x0 = (TR_L - WL) + int(round(60 * _HDR_SCALE))
    x1 = min((TR_L - WL) + int(round(560 * _HDR_SCALE)), img.shape[1])
    if x1 <= x0:
        return None
    reg = img[ymid - WT - 6:ymid - WT + 6, x0:x1, :3].astype(int)
    mask = (reg.max(axis=2) > 70) & ((reg.max(axis=2) - reg.min(axis=2)) > 25)
    if int(mask.sum()) < 50:
        return None
    px = reg[mask]
    r_m, g_m, b_m = float(px[:, 0].mean()), float(px[:, 1].mean()), float(px[:, 2].mean())
    # 字幕橙红实测 R-G≈67/R-B≈82；暖色视频缩略图 R-G≈16/R-B≈20；阈值 40 区分
    if r_m > g_m + text_margin and r_m > b_m + text_margin:
        return 'text'
    return 'nontext'


# 轨道类型聚类缓存（2026-12-17 性能改造）：全树遍历一次实测 4.7-5.3s，
# 而"哪一行是什么类型"在一次编辑会话内不变（新轨出现时行数会变 → 键变 → 自动重取，
# 覆盖 人声分离加音频轨 / 识别字幕加 2 条 text 轨 两种真实变化）。
_TYPE_CACHE = {}
_TYPE_TTL = 90.0


def invalidate_track_types():
    _TYPE_CACHE.clear()


# ============ 行类型提示：draft tracks 事实源（三道门 + 自动回退）============
# 2026-12-17 性能改造（#1 低风险版）：
#   问题：scan_tracks 每步都调 classify_track_ys() 走 UIA 全树，268 段草稿实测
#         单次 50–110s（≈24ms/节点），是 [extract] 阶段 956s 的最大头。
#   方案：用 draft_content.json 的 tracks 作为"行类型提示"，**只在三道门全过时**
#         采用，任何一条不满足就退回原 UIA 路径（行为与改造前逐字一致）：
#     ① 轨道数 == 像素扫描行数，且 draft 字幕轨数 == 像素橙红字幕行数；
#     ② 字幕轨以像素为准：像素判 text 的行一律 text，且映射必须让这些位置
#        正好落在 draft 的 text 轨上（对不上 → 不采用，绝不覆盖像素结论）；
#     ③ 映射方向不写死：正序/反序各算一遍，**只有唯一自洽那个**才采用
#        （两边都自洽或都不自洽 → 回退 UIA）。数组顺序约定靠证据投票，不靠假设。
#   词表与改造前一致（text/audio/video/unknown）；sticker 等归入 video（同为预设轨，
#   点击/隐藏语义一致）。
# 2026-12-18 收紧（第 0 道门）：draft 是「DRAFT_ROOT 下最近修改的那个」，不一定等于
#   界面上打开的那个（另一进程在建稿 / 恰有同轨道数的另一份草稿）。类型被采纳会直接
#   决定 hide_text_tracks_only 隐藏谁（丢层）与 _cap_pixel_text 裁谁（硬字幕），
#   所以在三道门之前先要一条**界面侧身份证据**，证据不成立一律回退 UIA。
_TYPE_HINT_CACHE = {}
_HINT_LOG_SIG = None
_ID_LOG_SIG = None

# 本会话基准（模块首次加载时刻）：草稿 mtime 晚于它才算「本次会话里被剪映写过」。
_SESSION_T0 = time.time()
_DRAFT_ID_CACHE = {}        # (hwnd, 窗口标题, draft 路径, mtime_ns, size) → (ok, 方式, 值)
_DRAFT_ID_CACHE_MAX = 8


def _draft_tracks_cached():
    """[(type, n_segments)]（draft 数组顺序）＋失败原因。按 (路径,mtime,size) 缓存。

    解析成本实测 43MB / 0.74s，远低于一次 UIA 全树（50s+），且文件不变时命中缓存。
    """
    from ui_extract_audio import _draft_path
    p = _draft_path()
    try:
        st = os.stat(p)
        key = (p, getattr(st, 'st_mtime_ns', int(st.st_mtime * 1e9)), st.st_size)
    except Exception as e:
        return None, f'draft 不可读({type(e).__name__})'
    hit = _TYPE_HINT_CACHE.get(key)
    if hit is not None:
        return hit, ''
    try:
        import io as _io
        d = json.load(_io.open(p, encoding='utf-8'))
        trs = [(str(t.get('type') or ''), len(t.get('segments') or []))
               for t in (d.get('tracks') or [])]
    except Exception as e:
        return None, f'draft 解析失败({type(e).__name__})'
    if len(_TYPE_HINT_CACHE) > 4:
        _TYPE_HINT_CACHE.clear()
    _TYPE_HINT_CACHE[key] = trs
    return trs, ''


def _norm_track_type(t: str) -> str:
    """draft 轨道类型 → 现有行类型词表（text/audio/video）。"""
    if t == 'text':
        return 'text'
    if t == 'audio':
        return 'audio'
    return 'video'


def _win_hwnd(win) -> int:
    """窗口句柄（UIA wrapper 的 NativeWindowHandle 是本地属性，不触发 UIA 查询）。"""
    try:
        return int(getattr(win, 'NativeWindowHandle', 0) or 0)
    except Exception:
        return 0


def _win_title(hwnd) -> str:
    """窗口标题（纯 Win32 GetWindowText，毫秒级；取不到返回 ''）。"""
    try:
        from ui_core import hwnd_identity_ok
        ident = hwnd_identity_ok(hwnd)
        return (ident[0] if ident else '') or ''
    except Exception:
        return ''


def _title_has_draft(title: str, name: str) -> bool:
    """标题里是否真的带了草稿名（先剥掉恒定不变的应用名，避免「剪映」误命中）。

    剪映 5.9 首页/编辑页标题都叫「剪映专业版」（见 ui_core._detect_page 注释），
    所以这条在 5.9 上实际不会成立；留着是为了「标题含草稿名」的版本/环境。
    """
    if not title or not name or len(name) < 2:
        return False
    rest = title
    for tok in ('剪映专业版', 'JianyingPro', 'Jianying', '剪映'):
        rest = rest.replace(tok, ' ')
    return name in rest


def _draft_identity_evidence(win, draft_path):
    """界面侧草稿身份证据：证明 draft_path 就是界面上当前打开的那个草稿。

    返回 (ok, 方式, 值)；ok=False 时调用方必须回退 UIA（数量/类型宁可慢也不猜）。
    按可行性择优（都不成立就是不可证）：
      title : 窗口标题里出现 draft 所在目录名 → 强证据（唯一确定性来源）；
      mtime : 标题不含草稿名（剪映 5.9 恒为「剪映专业版」）→ 弱证据「这份 draft 是
              本会话开始之后被写过的」：mtime >= 本会话基准 _SESSION_T0。
              ⚠️ 不再要求「距今 < 30 分钟」：长任务（人声分离 2h+）期间草稿可能长时间
              不被重写，加了年龄窗口会让 [extract] 阶段回退到 UIA 全树（50-110s/次），
              把提速全部抵消。只要求「本会话内被写过」即可证明它不是别的会话的旧稿。
      none  : 标题不可得且 mtime 早于本会话 → 身份不可证，回退。
    结论按 (hwnd, 标题, draft 路径, mtime, size) 缓存，同一份草稿的重复扫码零额外开销。
    """
    if not draft_path:
        return False, 'none', 'draft 路径不可得'
    hwnd = _win_hwnd(win)
    title = _win_title(hwnd)
    try:
        st = os.stat(draft_path)
        mtime_ns = int(getattr(st, 'st_mtime_ns', int(st.st_mtime * 1e9)))
        size = int(st.st_size)
    except Exception as e:
        return False, 'none', f'draft 不可读({type(e).__name__})'
    key = (hwnd, title, draft_path, mtime_ns, size)
    hit = _DRAFT_ID_CACHE.get(key)
    if hit is not None:
        return hit
    name = os.path.basename(os.path.dirname(draft_path))
    mtime = mtime_ns / 1e9
    age = time.time() - mtime
    if _title_has_draft(title, name):
        res = (True, 'title', name)
    elif mtime >= _SESSION_T0:
        res = (True, 'mtime', f'{name}/draft_content.json 本会话内写入（{age:.0f}s 前）')
    else:
        why = (f'窗口标题不含草稿名({title or "-"})' if title and name else '窗口标题不可得')
        res = (False, 'none', f'{why}，且 draft 早于本会话写入（{age / 60:.0f} 分钟前）')
    if len(_DRAFT_ID_CACHE) > _DRAFT_ID_CACHE_MAX:
        _DRAFT_ID_CACHE.clear()
    _DRAFT_ID_CACHE[key] = res
    return res


def _log_draft_identity(ok, way, val):
    """🧭 身份证据只在结论变化时打一次，避免每次扫码刷屏。"""
    global _ID_LOG_SIG
    sig = (ok, way, val)
    if sig == _ID_LOG_SIG:
        return
    _ID_LOG_SIG = sig
    if ok:
        dprint(f"  🧭 草稿身份证据: {way}={val}")
    else:
        dprint(f"  ⚠️ 草稿身份证据不成立: {way}={val}")


def _draft_identity_ok(win, draft_path):
    """(ok, 原因)：ok=True 才能采用 draft 的轨道事实；任何异常一律回退。"""
    try:
        ok, way, val = _draft_identity_evidence(win, draft_path)
    except Exception as e:
        return False, f'身份证据判定异常({type(e).__name__})'
    _log_draft_identity(ok, way, val)
    return (True, '') if ok else (False, f'草稿身份不可证: {val}')


def _type_hint_topdown(n_rows: int, text_mask: List[bool], win=None):
    """draft tracks → 屏幕自上而下的行类型列表；不可靠时返回 (None, 原因)。

    调用方必须把 None 当作"回退 UIA"，不得自己猜。
    """
    global _HINT_LOG_SIG
    trs, why = _draft_tracks_cached()
    if not trs:
        return None, why
    # 第 0 道门：草稿身份证据（没有 win 也要回退——身份无法证明就不许用 draft 定类型）
    from ui_extract_audio import _draft_path
    ok, id_why = _draft_identity_ok(win, _draft_path())
    if not ok:
        return None, id_why
    if len(trs) != n_rows:
        return None, f'轨道数不等({len(trs)}≠{n_rows})'
    arr = [_norm_track_type(t) for t, _n in trs]
    n_pix_text = sum(1 for m in text_mask if m)
    if arr.count('text') != n_pix_text:
        return None, f'字幕轨数不等(draft={arr.count("text")}≠像素={n_pix_text})'
    cands = []
    for name, seq in (('反序', list(reversed(arr))), ('正序', list(arr))):
        if all(seq[i] == 'text' for i in range(n_rows) if text_mask[i]):
            cands.append((name, seq))
    pos = [i for i, m in enumerate(text_mask) if m]
    if len(cands) != 1 and cands and not pos:
        # 第二证据（仅当没有像素字幕可投票时启用）：主轨恒在最底行是
        # find_main_track 的既有几何约定，据此看"段数唯一最多的 track"
        # 落在数组首（→数组自底向上→屏幕顺序=反序）还是数组尾（→正序）。
        # 证据不唯一（并列/在中间）→ 不回退猜测，交给 UIA。
        segs = [n for _t, n in trs]
        mx = max(segs)
        if segs.count(mx) == 1:
            i_main = segs.index(mx)
            want = '反序' if i_main == 0 else ('正序' if i_main == n_rows - 1 else None)
            if want:
                cands = [c for c in cands if c[0] == want]
                if cands:
                    dprint(f"  🧭 映射方向依据主轨证据：段数最多({mx})的 track 在数组"
                           f"{'首' if i_main == 0 else '尾'} → {want}")
    if len(cands) != 1:
        return None, f'映射不唯一自洽(字幕行={pos},候选={[c[0] for c in cands]})'
    name, seq = cands[0]
    sig = (n_rows, tuple(seq), name)
    if sig != _HINT_LOG_SIG:
        _HINT_LOG_SIG = sig
        dprint(f"  🧭 行类型取自 draft tracks（映射={name}，{n_rows} 轨）："
               f"{'/'.join(seq)}（跳过 UIA 全树）")
    return seq, ''


def _cap_pixel_text(prelim, win=None):
    """像素字幕行数 > draft 文本轨数时，只认最靠上的 N 行，其余降级为 video。

    2026-12-18 事故（五灵根废体）：draft 只有 4 轨 video/video/sticker/video（无 text 轨），
    但 classify_row_color 把 sticker 轨（ymid=1046）判成 text —— 贴纸的橙红色与字幕条
    同色，颜色上无法区分。若不修正，_cluster_text_rows 的"顶部 text 簇"会把贴纸轨并进
    字幕簇，[6] 阶段"只隐藏中文轨"时贴纸被一直留在隐藏态（成品丢贴纸）。

    只在**轨道数一致**时才裁剪（关键安全条件）：
      - 一致 → draft 与界面同步，pixel 的 text 就是误判，按 draft 的文本轨数裁剪；
      - 不一致（如字幕轨刚识别完还没落盘）→ 不动，保留 pixel 结论走 UIA 路径，
        避免把真的字幕轨降级成 video（那会让成品带硬字幕）。
    保留"最靠上"的 N 行：剪映字幕轨恒在预设轨之上，贴纸/视频轨恒在下方。
    """
    if not prelim:
        return prelim
    trs, _why = _draft_tracks_cached()
    if not trs or len(trs) != len(prelim):
        return prelim
    # 第 0 道门（与 _type_hint_topdown 同一条证据）：裁剪同样按 draft 事实改判，
    # 草稿身份不可证时不动 pixel 结论（反向风险：把真字幕轨降级 → 成品带硬字幕）。
    from ui_extract_audio import _draft_path
    if not _draft_identity_ok(win, _draft_path())[0]:
        return prelim
    n_text = sum(1 for t, _n in trs if _norm_track_type(t) == 'text')
    idx = [i for i, p in enumerate(prelim) if p['pix_text']]
    if len(idx) <= n_text:
        return prelim
    keep = set(idx[:n_text])
    dropped = []
    for i in idx:
        if i not in keep:
            prelim[i]['pix_text'] = False
            dropped.append(prelim[i]['ymid'])
    dprint(f"  ⚠️ 像素字幕行 {len(idx)} 条 > draft 文本轨 {n_text} 条（轨道数一致）→ "
           f"只认最靠上的 {n_text} 行，其余降级 video：ymid={dropped}")
    return prelim


def classify_track_ys(win, n_rows=None) -> List[Tuple[str, float]]:
    """带缓存的类型聚类（口径见 _classify_track_ys_uncached）。

    n_rows：当前亮度检测出的行数，用于把"行结构变了"纳入缓存键；
    取不到行数时传 0（与真实行数不同 → 单独一条缓存，不会串味）。
    """
    key = (_tr_key(win), get_timeline_rect(win), int(n_rows or 0))
    now = time.time()
    hit = _TYPE_CACHE.get(key)
    if hit and (now - hit[0]) <= _TYPE_TTL:
        return hit[1]
    out = _classify_track_ys_uncached(win)
    if len(_TYPE_CACHE) > 8:
        _TYPE_CACHE.clear()
    _TYPE_CACHE[key] = (now, out)
    return out


def _classify_track_ys_uncached(win) -> List[Tuple[str, float]]:
    """
    扫描时间线片段，按 Y 聚类成 (类型, y_center) 列表，按 y 排序。
    类型: 'video' | 'audio' | 'text'（字幕片段 UIA 不稳定，仅作细分参考）
    """
    clusters: List[Tuple[str, float]] = []

    def scan(ctrl, depth=0):
        if depth > 20:
            return
        fd = (_resolve_prop(ctrl, PROPERTY_ID_FULLDESC) or '').strip()
        if fd.startswith(('MTLSVideoP:', 'MTLSTextP:', 'MTLSText:')):
            try:
                r = ctrl.BoundingRectangle
                cy = (int(r.top) + int(r.bottom)) / 2
            except Exception:
                cy = None
            if cy:
                label = fd.split(':', 1)[1] if ':' in fd else fd
                if fd.startswith('MTLSText'):
                    cat = 'text'
                elif 'pipeline_sx' in label.lower() or 'audio' in label.lower():
                    cat = 'audio'
                else:
                    cat = 'video'
                clusters.append((cat, cy))
        try:
            for c in ctrl.GetChildren():
                scan(c, depth + 1)
        except Exception:
            pass

    scan(win, 0)

    # Y 聚类（间距 <25 视为同一轨道）
    clusters.sort(key=lambda x: x[1])
    grouped: List[Tuple[str, float]] = []
    for cat, cy in clusters:
        if grouped and abs(cy - grouped[-1][1]) < 25:
            # 同轨道的片段，更新平均 y（类型以第一条为准）
            pass
        else:
            grouped.append((cat, cy))
    return grouped


# ============ 完整扫描 ============
def scan_tracks(win) -> Tuple[list, np.ndarray, int, int, int, int]:
    """
    完整扫描当前时间线轨道。
    返回 (rows, img, WL, WT, WW, eye_x)
      rows: [{'type': str, 'y_top': int, 'y_bot': int, 'ymid': int, 'hidden': bool}]
             按 y 从上到下排序
    """
    WL, WT, WW, WH = get_window_rect(win)
    tr = get_timeline_rect(win)
    if not tr:
        dprint("scan_tracks: 找不到 MainTimeLineRoot")
        invalidate_timeline_rect(win)
        _set_header_geom(win, WL, None, WW, WT, WH)   # 兜底：origin=窗口左缘
        return [], None, WL, WT, WW, 0
    TR_T, TR_B = tr[1], tr[3]
    _set_header_geom(win, WL, tr[0], WW, WT, WH)       # S3-B1：锚定时间线左缘

    img = np.array(capture_region(WL, WT, WW, WH))
    raw_rows = detect_track_rows(img, WL, WT, WW, TR_T, TR_B, tr[0], _HDR_SCALE)

    # 先出像素行（颜色只判字幕 + 眼睛状态），再尝试用 draft tracks 定类型；
    # 提示不可靠 → 完整走改造前的 UIA 路径（第 0 道门 + 三道门见 _type_hint_topdown）
    prelim = []
    for a, b in raw_rows:
        ymid = (a + b) // 2
        prelim.append({
            'y_top': a, 'y_bot': b, 'ymid': ymid,
            'pix_text': classify_row_color(img, WL, WT, ymid, tr[0]) == 'text',
            'hidden': is_row_hidden(img, WL, WT, WW, ymid),
        })
    # 像素字幕误判裁剪（贴纸轨橙红与字幕条同色，见 _cap_pixel_text）
    prelim = _cap_pixel_text(prelim, win)
    hint, hint_why = _type_hint_topdown(len(prelim), [p['pix_text'] for p in prelim], win)
    if hint is not None:
        return ([{'type': hint[i], 'y_top': p['y_top'], 'y_bot': p['y_bot'],
                  'ymid': p['ymid'], 'hidden': p['hidden']}
                 for i, p in enumerate(prelim)],
                img, WL, WT, WW, get_eye_x(WL, WW))
    if hint_why and prelim:
        dprint(f"  ↪️ 行类型提示不可用（{hint_why}）→ 回退 UIA 全树")

    # ---- 以下为改造前的 UIA 路径（保留对照，提示不可用时逐字生效）----
    # UIA 优先（video/audio 检测稳定）；UIA 无信息时用颜色判 text
    # n_rows 进类型缓存键：行结构一变（加音频轨/加字幕轨）就重取，不吃旧缓存
    type_ys = classify_track_ys(win, n_rows=len(prelim))
    rows = []
    for p in prelim:
        ymid = p['ymid']
        uia_cat = None
        best_d = 30
        for t, ty in type_ys:
            d = abs(ty - ymid)
            if d < best_d:
                best_d = d
                uia_cat = t
        if uia_cat in ('video', 'audio'):
            cat = uia_cat
        elif uia_cat == 'text':
            cat = 'text'
        else:
            # 方案A（2026-12-17）：UIA 没给类型时，颜色**只判字幕**（橙红稳定），
            # 不再由颜色推断 video/audio —— 青绿素材会被误判成音频轨（见
            # classify_row_color 注释）。猜不出就是 unknown，布局自检对 unknown
            # 只 warn 不硬失败；主轨定位也改成了几何法（find_main_track）。
            cat = 'text' if p['pix_text'] else 'unknown'
        rows.append({
            'type': cat,
            'y_top': p['y_top'], 'y_bot': p['y_bot'], 'ymid': ymid,
            'hidden': p['hidden'],
        })
    return rows, img, WL, WT, WW, get_eye_x(WL, WW)


# ============ 轨道控制（状态感知 + 自校准点击）============
_EYE_X_CACHE = None   # 校准成功的眼睛列偏移（相对 WL 固定像素），会话内复用


def _eye_candidates():
    """眼睛列候选逻辑偏移（相对时间线左缘）：JSON校准 > 实测概率排序"""
    # 实测所有行眼睛统一 x≈74（旧注释"主轨≈125"是误判，已证伪）
    base = [75, 95, 55, 115, 125, 135, 45, 155, 175, 195, 215]
    cal = _calib_eye_offset()
    if cal:
        if cal in base:
            base.remove(cal)
        base.insert(0, cal)
    return base


def _calib_eye_offset():
    """JSON 里的眼睛列偏移（track_header.eye_x，环境指纹匹配才生效）"""
    return get_param('track_header', 'eye_x', None)


def _row_icon_anchor(img, WT, ymid, scale):
    """从行内亮列反推图标列原点（第一段亮列=类型图标，逻辑偏移 icon_l_offset）。
    返回 origin（截图坐标，相对窗口左缘）或 None；用于点击前的经验锚定，
    对 100%/150% 缩放、窗口内缩差异都稳（不依赖固定像素）。"""
    h = img.shape[0]
    y0 = max(0, ymid - WT - 10)
    y1 = min(h, ymid - WT + 10)
    x_max = min(img.shape[1], int(round(340 * max(scale, 1.0))))
    if y1 <= y0 or x_max <= 1:
        return None
    col = img[y0:y1, 0:x_max, :3].astype(int).max(axis=(0, 2))
    runs, s = [], None
    for i, v in enumerate(col):
        if v > 90 and s is None:
            s = i
        elif v <= 90 and s is not None:
            if i - s >= 4:
                runs.append((s + i - 1) // 2)
            s = None
    if s is not None and x_max - s >= 4:
        runs.append((s + x_max - 1) // 2)
    if not runs:
        return None
    off_l, _ = _icon_offsets()
    return runs[0] - int(round(off_l * scale))


def _eye_click_xs(img, WL, WT, WW, ymid):
    """眼睛列点击候选（绝对 x，按优先级）：
    ① calibration JSON（track_header.eye_x，准入已实测确认 → 首选，run9 教训）
    ② 会话缓存（已验证命中的物理偏移，原样复用）
    ③ 行内亮列经验锚定（calibration 失效时的备选）
    ④ 逻辑偏移候选：内缩帧 / 旧口径帧交替兜底
    根因：run9 经验锚定 icon_l_offset+5=83 vs calibration eye_x=78 差 5px，
    经验锚定插队导致重试 3 次；calibration 是准入实测值，必须排首位。
    """
    model = WL + _hdr_x(_eye_x_offset())
    xs = []

    def add(x, tag=''):
        x = int(round(x))
        if x not in xs:
            xs.append(x)

    # ① calibration JSON（准入已校准 → 最可信）
    add(model, 'calibration')
    dprint(f"  📌 眼睛列首选: calibration track_header.eye_x → x={model}")

    # ② 会话缓存（曾验证命中的物理偏移）
    if _EYE_X_CACHE:
        add(WL + int(_EYE_X_CACHE), 'cache')

    # ③ 经验锚定（calibration 失效时的备选，与 model 差 5px 以内才纳入）
    a = _row_icon_anchor(img, WT, ymid, _HDR_SCALE)
    if a is not None:
        emp = WL + a + int(round(_eye_x_offset() * _HDR_SCALE))
        if abs(emp - model) <= int(round(20 * max(_HDR_SCALE, 1.0))):
            add(emp, '经验锚定')
            dprint(f"  📌 眼睛列备选: 经验锚定 → x={emp}（Δ={emp - model}px）")

    # ④ 其他候选兜底
    for off in _eye_candidates():
        add(WL + _hdr_x(off))
        add(WL + _hdr_x(off) + _HDR_INSET)
    return xs or [model]


def _click_icon(win, x, y) -> bool:
    """点击轨道头图标前先确保剪映在前台，且点击点确实属于剪映窗口。

    准入实测事故：恢复到最后一两行时前台被其他应用抢走，pyautogui 的点击
    打到了别的窗口，轨道状态不翻转，被误判为「该行不响应锁列/眼睛点击」。
    """
    from ctypes import wintypes
    u = ctypes.windll.user32
    try:
        hwnd = int(getattr(win, 'NativeWindowHandle', 0) or 0)
    except Exception:
        hwnd = 0
    if hwnd:
        if u.GetForegroundWindow() != hwnd:
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0003)   # HWND_TOPMOST, NOSIZE|NOMOVE
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
            time.sleep(0.15)
        class _POINT(ctypes.Structure):
            _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]
        h = u.WindowFromPoint(_POINT(int(x), int(y)))
        root = int(u.GetAncestor(h, 2) or h) if h else 0
        if root != hwnd:
            dprint(f'  ⚠️ 图标点击点 ({x},{y}) 不在剪映窗口（hit={root}），重新激活后重试')
            u.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0003)
            return False
    try:
        pyautogui.click(x, y)
    finally:
        if hwnd:
            time.sleep(0.15)
            u.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0003)   # 取消置顶
    return True


def _refocus_jianying(win) -> bool:
    """best-effort 把剪映拉回前台。

    光标落不到滚动锚点（scroll_not_delivered / cursor_not_at_anchor）大多不是
    坐标算错，而是前台被别的应用抢走：moveTo 到位后瞬间被系统/别的窗口挪走，
    0.15s 后的读回就判未到位。重试前先把剪映激活回前台，比盲目重扫同一个失焦
    状态更可能恢复。复用 _click_icon 验证过的置顶激活绕法；任何异常都吞掉，
    绝不阻断主流程，拿不到 hwnd 直接返回 False。
    """
    u = ctypes.windll.user32
    try:
        hwnd = int(getattr(win, 'NativeWindowHandle', 0) or 0)
    except Exception:
        hwnd = 0
    if not hwnd:
        return False
    try:
        if u.GetForegroundWindow() == hwnd:
            return True
        u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0003)   # HWND_TOPMOST, NOSIZE|NOMOVE
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        u.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0003)   # 取消置顶
        return True
    except Exception:
        return False


def _set_row_hidden(win, eye_x, ymid, want_hidden: bool, label="", max_retry=10) -> bool:
    """
    把指定行设置为目标状态：读状态→不符才点→点完验证。
    点击位置自校准：依次尝试候选偏移，命中（状态翻转）后缓存供后续行复用。
    返回最终是否达标。
    """
    global _EYE_X_CACHE
    WL, WT, WW, WH = get_window_rect(win)
    _ensure_geom(win, WL, WT, WW, WH)   # S3-B1：眼睛列同样锚定时间线左缘
    xs = None
    for attempt in range(max_retry):
        img = np.array(capture_region(WL, WT, WW, WH))
        if is_row_hidden(img, WL, WT, WW, ymid) == want_hidden:
            return True
        if xs is None:
            xs = _eye_click_xs(img, WL, WT, WW, ymid)
        x = xs[min(attempt, len(xs) - 1)]
        off = x - WL
        op_mark('点击眼睛',
                f'ymid={ymid} → {"隐藏" if want_hidden else "显示"} {label} '
                f'@({x},{ymid}) 尝试{attempt + 1}')
        dprint(f"  点击眼睛 @ ({x}, {ymid}) {label} (尝试{attempt+1}, x偏移{off})")
        if not _click_icon(win, x, ymid):
            time.sleep(0.3)
            continue
        time.sleep(0.7)   # 等隐藏/显示动画完成再检测
        # 立即验证是否翻转，翻转则缓存该偏移
        img2 = np.array(capture_region(WL, WT, WW, WH))
        if is_row_hidden(img2, WL, WT, WW, ymid) == want_hidden:
            if _EYE_X_CACHE != off:
                dprint(f"  📌 眼睛列校准成功: x偏移 {off}")
                _EYE_X_CACHE = off
            return True
    return False


def hide_tracks_except_main(win) -> List[int]:
    """
    只保留主视频轨（双重校验版：M1 最底 video + M2 封面按钮），其余行全部隐藏。
    剪映主轨恒在最底部。返回被隐藏的行的索引列表。

    主轨识别失败直接抛异常：绝不拿最底行/下方预设轨顶替——那样"只隐藏预设轨"
    会变成"隐藏主轨"，上一轮事故就是这么发生的。
    """
    rows, img, _, _, _, eye_x = scan_tracks(win)
    if not rows:
        raise RuntimeError('hide_tracks_except_main: 没找到任何轨道行')
    main, _m2 = find_main_track(win, rows, img)
    if main is None:
        raise RuntimeError('hide_tracks_except_main: 主轨识别失败（M2 封面校验未过），'
                           '拒绝用最底行顶替')
    keep_idx = next(i for i, r in enumerate(rows) if r is main)
    dprint(f"轨道行 ({len(rows)}): {[(r['type'], r['hidden']) for r in rows]}  保留主轨: 行{keep_idx}")

    hidden_idx = []
    for i, r in enumerate(rows):
        want = i != keep_idx
        if _set_row_hidden(win, eye_x, r['ymid'], want, f"行{i}[{r['type']}]"):
            if want:
                hidden_idx.append(i)
        else:
            dprint(f"  ⚠️ 行 {i} [{r['type']}] 设置 hidden={want} 失败")
    return hidden_idx


def hide_tracks_except(win, keep_types: List[str]) -> List[int]:
    """
    隐藏除 keep_types 外的所有轨道（状态感知+点击后验证重试）。
    返回被隐藏的行的索引列表。
    """
    rows, _, _, _, _, eye_x = scan_tracks(win)
    if not rows:
        dprint("hide_tracks_except: 没找到轨道行")
        return []
    dprint(f"轨道行 ({len(rows)}): {[(r['type'], r['hidden']) for r in rows]}  保留: {keep_types}")

    hidden_idx = []
    for i, r in enumerate(rows):
        want = r['type'] not in keep_types
        if _set_row_hidden(win, eye_x, r['ymid'], want, f"[{r['type']}]"):
            if want:
                hidden_idx.append(i)
        else:
            dprint(f"  ⚠️ 行 {i} [{r['type']}] 设置 hidden={want} 失败")
    return hidden_idx


def unhide_all_tracks(win) -> List[int]:
    """解除所有轨道的隐藏（点击后验证重试）。"""
    rows, _, _, _, _, eye_x = scan_tracks(win)
    restored = []
    for i, r in enumerate(rows):
        if r['hidden']:
            if _set_row_hidden(win, eye_x, r['ymid'], False, f"恢复 [{r['type']}]"):
                restored.append(i)
            else:
                dprint(f"  ⚠️ 行 {i} 恢复失败")
    if not restored and not any(r['hidden'] for r in rows):
        dprint("所有轨道均可见")
    return restored


def unlock_all_tracks(win) -> List[int]:
    """解除所有轨道的锁定（收尾用，与 unhide_all_tracks 配对：先解锁再恢复可见）。"""
    rows, img, WL, WT, WW, _ = scan_tracks(win)
    unlocked = []
    for i, r in enumerate(rows):
        if is_row_locked(img, WT, r['ymid']):
            if lock_track(win, r['ymid'], want_locked=False):
                unlocked.append(i)
            else:
                dprint(f"  ⚠️ 行 {i} 解锁失败")
    if not unlocked:
        dprint("所有轨道均未锁定")
    return unlocked


def _light_row_state(win, WL, WT, WW, WH, rows):
    """轻量状态复检：只抓一次全窗截图，按已知 y 判眼睛/锁定像素。
    不做 UIA 枚举、不做类型分类——restore 收尾只需要知道「还是不是锁着/藏着」。
    返回 (img, still_locked[], still_hidden[])。"""
    img = np.array(capture_region(WL, WT, WW, WH))
    still_locked = [r['ymid'] for r in rows if is_row_locked(img, WT, r['ymid'])]
    still_hidden = [r['ymid'] for r in rows if is_row_hidden(img, WL, WT, WW, r['ymid'])]
    return img, still_locked, still_hidden


# ============ 可视区判定 + 多态纵向滚动 ============
# 不设固定优先级：实测同一台机器上 wheel / scrollbar 的有效性会随轮次变化
# （上一轮只有滚轮有位移，本轮只有滚动条有位移），任何固定顺序都会白跑两轮。
# 改为轮转起手：每轮从上一次成功模态的下一个开始试，谁先产生位移就用谁。
# 已删除 keyboard 模态（点工具条 + PageUp/PageDown）：实测点击后零位移，
# 滚动全部由 wheel / scrollbar 完成，该模态只贡献一次落在图标行内的风险点击。
SCROLL_MODES = ('wheel', 'scrollbar')
_SCROLL_ORDER_START = 0     # 轮转起手索引（相对 SCROLL_MODES）


def _safe_timeline_rect(win):
    """时间线 rect；取不到返回 None（不抛异常，调用方按"滚动不可用"处理）"""
    try:
        return get_timeline_rect(win)
    except Exception:
        return None


def _row_in_view(ymid, tr, edge=4) -> bool:
    """行中心是否落在时间线可视纵向区间内。tr=None 时不做判断（视为可见）。"""
    if not tr:
        return True
    return int(tr[1]) + edge <= int(ymid) <= int(tr[3]) - edge


def _light_scan(win):
    """
    只跑亮度行检测（不枚举 UIA，~0.8s），返回 (rows, tr, img, WL, WT)。
    用途：判断"某个 ymid 上现在还是不是那一行"，以及"还有没有轨道在视口外"。
    """
    WL, WT, WW, WH = get_window_rect(win)
    tr = _safe_timeline_rect(win)
    if not tr:
        return [], None, None, WL, WT
    try:
        _set_header_geom(win, WL, tr[0], WW, WT, WH)
        img = np.array(capture_region(WL, WT, WW, WH))
        spans = detect_track_rows(img, WL, WT, WW, tr[1], tr[3], tr[0], _HDR_SCALE)
    except Exception as e:
        dprint(f"  ⚠️ 轻量行检测失败: {e}")
        return [], tr, None, WL, WT
    rows = []
    for a, b in spans:
        ymid = (a + b) // 2
        rows.append({'type': 'unknown', 'y_top': a, 'y_bot': b, 'ymid': ymid,
                     'hidden': is_row_hidden(img, WL, WT, WW, ymid)})
    return rows, tr, img, WL, WT


def _icon_strip_img(win, WL, WT, WW, WH):
    """只截时间线左侧图标列条带（整窗高）。

    为什么截条带：行检测/隐藏判定/锁定判定全部只读 x∈[0,140 逻辑px] 的图标列，
    全窗截图 0.07s 本来就是廉价项，真正贵的是 UIA 取 rect（4.5s）。
    条带 + rect 缓存后，单次扫描降到 ~0.02s，可以代替逐行 _light_scan。
    口径不变：截图起点 = 窗口左缘、高度 = 整窗，所以图内 x/y 下标仍是
    "窗口相对"，detect_track_rows / is_row_hidden / is_row_locked 可原样复用。
    """
    w = min(int(WW), max(int(round(260 * _HDR_SCALE)), int(_hdr_x(140)) + 10))
    return np.array(capture_region(WL, WT, w, WH))


def _strip_scan(win, rows_hint=None, tr=None):
    """条带轻扫：返回 (rows, tr, img, WL, WT)。行类型沿用 rows_hint（自己不跑 UIA 聚类）。

    与 _light_scan 的区别只有一个：不截全窗、不重新枚举 UIA（rect 走缓存）。
    rows_hint 只用于把"这一行是什么类型"接续下来，探测到的 y/隐藏态仍以本次实测为准。

    缓存自证（2026-12-18，见 _TR_CACHE 注释）：左侧面板停靠展开会把时间线右推
    约 541px，而缓存键看不出这个变化。这里用「本函数本来就要做的行扫描」当探针：
    用缓存 rect 扫不到任何行 → 作废缓存并重取 rect；新 rect 不同说明布局真变了，
    用新 rect 再扫一次（只重扫一次）。扫得到行就说明缓存仍有效，正常路径零额外开销。
    """
    WL, WT, WW, WH = get_window_rect(win)
    tr_explicit = tr is not None
    tr = tr or get_timeline_rect(win)
    if not tr:
        invalidate_timeline_rect(win)
        tr = get_timeline_rect(win, ttl=0)
    if not tr:
        return [], None, None, WL, WT
    spans = []
    img = None
    for _attempt in (0, 1):
        try:
            _set_header_geom(win, WL, tr[0], WW, WT, WH)
            img = _icon_strip_img(win, WL, WT, WW, WH)
            spans = detect_track_rows(img, WL, WT, WW, tr[1], tr[3], tr[0], _HDR_SCALE)
        except Exception as e:
            dprint(f"  ⚠️ 条带行检测失败: {e}")
            return [], tr, None, WL, WT
        if spans or tr_explicit:
            break
        key = _tr_key(win)
        now = time.time()
        if now - _TR_REVALIDATE_TS.get(key, 0.0) < _TR_REVALIDATE_GAP_S:
            break          # 刚自证过（时间线确实是空的），别再付一次 UIA
        _TR_REVALIDATE_TS[key] = now
        invalidate_timeline_rect(win)
        fresh = get_timeline_rect(win, ttl=0)
        if not fresh or tuple(fresh) == tuple(tr):
            break          # 重取无变化：rect 本身没问题，扫不到行是内容为空
        dprint(f"  ↻ 时间线 rect 缓存失效（缓存 rect 扫不到行）→ 重取 "
               f"{tuple(tr)} → {tuple(fresh)}，按新 rect 重扫一次")
        tr = fresh
    rows = []
    for a, b in spans:
        ymid = (a + b) // 2
        cat = 'unknown'
        if rows_hint:
            cand = min(rows_hint, key=lambda r: abs(r['ymid'] - ymid))
            if abs(cand['ymid'] - ymid) <= 40:
                cat = cand.get('type') or 'unknown'
        rows.append({'type': cat, 'y_top': a, 'y_bot': b, 'ymid': ymid,
                     'hidden': is_row_hidden(img, WL, WT, WW, ymid)})
    return rows, tr, img, WL, WT


def _ymid_present(ymid, spans, tol=6) -> bool:
    """ymid 是否落在某个已检测到的行带内（容差 tol）"""
    return any(a - tol <= int(ymid) <= b + tol for a, b in spans)


def _scroll_anchor(tr):
    """滚轮落点：时间线中右部。避开左侧轨道头图标列，避免误点锁定/眼睛。"""
    left, top, right, bottom = (int(v) for v in tr[:4])
    x = right - max(40, (right - left) // 10)
    y = (top + bottom) // 2
    return x, y


_TOP_BANDS_CACHE = {}


def _timeline_top_bands(win, tr):
    """像素定位时间线顶部几何：图标行下边界分割线 / 标尺带（滚动落点自检用）。

    判据：时间线内部 x 区间内整宽近黑（RGB max < 28）像素占比 > 0.9 的连续行为
    分割线。实测 2560x1368：上方分割线 753-761，工具条图标行 762-811，
    标尺/时间码带 812-830。返回 {'ok','iconrow_top','iconrow_bottom',
    'ruler_top','ruler_bottom','bands'}；检测不到 ok=False（调用方须拒绝点击）。
    """
    WL, WT, WW, WH = get_window_rect(win)
    key = (getattr(win, 'NativeWindowHandle', 0), WL, WT, WW, WH,
           int(tr[0]), int(tr[1]), int(tr[2]), int(tr[3]))
    if key in _TOP_BANDS_CACHE:
        return _TOP_BANDS_CACHE[key]
    out = {'ok': False, 'bands': [], 'iconrow_top': int(tr[1]),
           'iconrow_bottom': None, 'ruler_top': None, 'ruler_bottom': None}
    try:
        img = np.array(capture_region(WL, WT, WW, WH)).astype(int)
    except Exception as e:
        out['error'] = f'{type(e).__name__}: {e}'
        _TOP_BANDS_CACHE[key] = out
        return out
    t0 = int(tr[1]) - WT
    x0 = max(0, int(tr[0]) - WL + 500)
    x1 = min(img.shape[1], int(tr[2]) - WL - 400)
    y0 = max(0, t0 - 25)
    y1 = min(img.shape[0], t0 + 150)
    if x1 <= x0 or y1 <= y0:
        out['error'] = f'扫描区间无效 x=[{x0},{x1}) y=[{y0},{y1})'
        _TOP_BANDS_CACHE[key] = out
        return out
    dark = (img[y0:y1, x0:x1].max(axis=2) < 28).mean(axis=1)
    bands, i = [], 0
    while i < len(dark):
        if dark[i] > 0.9:
            j = i
            while j + 1 < len(dark) and dark[j + 1] > 0.9:
                j += 1
            bands.append((y0 + i + WT, y0 + j + WT))
            i = j + 1
        else:
            i += 1
    below = [b for b in bands if b[0] >= int(tr[1])]
    out['bands'] = bands
    if below:
        out['iconrow_bottom'] = below[0][1]
        out['ruler_top'] = below[0][1] + 1
        out['ruler_bottom'] = (below[1][0] - 1) if len(below) > 1 else below[0][1] + 30
        out['ok'] = True
    else:
        out['error'] = f'未找到图标行下边界分割线（bands={bands}）'
    _TOP_BANDS_CACHE[key] = out
    return out


def _avoid_icon_row(bands, y):
    """落在工具条图标行内的 y 挪到图标行下边界之下；返回 (y, adjusted)。"""
    if not bands.get('ok') or bands.get('iconrow_bottom') is None:
        return y, False
    if int(bands['iconrow_top']) <= int(y) <= int(bands['iconrow_bottom']):
        return int(bands['iconrow_bottom']) + 8, True
    return y, False


def _root_hwnd(h) -> int:
    """窗口的顶层祖先（GA_ROOT=2）；取不到返回 0。"""
    try:
        return int(ctypes.windll.user32.GetAncestor(int(h), 2) or 0)
    except Exception:
        return 0


def _cursor_pos():
    """读取系统光标坐标；API 异常返回 None（由调用方决定是否放行）。"""
    try:
        class POINT(ctypes.Structure):
            _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]
        p = POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
        return int(p.x), int(p.y)
    except Exception:
        return None


def _cursor_at(x, y, tol=3) -> bool:
    """系统光标是否已落在 (x, y)（±tol）；用于确认 moveTo 真的生效。"""
    pos = _cursor_pos()
    if pos is None:
        return True     # API 异常时不误判为未送达
    return abs(pos[0] - int(x)) <= tol and abs(pos[1] - int(y)) <= tol


def _scroll_delivery_problem(win, x, y, tr) -> str:
    """滚动注入前的送达断言：剪映在前台 + 落点归剪映 + 落点在时间线内。

    返回空串 = 可以注入；非空 = 没送出去的明确原因。
    **不满足就按 not_sent 上报，绝不把"根本没滚"记成"执行了但零位移"**
    —— 后者会被到顶判据（连续零位移）当成"已在顶部"，属于假阴性。
    """
    hwnd = int(getattr(win, 'NativeWindowHandle', 0) or 0)
    if not hwnd:
        return 'no_hwnd'
    u = ctypes.windll.user32
    try:
        fg = int(u.GetForegroundWindow() or 0)
    except Exception:
        fg = 0
    if not (fg == hwnd or (fg and _root_hwnd(fg) == hwnd)):
        return f'window_not_foreground(fg={fg}, jy={hwnd})'
    if not (int(tr[0]) <= int(x) <= int(tr[2]) and
            int(tr[1]) <= int(y) <= int(tr[3])):
        return f'anchor_outside_timeline(x={x}, y={y}, tr={list(tr[:4])})'
    try:
        class POINT(ctypes.Structure):
            _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]
        h = int(u.WindowFromPoint(POINT(int(x), int(y))) or 0)
    except Exception:
        h = 0
    if not (h == hwnd or (h and _root_hwnd(h) == hwnd)):
        # 2026-12-17：只打 hwnd 无法定位是谁在遮挡。实测命中窗口是
        # MiniHomePagePro.exe 的 'RocketView'（62x225 小窗压在音频面板滚动条上），
        # 导致 scrollbar/wheel 两种模态全部 not_delivered。这里补上进程名与标题。
        _who = ''
        try:
            import win32gui
            import win32process
            import psutil
            _title = (win32gui.GetWindowText(h) or '')[:40]
            _, _pid = win32process.GetWindowThreadProcessId(h)
            _pname = psutil.Process(_pid).name() if _pid else '?'
            _r = win32gui.GetWindowRect(h)
            _who = f' title={_title!r} proc={_pname} pid={_pid} rect={_r}'
        except Exception:
            pass
        return f'point_not_on_jianying(hwnd_at_point={h}{_who})'
    return ''


def _point_owned(win, x, y) -> bool:
    """该屏幕点是否真的属于剪映窗口（顶层祖先比对）。API 异常时放行（不误判）。"""
    hwnd = int(getattr(win, 'NativeWindowHandle', 0) or 0)
    if not hwnd:
        return True
    try:
        class POINT(ctypes.Structure):
            _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]
        h = int(ctypes.windll.user32.WindowFromPoint(POINT(int(x), int(y))) or 0)
    except Exception:
        return True
    return h == hwnd or (h and _root_hwnd(h) == hwnd)


def _scroll_once(win, direction, mode, tr):
    """执行一次指定模态的滚动。

    返回 {'sent': bool, 'reason': str, 'x': int, 'y': int}：
      - sent=False → **事件根本没送出去**（前台/落点/光标断言失败），
        调用方必须记 not_sent，不能当成"执行了但零位移"；
      - sent=True  → 事件已发出，是否有位移由调用方用 _light_scan 前后比对。
    未知模态仍抛 ValueError（配置错误，不是送达问题）。

    2026-12-17：落点归属自选。实测 MiniHomePagePro.exe 的 'RocketView'
    小窗（2468,630)-(2561,968）长驻在时间线右缘，scrollbar 模态固定落点
    (right-10, top+60) 正好被它压住 → 每次上滚都 not_delivered 白试一轮。
    改为在候选落点里挑"确实归剪映"的那个：scrollbar 先换抓取端（上/下镜像），
    再向右缘内侧微移；wheel 依次向时间线中部内移。全都归别人的话仍按原落点
    上报 not_sent（不伪装成功）。
    """
    left, top, right, bottom = (int(v) for v in tr[:4])
    down = direction == 'down'
    y_to = None
    if mode == 'wheel':
        x, y = _scroll_anchor(tr)
        y, adjusted = _avoid_icon_row(_timeline_top_bands(win, tr), y)
        if adjusted:
            dprint(f"  ⚠️ wheel 落点落在图标行内，已下移到 y={y}（标尺带）")
        # 轮子落点内移候选（避开右缘常驻悬浮窗）
        span = max(1, right - left)
        primary = x
        for cand in (primary, right - span // 4, left + span // 2, left + span // 3):
            if _point_owned(win, cand, y):
                if cand != primary:
                    dprint(f"  📌 wheel 落点被遮挡 → 内移 x={primary} → {cand}")
                x = cand
                break
    elif mode == 'scrollbar':
        bands = _timeline_top_bands(win, tr)
        ys = [((bottom - 60), (bottom - 160))] if down else [((top + 60), (top + 160))]
        ys.append(((top + 60), (top + 160)) if down else ((bottom - 60), (bottom - 160)))
        xs = [right - 10, right - 16, right - 22, right - 30]
        chosen = None
        for (gy, ty) in ys:
            gy, a1 = _avoid_icon_row(bands, gy)
            ty, a2 = _avoid_icon_row(bands, ty)
            if a1 or a2:
                dprint(f"  ⚠️ scrollbar 落点落在图标行内，已下移：{gy}→{ty}")
            for cx in xs:
                if _point_owned(win, cx, gy):
                    chosen = (cx, gy, ty)
                    break
            if chosen:
                break
        if chosen:
            x, y, y_to = chosen
            if (x, y) != (right - 10, (bottom - 60) if down else (top + 60)):
                dprint(f"  📌 scrollbar 落点被遮挡 → 改用 ({x},{y})→拖到 ({x},{y_to})")
        else:
            x = right - 10
            y = (bottom - 60) if down else (top + 60)
            y_to = (bottom - 160) if down else (top + 160)
            dprint(f"  ⚠️ scrollbar 候选落点全部归其它窗口（遮挡）→ 仍按原落点上报")
    else:
        raise ValueError(f'未知滚动模态 {mode}')

    why = _scroll_delivery_problem(win, x, y, tr)
    if why:
        return {'sent': False, 'reason': why, 'x': x, 'y': y}
    actual = None
    for attempt in range(1, 4):
        pyautogui.moveTo(x, y)
        time.sleep(0.15)   # 等 Windows 完成异步光标移动，再读取位置
        if _cursor_at(x, y):
            break
        actual = _cursor_pos()
        dprint(f"  ⚠️ 光标未到位（第 {attempt}/3 次）：目标=({x},{y})，实际={actual}")
    else:
        reason = f'cursor_not_at_anchor(target=({x},{y}), actual={actual}, attempts=3)'
        return {'sent': False, 'reason': reason, 'x': x, 'y': y, 'actual': actual}

    if mode == 'wheel':
        pyautogui.scroll(-600 if down else 600, x=x, y=y)
    else:
        pyautogui.dragTo(x, y_to, duration=0.3)
    return {'sent': True, 'reason': '', 'x': x, 'y': y}


def _moved_toward(sig0, sig1, direction):
    """sig1 相对 sig0 是否朝 direction 方向有**实质**位移。

    只看「sig 变了没」会被反向位移蒙混：到顶后 wheel 已零位移，但
    scrollbar 若朝反方向推（行数减少 / 顶部行被推走），sig 也会变，
    于是被误判为「生效」，导致回顶 / 覆盖预扫永远不收敛。

    up  = 看上方：应露出更靠上的新行（min 减小），或行整体下移；
    down= 看下方：应露出更靠下的新行（max 增大），或行整体上移。
    方向相反或原地抖动 → 不算有效位移。
    """
    if not sig0 or sig1 == sig0:
        return False
    if direction == 'up':
        new_above = any(y < min(sig0) for y in sig1)
        shifted = (len(sig1) == len(sig0) and
                   (sum(sig1) - sum(sig0)) > len(sig0))  # 平均每行下移 >1px
        return bool(new_above or shifted)
    else:
        new_below = any(y > max(sig0) for y in sig1)
        shifted = (len(sig1) == len(sig0) and
                   (sum(sig0) - sum(sig1)) > len(sig0))
        return bool(new_below or shifted)


def scroll_timeline_vertical(win, direction='down', modes=SCROLL_MODES) -> dict:
    """
    多态纵向滚动时间线：wheel / scrollbar **轮转起手**，谁有位移就用谁。
    down=看下方轨道，up=看上方轨道。

    不设固定优先级：本机实测模态有效性逐轮变化（上一轮只有滚轮动，这一轮只有
    滚动条动），固定顺序会让每轮都先白试一遍无效模态。维护一个模块级
    轮转索引：本次从上次命中的下一个模态开始试，命中后索引后移；全失败也后移，
    保证下一轮起手模态与这一轮不同。

    每个模态执行后对比亮度行检测的 y 集合：真的动了才算生效，没动记为该模态无位移。
    注入前有送达断言（剪映在前台 + 落点在时间线内 + 落点归剪映）：断言失败记
    status='not_sent'，两个模态都没送出去时 reason='not_delivered'（不冒充零位移）。
    返回 {'ok','mode','tried','reason'}；reason ∈ ok / no_timeline_rect /
    not_delivered / all_modes_failed，**不静默跳过**。
    """
    global _SCROLL_ORDER_START
    rows0, tr, _img, _WL, _WT = _light_scan(win)
    if not tr:
        dprint("  ⚠️ 滚动不可用：拿不到时间线 rect")
        return {'ok': False, 'mode': None, 'tried': [], 'reason': 'no_timeline_rect'}
    sig0 = tuple(r['ymid'] for r in rows0)
    order = tuple(modes)
    n = len(order) or 1
    start = _SCROLL_ORDER_START % n
    ordered = order[start:] + order[:start]
    dprint(f"  滚动模态轮转起手: {ordered[0]}（上次起手索引={start}）")
    tried = []
    for mode in ordered:
        try:
            d = _scroll_once(win, direction, mode, tr)
        except Exception as e:
            tried.append({'mode': mode, 'ok': False, 'status': 'error',
                          'error': str(e)})
            dprint(f"  ⚠️ 滚动模态 {mode} 不可用: {e}")
            continue
        if not d.get('sent'):
            why = d.get('reason') or 'unknown'
            tried.append({'mode': mode, 'ok': False, 'status': 'not_sent',
                          'error': why})
            dprint(f"  ⛔ 滚动模态 {mode} 未送达（{why}）——不计为无位移")
            continue
        time.sleep(0.6)
        rows1, _tr, _img1, _wl1, _wt1 = _light_scan(win)
        sig1 = tuple(r['ymid'] for r in rows1)
        moved = _moved_toward(sig0, sig1, direction)
        tried.append({'mode': mode, 'ok': moved,
                      'status': 'moved' if moved else 'zero', 'error': ''})
        dprint(f"  {'✅' if moved else '⚠️'} 滚动模态 {mode} "
               f"{'生效' if moved else '无位移'}（方向={direction}，"
               f"{len(sig0)} 行 → {len(sig1)} 行）")
        if moved:
            _SCROLL_ORDER_START = (order.index(mode) + 1) % n
            return {'ok': True, 'mode': mode, 'tried': tried, 'reason': 'ok'}
    _SCROLL_ORDER_START = (start + 1) % n
    statuses = [t.get('status') for t in tried]
    if statuses and all(s == 'not_sent' for s in statuses):
        dprint("  ⛔ 所有模态都未送达（前台/落点断言失败）→ 按 not_delivered 上报")
        return {'ok': False, 'mode': None, 'tried': tried,
                'reason': 'not_delivered'}
    return {'ok': False, 'mode': None, 'tried': tried, 'reason': 'all_modes_failed'}


# "已在顶部"签名：持久化在 ui_calibration.json 的 timeline_top.signatures。
# 缓存键只用稳定量（窗口 rect + 分辨率 + 轨道行数），签名 = 顶部前 _TOP_SIG_HEAD 行 ymid；
# **不含 hwnd**（每次启动都变），所以能跨进程复用。
_TOP_SIG_HEAD = 5      # 顶部签名取前几行 ymid
_TOP_SIG_MAX = 6       # 缓存条目上限（按 rows 去重后保留最近若干条）


def _sig_eq(a, b, tol=2) -> bool:
    """两组 ymid 签名是否等价（行数相同且逐行差 ≤ tol，容忍行检测 1-2px 抖动）"""
    if not a or not b or len(a) != len(b):
        return False
    return all(abs(int(x) - int(y)) <= tol for x, y in zip(a, b))


def _timeline_sig(win):
    """当前视口行 ymid 签名 + 时间线 rect；取不到 rect 返回 (None, None)。"""
    rows, tr, _img, _wl, _wt = _light_scan(win)
    if not tr:
        return None, None
    return tuple(r['ymid'] for r in rows), tr


def _top_sig_payload(win, sig):
    """当前视口的"到顶签名"：rect + 分辨率 + 行数 + 顶部前 N 行 ymid。sig 空返回 None。"""
    if not sig:
        return None
    try:
        from ui_calibration import env_fingerprint
        screen = [int(v) for v in (env_fingerprint(win).get('screen') or [])]
    except Exception:
        screen = []
    return {'rect': [int(v) for v in get_window_rect(win)],
            'screen': screen,
            'rows': len(sig),
            'head_ymids': [int(y) for y in sig[:_TOP_SIG_HEAD]]}


def _top_sig_match(cur, cached, tol=2) -> bool:
    """保守比对：rect / 分辨率 / 行数 / 顶部前 N 行 ymid 全部一致才算命中。
    任何字段缺失或类型不对 → False（退回完整两轮确认）。"""
    if not isinstance(cur, dict) or not isinstance(cached, dict):
        return False
    try:
        if cur.get('rect') != [int(v) for v in (cached.get('rect') or [])]:
            return False
        if cur.get('screen') != [int(v) for v in (cached.get('screen') or [])]:
            return False
        if int(cur.get('rows') or -1) != int(cached.get('rows') or -1):
            return False
        head_c = cached.get('head_ymids')
        head_n = cur.get('head_ymids') or []
        if not isinstance(head_c, list) or not head_n or len(head_c) != len(head_n):
            return False
        return all(abs(int(a) - int(b)) <= tol for a, b in zip(head_n, head_c))
    except (TypeError, ValueError):
        return False


def _top_sig_hit(win, cur):
    """在持久化缓存里找一条与当前视口完全一致的签名；命中返回该条，否则 None。"""
    if not cur:
        return None
    try:
        from ui_calibration import get_param
        sigs = get_param('timeline_top', 'signatures', None)
    except Exception:
        return None
    if not isinstance(sigs, list):
        return None
    for it in sigs:
        if _top_sig_match(cur, it):
            return it
    return None


def _top_sig_save(win, cur, source=''):
    """完整确认到顶后写缓存：按 rows 去重替换、保留其它条目、原子落盘。
    失败只 warn，不影响主流程（下次自然退回完整两轮确认）。"""
    if not cur:
        return False
    try:
        from ui_calibration import get_param, save_calibration_section
        old = get_param('timeline_top', 'signatures', None)
        sigs = [it for it in old if isinstance(it, dict)] if isinstance(old, list) else []
        sigs = [it for it in sigs if int(it.get('rows') or -1) != int(cur['rows'])]
        item = dict(cur)
        item['confirmed_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
        if source:
            item['source'] = source
        sigs.append(item)
        ok = save_calibration_section('timeline_top',
                                      {'signatures': sigs[-_TOP_SIG_MAX:]}, win=win)
        if ok:
            dprint(f"  📌 到顶签名已落盘（rows={cur['rows']}，"
                   f"head_ymids={cur['head_ymids']}，source={source or '-'}）")
        return ok
    except Exception as e:
        dprint(f"  [warn] 到顶签名落盘失败（不影响主流程）: {type(e).__name__}: {e}")
        return False


# ---- 拖滑块置顶（首选动作；wheel 兜底）----
# 探针实测（2026-11-15，2560×1368）：滚动条在右缘 13–22px；内容 8 轨/可见 6 行时
# 真滑块 h≈327（右缘另有 h≈50 的假游程，必须取最长）。拖到顶 0.57s，结果与完整
# 两轮确认逐像素一致，重拖幂等。
_SCROLLBAR_HOVER_OFF = 8     # hover 点距时间线右缘
_SCROLLBAR_SCAN_SPAN = 40    # 右缘多少像素内找滑块
_THUMB_MIN_H = 16            # 滑块最小高度（过滤噪点游程）


def _bar_columns(img, WL, WT, tr, span=_SCROLLBAR_SCAN_SPAN):
    """时间线右缘 span 内每列的亮像素游程（>=55），供找滑块。"""
    x1 = int(tr[2] - WL)
    x0 = max(0, x1 - span)
    y0 = max(0, int(tr[1] - WT) + 4)
    y1 = min(img.shape[0], int(tr[3] - WT) - 4)
    band = img[y0:y1, x0:x1, :3].astype(int).max(axis=2)
    out = []
    for i in range(band.shape[1]):
        col = band[:, i]
        groups, st = [], None
        for j, v in enumerate(col >= 55):
            if v and st is None:
                st = j
            elif not v and st is not None:
                groups.append((st, j - 1))
                st = None
        if st is not None:
            groups.append((st, len(col) - 1))
        groups = [(a, b) for a, b in groups if b - a + 1 >= 8]
        out.append({'x_rel': x0 + i, 'groups': groups,
                    'n60': int((col >= 60).sum()), 'y_abs0': WT + y0})
    return out


def _find_thumb(win, tr):
    """hover 让滚动条显现 → 在右缘找滑块（从右往左，取该列**最长**的亮游程）。

    调试实测（2026-11-15）：真滑块在 x_abs≈2532（距右缘 13px），内容 8 轨/可见 6 行时
    h≈327；右缘同时存在 h≈50 的假游程，**不能取最短**，否则拖的是别的东西，会差 40px。
    返回 {'x_abs','y_top','y_bot','h','n60'} 或 None。只读，不改任何配置。"""
    try:
        pyautogui.moveTo(int(tr[2]) - _SCROLLBAR_HOVER_OFF,
                         (int(tr[1]) + int(tr[3])) // 2)
        time.sleep(0.35)
    except Exception:
        pass
    WL, WT, WW, WH = get_window_rect(win)
    img = np.array(capture_region(WL, WT, WW, WH))
    area_h = max(1, int(tr[3]) - int(tr[1]))
    cols = _bar_columns(img, WL, WT, tr)
    for c in sorted(cols, key=lambda c: c['x_rel'], reverse=True):
        cands = []
        for a, b in c['groups']:
            h = b - a + 1
            if _THUMB_MIN_H <= h <= 0.75 * area_h:
                cands.append({'x_abs': WL + c['x_rel'],
                              'y_top': c['y_abs0'] + a, 'y_bot': c['y_abs0'] + b,
                              'h': h, 'n60': c['n60']})
        if cands:
            return max(cands, key=lambda d: d['h'])
    return None


def _drag_thumb_to_top(win, tr):
    """拖滑块到滚动条最顶端。送达断言与 wheel 同口径：前台 + 落点归剪映 +
    光标确实到 thumb 上 / 拖完确实到目标 y。任何一条不满足 → not_sent，不写缓存。"""
    t0 = time.time()
    th = _find_thumb(win, tr)
    if not th:
        return {'ok': False, 'reason': 'scrollbar_not_found', 'thumb': None,
                'elapsed_s': round(time.time() - t0, 2)}
    x, y_from = th['x_abs'], (th['y_top'] + th['y_bot']) // 2
    y_to = int(tr[1]) + 8
    why = _scroll_delivery_problem(win, x, y_from, tr)
    if why:
        return {'ok': False, 'reason': f'not_sent:{why}', 'thumb': th,
                'elapsed_s': round(time.time() - t0, 2)}
    pyautogui.moveTo(x, y_from)
    if not _cursor_at(x, y_from):
        return {'ok': False, 'reason': 'not_sent:cursor_not_at_thumb',
                'thumb': th, 'elapsed_s': round(time.time() - t0, 2)}
    pyautogui.dragTo(x, y_to, duration=0.3)
    if not _cursor_at(x, y_to):
        return {'ok': False, 'reason': 'not_sent:cursor_not_at_dest',
                'thumb': th, 'elapsed_s': round(time.time() - t0, 2)}
    return {'ok': True, 'reason': 'ok', 'thumb': th, 'x': x,
            'from_y': y_from, 'to_y': y_to,
            'elapsed_s': round(time.time() - t0, 2)}


def _top_visibility(win):
    """到顶校验：首行按**当次实测行距**判完整可见，且首行顶边贴可视上界。

    pitch 只用本次扫描的相邻行距 abs(ymid[i]-ymid[i+1])（首行取最近一行），
    **不按轨道类型查表**：行高可被用户拖动改变、不同剧集轨道组成也不同。
    行数不足 2 条（量不到 pitch）→ 判不准，返回 ok=False 交给 wheel 兜底，不猜。
    """
    rows, tr, _img, _WL, _WT = _light_scan(win)
    if not tr:
        return {'ok': False, 'reason': 'no_timeline_rect', 'rows': 0}
    if not rows:
        return {'ok': False, 'reason': 'no_rows', 'rows': 0}
    rows = sorted(rows, key=lambda r: r['ymid'])
    if len(rows) < 2:
        return {'ok': False, 'reason': 'pitch_unavailable(rows=1)', 'rows': 1}
    bands = _timeline_top_bands(win, tr)
    vis_top = int(bands.get('ruler_bottom') or int(tr[1])) + 10
    vis_bot = int(tr[3]) - 2
    first = rows[0]
    pitch = abs(rows[1]['ymid'] - rows[0]['ymid'])
    top_ok = (first['ymid'] - pitch / 2.0) >= (vis_top + 2)
    bot_ok = (first['ymid'] + pitch / 2.0) <= (vis_bot - 2)
    ok = bool(top_ok and bot_ok)
    why = '' if ok else (
        f'首行不完整可见（first={first["ymid"]}, pitch(实测)={pitch}, '
        f'vis=[{vis_top},{vis_bot}], top_ok={top_ok}, bot_ok={bot_ok}）')
    return {'ok': ok, 'reason': why, 'vis_top': vis_top, 'vis_bot': vis_bot,
            'pitch': pitch, 'first_ymid': first['ymid'],
            'first_top': first['y_top'], 'rows': len(rows),
            'sig': tuple(r['ymid'] for r in rows)}


def _thumb_at_top(win, tr, tol=14):
    """滑块是否已被拖到滚动条顶端（拖后复核：thumb.y_top 贴着时间线顶）。

    这是"真的到顶"的直接证据；只看首行可见会被"刚好对齐一行"蒙混过去。
    """
    th = _find_thumb(win, tr)
    if not th:
        return {'ok': False, 'reason': 'scrollbar_not_found'}
    delta = th['y_top'] - (int(tr[1]) + 8)
    ok = delta <= tol
    return {'ok': ok, 'delta': delta, 'thumb': th,
            'reason': '' if ok else f'thumb_not_at_top(delta={delta}px)'}


def scroll_timeline_to_top(win, max_steps=8, source='') -> dict:
    """向上滚时间线到顶：幂等、有上限、给证据（隐藏字幕轨前的准入步骤）。

    首选动作（探针实测 0.57s）：hover 让滚动条显现 → 识别 thumb → 拖到最顶端，
    事后用 pitch 判据校验首行完整可见（ymid±pitch/2 都在可视区内，且首行顶边
    贴着可视上界）；校验不过才退回下面的滚轮单步循环（保险丝）。

    兜底判据（两层，都不引入新的像素阈值）：
      ① 位移判据复用 scroll_timeline_vertical —— 它内部用 _light_scan 前后 ymid
         集合是否变化判 wheel/scrollbar 有没有真的动；reason=='all_modes_failed'
         即"该轮两个模态都零位移"。
      ② "到顶"要求**连续两次** ① 都是零位移，且这两次之后的行 ymid 签名一致
         （顶部行 y 稳定），才算确认到顶。

    幂等：确认到顶后把签名写进 ui_calibration.json 的 timeline_top.signatures
    （rect + 分辨率 + 行数 + 顶部前 5 行 ymid，不含 hwnd）。再次调用时先用一次
    轻扫取当前签名，与缓存逐项比对（2px 容差）全部一致才直接返回 already_top
    → 不发滚动事件，无额外位移、无选中变化。缓存缺失/损坏/行数不符/签名不一致
    中任何一条都退回完整两轮确认，不会漏滚。

    返回 {'ok','reason','rounds','already_top','zero_streak','sig','cached',
          'elapsed_s','evidence'}；
    reason ∈ ok / already_top / no_timeline_rect / <scroll reason> / top_not_reached。
    """
    t0 = time.time()
    sig, tr = _timeline_sig(win)
    if tr is None:
        dprint("  ⚠️ 回顶不可用：拿不到时间线 rect")
        return {'ok': False, 'reason': 'no_timeline_rect', 'rounds': 0,
                'already_top': False, 'zero_streak': 0, 'sig': None,
                'cached': False, 'elapsed_s': round(time.time() - t0, 2),
                'evidence': '拿不到时间线 rect'}
    cur = _top_sig_payload(win, sig)
    hit = _top_sig_hit(win, cur)
    if hit:
        el = time.time() - t0
        dprint(f"  ✅ 已在顶部（持久化签名命中：rect={cur['rect']} screen={cur['screen']} "
               f"rows={cur['rows']} head_ymids={cur['head_ymids']}，"
               f"确认于 {hit.get('confirmed_at') or '?'}）→ 不发滚动事件（耗时 {el:.2f}s）")
        return {'ok': True, 'reason': 'already_top', 'rounds': 0,
                'already_top': True, 'zero_streak': 0, 'sig': sig,
                'cached': True, 'elapsed_s': round(el, 2),
                'evidence': f"持久化签名命中（rows={cur['rows']}，"
                            f"head_ymids={cur['head_ymids']}）"}

    # ① 首选：hover 识别滑块 → 拖到滚动条顶端（探针实测 0.57s）
    drag = _drag_thumb_to_top(win, tr)
    if drag.get('ok'):
        time.sleep(0.5)
        vis = _top_visibility(win)
        at = _thumb_at_top(win, tr)
        if vis.get('ok') and at.get('ok'):
            sig_d = vis.get('sig') or sig
            ev = (f"拖滑块到顶（thumb h={drag['thumb']['h']}, "
                  f"{drag['elapsed_s']}s）+ 实测 pitch 校验通过："
                  f"首行 ymid={vis['first_ymid']} pitch={vis['pitch']} "
                  f"vis=[{vis['vis_top']},{vis['vis_bot']}]，"
                  f"thumb 距顶 {at['delta']}px")
            dprint(f"  ✅ 已到顶部：{ev}")
            saved = _top_sig_save(win, _top_sig_payload(win, sig_d),
                                  source=source)
            return {'ok': True, 'reason': 'ok', 'rounds': 0, 'already_top': False,
                    'zero_streak': 0, 'sig': sig_d, 'cached': False,
                    'saved': saved, 'method': 'drag_thumb', 'drag': drag,
                    'visibility': vis, 'thumb_at_top': at,
                    'elapsed_s': round(time.time() - t0, 2), 'evidence': ev}
        dprint(f"  ⚠️ 拖滑块后校验未过（{vis.get('reason') or at.get('reason')}）"
               f"→ 退回滚轮兜底")
    else:
        dprint(f"  ⚠️ 拖滑块不可用（{drag.get('reason')}）→ 退回滚轮兜底")

    zero_streak = 0
    already_top = False
    steps = max(1, int(max_steps))
    nd_retry = 0          # not_delivered（窗口失焦）重试计数，限次避免死循环
    ND_RETRY_MAX = 2
    for i in range(steps):
        r = scroll_timeline_vertical(win, direction='up')
        if r.get('ok'):
            zero_streak = 0
            sig, tr = _timeline_sig(win)
            if tr is None:
                return {'ok': False, 'reason': 'no_timeline_rect', 'rounds': i + 1,
                        'already_top': already_top, 'zero_streak': 0, 'sig': sig,
                        'cached': False, 'elapsed_s': round(time.time() - t0, 2),
                        'evidence': '回顶过程中时间线 rect 丢失'}
            continue
        # 滚动未送达（窗口被抢前台，如剪映常驻窗口 fg≠hwnd）→ 不直接判失败，
        # 重新激活剪映到前台后重试本轮。复用 _refocus_jianying 的置顶激活绕法，
        # 异常吞掉；限次内重试不消耗 zero_streak（失焦不等于真的滚动了）。
        if r.get('reason') == 'not_delivered' and nd_retry < ND_RETRY_MAX:
            nd_retry += 1
            dprint(f"  🔄 滚动未送达（窗口失焦），重新激活前台后重试"
                   f"（第 {nd_retry}/{ND_RETRY_MAX} 次）")
            try:
                _refocus_jianying(win)
            except Exception:
                pass
            time.sleep(0.4)
            continue
        if r.get('reason') != 'all_modes_failed':
            dprint(f"  ⚠️ 回顶中止：滚动不可用（{r.get('reason')}）")
            return {'ok': False, 'reason': r.get('reason'), 'rounds': i + 1,
                    'already_top': already_top, 'zero_streak': 0, 'sig': sig,
                    'cached': False, 'elapsed_s': round(time.time() - t0, 2),
                    'evidence': f"滚动不可用（{r.get('reason')}）"}
        zero_streak += 1
        if i == 0:
            already_top = True     # 第一轮就零位移 = 本来就在顶部
        sig2, tr2 = _timeline_sig(win)
        if tr2 is None:
            return {'ok': False, 'reason': 'no_timeline_rect', 'rounds': i + 1,
                    'already_top': already_top, 'zero_streak': zero_streak,
                    'sig': sig, 'cached': False,
                    'elapsed_s': round(time.time() - t0, 2),
                    'evidence': '回顶过程中时间线 rect 丢失'}
        stable = _sig_eq(sig, sig2)
        dprint(f"  ⓘ 第 {i + 1} 轮上滚零位移（连续 {zero_streak} 次，"
               f"模态={[t.get('mode') for t in (r.get('tried') or [])]}，"
               f"顶部行 y 稳定={stable}）")
        sig = sig2
        if zero_streak >= 2 and stable:
            ev = (f'连续 {zero_streak} 次上滚全部模态零位移，'
                  f'顶部行 ymid 稳定={list(sig)}')
            dprint(f"  ✅ 已到顶部：{ev}")
            saved = _top_sig_save(win, _top_sig_payload(win, sig), source=source)
            return {'ok': True, 'reason': 'ok', 'rounds': i + 1,
                    'already_top': already_top, 'zero_streak': zero_streak,
                    'sig': sig, 'cached': False, 'saved': saved,
                    'elapsed_s': round(time.time() - t0, 2), 'evidence': ev}
    ev = f'连续上滚 {steps} 次未收敛到零位移（zero_streak={zero_streak}）'
    dprint(f"  ⚠️ 未确认到顶：{ev}")
    return {'ok': False, 'reason': 'top_not_reached', 'rounds': steps,
            'already_top': already_top, 'zero_streak': zero_streak,
            'sig': sig, 'cached': False, 'elapsed_s': round(time.time() - t0, 2),
            'evidence': ev}


def _reflow_rows(win, rows, tr=None):
    """
    轻量重排：用当前屏幕的亮度行检测刷新 rows 的 ymid（不跑 UIA）。
    插入新轨/滚动后整摞轨道会漂移（实测主轨 1282→1030），旧 y 上已经不是那一行 ——
    这是"解锁点了没反应、复检仍锁定"的主因。
    返回 (new_rows, drifted, img, WT)；检测不到行时原样返回 drifted=False。
    """
    # 2026-12-17 性能改造：改走 _strip_scan（条带截图 + rect 缓存 ~0.02s）；
    # 旧实现 _light_scan 单次 4.6-5.3s，逐行/逐轮调用是 extract 阶段的主要开销。
    fresh, tr2, img, WL, WT = _strip_scan(win, rows)
    # fresh, tr2, img, WL, WT = _light_scan(win)   # 旧实现（保留对照）
    tr = tr or tr2
    if not fresh:
        return rows, False, img, WT
    if len(fresh) == len(rows):
        drifted = any(abs(a['ymid'] - b['ymid']) > 6 for a, b in zip(rows, fresh))
    else:
        drifted = True
    if not drifted:
        for a, b in zip(rows, fresh):   # 位置没变，只刷新隐藏状态
            a['hidden'] = b['hidden']
        return rows, False, img, WT
    out = []
    for b in fresh:
        cand = min(rows, key=lambda r: abs(r['ymid'] - b['ymid']))
        b['type'] = cand['type'] if abs(cand['ymid'] - b['ymid']) <= 40 else 'unknown'
        out.append(b)
    return out, True, img, WT


def _draft_track_count() -> int:
    """当前草稿 draft_content.json 的真实轨道数（expected_tracks 的唯一事实源）。

    取代旧的「可见行数 + 1」下界：可见行数受滚动视口影响，视口外的轨道会被
    当成不存在，expected 永远差一条 → 上一轮 admission 落到 scroll_unavailable。
    读不到草稿（无活动草稿/解析失败）返回 0，调用方退化为"当前可视区干净即完成"。
    """
    try:
        from ui_recognize_translate import DRAFT_ROOT, _active_draft_name
        name = _active_draft_name()
        if not name:
            dprint("  ⚠️ 无活动草稿，expected_tracks 退化为最可视区判据")
            return 0
        p = os.path.join(DRAFT_ROOT, name, 'draft_content.json')
        with open(p, encoding='utf-8') as f:
            d = json.load(f)
        n = len(d.get('tracks') or [])
        dprint(f"  草稿真实轨道数 = {n}（读自 {p}）")
        return n
    except Exception as e:
        dprint(f"  ⚠️ 读取草稿轨道数失败（{type(e).__name__}: {e}），"
               f"expected_tracks 退化为最可视区判据")
        return 0


def _draft_track_ledger() -> list:
    """draft_content.json 轨道台账（取证用）：按数组顺序列出 idx/type/attribute/段数。

    数组自下而上：idx 0 = 时间线最底部（主轨）。读不到草稿返回 []（不阻断）。
    """
    try:
        from ui_recognize_translate import DRAFT_ROOT, _active_draft_name
        name = _active_draft_name()
        if not name:
            return []
        p = os.path.join(DRAFT_ROOT, name, 'draft_content.json')
        with open(p, encoding='utf-8') as f:
            d = json.load(f)
        return [{'idx': i, 'type': t.get('type'), 'attribute': t.get('attribute'),
                 'segments': len(t.get('segments') or [])}
                for i, t in enumerate(d.get('tracks') or [])]
    except Exception as e:
        dprint(f"  ⚠️ 读取草稿轨道台账失败（{type(e).__name__}: {e}）")
        return []


def _band_at(ymid, rows, tol=10):
    """在行带列表里找 ymid 对应的行：优先判定 ymid 是否落在某行带内（±tol），
    否则取中心最近且距离 ≤ tol 的行。找不到返回 None（该行可能已滚出视口）。"""
    for r in rows or []:
        if r['y_top'] - tol <= ymid <= r['y_bot'] + tol:
            return r
    best = None
    for r in rows or []:
        d = abs(r['ymid'] - ymid)
        if d <= tol and (best is None or d < abs(best['ymid'] - ymid)):
            best = r
    return best


def _type_at(ymid, fresh_rows, rows_hint):
    """该 ymid 的行类型：先看本次重扫（轻扫 type 恒为 unknown），退回上一轮完整扫描。"""
    band = _band_at(ymid, fresh_rows, 10)
    if band and band.get('type') not in (None, 'unknown'):
        return band['type']
    if rows_hint:
        cand = min(rows_hint, key=lambda r: abs(r['ymid'] - ymid))
        if abs(cand['ymid'] - ymid) <= 40:
            return cand.get('type')
    return band.get('type') if band else None


def _guess_track_index(ymid, screen_rows, ledger):
    """屏幕行 → 草稿轨序号猜测（数组自下而上：屏幕最上一行 = 最高 idx）。
    只有屏幕行数与草稿轨数一致时才给猜测，否则 None（绝不硬猜）。"""
    if not ledger or not screen_rows or len(screen_rows) != len(ledger):
        return None
    idx = next((i for i, r in enumerate(screen_rows) if r['ymid'] == ymid), None)
    if idx is None:
        return None
    return len(ledger) - 1 - idx


def _lock_strip_evidence(img, WT, ymid) -> dict:
    """锁列条带取证：RGB 均值 + 蓝像素（判断"看着像锁着"是否有像素依据）。"""
    strip = get_param('track_header', 'lock_strip', [38, 62])
    mean = _strip_mean(img, WT, ymid, strip)
    return {'lock_mean': [round(float(v), 1) for v in mean] if mean is not None else None,
            'lock_blue': _strip_blue_count(img, WT, ymid, strip)}


def _row_target_state(img, WL, WT, WW, kind, ymid) -> bool:
    """目标状态是否已达成：lock → 不再锁定；eye → 不再隐藏。"""
    if kind == 'lock':
        return not is_row_locked(img, WT, ymid)
    return not is_row_hidden(img, WL, WT, WW, ymid)


def _restore_dirty_row(win, kind, y_prev, rows_hint, lock_x, eye_x,
                       ledger=None, max_attempts=2, tol=10) -> dict:
    """恢复单行：**点击前重扫** → 用扫描到的当前位置 → 点击 → 立即复检。

    把两种"点了没生效"分开（用户口径）：
      ① 坐标过期：重扫发现整摞位移，旧 ymid 已落不到那一行 → 改用扫描到的 ymid，
         drifted=True / shift=位移，日志据此确认是旧坐标问题；
      ② 行本身不响应：重扫命中同一位置（无位移），点击后像素状态仍不翻转 →
         不再盲点，返回 reason='unresponsive' + 取证（type/hidden/锁列像素/点击坐标）。
    返回 {'ok','kind','prev_ymid','click_ymid','click_x','drifted','shift','attempts',
          'reason','evidence'}。
    """
    res = {'ok': False, 'kind': kind, 'prev_ymid': int(y_prev), 'click_ymid': None,
           'click_x': int(lock_x if kind == 'lock' else eye_x), 'drifted': False,
           'shift': 0, 'attempts': 0, 'reason': 'not_run', 'evidence': {}}
    x = res['click_x']
    target = int(y_prev)

    while res['attempts'] < max_attempts:
        WL, WT, WW, WH = get_window_rect(win)
        # 2026-12-17 性能改造：点击前重扫改走 _strip_scan（条带截图 + rect 缓存，
        # ~0.02s），原来是 _light_scan（全窗截图 + UIA 取 rect，实测 4.6-5.3s）。
        # 判据完全没变：仍是"重扫定位该行 → 用扫描到的 ymid 点 → 点后复检"。
        fresh, _tr_now, img, _wl, _wt = _strip_scan(win, rows_hint)
        # fresh, _tr, img, _wl, _wt = _light_scan(win)   # 旧实现（保留对照）
        if not fresh or img is None:
            res['reason'] = 'no_image'
            return res
        band = _band_at(target, fresh, tol)
        if band is None:
            shift = _estimate_vshift([r['ymid'] for r in (rows_hint or [])],
                                     [r['ymid'] for r in fresh])
            moved = _band_at(target + shift, fresh, tol) if shift else None
            if moved is None:
                res['reason'] = 'row_lost'
                return res
            res['drifted'] = True
            res['shift'] = int(moved['ymid']) - int(y_prev)
            target = int(moved['ymid'])
        else:
            if abs(band['ymid'] - target) > 2:
                res['drifted'] = True
                res['shift'] = int(band['ymid']) - int(y_prev)
            target = int(band['ymid'])
        res['click_ymid'] = target
        ev = _lock_strip_evidence(img, WT, target)
        ev['type'] = _type_at(target, fresh, rows_hint)
        ev['hidden'] = bool(band.get('hidden'))
        ev['track_guess'] = _guess_track_index(target, rows_hint, ledger)
        res['evidence'] = ev

        if _row_target_state(img, WL, WT, WW, kind, target):
            res.update(ok=True, reason='already')
            return res

        res['attempts'] += 1
        op_mark('点击锁定' if kind == 'lock' else '点击眼睛',
                f'ymid={target} → {"解锁" if kind == "lock" else "恢复可见"} '
                f'@({x},{target}) 尝试{res["attempts"]}（点击前重扫）')
        dprint(f"  点击{'锁定' if kind == 'lock' else '眼睛'} @({x},{target}) "
               f"尝试{res['attempts']}（点击前重扫命中 ymid={target}）")
        if not _click_icon(win, x, target):
            res['reason'] = 'not_foreground'
            return res

        # 点击后复检（2026-12-17 性能改造）：
        # 原来「固定 sleep 0.5/0.7 → 一次全窗截图判定」，翻转没抓到就整轮重扫
        # （再吃 4.6s 的 _light_scan）→ 单行慢行 10s、但日志里最终都是 already/flipped
        # （说明点击其实生效了，只是复检取样太早）。
        # 改为条带截图轮询（单次 ~0.02s）：每 120ms 取一次，最多 20 次（≈2.4s），
        # 一翻转立刻返回；真的不翻转才进下一轮重扫。
        # 实测（2026-12-17 冒烟）：点击→隐藏态翻转 0.63s 被检出，旧实现固定
        # 0.5s + 一次取样正好卡在临界点 → 常判"未翻转"白跑一轮。
        flipped = False
        for _ in range(20):
            time.sleep(0.12)
            img2 = _icon_strip_img(win, WL, WT, WW, WH)
            if _row_target_state(img2, WL, WT, WW, kind, target):
                flipped = True
                break
        if flipped:
            res.update(ok=True, reason='flipped')
            return res
        # 旧实现（保留对照）：time.sleep(0.5 if kind == 'lock' else 0.7)
        #                    img2 = np.array(capture_region(WL, WT, WW, WH))
        #                    if _row_target_state(img2, WL, WT, WW, kind, target):
        #                        res.update(ok=True, reason='flipped'); return res
        # 未翻转：下一轮循环重扫，若行又漂移会重新对齐（①），否则继续判不响应（②）

    res['reason'] = 'unresponsive'
    return res


def _estimate_vshift(pre_ymids, post_ymids, tol=6) -> int:
    """滚动前后整摞轨道的纵向位移（post - pre），用于平移跨滚动累计的覆盖坐标。

    取"能匹配上最多行"的位移；匹配不足 2 行视为估计失败返回 0（不平移，
    宁可覆盖少算而判失败，也不能虚增覆盖把脏轨道放过）。
    """
    best_d, best_m = 0, 0
    for p in pre_ymids:
        for q in post_ymids:
            d = q - p
            if d == 0:
                continue
            m = sum(1 for x in pre_ymids
                    if any(abs(x + d - y) <= tol for y in post_ymids))
            if m > best_m or (m == best_m and abs(d) > abs(best_d)):
                best_d, best_m = d, m
    return best_d if best_m >= 2 else 0


def _count_distinct_ys(ys, tol=10) -> List[float]:
    """把一组 y 坐标按容差聚类，返回聚类中心列表（用于累计"见过几行"）。"""
    out: List[float] = []
    for y in sorted(float(v) for v in ys):
        if not out or y - out[-1] > tol:
            out.append(y)
    return out


_SIG_CACHE = {}   # (path, mtime_ns, size) -> sig


def _draft_sig_now():
    """当前草稿的破坏性签名（复用 ui_extract_audio 的读取口径与字段）。

    2026-12-17 性能改造：按 (路径, mtime_ns, size) 缓存。draft_content.json 实测
    19.4MB / 解析一次 0.27s，而主轨守卫是**逐行**调用的（8 行 = 2.2s）。
    文件没变 → 签名必然相同，缓存与重读语义完全等价（不会放宽任何判据）。
    """
    from ui_extract_audio import _draft_sig, _draft_path
    p = _draft_path()
    try:
        st = os.stat(p)
        key = (p, getattr(st, 'st_mtime_ns', int(st.st_mtime * 1e9)), st.st_size)
    except Exception:
        return _draft_sig(p)      # 拿不到文件属性就不缓存（不猜）
    hit = _SIG_CACHE.get(key)
    if hit is not None:
        return dict(hit)
    sig = _draft_sig(p)
    if len(_SIG_CACHE) > 4:
        _SIG_CACHE.clear()
    _SIG_CACHE[key] = dict(sig)
    return sig


def _main_track_guard(before_sig, tag):
    """主轨硬保护：预扫/恢复过程中主轨段数一旦下降立即中止。

    复用 ui_extract_audio._destroyed_reason（主轨段数减少/主轨消失/videos 减少/
    视频被换成原声音频），不新造分类。中止 = 抛 RuntimeError，由准入失败路径
    用本轮起点快照统一回滚；拿不到草稿签名时不猜、只告警。
    """
    if not before_sig:
        return
    try:
        from ui_extract_audio import _destroyed_reason
        sig = _draft_sig_now()
    except Exception as e:
        dprint(f"  ⚠️ 主轨守卫取样失败（{tag}）: {type(e).__name__}: {e}")
        return
    why = _destroyed_reason(before_sig, sig)
    if why:
        dprint(f"  ❌ 主轨守卫命中（{tag}）: {why} → 立即中止")
        raise RuntimeError(f'主轨被破坏（{tag}）：{why}')
    if sig['main_segments'] != before_sig['main_segments']:
        dprint(f"  ℹ️ 主轨守卫（{tag}）: 主轨段数 "
               f"{before_sig['main_segments']}→{sig['main_segments']}（未下降，放行）")


def _prescan_track_coverage(win, expected_tracks, max_steps=12) -> dict:
    """恢复前覆盖预扫：**只扫不点**，滚遍整条时间线确认全部轨道都能扫到。

    用户口径：覆盖不够就不许动手。上一轮只复用 4 行扫描就硬点（3/8 覆盖），
    ymid=855 点 2 次判 unresponsive，本质是"只看得见 3 行还在硬干"。

    计数：每次滚动后用整摞位移把已见行坐标平移到新视口再并入当前行；
    位移估计失败（无法对齐累计坐标）时不猜，最终判覆盖证伪。
    返回 {'ok','count','steps','ambiguous','reason','scroll_dead'}。

    scroll_dead：上/下两个方向都是「全部模态零位移」到头、整个过程一次都没滚动过
    —— 这是「滚不动」，与「能滚但覆盖仍不够」区分开，供上层选 reason。

    主轨硬保护：预扫每滚一步都比对草稿签名，主轨段数下降立即抛错中止。
    """
    # 2026-12-17 性能改造：预扫只数"看得见几行"，不需要 UIA 类型聚类 →
    # 用 _strip_scan（0.02s）替代 scan_tracks（8.7s）。
    rows, _tr, _img, _wl, _wt = _strip_scan(win)
    # rows, _img, _wl, _wt, _ww, _eye = scan_tracks(win)   # 旧实现（保留对照）
    if not rows:
        return {'ok': False, 'count': 0, 'steps': 0, 'ambiguous': False,
                'reason': 'no_rows', 'scroll_dead': False}
    # 2026-12-17 性能改造（#3 主轨守卫每步只 1 次）：预扫**只滚不点**，物理上不可能
    # 破坏主轨（唯一能改轨道的是点击），所以这里不再取签名、也不再每滚一步比对——
    # 守卫留给真正会点击的 restore_all_tracks（恢复前取样 + 恢复后复核）。
    acc = [float(r['ymid']) for r in rows]
    uniq = _count_distinct_ys(acc)
    dprint(f"  覆盖预扫起点: 本屏 {len(rows)} 行，累计不同行 "
           f"{len(uniq)}/{expected_tracks or '?'}")
    if expected_tracks and len(uniq) >= expected_tracks:
        return {'ok': True, 'count': len(uniq), 'steps': 0,
                'ambiguous': False, 'reason': 'ok', 'scroll_dead': False}

    done = {'up': False, 'down': False}
    no_move = {'up': False, 'down': False}   # 该端因「全部模态零位移」到头
    moved_any = False
    steps = 0
    ambiguous = False
    direction = 'up'
    while steps < max_steps and not (done['up'] and done['down']):
        if done[direction]:
            direction = 'down'
            if done['down']:
                break
        pre = [r['ymid'] for r in rows]
        rr = scroll_timeline_vertical(win, direction)
        steps += 1
        if not rr.get('ok'):
            if rr.get('reason') == 'not_delivered':
                # 事件没送出去 ≠ 到头：不能把"没滚"记成"该端到底"
                dprint(f"  ❌ 覆盖预扫[{direction}] 滚动事件未送达"
                       f"（{rr.get('reason')}）→ 中止预扫")
                return {'ok': False, 'count': len(uniq), 'steps': steps,
                        'ambiguous': ambiguous,
                        'reason': 'scroll_not_delivered', 'scroll_dead': False}
            done[direction] = True
            if rr.get('reason') == 'all_modes_failed':
                no_move[direction] = True
            dprint(f"  覆盖预扫[{direction}] 滚不动（{rr.get('reason')}）→ 该端到头")
            continue
        moved_any = True
        rows, _img, _wl, _wt, _ww, _eye = scan_tracks(win)
        if not rows:
            continue
        shift = _estimate_vshift(pre, [r['ymid'] for r in rows])
        if shift:
            acc = [y + shift for y in acc]
        else:
            ambiguous = True
            dprint(f"  ⚠️ 覆盖预扫[{direction}] 位移估计失败，累计坐标无法对齐")
        acc.extend(float(r['ymid']) for r in rows)
        uniq = _count_distinct_ys(acc)
        dprint(f"  覆盖预扫[{direction}] 第{steps}步: 本屏 {len(rows)} 行，"
               f"累计不同行 {len(uniq)}/{expected_tracks or '?'}")
        if expected_tracks and len(uniq) >= expected_tracks:
            return {'ok': True, 'count': len(uniq), 'steps': steps,
                    'ambiguous': ambiguous, 'reason': 'ok', 'scroll_dead': False}

    ok = (not expected_tracks) or (len(uniq) >= expected_tracks and not ambiguous)
    scroll_dead = (not moved_any and done['up'] and done['down']
                   and no_move['up'] and no_move['down'])
    if not ok:
        dprint(f"  ❌ 覆盖预扫不足：累计 {len(uniq)}/{expected_tracks or '?'} 行"
               f"（ambiguous={ambiguous}，steps={steps}，"
               f"scroll_dead={scroll_dead}）→ 不允许开始点击")
    return {'ok': ok, 'count': len(uniq), 'steps': steps,
            'ambiguous': ambiguous, 'reason': 'ok' if ok else 'coverage_insufficient',
            'scroll_dead': scroll_dead}


def restore_all_tracks(win, max_rounds=6, scan_hint=None, expected_tracks=None) -> dict:
    """
    收尾合并操作：**先覆盖预扫（只扫不点）**，确认能扫到全部轨道后，再边扫边
    解锁/恢复可见，边滚边累计覆盖，最后终验。

    判据：
      ⓪ 恢复前预扫：滚遍时间线累计不同行，覆盖 < expected_tracks 直接返回
         reason='coverage_insufficient'，**一次都不点**。不再复用调用方那 4 行
         局部扫描（上一轮 3/8 覆盖硬点就是它导致的）。
      ① 每轮只处理**当前可视区**里的脏行：锁定行点锁列、隐藏行点眼睛列，
         点后轻量复检；复检不干净就下一轮重扫重试（行可能漂移）。
      ② 可视区干净后向未走到的方向滚一屏，把视口外的轨道滚进来继续处理；
         每轮记录覆盖（已确认干净的轨道 ymid），滚动后按整摞位移平移坐标。
         某方向本轮覆盖零增长（滚不到新的未覆盖行）时反向补扫一次，
         上/下都零增长才收手——避免视口在两端之间抖动却始终漏扫上方轨道。
      ③ expected_tracks 默认读 draft_content.json 的真实轨道数（不再用
         可见行数 + 1）；累计覆盖 >= expected_tracks 才算齐。
      ④ 上下两端都滚不动仍覆盖不足 → reason='scroll_unavailable'（看不见 ≠ 锁着），
         上层据此落 track_restore_failed，不再混进 unknown。

    scan_hint 仅在读不到草稿轨道数（expected_tracks=0）时兜底复用。
    返回 {'unlocked','unhidden','ok','reason','still_locked','still_hidden',
          'scroll_unavailable','scroll_tried','drift_rounds','covered',
          'expected_tracks','prescan'}
    """
    from ui_calibration import get_param
    WL, WT, WW, WH = get_window_rect(win)
    _ensure_geom(win, WL, WT, WW, WH)
    lock_x = WL + _hdr_x(int(get_param('track_header', 'lock_x', 50)))

    if not expected_tracks:
        expected_tracks = _draft_track_count()
    expected_tracks = int(expected_tracks or 0)
    if expected_tracks:
        dprint(f"  预期轨道数 = {expected_tracks}（draft_content.json tracks 长度）")
    ledger = _draft_track_ledger()
    if ledger:
        dprint(f"  草稿轨道台账（数组自下而上，idx0=时间线最底部）: {ledger}")
    else:
        dprint("  ⚠️ 草稿轨道台账为空（无法把屏幕行映射回 draft 轨序号）")

    total_unlocked = total_unhidden = 0
    covered = set()          # 已确认干净的轨道（ymid，滚动后按位移补偿）
    scroll_tried = []
    drift_rounds = 0
    top_reached = bottom_reached = False
    stalled_dirs = set()     # 覆盖零增长的方向（用于反向补扫，最多各补一次）
    clean_confirmed = False
    scroll_unavailable = False
    still_locked: List[int] = []
    still_hidden: List[int] = []
    unresponsive_rows: List[dict] = []
    rows = img = eye_x = None
    tr = _safe_timeline_rect(win)

    # ⓪ 覆盖预扫（只扫不点）：必须先把全部轨道滚进视野，覆盖不足一次都不点。
    #    不再复用调用方 scan_hint —— 上一轮复用的 4 行只覆盖 3/8，却照着硬点。
    prescan = {'ok': True, 'count': 0, 'steps': 0, 'ambiguous': False,
               'reason': 'skipped'}
    if expected_tracks:
        # 光标异步移动/窗口焦点抖动会偶发中断预扫。每次从头重扫，而不是沿用
        # 失败轮次的坐标；仍失败才上报，绝不降级成未覆盖也硬点。
        prescan_attempts = max(1, int(get_param('track_restore', 'prescan_attempts', 3)))
        for attempt in range(1, prescan_attempts + 1):
            prescan = _prescan_track_coverage(win, expected_tracks)
            prescan['attempts'] = attempt
            if prescan.get('ok') or attempt >= prescan_attempts:
                break
            dprint(f"  ⚠️ 覆盖预扫第 {attempt}/{prescan_attempts} 轮失败"
                   f"（{prescan.get('reason')}）→ 重新扫描整段，本轮尚未点击任何轨道")
            # 光标落不到锚点 → 多半前台被抢；重试前主动把剪映拉回前台，
            # 而不是盲目重扫同一个失焦状态。其它失败原因（覆盖不够/滚不动）不触发。
            if prescan.get('reason') == 'scroll_not_delivered':
                _refocus_jianying(win)
            time.sleep(0.5)
        dprint(f"  覆盖预扫结果: {prescan}")
        if not prescan.get('ok'):
            # 区分「滚不动」与「能滚但覆盖不够」：前者是视野拿不到（看不见 ≠ 锁着），
            # 上层据此落 track_restore_failed 的 scroll_unavailable，不混进 coverage。
            dead = bool(prescan.get('scroll_dead'))
            if dead:
                dprint("  ❌ 覆盖预扫：上/下两端全部模态都零位移（滚不动），"
                       "轨道无法滚进视口 → 按 scroll_unavailable 上报，一次都不点")
            return {'unlocked': 0, 'unhidden': 0, 'ok': False,
                    'reason': 'scroll_unavailable' if dead else 'coverage_insufficient',
                    'still_locked': [], 'still_hidden': [],
                    'scroll_unavailable': dead, 'scroll_tried': [],
                    'drift_rounds': 0, 'covered': [],
                    'expected_tracks': expected_tracks,
                    'unresponsive': [], 'ledger': ledger, 'prescan': prescan}
    elif scan_hint and scan_hint[0]:
        rows, img, eye_x = scan_hint[0], scan_hint[1], scan_hint[5]
        dprint(f"  [reuse] 未读到草稿轨道数，仅此情况复用上一阶段扫描（{len(rows)} 行）")

    before_sig = None
    try:
        before_sig = _draft_sig_now()
        dprint(f"  主轨守卫: 恢复前 主轨 {before_sig['main_segments']} 段 / "
               f"videos {before_sig['n_videos']}")
    except Exception as e:
        dprint(f"  ⚠️ 主轨守卫取样失败（恢复前）: {type(e).__name__}: {e}")

    for rnd in range(max_rounds):
        if rows is None:
            rows, img, _, WT, _, eye_x = scan_tracks(win)
            tr = _safe_timeline_rect(win)
            if not rows:
                return {'unlocked': total_unlocked, 'unhidden': total_unhidden,
                        'ok': False, 'reason': 'no_rows', 'still_locked': [],
                        'still_hidden': [], 'scroll_unavailable': False,
                        'scroll_tried': scroll_tried, 'drift_rounds': drift_rounds,
                        'covered': sorted(covered), 'expected_tracks': expected_tracks}

        # ① 行位置复检：插入新轨/滚动都会让 ymid 失效，先按当前屏幕重排
        rows, drifted, img, WT = _reflow_rows(win, rows, tr)
        if drifted:
            drift_rounds += 1
            dprint(f"  ⚠️ 第{rnd + 1}轮: 轨道行位置漂移，按当前可视位置重排"
                   f"（{len(rows)} 行，旧 ymid 不再作为判据）")
        if img is None:      # 轻量检测拿不到图时，退回一次整窗抓屏
            img, _sl0, _sh0 = _light_row_state(win, WL, WT, WW, WH, rows)
            WT = get_window_rect(win)[1]

        in_view = [r for r in rows if _row_in_view(r['ymid'], tr)]
        locked = [r['ymid'] for r in in_view if is_row_locked(img, WT, r['ymid'])]
        hidden = [r['ymid'] for r in in_view if r['hidden']]

        # 逐行恢复：每次点击前重扫定位（防坐标过期），点击后立即复检（防假成功）
        dirty = [('lock', y) for y in locked] + [('eye', y) for y in hidden]
        unresponsive = []
        for kind, y in dirty:
            rr = _restore_dirty_row(win, kind, y, rows, lock_x, eye_x, ledger)
            _main_track_guard(before_sig, f'恢复{kind} ymid={y}')
            if rr.get('drifted'):
                dprint(f"  📍 坐标修正[{kind}]：上一轮 ymid={rr['prev_ymid']} → "
                       f"点击前重扫 ymid={rr['click_ymid']}（位移 {rr['shift']:+d}px，"
                       f"旧坐标已过期）")
            if rr['ok']:
                if kind == 'lock':
                    total_unlocked += 1
                else:
                    total_unhidden += 1
                dprint(f"  {'🔓' if kind == 'lock' else '👁'} {kind} 已恢复 "
                       f"ymid={rr['click_ymid']}（尝试{rr['attempts']}次，{rr['reason']}）")
            else:
                unresponsive.append(rr)
                ev = rr.get('evidence') or {}
                dprint(f"  ❌ {kind} 点击无效 ymid={rr['prev_ymid']}"
                       f"（点击前重扫 ymid={rr.get('click_ymid')}）reason={rr['reason']} "
                       f"尝试{rr['attempts']}次 坐标=({rr.get('click_x')},{rr.get('click_ymid')}) "
                       f"type={ev.get('type')} hidden={ev.get('hidden')} "
                       f"锁定条带均值={ev.get('lock_mean')} 蓝像素={ev.get('lock_blue')} "
                       f"草稿轨猜测={ev.get('track_guess')}")
        if unresponsive:
            # 不再"点一次再看还是锁着"地空转：同一行重扫命中同一位置且点击无效即停
            unresponsive_rows = unresponsive
            rows = None
            break

        # ② 轻量复检 + 本轮覆盖累计（点击后行可能漂移，先重排再判）
        time.sleep(0.8)
        rows, drifted, img, WT = _reflow_rows(win, rows, tr)
        if drifted:
            drift_rounds += 1
            dprint("  ⚠️ 点击后行位置再次漂移，复检按新 y 重判")
        if img is None:      # 没有可用图（拿不到时间线）→ 退回整窗抓屏直读
            img, _sl1, _sh1 = _light_row_state(win, WL, WT, WW, WH, rows)
            WT = get_window_rect(win)[1]
        in_view = [r for r in rows if _row_in_view(r['ymid'], tr)]
        still_locked = [r['ymid'] for r in in_view if is_row_locked(img, WT, r['ymid'])]
        still_hidden = [r['ymid'] for r in in_view if r['hidden']]
        clean_now = [r['ymid'] for r in in_view
                     if r['ymid'] not in still_locked and r['ymid'] not in still_hidden]
        prev_n = len(covered)
        covered.update(clean_now)
        dprint(f"  第{rnd + 1}轮覆盖累计: 可视干净 {len(clean_now)} 行，"
               f"累计 {len(covered)}/{expected_tracks or '?'} 行")

        if still_locked or still_hidden:
            dprint(f"  ⚠️ 复检未干净: 仍锁定={still_locked} 仍隐藏={still_hidden}，"
                   f"下一轮重扫重试")
            rows = None          # 下一轮用完整 scan_tracks 重扫
            continue

        if not expected_tracks:
            # 读不到草稿轨道数：退化为旧判据（当前可视区干净即完成），不做无尽滚动
            clean_confirmed = True
            break
        if len(covered) >= expected_tracks:
            clean_confirmed = True
            break
        if top_reached and bottom_reached:
            break

        # ③ 边滚边清：朝还没走到的方向滚一屏，把视口外的轨道滚进来
        direction = 'up' if bottom_reached else 'down'
        # 补扫：本轮覆盖零增长 = 该方向已滚不到未覆盖行（视口在两端之间抖动），
        # 反向补扫一次；两个方向都补扫过仍零增长才收手，保证不会来回抖动。
        if len(covered) <= prev_n:
            stalled_dirs.add(direction)
            alt = 'up' if direction == 'down' else 'down'
            if alt not in stalled_dirs:
                dprint(f"  🔁 {direction} 方向覆盖零增长 → 反向补扫 {alt}")
                direction = alt
            else:
                dprint("  ⚠️ 上/下两个方向都补扫过且仍无新增覆盖 → 停止补扫")
                break
        pre_ymids = [r['ymid'] for r in rows]
        rr = scroll_timeline_vertical(win, direction)
        scroll_tried.append({'dir': direction, **rr})
        if not rr['ok']:
            if direction == 'down':
                bottom_reached = True
            else:
                top_reached = True
            dprint(f"  ⚠️ {direction} 方向滚不动（{rr.get('reason')}）→ 标记该端到底")
            rows = None
            continue
        _main_track_guard(before_sig, f'恢复滚动[{direction}]')
        rows, img, _, WT, _, eye_x = scan_tracks(win)
        tr = _safe_timeline_rect(win)
        if not rows:
            continue
        shift = _estimate_vshift(pre_ymids, [r['ymid'] for r in rows])
        if shift:
            covered = {y + shift for y in covered}
            dprint(f"  滚动后轨道整体位移 {shift:+d}px，已干净坐标同步平移")
        else:
            dprint("  ⚠️ 滚动后位移估计失败，已干净坐标不平移（可能低估覆盖）")

    # 终验：循环内没明确确认干净时，必须完整扫描复检，扫不到行也不能判绿
    if not clean_confirmed:
        rows2, img2, _, WT2, _, _ = scan_tracks(win)
        tr = _safe_timeline_rect(win)
        if not rows2:
            still_locked, still_hidden = [], []
            dprint("  ⚠️ 收尾终验未扫到轨道，无法确认干净")
        else:
            rows2, _d, img2, WT2 = _reflow_rows(win, rows2, tr)
            in_view = [r for r in rows2 if _row_in_view(r['ymid'], tr)]
            still_locked = [r['ymid'] for r in in_view
                            if is_row_locked(img2, WT2, r['ymid'])]
            still_hidden = [r['ymid'] for r in in_view if r['hidden']]
            covered.update(r['ymid'] for r in in_view
                           if r['ymid'] not in still_locked and r['ymid'] not in still_hidden)

    # 终验若已把"不响应"的行判干净（点击延迟生效），从失败明细里剔除；
    # 仍脏或已滚出可视区（无法确认）的保留——宁可判失败也不虚报
    if unresponsive_rows and not clean_confirmed:
        dirty_now = set(still_locked) | set(still_hidden)
        in_view_now = {r['ymid'] for r in (rows2 or [])}
        kept = []
        for u in unresponsive_rows:
            y = u.get('click_ymid')
            if y in dirty_now or y not in in_view_now:
                kept.append(u)
            else:
                dprint(f"  ℹ️ ymid={y} 终验已干净（点击延迟生效），不计入不响应")
        unresponsive_rows = kept

    # 覆盖不足 = 有轨道始终没被滚进可视区/没被扫到（不是"锁定"，也不能判绿）
    if expected_tracks and len(covered) < expected_tracks:
        scroll_unavailable = True
        dprint(f"  ⚠️ 覆盖不足：已确认干净 {len(covered)}/{expected_tracks} 条轨道，"
               f"缺失轨道仍在可视区外或未被扫到（看不见 ≠ 已解锁）")

    ok = (not scroll_unavailable and not still_locked and not still_hidden
          and not unresponsive_rows)

    # 结论分类：把"看不见"、"不响应"和"真锁着"分开
    if ok:
        reason = 'clean'
    elif unresponsive_rows:
        reason = 'lock_unresponsive'
    elif still_locked or still_hidden:
        reason = 'still_dirty'
    elif scroll_unavailable:
        reason = 'scroll_unavailable'
    else:
        reason = 'unverified'

    if reason == 'clean':
        dprint(f"  ✅ 收尾完成：解锁 {total_unlocked} 行、恢复可见 {total_unhidden} 行，"
               f"覆盖 {len(covered)}/{expected_tracks or '?'} 条轨道")
    elif reason == 'lock_unresponsive':
        dprint(f"  ❌ 有 {len(unresponsive_rows)} 行点击后状态不翻转（重扫命中同一位置，"
               f"不是坐标过期）："
               f"{[(u['kind'], u.get('click_ymid'), (u.get('evidence') or {}).get('type')) for u in unresponsive_rows]}"
               f" → 判定该行不响应锁列/眼睛点击，已停止盲点")
    elif reason == 'scroll_unavailable':
        dprint("  ⚠️ 有轨道不在可视区，且三种滚动模态都滚不到："
               "这是「看不见」，不能判成「锁定」；需人工滚动后复跑")
    return {'unlocked': total_unlocked, 'unhidden': total_unhidden, 'ok': ok,
            'reason': reason, 'still_locked': still_locked, 'still_hidden': still_hidden,
            'scroll_unavailable': scroll_unavailable, 'scroll_tried': scroll_tried,
            'drift_rounds': drift_rounds, 'covered': sorted(covered),
            'expected_tracks': expected_tracks, 'unresponsive': unresponsive_rows,
            'ledger': ledger, 'prescan': prescan}


def hide_text_tracks_only(win) -> List[int]:
    """
    只隐藏字幕轨（text），其他轨道确保可见（点击后验证重试）。
    返回被隐藏的行索引。
    """
    rows, _, _, _, _, eye_x = scan_tracks(win)
    if not rows:
        dprint("hide_text_tracks_only: 没找到轨道行")
        return []
    dprint(f"轨道行 ({len(rows)}): {[(r['type'], r['hidden']) for r in rows]}")

    toggled = []
    for i, r in enumerate(rows):
        want = (r['type'] == 'text')
        if _set_row_hidden(win, eye_x, r['ymid'], want, f"[{r['type']}]"):
            if want:
                toggled.append(i)
        else:
            dprint(f"  ⚠️ 行 {i} [{r['type']}] 设置 hidden={want} 失败")
    return toggled


# ============ 主轨识别 + 预设轨整理（JSON 驱动，准入/正式共用） ============

def find_main_track(win, rows, img=None):
    """
    主轨识别（方案B，2026-12-17）：**几何定性，不再依赖 type=='video'**。

      M2（不变）：该行 cover_x_range 区间对比度列数 >= min_cols（主轨专属 📌封面按钮）
      候选顺序：从最底行往上最多 4 行，第一个通过 M2 的即主轨。

    为什么不再用 type：轨道类型现在只信 UIA，UIA 无信息时是 unknown；
    用「type=='video' 且 ymid 最大」会在类型判错时直接选到预设轨。
    改几何法后，即使最底行是分离出的音频轨（无封面按钮），也会自然上移到真正的
    主轨；类型判 unknown 不影响主轨定位。

    ⚠️ 仍不做"仅凭位置就采用"：M2 不过一律拒绝，宁可返回 None 让调用方报错。
    """
    WL, WT, WW, WH = get_window_rect(win)
    _ensure_geom(win, WL, WT, WW, WH)   # S3-B1：封面列同样锚定时间线左缘
    if img is None:
        img = np.array(capture_region(WL, WT, WW, WH))
    if not rows:
        dprint("find_main_track: 时间线无轨道行")
        return None, False
    cands = sorted(rows, key=lambda r: r['ymid'], reverse=True)[:4]
    cxr = get_param('main_track', 'cover_x_range', [120, 160])
    cx0, cx1 = _hdr_x(cxr[0]), _hdr_x(cxr[1])
    ct = get_param('main_track', 'contrast_threshold', 15)
    mc = int(get_param('main_track', 'min_cols', 3))
    h = img.shape[0]
    for i, main in enumerate(cands, 1):
        y0 = max(0, main['ymid'] - WT - 25)
        y1 = min(h, main['ymid'] - WT + 25)
        m2_ok = False
        if y1 > y0 and cx1 > cx0:
            strip = img[y0:y1, cx0:cx1, :3].astype(int)
            m2_ok = int(((strip.max(axis=(0, 2)) - strip.min(axis=(0, 2))) > ct).sum()) >= mc
        if m2_ok:
            dprint(f"  ✅ 主轨校验通过: ymid={main['ymid']} type={main['type']}"
                   f"（自最底行起第 {i} 行 + M2封面按钮）")
            return main, True
        dprint(f"  ℹ️ 候选 ymid={main['ymid']} type={main['type']} 无封面按钮，上移一行继续")
    dprint(f"  ❌ 主轨校验失败: 最底 {len(cands)} 行均无封面按钮（M2 全不过），拒绝顶替主轨")
    return None, False


def _strip_mean(img, WT, ymid, strip, half_h=12):
    """取锁列条带的 RGB 均值（用于锁定态签名比对）"""
    x0, x1 = _hdr_x(strip[0]), _hdr_x(strip[1])
    y0 = max(0, ymid - WT - half_h)
    y1 = min(img.shape[0], ymid - WT + half_h)
    if x1 <= x0 or y1 <= y0:
        return None
    reg = img[y0:y1, x0:x1, :3].astype(float)
    if reg.size == 0:
        return None
    return reg.reshape(-1, 3).mean(0)


def is_row_locked(img, WT, ymid) -> bool:
    """
    锁定态检测（**蓝像素为主判据**）：
      ① 蓝像素 >= 阈值 → 确实锁着（真锁时蓝量充足，判据不退化）；
      ② 蓝像素 == 0 → 一定没锁。深色轨道底色的亮度条带不作为锁态依据
         （上一轮 ymid=855 就是被 lock_on_mean 亮度最近邻误判成"已锁"，
         点击后状态不翻转，被判 unresponsive）；
      ③ 0 < 蓝像素 < 阈值（弱蓝，图标边缘/半透明）→ 有已学习签名时用 RGB
         最近邻兜底，否则按未锁处理。
    """
    strip = get_param('track_header', 'lock_strip', [38, 62])
    thresh = int(get_param('track_header', 'lock_blue_threshold', 8))
    n_blue = _strip_blue_count(img, WT, ymid, strip)
    if n_blue >= thresh:
        return True
    if n_blue == 0:
        return False
    on = get_param('track_header', 'lock_on_mean', None)
    off = get_param('track_header', 'lock_off_mean', None)
    cur = _strip_mean(img, WT, ymid, strip)
    if cur is not None and on and off:
        d_on = float(np.linalg.norm(cur - np.array(on, dtype=float)))
        d_off = float(np.linalg.norm(cur - np.array(off, dtype=float)))
        return d_on < d_off
    return False


def lock_track(win, ymid, want_locked=True, max_retry=3) -> bool:
    """
    锁定/解锁某行轨道（点 🔒 x=lock_x，JSON 驱动）。
    状态感知：已是目标态直接返回；点击后验证失败自动重试。
    首次点击会**自动学习**锁定态像素签名（lock_on_mean / lock_off_mean）并落盘，
    之后 is_row_locked 用 RGB 均值最近邻判定，不再依赖未校准的蓝像素猜测。
    """
    from ui_calibration import update_param
    WL, WT, WW, WH = get_window_rect(win)
    _ensure_geom(win, WL, WT, WW, WH)   # S3-B1：锁定列同样锚定时间线左缘
    lock_x = int(get_param('track_header', 'lock_x', 50))
    lx = WL + _hdr_x(lock_x)
    strip = get_param('track_header', 'lock_strip', [38, 62])
    for attempt in range(max_retry):
        img = np.array(capture_region(WL, WT, WW, WH))
        if is_row_locked(img, WT, ymid) == want_locked:
            return True
        before = _strip_mean(img, WT, ymid, strip)
        op_mark('点击锁定',
                f'ymid={ymid} → {"锁定" if want_locked else "解锁"} '
                f'@({lx},{ymid}) 尝试{attempt + 1}')
        if not _click_icon(win, lx, ymid):
            time.sleep(0.3)
            continue
        time.sleep(0.5)
        img2 = np.array(capture_region(WL, WT, WW, WH))
        after = _strip_mean(img2, WT, ymid, strip)

        # 首次学习锁定签名（只在未学习时触发一次）
        if before is not None and after is not None and not get_param(
                'track_header', 'lock_on_mean', None):
            if want_locked:
                on_v, off_v = after, before
            else:
                on_v, off_v = before, after
            update_param('track_header', 'lock_off_mean',
                         [round(float(v), 1) for v in off_v])
            update_param('track_header', 'lock_on_mean',
                         [round(float(v), 1) for v in on_v])
            dprint(f"  📌 锁定态签名已学习 ymid={ymid}")
            return True

        if is_row_locked(img2, WT, ymid) == want_locked:
            dprint(f"  🔒 锁定验证通过 ymid={ymid}")
            return True
    dprint(f"  ⚠️ 锁定验证未通过 ymid={ymid}（已重试 {max_retry} 次）")
    return False


def hide_preset_tracks(win):
    """
    预设轨整理（准入/正式流程共用的标准入口）：
      ① find_main_track 双重校验定主轨
      ② 非主轨 **从下往上** 逐行：lock_track 锁定 → _set_row_hidden 隐藏（验证重试）
      ③ 每轮结束重扫，未隐藏干净的继续下一轮（最多 3 轮）
      ④ 主轨确保可见
    返回 (main_row, preset_rows)；识别失败 main_row=None。

    ⚠️ 关键教训：隐藏某行后，**该行下方各行会整体上移**（约 46px），
    若沿用隐藏前的 ymid 继续点，点击会落在错误行上（实测第 3 条轨连点 10 次全败）。
    所以必须：从最下面一条预设轨开始（下方只有主轨，互不影响），
    并且每轮重新 scan_tracks 拿最新 ymid。
    """
    rows, img, WL, WT, WW, eye_x = scan_tracks(win)
    if not rows:
        dprint("hide_preset_tracks: 没找到轨道行")
        return None, []
    # 2026-12-17：这里原本先 find_main_track 一次、循环里又重扫再 find 一次，
    # 前者的结果只用于打印就被覆盖 —— 白花 1.5~1.7s（M2 封面校验含截图+像素判定）。
    # 改为只在循环第一轮算一次，打印与 all_presets 都基于同一次结果。
    all_presets = []
    for rnd in range(3):
        rows, img, WL, WT, WW, eye_x = scan_tracks(win)
        main, m2_ok = find_main_track(win, rows, img)
        if main is None:
            if rnd == 0:
                return None, []
            dprint("  ⚠️ 重扫后主轨丢失，中止预设轨整理")
            break
        # 主轨恒在时间线最底：主轨 ymid 以下的行是底部刻度/空轨占位/分离音频
        # 等非数据 UI（剪映 5.9 主轨下方的横向亮带会被 detect_track_rows 误判成
        # 轨道行：亮度仅 ~130，刚过 row_brightness_thresh=90），既非主轨也非
        # 预设轨——统一排除，避免误点 + 轨道数对账虚高（准入 5≠4 失败的根因）。
        _main_y = int(main['ymid'])
        rows = [r for r in rows if int(r['ymid']) <= _main_y]
        if rnd == 0:
            all_presets = [r for r in rows if r is not main]
            dprint(f"预设轨 {len(all_presets)} 条待 锁定+隐藏"
                   f"（主轨 ymid={main['ymid']}, M2={'过' if m2_ok else '未过'}）")
        todo = [r for r in rows if r is not main and not r['hidden']]
        if not todo:
            break
        if rnd:
            dprint(f"  第 {rnd + 1} 轮重扫：仍有 {len(todo)} 条未隐藏")
        # 从下往上（ymid 降序）：隐藏靠下的行不影响上方行的位置
        failed = 0
        for r in sorted(todo, key=lambda x: -x['ymid']):
            lock_track(win, r['ymid'], want_locked=True)
            if not _set_row_hidden(win, eye_x, r['ymid'], True,
                                   f"预设轨[{r['type']}] ymid={r['ymid']}"):
                failed += 1
                dprint(f"  ⚠️ 预设轨 ymid={r['ymid']} 隐藏失败，下轮重试")
        # 2026-12-17：本轮全部成功就跳过下一轮"空转验证扫描"——
        # _set_row_hidden 内部已是「读状态→点→点完再验证」，返回 True 即达标。
        # 这样主轨校验从 4 次降到 2 次（rnd0 决策 + 末尾保可见前重扫），省约 3.4s。
        if not failed:
            break

    # 主轨保可见（用最新扫描的 ymid）
    rows, img, WL, WT, WW, eye_x = scan_tracks(win)
    main_now, _ = find_main_track(win, rows, img)
    if main_now:
        _set_row_hidden(win, eye_x, main_now['ymid'], False, "主轨[保可见]")
    return main_now or main, all_presets
