# -*- coding: utf-8 -*-
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'pipeline_ui'))

import numpy as np

import ui_calibration
import ui_core
import ui_extract_audio
import ui_recognize_translate
import ui_track_ops
import ui_verify
import ui_vocal_separate


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


# 颜色判据「窄条噪声」失败态：中性占比高 + 最宽彩色条 70px（< 视宽 10%）。
# 这是生产里 _judge_selection_by_color 把段边界误判成漏选的形态，select_main_track
# 会把放行权交给几何证据（_grade_borders）。见 ui_core.select_main_track 的方案 B。
_SEL_COLOR_NARROW_META = {'neutral_ratio': 0.85, 'worst_run_px': 70, 'width': 1800,
                          'min_run_px': 30, 'sel_ref_lum': 248, 'theme_guess': 'light'}


def _patch_selection_color_narrow_noise(monkeypatch):
    """把颜色判据钉成「窄条噪声 → 不通过」，使放行完全由几何证据决定。

    select_main_track 的放行 = 时间码 + 颜色，颜色失败时只有"窄条噪声 + 几何通过"
    才兜底放行（ui_core.select_main_track 方案 B）。颜色判据要读真实时间线 rect 与
    条带截图，离线不可构造；本文件的几何用例（端点对齐 / 缩放漏数 / 合并比）因此
    把颜色固定成窄条噪声态，只考核 _grade_borders 的结论。
    颜色判据本身由 test_judge_selection_by_color_* 与窄条放行用例覆盖。
    """
    monkeypatch.setattr(
        ui_core, '_main_track_selection_state',
        lambda _win, _ymid, half_h=18, seg_width=None:
        (False, '主轨有 1 段未选中素材色（窄条噪声）', dict(_SEL_COLOR_NARROW_META)))


def test_recognize_selection_uses_actual_single_segment_count(monkeypatch, tmp_path):
    """单集草稿的两条白边就是完整全选，不能落入默认的至少两段判据。"""
    win = object()
    captured = {}
    monkeypatch.setattr(ui_recognize_translate, 'op_stage', lambda *_args: None)
    monkeypatch.setattr(ui_recognize_translate, 'dprint', lambda *_args: None)
    monkeypatch.setattr(ui_recognize_translate, 'connect_jianying', lambda: (win, 'edit'))
    monkeypatch.setattr(ui_recognize_translate, 'ensure_maximized', lambda current: current)
    monkeypatch.setattr(ui_recognize_translate, '_draft_texts_count', lambda: 0)
    monkeypatch.setattr(ui_recognize_translate, '_draft_english_text_count', lambda: 0)
    monkeypatch.setattr(ui_recognize_translate, 'scan_tracks',
                        lambda _win: ([{'type': 'text'}], None, 0, 0, 0, 0))
    monkeypatch.setattr(ui_vocal_separate, '_draft_video_segment_count', lambda: 1)

    def fake_select(**kwargs):
        captured.update(kwargs)
        return False

    monkeypatch.setattr(ui_recognize_translate, 'select_main_track', fake_select)
    result = ui_recognize_translate.run_recognize_translate(workdir=str(tmp_path))

    assert result['ok'] is False
    assert captured == {'win': win, 'expect_segments': 1}


@pytest.mark.parametrize(('observed_segments', 'line_xs', 'expected_ok'), [
    # 单段 + 描边端点贴内容两端 → 通过
    (4, [240, 254], True),
    # 单段 + 无描边 → 失败
    (0, [], False),
])
def test_single_track_selection_rejects_only_missing_segments(
        monkeypatch, observed_segments, line_xs, expected_ok):
    """exp=1 时不数段数（缩略图白内容会虚增），用端点对齐判。"""
    win = object()
    rect = (0, 0, 200, 200)
    monkeypatch.setattr(ui_core, 'get_window_rect', lambda _win: rect)
    monkeypatch.setattr(ui_core, 'require_maximized',
                        lambda _win, expect_rect=None: (True, expect_rect, False))
    monkeypatch.setattr(ui_core, 'ensure_keyboard_focus', lambda _win: True)
    monkeypatch.setattr(ui_core, '_read_playhead_timecode',
                        lambda _win: ('00:00:00:00', '00000000', ''))
    monkeypatch.setattr(ui_core, '_main_outline_segments',
                        lambda _win, _ymid: (observed_segments, line_xs, ''))
    # exp=1 用端点对齐：内容端点贴白线两端
    if line_xs:
        cx0, cx1 = min(line_xs), max(line_xs)
    else:
        cx0, cx1 = 240, 254
    monkeypatch.setattr(ui_core, '_main_track_content_bounds',
                        lambda _win, _ymid: (cx0, cx1, f'ok [{cx0},{cx1}]'))
    monkeypatch.setattr(ui_core, 'op_mark', lambda *_args: None)
    monkeypatch.setattr(ui_core, 'dprint', lambda *_args: None)
    monkeypatch.setattr(ui_core.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'press', lambda *_args: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'hotkey', lambda *_args: None)
    _patch_selection_color_narrow_noise(monkeypatch)   # 放行权交给端点对齐

    assert ui_core.select_main_track(
        settle=0, win=win, main_row={'ymid': 100}, expect_segments=1) is expected_ok


@pytest.mark.parametrize(
    ('observed_segments', 'line_xs', 'bounds', 'draft_n', 'expected_ok'),
    [
        # 缩放漏数：segs=32<61 但端点对齐 + draft 61 段 + 合并比 1.9 → 通过
        (32, [246, 304, 354, 1967], (246, 1967, 'ok'), 61, True),
        # 只选左端：白线聚在 [246,280]，内容在 [246,1967] → 右端不对齐 → 失败
        (3, [246, 260, 280], (246, 1967, 'ok'), 61, False),
        # 内容右端就是白线右端但 draft 段数错 → 仍通过（draft 只作日志，非硬性门禁）
        (32, [246, 304, 354, 1967], (246, 1967, 'ok'), 60, True),
        # 只选 1 段（白线只有两条，segs=1<2）→ 失败
        (1, [246, 260], (246, 1967, 'ok'), 61, False),
        # bounds=None 降级：segs≥2 + draft 段数对得上 → 通过
        (32, [246, 304, 1967], None, 61, True),
        # bounds=None 降级：segs≥2 但 draft 段数不对 → 失败
        (32, [246, 304, 1967], None, 60, False),
        # bounds=None 降级 + draft=None → 失败
        (32, [246, 304, 1967], None, None, False),
        # 合并比 >3.0 但 draft 真值与 exp 一致 → 大集数缩放漏数，放行
        # （2026-12 破庙收徒 268 集事故：segs 只数到 5，合并比 53.6，实为重跑全失败）
        (10, [246, 320, 400, 520, 650, 800, 1000, 1200, 1500, 1800, 1967],
         (246, 1967, 'ok'), 61, True),
        # 合并比 >3.0 且 draft 段数对不上 → 无真值兜底，仍硬拦截防伪
        (10, [246, 320, 400, 520, 650, 800, 1000, 1200, 1500, 1800, 1967],
         (246, 1967, 'ok'), 60, False),
        # 合并比 >3.0 且 draft=None → 无真值兜底，仍硬拦截
        (10, [246, 320, 400, 520, 650, 800, 1000, 1200, 1500, 1800, 1967],
         (246, 1967, 'ok'), None, False),
    ])
def test_select_main_track_zoom_leak_fallback(
        monkeypatch, observed_segments, line_xs, bounds, draft_n, expected_ok):
    """exp>=2 时主判据是端点对齐 + segs>=2；bounds=None 降级到 segs + draft。"""
    win = object()
    rect = (0, 0, 200, 200)
    monkeypatch.setattr(ui_core, 'get_window_rect', lambda _win: rect)
    monkeypatch.setattr(ui_core, 'require_maximized',
                        lambda _win, expect_rect=None: (True, expect_rect, False))
    monkeypatch.setattr(ui_core, 'ensure_keyboard_focus', lambda _win: True)
    monkeypatch.setattr(ui_core, '_read_playhead_timecode',
                        lambda _win: ('00:00:00:00', '00000000', ''))
    monkeypatch.setattr(ui_core, '_main_outline_segments',
                        lambda _win, _ymid: (observed_segments, line_xs, ''))
    monkeypatch.setattr(ui_core, '_main_track_content_bounds',
                        lambda _win, _ymid: bounds)
    monkeypatch.setattr(ui_core, '_read_draft_main_segments', lambda: draft_n)
    monkeypatch.setattr(ui_core, 'op_mark', lambda *_args: None)
    monkeypatch.setattr(ui_core, 'dprint', lambda *_args: None)
    monkeypatch.setattr(ui_core.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'press', lambda *_args: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'hotkey', lambda *_args: None)
    _patch_selection_color_narrow_noise(monkeypatch)   # 放行权交给描边几何

    assert ui_core.select_main_track(
        settle=0, win=win, main_row={'ymid': 100}, expect_segments=61) is expected_ok


