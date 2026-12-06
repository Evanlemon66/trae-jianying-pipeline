# -*- coding: utf-8 -*-
"""阶段 0：冻结多剧批量剪辑 v2 契约（schema_version=2 + jobs[]）。

本文件只验证**契约结构**与**兼容边界**，不验证执行（执行在阶段 2 落地）。
覆盖：
  A. v2 合法样例（标准串流 2 剧 / UI 2 剧）→ 结构可归一化，阶段 2 可继续物化
  B. v1 兼容（无 schema_version / schema_version=1）→ 仍走单剧 normalize
  C. 错误样例矩阵 → 每个错误有稳定 code + job_index + field，前端可定位
  D. 顺序与逐版本封面独立性 → jobs 顺序、versions 顺序、各版本 cover 互不串用
"""
import copy
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONSOLE = os.path.join(_ROOT, "pipeline_ui", "console")
if _CONSOLE not in sys.path:
    sys.path.insert(0, _CONSOLE)

import batch_contract  # noqa: E402
import runner  # noqa: E402

BatchContractError = batch_contract.BatchContractError


@pytest.fixture(autouse=True)
def _bypass_path_whitelist(monkeypatch):
    """只测结构，不碰真实业务根：绕开路径白名单。"""
    monkeypatch.setattr(runner.paths, "check",
                        lambda p, **kw: os.path.abspath(str(p)))
    monkeypatch.setattr(runner.status, "select_episodes", lambda series, sel: ([1], [1]))
    monkeypatch.setattr(runner.Runner, "_default_profile", staticmethod(lambda: "a"))


# ── 合法 v2 样例 ──────────────────────────────────────────────────

def _valid_batch_payload():
    """标准串流：两剧选集/裁剪/前缀/版本封面/自动导出各不相同，无隐式继承。"""
    return {
        "schema_version": 2,
        "mode": "batch",
        "defaults": {
            "selection": {"mode": "all"}, "cut": 0, "draft_prefix": "",
            "versions": [{"profile": "a", "cover_image": "", "cover_fallback": "abort"}],
            "export": {"enabled": True, "dir": "", "resolution": None,
                       "timeout_min": 60, "retries": 2, "delay_s": 5, "verify": True},
            "ui": None,
        },
        "jobs": [
            {
                "series_dir": r"D:\media\剧A",
                "selection": {"mode": "range", "from": 1, "to": 10},
                "cut": 12.5, "draft_prefix": "剧A_精剪",
                "versions": [
                    {"profile": "a", "cover_image": r"D:\covers\剧A_A.png",
                     "cover_fallback": "abort"},
                    {"profile": "b", "cover_image": r"D:\covers\剧A_B.png",
                     "cover_fallback": "source"},
                ],
                "export": {"enabled": True, "dir": r"D:\out\剧A", "resolution": None,
                           "timeout_min": 45, "retries": 1, "delay_s": 3, "verify": True},
                "ui": None,
            },
            {
                "series_dir": r"D:\media\剧B",
                "selection": {"mode": "first", "n": 5},
                "cut": 0, "draft_prefix": "剧B_试看",
                "versions": [{"profile": "", "cover_image": "", "cover_fallback": "abort"}],
                "export": {"enabled": False, "dir": "", "resolution": None,
                           "timeout_min": 60, "retries": 2, "delay_s": 5, "verify": True},
                "ui": None,
            },
        ],
    }


def _valid_ui_payload():
    """UI 自动剪辑：两剧，ui 参数与分辨率独立，delay_s 必须为 null，verify 必须 true。"""
    return {
        "schema_version": 2, "mode": "ui",
        "jobs": [
            {
                "series_dir": r"D:\media\剧A",
                "selection": {"mode": "all"}, "cut": 0, "draft_prefix": "",
                "versions": [
                    {"profile": "a", "cover_image": "", "cover_fallback": "abort"},
                    {"profile": "b", "cover_image": r"D:\covers\剧A_B.png",
                     "cover_fallback": "source"},
                ],
                "export": {"enabled": True, "dir": "", "resolution": "1080P",
                           "timeout_min": 60, "retries": 2, "delay_s": None, "verify": True},
                "ui": {"vocal_mode": "vocal", "normalize": True},
            },
            {
                "series_dir": r"D:\media\剧B",
                "selection": {"mode": "all"}, "cut": 0, "draft_prefix": "",
                "versions": [{"profile": "a", "cover_image": "", "cover_fallback": "abort"}],
                "export": {"enabled": False, "dir": "", "resolution": "720P",
                           "timeout_min": 60, "retries": 2, "delay_s": None, "verify": True},
                "ui": {"vocal_mode": "none", "normalize": False},
            },
        ],
    }


