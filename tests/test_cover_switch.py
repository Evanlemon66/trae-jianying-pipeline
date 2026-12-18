# -*- coding: utf-8 -*-
"""封面开关（write_cover）回归测试。

覆盖三条契约：
  A. cover_writing_enabled：显式覆盖 / presets.json 顶层 write_cover / 缺省 True。
  B. step_kwargs 把 write_cover 只透传给 init_draft 与 export。
  C. UI init_draft 建稿阶段不再直接写封面，只落 _cover_plan.json（write_cover=False
     时不落且清理陈旧计划）。
  D. UI 终检后导出前 _consume_cover_plan 消费计划 → 写封面 → 删计划；关闭时跳过。
"""
import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "pipeline"))
sys.path.insert(0, str(_HERE.parent / "pipeline_ui"))

import pipeline  # noqa: E402
import ui_pipeline  # noqa: E402
import init_draft  # noqa: E402
import ui_core  # noqa: E402


# ============ A. cover_writing_enabled ============

def test_cover_writing_enabled_explicit_override():
    assert pipeline.cover_writing_enabled(True) is True
    assert pipeline.cover_writing_enabled(False) is False
    assert pipeline.cover_writing_enabled(0) is False
    assert pipeline.cover_writing_enabled(1) is True


def test_cover_writing_enabled_default_true_when_key_absent(monkeypatch, tmp_path):
    pf = tmp_path / "presets.json"
    pf.write_text(json.dumps({"admission": {}}), encoding="utf-8")
    monkeypatch.setattr(pipeline, "PRESETS_JSON", str(pf))
    assert pipeline.cover_writing_enabled(None) is True


def test_cover_writing_enabled_reads_false_from_presets(monkeypatch, tmp_path):
    pf = tmp_path / "presets.json"
    pf.write_text(json.dumps({"write_cover": False}), encoding="utf-8")
    monkeypatch.setattr(pipeline, "PRESETS_JSON", str(pf))
    assert pipeline.cover_writing_enabled(None) is False


def test_cover_writing_enabled_true_in_presets(monkeypatch, tmp_path):
    pf = tmp_path / "presets.json"
    pf.write_text(json.dumps({"write_cover": True}), encoding="utf-8")
    monkeypatch.setattr(pipeline, "PRESETS_JSON", str(pf))
    assert pipeline.cover_writing_enabled(None) is True


def test_cover_writing_enabled_unreadable_file_defaults_true(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "PRESETS_JSON", str(tmp_path / "missing.json"))
    assert pipeline.cover_writing_enabled(None) is True


# ============ B. step_kwargs 透传 ============

def test_step_kwargs_threads_write_cover_only_to_init_and_export():
    kw_init = ui_pipeline.step_kwargs(
        "init_draft", "wd", "none", "d", "v", write_cover=False)
    assert kw_init["write_cover"] is False

    kw_exp = ui_pipeline.step_kwargs(
        "export", "wd", "none", "d", "v", write_cover=True)
    assert kw_exp["write_cover"] is True

    # 不相关步骤不应带 write_cover（避免无谓扩散）
    for step in ("vocal_separate", "cut_timeline", "finalize"):
        kw = ui_pipeline.step_kwargs(step, "wd", "none", "d", "v", write_cover=False)
        assert "write_cover" not in kw, step


# ============ C. init_draft 只落计划、不直接写封面 ============