@pytest.mark.parametrize(
    ('line_xs', 'bounds', 'right_tol', 'expected_ok'),
    [
        # 2026-12-01 真实 60 集实测：内容右端 1965，白线右端 1967
        ([254, 280, 1967], (205, 1965, 'ok'), 16, True),
        # 右差 5 在容差内
        ([254, 310, 1820, 1960], (205, 1965, 'ok'), 16, True),
        # 右差 21 > tol=16 → 失败
        ([254, 310, 1820, 1944], (205, 1965, 'ok'), 16, False),
        # 只选左端（白线右端 310，内容右端 1965）→ 失败
        ([254, 280, 310], (205, 1965, 'ok'), 16, False),
        # 轨道头图标列导致左端偏左 49px，不影响判定（只看右端）
        ([254, 280, 1967], (205, 1965, 'ok'), 16, True),
        # 无白线 → 失败
        ([], (205, 1965, 'ok'), 16, False),
        # bounds=None → 失败（不降级给这个函数）
        ([254, 1967], None, 16, False),
        # 白线右端超出内容右端（选中描边比素材略外扩）→ 通过
        ([254, 310, 1820, 2000], (205, 1965, 'ok'), 16, True),
    ])
def test_borders_hug_content(line_xs, bounds, right_tol, expected_ok):
    """_borders_hug_content 只看右端对齐（左端被轨道头图标列污染，不可用）。"""
    ok, detail = ui_core._borders_hug_content(line_xs, bounds, right_tol)
    assert ok is expected_ok, detail


def test_grade_borders_single_segment(monkeypatch):
    """exp=1：右端对齐通过 / bounds=None 不放行 / 右端不对齐失败。"""
    ok, _ = ui_core._grade_borders(
        segs=4, line_xs=[240, 254], exp=1,
        bounds=(205, 250, 'ok'), draft_n=1, win=None)
    assert ok is True
    # 右端不对齐（白线只到 260，内容右端 800）
    ok, _ = ui_core._grade_borders(
        segs=4, line_xs=[240, 260], exp=1,
        bounds=(205, 800, 'ok'), draft_n=1, win=None)
    assert ok is False
    # bounds=None
    ok, _ = ui_core._grade_borders(
        segs=4, line_xs=[240, 254], exp=1,
        bounds=None, draft_n=1, win=None)
    assert ok is False


def test_grade_borders_large_episode_zoom_merge():
    """2026-12 破庙收徒事故复现：exp=268 缩放后 segs=5，合并比 53.6，
    但 draft 真值 268==exp + 右端对齐 → 必须放行（像素漏数是缩放假象）。"""
    # bounds 用 4 元组（带素材段列表）走语义漏选判定，与生产口径一致
    bounds = (205, 1970, '内容 x=[205,1970] 宽 1765px', [(205, 1970)])
    line_xs = [205, 540, 980, 1420, 1700, 1970]   # 6 条白线 → 5 段，铺满内容宽
    ok, why = ui_core._grade_borders(
        segs=5, line_xs=line_xs, exp=268,
        bounds=bounds, draft_n=268, win=None)
    assert ok is True, why
    assert '兜底放行' in why
    # 同像素但 draft 真值缺失 → 无兜底，仍硬拦截
    ok2, why2 = ui_core._grade_borders(
        segs=5, line_xs=line_xs, exp=268,
        bounds=bounds, draft_n=None, win=None)
    assert ok2 is False, why2


def test_select_main_track_none_exp_degrades_to_draft(monkeypatch):
    """expect_segments=None 时再读 draft，读不到 → 不放行。"""
    win = object()
    rect = (0, 0, 200, 200)
    monkeypatch.setattr(ui_core, 'get_window_rect', lambda _win: rect)
    monkeypatch.setattr(ui_core, 'require_maximized',
                        lambda _win, expect_rect=None: (True, expect_rect, False))
    monkeypatch.setattr(ui_core, 'ensure_keyboard_focus', lambda _win: True)
    monkeypatch.setattr(ui_core, '_read_playhead_timecode',
                        lambda _win: ('00:00:00:00', '00000000', ''))
    monkeypatch.setattr(ui_core, '_main_outline_segments',
                        lambda _win, _ymid: (4, [246, 310, 1820, 1979], ''))
    monkeypatch.setattr(ui_core, '_main_track_content_bounds',
                        lambda _win, _ymid: (246, 1979, 'ok'))
    monkeypatch.setattr(ui_core, '_read_draft_main_segments', lambda: None)
    monkeypatch.setattr(ui_core, 'op_mark', lambda *_args: None)
    monkeypatch.setattr(ui_core, 'dprint', lambda *_args: None)
    monkeypatch.setattr(ui_core.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'press', lambda *_args: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'hotkey', lambda *_args: None)

    assert ui_core.select_main_track(
        settle=0, win=win, main_row={'ymid': 100}, expect_segments=None) is False


# ── 主轨选中态「颜色判据」（_judge_selection_by_color，纯像素、可离线构造）──

def _main_track_band(width=400, height=36, bg=(248, 248, 248)):
    """主轨行条带：默认整条中性白（实测全选色 RGB≈248,248,248）。"""
    band = np.zeros((height, width, 3), dtype=np.uint8)
    band[:, :] = bg
    return band


def _patch_select_track_geometry(monkeypatch, segs, line_xs, bounds, draft_n=1):
    """select_main_track 的几何/键盘取证全打桩（只留颜色判据由用例自己给）。"""
    monkeypatch.setattr(ui_core, 'get_window_rect', lambda _win: (0, 0, 200, 200))
    monkeypatch.setattr(ui_core, 'require_maximized',
                        lambda _win, expect_rect=None: (True, expect_rect, False))
    monkeypatch.setattr(ui_core, 'ensure_keyboard_focus', lambda _win: True)
    monkeypatch.setattr(ui_core, '_read_playhead_timecode',
                        lambda _win: ('00:00:00:00', '00000000', ''))
    monkeypatch.setattr(ui_core, '_main_outline_segments',
                        lambda _win, _ymid: (segs, line_xs, ''))
    monkeypatch.setattr(ui_core, '_main_track_content_bounds',
                        lambda _win, _ymid: bounds)
    monkeypatch.setattr(ui_core, '_read_draft_main_segments', lambda: draft_n)
    monkeypatch.setattr(ui_core, 'op_mark', lambda *_args: None)
    monkeypatch.setattr(ui_core, 'dprint', lambda *_args: None)
    monkeypatch.setattr(ui_core.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'press', lambda *_args: None)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'hotkey', lambda *_args: None)


def test_judge_selection_by_color_flags_narrow_strip_at_dense_segments():
    """121 段（段宽≈14.5px）时 70px 彩色窄条仍被判成"未选中素材色"。

    该形态是白描边与缩略图混叠，颜色判据本身证伪不了；放行要看几何证据。
    """
    band = _main_track_band()
    band[:, 200:270] = (40, 160, 120)          # 70px 青绿窄条（五灵根废体实测同形）

    ok, why, meta = ui_core._judge_selection_by_color(band, seg_width=14.5)

    assert ok is False
    assert '未选中素材色' in why
    assert meta['min_run_px'] == 30            # 固定 30px（不再随段宽放大，见判据注释）
    assert meta['seg_width_px'] == 14.5        # 段宽只作诊断上下文，不参与判定
    assert meta['worst_run_px'] == 70
    assert meta['neutral_ratio'] > 0.8         # 整条绝大部分仍是选中白
    assert meta['width'] == 400


def test_select_main_track_passes_on_narrow_color_noise_with_geometry(monkeypatch):
    """颜色失败仅是窄条噪声（中性 85% / 最宽 70px≤视宽 10%）+ 几何通过 → 放行。"""
    win = object()
    _patch_select_track_geometry(monkeypatch, segs=4, line_xs=[240, 254],
                                 bounds=(240, 254, 'ok'), draft_n=1)
    monkeypatch.setattr(
        ui_core, '_main_track_selection_state',
        lambda *_a, **_k: (False, '主轨有 1 段未选中素材色（窄条噪声）',
                           dict(_SEL_COLOR_NARROW_META)))

    assert ui_core.select_main_track(
        settle=0, win=win, main_row={'ymid': 100}, expect_segments=1) is True


def test_judge_selection_by_color_rejects_fully_colored_track():
    """整条青绿（中性占比 0）是真漏选：不能因为"没有成片彩色段"以外的原因放过。"""
    band = _main_track_band(bg=(30, 140, 110))

    ok, why, meta = ui_core._judge_selection_by_color(band, seg_width=14.5)

    assert ok is False
    assert meta['neutral_ratio'] == 0.0
    assert meta['worst_run_px'] == 400         # 整条一个彩色 run
    assert '未选中素材色' in why


def test_select_main_track_rejects_fully_colored_track_even_if_geometry_passes(monkeypatch):
    """真漏选（整条青绿）不许用几何兜底放行：安全门禁不能被几何证据绕过。"""
    win = object()
    _patch_select_track_geometry(monkeypatch, segs=4, line_xs=[240, 254],
                                 bounds=(240, 254, 'ok'), draft_n=1)
    monkeypatch.setattr(
        ui_core, '_main_track_selection_state',
        lambda *_a, **_k: (False, '主轨有 1 段未选中素材色（整条青绿）',
                           {'neutral_ratio': 0.0, 'worst_run_px': 1800,
                            'width': 1800, 'min_run_px': 30, 'sel_ref_lum': 93}))

    assert ui_core.select_main_track(
        settle=0, win=win, main_row={'ymid': 100}, expect_segments=1) is False