# ── A. 合法 v2 样例 ───────────────────────────────────────────────

def test_batch_v2_valid_normalizes_and_materializes():
    payload = _valid_batch_payload()
    contract = batch_contract.validate_v2_request(payload)
    assert contract["schema_version"] == 2
    assert contract["mode"] == "batch"
    assert len(contract["jobs"]) == 2
    params = runner.Runner.normalize(payload)
    assert params["schema_version"] == 2
    assert len(params["jobs"]) == 2
    assert params["jobs"][0]["preview"]["episode_count"] == 1


def test_ui_v2_valid_normalizes_and_materializes():
    payload = _valid_ui_payload()
    payload["jobs"][0]["cut"] = 12.5
    contract = batch_contract.validate_v2_request(payload)
    assert contract["mode"] == "ui"
    assert contract["jobs"][0]["ui"]["vocal_mode"] == "vocal"
    params = runner.Runner.normalize(payload)
    assert params["jobs"][0]["params"]["vocal_mode"] == "vocal"
    assert "--no-watch" in params["jobs"][0]["preview"]["cmd"]
    lines = params["jobs"][0]["preview"]["plan_lines"]
    assert lines[0] == "裁剪：裁掉开头 12.5 秒"
    assert lines[1].startswith("预设：")
    assert "转码=开启 HEVC → H.264" in lines[2]
    assert "人声=仅保留人声" in lines[2]
    assert "英文字幕位置对齐=开启" in lines[2]
    assert lines[3].startswith("封面：")
    assert "分辨率=1080P" in lines[4]
    assert params["jobs"][1]["preview"]["plan_lines"][0] == "裁剪：不裁剪（0）"


def test_cover_plan_reports_real_file_and_frame_fallback(tmp_path):
    cover = tmp_path / "cover_job" / "04_covers" / "cover_04_vertical.png"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b"png")
    versions = [{"profile": "a", "cover_image": "", "cover_fallback": "abort"}]
    plan = runner.Runner._cover_plan(str(tmp_path), versions)
    assert plan[0]["detail"] == str(cover)
    cover.unlink()
    plan = runner.Runner._cover_plan(str(tmp_path), versions)
    assert plan[0]["detail"] == "自动封面：首集视频抽帧"


# ── B. v1 兼容 ────────────────────────────────────────────────────

def test_v1_without_schema_version_still_normalizes():
    payload = {"mode": "batch", "series_dir": _ROOT, "selection": {"mode": "all"},
               "profiles": ["presets_a"], "export": True}
    params = runner.Runner.normalize(payload)
    assert params["mode"] == "batch"
    assert params["series_dir"]


def test_v1_explicit_schema_version_1_normalizes():
    payload = {"schema_version": 1, "mode": "batch", "series_dir": _ROOT,
               "selection": {"mode": "all"}, "profiles": ["a"], "export": True}
    params = runner.Runner.normalize(payload)
    assert params["profile"] == "a"


def test_unknown_schema_version_rejected():
    payload = {"schema_version": 3, "mode": "batch", "series_dir": _ROOT}
    with pytest.raises(ValueError):
        runner.Runner.normalize(payload)


# ── C. 错误样例矩阵（稳定 code） ──────────────────────────────────

def _expect_error(payload, code, job_index=None, field=None):
    with pytest.raises(BatchContractError) as exc:
        batch_contract.validate_v2_request(payload)
    assert exc.value.code == code
    if job_index is not None:
        assert exc.value.job_index == job_index
    if field is not None:
        assert exc.value.field == field


def test_err_jobs_without_schema_version():
    p = _valid_batch_payload(); del p["schema_version"]
    _expect_error(p, "bad_schema_version", field="schema_version")


def test_err_schema_version_not_2():
    p = _valid_batch_payload(); p["schema_version"] = 5
    _expect_error(p, "bad_schema_version", field="schema_version")


def test_err_empty_jobs():
    p = _valid_batch_payload(); p["jobs"] = []
    _expect_error(p, "empty_jobs", field="jobs")


def test_err_jobs_not_array():
    p = _valid_batch_payload(); p["jobs"] = {"x": 1}
    _expect_error(p, "empty_jobs", field="jobs")