def _run_init(monkeypatch, tmp_path, write_cover, cover_image=None):
    """跑 init_draft 到返回：把所有重 I/O/UI 换成桩，只观察封面相关副作用。"""
    video_dir = tmp_path / "videos"
    video_dir.mkdir(exist_ok=True)
    (video_dir / "ep01.mp4").write_bytes(b"fake-video")

    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir(exist_ok=True)
    jp_new = stage_dir / "draft_content.json"

    fake_draft = {"duration": 1_000_000, "tracks": [],
                  "canvas_config": {"width": 1080, "height": 1920}}

    monkeypatch.setattr(
        init_draft, "create_empty_draft",
        lambda dn, staging=True: (str(stage_dir), str(jp_new), fake_draft))

    def _inject(draft, eps, normalize=False):
        draft["tracks"] = [{"type": "video", "segments": [
            {"target_timerange": {"start": 0, "duration": 1_000_000}}]}]
        draft["duration"] = 1_000_000
        return [{"duration_us": 1_000_000, "path": str(eps[0])}]

    monkeypatch.setattr(init_draft, "inject_videos_into_draft", _inject)
    monkeypatch.setattr(init_draft, "_validate_built_draft", lambda *a, **k: [])
    monkeypatch.setattr(init_draft, "save_draft", lambda *a, **k: None)
    monkeypatch.setattr(init_draft, "write_preset_manifest", lambda *a, **k: None)
    monkeypatch.setattr(init_draft, "_wait_target_quiesce", lambda *a, **k: None)
    monkeypatch.setattr(
        init_draft, "publish_staged_draft",
        lambda *a, **k: (str(tmp_path / "published"),
                         str(tmp_path / "published" / "draft_content.json")))
    monkeypatch.setattr(init_draft, "find_series_cover", lambda *a, **k: None)
    # 不在 edit 页 → 跳过回首页 UI 操作
    monkeypatch.setattr(ui_core, "connect_jianying", lambda retry=False: (None, "home"))
    monkeypatch.setattr(ui_core, "op_stage", lambda *a, **k: None)
    monkeypatch.setattr(ui_core, "op_stage_end", lambda *a, **k: None)

    cover_calls = []
    monkeypatch.setattr(
        init_draft, "apply_draft_cover",
        lambda *a, **k: (cover_calls.append((a, k)) or {"ok": True}))

    r = init_draft.init_draft(
        draft_name="t_draft", video_dir=str(video_dir), presets=[],
        video_glob="*.mp4",
        workdir=str(workdir), write_cover=write_cover, cover_image=cover_image,
        open_after=False)
    return r, workdir, cover_calls


def test_init_draft_enabled_writes_extract_plan_and_never_applies_cover(monkeypatch, tmp_path):
    r, workdir, cover_calls = _run_init(monkeypatch, tmp_path, write_cover=True)
    assert r["ok"] is True, r.get("error")
    assert cover_calls == []  # 建稿阶段不再直接写封面
    plan = workdir / "_cover_plan.json"
    assert plan.exists()
    data = json.loads(plan.read_text(encoding="utf-8"))
    assert data["cover_image"] is None
    assert data["extract_from_video"]  # find_series_cover 返回 None → 走抽帧


def test_init_draft_with_cover_image_writes_image_plan(monkeypatch, tmp_path):
    cover = tmp_path / "c.png"
    cover.write_bytes(b"x")
    r, workdir, cover_calls = _run_init(
        monkeypatch, tmp_path, write_cover=True, cover_image=str(cover))
    assert r["ok"] is True, r.get("error")
    assert cover_calls == []
    data = json.loads((workdir / "_cover_plan.json").read_text(encoding="utf-8"))
    assert data["cover_image"] == str(cover)
    assert data["extract_from_video"] is None


