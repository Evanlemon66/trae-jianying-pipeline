"""预设导出模式（as_is / multi / switch）参数校验与新草稿导出语义。"""
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONSOLE = os.path.join(_ROOT, "pipeline_ui", "console")
_PIPELINE = os.path.join(_ROOT, "pipeline")
for _path in (_CONSOLE, _PIPELINE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import runner  # noqa: E402


def _runner():
    r = runner.Runner()
    r._enqueue = lambda run: run
    r._default_export_dir = lambda: "X"
    return r


def test_switch_mode_requires_exactly_one_profile_per_draft():
    r = _runner()
    with pytest.raises(ValueError):
        r.export_only({"items": [{"draft": "d1", "profile": ""}], "export_mode": "switch"})
    with pytest.raises(ValueError):
        r.export_only({"items": [{"draft": "d1", "profile": "b"},
                                 {"draft": "d1", "profile": "c"}], "export_mode": "switch"})


def test_switch_mode_persists_mode_and_profile():
    run = _runner().export_only({"items": [{"draft": "d1", "profile": "b"}],
                                 "export_mode": "switch"})
    assert run["params"]["export_mode"] == "switch"
    assert [d["profile"] for d in run["drafts"]] == ["b"]


def test_as_is_mode_rejects_profile():
    with pytest.raises(ValueError):
        _runner().export_only({"items": [{"draft": "d1", "profile": "b"}],
                               "export_mode": "as_is"})


def test_multi_mode_keeps_plain_plus_profiles():
    run = _runner().export_only({"items": [{"draft": "d1", "profile": ""},
                                           {"draft": "d1", "profile": "b"}],
                                 "export_mode": "multi"})
    assert run["params"]["export_mode"] == "multi"
    assert [d["profile"] for d in run["drafts"]] == ["", "b"]


def test_unknown_mode_is_ignored_for_backward_compat():
    run = _runner().export_only({"items": [{"draft": "d1"}], "export_mode": "weird"})
    assert run["params"]["export_mode"] == ""
