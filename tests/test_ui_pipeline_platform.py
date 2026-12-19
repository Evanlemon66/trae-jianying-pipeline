# -*- coding: utf-8 -*-
"""UI 平台边界回归测试；全部使用静态检查或内存替身。"""
import ast
import importlib
import json
import os
import sys
import types

import numpy as np
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_UI_DIR = os.path.join(_ROOT, 'pipeline_ui')
if _UI_DIR not in sys.path:
    sys.path.insert(0, _UI_DIR)

import ocr_locate  # noqa: E402
import ui_calibration  # noqa: E402
import ui_core  # noqa: E402


def _has_no_window_flag(node):
    # 启动参数已收口到 ui_core._launch_flags()：Popen 侧只引用这个函数，
    # 具体标志位由下面的功能测试覆盖（必须含 CREATE_NO_WINDOW）。
    # 模块内常量（_NO_WINDOW / NO_WINDOW）也在白名单，其定义另有静态校验。
    if isinstance(node, ast.Name) and node.id in ('_NO_WINDOW', 'NO_WINDOW'):
        return True
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ('_launch_flags', 'launch_flags')):
        return True
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == 'getattr' and len(node.args) == 3):
        return False
    owner, name, default = node.args
    return (isinstance(owner, ast.Name) and owner.id == 'subprocess'
            and isinstance(name, ast.Constant) and name.value == 'CREATE_NO_WINDOW'
            and isinstance(default, ast.Constant) and default.value == 0)


def test_launch_flags_hide_window_and_detach_job():
    """剪映启动：隐藏控制台；默认脱离作业，回退模式不脱离。"""
    import subprocess
    assert ui_core._launch_flags() & getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    assert ui_core._launch_flags() & ui_core._BREAKAWAY_FROM_JOB
    assert not (ui_core._launch_flags(breakaway=False) & ui_core._BREAKAWAY_FROM_JOB)
    assert ui_core._launch_flags(breakaway=False) & getattr(subprocess, 'CREATE_NO_WINDOW', 0)


@pytest.mark.parametrize(('relative_path', 'command'), [
    ('lib/jianying_launch.py', 'Popen'),
    ('lib/jianying_proc.py', 'tasklist'),
])
def test_subprocess_calls_explicitly_hide_windows(relative_path, command):
    with open(os.path.join(_ROOT, relative_path), encoding='utf-8') as f:
        tree = ast.parse(f.read())
    calls = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'subprocess'):
            continue
        if command == 'Popen' and node.func.attr == 'Popen':
            calls.append(node)
        elif node.func.attr == 'run' and node.args and isinstance(node.args[0], ast.List):
            argv = node.args[0].elts
            if argv and isinstance(argv[0], ast.Constant) and argv[0].value == command:
                calls.append(node)
    assert len(calls) == 1
    flags = [kw.value for kw in calls[0].keywords if kw.arg == 'creationflags']
    assert len(flags) == 1 and _has_no_window_flag(flags[0])


