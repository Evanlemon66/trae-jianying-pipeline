# -*- coding: utf-8 -*-
"""环境页文案/折叠布局与最近一次完整检查持久化回归。"""
import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONSOLE = os.path.join(_REPO, "pipeline_ui", "console")
sys.path.insert(0, _CONSOLE)
try:
    import envinit  # noqa: E402
finally:
    sys.path.remove(_CONSOLE)
    for _m in ("doctor", "paths", "status"):
        sys.modules.pop(_m, None)


def test_full_report_is_atomically_persisted_and_restored_without_recheck(
        tmp_path, monkeypatch):
    cache = tmp_path / "dependency_check.json"
    monkeypatch.setattr(envinit, "DEPENDENCY_CHECK_PATH", str(cache))
    report = {
        "generated_at": "2026-11-20 10:11:12", "elapsed_s": 1.25,
        "groups": [{"key": "deps", "title": "运行环境和状态", "items": []}],
        "dependencies": {
            "generated_at": "2026-11-20 10:11:11", "python": "python-test",
            "rows": [{"name": "demo", "required": "== 1", "installed": "1",
                      "status": "ok", "detail": "版本一致"}],
            "summary": {"ok": 1, "warn": 0, "fail": 0},
        },
        "summary": {"ok": 1, "warn": 0, "fail": 0},
    }
    monkeypatch.setattr(envinit, "_run_full_checks", lambda host, port: dict(report))

    result = envinit.full_report()
    assert result["check_type"] == "full"
    assert result["status"] == "completed"
    assert json.loads(cache.read_text(encoding="utf-8")) == result
    original = cache.read_bytes()

    def unexpected_recheck(host, port):
        raise AssertionError("读取历史不能重新执行完整检查")

    monkeypatch.setattr(envinit, "_run_full_checks", unexpected_recheck)
    restored = envinit.latest_full_report()["report"]
    assert restored == result
    assert restored["generated_at"] == "2026-11-20 10:11:12"
    assert restored["dependencies"]["rows"][0]["name"] == "demo"
    assert cache.read_bytes() == original
    assert not list(tmp_path.glob("dependency_check.json.tmp-*"))


def test_failed_full_report_is_also_restored(tmp_path, monkeypatch):
    cache = tmp_path / "dependency_check.json"
    monkeypatch.setattr(envinit, "DEPENDENCY_CHECK_PATH", str(cache))

    def fail(host, port):
        raise RuntimeError("synthetic check failure")

    monkeypatch.setattr(envinit, "_run_full_checks", fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        envinit.full_report()

    restored = envinit.latest_full_report()["report"]
    assert restored["check_type"] == "full"
    assert restored["status"] == "error"
    assert restored["generated_at"]
    assert "synthetic check failure" in restored["error"]
    assert restored["summary"]["fail"] == 1
    assert restored["dependencies"] is None
    assert not list(tmp_path.glob("dependency_check.json.tmp-*"))


def test_missing_history_is_read_only(tmp_path, monkeypatch):
    cache = tmp_path / "dependency_check.json"
    monkeypatch.setattr(envinit, "DEPENDENCY_CHECK_PATH", str(cache))
    assert envinit.latest_full_report() == {"report": None}
    assert not cache.exists()


def test_environment_editor_copy_and_full_width_details_regression():
    static = os.path.join(_CONSOLE, "static")
    with open(os.path.join(static, "env.js"), encoding="utf-8") as f:
        env_js = f.read()
    with open(os.path.join(static, "style.css"), encoding="utf-8") as f:
        css = f.read()
    with open(os.path.join(_CONSOLE, "app.py"), encoding="utf-8") as f:
        app_py = f.read()

    assert "基础四件套（与 presets.json 顶部顺序一致）" not in env_js
    assert "其他路径（留空则自动探测）" not in env_js
    assert '["jy_presets_root", "剪映组合预设库 jy_presets_root' in env_js
    assert '<details class="preset-group"' in env_js
    assert '<summary class="pg-head">' in env_js
    summary_rule = css.split(".preset-group > summary.pg-head {", 1)[1].split("}", 1)[0]
    assert "display: flex" in summary_rule
    assert "width: 100%" in summary_rule
    assert "box-sizing: border-box" in summary_rule
    assert "align-items: center" in summary_rule
    assert 'fetch("/api/env/check/latest"' in env_js
    assert "上次完整检查：" in env_js
    assert "快速盘点：" in env_js
    assert 'path == "/api/env/check/latest"' in app_py
