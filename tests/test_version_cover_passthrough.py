# -*- coding: utf-8 -*-
"""阶段 1：逐版本封面透传 + UI 可关自动导出（底层单测，不启动剪映、不真实导出）。

覆盖：
  A. batch_runner._parse_version_covers：解析/归一化/错误矩阵
  B. ui_pipeline._parse_version_covers：同上
  C. ui_pipeline._export_extra_profiles：逐组 --cover-image / --export 开关
  D. 接线守卫：三条链路确实把逐版本封面接到了克隆调用（源码级防回退）
     batch_runner 克隆 → clone_draft_with_presets(cover_image=...)
     rebase_presets CLI → clone_draft_with_presets(cover_image=args.cover_image)
     ui_pipeline --no-export → skip 追加 export
"""
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PIPE = os.path.join(_ROOT, "pipeline")
_UI = os.path.join(_ROOT, "pipeline_ui")
for _p in (_PIPE, _UI, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import batch_runner as br  # noqa: E402
import ui_pipeline as up  # noqa: E402


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ── A. batch_runner._parse_version_covers ────────────────────────

def test_br_parse_basic():
    got = br._parse_version_covers([r"b=D:\covers\b.png"], ["a", "b"])
    assert got == {"b": r"D:\covers\b.png"}


def test_br_parse_normalizes_profile_prefix_and_case():
    got = br._parse_version_covers([r"Presets_B=D:\covers\b.png"], ["a", "b"])
    assert got == {"b": r"D:\covers\b.png"}


def test_br_parse_empty_returns_empty():
    assert br._parse_version_covers([], ["a"]) == {}
    assert br._parse_version_covers(None, ["a"]) == {}


def test_br_parse_multiple_groups():
    got = br._parse_version_covers(
        [r"b=D:\b.png", r"c=D:\c.png"], ["a", "b", "c"])
    assert got == {"b": r"D:\b.png", "c": r"D:\c.png"}


@pytest.mark.parametrize("raw, need", [
    (r"bD:\b.png", "需要 <预设组>=<图片路径>"),
    (r"=D:\b.png", "缺少预设组名"),
    (r"b=", "缺少图片路径"),
])
def test_br_parse_malformed(raw, need):
    with pytest.raises(ValueError) as exc:
        br._parse_version_covers([raw], ["b"])
    assert need in str(exc.value)


def test_br_parse_unknown_group_rejected():
    """组名不在本次 --profile 中直接报错，避免封面静默失效。"""
    with pytest.raises(ValueError) as exc:
        br._parse_version_covers([r"z=D:\z.png"], ["a", "b"])
    assert "不在本次 --profile" in str(exc.value)


def test_br_parse_duplicate_group_rejected():
    with pytest.raises(ValueError) as exc:
        br._parse_version_covers([r"b=D:\1.png", r"b=D:\2.png"], ["a", "b"])
    assert "重复指定" in str(exc.value)


def test_br_parse_base_group_not_allowed():
    """首组封面应由 --cover-image 指定，--version-cover 不接受 a/base。"""
    for name in ("a", "base"):
        with pytest.raises(ValueError):
            br._parse_version_covers([f"{name}=D:\\x.png"], ["a", "b"])


# ── B. ui_pipeline._parse_version_covers ─────────────────────────

def test_ui_parse_basic_and_normalized():
    got = up._parse_version_covers([r"presets_C=D:\c.png"], ["b", "c"])
    assert got == {"c": r"D:\c.png"}


def test_ui_parse_unknown_group_rejected():
    with pytest.raises(ValueError) as exc:
        up._parse_version_covers([r"z=D:\z.png"], ["b"])
    assert "不在 --extra-profiles" in str(exc.value)


def test_ui_parse_malformed_rejected():
    with pytest.raises(ValueError):
        up._parse_version_covers(["noequal"], ["b"])


# ── C. _export_extra_profiles 命令构造 ───────────────────────────

def _capture_extra(monkeypatch, **kwargs):
    calls = []

    class _R:
        returncode = 0

    def fake_run(cmd, cwd=None):
        calls.append(cmd)
        return _R()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("export_config.export_mp4_path",
                        lambda name, export_dir=None: f"<out>/{name}.mp4")
    kwargs.setdefault("cover_fallback", "abort")
    ok = up._export_extra_profiles("base", ["b", "c"], **kwargs)
    return ok, calls


def test_extra_profiles_passes_version_cover(monkeypatch):
    ok, calls = _capture_extra(
        monkeypatch, version_covers={"b": r"D:\b.png", "c": r"D:\c.png"})
    assert ok is True and len(calls) == 2
    assert "--cover-image" in calls[0] and r"D:\b.png" in calls[0]
    assert "--cover-image" in calls[1] and r"D:\c.png" in calls[1]


def test_extra_profiles_export_toggle(monkeypatch):
    _, calls_on = _capture_extra(monkeypatch, do_export=True)
    assert all("--export" in c for c in calls_on)
    _, calls_off = _capture_extra(monkeypatch, do_export=False)
    assert all("--export" not in c for c in calls_off)
    # 不导出时仍要 --overwrite，且不得误带封面
    assert all("--cover-image" not in c for c in calls_off)


def test_extra_profiles_cover_fallback_source(monkeypatch):
    _, calls = _capture_extra(monkeypatch, cover_fallback="source")
    assert all("--cover-fallback" in c and "source" in c for c in calls)


def test_extra_profiles_cover_only_for_named_group(monkeypatch):
    """只给 b 指定封面时，c 不得误用 b 的封面。"""
    _, calls = _capture_extra(monkeypatch, version_covers={"b": r"D:\b.png"})
    assert r"D:\b.png" in calls[0]
    assert "--cover-image" not in calls[1]


# ── D. 接线守卫（源码级，防回退） ────────────────────────────────

def test_batch_runner_wires_version_cover_into_clone():
    src = _read(os.path.join("pipeline", "batch_runner.py"))
    assert "--version-cover" in src
    assert "cover_image=version_covers.get(prof)" in src


def test_rebase_presets_cli_exposes_cover_image():
    src = _read(os.path.join("pipeline", "rebase_presets.py"))
    assert '"--cover-image"' in src
    assert "cover_image=args.cover_image" in src


def test_ui_pipeline_no_export_appends_skip():
    src = _read(os.path.join("pipeline_ui", "ui_pipeline.py"))
    assert "--no-export" in src
    assert "list(args.skip or []) + ['export']" in src


def test_ui_pipeline_forwards_version_covers_to_run():
    src = _read(os.path.join("pipeline_ui", "ui_pipeline.py"))
    assert "version_covers=version_covers" in src
    assert "do_export=not _export_skipped" in src


def test_batch_runner_first_group_cover_prefers_own_group():
    """首组是 b/c 时，首版封面探测必须先取该组自己的竖版图，再回落通用顺序。"""
    src = _read(os.path.join("pipeline", "batch_runner.py"))
    assert '_first and _first not in ("a", "base")' in src
    assert 'os.path.join(series_dir, "cover_job")' in src


def test_ui_init_draft_first_group_cover_prefers_own_group():
    """UI 链路首版同样按首组取图，避免只跑 B 组时误用 A 的通用封面。"""
    src = _read(os.path.join("pipeline_ui", "init_draft.py"))
    assert "def find_series_cover(video_dir, allow_any_image=False, profile=None)" in src
    assert 'os.path.join(video_dir, "cover_job")' in src
    assert "profile=preset_profile" in src