def test_taskkill_has_single_entry():
    """结束剪映（按镜像名 /IM）的 taskkill 只允许出现在 lib/jianying_proc.py。

    cover_watch 里按 /PID 杀自己的导出子进程不属于剪映进程收尾，不在此约束内。
    """
    allowed = os.path.join('lib', 'jianying_proc.py')
    offenders = []
    for dirpath, dirnames, filenames in os.walk(_ROOT):
        dirnames[:] = [d for d in dirnames
                       if d not in {'.git', '__pycache__', '.venv', 'node_modules'}]
        for fn in filenames:
            if not fn.endswith('.py'):
                continue
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, _ROOT)
            if rel == allowed:
                continue
            try:
                with open(path, encoding='utf-8', errors='ignore') as f:
                    tree = ast.parse(f.read())
            except (OSError, SyntaxError):
                continue
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == 'subprocess'
                        and node.func.attr in ('run', 'call', 'check_output', 'Popen')):
                    continue
                texts = []
                for a in list(node.args) + [kw.value for kw in node.keywords]:
                    if isinstance(a, ast.List):
                        texts += [e.value for e in a.elts
                                  if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if 'taskkill' in texts and (
                        '/IM' in texts or any('JianyingPro' in t for t in texts)):
                    offenders.append(rel)
    assert not offenders, f'taskkill 只允许出现在 {allowed}，发现: {sorted(set(offenders))}'


@pytest.mark.parametrize('rect', [
    (100, 200, 300, 400),       # 非零原点
    (-300, -100, -220, -40),    # 负原点
])
def test_ocr_window_converts_ltrb_and_clamps_region(monkeypatch, rect):
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    full = np.arange(height * width * 3, dtype=np.int32).reshape(height, width, 3)
    captured = []
    recognized = []

    monkeypatch.setattr(ocr_locate, 'get_window_rect', lambda _win: rect)

    def fake_capture(x, y, w, h):
        captured.append((x, y, w, h))
        return full

    def fake_ocr(img):
        recognized.append(img.copy())
        return [('目标', (10, 11), 0.9, (2, 3, 18, 19))]

    monkeypatch.setattr(ocr_locate, 'capture_region', fake_capture)
    monkeypatch.setattr(ocr_locate, 'ocr_image', fake_ocr)
    items = ocr_locate._ocr_window(object(), region=(-20, 5, 25, height + 20))

    assert captured == [(left, top, width, height)]
    assert np.array_equal(recognized[0], full[5:height, 0:25])
    assert items == [('目标', (left + 10, top + 16), 0.9,
                      (left + 2, top + 8, left + 18, top + 24))]


def test_panel_ratio_fallback_adds_window_left(monkeypatch):
    class EmptyWindow:
        ClassName = ''

        def GetChildren(self):
            return []

    monkeypatch.setattr(ui_core, 'get_window_rect',
                        lambda _win: (300, 50, 1300, 650))
    monkeypatch.setattr(ui_core, '_ctrl_rect', lambda _ctrl: None)

    def fake_get_param(_section, key):
        return {'fallback_ratio': [0.0, 0.425, 0.726],
                'combo_left_logical': 118}[key]

    monkeypatch.setattr(ui_calibration, 'get_param', fake_get_param)
    edges = ui_core.panel_edges(EmptyWindow(), s=1.0)

    assert edges['left_left'] == 300
    assert edges['left_right'] == 725
    assert edges['right_left'] == 1026
    assert edges['degraded'] is True


def _env(screen, dpi, name):
    return {'screen': screen, 'dpi_scale': dpi, 'jianying_version': '5.9',
            'jianying_dir': name, 'export_dir': name,
            'fullscreen_rect': [0, 0, *screen], 'rect_tolerance': 0}


def _complete_calibration(env):
    data = {'env': env}
    for section, fields in ui_calibration.REQUIRED_PARAMS.items():
        if section == 'env':
            continue
        sec = data.setdefault(section, {})
        for key, spec in fields.items():
            if spec == 'nonempty':
                sec[key] = 'value'
            elif isinstance(spec, int) and spec > 0:
                sec[key] = [0] * spec
            else:
                sec[key] = 0
    data['vocal_switch']['scroll_delta'] = -321
    return data


def test_secondary_monitor_env_is_used_for_all_calibration_checks(monkeypatch):
    primary = _env([1920, 1080], 1.0, 'primary')
    secondary = _env([3840, 2160], 1.5, 'secondary')
    selected_win = object()
    calibration = _complete_calibration(secondary)
    env_calls = []
    saved = []

    def fake_env_fingerprint(win=None):
        env_calls.append(win)
        return secondary if win is selected_win else primary

    monkeypatch.setattr(ui_calibration, '_CURRENT_WIN', selected_win)
    monkeypatch.setattr(ui_calibration, 'env_fingerprint', fake_env_fingerprint)
    monkeypatch.setattr(ui_calibration, 'load_calibration', lambda: calibration)
    monkeypatch.setattr(ui_calibration, 'save_calibration', lambda data: saved.append(data))

    assert ui_calibration.check_env_match(calibration) is True
    validated = ui_calibration.validate_calibration()
    assert validated['ok'], validated['errors']
    assert ui_calibration.get_param('vocal_switch', 'scroll_delta') == -321
    assert ui_calibration.update_param('audio_tab', 'coord', [900, 900]) is True
    assert saved == [calibration]
    assert env_calls == [selected_win, selected_win, selected_win, selected_win]


def test_open_draft_updates_current_window_to_new_editor(monkeypatch):
    import ui_nav

    home_win, edit_win = object(), object()
    connections = iter([(home_win, 'home'), (edit_win, 'edit')])
    selected = []
    clicked = []
    parent = types.SimpleNamespace(Click=lambda **_kwargs: None)
    ctrl = types.SimpleNamespace(
        GetParentControl=lambda: parent,
        # open_draft 走真实鼠标点击（_real_click_ctrl），控件必须能给出几何；
        # 同时把真实点击打桩，避免单测把鼠标真的点出去。
        BoundingRectangle=types.SimpleNamespace(left=10, top=10, right=110, bottom=60),
        ScrollIntoView=lambda: None,
    )

    def _conn(*_args, **_kwargs):
        # 进入编辑页之后仍会再连一次用于确认：耗尽后固定返回 edit，避免 StopIteration
        try:
            return next(connections)
        except StopIteration:
            return (edit_win, 'edit')

    monkeypatch.setattr(ui_nav, 'connect_jianying', _conn)
    monkeypatch.setattr(ui_nav, '_find_draft_ctrl_any', lambda _name: ctrl)
    monkeypatch.setattr(ui_nav, '_real_click_ctrl',
                        lambda target: clicked.append(target) or True)
    # open_draft 现在会在剪映未运行时自动冷启动拉起；单测必须钉住“已在运行”避免真的启动客户端
    monkeypatch.setattr(ui_nav, '_jianying_running', lambda: True)
    monkeypatch.setattr(ui_nav, 'op_mark', lambda *args: None)
    monkeypatch.setattr(ui_nav, 'dprint', lambda *args: None)
    monkeypatch.setattr(ui_nav.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ui_calibration, 'set_current_win', selected.append)

    ui_nav.open_draft('demo', timeout=1)

    assert selected == [edit_win]


_PIPELINE_STUB_NAMES = (
    'create_empty_draft', 'inject_videos_into_draft', 'merge_preset_into_draft',
    'publish_staged_draft', 'find_preset_by_name', 'save_draft', 'resolve_presets',
    'set_draft_cover', 'set_cover_composition', 'write_preset_manifest',
    # init_draft 的 import 清单 = 契约：缺一个就直接 ImportError（假模块没有 __file__，
    # 报错形如 "from 'pipeline' (unknown location)"）。新增导入必须同时补这里。
    'cover_writing_enabled', 'default_workdir_for_draft',
)


def _make_pipeline_stub(workdir):
    """init_draft 依赖的 pipeline 占位模块（不 import 真实 pipeline/不碰 UI）。"""
    stub = types.ModuleType('pipeline')
    for name in _PIPELINE_STUB_NAMES:
        setattr(stub, name, lambda *args, **kwargs: None)
    stub.DRAFT_ROOT = 'unused'
    stub.apply_draft_cover = lambda *a, **k: {"ok": True, "cover_image": None,
                                              "extracted_from": None}
    # 封面开关：本组用例只验证"计划怎么落盘"，默认按开处理
    stub.cover_writing_enabled = lambda explicit=None: True
    # 未显式传 workdir 时 init_draft 会往这里写 _cover_plan.json → 给 tmp 目录
    stub.default_workdir_for_draft = lambda _name: str(workdir)
    return stub


def test_empty_cut_track_is_blocked_before_save_or_publish(monkeypatch, tmp_path):
    pipeline = _make_pipeline_stub(tmp_path)
    monkeypatch.setitem(sys.modules, 'pipeline', pipeline)
    monkeypatch.delitem(sys.modules, 'init_draft', raising=False)
    module = importlib.import_module('init_draft')

    draft = {
        'duration': 10_000_000,
        'tracks': [
            {'type': 'video', 'segments': [
                {'target_timerange': {'start': 0, 'duration': 10_000_000}},
            ]},
            {'type': 'text', 'segments': []},
        ],
    }
    monkeypatch.setattr(module.glob, 'glob', lambda _pattern: [r'fake\第1集.mp4'])
    monkeypatch.setattr(module, 'create_empty_draft',
                        lambda *args, **kwargs: ('stage', 'content-path', draft))
    monkeypatch.setattr(module, 'inject_videos_into_draft',
                        lambda *args, **kwargs: [{'duration_us': 10_000_000}])
    monkeypatch.setattr(ui_core, 'op_stage', lambda *_args: None)
    def crop_main_track(current, _cut_us):
        current['tracks'][0]['segments'] = []
        current['tracks'][1]['segments'] = [
            {'target_timerange': {'start': 0, 'duration': 2_000_000}},
        ]
        return ['cut']

    def all_track_duration(current):
        return max(
            (segment['target_timerange']['start'] + segment['target_timerange']['duration']
             for track in current['tracks'] for segment in track['segments']),
            default=0,
        )

    pipeline.crop_before_us = crop_main_track
    pipeline.rebase_timeline = lambda _draft, _cut_us: 0
    pipeline.get_main_video_duration = all_track_duration

    def forbidden(*_args, **_kwargs):
        raise AssertionError('空轨不得保存或发布')

    monkeypatch.setattr(module, 'save_draft', forbidden)
    monkeypatch.setattr(module, 'publish_staged_draft', forbidden)
    result = module.init_draft(video_dir='fake', presets=[], video_limit=None,
                               cut_s=10, open_after=False)

    assert result['ok'] is False
    assert result['episodes'] == 1
    assert result['duration_s'] == 0.0
    assert '裁剪后主轨时长为 0' in result['error']
    assert '已取消保存和发布' in result['error']


def test_wmi_launch_reports_return_code(monkeypatch):
    """breakaway 被拒后走 WMI：ReturnValue=0 视为成功，其它码返回 False。"""
    import subprocess
    seen = {}

    def fake_run(argv, **_kwargs):
        seen['argv'] = argv
        return types.SimpleNamespace(stdout='0\n', stderr='')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    assert ui_core._wmi_launch(r'C:\fake\JianyingPro.exe') is True
    script = seen['argv'][-1]
    assert 'Invoke-CimMethod' in script and 'JianyingPro.exe' in script
    assert "CurrentDirectory='" in script

    monkeypatch.setattr(subprocess, 'run', lambda *_a, **_k: types.SimpleNamespace(
        stdout='9\n', stderr='boom'))
    assert ui_core._wmi_launch(r'C:\fake\JianyingPro.exe') is False


def _load_init_draft(monkeypatch, tmp_path):
    """用 pipeline 占位模块加载 init_draft（不 import 真实 pipeline/不碰 UI）。"""
    monkeypatch.setitem(sys.modules, 'pipeline', _make_pipeline_stub(tmp_path))
    monkeypatch.delitem(sys.modules, 'init_draft', raising=False)
    return importlib.import_module('init_draft')


def test_init_draft_defaults_derive_from_admission_config(monkeypatch, tmp_path):
    """独立 CLI 缺省值：draft_name / 剧集目录 / glob / limit / range 全部来自 admission 段。"""
    module = _load_init_draft(monkeypatch, tmp_path)
    root = tmp_path / 'root'
    series = root / 'B_有视频'
    series.mkdir(parents=True)
    (series / '第1集.mp4').write_bytes(b'')

    monkeypatch.setitem(sys.modules, 'export_config', types.SimpleNamespace(
        get_admission_config=lambda: {
            'draft_name': 'cfg_draft',
            'video': {'glob': '第*集.mp4', 'limit': 3, 'range': '2-4'},
        },
        get_series_root=lambda: str(root),
    ))
    d = module.admission_defaults()
    assert d['draft_name'] == 'cfg_draft'
    assert d['video_dir'] == str(series)
    assert d['video_glob'] == '第*集.mp4'
    assert d['video_limit'] == 3
    assert d['video_range'] == '2-4'


def test_init_draft_missing_config_fails_explicitly(monkeypatch, tmp_path):
    """admission 段缺失：推导直接报错，不回落写死剧名/路径。"""
    module = _load_init_draft(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, 'export_config', types.SimpleNamespace(
        get_admission_config=lambda: {},
        get_watch_config=lambda: {},
    ))
    with pytest.raises(ValueError) as ei:
        module.admission_defaults()
    assert 'admission' in str(ei.value)

    result = module.init_draft(open_after=False)
    assert result['ok'] is False
    assert 'admission' in result['error']


def test_init_draft_cover_plan_written_and_draft_cover_left_empty(monkeypatch, tmp_path):
    """建稿阶段只落封面计划，不往草稿里写 cover。

    建稿期写封面会被剪映打开时的首帧覆盖/回滚（实测 1080x1920 设计图 → 405x720 首帧），
    所以现在统一改为：init_draft 把封面来源写进 workdir/_cover_plan.json，由
    step_export 终检后导出前消费（真正写封面见 tests/test_cover_switch.py D 组）。
    这里钉住：计划先于保存落盘、草稿 cover 保持 None、建稿期不再调 apply_draft_cover。
    """
    module = _load_init_draft(monkeypatch, tmp_path)
    draft = {'duration': 10_000_000, 'tracks': [
        {'type': 'video', 'segments': [
            {'target_timerange': {'start': 0, 'duration': 10_000_000}}]},
        {'type': 'text', 'segments': []},
    ]}
    stage = tmp_path / 'stage'
    stage.mkdir()
    series = tmp_path / '剧X'
    series.mkdir()
    (series / '第1集.mp4').write_bytes(b'v')
    cover = tmp_path / 'cover.png'
    cover.write_bytes(b'png')

    calls = []

    def forbidden_apply(*_a, **_k):
        raise AssertionError('建稿阶段不得直接写封面（应由 step_export 消费计划）')

    monkeypatch.setattr(module, 'apply_draft_cover', forbidden_apply)
    monkeypatch.setattr(module, 'create_empty_draft',
                        lambda *a, **k: (str(stage), 'content-path', draft))
    monkeypatch.setattr(module, 'inject_videos_into_draft',
                        lambda *a, **k: (calls.append('inject') or
                                         [{'duration_us': 10_000_000}]))
    monkeypatch.setattr(module, 'save_draft',
                        lambda d, _p: calls.append(('save', d.get('cover'))))
    monkeypatch.setattr(module, 'publish_staged_draft', lambda *a, **k: ('target', 'content'))
    monkeypatch.setattr(module, '_wait_target_quiesce', lambda *a, **k: None)
    monkeypatch.setattr(ui_core, 'connect_jianying', lambda *a, **k: (None, None))

    result = module.init_draft(video_dir=str(series), presets=[], video_limit=None,
                               cover_image=str(cover), open_after=False)

    assert result['ok'] is True, result
    # 封面计划落在 default_workdir_for_draft（占位模块 → tmp_path）
    plan = json.loads((tmp_path / '_cover_plan.json').read_text(encoding='utf-8'))
    assert plan['cover_image'] == str(cover)
    assert plan['extract_from_video'] is None
    # 草稿本身不带 cover：写封面推迟到导出前
    saves = [c for c in calls if isinstance(c, tuple) and c[0] == 'save']
    assert saves and saves[0][1] is None, calls
    assert 'inject' in calls, calls