def test_layout_uses_workdir_draft_name_without_mtime_guess(monkeypatch, tmp_path):
    drafts = tmp_path / 'drafts'
    current = drafts / 'current'
    stale = drafts / 'stale'
    current.mkdir(parents=True)
    stale.mkdir()
    (current / 'draft_content.json').write_text(json.dumps({
        'tracks': [{'type': 'video'}, {'type': 'text'}, {'type': 'audio'}],
    }), encoding='utf-8')
    (stale / 'draft_content.json').write_text(json.dumps({
        'tracks': [{'type': 'video'}],
    }), encoding='utf-8')
    workdir = tmp_path / 'work'
    workdir.mkdir()
    (workdir / '_state.json').write_text(
        json.dumps({'draft_name': 'current', 'completed': ['init_draft']}),
        encoding='utf-8')
    monkeypatch.setattr(ui_recognize_translate, 'DRAFT_ROOT', str(drafts))
    monkeypatch.setattr(ui_recognize_translate, '_active_draft_name',
                        lambda: (_ for _ in ()).throw(AssertionError('不应按 mtime 猜草稿')))

    assert ui_verify._draft_display_types(str(workdir)) == (
        ['audio', 'text', 'video'], 'current')


def test_layout_without_recorded_draft_name_safely_degrades(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_recognize_translate, 'DRAFT_ROOT', str(tmp_path))
    monkeypatch.setattr(ui_recognize_translate, '_active_draft_name',
                        lambda: (_ for _ in ()).throw(AssertionError('不应按 mtime 猜草稿')))

    assert ui_verify._draft_display_types(str(tmp_path)) == (None, None)


def test_restore_last_light_failure_forces_full_scan_and_fails(monkeypatch):
    win = object()
    row = {'type': 'text', 'ymid': 100, 'hidden': True}
    img = object()
    scan_calls = []

    monkeypatch.setattr(ui_track_ops, 'get_window_rect', lambda _win: (0, 0, 200, 200))
    monkeypatch.setattr(ui_track_ops, '_ensure_geom', lambda *args: None)
    monkeypatch.setattr(ui_track_ops, '_hdr_x', lambda value: value)
    monkeypatch.setattr(ui_track_ops, 'is_row_locked', lambda *args: False)
    monkeypatch.setattr(ui_track_ops, '_light_row_state',
                        lambda *args: (img, [], [row['ymid']]))
    monkeypatch.setattr(ui_track_ops.pyautogui, 'click', lambda *args: None)
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_calibration, 'get_param',
                        lambda _section, key, default=None: 50 if key == 'lock_x' else default)

    def dirty_scan(_win):
        scan_calls.append(_win)
        return [row], img, 0, 0, 200, 75

    monkeypatch.setattr(ui_track_ops, 'scan_tracks', dirty_scan)
    monkeypatch.setattr(ui_track_ops, '_draft_track_count', lambda: 0)
    hint = ([row], img, 0, 0, 200, 75)

    result = ui_track_ops.restore_all_tracks(win, max_rounds=1, scan_hint=hint)

    assert scan_calls == [win]
    assert result['ok'] is False


def _draft_sig_before():
    """分离前的草稿指纹：主轨 5 段 / videos=7 / 没有 audio 轨。"""
    return {
        'mtime': 0.0, 'size': 40000, 'n_tracks': 5, 'main_id': 'main1',
        'main_segments': 5,
        'track_index': {'main1': {'type': 'video', 'n_segments': 5}},
        'n_videos': 7, 'video_paths': set(), 'video_ids': set(),
        'audio_tracks': [], 'audio_shape': (), 'audios_by_id': {},
    }


def _draft_sig_after_ok():
    """分离成功：主轨 5 段不变、videos 不变、新增 audio 轨且素材带原声标记。"""
    sig = _draft_sig_before()
    sig.update({
        'mtime': 1.0, 'size': 41000, 'n_tracks': 6,
        'track_index': {'main1': {'type': 'video', 'n_segments': 5}},
        'audio_tracks': [{'id': 'aud1', 'segments': [{'material_id': 'am1'}]}],
        'audio_shape': (1,),
        'audios_by_id': {'am1': {'id': 'am1', 'video_original_sound': True}},
    })
    return sig


def _patch_extract_draft(monkeypatch, after_sig=None):
    """把分离前后的 draft 对账换成固定指纹（单测不读真实草稿）。"""
    monkeypatch.setattr(ui_extract_audio, '_draft_path', lambda: 'draft.json')
    monkeypatch.setattr(ui_extract_audio, '_draft_sig', lambda _p: _draft_sig_before())
    monkeypatch.setattr(
        ui_extract_audio, '_wait_separation_applied',
        lambda *_a, **_k: {
            'state': 'stable', 'sig': after_sig or _draft_sig_after_ok(),
            'samples': 1, 'first_drop': None, 'stable_at': 2.0,
            'reason': '', 'key_sends': 1,
        })


def test_extract_audio_propagates_restore_failure(monkeypatch, tmp_path):
    win = object()
    main = {'type': 'video', 'ymid': 100, 'hidden': False}
    audio = {'type': 'audio', 'ymid': 150, 'hidden': False}
    scans = iter([
        ([main], None, 0, 0, 200, 75, win),
        ([main, audio], object(), 0, 0, 200, 75, win),
    ])
    forbidden_calls = []

    monkeypatch.setattr(ui_extract_audio, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, '_ensure_edit_page', lambda _win: (win, True))
    monkeypatch.setattr(ui_extract_audio, 'ensure_maximized', lambda value: value)
    # [1/6] 回顶后能看到顶部两条字幕轨（新版少于此数会直接拒绝继续）
    monkeypatch.setattr(ui_extract_audio, '_top_text_cluster',
                        lambda _win: ([{'type': 'text', 'ymid': 80},
                                       {'type': 'text', 'ymid': 40}], 75, win))
    monkeypatch.setattr(ui_extract_audio, 'lock_track', lambda *args, **kwargs: None)
    monkeypatch.setattr(ui_extract_audio, '_safe_scan', lambda _win: next(scans))
    monkeypatch.setattr(ui_extract_audio, 'find_main_track', lambda *args: (main, True))
    monkeypatch.setattr(ui_extract_audio, 'select_main_track', lambda **kwargs: True)
    # 分离前复检依赖真实 UI 扫描，不在流程用例覆盖范围内，直接放行
    monkeypatch.setattr(ui_extract_audio, '_pre_separation_recheck', lambda _win, _subs: '')
    monkeypatch.setattr(ui_extract_audio.pyautogui, 'hotkey', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio.time, 'sleep', lambda _seconds: None)
    # 回顶依赖真实窗口几何，流程用例里直接放行
    monkeypatch.setattr(ui_extract_audio, '_scroll_to_top', lambda *args, **kwargs: (True, ''))
    _patch_extract_draft(monkeypatch)
    monkeypatch.setattr(ui_extract_audio, 'restore_all_tracks',
                        lambda *args, **kwargs: {'ok': False})
    hides = []
    monkeypatch.setattr(ui_extract_audio, '_set_row_hidden',
                        lambda _win, _eye, ymid, _want, _tag: hides.append(ymid))
    monkeypatch.setattr(ui_extract_audio, '_write_final_layout',
                        lambda *args: forbidden_calls.append('write_layout'))

    def unexpected_timeline(*args):
        forbidden_calls.append('timeline')
        return False

    monkeypatch.setattr(ui_extract_audio, 'op_timeline', unexpected_timeline)

    result = ui_extract_audio.run_extract_audio(workdir=str(tmp_path))

    assert result['ok'] is False
    assert '恢复轨道失败' in result['error']
    assert sorted(hides) == [40, 80]        # [1/6] 只隐藏顶部两条字幕轨
    assert forbidden_calls == []            # 恢复失败后不再落盘/进时间线


def _wait_for_artifacts(monkeypatch, video_segments, file_count):
    clock = _FakeClock()
    monkeypatch.setattr(ui_vocal_separate, 'time', clock)
    monkeypatch.setattr(ui_vocal_separate, '_draft_video_segment_count',
                        lambda: video_segments)
    monkeypatch.setattr(ui_vocal_separate, '_vocal_alg_artifacts',
                        lambda: (file_count, float(file_count)))
    monkeypatch.setattr(ui_vocal_separate, 'dprint', lambda *args: None)
    # 本组用例只考核「产物完整性 = 主轨段数×2」这一判据：产物数恒定（既不长也不齐）
    # 的场景由停滞看门狗负责判死（见 test_vocal_stall_watchdog_raises_*），
    # 这里把停滞阈值放大到硬上限之外，让流程走软上限→硬上限的"仍未齐 → 返回 False"。
    monkeypatch.setattr(ui_vocal_separate, '_STALL_SECS', 10 ** 9)
    return ui_vocal_separate._wait_vocal_done_by_artifacts(45)