def test_err_job_missing_series_dir():
    p = _valid_batch_payload(); del p["jobs"][0]["series_dir"]
    _expect_error(p, "missing_series_dir", job_index=0, field="series_dir")


def test_err_job_contains_draft_name():
    p = _valid_batch_payload(); p["jobs"][0]["draft_name"] = "x"
    _expect_error(p, "job_forbidden_field", job_index=0, field="draft_name")


def test_err_job_contains_items():
    p = _valid_batch_payload(); p["jobs"][1]["items"] = [{"draft": "x"}]
    _expect_error(p, "job_forbidden_field", job_index=1, field="items")


def test_err_job_recursive_jobs():
    p = _valid_batch_payload(); p["jobs"][0]["jobs"] = []
    _expect_error(p, "job_forbidden_field", job_index=0, field="jobs")


def test_err_top_level_series_dir_forbidden():
    p = _valid_batch_payload(); p["series_dir"] = _ROOT
    _expect_error(p, "top_forbidden_field", field="series_dir")


def test_err_top_level_draft_name_forbidden():
    p = _valid_batch_payload(); p["draft_name"] = "x"
    _expect_error(p, "top_forbidden_field", field="draft_name")


def test_err_bad_mode():
    p = _valid_batch_payload(); p["mode"] = "stream"
    _expect_error(p, "bad_mode", field="mode")


def test_err_versions_empty():
    p = _valid_batch_payload(); p["jobs"][0]["versions"] = []
    _expect_error(p, "empty_versions", job_index=0, field="versions")


def test_err_clone_profile_empty():
    p = _valid_batch_payload(); p["jobs"][0]["versions"][1]["profile"] = ""
    _expect_error(p, "bad_version_profile", job_index=0)


def test_err_duplicate_profiles():
    p = _valid_batch_payload()
    p["jobs"][0]["versions"] = [
        {"profile": "a", "cover_image": "", "cover_fallback": "abort"},
        {"profile": "a", "cover_image": "", "cover_fallback": "abort"},
    ]
    _expect_error(p, "duplicate_version_profile", job_index=0)


def test_err_selection_range_bad():
    p = _valid_batch_payload()
    p["jobs"][0]["selection"] = {"mode": "range", "from": 10, "to": 1}
    _expect_error(p, "bad_selection_range", job_index=0)


def test_err_selection_first_zero():
    p = _valid_batch_payload()
    p["jobs"][1]["selection"] = {"mode": "first", "n": 0}
    _expect_error(p, "bad_selection_first", job_index=1)


def test_err_cut_negative():
    p = _valid_batch_payload(); p["jobs"][0]["cut"] = -1
    _expect_error(p, "bad_cut", job_index=0, field="cut")


def test_err_cut_too_large():
    p = _valid_batch_payload(); p["jobs"][0]["cut"] = 4000
    _expect_error(p, "bad_cut", job_index=0, field="cut")


def test_err_batch_with_ui():
    p = _valid_batch_payload(); p["jobs"][0]["ui"] = {"vocal_mode": "vocal"}
    _expect_error(p, "batch_no_ui", job_index=0, field="ui")


def test_err_batch_with_resolution():
    p = _valid_batch_payload(); p["jobs"][0]["export"]["resolution"] = "1080P"
    _expect_error(p, "batch_no_resolution", job_index=0, field="export.resolution")


def test_err_ui_with_delay():
    p = _valid_ui_payload(); p["jobs"][0]["export"]["delay_s"] = 3
    _expect_error(p, "ui_no_delay", job_index=0, field="export.delay_s")


def test_err_ui_verify_false():
    p = _valid_ui_payload(); p["jobs"][0]["export"]["verify"] = False
    _expect_error(p, "ui_verify_mandatory", job_index=0, field="export.verify")


def test_err_ui_without_ui_object():
    p = _valid_ui_payload(); p["jobs"][0]["ui"] = None
    _expect_error(p, "bad_ui", job_index=0, field="ui")


def test_err_defaults_must_be_object():
    p = _valid_batch_payload(); p["defaults"] = [1, 2]
    _expect_error(p, "bad_defaults", field="defaults")


def test_err_defaults_invalid_propagates():
    p = _valid_batch_payload(); p["defaults"]["cut"] = -5
    _expect_error(p, "bad_cut", field="cut")


# ── D. 顺序与逐版本封面独立性 ─────────────────────────────────────

