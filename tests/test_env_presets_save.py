# -*- coding: utf-8 -*-
"""presets.json 保存链路测试：真实落盘 + 备份 + 原子替换 + 备份保留上限。

用临时目录替换 envinit.PRESETS_PATH，不触碰生产 pipeline/presets.json。
"""
import json
import os
import sys

import pytest

_CONSOLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "pipeline_ui", "console")
sys.path.insert(0, _CONSOLE)
try:
    import envinit  # noqa: E402
finally:
    sys.path.remove(_CONSOLE)
    # 避免 console/doctor.py 与 paths/status 污染其他测试（tests/test_doctor.py 需要 pipeline/doctor.py）
    for _m in ("doctor", "paths", "status"):
        sys.modules.pop(_m, None)


def _cfg(root):
    return {"series_root": str(root), "export_dir": str(root), "deps_root": str(root)}


def test_save_writes_file_and_backup(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    path.write_text(json.dumps(_cfg(tmp_path)), encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))

    cfg = _cfg(tmp_path)
    cfg["custom_flag"] = {"a": 1}
    res = envinit.save_presets(cfg)

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["custom_flag"] == {"a": 1}
    assert res["path"] == str(path)
    assert res["backup"] and os.path.isfile(res["backup"])
    assert len(list(tmp_path.glob("presets.json.bak-*"))) == 1
    # 原子替换后不残留临时文件
    assert not list(tmp_path.glob("presets.json.tmp-*"))


def test_invalid_config_is_not_written(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    original = json.dumps(_cfg(tmp_path))
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))

    with pytest.raises(ValueError):
        envinit.save_presets({"export_dir": "", "deps_root": ""})

    assert path.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("presets.json.bak-*"))


def test_prune_keeps_latest_ten(tmp_path, monkeypatch):
    names = []
    for i in range(12):
        p = tmp_path / ("presets.json.bak-20260101-0000%02d-abcd" % i)
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))
        names.append(p.name)

    monkeypatch.setattr(envinit, "PRESETS_PATH", str(tmp_path / "presets.json"))
    envinit._prune_backups(keep=10)

    left = list(tmp_path.glob("presets.json.bak-*"))
    assert len(left) == 10
    assert names[-1] in {p.name for p in left}
    assert names[0] not in {p.name for p in left}


def test_legacy_presets_root_is_exposed_and_migrated_without_losing_groups(
        tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    legacy = tmp_path / "legacy-presets"
    legacy.mkdir()
    groups = {
        "presets_a": [{"name": "A"}],
        "presets_b": [{"name": "B", "alpha": 0.02}],
        "presets_c": [{"name": "C"}],
    }
    cfg = _cfg(tmp_path)
    cfg.update(groups)
    cfg["presets_root"] = str(legacy)
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))

    before = path.read_text(encoding="utf-8")
    exposed = envinit.read_presets()["config"]
    assert exposed["jy_presets_root"] == str(legacy)
    assert "presets_root" not in exposed
    assert path.read_text(encoding="utf-8") == before  # 读取本身不落盘

    envinit.save_presets(cfg)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["jy_presets_root"] == str(legacy)
    assert "presets_root" not in saved
    for key, value in groups.items():
        assert saved[key] == value


def test_new_jy_presets_root_wins_over_legacy_on_save(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    path.write_text(json.dumps(_cfg(tmp_path)), encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))
    current = tmp_path / "current"
    legacy = tmp_path / "legacy"
    current.mkdir()
    legacy.mkdir()
    cfg = _cfg(tmp_path)
    cfg.update({"jy_presets_root": str(current), "presets_root": str(legacy)})

    envinit.save_presets(cfg)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["jy_presets_root"] == str(current)
    assert "presets_root" not in saved


def test_preset_anchor_and_reference_are_saved(tmp_path, monkeypatch):
    """Console 里配的四角锚点 + 参考画布原样落盘（identity 不被改写）。"""
    path = tmp_path / "presets.json"
    path.write_text(json.dumps(_cfg(tmp_path)), encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))

    cfg = _cfg(tmp_path)
    cfg["presets_a"] = [{"name": "logo", "anchor": "bottom-right",
                         "reference_width": 1080, "reference_height": 1920}]
    cfg["presets_a_landscape"] = [{"name": "logo横屏"}]
    envinit.save_presets(cfg)

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["presets_a"][0]["anchor"] == "bottom-right"
    assert saved["presets_a"][0]["reference_width"] == 1080
    # 留空 anchor 的条目不应被写入该键
    assert "anchor" not in saved["presets_a_landscape"][0]


def test_invalid_preset_anchor_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    original = json.dumps(_cfg(tmp_path))
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))

    for bad in ("middle", "top-center", "左上"):
        cfg = _cfg(tmp_path)
        cfg["presets_a"] = [{"name": "logo", "anchor": bad}]
        with pytest.raises(ValueError, match="anchor"):
            envinit.save_presets(cfg)
    assert path.read_text(encoding="utf-8") == original


def test_preset_reference_must_be_positive_pair(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    path.write_text(json.dumps(_cfg(tmp_path)), encoding="utf-8")
    monkeypatch.setattr(envinit, "PRESETS_PATH", str(path))

    for entry in ({"name": "logo", "reference_width": 1080},
                  {"name": "logo", "reference_height": 1920},
                  {"name": "logo", "reference_width": 0, "reference_height": 1920},
                  {"name": "logo", "reference_width": 1080, "reference_height": -1}):
        cfg = _cfg(tmp_path)
        cfg["presets_a"] = [entry]
        with pytest.raises(ValueError, match="reference_width"):
            envinit.save_presets(cfg)


def _fake_preset(root, name, outer, inner=None, with_preset_draft=True):
    d = root / name / "preset_draft" if with_preset_draft else root / name
    d.mkdir(parents=True, exist_ok=True)
    data = {"canvas_config": {"width": outer[0], "height": outer[1]}, "materials": {"drafts": []}}
    if inner:
        data["materials"]["drafts"] = [
            {"draft": {"canvas_config": {"width": inner[0], "height": inner[1]}}}]
    (d / "draft_content.json").write_text(json.dumps(data), encoding="utf-8")


def test_detect_preset_canvases_reads_inner_combo_draft(tmp_path):
    """组合预设顶层常是 0×0，探测要落到内层草稿画布（与 pipeline 同口径）。"""
    root = tmp_path / "presets"
    _fake_preset(root, "琥珀横屏", (0, 0), inner=(1920, 1080))
    _fake_preset(root, "三连~", (0, 0), inner=(1080, 1920))
    _fake_preset(root, "裸目录", (0, 0), with_preset_draft=False)

    out = envinit.detect_preset_canvases(str(root))
    assert out["exists"] is True
    assert out["sizes"]["琥珀横屏"] == {"width": 1920, "height": 1080}
    assert out["sizes"]["三连~"] == {"width": 1080, "height": 1920}
    assert "裸目录" not in out["sizes"]


def test_detect_preset_canvases_marks_unknown_canvas_and_missing_root(tmp_path):
    root = tmp_path / "presets"
    _fake_preset(root, "无画布", (0, 0))
    out = envinit.detect_preset_canvases(str(root))
    assert out["sizes"]["无画布"] is None

    missing = envinit.detect_preset_canvases(str(tmp_path / "nope"))
    assert missing == {"root": str(tmp_path / "nope"), "exists": False, "sizes": {}}