@pytest.mark.parametrize(
    'video_segments,file_count,expected_done,expected_files,expected_mb', [
        (2, 3, False, 4, 3.0),
        (2, 4, True, 4, 4.0),
        (0, 4, False, 0, 4.0),
    ])
def test_vocal_artifacts_require_complete_expected_stable_set(
        monkeypatch, video_segments, file_count,
        expected_done, expected_files, expected_mb):
    done, files, expected, mb = _wait_for_artifacts(
        monkeypatch, video_segments, file_count)

    assert done is expected_done
    assert files == file_count
    assert expected == expected_files
    assert mb == expected_mb


def test_vocal_expected_recovers_after_transient_draft_read_failure(monkeypatch):
    clock = _FakeClock()
    segment_counts = iter([0, 2])
    monkeypatch.setattr(ui_vocal_separate, 'time', clock)
    monkeypatch.setattr(ui_vocal_separate, '_draft_video_segment_count',
                        lambda: next(segment_counts))
    monkeypatch.setattr(ui_vocal_separate, '_vocal_alg_artifacts', lambda: (4, 4.0))
    monkeypatch.setattr(ui_vocal_separate, 'dprint', lambda *args: None)

    # expected 由 0 恢复到 4 时已过了部分主预算，靠 D 的 60s 稳定宽限走完 30s 判据
    assert ui_vocal_separate._wait_vocal_done_by_artifacts(45) == (True, 4, 4, 4.0)


def test_vocal_reached_at_timeout_gets_stability_grace(monkeypatch):
    """D: 主预算到点时产物数已齐、但还没走完 30s 稳定窗 → 追加 60s 宽限，不判失败。

    旧逻辑（无宽限）在主循环结束后直接 return False；本用例主预算 25s 内 4/4 已齐，
    稳定窗在 t≈40s 才满足，必须靠宽限窗救回。
    """
    clock = _FakeClock()
    monkeypatch.setattr(ui_vocal_separate, 'time', clock)
    monkeypatch.setattr(ui_vocal_separate, '_draft_video_segment_count', lambda: 2)
    monkeypatch.setattr(ui_vocal_separate, '_vocal_alg_artifacts', lambda: (4, 4.0))
    monkeypatch.setattr(ui_vocal_separate, 'dprint', lambda *args: None)

    done, files, expected, mb = ui_vocal_separate._wait_vocal_done_by_artifacts(25)
    assert done is True
    assert (files, expected, mb) == (4, 4, 4.0)
    # 稳定窗在宽限期内才满足：主预算 25s 不够走完 30s，时钟必已推进到 ≥40s
    assert clock.time() >= 40.0


def test_vocal_stall_watchdog_judges_frozen_artifacts_as_dead(monkeypatch):
    """产物停在 3/4 且 300s 无增长 → 判“分离线程已死”并抛错，不是默默继续等。

    2026-12-15 混沌事故：产物 1 分钟后停在 5/524，窗口仍 Responding，白等 73 分钟。
    软上限只是“到点还有进展就顺延”，僵死必须由停滞看门狗收口。
    """
    clock = _FakeClock()
    monkeypatch.setattr(ui_vocal_separate, 'time', clock)
    monkeypatch.setattr(ui_vocal_separate, '_draft_video_segment_count', lambda: 2)
    monkeypatch.setattr(ui_vocal_separate, '_vocal_alg_artifacts', lambda: (3, 3.0))
    monkeypatch.setattr(ui_vocal_separate, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_vocal_separate, '_check_hung_and_raise', lambda *_a: None)
    monkeypatch.setattr(ui_vocal_separate, 'save_evidence', lambda *_a, **_k: None)
    monkeypatch.setattr(ui_vocal_separate, '_safe_ui_call', lambda *_a, **_k: False)

    with pytest.raises(ui_vocal_separate.JianyingHungError) as ei:
        ui_vocal_separate._wait_vocal_done_by_artifacts(45)
    assert '停滞' in str(ei.value)
    assert '3/4' in str(ei.value)


def _verify_with_row(monkeypatch, tmp_path, expected_overrides, actual_overrides):
    expected = {'type': 'video', 'ymid': 100, 'hidden': False}
    expected.update(expected_overrides)
    actual = {
        'type': 'video', 'ymid': 100, 'hidden': False,
        'uia_type': 'video', 'color_type': 'video',
        'type_source': 'uia', 'confidence': 'high',
        'segments_uia': 1, 'channel_conflict': False,
    }
    actual.update(actual_overrides)
    win = object()

    monkeypatch.setattr(ui_verify, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_verify, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_verify, 'connect_jianying', lambda: (win, 'edit'))
    monkeypatch.setattr(ui_verify, '_scan_with_evidence',
                        lambda _win: ([actual], object(), 0, 0, 200, 75, None, [actual]))
    monkeypatch.setattr(ui_verify, 'save_screenshot', lambda *args: None)

    def fake_get_param(section, key, default=None):
        if section == 'final_layout' and key == 'tracks':
            return [expected]
        return default

    monkeypatch.setattr(ui_verify, 'get_param', fake_get_param)
    result = ui_verify.run_verify(workdir=str(tmp_path))
    report = json.loads(Path(result['report']).read_text(encoding='utf-8'))
    return result, report


def test_verify_video_audio_channel_conflict_stays_warn(monkeypatch, tmp_path):
    win = object()
    row = {'type': 'video', 'ymid': 100, 'hidden': False}
    monkeypatch.setattr(ui_verify, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_verify, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_verify, 'connect_jianying', lambda: (win, 'edit'))
    monkeypatch.setattr(ui_verify, 'scan_tracks',
                        lambda _win: ([row], object(), 0, 0, 200, 75))
    monkeypatch.setattr(ui_verify, 'get_timeline_rect', lambda _win: (0, 80, 500, 300))
    monkeypatch.setattr(ui_verify, '_collect_uia_segments', lambda _win: [])
    monkeypatch.setattr(ui_verify, 'classify_track_ys', lambda _win: [('video', 100)])
    monkeypatch.setattr(ui_verify, 'classify_row_color', lambda *args: 'audio')
    monkeypatch.setattr(ui_verify, 'save_screenshot', lambda *args: None)
    monkeypatch.setattr(
        ui_verify, 'get_param',
        lambda section, key, default=None: (
            [{'type': 'audio', 'ymid': 100, 'hidden': False}]
            if section == 'final_layout' and key == 'tracks' else default
        ),
    )

    result = ui_verify.run_verify(workdir=str(tmp_path))
    report = json.loads(Path(result['report']).read_text(encoding='utf-8'))

    assert result['ok'] is True
    assert result['state'] == 'WARN'
    assert report['recon'][0]['actual']['channel_conflict'] is True
    assert report['recon'][0]['verdict'] == 'warn'


@pytest.mark.parametrize('actual_overrides', [
    {'hidden': True},
    {'type': 'audio', 'uia_type': 'audio', 'color_type': 'audio'},
])
def test_verify_definite_hidden_or_uia_type_mismatch_fails(
        monkeypatch, tmp_path, actual_overrides):
    result, report = _verify_with_row(monkeypatch, tmp_path, {}, actual_overrides)
    assert result['ok'] is False
    assert result['state'] == 'FAIL'
    assert report['recon'][0]['verdict'] == 'fail'


# ============ 轨道可视区 / 多态滚动（T5 ymid=855 卡点）============

def test_row_in_view_excludes_rows_outside_timeline():
    tr = (0, 80, 500, 300)
    assert ui_track_ops._row_in_view(150, tr) is True
    assert ui_track_ops._row_in_view(70, tr) is False
    assert ui_track_ops._row_in_view(310, tr) is False
    # 拿不到 timeline rect 时不误判（交给后续真实扫描）
    assert ui_track_ops._row_in_view(855, None) is True


def test_scroll_all_modes_fail_is_reported(monkeypatch):
    win = object()

    def boom(*args, **kwargs):
        raise RuntimeError('模态不可用')

    monkeypatch.setattr(ui_track_ops, '_SCROLL_ORDER_START', 0)
    monkeypatch.setattr(ui_track_ops, '_light_scan',
                        lambda _w: ([{'ymid': 100}], (0, 0, 500, 300), object(), 0, 0))
    monkeypatch.setattr(ui_track_ops, '_scroll_once', boom)
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)

    r = ui_track_ops.scroll_timeline_vertical(win)

    assert r['ok'] is False
    assert r['reason'] == 'all_modes_failed'
    assert [t['mode'] for t in r['tried']] == ['wheel', 'scrollbar']
    assert all(t['ok'] is False for t in r['tried'])

    # 模态无固定优先级：全失败后起手索引后移，下一轮换 scrollbar 先试
    r2 = ui_track_ops.scroll_timeline_vertical(win)
    assert [t['mode'] for t in r2['tried']] == ['scrollbar', 'wheel']


