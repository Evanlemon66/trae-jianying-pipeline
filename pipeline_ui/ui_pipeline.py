# -*- coding: utf-8 -*-
"""
ui_pipeline.py - 纯 UI 自动化版 pipeline 主入口
=================================================
CLI 调用：
  py -3.12 pipeline_ui/ui_pipeline.py --workdir workdir
  py -3.12 pipeline_ui/ui_pipeline.py --workdir workdir --only vocal_separate
  py -3.12 pipeline_ui/ui_pipeline.py --workdir workdir --from-step vocal_separate
  py -3.12 pipeline_ui/ui_pipeline.py --resume workdir/_state.json   # 断点续跑

完整流程（⚠️ 跑本 pipeline 前必须先跑准入 admission_test.py 全流程走通）：
  [P] 校准初检           step_precheck —— ui_calibration.json 完整性 + 环境指纹，
                          不合格直接阻断（提示重跑准入）
  [0] 初始化草稿          init_draft（重建后预设轨全部恢复可见）
  [1] 预设合并 (不涉及 UI, 原 JSON pipeline) — 占位
  [2] 时间线裁剪 (不涉及 UI) — 占位
  [3] 人声分离            ui_vocal_separate.run_vocal_separate()
                          开头 hide_preset_tracks 锁定+隐藏预设轨；
                          成功后【保持预设隐藏不恢复】（恢复会污染后续步骤）
  [4] 识别+翻译字幕       ui_recognize_translate.run_recognize_translate()
                          前置防御：无字幕轨时确保预设已 锁定+隐藏
  [5] 分离音频+收尾+终检  ui_extract_audio.run_extract_audio()
                          锁定+隐藏字幕轨（2 条 / 碎轨 4 条） → Ctrl+Shift+S → 验证新音频轨
                          → restore_all_tracks 解除全部锁定/隐藏（唯一恢复点）
                          → 只隐藏中文字幕轨 → 最终布局落盘 → ui_verify.run_verify()
  [6] 导出 MP4           robust_auto_export.py
  耗时统计 → workdir/_timings.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import traceback

# 确保能 import pipeline 下的所有模块（pipeline.py 需把它所在目录加进来）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'pipeline')))

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, 'lib'))
sys.path.insert(0, os.path.join(
    _ROOT, '.trae', 'skills', 'jianying-editor', 'examples'))

import export_lock
from jy_instance import JyInstance
from no_window import hidden_child_env
import ui_calibration
from ui_core import dprint, connect_jianying, op_timeline, take_op_marks
from pipeline import apply_draft_cover, save_draft, cover_writing_enabled


# ================= 步骤注册表 =================
STEP_ORDER = [
    ('precheck',        '[P] 校准初检',           'step_precheck'),
    ('init_draft',      '[0] 初始化草稿',         'step_init_draft'),
    ('presets',         '[1] 预设合并',          'step_presets'),
    ('cut_timeline',    '[2] 时间线裁剪',         'step_cut_timeline'),
    ('vocal_separate',  '[3] 人声分离',           'step_vocal_separate'),
    ('recognize_translate', '[4] 识别+翻译字幕',  'step_recognize_translate'),
    ('finalize',        '[5] 分离音频+收尾+终检',  'step_finalize'),
    ('export',          '[6] 导出 MP4',           'step_export'),
]


# ================= 工具 =================
def _timings_path(workdir):
    return os.path.join(workdir, '_timings.jsonl')


def _state_path(workdir):
    return os.path.join(workdir, '_state.json')


def append_timing(workdir, step_key, step_label, result, impl=None):
    """落盘一步的执行记录（UI 入参由准入测试统一记录，这里只记调用与耗时）。"""
    path = _timings_path(workdir)
    record = {
        'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'step': step_key,
        'label': step_label,
        'impl': impl,
        'inputs': result.get('inputs'),
        'placeholder': bool(result.get('placeholder')),
        'ok': result.get('ok', False),
        'duration_s': result.get('duration_s', 0),
        'error': result.get('error'),
    }
    os.makedirs(workdir, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')
    dprint(f"  📊 耗时 {record['duration_s']:.1f}s → {path}")


def save_state(workdir, completed_steps, draft_name=None):
    path = _state_path(workdir)
    # 保留本次运行上下文；draft_name 是布局校验与断点续跑的明确草稿来源。
    state = load_state(workdir)
    state.update({
        'completed': list(completed_steps),
        'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
    })
    if draft_name:
        state['draft_name'] = draft_name
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_state(workdir):
    path = _state_path(workdir)
    if not os.path.exists(path):
        return {'completed': []}
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


# ================= 超时自适应（S1-5：基线改为 S0 全绿实测，不再沿用准入比率） =================
# 超时 = 实测比率(阶段耗时/草稿时长) × 当前草稿时长 × 130%
# 口径说明（重要）：
#   vocal/recognize 的 timeout_sec 实际只包步骤内层等待段（run_vocal_separate [5/5]、
#   run_recognize_translate [wait]），而实测取 step 端到端（_timings.jsonl 口径，含面板
#   操作）——刻意偏松：内层等待 + 面板操作叠加时不会出现「预算比实测紧」的假超时。
# 归属核对（S1-5 澄清）：84s=识别等待(recognize ratio 0.117)，87s=人声分离(vocal ratio
#   0.122)，归属无错配；问题是 vocal 比率沿自准入内层口径，对整步偏紧 37%（S0 实测
#   step 端到端 132.9~149.6s vs 预算 87s）。
ADMISSION_REPORT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_admission_report.json')
_TIMEOUT_MARGIN = 1.3
# 主基线：2026-11-03 S0 两轮全绿实测（551.77s 草稿，_timings.jsonl step 端到端口径）
_S0_RATIO = {
    'vocal_separate': 149.6 / 551.77,      # 两轮 146.2/149.6 取 max（替代准入 0.122 贴边值）
    # 识别基线：5 集 551.77s → 64.5s 只对短草稿成立。2026-11-09 全量 80 集/7269s 实测：
    #   13:18:17 点开始识别 → 13:53:11 draft_content.json 落盘（2608 条字幕）= 2100s，
    #   即 ~0.289 比率（是 5 集基线的 2.47 倍），且此后还要跑英译。
    #   旧值 0.117 在 80 集上只能给 1105s，必然在识别中途假超时（run6 实况）。
    #   取 4200/7269≈0.578（= 实测识别时间 ×2，给英译阶段留等量预算），×1.3 后 ≈ 5463s。
    'recognize_translate': 4200.0 / 7269.0,
    'export': 311.9 / 551.77,              # 两轮 295.3/328.5 取均值
}
_EXPORT_JITTER = 0.10   # 导出两轮实测抖动 ≈10%（295.3s vs 328.5s），显式计入


def _tuning(key, default):
    """读「策略参数」（presets.ui_tuning > calibration > DEFAULTS）；失败用 default。"""
    try:
        from ui_calibration import get_tuning
        v = get_tuning(key, default)
        return default if v is None else v
    except Exception:
        return default


_VOCAL_MIN_TIMEOUT = int(_tuning('vocal_min_timeout', 90))  # 分离等待下限（实测产物 ~20–30s 才齐，还需稳定 30s 与轮询余量）
# C: 人声分离在「基线×130%」之上再显式加 60s，覆盖 30s 产物稳定窗 + 30s 轮询粒度余量。
#    短草稿的 30% margin 常被这两项吃掉（婆婆来养老 481s→170s，产物到齐瞬间即超时）。
_VOCAL_SETTLE_GRACE = int(_tuning('vocal_settle_grace', 60))
# 兜底基线（2026-10-30 准入实测 551.77s 草稿：分离 70.7s / 识别 53.6s / 导出 563.1s）
_FALLBACK_RATIO = {'vocal_separate': 0.128, 'recognize_translate': 0.097, 'export': 1.021}


def _admission_ratios():
    """从准入报告算各阶段耗时基线（阶段耗时/视频总时长，s/s）；失败返回 {}。
    分离取时间线 enable.select_mode → wait.separation_done 的间隔。"""
    try:
        with open(ADMISSION_REPORT, encoding='utf-8') as f:
            rep = json.load(f)
        cmd = ((rep.get('stages') or {}).get('export') or {}).get('metrics', {}).get('cmd') or []
        base = None
        if '--expect-duration' in cmd:
            base = float(cmd[cmd.index('--expect-duration') + 1])
        if not base:
            return {}
        out = {}
        for key, stage in (('recognize_translate', 'recognize'), ('extract', 'extract'),
                           ('export', 'export')):
            d = ((rep.get('stages') or {}).get(stage) or {}).get('duration_s')
            if d:
                out[key] = float(d) / base
        tl = {m.get('step'): m.get('t_s') for m in rep.get('timeline') or []}
        if tl.get('enable.select_mode') is not None and tl.get('wait.separation_done') is not None:
            out['vocal_separate'] = (tl['wait.separation_done'] - tl['enable.select_mode']) / base
        return out
    except Exception:
        return {}


def _step_timeout(step_key, duration_s):
    """超时 = 基线比率 × 当前草稿时长 × 130%（S1-5：S0 实测 > 准入报告 > 硬兜底）。
    导出额外乘 (1+_EXPORT_JITTER) 显式计入实测抖动。
    草稿时长或基线取不到时直接抛错（草稿读不了说明流水线本身已异常）。"""
    import math
    ratio = (_S0_RATIO.get(step_key) or _admission_ratios().get(step_key)
             or _FALLBACK_RATIO.get(step_key))
    if not duration_s or not ratio:
        raise ValueError(f'无法计算 {step_key} 超时：'
                         f'草稿时长={duration_s!r} 基线={ratio!r}（需先成功建草稿/准入报告在位）')
    if step_key == 'export':
        ratio *= (1 + _EXPORT_JITTER)
    timeout = math.ceil(ratio * float(duration_s) * _TIMEOUT_MARGIN)
    if step_key == 'vocal_separate':
        timeout = max(_VOCAL_MIN_TIMEOUT, timeout) + _VOCAL_SETTLE_GRACE
    return timeout


def _draft_duration_s():
    """当前打开草稿的时长（秒），失败返回 None。
    候选名依次尝试：活动草稿名（可能陈旧，如 default）→ presets.json 的
    admission.draft_name（取不到就跳过该候选）；取第一个「文件夹存在且时长>0」的结果；
    duration 字段缺失时按主轨片段求和。"""
    try:
        from ui_recognize_translate import DRAFT_ROOT, _active_draft_name
        try:
            candidates = [_active_draft_name()]
        except Exception:
            candidates = []
        try:
            from export_config import get_admission_config
            _cfg_name = str((get_admission_config() or {}).get('draft_name') or '').strip()
        except Exception:
            _cfg_name = ''
        if _cfg_name:
            candidates.append(_cfg_name)
        for name in filter(None, candidates):
            try:
                with open(os.path.join(DRAFT_ROOT, name, 'draft_content.json'), encoding='utf-8') as f:
                    d = json.load(f)
            except Exception:
                continue
            dur = float(d.get('duration') or 0)
            if dur <= 0:
                for tr in d.get('tracks') or []:
                    if tr.get('type') == 'video':
                        dur = sum(float((s.get('target_timerange') or {}).get('duration') or 0)
                                  for s in tr.get('segments') or [])
                        break
            if dur > 0:
                return round(dur / 1e6, 2)
        return None
    except Exception:
        return None


# ================= 步骤实现 =================
def step_precheck(workdir):
    """[P] 校准初检：先 pick_calibration(窗口所在屏) 确认命中正确环境 → 再跑完整性校验。
    多屏/副屏场景下必须用 win 取所在屏的分辨率，不能用主屏的 GetSystemMetrics。"""
    from ui_calibration import validate_calibration, pick_calibration
    from ui_core import connect_jianying
    t0 = time.time()

    # 先拿当前剪映窗口（不管首页/编辑页），用于识别窗口所在屏
    win, _pt = connect_jianying(retry=False, max_wait=15)
    if win:
        ui_calibration.set_current_win(win)
    calib, info = pick_calibration(win)
    if calib is None:
        dprint(f"  ❌ 未找到匹配 calibration ({info})")
        if str(info).startswith('no_calibration'):
            dprint("  👉 请先跑准入: py -3.12 pipeline_ui\\admission_test.py "
                   "--stop-after export --vocal-mode vocal")
        else:
            # env_mismatch：有文件但环境读数对不上——先查窗口放置/环境变化，不引导重跑准入
            dprint("  👉 env 不匹配 ≠ 缺校准：确认窗口已放置主屏后重试；"
                   "确认环境真变了（换屏/换 DPI/换剪映版本）才重跑准入")
        return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                'error': f'calibration 未命中: {info}'}

    # 窗口几何严格自检：calibration 坐标是绝对像素，窗口客户区尺寸不符会
    # 导致 OCR 区域/点击坐标/描边检测全链路错位，必须在这里明确阻断。
    if win:
        from ui_core import ensure_window_geometry
        geo_ok, geo_msg = ensure_window_geometry(win, strict=True)
        if not geo_ok:
            dprint(f"  ❌ {geo_msg}")
            return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                    'error': geo_msg, 'inputs': {'window_geometry': geo_msg}}
        dprint(f"  ✅ 窗口几何 {geo_msg}")

    # validate_calibration 内部会 load_calibration() —— 现在多文件优先，自动命中
    r = validate_calibration(calib=calib)
    for item in r['info']:
        dprint(f"  ℹ️ {item}")
    for w in r['warnings']:
        dprint(f"  ⚠️ {w}")
    if r['ok']:
        dprint(f"[P] 校准初检 ✅  calibration 完整（{len(r['warnings'])} 条警告）")
        return {'ok': True, 'duration_s': round(time.time() - t0, 1), 'error': None,
                'inputs': {'warnings': r['warnings'], 'calib_path': info}}
    for e in r['errors']:
        dprint(f"  ❌ {e}")
    dprint("  👉 请重跑准入: py -3.12 pipeline_ui\\admission_test.py "
           "--stop-after export --vocal-mode vocal")
    return {'ok': False, 'duration_s': round(time.time() - t0, 1),
            'error': '；'.join(r['errors']), 'inputs': {'errors': r['errors']}}


def step_init_draft(workdir, draft_name=None, video_dir=None, video_limit=None,
                    video_range=None, cut_s=None, normalize=False, preset_profile=None,
                    cover_image=None, cover_any_image=False, write_cover=None):
    """[0] 初始化草稿：创建/重置 → 注入视频 → 合并预设 → 发布 → 打开。
    video_limit=None 表示全部集数；传 N 表示取前 N 集。
    normalize=False 直接引用原始视频（跳过逐集重编码）。
    preset_profile 选 presets.json 里的 presets_<组名>。
    write_cover=None 走 presets.json write_cover（默认 True）；False 时不写封面，
    只解析来源落 _cover_plan.json（终检后导出前由 step_export 消费）。"""
    from init_draft import init_draft
    t0 = time.time()
    kwargs = {'workdir': workdir, 'video_limit': video_limit, 'video_range': video_range,
              'cut_s': cut_s, 'normalize': normalize,
              'preset_profile': preset_profile, 'cover_image': cover_image,
              'cover_any_image': cover_any_image, 'write_cover': write_cover}
    if draft_name:
        kwargs['draft_name'] = draft_name
    if video_dir:
        kwargs['video_dir'] = video_dir
    r = init_draft(**kwargs)
    return {'ok': r['ok'], 'duration_s': round(time.time() - t0, 1),
            'draft_name': r.get('draft_name') or draft_name, 'error': r.get('error')}


def step_presets(workdir):
    """[1] 占位：预设合并走 JSON pipeline（实际已在 [0] init_draft 内完成），不涉及 UI。"""
    dprint("[1] 预设合并 (占位 — 已在 [0] 内完成，无 UI 操作)")
    return {'ok': True, 'duration_s': 0, 'error': None, 'placeholder': True}


def step_cut_timeline(workdir, cut_s=None):
    """[2] 时间线裁剪 — 占位。裁剪已在 [0] init_draft 发布前完成（cut_s 透传）。

    原因：旧方案在本步直接改盘上 draft_content.json，但剪映正打开着该草稿
    （[0] 打开的），人声分离/识别触发的剪映保存会用内存里的未裁剪时间线把
    改动覆盖掉（run14 实测：1168.89s 被覆盖回 1188.89s）。发布前裁剪让剪映
    一打开就是裁好的稿，且天然规避重复裁剪。"""
    t0 = time.time()
    dprint(f"[2] 占位 — 裁剪已在 [0] 发布前完成（cut_s={cut_s}），无 UI 操作")
    return {'ok': True, 'duration_s': round(time.time() - t0, 1), 'error': None,
            'inputs': {'cut_s': cut_s, 'skipped': True, 'moved_to_init': True}}


def _force_kill_jianying():
    """假死自愈：死锁的剪映会阻塞所有 UI 调用，必须强杀后再冷启动。

    2026-12-16 实测：判定假死后直接走 open_draft，会卡在「回首页/关草稿」约 2.5 分钟；
    强杀后 20 秒内即可冷启动并重新打开草稿。
    """
    try:
        import psutil
        killed = []
        for p in psutil.process_iter(['name']):
            if 'jianyingpro' in (p.info['name'] or '').lower():
                try:
                    p.kill()
                    killed.append(p.pid)
                except Exception:
                    pass
        if killed:
            dprint(f"  🔪 已强杀剪映进程 {killed}（假死实例不响应 UI，只能重启）")
            time.sleep(3)
        else:
            dprint("  ⚠️ 未找到剪映进程（可能已退出），继续冷启动")
    except Exception as e:
        dprint(f"  ⚠️ 强杀剪映失败（继续尝试重开）: {e}")


_LAYOUT_REOPEN_MAX = 5   # 左侧「文本」面板非基准态：关编辑页重进草稿的最大次数


def _close_edit_page():
    """关闭当前编辑页（点标题栏「回首页」），让后续 open_draft 是"重新进入"。

    为什么必须显式关：open_draft 的卡片查找是跨窗口的（编辑页窗口子树里也能扫到
    首页卡片），不先回首页就可能只是把同一个已打开的草稿再点一次 —— 面板停靠态
    不会复位，重试等于空转。
    """
    from ui_core import connect_jianying
    from ui_nav import switch_to_home
    win, page = None, None
    try:
        win, page = connect_jianying(retry=False)
    except Exception as e:
        dprint(f"  ⚠️ 回首页前连接剪映失败: {str(e)[:80]}")
    if win and page == 'edit':
        ok = switch_to_home()
        dprint(f"  ↩️ 已关闭编辑页（回首页）: {'ok' if ok else '未确认'}")
        time.sleep(1.0)
    elif page == 'home':
        dprint("  ↩️ 已在首页（编辑页已关闭）")


def step_vocal_separate(workdir, vocal_mode='none', draft_name=None):
    from ui_vocal_separate import run_vocal_separate, JianyingHungError
    timeout = _step_timeout('vocal_separate', _draft_duration_s())
    _dur_s = _draft_duration_s()
    dprint(f"  分离等待超时（草稿时长×基线×130% + 稳定窗{_VOCAL_SETTLE_GRACE}s）：{timeout}s")

    def _call(force_retrigger=False):
        # 假死异常在此捕获并转为失败信号，交由下方重开草稿自愈；
        # run_vocal_separate 入口已 _reset_hung_guard，重试时计数清零。
        try:
            return run_vocal_separate(workdir=workdir, vocal_mode=vocal_mode,
                                      timeout_sec=timeout,
                                      draft_duration_s=_dur_s,
                                      force_retrigger=force_retrigger)
        except JianyingHungError as e:
            dprint(f"  🛑 {e} → 强杀剪映后冷启动自愈")
            return {'ok': False, 'error': str(e),
                    'reopen_draft': True, 'restart_jianying': True}

    r = _call()
    if r.get('ok'):
        return r

    # 布局非基准态（左侧「文本」面板停靠展开）→ 关闭编辑页、重新点草稿进入，至多 5 次。
    # 为什么不用"点收起面板"：剪映的面板停靠态由它自己记忆，点收起不一定生效且会污染
    # 面板锚点；用户要求直接走"退出编辑页 → 重新进稿"这条确定性路径。
    if draft_name and r.get('error_class') == 'calib_layout_mismatch' \
            and r.get('layout_reason') == 'left_text_panel':
        for _i in range(1, _LAYOUT_REOPEN_MAX + 1):
            dprint(f"  🔄 布局自检：左侧「文本」面板展开 → 第 {_i}/{_LAYOUT_REOPEN_MAX} 次"
                   f"关闭编辑页并重新点草稿「{draft_name}」")
            try:
                _close_edit_page()
                from ui_nav import open_draft
                open_draft(draft_name)
            except Exception as e:
                dprint(f"  ⚠️ 重新进入编辑页失败（停止重试）: {str(e)[:160]}")
                break
            r = _call()
            if r.get('ok'):
                dprint(f"  ✅ 第 {_i} 次重新进入后布局自检通过")
                return r
            if r.get('layout_reason') != 'left_text_panel':
                break      # 换成别的原因了 → 交回下面的通用恢复逻辑
        if not r.get('ok') and r.get('layout_reason') == 'left_text_panel':
            dprint(f"  ❌ 左侧「文本」面板连续 {_LAYOUT_REOPEN_MAX} 次仍存在，停止重进并报失败")
            return r

    # 恢复：假死(reopen_draft) 或 enable 失败且剪映已重启(page!=edit) → 重开原草稿重试一次
    reopen = bool(r.get('reopen_draft'))
    if draft_name:
        try:
            page = None
            if not reopen:
                from ui_core import connect_jianying
                _win, page = connect_jianying()
            if reopen or page != 'edit':
                from ui_nav import open_draft
                why = "剪映假死" if reopen else f"剪映已重启（page={page}）"
                if r.get('restart_jianying'):
                    # 2026-12-16 事故：死锁的剪映对 UI 操作全阻塞，"重开草稿"会在
                    # 「回首页/关草稿」那步挂死 2 分半。故先强杀进程，再由 open_draft 冷启动。
                    _force_kill_jianying()
                dprint(f"  🔄 人声分离失败（{why}），重开草稿「{draft_name}」后重试一次")
                open_draft(draft_name)
                retry = _call(force_retrigger=True)   # 重试强制关→开，打破僵尸开关状态
                if (not retry.get('ok')
                        and r.get('error_class') == 'jianying_crash'
                        and retry.get('error_class') != 'jianying_crash'):
                    # 重试仍失败：保留"崩溃"这个真因，别让连带异常（如
                    # scan_tracks 找不到 MainTimeLineRoot）盖掉它。
                    retry['error'] = f"剪映崩溃（重开草稿重试后仍失败）：{r.get('error')}"
                    retry['error_class'] = 'jianying_crash'
                    dprint(f"  ❌ 人声分离失败：{retry['error']}")
                return retry
        except Exception as e:
            # 2026-12-17 破庙事故：这里只打了一行 message（"cannot unpack non-iterable
            # NoneType object"），没有栈，无法定位是哪个调用返回了 None。补完整栈。
            import traceback
            dprint(f"  ⚠️ 人声恢复重试异常（保留原失败结果）: {e}")
            for _ln in traceback.format_exc().rstrip().splitlines()[-12:]:
                dprint(f"    {_ln}")
    return r


# ================= [4] 字幕塌陷自愈 =================
# 触发面只限「成轨结构异常（零时长塌陷/同刻堆叠碎轨）」这一种失败（[4] 用
# ui_recognize_translate.TEXT_PACK_ERROR_CODE 标注）；识别超时、英文字幕残缺等
# 一律不做自愈，保持原失败行为。判据不放宽：修完数据后仍跑同一 verify_draft.text_pack_issues。
def _heal_draft_target(workdir, draft_name=None):
    """定位要修的草稿 → (draft_content.json 路径, 草稿名)。

    来源优先级与管线其它步骤保持一致：显式 draft_name → _state.json 记录的草稿名
    （[5]/[6] 用的 ui_subtitle_layout._draft_path）→ 当前活动草稿（[4] 的
    _draft_text_pack 用的 _active_draft_name）。
    """
    path = name = None
    try:
        from ui_subtitle_layout import _draft_path
        path, name = _draft_path(workdir, None)
    except Exception as e:
        dprint(f"  🩹 [warn] 从 state.json 取草稿路径失败: {str(e)[:100]}")
    if not path and draft_name:
        from ui_recognize_translate import DRAFT_ROOT
        name = draft_name
        path = os.path.join(DRAFT_ROOT, draft_name, 'draft_content.json')
    if not path or not os.path.exists(path):
        from ui_recognize_translate import _draft_path_now, _active_draft_name
        _p2 = _draft_path_now()
        if _p2 and os.path.exists(_p2):
            path, name = _p2, _active_draft_name()
    if not path or not os.path.exists(path):
        return None, name
    return path, name


def _text_pack_at(path):
    """对指定草稿跑 [4] 同一判据 verify_draft.text_pack_issues（读半截 JSON 短暂重试）。"""
    from verify_draft import text_pack_issues
    err = None
    for _ in range(3):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return text_pack_issues(json.load(f))
        except Exception as e:
            err = f'{type(e).__name__}: {e}'
            time.sleep(0.6)
    return {'error': err}


def _heal_text_pack(workdir, draft_name=None):
    """[4] 字幕塌陷自愈：回首页关草稿 → 修盘上文件 → 重开草稿 → 布局自检 → 复验。

    返回 {'healed','ok','moves','drops','tracks','reason','pack','draft'}。
    ok=True 才允许继续 [5]；任何一步失败都返回 ok=False 且 reason 写明原因，
    由调用方按原失败语义报错（不吞）。
    """
    from fix_text_collapse import plan, apply_plan

    res = {'healed': False, 'ok': False, 'moves': 0, 'drops': 0, 'tracks': 0,
           'reason': '', 'pack': None, 'draft': None}
    path, name = _heal_draft_target(workdir, draft_name)
    res['draft'] = name
    if not path:
        res['reason'] = f'找不到草稿文件（draft_name={name!r}）'
        dprint(f"  🩹 自愈放弃：{res['reason']}")
        return res

    # 1) 回首页关闭草稿：剪映对"打开中"的草稿有 autosave 异步写回，会覆盖磁盘改动
    _close_edit_page()
    try:
        from init_draft import _wait_target_quiesce
        _wait_target_quiesce(path)
    except Exception as e:
        dprint(f"  🩹 [warn] 等待草稿写回静默失败（继续）: {str(e)[:100]}")

    # 2) 修盘上草稿（与 fix_text_collapse CLI 同形：plan → .bak-时间戳 备份 → apply → 写回）
    try:
        with open(path, 'r', encoding='utf-8') as f:
            draft = json.load(f)
        moves, drops, empty_tracks = plan(draft)
    except Exception as e:
        res['reason'] = f'读草稿失败: {type(e).__name__}: {e}'
        dprint(f"  🩹 自愈放弃：{res['reason']}")
        return res
    res.update(moves=len(moves), drops=len(drops), tracks=len(empty_tracks))
    dprint(f"  🩹 自愈计划：重排 {len(moves)} 段 / 删除 {len(drops)} 段 / "
           f"移除空轨 {len(empty_tracks)} 条（草稿「{name}」）")
    if not (moves or drops or empty_tracks):
        res['reason'] = '草稿里没有可自动修复的塌陷段（自愈计划为空）'
        dprint(f"  🩹 {res['reason']} → 不做改动，按原失败处理")
        return res
    bak = path + '.bak-' + time.strftime('%Y%m%d-%H%M%S')
    try:
        shutil.copy2(path, bak)
        apply_plan(draft, moves, drops, empty_tracks)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(draft, f, ensure_ascii=False)
    except Exception as e:
        res['reason'] = f'写回草稿失败: {type(e).__name__}: {e}'
        dprint(f"  🩹 自愈写盘失败：{res['reason']}")
        return res
    res['healed'] = True
    dprint(f"  🩹 已写回草稿（备份 {os.path.basename(bak)}）")

    # 3) 重开草稿：自愈改的是磁盘文件，剪映内存里还是旧结构，必须回首页后再进入
    try:
        from ui_nav import open_draft
        open_draft(name)
        dprint(f"  🩹 已重新进入草稿「{name}」")
    except Exception as e:
        res['reason'] = f'重新打开草稿失败: {type(e).__name__}: {str(e)[:160]}'
        dprint(f"  🩹 {res['reason']}")
        return res

    # 4) 布局自检（与 [3] 入口一致：等时间线渲染 → 实测 vs calibration，非基准态直接判不符）
    try:
        from ui_core import connect_jianying as _connect
        from ui_vocal_separate import wait_timeline_ready
        _w, _ = _connect(retry=False)
        _w, _ready = wait_timeline_ready(_w, timeout=90) if _w else (None, False)
        if not _ready:
            dprint("  🩹 [warn] 重开后时间线未渲染，布局自检只能按跳过处理")
        _w2, _page = _connect(retry=False)
        from ui_verify import check_layout
        check_layout(workdir, win=_w2, page=_page)
        dprint("  🩹 重开草稿后布局自检通过")
    except Exception as e:
        res['reason'] = f'重开草稿后布局自检未通过: {str(e)[:200]}'
        dprint(f"  🩹 {res['reason']}")
        return res

    # 5) 复验：重新读盘跑同一判据（判据不放宽，只是"修数据后重验"）
    pack = _text_pack_at(path)
    res['pack'] = pack
    if pack.get('error'):
        block = f"成轨结构检查失败（{pack['error']}）"
    else:
        from verify_draft import pack_brief
        block = pack_brief(pack)
    if block:
        res['reason'] = block
        dprint(f"  🩹 自愈后仍未通过：{block}")
        return res
    res['ok'] = True
    dprint("  🩹 自愈后复验通过（成轨结构无阻断）")
    return res


def step_recognize_translate(workdir, draft_name=None):
    from ui_recognize_translate import run_recognize_translate, TEXT_PACK_ERROR_CODE
    timeout = _step_timeout('recognize_translate', _draft_duration_s())
    dprint(f"  识别等待超时（按草稿时长×基线×130%）：{timeout}s")
    r = run_recognize_translate(workdir=workdir, timeout_sec=timeout)

    # 只有"字幕成轨结构异常"这一种失败才自愈；其它失败（识别超时/英文字幕残缺等）原样返回
    if r.get('ok') or r.get('error_code') != TEXT_PACK_ERROR_CODE:
        return r

    dprint(f"\n  🩹 成轨结构异常（{r.get('error')}）→ 先尝试自愈，再决定是否失败")
    heal = _heal_text_pack(workdir, draft_name)
    dprint(f"  🩹 字幕塌陷自愈: 删除 {heal['drops']} 段 / 移除 {heal['tracks']} 条空轨 / "
           f"复验 {'通过' if heal['ok'] else '未通过'}")
    try:
        from ui_core import op_event
        op_event('heal', '字幕塌陷自愈',
                 status='ok' if heal['ok'] else 'fail',
                 code=TEXT_PACK_ERROR_CODE, draft=heal.get('draft'),
                 moves=heal['moves'], drops=heal['drops'], tracks=heal['tracks'],
                 recheck='pass' if heal['ok'] else 'fail',
                 error=None if heal['ok'] else str(heal['reason'])[:300])
    except Exception as e:
        dprint(f"  [warn] 自愈事件记录失败: {str(e)[:80]}")

    if heal['ok']:
        out = dict(r)
        out.update(ok=True, error=None, error_code=None,
                   healed=heal, text_pack=heal.get('pack'))
        return out

    # 自愈后仍未通过 → 保留原失败语义（不改判、不吞），补上阻断摘要
    r = dict(r)
    r['error'] = f"{r.get('error')}；自愈后仍未通过：{heal['reason']}"
    r['heal'] = heal
    return r


def step_finalize(workdir, subtitle_align=True):
    """[5] 分离音频（含字幕轨锁定/隐藏、收尾恢复、只隐藏中文轨、布局落盘）
    → UI 终检 → 回首页关闭草稿并等 autosave 写回静默 → 英文字幕位置对齐串流。

    subtitle_align=False（console「英文字幕位置对齐串流」开关关闭）时，跳过回首页+对齐，
    保留 UI 原生英文轨位置。

    顺序是关键修复：apply 改的是磁盘 draft_content.json，而剪映对「打开中」的草稿有
    autosave 异步写回，会用内存里的旧值(-0.64)覆盖 apply 写入的串流标准(-0.752)——
    与 init_draft 发布前必须回首页等静默是同一风险。因此先在草稿打开时跑 UI 终检
    （只测 UI 控件锚点，与字幕 transform.y 无关），再回首页关闭草稿、释放内存副本并
    等写回静默，最后才改文件。此后 step_export 的 open_draft 重新从磁盘打开草稿，
    读到的就是对齐后的串流标准位置，导出成品与草稿文件一致。
    """
    from ui_extract_audio import run_extract_audio
    from ui_subtitle_layout import apply_stream_subtitle_layout, _draft_path
    from ui_verify import run_verify

    t0 = time.time()

    r1 = run_extract_audio(workdir=workdir)
    if not r1.get('ok'):
        return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                'error': f"extract_audio: {r1.get('error')}"}

    # UI 终检：需草稿保持打开（测量 UI 控件锚点），与字幕 transform.y 无关，可在对齐前跑。
    r3 = run_verify(workdir=workdir)

    if not subtitle_align:
        dprint("  英文字幕位置对齐：开关关闭，保留 UI 原生英文轨位置")
        ok = bool(r3.get('ok'))
        return {'ok': ok, 'duration_s': round(time.time() - t0, 1),
                'error': None if ok else 'verify failed'}

    # 回首页关闭草稿 + 等 autosave 写回静默，再改磁盘文件，避免被剪映写回覆盖。
    _content_path, _dn = _draft_path(workdir, None)
    try:
        import ui_nav
        from ui_core import connect_jianying as _cj
        _w, _pt = _cj(retry=False)
        if _w is not None and _pt == 'edit':
            ui_nav.switch_to_home(max_wait=15)
            time.sleep(1)
    except Exception as e:
        dprint(f"  [warn] 对齐前回首页失败（若草稿未打开可忽略）: {e}")
    if _content_path:
        try:
            from init_draft import _wait_target_quiesce
            _wait_target_quiesce(_content_path)
        except Exception as e:
            dprint(f"  [warn] 等待草稿写回静默失败: {e}")

    # UI 原生识别/翻译的英文轨在 -0.64，串流是 -0.7523595505617979，
    # 这里按串流标准改写草稿里的英文轨坐标，保证两条链路导出字幕高低一致。
    r2 = apply_stream_subtitle_layout(workdir=workdir)
    if not r2.get('ok'):
        return {'ok': False, 'duration_s': round(time.time() - t0, 1),
                'error': f"subtitle_layout: {r2.get('error')}"}
    if r2.get('changed'):
        dprint(f"  英文字幕位置已对齐串流任务：改写 {r2['changed']} 条，"
               f"轨道 {[t.get('track') for t in r2.get('tracks') or []]}")
    else:
        dprint(f"  英文字幕位置无需改写（已在目标位置 {r2.get('already', 0)} 条，"
               f"英文轨 {len(r2.get('tracks') or [])} 条）")

    ok = bool(r3.get('ok'))
    return {'ok': ok, 'duration_s': round(time.time() - t0, 1),
            'error': None if ok else 'verify failed'}


def _rescan_series_cover(workdir, draft_name, cover_any_image=False, preset_profile=None):
    """导出前重扫剧目录：任务启动时无封面、但运行期间才生成了封面
    （cover_job/04_covers/cover_04_vertical.* 或 封面.*），此时覆盖
    _cover_plan.json，避免继续走首集抽帧兜底。不影响已有上传图计划。
    与 init_draft 的 find_series_cover 同口径。"""
    from init_draft import find_series_cover
    from ui_recognize_translate import DRAFT_ROOT
    draft_dir = os.path.join(DRAFT_ROOT, draft_name)
    series_dir = None
    try:
        with open(os.path.join(draft_dir, "draft_content.json"), encoding="utf-8") as f:
            dd = json.load(f)
        for m in dd.get("materials", {}).get("videos", []):
            p = m.get("path") or ""
            if "__jy_norm__" in p:
                series_dir = os.path.dirname(os.path.dirname(p))
                break
    except Exception:
        return
    if not series_dir or not os.path.isdir(series_dir):
        return
    cover_src = find_series_cover(series_dir, allow_any_image=cover_any_image,
                                  profile=preset_profile)
    if not cover_src:
        return
    plan_path = os.path.join(workdir, "_cover_plan.json")
    existing = {}
    if os.path.isfile(plan_path):
        try:
            with open(plan_path, encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}
    # 已有明确上传图计划 → 不覆盖（上传图优先级最高）
    if existing.get("cover_image"):
        return
    old = "首集抽帧兜底" if existing.get("extract_from_video") else "无计划"
    dprint(f"  🖼️ 导出前重扫剧目录发现封面：{os.path.basename(cover_src)}"
           f"（原{old}），改用新图")
    try:
        with open(plan_path, "w", encoding="utf-8") as f:
            json.dump({"cover_image": cover_src,
                       "extract_from_video": None,
                       "video_start_s": 0.0}, f, ensure_ascii=False)
    except Exception as e:
        dprint(f"  ⚠️ 写入封面计划失败（忽略，沿用原计划）: {e}")


def _consume_cover_plan(workdir, draft_name, write_cover=None):
    """终检后、导出前：消费 init_draft 存的 _cover_plan.json，把封面真正写入磁盘草稿。

    与串流 Step 10.9 同口径：读磁盘最新 draft_content.json → apply_draft_cover 挂
    cover composition + 落 draft_cover.jpg → save_draft。write_cover=False 或无计划
    时跳过。计划消费后删除（无论成败），避免下轮误用。
    返回 {'written': bool, 'kind': 'image'|'extract'|None}。
    """
    plan_path = os.path.join(workdir, "_cover_plan.json")
    written = False
    kind = None
    if cover_writing_enabled(write_cover) and os.path.isfile(plan_path):
        from ui_recognize_translate import DRAFT_ROOT as _dr
        try:
            with open(plan_path, encoding="utf-8") as _f:
                _plan = json.load(_f)
            _dp = os.path.join(_dr, draft_name)
            with open(os.path.join(_dp, "draft_content.json"), encoding="utf-8") as _f:
                _disk_draft = json.load(_f)
            _res = apply_draft_cover(
                _disk_draft, _dp,
                cover_image=_plan.get("cover_image"),
                extract_from_video=_plan.get("extract_from_video"),
                video_start_s=float(_plan.get("video_start_s") or 0.0),
            )
            if _res.get("ok"):
                save_draft(_disk_draft, os.path.join(_dp, "draft_content.json"))
                written = True
                kind = "image" if _plan.get("cover_image") else "extract"
                _kind_cn = "上传/剧目录图" if kind == "image" else "首集抽帧"
                print(f"  🖼️ 终检后已写入封面（{_kind_cn}）")
            else:
                print("  ⚠️ 终检后封面写入失败，导出将用剪映默认首帧封面")
        except Exception as _e:
            print(f"  ⚠️ 终检后封面写入异常，导出将用剪映默认首帧封面: {_e}")
    if os.path.isfile(plan_path):
        try:
            os.remove(plan_path)
        except OSError:
            pass
    return {'written': written, 'kind': kind}


# ── 导出「停滞检测」：有进展就不杀（与 pipeline/batch_runner.py 同口径）──
# 不再按总时长硬截断：慢机器/超长剧只要产物在增长就一直等。
# 真卡死由导出器 robust_auto_export 自带看门狗先判（出产物后 180s、启动最长 1800s 无增长）；
# 本窗口只兜「子进程整体冻死、内层看门狗也跑不动」的极小概率场景，故须 > 1800s。
_EXPORT_STALL_MIN_S = float(_tuning('export_stall_min', 35)) * 60
_EXPORT_STALL_POLL_S = float(_tuning('export_stall_poll_s', 5))


def _export_stall_metrics(rec, output_path=None):
    """导出进展指标 {名: 数值}，任一变化即算「有进展」。
    用「变化」而非「增大」，兼容重导出时体积/百分比归零重置（也是活动）。
    口径与 robust_auto_export 写出的 progress.json 一致（体积/百分比）。"""
    m = {}
    if isinstance(rec, dict):
        for key, name in (('size', 'jsize'), ('exported_mb', 'mb'),
                          ('percent_value', 'pct')):
            try:
                v = float(rec[key])
            except (KeyError, TypeError, ValueError):
                continue
            if v > 0:
                m[name] = v
    try:
        if output_path and os.path.isfile(output_path):
            m['mp4'] = float(os.path.getsize(output_path))
    except OSError:
        pass
    return m


def _export_progress_text(rec, elapsed_s):
    """父进程日志口径：直接复述导出子进程心跳里的体积/百分比/ETA。

    剪映 5.9 导出中途写的是 UUID 临时文件名，编码结束才落盘改名，所以父进程自己
    stat 导出目录恒为 0（旧实现只看 Videos 临时目录 + 最终成品路径，全程显示 0MB）。
    这里改读 <导出根>/<草稿>.progress.json，与 robust_auto_export 的进度口径一致。
    """
    if not rec:
        return (f"  ...导出中（已 {elapsed_s:.0f}s）心跳未就绪"
                "（等子进程写 progress.json，剪映仍在编码）")

    def _num(key):
        try:
            return float(rec[key])
        except (KeyError, TypeError, ValueError):
            return None

    mb, total, pct = _num('exported_mb'), _num('total_mb'), _num('percent_value')
    parts = []
    if mb is not None and total:
        parts.append(f"{mb:.0f}/{total:.0f}MB")
    elif mb is not None:
        parts.append(f"{mb:.0f}MB")
    if pct is not None:
        parts.append(f"{pct:.0f}%")
    head = (f"  ...导出中（已 {elapsed_s:.0f}s）"
            + (" ".join(parts) if parts else str(rec.get('percent') or '进度未知')))
    eta = _num('eta_s')
    if eta and eta > 0:
        head += f" 约剩 {max(1, int(round(eta / 60)))} 分钟"
    attempt = _num('attempt')
    if attempt:
        head += f"（第 {attempt:.0f}/{rec.get('attempts_max') or '?'} 次尝试）"
    return head


def step_export(workdir, draft_name=None, resolution=None, require_cover=None, cover_image=None,
                export_dir=None, export_timeout_min=None, export_retries=None, write_cover=None,
                preset_profile=None, cover_any_image=False, reuse_edit=False):
    """导出 MP4。调用 .trae/skills/jianying-editor/examples/robust_auto_export.py。
    其 CLI: robust_auto_export.py <draft_name> <output_path> [--move] [--retries N] [--resolution X]

    require_cover=None 表示自动推断：草稿里存在 draft_cover.jpg（本步终检后按
    init_draft 存的 _cover_plan.json 写入：上传图 / 剧目录图 / 首集抽帧）才强制校验
    封面；write_cover=False 或无计划时不写封面，只校验 mp4。
    剪映 5.9 导出不再自动落 `<剧名>-封面.jpg`，所以有草稿封面时用 draft_cover.jpg 补位，
    避免「视频完整导出却因缺封面判失败」。
    """
    import subprocess
    t0 = time.time()
    auto_cover = require_cover is None
    if require_cover is None:
        require_cover = bool(cover_image)

    if not export_lock.acquire(owner='pipeline_ui export'):
        dprint("  ⚠️ 全局导出锁被占用，取消本次导出")
        return {'ok': False, 'duration_s': round(time.time()-t0, 1), 'error': 'export_lock_busy'}
    proc = None

    def _cleanup_export_process():
        """返回 (首个清理中断, 包装进程已停止)；中断时也继续尝试后续清理。"""
        if proc is None:
            return None, True
        cleanup_error = None
        try:
            if proc.poll() is not None:
                return None, True
        except Exception as e:
            dprint(f"  [warn] 读取导出进程状态失败，按仍在运行清理: {e}")
        except BaseException as e:
            cleanup_error = e
        try:
            JyInstance().kill()
        except Exception as e:
            dprint(f"  [warn] 停止剪映失败: {e}")
        except BaseException as e:
            if cleanup_error is None:
                cleanup_error = e
        try:
            proc.kill()
        except Exception as e:
            dprint(f"  [warn] 终止导出包装进程失败: {e}")
        except BaseException as e:
            if cleanup_error is None:
                cleanup_error = e
        try:
            proc.communicate()
        except Exception as e:
            dprint(f"  [warn] 回收导出包装进程失败: {e}")
        except BaseException as e:
            if cleanup_error is None:
                cleanup_error = e
        try:
            stopped = proc.poll() is not None
        except Exception as e:
            dprint(f"  [warn] 无法确认导出包装进程已停止，保留导出锁: {e}")
            stopped = False
        except BaseException as e:
            if cleanup_error is None:
                cleanup_error = e
            stopped = False
        return cleanup_error, stopped

    try:
        export_script = os.path.join(
            _ROOT, '.trae', 'skills', 'jianying-editor', 'examples', 'robust_auto_export.py'
        )
        if not os.path.exists(export_script):
            dprint(f"  ⚠️ 找不到 {export_script}，导出失败")
            return {'ok': False, 'duration_s': round(time.time()-t0, 1), 'error': 'script_not_found'}

        if not draft_name:
            try:
                from ui_recognize_translate import _active_draft_name
                draft_name = _active_draft_name()
            except Exception:
                draft_name = None
        if not draft_name:
            return {'ok': False, 'duration_s': round(time.time()-t0, 1), 'error': 'no_draft_name'}

        # ── 终检后、导出前：真正写封面（消费 init_draft 存的 _cover_plan.json）──
        # write_cover=False 或无计划时跳过，草稿不带封面，下面自动推断 require_cover=False。
        if cover_writing_enabled(write_cover):
            # 任务启动时无封面、运行期间才生成 → 重扫剧目录覆盖计划，避免走抽帧兜底
            _rescan_series_cover(workdir, draft_name, cover_any_image, preset_profile)
        _consume_cover_plan(workdir, draft_name, write_cover)

        # 自动推断：草稿里有 draft_cover.jpg（上传封面或抽帧兜底）才要求产物必须带封面
        if auto_cover and not require_cover:
            try:
                from ui_recognize_translate import DRAFT_ROOT as _dr
                if os.path.isfile(os.path.join(_dr, draft_name, 'draft_cover.jpg')):
                    require_cover = True
            except Exception:
                pass

        os.makedirs(workdir, exist_ok=True)
        if export_dir:
            from export_config import export_mp4_path
            output_path = export_mp4_path(draft_name, export_dir)
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
        else:
            output_path = os.path.join(os.path.abspath(workdir), f'{draft_name}.mp4')

        # 草稿时长：传给导出脚本做「成品不得短于草稿 2s」的校验
        expected_s = None
        try:
            from ui_recognize_translate import DRAFT_ROOT
            with open(os.path.join(DRAFT_ROOT, draft_name, 'draft_content.json'), encoding='utf-8') as f:
                expected_s = round(float(json.load(f).get('duration') or 0) / 1e6, 2) or None
        except Exception as e:
            dprint(f"  [warn] 读草稿时长失败，导出不做时长校验: {e}")

        cmd = [sys.executable, export_script, draft_name, output_path, '--move']
        if reuse_edit:
            cmd += ['--reuse-edit']
        if export_dir:
            cmd += ['--fallback-dir', export_dir]
        if export_retries is not None:
            cmd += ['--retries', str(export_retries)]
        if expected_s:
            cmd += ['--expect-duration', str(expected_s)]
        if resolution:
            cmd += ['--resolution', resolution]
        if not require_cover:
            # 本次没有自定义封面：显式声明"不校验封面"，不靠文件存在性猜
            cmd += ['--no-cover']
            dprint("  导出三件套口径：本次无自定义封面 → 只校验 mp4 + progress（封面缺失仅记录）")
        else:
            # 有自定义封面：剪映 5.9 不再自动落 <剧名>-封面.jpg，用草稿封面补位后再过门禁
            try:
                from ui_recognize_translate import DRAFT_ROOT as _draft_root
                draft_cover = os.path.join(_draft_root, draft_name, 'draft_cover.jpg')
            except Exception:
                draft_cover = None
            if draft_cover and os.path.isfile(draft_cover):
                cmd += ['--cover-fallback-image', draft_cover]
                dprint(f"  封面补位来源：{draft_cover}")
        # 停滞检测（与 batch 统一）：有进展就不杀，不再按总时长硬截断。
        # export_timeout_min 语义统一为「零进展窗口下限」，不再兼作总时长上限
        # （旧逻辑的 max(显式, 自适应) 总时长 cap 会误杀慢机器上的正常导出）。
        stall_s = max(_EXPORT_STALL_MIN_S,
                      float(export_timeout_min) * 60
                      if export_timeout_min is not None else 0.0)
        dprint(f"  导出草稿「{draft_name}」→ {output_path}（时长 {expected_s}s，"
               f"分辨率 {resolution or '沿用剪映当前值'}，导出后搬回 workdir，"
               f"停滞窗口 {stall_s/60:g}min：有进展就不杀）")

        try:
            # 清理上一轮导出残留（否则首读体积=旧产物，会骗过「已写盘」看门狗、干扰进度判读）
            _tmp_root = os.path.join(os.environ.get('USERPROFILE', ''),
                                     'Videos', '.__jianying_export_temp_folder__')
            if os.path.isdir(_tmp_root):
                import shutil
                shutil.rmtree(_tmp_root, ignore_errors=True)
                dprint("  已清理导出临时目录残留")
            # 同理删除旧成品（同路径上轮产物会污染体积读数）
            try:
                if os.path.exists(output_path):
                    os.remove(output_path)
                    dprint("  已删除旧成品文件")
            except OSError:
                pass

            # 导出子进程 stdout/stderr 单独落盘（行缓冲 + 子进程无缓冲），不再只留在内存
            _log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
            os.makedirs(_log_dir, exist_ok=True)
            _export_log = os.path.join(
                _log_dir, 'export_child_%s.log' % time.strftime('%Y%m%d_%H%M%S'))
            _child_env = hidden_child_env()
            _child_env['PYTHONUNBUFFERED'] = '1'
            _log_fh = open(_export_log, 'w', encoding='utf-8', buffering=1)
            dprint(f"  导出子进程日志: {_export_log}")
            proc = subprocess.Popen(
                cmd,
                stdout=_log_fh, stderr=subprocess.STDOUT, text=True,
                encoding='utf-8', errors='replace',
                stdin=subprocess.DEVNULL,   # 避免脚本失败路径 input() 在无 tty 时 EOFError
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                env=_child_env,
            )

            # 进度读子进程心跳：运行中写 <导出根>/<草稿>.progress.json（完成才挪进成品目录）
            _bundle_dir = os.path.dirname(output_path)
            _progress_json = os.path.join(
                os.path.dirname(_bundle_dir),
                os.path.basename(_bundle_dir) + '.progress.json')

            def _read_export_progress():
                try:
                    with open(_progress_json, encoding='utf-8') as f:
                        return json.load(f) or {}
                except (OSError, ValueError):
                    return {}

            # 有进展就不杀：轮询产物指标，连续 stall_s 秒零进展才判负。
            prev_metrics = {}
            last_change = time.time()
            last_report = 0.0
            _cleanup_logged = False
            while True:
                if proc.poll() is not None:
                    break
                _prog = _read_export_progress()
                # 导出已完成（progress.json done=True）但子进程仍在收尾（关剪映，走 UIA，
                # 当前桌面 UIA 退化时可达数十秒）。robust_auto_export 的 stdout 被重定向
                # 到 export_child_*.log，不进本进程 stdout，所以这段时间 Console 的
                # last_line 会停在导出完成前、前端看似卡住——补一条收尾提示（只打一次）。
                if (not _cleanup_logged and _prog.get('done')
                        and proc.poll() is None):
                    _cleanup_logged = True
                    dprint("  导出完成，正在收尾：关闭剪映（UIA 操作，可能耗时数十秒）…")
                cur = _export_stall_metrics(_prog, output_path)
                if any(prev_metrics.get(k) != cur[k] for k in cur):
                    last_change = time.time()
                prev_metrics = cur
                idle = time.time() - last_change
                if idle >= stall_s:
                    dprint(f"[6] 导出 MP4 ❌ 停滞 {idle/60:.1f}min 零进展"
                           f"（窗口 {stall_s/60:g}min）→ 判卡死")
                    return {'ok': False, 'duration_s': round(time.time()-t0, 1),
                            'error': f'export_stall_{int(stall_s)}s',
                            'inputs': {'cmd': cmd}}
                now = time.time()
                if now - last_report >= 30:
                    last_report = now
                    dprint(_export_progress_text(_read_export_progress(), now - t0))
                time.sleep(_EXPORT_STALL_POLL_S)

            try:
                _log_fh.close()
            except Exception:
                pass
            try:
                out = open(_export_log, encoding='utf-8', errors='replace').read()
            except OSError:
                out = ''
            err = ''
            elapsed = time.time() - t0
            if proc.returncode == 0:
                dprint(f"[6] 导出 MP4 ✅  耗时 {elapsed:.1f}s")
                return {'ok': True, 'duration_s': round(elapsed, 1), 'error': None,
                        'inputs': {'cmd': cmd}}
            else:
                dprint(f"[6] 导出 MP4 ❌  返回码 {proc.returncode}")
                # 门禁结论打在 stdout（如「导出后校验未通过: 缺 封面」），只看 stderr
                # 会拿到空错误、failure_class 落 unknown —— 两条流都要回传。
                dprint(f"  stdout(尾): {(out or '')[-800:]}")
                dprint(f"  stderr: {(err or '')[-500:]}")
                detail = '\n'.join(x for x in ((out or '').strip(), (err or '').strip()) if x)
                return {'ok': False, 'duration_s': round(elapsed, 1),
                        'error': detail[-800:] or f'export 子进程返回码 {proc.returncode}',
                        'inputs': {'cmd': cmd}}
        except Exception as e:
            elapsed = time.time() - t0
            dprint(f"[6] 导出 MP4 ❌  异常: {e}")
            return {'ok': False, 'duration_s': round(elapsed, 1), 'error': str(e),
                    'inputs': {'cmd': cmd}}
    finally:
        cleanup_error, stopped = _cleanup_export_process()
        if stopped:
            export_lock.release()
        if cleanup_error is not None:
            raise cleanup_error


STEP_IMPL = {
    'precheck': step_precheck,
    'init_draft': step_init_draft,
    'presets': step_presets,
    'cut_timeline': step_cut_timeline,
    'vocal_separate': step_vocal_separate,
    'recognize_translate': step_recognize_translate,
    'finalize': step_finalize,
    'export': step_export,
}


def _export_extra_profiles(base_draft, profiles, cover_fallback="abort",
                           version_covers=None, do_export=True, export_dir=None,
                           export_timeout_min=None, export_retries=None):
    """多账号：复用已剪好的草稿，只换预设层生成独立草稿并串行导出。

    不重跑任何 UI 步骤（ASR/翻译/人声分离只做一次），走 `rebase_presets.py`
    的「复制 → 剥离旧预设层 → 合入新组预设 → 导出」链路，与标准串流同源。
    version_covers={组名: 图片路径} 时逐组显式指定封面；do_export=False 只建版本草稿不导出。
    打印的行格式与控制台多账号识别正则保持一致：
      `串行导出 i/n: <草稿> → <成品>`
      `克隆账号预设草稿失败（<组>）: ...`
      `以下账号草稿导出失败: ...`
    """
    import subprocess
    from export_config import export_mp4_path, preset_profile_name

    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(repo, "pipeline", "rebase_presets.py")
    if not os.path.isfile(script):
        dprint(f"  ⚠️ 找不到 {script}，跳过多预设导出")
        return False
    covers = version_covers or {}
    total = len(profiles) + 1
    failed = []
    for i, prof in enumerate(profiles, start=2):
        suffix = preset_profile_name(prof) or "copy"
        new_draft = f"{base_draft}_{suffix}"
        try:
            out = export_mp4_path(new_draft, export_dir or None)
        except Exception:
            out = ""
        cmd = [sys.executable, script, base_draft, "--profile", prof, "--overwrite"]
        if do_export:
            cmd += ["--export"]
            if export_dir:
                cmd += ["--export-dir", export_dir]
            if export_timeout_min is not None:
                cmd += ["--export-timeout", str(export_timeout_min)]
            if export_retries is not None:
                cmd += ["--retries", str(export_retries)]
        if cover_fallback == "source":
            cmd += ["--cover-fallback", "source"]
        cover = covers.get(preset_profile_name(prof)) or covers.get(prof)
        if cover:
            cmd += ["--cover-image", cover]
        dprint(f"\n👥 {'串行导出' if do_export else '建版本草稿'} {i}/{total}: "
               f"{new_draft} → {out if do_export else '(不导出)'}")
        try:
            rc = subprocess.run(cmd, cwd=repo).returncode
        except Exception as e:
            dprint(f"  ❌ 克隆账号预设草稿失败（{prof}）: {e}")
            failed.append(new_draft)
            continue
        if rc != 0:
            dprint(f"  ❌ 克隆账号预设草稿失败（{prof}）: exit={rc}")
            failed.append(new_draft)
            if rc == 3:
                dprint("⛔ 上次导出清理未确认，停止后续版本，避免导出重叠")
                dprint("以下账号草稿导出失败: " + "、".join(failed))
                return False
        else:
            dprint(f"  ✅ {'账号成品就绪' if do_export else '版本草稿就绪'}: {new_draft}")
    if failed:
        dprint("以下账号草稿导出失败: " + "、".join(failed))
        return False
    return True


def _parse_version_covers(values, known_profiles, flag="--version-cover"):
    """解析逐版本封面：<预设组>=<图片路径>（可多次）。只接受 extra-profiles 中的组。

    首组封面仍用 --cover-image；组名拼错/路径为空/重复指定直接报错。
    """
    from export_config import preset_profile_name

    covers = {}
    if not values:
        return covers
    known = [preset_profile_name(p) for p in (known_profiles or [])]
    for raw in values:
        text = str(raw or "").strip()
        if "=" not in text:
            raise ValueError(f"{flag} 需要 <预设组>=<图片路径>，收到: {text!r}")
        name, path = text.split("=", 1)
        prof = preset_profile_name(name)
        path = path.strip()
        if not prof:
            raise ValueError(f"{flag} 缺少预设组名: {text!r}")
        if not path:
            raise ValueError(f"{flag} 缺少图片路径: {text!r}")
        if prof not in known:
            raise ValueError(
                f"{flag} 的组 {prof!r} 不在 --extra-profiles 中"
                f"（{', '.join(known) or '未指定'}）；首组封面请用 --cover-image")
        if prof in covers:
            raise ValueError(f"{flag} 重复指定组 {prof!r}")
        covers[prof] = path
    return covers


def step_kwargs(step_key, workdir, vocal_mode, draft_name, video_dir, cut_s=None,
                video_limit=None, video_range=None, normalize=False, export_resolution=None,
                preset_profile=None, cover_image=None, cover_any_image=False,
                export_dir=None, export_timeout_min=None, export_retries=None,
                subtitle_align=True, write_cover=None):
    """每个步骤的实参（调度统一 impl(**kw)）。"""
    if step_key == 'init_draft':
        return {'workdir': workdir, 'draft_name': draft_name, 'video_dir': video_dir,
                'video_limit': video_limit, 'video_range': video_range,
                'cut_s': cut_s, 'normalize': normalize, 'preset_profile': preset_profile,
                'cover_image': cover_image, 'cover_any_image': cover_any_image,
                'write_cover': write_cover}
    if step_key == 'vocal_separate':
        return {'workdir': workdir, 'vocal_mode': vocal_mode, 'draft_name': draft_name}
    if step_key == 'recognize_translate':
        # draft_name 供"成轨结构异常自愈"定位草稿（找不到时回落 state.json / 活动草稿）
        return {'workdir': workdir, 'draft_name': draft_name}
    if step_key == 'cut_timeline':
        return {'workdir': workdir, 'cut_s': cut_s}
    if step_key == 'export':
        return {'workdir': workdir, 'draft_name': draft_name, 'resolution': export_resolution,
                'cover_image': cover_image, 'export_dir': export_dir,
                'export_timeout_min': export_timeout_min, 'export_retries': export_retries,
                'write_cover': write_cover, 'preset_profile': preset_profile,
                'cover_any_image': cover_any_image}
    if step_key == 'finalize':
        return {'workdir': workdir, 'subtitle_align': subtitle_align}
    return {'workdir': workdir}


def resolve_export_dir(export_dir=None):
    """成品落点：显式传入优先，留空回落到 presets.json 的 export_dir。

    与「仅导出」同一约定（<export_dir>/<草稿名>/<草稿名>.mp4）。配置读不到时
    返回 None，由 step_export 落 workdir 并打警告，不静默改到别的盘。
    """
    if export_dir:
        return export_dir
    try:
        from export_config import get_export_dir
        return get_export_dir()
    except Exception as e:
        dprint(f"  [warn] 未读到 presets.json export_dir，成品落 workdir: {e}")
        return None


# ================= 主流程 =================
def _parse_only(only):
    """--only 多值解析（S1-4）：支持逗号分隔（--only a,b）与多次传入（--only a --only b）。
    返回去重后的 step_key 列表；非法名抛 ValueError 并列出合法值。"""
    if not only:
        return []
    items = only if isinstance(only, (list, tuple)) else [only]
    out = []
    for it in items:
        for k in str(it).split(','):
            k = k.strip()
            if k and k not in out:
                out.append(k)
    valid = [k for k, _l, _f in STEP_ORDER]
    bad = [k for k in out if k not in valid]
    if bad:
        raise ValueError(f'--only 未知步骤: {bad}；合法值: {valid}')
    return out


def run_pipeline_ui(workdir: str,
                    only: str = None,
                    from_step: str = None,
                    resume: bool = False,
                    skip: list = None,
                    vocal_mode: str = 'none',
                    draft_name: str = None,
                    video_dir: str = None,
                    cut_s: float = None,
                    cover_image: str = None,
                    cover_any_image: bool = False,
                    video_limit: int = None,
                    video_range: str = None,
                    normalize: bool = False,
                    screen_policy: str = 'primary',
                    preset_profile: str = None,
                    extra_profiles: list = None,
                    cover_fallback: str = 'abort',
                    export_resolution: str = None,
                    version_covers: dict = None,
                    export_dir: str = None,
                    export_timeout_min: float = None,
                    export_retries: int = None,
                    subtitle_align: bool = True,
                    write_cover=None):
    """
    执行纯 UI 自动化 pipeline。

    Args:
        workdir: 工作目录（存放截图、耗时统计、状态文件）
        only: 只跑这一个步骤
        from_step: 从这个步骤开始跑（跳过前面的）
        resume: 断点续跑（从 state.json 里已完成的步骤之后开始）
        skip: 要跳过的步骤名列表
    """
    os.makedirs(workdir, exist_ok=True)
    skip = set(skip or [])
    export_dir = resolve_export_dir(export_dir)

    # 本次任务的明确草稿名随状态落盘；断点续跑未重复传参时沿用原值。
    prior_state = load_state(workdir)
    draft_name = draft_name or prior_state.get('draft_name')
    if draft_name:
        save_state(workdir, prior_state.get('completed', []), draft_name=draft_name)

    # 登记产物到 cleanup_manifest.json：清理时按创建时的 scope 判定，不靠命名猜。
    try:
        from cleanup import manifest as _cm
        common = {"run_id": os.path.basename(os.path.abspath(workdir)),
                  "draft": draft_name or "", "series_dir": video_dir or ""}
        _cm.record(workdir, _state_path(workdir), "state", "断点续跑状态", **common)
        _cm.record(workdir, _timings_path(workdir), "intermediate", "阶段耗时", **common)
        if draft_name:
            if export_dir:
                from export_config import export_mp4_path
                artifact_path = export_mp4_path(draft_name, export_dir)
            else:
                artifact_path = os.path.join(workdir, f"{draft_name}.mp4")
            _cm.record(workdir, artifact_path, "artifact", "UI 导出成品", **common)
            # 草稿也要登记，否则「连草稿清理」永远找不到归属条目，
            # 只能清掉几 MB 中间文件而把几 GB 草稿留在剪映草稿箱。
            try:
                from ui_recognize_translate import DRAFT_ROOT as _droot
                _dp = os.path.join(_droot, draft_name)
            except Exception:
                _dp = None
            if _dp and os.path.isdir(_dp):
                _cm.record(workdir, _dp, "draft", "UI 剪映草稿",
                           owner={"kind": "draft", "ref": common["run_id"]},
                           **common)
    except Exception:
        pass  # 登记失败不影响主流程

    # S3-A2：窗口放置策略（必须在任何 connect_jianying 之前设置）
    from ui_core import set_screen_policy
    set_screen_policy(screen_policy)

    # 断点续跑
    completed = []
    if resume:
        state = load_state(workdir)
        completed = state.get('completed', [])
        dprint(f"🔄 断点续跑: 已完成 = {completed}")

    # 决定要跑哪些步骤
    if only:
        wanted = set(_parse_only(only))   # S1-4：逗号/多次传入的多值列表
        to_run = [(k, l, f) for k, l, f in STEP_ORDER if k in wanted]
    elif from_step:
        started = False
        to_run = []
        for k, l, f in STEP_ORDER:
            if k == from_step:
                started = True
            if started:
                to_run.append((k, l, f))
    else:
        to_run = list(STEP_ORDER)

    # 过滤断点续跑中已完成的
    to_run = [(k, l, f) for k, l, f in to_run if k not in completed]
    # 过滤 skip
    to_run = [(k, l, f) for k, l, f in to_run if k not in skip]

    dprint(f"\n{'='*60}")
    dprint(f"🚀 pipeline_ui 启动")
    dprint(f"  工作目录: {workdir}")
    dprint(f"  入参: vocal_mode={vocal_mode} skip={sorted(skip)} only={only} "
           f"from_step={from_step} resume={resume}")
    dprint(f"        draft_name={draft_name or '(默认 init_draft 配置)'} "
           f"video_dir={video_dir or '(默认)'} cut_s={cut_s} limit={video_limit} "
           f"range={video_range or '(未指定)'}")
    dprint(f"        normalize={normalize} screen_policy={screen_policy} "
           f"export_resolution={export_resolution or '(未指定)'}")
    dprint(f"  待跑步骤: {[k for k,_,_ in to_run]}")
    dprint(f"{'='*60}\n")

    # 确保剪映窗口就绪（[P] 只查 JSON、[0] 初始化草稿会自行打开，允许无窗口）
    dprint("检查剪映窗口...")
    win, page = connect_jianying()
    ui_calibration.set_current_win(win)
    if not win:
        if any(k in ('precheck', 'init_draft') for k, _, _ in to_run):
            dprint("  ⚠️ 未找到剪映窗口，交给 [P]/[0] 处理")
        else:
            dprint("❌ 未找到剪映窗口，请先启动剪映并打开草稿")
            return False
    else:
        dprint(f"  ✅ 剪映窗口就绪 (page={page})")

    overall_t0 = time.time()
    all_ok = True

    from ui_core import (op_stage, stage_timeline, PipelineBudget, op_event,
                         describe_error, JianyingError)
    # 层级预算：总上限 6h（防无限挂）+ 每 step 用它自己的动态超时做子预算；
    # teardown 独立 15s——即使某 step 超时，收尾清理仍能跑。
    _budget = PipelineBudget(total_s=21600, teardown_s=15)
    dprint(f"  预算: {_budget}")
    # 阶段划分（用户定义）：1 生成草稿（含预设+时间线裁剪）→ 2 UI初始化 → 3 人声分离
    # → 4 识别中文字幕+翻译 → 5 分离音频 → 6 草稿最终形态 → 7 终检 → 8 导出
    # 2/3 由 run_vocal_separate 内部打标；5/6/7 由 run_extract_audio / run_verify 打标
    _STEP_STAGE = {'init_draft': '1 生成草稿（包含预设+时间线裁剪）',
                   'recognize_translate': '4 识别中文字幕+翻译',
                   'export': '8 导出'}

    for step_key, step_label, _ in to_run:
        # 总预算耗尽 → 不再硬跑剩余步骤（e2e AttemptBudget 语义）
        if _budget.expired():
            dprint(f"  ⏰ 总预算已耗尽（已跑 {_budget.elapsed():.0f}s），跳过剩余步骤: "
                   f"{[k for k, _, _ in to_run]}")
            all_ok = False
            break
        _st = _STEP_STAGE.get(step_key)
        if _st:
            op_stage(_st)
        dprint(f"\n{'─'*50}")
        dprint(f"▶️ 执行 {step_label}")
        dprint(f"{'─'*50}")

        impl = STEP_IMPL.get(step_key)
        if not impl:
            dprint(f"  ⚠️ 步骤 {step_key} 无实现，跳过")
            continue

        step_t0 = time.time()
        kw = step_kwargs(step_key, workdir, vocal_mode, draft_name, video_dir, cut_s,
                         video_limit, video_range, normalize, export_resolution,
                         preset_profile=preset_profile, cover_image=cover_image,
                         cover_any_image=cover_any_image, export_dir=export_dir,
                         export_timeout_min=export_timeout_min, export_retries=export_retries,
                         subtitle_align=subtitle_align, write_cover=write_cover)
        ui_calibration.take_trace()          # 清掉轨迹；UI 入参由准入测试记录落盘
        try:
            # step 子预算：用动态超时（准入基线×草稿时长×130%）；
            # 导出已改为「停滞检测、无总时长上限」，故不再套 step 子预算（只受总预算约束）。
            # 旧逻辑用 export_timeout_min×60 作 export 子预算，与实际等待口径不一致。
            try:
                _step_max = (None if step_key == 'export'
                             else _step_timeout(step_key, _draft_duration_s()))
            except Exception:
                _step_max = None
            if _step_max:
                dprint(f"  子预算: ≤{_step_max}s")
                with _budget.capped(_step_max):
                    result = impl(**kw)
            else:
                result = impl(**kw)
        except Exception as e:
            elapsed = time.time() - step_t0
            dprint(f"  ❌ {step_label} 异常: {describe_error(e)}")
            traceback.print_exc()
            op_event('step', step_label, status='fail',
                     duration_ms=elapsed * 1000,
                     code=getattr(e, 'code', type(e).__name__),
                     retryable=getattr(e, 'retryable', None),
                     error=str(e)[:300])
            result = {'ok': False, 'duration_s': round(elapsed, 1), 'error': str(e)}

        # 各阶段独立输出操作时间线并清空，避免上一阶段的操作混入下一阶段
        # （之前 [3] 人声分离的操作会累积到 [4] 识别结束才一起 dump，标题错位）
        op_timeline(step_label, wall_t0=step_t0)
        take_op_marks()

        # 记录耗时 + 调用函数
        append_timing(workdir, step_key, step_label, result, impl=impl.__name__)

        # 断点续跑状态；init_draft 返回的是实际发布并打开的草稿名。
        if result.get('ok'):
            if step_key == 'init_draft' and result.get('draft_name'):
                draft_name = result['draft_name']
            completed.append(step_key)
            save_state(workdir, completed, draft_name=draft_name)
        else:
            dprint(f"\n  ❌ {step_label} 失败，停止 pipeline")
            _save_fail_shot(step_key)
            all_ok = False
            break

    total_elapsed = time.time() - overall_t0
    # 多账号：首组已剪好并导出，其余只换预设层串行导出（不重跑 ASR/翻译/人声分离）。
    # 跳过导出时（--no-export）仍建版本草稿，只是不产物 mp4。
    _export_skipped = 'export' in skip
    if all_ok and extra_profiles and ('export' in completed or _export_skipped):
        if not draft_name:
            dprint("  ⚠️ 未传 --draft-name，无法推导多预设草稿名，跳过多预设处理")
        else:
            dprint(f"\n👥 多账号预设：{', '.join(extra_profiles)}（复用首组草稿，只换预设层）")
            all_ok = _export_extra_profiles(
                draft_name, extra_profiles, cover_fallback,
                version_covers=version_covers, do_export=not _export_skipped,
                export_dir=export_dir, export_timeout_min=export_timeout_min,
                export_retries=export_retries)
    dprint(f"\n{'='*60}")
    dprint(f"🏁 pipeline_ui {'✅全部完成' if all_ok else '⚠️部分失败'}")
    dprint(f"  总耗时 {total_elapsed:.1f}s  ({total_elapsed/60:.1f}min)")
    dprint(f"  耗时明细 → {_timings_path(workdir)}")
    dprint(f"{'='*60}")

    stage_timeline()
    return all_ok


def _power_keepalive(on: bool) -> bool:
    """防睡眠：on=True 置 ES_CONTINUOUS|SYSTEM_REQUIRED|DISPLAY_REQUIRED，
    on=False 恢复 ES_CONTINUOUS。只影响本进程，不改系统电源设置；失败只告警不致命。"""
    es_continuous = 0x80000000
    es_system_required = 0x00000001
    es_display_required = 0x00000002
    flags = (es_continuous | es_system_required | es_display_required) if on else es_continuous
    try:
        import ctypes
        r = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        print(f'[power] 防睡眠{"已启用" if on else "已恢复"}'
              f'（SetThreadExecutionState(0x{flags:08X}) → {r}）', flush=True)
        return bool(r)
    except Exception as e:
        print(f'[power] 防睡眠{"启用" if on else "恢复"}失败（WARN，不阻断）: {e}', flush=True)
        return False


def _save_fail_shot(step_key):
    """阶段失败瞬间截屏存证（只读，不改变流程、不抛异常）。

    失败后剪映往往马上被重启或关窗，现场消失就再也无法定位。
    必须走纯 Win32 截图：失败时剪映常已卡死，UIA 会把取证本身也挂住
    （2026-12-15 事故：connect_jianying 阻塞导致失败收尾卡死）。
    """
    try:
        from ui_vocal_separate import save_evidence
        # 刻意不含「失败/异常/找不到」等词：这些行会被 runner 的失败原因提取器
        # 打分选中，截图提示不该冒充失败原因。
        save_evidence('stage_' + step_key)
    except Exception as e:
        dprint(f"  ⚠️ 现场截图未生成: {e}")


def main():
    from ui_core import install_timestamp_stdout
    install_timestamp_stdout()   # 所有 print 统一带墙钟毫秒前缀
    parser = argparse.ArgumentParser(description="纯 UI 自动化版剪映 pipeline")
    parser.add_argument('--workdir', default='workdir', help='工作目录')
    parser.add_argument('--only', action='append',
                        help='只跑指定步骤；支持逗号分隔多个（--only precheck,init_draft）'
                             '或多次传入（--only a --only b）')
    parser.add_argument('--from-step', dest='from_step', help='从这个步骤开始跑')
    parser.add_argument('--resume', action='store_true', help='断点续跑')
    parser.add_argument('--skip', nargs='*', default=[], help='跳过哪些步骤')
    parser.add_argument('--vocal-mode', default='none', choices=['none', 'vocal', 'background'],
                        help='人声分离模式：none=不选下拉（默认），vocal=仅保留人声，background=仅保留背景声')
    parser.add_argument('--export-resolution', default=None,
                        choices=['480P', '720P', '1080P', '2K', '4K'],
                        help='[8] 导出分辨率（默认 None=沿用剪映当前值）')
    parser.add_argument('--export-dir', default=None,
                        help='[8] 本作业成品导出根目录（默认 workdir / presets.json）')
    parser.add_argument('--export-timeout', dest='export_timeout_min', type=float, default=None,
                        metavar='分钟',
                        help='[8] 导出「零进展停滞窗口」分钟数下限（默认 35；'
                             '有进展就不杀，不按总时长限制）')
    parser.add_argument('--retries', dest='export_retries', type=int, default=None,
                        help='[8] 本作业导出重试次数（默认 exporter 内置值）')
    parser.add_argument('--no-watch', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--draft-name', default=None, help='[0] 初始化草稿的草稿名（默认取 init_draft 配置）')
    parser.add_argument('--video-dir', default=None, help='[0] 初始化草稿的视频目录（默认取 init_draft 配置）')
    parser.add_argument('--cut', dest='cut_s', type=float, default=None,
                        help='[2] 时间线裁剪起点（秒）；不传则不裁剪')
    parser.add_argument('--cover-image', dest='cover_image', default=None,
                        help='[0] 封面图片路径；不传则沿用剪映默认（首帧）')
    parser.add_argument('--cover-any-image', dest='cover_any_image', action='store_true',
                        help='[0] 封面兜底允许用剧目录任意图片（默认关闭：只认 cover_job 契约图 / '
                             '封面.*，无则抽帧）')
    parser.add_argument('--no-cover', dest='no_cover', action='store_true',
                        help='不写草稿封面（草稿不带 draft_cover.jpg / cover composition，'
                             '导出走剪映首帧缩略图）；等价于 presets.json write_cover=false')
    parser.add_argument('--profile', dest='preset_profile', default=None, metavar='A',
                        help='[0] 预设组名（presets.json 里的 presets_<组名>），多账号各用各的预设')
    parser.add_argument('--extra-profiles', dest='extra_profiles', default=None, metavar='B,C',
                        help='多账号：首组剪完后复用草稿、只换这些预设组再串行导出'
                             '（不重跑 UI 步骤）；逗号分隔')
    parser.add_argument('--limit', dest='video_limit', type=int, default=None,
                        help='[0] 取前 N 集；默认全部集数')
    parser.add_argument('--video-range', dest='video_range', default=None,
                        help="[0] 按集号选集（1-based，按文件名自然排序）：'5-15'=第5到15集；"
                             "'5'=单集；'5-'=第5集到末尾；'-10'=前10集；'1,3,5-8'=逗号组合")
    parser.add_argument('--screen-policy', default='primary',
                        choices=['primary', 'match-calibration', 'keep'],
                        help='窗口放置策略：primary=挪主屏（默认）；'
                             'match-calibration=挪到已有 calibration 的屏（无匹配回主屏）；'
                             'keep=不挪动（用窗口当前所在屏）')
    parser.add_argument('--normalize', dest='normalize', action='store_true',
                        help="[0] 强制逐集 HEVC→H.264 重编码（默认关闭：直接引用原始视频，"
                             "剪映 5.9 原生支持 HEVC，首次建稿从 ~85 分钟降到秒级）")
    parser.add_argument('--no-subtitle-align', dest='subtitle_align', action='store_false',
                        default=True,
                        help="[5] 关闭英文字幕位置对齐串流（默认开启：导出前把英文轨位置统一为串流标准）")
    parser.add_argument('--cover-fallback', dest='cover_fallback',
                        choices=['abort', 'source'], default='abort',
                        help='多账号换预设时组封面缺失的兜底：abort=抽帧/中止（默认），'
                             'source=复用源草稿封面')
    parser.add_argument('--no-export', action='store_true',
                        help='[8] 跳过导出（等于 --skip export）：只剪草稿不导出，'
                             '多账号时只建各版本草稿不产物 mp4')
    parser.add_argument('--version-cover', action='append', default=[], metavar='组=图片',
                        help='多账号逐版本封面：<预设组>=<图片路径>，可多次传入'
                             '（如 --version-cover b=D:\\covers\\b.png）；首组仍用 --cover-image')
    args = parser.parse_args()

    extra_profiles = [p.strip() for p in (args.extra_profiles or "").split(",") if p.strip()]
    version_covers = _parse_version_covers(args.version_cover, extra_profiles)
    if args.no_export:
        args.skip = list(args.skip or []) + ['export']
    if version_covers:
        print("🖼️ 逐版本封面: "
              + "；".join(f"{k} → {v}" for k, v in version_covers.items()))

    _power_keepalive(True)
    try:
        ok = run_pipeline_ui(
            workdir=args.workdir,
            only=args.only,
            from_step=args.from_step,
            resume=args.resume,
            skip=args.skip,
            vocal_mode=args.vocal_mode,
            draft_name=args.draft_name,
            video_dir=args.video_dir,
            cut_s=args.cut_s,
            cover_image=args.cover_image,
            cover_any_image=args.cover_any_image,
            video_limit=args.video_limit,
            video_range=args.video_range,
            normalize=args.normalize,
            subtitle_align=args.subtitle_align,
            screen_policy=args.screen_policy,
            preset_profile=args.preset_profile,
            extra_profiles=extra_profiles,
            cover_fallback=args.cover_fallback,
            export_resolution=args.export_resolution,
            version_covers=version_covers,
            export_dir=args.export_dir,
            export_timeout_min=args.export_timeout_min,
            export_retries=args.export_retries,
            write_cover=not args.no_cover,
        )
    finally:
        _power_keepalive(False)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
