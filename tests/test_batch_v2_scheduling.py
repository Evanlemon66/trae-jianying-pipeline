"""阶段 2：v2 父子批次物化与严格串行调度（全部使用临时目录/假子进程）。"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONSOLE = os.path.join(_ROOT, "pipeline_ui", "console")
_PIPELINE = os.path.join(_ROOT, "pipeline")
for _p in (_CONSOLE, _PIPELINE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import batch_contract  # noqa: E402
import runner  # noqa: E402


@pytest.fixture
def console(tmp_path, monkeypatch):
    root = tmp_path / "console"
    for name, value in {
        "CONSOLE_ROOT": root,
        "LOG_DIR": root / "logs",
        "WORK_ROOT": root / "workdir",
        "UPLOAD_DIR": root / "uploads",
        "ENV_JOB_DIR": root / "env",
        "RUNS_FILE": root / "runs.jsonl",
    }.items():
        monkeypatch.setattr(runner.paths, name, str(value))

    def check(path, *, kind="dir", allow_repo=False):
        p = os.path.abspath(path)
        if kind == "dir" and not os.path.isdir(p):
            raise ValueError(f"目录不存在: {p}")
        if kind == "file" and not os.path.isfile(p):
            raise ValueError(f"文件不存在: {p}")
        return p

    monkeypatch.setattr(runner.paths, "check", check)
    monkeypatch.setattr(runner.status, "select_episodes",
                        lambda series, sel: ([1], [1]))
    monkeypatch.setattr(runner.Runner, "_default_profile", staticmethod(lambda: "a"))
    return runner.Runner()


def _job(series, **overrides):
    job = {
        "series_dir": str(series),
        "selection": {"mode": "all"},
        "cut": None,
        "draft_prefix": "",
        "versions": [
            {"profile": "a", "cover_image": "", "cover_fallback": "abort"},
            {"profile": "b", "cover_image": "", "cover_fallback": "abort"},
        ],
        "export": {"enabled": True, "dir": "", "resolution": None,
                   "timeout_min": 60, "retries": 2, "delay_s": None, "verify": True},
        "ui": None,
    }
    job.update(overrides)
    return job


def _payload(tmp_path, mode="batch", count=2):
    series = []
    for i in range(count):
        d = tmp_path / f"剧{i + 1}"
        d.mkdir(exist_ok=True)
        series.append(d)
    jobs = [_job(d) for d in series]
    if mode == "ui":
        for job in jobs:
            job["ui"] = {"vocal_mode": "none", "normalize": False}
    return {"schema_version": 2, "mode": mode, "jobs": jobs}


def _capture_batch(r, params, monkeypatch):
    monkeypatch.setattr(r, "_enqueue", lambda run: run)
    run = r._start_batch(params)
    r._current = run
    return run


def test_v2_normalize_materializes_defaults_and_preview_has_no_side_effect(console, tmp_path):
    payload = _payload(tmp_path, count=1)
    del payload["jobs"][0]["cut"]
    del payload["jobs"][0]["draft_prefix"]
    payload["defaults"] = {
        "selection": {"mode": "all"}, "cut": 12.5, "draft_prefix": "批量",
        "versions": payload["jobs"][0]["versions"],
        "export": payload["jobs"][0]["export"], "ui": None,
    }
    result = console.preview(payload)
    job = result["jobs"][0]
    assert result["schema_version"] == 2 and result["job_total"] == 1
    assert job["episode_count"] == 1 and job["version_count"] == 2
    assert job["export_count"] == 2
    assert "--cut 12.5" in job["cmd"] and "--draft-prefix 批量" in job["cmd"]
    assert "--no-watch" in job["cmd"]
    assert not os.path.exists(runner.paths.WORK_ROOT)
    assert not os.path.exists(runner.paths.RUNS_FILE)


def test_v2_batch_no_verify_is_forwarded(console, tmp_path):
    payload = _payload(tmp_path, count=1)
    payload["jobs"][0]["export"]["verify"] = False
    cmd = console.preview(payload)["jobs"][0]["cmd"]
    assert "--no-verify" in cmd


def test_v2_explicit_job_values_are_not_overwritten_by_defaults(console, tmp_path):
    payload = _payload(tmp_path, count=1)
    payload["jobs"][0]["cut"] = 3
    payload["defaults"] = {
        "selection": {"mode": "all"}, "cut": 99, "draft_prefix": "默认",
        "versions": payload["jobs"][0]["versions"],
        "export": payload["jobs"][0]["export"], "ui": None,
    }
    normalized = console.normalize(payload)
    assert normalized["jobs"][0]["params"]["cut"] == 3


def test_v2_default_first_profile_is_resolved(console, tmp_path):
    payload = _payload(tmp_path, count=1)
    payload["jobs"][0]["versions"][0]["profile"] = ""
    normalized = console.normalize(payload)
    assert normalized["jobs"][0]["params"]["profiles"] == ["a", "b"]


def test_v2_inconsistent_clone_fallback_is_locatable_and_side_effect_free(console, tmp_path):
    payload = _payload(tmp_path, count=2)
    versions = payload["jobs"][1]["versions"]
    versions[1]["cover_fallback"] = "source"
    versions.append({"profile": "c", "cover_image": "", "cover_fallback": "abort"})
    with pytest.raises(batch_contract.BatchContractError) as exc:
        console.preview(payload)
    assert exc.value.code == "inconsistent_cover_fallback"
    assert exc.value.job_index == 1 and exc.value.field == "versions"
    assert not os.path.exists(runner.paths.WORK_ROOT)


def test_v2_ui_command_has_export_config_version_cover_and_no_watch(console, tmp_path):
    payload = _payload(tmp_path, mode="ui", count=1)
    out = tmp_path / "out"
    out.mkdir()
    cover = tmp_path / "b.jpg"
    cover.write_bytes(b"jpg")
    job = payload["jobs"][0]
    job["export"].update({"dir": str(out), "timeout_min": 88, "retries": 4})
    job["versions"][1]["cover_image"] = str(cover)
    preview = console.preview(payload)["jobs"][0]
    cmd = preview["cmd"]
    assert "--export-timeout 88" in cmd
    assert "--retries 4" in cmd
    assert f"--export-dir {out}" in cmd
    assert "--version-cover" in cmd and "b=" in cmd
    assert "--no-watch" in cmd
    assert preview["draft_name"]


def _run_fake_batch(console, params, monkeypatch, statuses, progress_samples=None,
                    stop_after_first=False, fail_scheduler=False):
    events = []
    active = [0]

    def fake_execute(child, _record_run=True):
        events.append(("start", child["id"]))
        active[0] += 1
        assert active[0] == 1
        child["status"] = "running"
        child["started_at"] = "now"
        child["stage"] = {"key": "build", "label": "建稿", "percent": 20}
        if progress_samples is not None:
            progress_samples.append(console.snapshot()["run"]["percent"])
            child["stage"]["percent"] = 80
            progress_samples.append(console.snapshot()["run"]["percent"])
        index = len([e for e in events if e[0] == "start"]) - 1
        if fail_scheduler and index == 0:
            active[0] -= 1
            raise RuntimeError("注入调度异常")
        status = statuses[index]
        child["status"] = status
        child["exit_code"] = 0 if status == "succeeded" else 1
        child["ended_at"] = "later"
        child["percent"] = 100 if status == "succeeded" else 80
        os.makedirs(child["workdir"], exist_ok=True)
        with open(child["log_path"], "w", encoding="utf-8") as f:
            f.write("fake child log\n")
        with open(child["cleanup_manifest_path"], "w", encoding="utf-8") as f:
            json.dump({"run_id": child["id"], "items": []}, f)
        events.append(("end", child["id"]))
        active[0] -= 1
        if stop_after_first and index == 0:
            # 停止发生在首剧刚退出、下一剧尚未 spawn 的窗口。
            console._stop_requested = True
            console._current["stop_requested"] = True

    monkeypatch.setattr(console, "_execute", fake_execute)
    console._execute_batch(console._current)
    return events


def test_batch_runs_in_order_single_active_and_one_history_record(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    events = _run_fake_batch(console, None, monkeypatch, ["succeeded", "succeeded"])
    ids = [j["id"] for j in run["jobs"]]
    assert events == [("start", ids[0]), ("end", ids[0]),
                      ("start", ids[1]), ("end", ids[1])]
    assert run["status"] == "succeeded" and run["outcome"] == "all_ok"
    assert len({j["workdir"] for j in run["jobs"]}) == 2
    for child in run["jobs"]:
        expected = os.path.join(run["workdir"], "jobs", child["id"])
        assert child["workdir"] == expected and child["workdir"] in child["cmd"]
    assert len({j["log_path"] for j in run["jobs"]}) == 2
    assert all(os.path.isfile(j["log_path"]) for j in run["jobs"])
    assert all(json.load(open(j["cleanup_manifest_path"], encoding="utf-8"))["parent_run_id"] == run["id"]
               for j in run["jobs"])
    history = console.history()
    assert len(history) == 1 and history[0]["id"] == run["id"]
    assert len(history[0]["jobs"]) == 2


def test_first_job_failure_continues_and_parent_is_partial(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    events = _run_fake_batch(console, None, monkeypatch, ["failed", "succeeded"])
    assert [e[0] for e in events].count("start") == 2
    assert run["jobs"][1]["status"] == "succeeded"
    assert run["status"] == "succeeded" and run["outcome"] == "partial"


def test_stop_while_queued_never_starts_a_child(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    called = []
    monkeypatch.setattr(console, "_execute", lambda *a, **k: called.append(a))
    assert console.stop()["stopped"] is True
    console._execute_batch(run)
    assert not called
    assert run["status"] == "stopped" and run["outcome"] == "stopped"
    assert all(j["status"] == "stopped" and j["not_started"] for j in run["jobs"])


def test_stop_while_running_does_not_start_next_job(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)

    def fake(child, _record_run=True):
        child["status"] = "stopped"
        child["started_at"] = "now"
        console.stop()

    monkeypatch.setattr(console, "_execute", fake)
    console._execute_batch(run)
    assert run["jobs"][1]["status"] == "stopped"
    assert run["jobs"][1]["not_started"] is True
    assert run["outcome"] == "stopped"


def test_stop_just_after_child_exit_does_not_start_next_job(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    events = _run_fake_batch(console, None, monkeypatch, ["succeeded", "succeeded"],
                             stop_after_first=True)
    assert [e for e in events if e[0] == "start"] == [("start", run["jobs"][0]["id"])]
    assert run["jobs"][1]["status"] == "stopped" and run["jobs"][1]["not_started"]
    assert run["outcome"] == "stopped"


def test_parent_progress_is_monotonic_and_reaches_100(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    samples = []
    _run_fake_batch(console, None, monkeypatch, ["succeeded", "succeeded"], samples)
    samples.append(console.snapshot()["run"]["percent"])
    assert samples == sorted(samples)
    assert samples[-1] == 100


def test_scheduler_exception_marks_failure_without_escaping(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    _run_fake_batch(console, None, monkeypatch, ["succeeded", "succeeded"], fail_scheduler=True)
    assert run["status"] == "failed" and run["outcome"] == "all_failed"
    assert run["error_class"] == "batch_scheduler"
    assert run["jobs"][1]["not_started"] is True


def test_failed_rerun_creates_new_parent_with_only_failed_jobs(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    _run_fake_batch(console, None, monkeypatch, ["failed", "succeeded"])
    monkeypatch.setattr(console, "_enqueue", lambda new: new)
    new = console.rerun(run["id"], scope="failed")
    assert new["id"] != run["id"] and new["rerun_of"] == run["id"]
    assert len(new["jobs"]) == 1
    assert new["jobs"][0]["series_dir"] == run["jobs"][0]["series_dir"]


def test_failed_rerun_with_job_id_reruns_only_that_child(console, tmp_path, monkeypatch):
    """行内「重新执行」指定 job_id：两部都失败时，只重跑被点中的那一条。"""
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    _run_fake_batch(console, None, monkeypatch, ["failed", "failed"])
    monkeypatch.setattr(console, "_enqueue", lambda new: new)
    target = run["jobs"][1]["id"]
    new = console.rerun(run["id"], scope="failed", job_id=target)
    assert new["rerun_of"] == run["id"]
    assert len(new["jobs"]) == 1
    # 物化参数取自原批次同序号的 job（index 对齐），即第二部剧
    assert new["jobs"][0]["series_dir"] == run["jobs"][1]["series_dir"]


def test_failed_rerun_with_job_id_rejects_non_failed_child(console, tmp_path, monkeypatch):
    """指定了 job_id 但该子任务已成功 / 不存在 → 拒绝，避免误重跑成功剧。"""
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    _run_fake_batch(console, None, monkeypatch, ["failed", "succeeded"])
    monkeypatch.setattr(console, "_enqueue", lambda new: new)
    succeeded_id = run["jobs"][1]["id"]
    with pytest.raises(ValueError):
        console.rerun(run["id"], scope="failed", job_id=succeeded_id)
    with pytest.raises(ValueError):
        console.rerun(run["id"], scope="failed", job_id="no-such-job")


def test_reconcile_unknown_pid_start_window_never_restarts_job(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "running"
    run["current_job_id"] = run["jobs"][0]["id"]
    run["jobs"][0]["not_started"] = False  # 已进入启动窗口，但 PID 尚未落盘

    def no_thread(*args, **kwargs):
        raise AssertionError("PID 不明时不得创建续跑/新任务线程")

    monkeypatch.setattr(runner.threading, "Thread", no_thread)
    console._reconcile_batch(run)
    assert run["status"] == "failed" and run["outcome"] == "all_failed"
    assert run["jobs"][0]["error_class"] == "console_restart_unknown_pid"
    assert all(j["status"] == "failed" for j in run["jobs"])


def test_initial_state_write_failure_prevents_any_spawn(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    called = []
    monkeypatch.setattr(console, "_record", lambda rec: False)
    monkeypatch.setattr(console, "_execute", lambda *a, **k: called.append(a))
    console._execute_batch(run)
    assert not called
    assert run["status"] == "failed" and run["outcome"] == "all_failed"
    assert all(j["not_started"] for j in run["jobs"])


def test_pid_write_failure_kills_only_current_child(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    child = run["jobs"][0]
    killed = []

    class Proc:
        pid = 7654

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda cmd, **kwargs: killed.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(runner.status, "pid_state", lambda pid: "dead")
    monkeypatch.setattr(console, "_record", lambda rec: False)
    monkeypatch.setattr(console, "_cleanup_lock", lambda rec: None)
    monkeypatch.setattr(console, "_cleanup_partial_accounts", lambda rec: None)
    console._execute(child, _record_run=False)
    assert child["_batch_record_failed"] is True
    assert child["status"] == "failed"
    assert killed == [["taskkill", "/PID", "7654", "/T", "/F"]]
    assert console._queue_halted is False


@pytest.mark.parametrize("failure", ("nonzero", "exception", "alive"))
def test_unconfirmed_pid_stop_halts_queue_and_new_submissions(
        console, tmp_path, monkeypatch, failure):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    child = run["jobs"][0]

    class Proc:
        pid = 7654

    proc = Proc()

    def kill(cmd, **kwargs):
        if failure == "exception":
            raise OSError("注入 taskkill 异常")
        return SimpleNamespace(returncode=0 if failure == "alive" else 128)

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(runner.subprocess, "run", kill)
    # 返回码与 PID 终态任一不符合预期，都属于停止未确认。
    monkeypatch.setattr(runner.status, "pid_state",
                        lambda pid: "alive" if failure == "alive" else "dead")
    monkeypatch.setattr(console, "_record", lambda rec: False)
    monkeypatch.setattr(console, "_cleanup_lock", lambda rec: None)
    monkeypatch.setattr(console, "_cleanup_partial_accounts", lambda rec: None)
    console._execute(child, _record_run=False)

    assert child["_batch_stop_unconfirmed"] is True
    assert console._queue_halted is True
    assert console._proc is proc

    queued = runner.Runner._make_run(child["params"], "queued-after-halt")

    class OneRunQueue:
        def __init__(self):
            self.items = [queued, None]

        def get(self):
            return self.items.pop(0)

    console._queue = OneRunQueue()
    called = []
    monkeypatch.setattr(console, "_execute", lambda *a, **k: called.append(a))
    console._loop()
    assert not called
    assert queued["status"] == "failed"
    assert queued["error_class"] == "process_stop_unconfirmed"
    with pytest.raises(ValueError, match="停止状态未确认"):
        runner.Runner._enqueue(console, queued)


def test_custom_export_dir_progress_feeds_parent_percent(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "running"
    child = run["jobs"][0]
    child["status"] = "running"
    child["draft_name"] = "唯一进度草稿"
    child["stage"] = {"key": "export", "label": "导出", "percent": 90}
    export_dir = tmp_path / "custom-progress"
    progress = export_dir / child["draft_name"] / f"{child['draft_name']}.mp4.progress.json"
    progress.parent.mkdir(parents=True)
    progress.write_text(json.dumps({"percent_value": 50}), encoding="utf-8")
    child["params"]["export_dir"] = str(export_dir)
    snap = console.snapshot()["run"]
    assert snap["jobs"][0]["percent"] == 95
    assert snap["percent"] == 47.5


def test_reconcile_attaches_living_child_without_respawning(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "running"
    run["_pid"] = 4321
    run["jobs"][0]["status"] = "running"
    monkeypatch.setattr(runner.status, "pid_state", lambda pid: "alive")
    created = []

    class FakeThread:
        def __init__(self, target=None, name=None, args=(), daemon=None):
            created.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(runner.threading, "Thread", FakeThread)
    console._reconcile_batch(run)
    assert created[0][0] == console._resume_batch
    assert created[0][1] == (run, 0, True)
    assert run["jobs"][0]["_pid"] == 4321


def test_reconcile_dead_child_uses_log_and_conservatively_continues(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "running"
    run["_pid"] = 4321
    first = run["jobs"][0]
    first["status"] = "running"
    os.makedirs(os.path.dirname(first["log_path"]), exist_ok=True)
    with open(first["log_path"], "w", encoding="utf-8") as f:
        f.write("✅ 全部完成\n")
    monkeypatch.setattr(runner.status, "pid_state", lambda pid: "dead")
    created = []

    class FakeThread:
        def __init__(self, target=None, name=None, args=(), daemon=None):
            created.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(runner.threading, "Thread", FakeThread)
    console._reconcile_batch(run)
    assert first["status"] == "succeeded"
    assert created[0][1] == (run, 1, False)


def test_parent_clean_uses_child_ledgers_not_parent_draft_ownership(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "succeeded"
    monkeypatch.setattr(runner.Runner, "get_run", staticmethod(lambda rid: run))
    calls = []

    def fake_clean(rec, include_drafts=False):
        calls.append((rec["id"], include_drafts))
        return {"removed": [], "freed": 0, "planned": [], "blocked": [], "failed": [],
                "warnings": [], "notes": [], "residual": 0, "residual_drafts": [],
                "audit_path": ""}

    monkeypatch.setattr(runner.Runner, "_clean_record", staticmethod(fake_clean))
    result = console.clean_run(run["id"], include_drafts=True)
    assert calls == [(run["jobs"][0]["id"], True), (run["jobs"][1]["id"], True),
                     (run["id"], False)]
    assert "2 个子账本" in result["notes"][0]


def test_child_clean_targets_single_job_and_writes_back_marker(
        console, tmp_path, monkeypatch):
    """子任务清理只清目标子账本，并把 cleaned_* 标记写回父记录里的对应 job。"""
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "succeeded"
    run["jobs"][0]["status"] = "failed"
    run["jobs"][1]["status"] = "succeeded"
    child_id = run["jobs"][0]["id"]
    monkeypatch.setattr(runner.Runner, "get_run", staticmethod(lambda rid: run))
    calls = []

    def fake_clean(rec, include_drafts=False, write_back=True):
        calls.append((rec["id"], include_drafts, write_back))
        return {"removed": ["x"], "freed": 10, "planned": [], "blocked": [],
                "failed": [], "warnings": [], "notes": [], "residual": 0,
                "residual_drafts": [], "audit_path": "",
                "cleaned": {"cleaned_at": "2026-11-30T00:00:00", "cleaned_count": 1,
                            "cleaned_residual": 0}}

    appended = []
    monkeypatch.setattr(runner.Runner, "_clean_record", staticmethod(fake_clean))
    monkeypatch.setattr(runner.Runner, "_append_run_record",
                        staticmethod(lambda rec: appended.append(rec) or True))

    out = console.clean_run(run["id"], include_drafts=False, job_id=child_id)

    assert calls == [(child_id, False, False)]
    assert appended and appended[0]["jobs"][0]["cleaned_count"] == 1
    assert "cleaned_count" not in appended[0]["jobs"][1]
    assert out["removed"] == ["x"]


def test_child_clean_rejects_active_or_unknown_job(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    run["status"] = "succeeded"
    child_id = run["jobs"][0]["id"]
    monkeypatch.setattr(runner.Runner, "get_run", staticmethod(lambda rid: run))
    monkeypatch.setattr(runner.Runner, "_clean_record",
                        staticmethod(lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("不该清理"))))

    assert console.clean_run(run["id"], job_id="不存在的子任务") is False
    run["jobs"][0]["status"] = "running"
    assert console.clean_run(run["id"], job_id=child_id) == "active"
    run["jobs"][0]["status"] = "failed"
    run["status"] = "running"
    assert console.clean_run(run["id"], job_id=child_id) == "active"


def test_draft_version_dirs_enumerates_clones_and_excludes_manual_dirs(tmp_path):
    """按命名约定枚举「基础版 + 克隆版」，排除中文备份、纯数字/年份和文件。"""
    for name in ("base", "base_b", "base_c", "base_备份", "base_2024备份",
                 "base_2024", "base_123", "other"):
        (tmp_path / name).mkdir()
    (tmp_path / "base_file.txt").write_text("x", encoding="utf-8")
    got = runner.Runner._draft_version_dirs(str(tmp_path), "base")
    assert set(got) == {"base", "base_b", "base_c"}
    # 基础目录不存在、只剩克隆版时也要能枚举到克隆（j01 的实际场景）
    assert runner.Runner._draft_version_dirs(str(tmp_path), "不存在的基础名") == []


def test_real_parent_clean_never_enters_jobs_tree(console, tmp_path, monkeypatch):
    run = _capture_batch(console, console.normalize(_payload(tmp_path)), monkeypatch)
    child = run["jobs"][0]
    os.makedirs(run["workdir"], exist_ok=True)
    os.makedirs(child["workdir"], exist_ok=True)
    os.makedirs(os.path.dirname(run["log_path"]), exist_ok=True)
    projects = tmp_path / "projects"
    projects.mkdir()
    parent_temp = os.path.join(run["workdir"], "parent.tmp")
    parent_state = os.path.join(run["workdir"], "batch_state.json")
    child_temp = os.path.join(child["workdir"], "child.tmp")
    child_state = os.path.join(child["workdir"], "_state.json")
    child_artifact = os.path.join(child["workdir"], "artifact.mp4")
    for path in (parent_temp, parent_state, child_temp, child_state, child_artifact,
                 child["cleanup_manifest_path"], run["log_path"]):
        with open(path, "w", encoding="utf-8") as f:
            f.write("{}" if path.endswith(".json") else "data")

    monkeypatch.setattr(runner.paths, "known_roots", lambda: {"projects": str(projects)})
    real_apply = runner._cleanup_engine.apply

    def apply_with_temp_audit(items, **kwargs):
        if not kwargs.get("dry_run"):
            kwargs["audit_path"] = str(tmp_path / "cleanup-audit.jsonl")
        return real_apply(items, **kwargs)

    monkeypatch.setattr(runner._cleanup_engine, "apply", apply_with_temp_audit)
    result = runner.Runner._clean_record(run)

    assert not os.path.exists(parent_temp)
    assert not os.path.exists(run["log_path"])
    assert os.path.isfile(parent_state)
    assert os.path.isfile(child_temp)
    assert os.path.isfile(child_state)
    assert os.path.isfile(child_artifact)
    assert os.path.isfile(child["cleanup_manifest_path"])
    assert result["residual"] == 0


def test_nested_manifest_reference_scan(console, tmp_path):
    child = tmp_path / "console" / "workdir" / "batch" / "jobs" / "batch-j01"
    child.mkdir(parents=True)
    draft = tmp_path / "draft"
    draft.mkdir()
    with open(child / "cleanup_manifest.json", "w", encoding="utf-8") as f:
        json.dump({"run_id": "batch-j01", "items": [
            {"scope": "draft", "path": str(draft), "run_id": "batch-j01"}]}, f)
    refs = console._console_draft_references()
    key = os.path.normcase(os.path.realpath(os.path.abspath(str(draft))))
    assert refs[key] == {"batch-j01"}