def test_scroll_waits_and_retries_cursor_move(monkeypatch):
    moves, sleeps, wheels = [], [], []
    checks = iter([False, False, True])
    monkeypatch.setattr(ui_track_ops, '_scroll_anchor', lambda _tr: (100, 120))
    monkeypatch.setattr(ui_track_ops, '_timeline_top_bands', lambda *_a: {'ok': False})
    monkeypatch.setattr(ui_track_ops, '_scroll_delivery_problem', lambda *_a: '')
    monkeypatch.setattr(ui_track_ops, '_cursor_at', lambda *_a: next(checks))
    monkeypatch.setattr(ui_track_ops, '_cursor_pos', lambda: (90, 95))
    monkeypatch.setattr(ui_track_ops.pyautogui, 'moveTo',
                        lambda x, y: moves.append((x, y)))
    monkeypatch.setattr(ui_track_ops.pyautogui, 'scroll',
                        lambda *a, **k: wheels.append((a, k)))
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda s: sleeps.append(s))
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)

    result = ui_track_ops._scroll_once(object(), 'down', 'wheel', (0, 0, 500, 300))

    assert result['sent'] is True
    assert moves == [(100, 120)] * 3
    assert sleeps == [0.15] * 3
    assert len(wheels) == 1


def test_scroll_cursor_failure_reports_target_and_actual(monkeypatch):
    moves, wheels = [], []
    monkeypatch.setattr(ui_track_ops, '_scroll_anchor', lambda _tr: (100, 120))
    monkeypatch.setattr(ui_track_ops, '_timeline_top_bands', lambda *_a: {'ok': False})
    monkeypatch.setattr(ui_track_ops, '_scroll_delivery_problem', lambda *_a: '')
    monkeypatch.setattr(ui_track_ops, '_cursor_at', lambda *_a: False)
    monkeypatch.setattr(ui_track_ops, '_cursor_pos', lambda: (90, 95))
    monkeypatch.setattr(ui_track_ops.pyautogui, 'moveTo',
                        lambda x, y: moves.append((x, y)))
    monkeypatch.setattr(ui_track_ops.pyautogui, 'scroll',
                        lambda *a, **k: wheels.append((a, k)))
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)

    result = ui_track_ops._scroll_once(object(), 'down', 'wheel', (0, 0, 500, 300))

    assert result['sent'] is False
    assert result['actual'] == (90, 95)
    assert 'target=(100,120)' in result['reason']
    assert 'actual=(90, 95)' in result['reason']
    assert len(moves) == 3
    assert wheels == []


def test_restore_marks_scroll_unavailable_instead_of_still_locked(monkeypatch):
    win = object()
    row = {'type': 'video', 'ymid': 100, 'hidden': False}
    img = object()

    monkeypatch.setattr(ui_track_ops, 'get_window_rect', lambda _w: (0, 0, 200, 300))
    monkeypatch.setattr(ui_track_ops, '_ensure_geom', lambda *a: None)
    monkeypatch.setattr(ui_track_ops, '_hdr_x', lambda v: v)
    monkeypatch.setattr(ui_track_ops, 'is_row_locked', lambda *a: False)
    monkeypatch.setattr(ui_track_ops, 'scan_tracks', lambda _w: ([row], img, 0, 0, 200, 300))
    monkeypatch.setattr(ui_track_ops, '_light_scan',
                        lambda _w: ([dict(row)], (0, 0, 200, 300), img, 0, 0))
    # 覆盖预扫走条带轻扫（只数看得见几行）：给 1 行 < expected 2，证明"覆盖不足"
    monkeypatch.setattr(ui_track_ops, '_strip_scan',
                        lambda _w, _hint=None, _tr=None:
                        ([dict(row)], (0, 0, 200, 300), img, 0, 0))
    monkeypatch.setattr(ui_track_ops, 'scroll_timeline_vertical',
                        lambda *a, **k: {'ok': False, 'mode': None,
                                         'tried': [], 'reason': 'all_modes_failed'})
    monkeypatch.setattr(ui_track_ops.pyautogui, 'click', lambda *a: None)
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)
    monkeypatch.setattr(ui_calibration, 'get_param',
                        lambda _s, key, default=None: 50 if key == 'lock_x' else default)

    r = ui_track_ops.restore_all_tracks(win, max_rounds=1, expected_tracks=2)

    assert r['ok'] is False
    assert r['reason'] == 'scroll_unavailable'
    assert r['scroll_unavailable'] is True
    assert r['still_locked'] == []          # 不能报成"仍锁定"
    assert r['prescan']['attempts'] == 3     # 持续失败才收口，不因单轮抖动终止


def test_restore_retries_whole_prescan_before_clicking(monkeypatch):
    win = object()
    row = {'type': 'video', 'ymid': 100, 'hidden': False}
    img = np.zeros((300, 200, 3), dtype=np.uint8)
    prescans = []

    def fake_prescan(_win, expected):
        prescans.append(expected)
        if len(prescans) == 1:
            return {'ok': False, 'count': 0, 'steps': 1, 'ambiguous': False,
                    'reason': 'scroll_not_delivered', 'scroll_dead': False}
        return {'ok': True, 'count': 1, 'steps': 0, 'ambiguous': False,
                'reason': 'ok', 'scroll_dead': False}

    monkeypatch.setattr(ui_track_ops, '_prescan_track_coverage', fake_prescan)
    monkeypatch.setattr(ui_track_ops, 'get_window_rect', lambda _w: (0, 0, 200, 300))
    monkeypatch.setattr(ui_track_ops, '_ensure_geom', lambda *a: None)
    monkeypatch.setattr(ui_track_ops, '_hdr_x', lambda v: v)
    monkeypatch.setattr(ui_track_ops, '_draft_track_ledger', lambda: [])
    monkeypatch.setattr(ui_track_ops, 'scan_tracks',
                        lambda _w: ([dict(row)], img, 0, 0, 200, 300))
    monkeypatch.setattr(ui_track_ops, '_light_scan',
                        lambda _w: ([dict(row)], (0, 0, 200, 300), img, 0, 0))
    monkeypatch.setattr(ui_track_ops, 'is_row_locked', lambda *a: False)
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)
    monkeypatch.setattr(ui_calibration, 'get_param',
                        lambda _s, key, default=None: 50 if key == 'lock_x' else default)

    result = ui_track_ops.restore_all_tracks(win, max_rounds=1, expected_tracks=1)

    assert prescans == [1, 1]
    assert result['prescan']['attempts'] == 2
    assert result['ok'] is True


def _patch_restore_scan(monkeypatch):
    """restore_all_tracks 的通用扫描 mock（不依赖真实 UI/几何）。"""
    row = {'type': 'video', 'ymid': 100, 'hidden': False}
    img = np.zeros((300, 200, 3), dtype=np.uint8)
    monkeypatch.setattr(ui_track_ops, 'get_window_rect', lambda _w: (0, 0, 200, 300))
    monkeypatch.setattr(ui_track_ops, '_ensure_geom', lambda *a: None)
    monkeypatch.setattr(ui_track_ops, '_hdr_x', lambda v: v)
    monkeypatch.setattr(ui_track_ops, '_draft_track_ledger', lambda: [])
    monkeypatch.setattr(ui_track_ops, 'scan_tracks',
                        lambda _w: ([dict(row)], img, 0, 0, 200, 300))
    monkeypatch.setattr(ui_track_ops, '_light_scan',
                        lambda _w: ([dict(row)], (0, 0, 200, 300), img, 0, 0))
    monkeypatch.setattr(ui_track_ops, 'is_row_locked', lambda *a: False)
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)
    monkeypatch.setattr(ui_calibration, 'get_param',
                        lambda _s, key, default=None: 50 if key == 'lock_x' else default)


def test_restore_refocuses_when_scroll_not_delivered(monkeypatch):
    """预扫因光标落不到锚点失败 → 重试前必须主动把剪映拉回前台。"""
    win = object()
    refocus = []
    seq = iter([
        {'ok': False, 'count': 0, 'steps': 1, 'ambiguous': False,
         'reason': 'scroll_not_delivered', 'scroll_dead': False},
        {'ok': True, 'count': 1, 'steps': 0, 'ambiguous': False,
         'reason': 'ok', 'scroll_dead': False},
    ])
    monkeypatch.setattr(ui_track_ops, '_prescan_track_coverage',
                        lambda _win, expected: next(seq))
    monkeypatch.setattr(ui_track_ops, '_refocus_jianying',
                        lambda _win: refocus.append(_win) or True)
    _patch_restore_scan(monkeypatch)

    result = ui_track_ops.restore_all_tracks(win, max_rounds=1, expected_tracks=1)

    assert result['ok'] is True
    assert refocus == [win]        # scroll_not_delivered 那一轮触发了一次重聚焦


def test_restore_does_not_refocus_for_coverage_shortfall(monkeypatch):
    """覆盖不足/滚不动等非光标失败 → 不触发重聚焦（避免无谓的窗口抖动）。"""
    win = object()
    refocus = []
    seq = iter([
        {'ok': False, 'count': 1, 'steps': 1, 'ambiguous': False,
         'reason': 'coverage_insufficient', 'scroll_dead': False},
        {'ok': False, 'count': 1, 'steps': 2, 'ambiguous': False,
         'reason': 'coverage_insufficient', 'scroll_dead': False},
        {'ok': False, 'count': 1, 'steps': 3, 'ambiguous': False,
         'reason': 'coverage_insufficient', 'scroll_dead': False},
    ])
    monkeypatch.setattr(ui_track_ops, '_prescan_track_coverage',
                        lambda _win, expected: next(seq))
    monkeypatch.setattr(ui_track_ops, '_refocus_jianying',
                        lambda _win: refocus.append(_win) or True)
    _patch_restore_scan(monkeypatch)

    result = ui_track_ops.restore_all_tracks(win, max_rounds=1, expected_tracks=7)

    assert result['ok'] is False
    assert refocus == []          # 覆盖不足从不触发重聚焦