def test_init_draft_disabled_skips_plan_and_removes_stale(monkeypatch, tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir(exist_ok=True)
    stale = workdir / "_cover_plan.json"
    stale.write_text("{}", encoding="utf-8")  # 上一轮残留

    r, workdir2, cover_calls = _run_init(monkeypatch, tmp_path, write_cover=False)
    assert r["ok"] is True, r.get("error")
    assert cover_calls == []
    assert workdir2 == workdir
    assert not (workdir2 / "_cover_plan.json").exists()  # 陈旧计划被清理


# ============ D. _consume_cover_plan：终检后写封面 ============

def _make_draft_dir(tmp_path, draft_name="d"):
    dr = tmp_path / "drafts"
    dr.mkdir(exist_ok=True)
    dp = dr / draft_name
    dp.mkdir(exist_ok=True)
    (dp / "draft_content.json").write_text(
        json.dumps({"tracks": [], "duration": 0}), encoding="utf-8")
    return dr, dp


def _write_plan(workdir, cover_image=None, extract_from_video=None, video_start_s=0.0):
    (workdir / "_cover_plan.json").write_text(json.dumps({
        "cover_image": cover_image,
        "extract_from_video": extract_from_video,
        "video_start_s": video_start_s,
    }), encoding="utf-8")


def test_consume_plan_writes_image_cover_then_deletes_plan(monkeypatch, tmp_path):
    import ui_recognize_translate
    dr, dp = _make_draft_dir(tmp_path)
    monkeypatch.setattr(ui_recognize_translate, "DRAFT_ROOT", str(dr))

    workdir = tmp_path / "work"
    workdir.mkdir()
    cover = tmp_path / "c.png"
    cover.write_bytes(b"x")
    _write_plan(workdir, cover_image=str(cover))

    apply_calls, save_calls = [], []
    monkeypatch.setattr(
        ui_pipeline, "apply_draft_cover",
        lambda d, draft_dir, **k: (apply_calls.append(k) or {"ok": True}))
    monkeypatch.setattr(
        ui_pipeline, "save_draft",
        lambda d, p: (save_calls.append(p) or None))

    res = ui_pipeline._consume_cover_plan(str(workdir), "d", write_cover=True)

    assert res == {"written": True, "kind": "image"}
    assert apply_calls[0]["cover_image"] == str(cover)
    assert apply_calls[0]["extract_from_video"] is None
    # save_draft 必须拿到 draft_content.json 文件路径（不是目录）
    assert save_calls == [os.path.join(str(dp), "draft_content.json")]
    assert not (workdir / "_cover_plan.json").exists()  # 计划消费后删除


def test_consume_plan_writes_extract_cover(monkeypatch, tmp_path):
    import ui_recognize_translate
    dr, dp = _make_draft_dir(tmp_path)
    monkeypatch.setattr(ui_recognize_translate, "DRAFT_ROOT", str(dr))

    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_plan(workdir, extract_from_video="ep01.mp4", video_start_s=3.5)

    apply_calls = []
    monkeypatch.setattr(
        ui_pipeline, "apply_draft_cover",
        lambda d, draft_dir, **k: (apply_calls.append(k) or {"ok": True}))
    monkeypatch.setattr(ui_pipeline, "save_draft", lambda *a, **k: None)

    res = ui_pipeline._consume_cover_plan(str(workdir), "d", write_cover=True)
    assert res == {"written": True, "kind": "extract"}
    assert apply_calls[0]["extract_from_video"] == "ep01.mp4"
    assert apply_calls[0]["video_start_s"] == 3.5


def test_consume_plan_disabled_skips_write_but_cleans_plan(monkeypatch, tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_plan(workdir, cover_image="x.png")  # 陈旧/误写的计划

    apply_calls = []
    monkeypatch.setattr(
        ui_pipeline, "apply_draft_cover",
        lambda *a, **k: (apply_calls.append(k) or {"ok": True}))
    monkeypatch.setattr(ui_pipeline, "save_draft", lambda *a, **k: None)

    res = ui_pipeline._consume_cover_plan(str(workdir), "d", write_cover=False)
    assert res == {"written": False, "kind": None}
    assert apply_calls == []
    assert not (workdir / "_cover_plan.json").exists()  # 关闭时也清理计划


def test_consume_plan_no_plan_is_noop(monkeypatch, tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    apply_calls = []
    monkeypatch.setattr(
        ui_pipeline, "apply_draft_cover",
        lambda *a, **k: (apply_calls.append(k) or {"ok": True}))
    monkeypatch.setattr(ui_pipeline, "save_draft", lambda *a, **k: None)

    res = ui_pipeline._consume_cover_plan(str(workdir), "d", write_cover=True)
    assert res == {"written": False, "kind": None}
    assert apply_calls == []


def test_consume_plan_failed_apply_still_deletes_plan(monkeypatch, tmp_path):
    import ui_recognize_translate
    dr, dp = _make_draft_dir(tmp_path)
    monkeypatch.setattr(ui_recognize_translate, "DRAFT_ROOT", str(dr))
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_plan(workdir, cover_image="x.png")

    monkeypatch.setattr(
        ui_pipeline, "apply_draft_cover", lambda *a, **k: {"ok": False})
    monkeypatch.setattr(ui_pipeline, "save_draft", lambda *a, **k: None)

    res = ui_pipeline._consume_cover_plan(str(workdir), "d", write_cover=True)
    assert res == {"written": False, "kind": None}
    assert not (workdir / "_cover_plan.json").exists()  # 失败也删计划，防下轮误用