def test_jobs_order_preserved():
    p = _valid_batch_payload()
    # 调换两剧顺序，归一化后必须保持输入顺序，不得按剧名重排
    p["jobs"] = list(reversed(p["jobs"]))
    contract = batch_contract.validate_v2_request(p)
    assert contract["jobs"][0]["series_dir"] == p["jobs"][0]["series_dir"]
    assert contract["jobs"][1]["series_dir"] == p["jobs"][1]["series_dir"]


def test_versions_order_preserved():
    p = _valid_batch_payload()
    contract = batch_contract.validate_v2_request(p)
    profiles = [v["profile"] for v in contract["jobs"][0]["versions"]]
    assert profiles == ["a", "b"]


def test_per_version_cover_independent():
    """首版与克隆版封面是各自字段，不得共用或隐式继承。"""
    p = _valid_batch_payload()
    contract = batch_contract.validate_v2_request(p)
    v0, v1 = contract["jobs"][0]["versions"]
    assert v0["cover_image"] == r"D:\covers\剧A_A.png"
    assert v1["cover_image"] == r"D:\covers\剧A_B.png"
    assert v0["cover_fallback"] == "abort"
    assert v1["cover_fallback"] == "source"


def test_first_profile_empty_means_default_base():
    """首项 profile 为空 → 归一化为空串（默认首组），不算重复、不算错误。"""
    p = _valid_batch_payload()
    contract = batch_contract.validate_v2_request(p)
    assert contract["jobs"][1]["versions"][0]["profile"] == ""


def test_cut_zero_normalizes_to_none():
    p = _valid_batch_payload()
    contract = batch_contract.validate_v2_request(p)
    assert contract["jobs"][1]["cut"] is None  # 0 = 不裁剪


def test_cover_fallback_coerced_to_known_values():
    p = _valid_batch_payload()
    p["jobs"][0]["versions"][0]["cover_fallback"] = "YES"  # 真值 → source? 不，abort/source 映射
    contract = batch_contract.validate_v2_request(p)
    # YES 在 ("1","true","source","yes","on") 中 → source
    assert contract["jobs"][0]["versions"][0]["cover_fallback"] == "source"


def test_cover_fallback_typo_rejected_not_silently_abort():
    """拼错的兜底值不能静默变 abort（否则用户以为开了 source 其实没开）。"""
    p = _valid_batch_payload()
    p["jobs"][0]["versions"][0]["cover_fallback"] = "sorce"
    _expect_error(p, "bad_cover_fallback", job_index=0,
                  field="versions[0].cover_fallback")


def test_cover_fallback_falsey_values_map_to_abort():
    for raw in ("", "0", "false", "no", "off", "ABORT"):
        p = _valid_batch_payload()
        p["jobs"][0]["versions"][0]["cover_fallback"] = raw
        contract = batch_contract.validate_v2_request(p)
        assert contract["jobs"][0]["versions"][0]["cover_fallback"] == "abort"


def test_delay_s_non_numeric_reports_contract_error():
    """delay_s 传非数字必须报可定位的 bad_delay，而不是原生 float() 异常。"""
    p = _valid_batch_payload()
    p["jobs"][0]["export"]["delay_s"] = "abc"
    _expect_error(p, "bad_delay", job_index=0, field="export.delay_s")


def test_delay_s_numeric_string_accepted():
    p = _valid_batch_payload()
    p["jobs"][0]["export"]["delay_s"] = "3.5"
    contract = batch_contract.validate_v2_request(p)
    assert contract["jobs"][0]["export"]["delay_s"] == 3.5


def test_defaults_not_used_as_backend_default_source():
    """defaults 仅模板：job 省略某字段时不读 defaults 补齐，而用系统默认。"""
    p = _valid_batch_payload()
    # defaults 里写 cut=99，但 job[0] 自带 cut=12.5 → 以 job 为准
    p["defaults"]["cut"] = 99
    contract = batch_contract.validate_v2_request(p)
    assert contract["jobs"][0]["cut"] == 12.5


def test_invalid_v2_raises_contract_error_not_generic():
    """Runner.normalize 遇到结构非法的 v2，应抛 BatchContractError（可定位），
    不能掉进 v1 路径报模糊错误。"""
    p = _valid_batch_payload(); p["jobs"] = []
    with pytest.raises(BatchContractError) as exc:
        runner.Runner.normalize(p)
    assert exc.value.code == "empty_jobs"


def test_deep_copy_independence():
    """validate 不得改写调用方传入的 payload。"""
    p = _valid_batch_payload()
    snapshot = copy.deepcopy(p)
    batch_contract.validate_v2_request(p)
    assert p == snapshot