def test_restore_reflows_stale_hint_before_unlock(monkeypatch):
    win = object()
    stale = {'type': 'video', 'ymid': 855, 'hidden': False}   # 插入新轨前的旧坐标
    fresh = {'type': 'unknown', 'y_top': 590, 'y_bot': 616, 'ymid': 603, 'hidden': False}
    # 真实数组：锁列取证（_strip_mean/_strip_blue_count）要读 img.shape 与像素切片
    img = np.zeros((900, 200, 3), dtype=np.uint8)
    clicks = []

    monkeypatch.setattr(ui_track_ops, 'get_window_rect', lambda _w: (0, 0, 200, 900))
    monkeypatch.setattr(ui_track_ops, '_ensure_geom', lambda *a: None)
    monkeypatch.setattr(ui_track_ops, '_hdr_x', lambda v: v)
    monkeypatch.setattr(ui_track_ops, '_light_scan',
                        lambda _w: ([dict(fresh)], (0, 0, 200, 900), img, 0, 0))
    # 行位置重排与"点击前重扫"都走条带轻扫（_strip_scan）：必须给出重排后的新 y，
    # 否则重排拿不到行、旧 ymid=855 会被当成有效坐标。
    monkeypatch.setattr(ui_track_ops, '_strip_scan',
                        lambda _w, _hint=None, _tr=None:
                        ([dict(fresh)], (0, 0, 200, 900), img, 0, 0))
    # 点击后复检的像素取自 is_row_locked 打桩，不读真实屏幕
    monkeypatch.setattr(ui_track_ops, '_icon_strip_img',
                        lambda *_a: img)
    monkeypatch.setattr(ui_track_ops, 'scan_tracks',
                        lambda _w: ([dict(fresh)], img, 0, 0, 200, 900))
    monkeypatch.setattr(ui_track_ops, '_draft_track_count', lambda: 0)
    monkeypatch.setattr(ui_track_ops, 'is_row_locked',
                        lambda _img, _wt, ymid: int(ymid) == 603 and not clicks)
    monkeypatch.setattr(ui_track_ops.pyautogui, 'click',
                        lambda x, y: clicks.append((x, y)))
    monkeypatch.setattr(ui_track_ops.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *a: None)
    monkeypatch.setattr(ui_calibration, 'get_param',
                        lambda _s, key, default=None: 50 if key == 'lock_x' else default)

    r = ui_track_ops.restore_all_tracks(win, max_rounds=1,
                                        scan_hint=([stale], img, 0, 0, 200, 900))

    assert clicks == [(50, 603)]        # 点在重排后的新 y，而不是失效的 855
    assert r['drift_rounds'] >= 1
    assert r['ok'] is True


def test_extract_audio_reports_scroll_unavailable_distinctly(monkeypatch, tmp_path):
    win = object()
    main = {'type': 'video', 'ymid': 100, 'hidden': False}
    audio = {'type': 'audio', 'ymid': 150, 'hidden': False}
    scans = iter([
        ([main], None, 0, 0, 200, 75, win),
        ([main, audio], object(), 0, 0, 200, 75, win),
    ])

    monkeypatch.setattr(ui_extract_audio, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, '_ensure_edit_page', lambda _win: (win, True))
    monkeypatch.setattr(ui_extract_audio, 'ensure_maximized', lambda value: value)
    # [1/6] 回顶后能看到顶部两条字幕轨（新版少于此数会直接拒绝继续）
    monkeypatch.setattr(ui_extract_audio, '_top_text_cluster',
                        lambda _win: ([{'type': 'text', 'ymid': 80},
                                       {'type': 'text', 'ymid': 40}], 75, win))
    monkeypatch.setattr(ui_extract_audio, 'lock_track', lambda *args, **kwargs: None)
    monkeypatch.setattr(ui_extract_audio, '_safe_scan', lambda _win: next(scans))
    monkeypatch.setattr(ui_extract_audio, 'find_main_track', lambda *args: (main, True))
    monkeypatch.setattr(ui_extract_audio, 'select_main_track', lambda **kwargs: True)
    # 分离前复检依赖真实 UI 扫描，不在流程用例覆盖范围内，直接放行
    monkeypatch.setattr(ui_extract_audio, '_pre_separation_recheck', lambda _win, _subs: '')
    monkeypatch.setattr(ui_extract_audio.pyautogui, 'hotkey', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio.time, 'sleep', lambda _seconds: None)
    # 本用例只验证 restore 的 scroll_unavailable 与回顶失败区分开，回顶本身放行
    monkeypatch.setattr(ui_extract_audio, '_scroll_to_top', lambda *args, **kwargs: (True, ''))
    _patch_extract_draft(monkeypatch)
    monkeypatch.setattr(ui_extract_audio, 'restore_all_tracks',
                        lambda *args, **kwargs: {'ok': False, 'reason': 'scroll_unavailable',
                                                 'still_locked': [], 'still_hidden': []})
    monkeypatch.setattr(ui_extract_audio, '_set_row_hidden', lambda *args: None)

    result = ui_extract_audio.run_extract_audio(workdir=str(tmp_path))

    assert result['ok'] is False
    assert '可视区外' in result['error']          # 与"仍锁定或隐藏"区分
    assert result['restore']['reason'] == 'scroll_unavailable'


# ============ 分离音频：draft 前后对账硬校验 ============
def test_check_separation_rejects_main_track_converted_to_audio():
    """上一轮事故复现：主轨 5 段被转成音频（segments=0、videos 7→2）必须判失败。"""
    before = _draft_sig_before()
    after = _draft_sig_before()
    after.update({
        'n_tracks': 8, 'main_segments': 0,
        'track_index': {'main1': {'type': 'video', 'n_segments': 0}},
        'n_videos': 2,
        'audio_tracks': [{'id': 'aud1',
                          'segments': [{'material_id': f'am{i}'} for i in range(5)]}],
        'audios_by_id': {f'am{i}': {'id': f'am{i}'} for i in range(5)},
    })

    ok, detail = ui_extract_audio._check_separation(before, after)

    assert ok is False
    assert '主轨 segments 减少' in detail


def test_check_separation_rejects_video_material_loss():
    before = _draft_sig_before()
    after = _draft_sig_after_ok()
    after['n_videos'] = 6

    ok, detail = ui_extract_audio._check_separation(before, after)

    assert ok is False
    assert 'materials.videos 减少' in detail


def test_check_separation_requires_new_audio_from_video_original_sound():
    before = _draft_sig_before()
    after = _draft_sig_after_ok()
    after['audios_by_id'] = {'am1': {'id': 'am1'}}       # 没有任何原声标记

    ok, detail = ui_extract_audio._check_separation(before, after)

    assert ok is False
    assert 'video_original_sound' in detail

    after['audios_by_id'] = {'am1': {'id': 'am1', 'type': 'extract'}}
    ok, detail = ui_extract_audio._check_separation(before, after)
    assert ok is True


def test_extract_audio_fails_when_separation_check_rejects(monkeypatch, tmp_path):
    """分离被判失败时必须立刻返回失败，不能继续 restore / 落盘（避免二次破坏）。"""
    win = object()
    main = {'type': 'video', 'ymid': 100, 'hidden': False}
    scans = iter([([main], None, 0, 0, 200, 75, win)])
    forbidden = []
    damaged = _draft_sig_before()
    damaged.update({'n_tracks': 8, 'main_segments': 0, 'n_videos': 2})

    monkeypatch.setattr(ui_extract_audio, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, '_ensure_edit_page', lambda _win: (win, True))
    monkeypatch.setattr(ui_extract_audio, 'ensure_maximized', lambda value: value)
    # [1/6] 回顶后能看到顶部两条字幕轨（新版少于此数会直接拒绝继续）
    monkeypatch.setattr(ui_extract_audio, '_top_text_cluster',
                        lambda _win: ([{'type': 'text', 'ymid': 80},
                                       {'type': 'text', 'ymid': 40}], 75, win))
    monkeypatch.setattr(ui_extract_audio, 'lock_track', lambda *args, **kwargs: None)
    monkeypatch.setattr(ui_extract_audio, '_safe_scan', lambda _win: next(scans))
    monkeypatch.setattr(ui_extract_audio, 'find_main_track', lambda *args: (main, True))
    monkeypatch.setattr(ui_extract_audio, 'select_main_track', lambda **kwargs: True)
    # 分离前复检依赖真实 UI 扫描，不在流程用例覆盖范围内，直接放行
    monkeypatch.setattr(ui_extract_audio, '_pre_separation_recheck', lambda _win, _subs: '')
    monkeypatch.setattr(ui_extract_audio.pyautogui, 'hotkey', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio.time, 'sleep', lambda _seconds: None)
    # 回顶依赖真实窗口几何，流程用例里直接放行
    monkeypatch.setattr(ui_extract_audio, '_scroll_to_top', lambda *args, **kwargs: (True, ''))
    _patch_extract_draft(monkeypatch, after_sig=damaged)
    monkeypatch.setattr(ui_core, 'save_screenshot', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, 'restore_all_tracks',
                        lambda *args, **kwargs: forbidden.append('restore'))
    monkeypatch.setattr(ui_extract_audio, '_set_row_hidden', lambda *args: None)
    monkeypatch.setattr(ui_extract_audio, '_write_final_layout',
                        lambda *args: forbidden.append('layout'))

    result = ui_extract_audio.run_extract_audio(workdir=str(tmp_path))

    assert result['ok'] is False
    assert '分离音频失败' in result['error']
    assert forbidden == []


# ============ 主轨识别：不允许用预设轨顶替 ============
def _patch_main_track_probe(monkeypatch):
    monkeypatch.setattr(ui_track_ops, 'get_window_rect', lambda _w: (0, 0, 300, 200))
    monkeypatch.setattr(ui_track_ops, '_ensure_geom', lambda *args: (0, 1.0))
    monkeypatch.setattr(ui_track_ops, '_hdr_x', lambda off: int(off))
    monkeypatch.setattr(ui_track_ops, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_track_ops, 'get_param',
                        lambda _section, _name, default=None: default)


def test_find_main_track_rejects_row_without_cover_button(monkeypatch):
    """M2 封面按钮校验不过 → 返回 None（不再按 M1 采用下方预设轨）。"""
    _patch_main_track_probe(monkeypatch)
    rows = [{'type': 'video', 'ymid': 100}]

    main, ok = ui_track_ops.find_main_track(object(), rows, np.zeros((200, 300, 3), np.uint8))

    assert main is None
    assert ok is False


def test_find_main_track_accepts_cell_with_cover_button(monkeypatch):
    _patch_main_track_probe(monkeypatch)
    rows = [{'type': 'video', 'ymid': 100}]
    img = np.zeros((200, 300, 3), np.uint8)
    img[75:95, 120:160] = 255          # 封面按钮列有亮度对比

    main, ok = ui_track_ops.find_main_track(object(), rows, img)

    assert ok is True
    assert main['ymid'] == 100


@pytest.mark.parametrize('expected_overrides,actual_overrides', [
    ({}, {
        'type': 'audio', 'uia_type': None, 'color_type': 'audio',
        'type_source': 'color', 'confidence': 'color-only', 'segments_uia': 0,
    }),
    ({}, {
        'type': 'text', 'uia_type': 'text', 'color_type': 'video',
        'channel_conflict': True,
    }),
    ({'type': 'text', 'hidden': True}, {
        'type': 'unknown', 'hidden': True, 'uia_type': None, 'color_type': None,
        'type_source': 'none', 'confidence': 'unverifiable_hidden', 'segments_uia': 0,
    }),
])
def test_verify_low_confidence_type_evidence_stays_warn(
        monkeypatch, tmp_path, expected_overrides, actual_overrides):
    result, report = _verify_with_row(
        monkeypatch, tmp_path, expected_overrides, actual_overrides)

    assert result['ok'] is True
    assert result['state'] == 'WARN'
    assert report['recon'][0]['verdict'] == 'warn'


def test_recognize_timeout_rejects_only_one_added_chinese_track(monkeypatch, tmp_path):
    clock = _FakeClock()
    win = object()
    existing = {'type': 'text', 'ymid': 100}
    added = {'type': 'text', 'ymid': 140}
    scans = iter([([existing],), ([existing],), ([existing, added],)])
    # 轮询只走 _draft_counts（一次解析出 texts/英文两个数），_draft_texts_count /
    # _draft_english_text_count 都委托它 → 打桩必须打在 _draft_counts 上，
    # 否则会去读真实的 draft_content.json（机器上有活动草稿时结果不可控）。
    # 前两次是识别前的基线取样（texts 10 / 英文 0），轮询里只多一条中文轨（11/1）。
    draft_counts = [(10, 0), (10, 0), (11, 1)]
    record_calls = []

    monkeypatch.setattr(ui_recognize_translate, 'time', clock)
    monkeypatch.setattr(ui_recognize_translate, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_recognize_translate, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_recognize_translate, 'connect_jianying',
                        lambda *args, **kwargs: (win, 'edit'))
    monkeypatch.setattr(ui_recognize_translate, 'ensure_maximized', lambda value: value)
    monkeypatch.setattr(ui_recognize_translate, 'scan_tracks', lambda _win: next(scans))
    monkeypatch.setattr(ui_recognize_translate, '_draft_counts',
                        lambda: draft_counts.pop(0) if len(draft_counts) > 1
                        else draft_counts[0])
    monkeypatch.setattr(ui_recognize_translate, '_cal', lambda _key, default: default)
    monkeypatch.setattr(ui_recognize_translate, '_record_subtitle_tracks',
                        lambda *args: record_calls.append(args))
    # 清选择是真实 UI 动作（要时间线 rect + 背景像素 + 面板复核），不在本条判据范围内：
    # 这里只钉住"只多出一条中文轨不算识别成功"。
    monkeypatch.setattr(ui_recognize_translate, 'deselect_all',
                        lambda _win: {'ok': True})
    monkeypatch.setattr(ui_recognize_translate, 'op_timeline', lambda *args: False)

    result = ui_recognize_translate.run_recognize_translate(
        workdir=str(tmp_path), timeout_sec=1, wait_only=True)

    assert result['ok'] is False
    assert result['text_tracks_delta'] == 1
    assert result['english_texts_added'] == 1
    assert record_calls == []


# ── 识别/翻译成轨结构闸门（异常样例：25 条译文压在同一点 → 32 轨/629 条 text）──

def _text_mat(mid, text):
    return {'id': mid, 'content': json.dumps({'text': text}, ensure_ascii=False)}


def _seg(sid, mid, start, dur):
    return {'id': sid, 'material_id': mid,
            'target_timerange': {'start': start, 'duration': dur}}


def _recognized_draft(strays=25):
    """cn/en 各 300 段正常成两轨；strays 条 33ms 译文全落在 647.733s、各自单独成轨。"""
    import verify_draft

    tracks, texts, cn_segs, en_segs = [], [], [], []
    for i in range(300):
        st = i * 1_000_000
        cn_segs.append(_seg(f'cn{i}', f'cnm{i}', st, 900_000))
        en_segs.append(_seg(f'en{i}', f'enm{i}', st, 900_000))
        texts += [_text_mat(f'cnm{i}', f'中文字幕{i}'), _text_mat(f'enm{i}', f'subtitle {i}')]
    tracks.append({'type': 'text', 'attribute': 2, 'segments': cn_segs})
    tracks.append({'type': 'text', 'attribute': 0, 'segments': en_segs})
    for i in range(strays):
        tracks.append({'type': 'text', 'attribute': 0,
                       'segments': [_seg(f'st{i}', f'stm{i}', 647_733_000, 33_000)]})
        texts.append(_text_mat(f'stm{i}', f'stray {i}'))
    tracks.append({'type': 'video', 'segments': [_seg('v0', 'vm0', 0, 682_100_000)]})
    return verify_draft, {'tracks': tracks, 'materials': {'texts': texts, 'videos': []}}


def _dur_track(attr, prefix, durs):
    """按给定时长序列造一条 text 轨（起点间隔 1s，保证不触发同起点堆叠）。"""
    return {'type': 'text', 'attribute': attr, 'segments': [
        _seg(f'{prefix}{i}', f'{prefix}m{i}', i * 1_000_000, d)
        for i, d in enumerate(durs)]}


def _two_track_draft(cn_durs, en_durs):
    texts = []
    for prefix, durs in (('cn', cn_durs), ('en', en_durs)):
        texts += [_text_mat(f'{prefix}m{i}', f'{prefix} {i}') for i in range(len(durs))]
    return {'tracks': [_dur_track(2, 'cn', cn_durs), _dur_track(0, 'en', en_durs)],
            'materials': {'texts': texts, 'videos': []}}


def test_text_pack_issues_passes_normal_two_track_draft():
    vd, draft = _recognized_draft(strays=0)

    pack = vd.text_pack_issues(draft)

    assert pack['zero_dur'] == []
    assert pack['zero_dur_warn'] == []
    assert pack['stacked'] == []
    assert vd.pack_brief(pack) == ''
    assert vd.pack_warn_brief(pack) == ''


def test_text_pack_issues_allows_english_split_and_flag_text_tracks():
    """生产草稿的真实形态：英文轨因长句拆分多于中文轨、另有 1~16 段的预设文字轨。"""
    import verify_draft

    tracks, texts, cn_segs, en_segs = [], [], [], []
    for i in range(100):
        st = i * 2_000_000
        cn_segs.append(_seg(f'cn{i}', f'cnm{i}', st, 1_800_000))
        texts.append(_text_mat(f'cnm{i}', f'中文字幕{i}'))
    for i in range(135):                       # 英文拆分后段数合法地多于中文
        st = i * 1_500_000
        en_segs.append(_seg(f'en{i}', f'enm{i}', st, 1_300_000))
        texts.append(_text_mat(f'enm{i}', f'subtitle {i}'))
    tracks.append({'type': 'text', 'attribute': 2, 'segments': cn_segs})
    tracks.append({'type': 'text', 'attribute': 0, 'segments': en_segs})
    for k, (start, n) in enumerate(((0, 1), (30_000_000, 5))):
        tracks.append({'type': 'text', 'attribute': 0, 'segments': [
            _seg(f'p{k}_{j}', f'pm{k}_{j}', start + j * 3_000_000, 2_000_000)
            for j in range(n)]})
        texts += [_text_mat(f'pm{k}_{j}', f'预设文字{k}{j}') for j in range(n)]
    tracks.append({'type': 'video', 'segments': [_seg('v0', 'vm0', 0, 200_000_000)]})

    pack = verify_draft.text_pack_issues(
        {'tracks': tracks, 'materials': {'texts': texts, 'videos': []}})

    assert pack['text_tracks'] == 4
    assert pack['zero_dur'] == [] and pack['stacked'] == []
    assert verify_draft.pack_brief(pack) == ''


def test_text_pack_issues_catches_piled_stray_tracks():
    vd, draft = _recognized_draft(strays=25)

    pack = vd.text_pack_issues(draft)

    assert len(pack['zero_dur']) == 25
    assert pack['zero_dur'][0]['dur_ms'] == 33
    assert len(pack['stacked']) == 1
    assert pack['stacked'][0]['count'] == 25
    assert pack['stacked'][0]['tracks'] == 25
    brief = vd.pack_brief(pack)
    assert '堆叠1处/25段' in brief and '零时长超标25轨/25段' in brief


def test_text_pack_issues_single_zero_dur_is_warn_not_fail():
    """单条一帧（33ms）不再一条就阻断 → warn，且告警明细必须可打印（不静默）。"""
    vd, _ = _recognized_draft(strays=0)
    durs = [900_000] * 300
    durs[7] = 33_000

    pack = vd.text_pack_issues(_two_track_draft(durs, [900_000] * 300))

    assert pack['zero_dur'] == []
    assert len(pack['zero_dur_warn']) == 1
    w = pack['zero_dur_warn'][0]
    assert w['kind'] == '中文' and w['count'] == 1 and w['total'] == 300
    assert w['first_dur_ms'] == 33 and w['first_start'] == 7_000_000
    assert vd.pack_brief(pack) == ''
    warn = vd.pack_warn_brief(pack)
    assert '中文轨#0 零时长1/300段' in warn and '0.33%' in warn


def test_text_pack_issues_two_zero_dur_is_still_warn():
    vd, _ = _recognized_draft(strays=0)
    durs = [900_000] * 300
    durs[3] = durs[9] = 33_000

    pack = vd.text_pack_issues(_two_track_draft(durs, [900_000] * 300))

    assert pack['zero_dur'] == []
    assert len(pack['zero_dur_warn']) == 1
    assert pack['zero_dur_warn'][0]['count'] == 2
    assert vd.pack_brief(pack) == ''


def test_text_pack_issues_three_zero_dur_blocks_by_count():
    vd, _ = _recognized_draft(strays=0)
    durs = [900_000] * 300
    durs[3] = durs[9] = durs[20] = 33_000

    pack = vd.text_pack_issues(_two_track_draft(durs, [900_000] * 300))

    assert len(pack['zero_dur']) == 3
    assert pack['zero_dur_warn'] == []
    st = pack['zero_dur_stats'][0]
    assert st['blocking'] is True and st['reason'] == '段数≥3'
    brief = vd.pack_brief(pack)
    assert '零时长超标1轨/3段' in brief and '中文轨#0 3/300=1.00%' in brief


def test_text_pack_issues_blocks_when_zero_dur_ratio_over_one_percent():
    """段数不到 3，但占该轨总段数 >1% → 阻断（短轨里 1 条就超标）。"""
    vd, _ = _recognized_draft(strays=0)
    en_durs = [900_000] * 50
    en_durs[4] = 33_000

    pack = vd.text_pack_issues(_two_track_draft([900_000] * 300, en_durs))

    st = pack['zero_dur_stats'][0]
    assert st['kind'] == '英文' and st['count'] == 1 and st['total'] == 50
    assert st['blocking'] is True and st['reason'] == '占比>1%'
    assert len(pack['zero_dur']) == 1
    assert '英文轨#1 1/50=2.00%' in vd.pack_brief(pack)


def test_text_pack_issues_zero_dur_counted_per_track_not_merged():
    """中/英各算各的：CN 2/1000=0.2% 只告警，EN 2/100=2% 阻断，不因合并成 4/1100 互相稀释。"""
    vd, _ = _recognized_draft(strays=0)
    cn_durs = [900_000] * 1000
    cn_durs[10] = cn_durs[500] = 33_000
    en_durs = [900_000] * 100
    en_durs[2] = en_durs[60] = 33_000

    pack = vd.text_pack_issues(_two_track_draft(cn_durs, en_durs))

    by_kind = {s['kind']: s for s in pack['zero_dur_stats']}
    assert by_kind['中文']['blocking'] is False
    assert by_kind['英文']['blocking'] is True
    assert len(pack['zero_dur']) == 2
    assert {x['kind'] for x in pack['zero_dur']} == {'英文'}
    assert len(pack['zero_dur_warn']) == 1 and pack['zero_dur_warn'][0]['kind'] == '中文'
    brief = vd.pack_brief(pack)
    assert '零时长超标1轨/2段' in brief and '英文轨#1 2/100=2.00%' in brief
    assert '中文轨#0 零时长2/1000段' in vd.pack_warn_brief(pack)


def test_text_pack_issues_ignores_short_pair_at_same_start():
    """同一时刻 2 条（中英对照）是正常形态，不能误判为压堆。"""
    vd, draft = _recognized_draft(strays=0)
    # 把第二段英文挪到与第一段中文同起点
    en0 = draft['tracks'][1]['segments'][0]
    en0['target_timerange']['start'] = draft['tracks'][0]['segments'][1]['target_timerange']['start']

    pack = vd.text_pack_issues(draft)

    assert pack['stacked'] == []


def _recognize_success_env(monkeypatch):
    """把一轮「条数增量达标」的识别流程搭起来（文本轨 +1、texts 10→12、英文 300）。"""
    clock = _FakeClock()
    win = object()
    existing = {'type': 'text', 'ymid': 100}
    scans = iter([([existing],), ([existing],)])
    text_counts = iter([10, 12])
    english_counts = iter([0, 300])
    monkeypatch.setattr(ui_recognize_translate, 'time', clock)
    monkeypatch.setattr(ui_recognize_translate, 'op_stage', lambda *args: None)
    monkeypatch.setattr(ui_recognize_translate, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_recognize_translate, 'connect_jianying',
                        lambda *args, **kwargs: (win, 'edit'))
    monkeypatch.setattr(ui_recognize_translate, 'ensure_maximized', lambda value: value)
    monkeypatch.setattr(ui_recognize_translate, 'scan_tracks', lambda _win: next(scans))
    monkeypatch.setattr(ui_recognize_translate, '_draft_texts_count',
                        lambda: next(text_counts))
    monkeypatch.setattr(ui_recognize_translate, '_draft_english_text_count',
                        lambda: next(english_counts))
    monkeypatch.setattr(ui_recognize_translate, '_cal', lambda _key, default: default)
    monkeypatch.setattr(ui_recognize_translate, '_record_subtitle_tracks',
                        lambda *args: None)
    monkeypatch.setattr(ui_recognize_translate, 'op_timeline', lambda *args: False)
    deselected = []
    monkeypatch.setattr(ui_recognize_translate, 'deselect_all',
                        lambda _win: deselected.append(True) or {'ok': True})
    return deselected


def test_recognize_rejects_piled_translation_even_if_counts_pass(monkeypatch, tmp_path):
    deselected = _recognize_success_env(monkeypatch)
    vd, draft = _recognized_draft(strays=25)
    pack = vd.text_pack_issues(draft)
    monkeypatch.setattr(ui_recognize_translate, '_draft_text_pack', lambda: pack)

    result = ui_recognize_translate.run_recognize_translate(
        workdir=str(tmp_path), timeout_sec=1, wait_only=True)

    assert result['ok'] is False
    assert '字幕成轨结构异常' in result['error']
    assert '同起点堆叠1处/25段' in result['error']
    assert '零时长超标25轨/25段' in result['error']
    assert result['text_pack'] is pack
    assert deselected == [True]     # 判失败也要清掉全选


def test_recognize_accepts_normal_draft_after_pack_gate(monkeypatch, tmp_path):
    deselected = _recognize_success_env(monkeypatch)
    vd, draft = _recognized_draft(strays=0)
    monkeypatch.setattr(ui_recognize_translate, '_draft_text_pack',
                        lambda: vd.text_pack_issues(draft))

    result = ui_recognize_translate.run_recognize_translate(
        workdir=str(tmp_path), timeout_sec=1, wait_only=True)

    assert result['ok'] is True
    assert result['error'] is None
    assert deselected == [True]
