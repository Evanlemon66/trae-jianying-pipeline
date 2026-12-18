# -*- coding: utf-8 -*-
"""Console 阶段识别：按链路选表 + 串流注入阶段的真实进度。

回归点：
- 串流开头的 `🧩 预设来源:` 只是配置回显（打印在注入之前），
  绝不能被当成「预设合并」推进阶段；
- 串流逐集注入/转封装时按 `📼` 行推进「建稿 · 注入视频 x/N」；
- UI 自动剪辑与串流各用一张阶段表，步骤名不会互相误匹配。
"""
import io
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONSOLE = os.path.join(_ROOT, "pipeline_ui", "console")
_PIPELINE = os.path.join(_ROOT, "pipeline")
for _path in (_CONSOLE, _PIPELINE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import manual_clean  # noqa: E402
import runner  # noqa: E402
from cleanup import audit, manifest  # noqa: E402


def _run(mode="batch"):
    return {"status": "running", "mode": mode, "last_line": "",
            "accounts": [], "account_total": 0, "account_index": 0}


def _feed(run, *lines):
    r = runner.Runner()
    for line in lines:
        r._handle_line(run, line)
    return run


def test_batch_preset_source_echo_is_not_a_stage():
    run = _feed(_run(), "  🧩 预设来源: presets.json / 默认组 a")
    assert run.get("stage") is None


def test_batch_inject_progress_follows_each_episode():
    run = _feed(
        _run(),
        "🎬 单草稿串流: 4 集 → 测试_第01-04集串流",
        "🎬 往已有草稿注入 4 个视频:",
    )
    assert run["stage"]["key"] == "build"
    assert run["stage"]["label"] == "建稿 · 注入视频 + 草稿初始化"

    _feed(run,
          "  🔧 自动转封装: 第1集.mp4 → 第1集.__jy_norm__.mp4",
          "  📼 第1集.__jy_norm__.mp4  →  46.21s  [0.00s - 46.21s]  1080x1920")
    assert run["stage"]["key"] == "build"
    assert run["stage"]["label"] == "建稿 · 注入视频 1/4"
    assert 1 <= run["stage"]["percent"] <= 7


def test_batch_presets_stage_only_on_real_merge():
    run = _feed(_run(), "━ [1] 加预设: 我的预设 ━━━━━━━━━━━━━━━━━")
    assert run["stage"]["key"] == "presets_cut"


def test_ui_uses_its_own_stage_table():
    # 串流专属行在 UI 链路里不产生阶段
    run = _feed(_run("ui"), "🎬 单草稿串流: 4 集 → 测试_第01-04集串流")
    assert run.get("stage") is None

    _feed(run, "▶️ 执行 [4] 识别+翻译字幕")
    assert run["stage"]["key"] == "asr"

    # 串流的「建稿 · 注入视频」不适用于 UI：注入行不推进阶段
    _feed(run, "  📼 第1集.mp4  →  46.21s  [0.00s - 46.21s]  1080x1920")
    assert run["stage"]["key"] == "asr"


def test_batch_ignores_ui_step_names():
    run = _feed(_run("batch"), "▶️ 执行 [1] 预设合并")
    assert run.get("stage") is None


def test_stage_tables_are_distinct():
    assert [s[0] for s in runner.STAGES] != [s[0] for s in runner.UI_STAGES]
    assert runner.stages_for("ui") is runner.UI_STAGES
    assert runner.stages_for("batch") is runner.STAGES


def test_export_only_stop_kills_registered_process_tree(monkeypatch, tmp_path):
    r = runner.Runner()
    r._record = Mock()
    proc = SimpleNamespace(pid=2468)
    taskkill = Mock()
    stopped = []
    monkeypatch.setattr(runner.subprocess, "run", taskkill)

    def fake_export(drafts, export_dir, timeout_min, verify, on_process):
        on_process(proc)
        stopped.append(r.stop())
        on_process(None)
        return {"demo": False}

    monkeypatch.setitem(sys.modules, "batch_runner", SimpleNamespace(
        _export_drafts_sequential=fake_export))
    run = {
        "id": "stop-export", "mode": "export_only", "status": "queued",
        "params": {"items": [{"draft": "demo", "profile": ""}],
                   "export_dir": str(tmp_path), "export_timeout": 1},
        "log_path": str(tmp_path / "run.log"),
        "drafts": [{"draft": "demo", "status": "pending"}],
        "artifacts": [],
    }
    r._current = run

    r._execute_export_only(run)

    assert stopped == [{"stopped": True, "pid": 2468}]
    assert run["status"] == "stopped"
    assert run["outcome"] == "stopped"
    assert run["percent"] == 0
    assert run["exit_code"] is None
    assert run.get("error_class") is None
    assert run["stop_requested"] is True
    assert r._proc is None
    assert taskkill.call_args.args[0] == [
        "taskkill", "/PID", "2468", "/T", "/F"]


@pytest.mark.parametrize("items, succeeded, expected_status, expected_outcome", [
    (["a", "b"], {"a", "b"}, "succeeded", "all_ok"),
    (["a", "b"], {"a"}, "failed", "partial"),
    (["a", "b"], set(), "failed", "all_failed"),
    (["a"], {"a"}, "succeeded", None),
])
def test_export_only_outcome_uses_unified_multi_target_states(
        monkeypatch, tmp_path, items, succeeded, expected_status, expected_outcome):
    r = runner.Runner()
    r._record = Mock()
    r._record_manifest = Mock()   # D6：避免单测写真实 _stream_manifests
    monkeypatch.setitem(sys.modules, "batch_runner", SimpleNamespace(
        _export_drafts_sequential=lambda drafts, *args, **kwargs: {
            drafts[0]: drafts[0] in succeeded}))
    run = {
        "id": "export-outcome", "mode": "export_only", "status": "queued",
        "params": {"items": [{"draft": d, "profile": ""} for d in items],
                   "export_dir": str(tmp_path), "export_timeout": 1},
        "log_path": str(tmp_path / "run.log"),
        "drafts": [{"draft": d, "status": "pending"} for d in items],
        "artifacts": [], "stop_requested": False,
    }

    r._execute_export_only(run)

    assert run["status"] == expected_status
    assert run["outcome"] == expected_outcome


def test_rebase_export_stop_kills_registered_process_tree(monkeypatch):
    r = runner.Runner()
    proc = Mock(pid=1357, returncode=-1)
    taskkill = Mock()
    monkeypatch.setattr(runner.subprocess, "run", taskkill)
    monkeypatch.setattr(runner.subprocess, "Popen", Mock(return_value=proc))
    r._current = {"status": "running", "stop_requested": False}

    # 停滞检测用 poll() 驱动：首次轮询即模拟用户点「停止」→ 杀掉进程树 → 进程退出
    def _poll():
        if not r._current.get("stop_requested"):
            r.stop()
        return -1

    proc.poll.side_effect = _poll

    ok, out_mp4, _ = r._rebase_then_export(
        "demo", "b", 1, io.StringIO(), cover_fallback="abort")

    assert (ok, out_mp4) == (False, None)
    assert r._proc is None
    assert taskkill.call_args.args[0] == [
        "taskkill", "/PID", "1357", "/T", "/F"]


def test_queued_stop_does_not_need_a_process(monkeypatch):
    r = runner.Runner()
    taskkill = Mock()
    monkeypatch.setattr(runner.subprocess, "run", taskkill)
    run = {"status": "queued", "stop_requested": False}
    r._current = run

    assert r.stop() == {"stopped": True, "pid": None}
    assert run["stop_requested"] is True
    taskkill.assert_not_called()


def test_queued_stopped_run_never_spawns(monkeypatch):
    r = runner.Runner()
    r._record = Mock()
    popen = Mock()
    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    run = {"id": "queued-stop", "mode": "batch", "status": "queued",
           "stop_requested": True, "percent": None}

    r._execute(run)

    assert run["status"] == "stopped"
    assert run["outcome"] == "stopped"
    assert "started_at" not in run
    assert run["ended_at"]
    popen.assert_not_called()
    r._record.assert_called_once_with(run)


def test_process_registration_rechecks_pending_stop(monkeypatch):
    r = runner.Runner()
    proc = SimpleNamespace(pid=9753)
    taskkill = Mock()
    monkeypatch.setattr(runner.subprocess, "run", taskkill)
    r._current = {"status": "running", "stop_requested": True}

    r._track_export_process(proc)

    assert r._proc is proc
    assert taskkill.call_args.args[0] == [
        "taskkill", "/PID", "9753", "/T", "/F"]


def test_history_and_delete_use_latest_run_state(tmp_path, monkeypatch):
    runs_file = tmp_path / "runs.jsonl"
    rows = [
        {"id": "other", "status": "succeeded"},
        {"id": "run-1", "status": "running"},
        {"id": "run-1", "status": "stopped", "ended_at": "2026-11-19T21:25:10"},
    ]
    runs_file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(runner.paths, "RUNS_FILE", str(runs_file))

    history = runner.Runner.history()

    assert [(r["id"], r["status"]) for r in history] == [
        ("run-1", "stopped"), ("other", "succeeded")]
    assert runner.Runner.get_run("run-1")["status"] == "stopped"
    assert runner.Runner.delete_run("run-1") is True
    remaining = [json.loads(line) for line in runs_file.read_text(encoding="utf-8").splitlines()]
    assert remaining == [{"id": "other", "status": "succeeded"}]


def test_delete_run_rejects_latest_active_state(tmp_path, monkeypatch):
    runs_file = tmp_path / "runs.jsonl"
    original = (json.dumps({"id": "run-1", "status": "stopped"}) + "\n"
                + json.dumps({"id": "run-1", "status": "running"}) + "\n")
    runs_file.write_text(original, encoding="utf-8")
    monkeypatch.setattr(runner.paths, "RUNS_FILE", str(runs_file))

    assert runner.Runner.delete_run("run-1") == "active"
    assert runs_file.read_text(encoding="utf-8") == original


def test_batch_command_uses_run_sandbox_and_explicit_ledger_opt_in(tmp_path):
    params = {
        "mode": "batch", "series_dir": str(tmp_path),
        "selection": {"mode": "all"}, "cut": None, "cover_image": "",
        "profiles": [], "cover_fallback": "abort", "export": True,
        "retries": 2, "export_timeout": 60, "draft_prefix": "", "delay": None,
    }

    cmd, _ = runner.Runner.build_command(params, "run-sandbox")

    workdir = str(runner.paths.WORK_ROOT.joinpath("run-sandbox")) \
        if hasattr(runner.paths.WORK_ROOT, "joinpath") else runner.os.path.join(
            runner.paths.WORK_ROOT, "run-sandbox")
    assert cmd[cmd.index("--workdir") + 1] == workdir
    assert "--register-artifacts" in cmd
    assert "--force" not in cmd and "--fresh" not in cmd and "--no-cache" not in cmd


def _history_cleanup_fixture(tmp_path, monkeypatch, *, rid="run-clean",
                             draft_name="demo", ledger=True, cache=True,
                             create_draft=True):
    work_root = tmp_path / "workdir"
    log_dir = tmp_path / "logs"
    projects = tmp_path / "projects"
    series = tmp_path / "series"
    work = work_root / rid
    work.mkdir(parents=True)
    log_dir.mkdir()
    projects.mkdir()
    series.mkdir()
    draft = projects / draft_name
    if create_draft:
        draft.mkdir()
        (draft / "draft_content.json").write_text(
            json.dumps({"materials": []}), encoding="utf-8")
    cache_file = work / "cache.bin"
    if cache:
        cache_file.write_bytes(b"cache")
    log = log_dir / (rid + ".log")
    log.write_text("log", encoding="utf-8")
    if ledger:
        if cache:
            manifest.record(str(work), str(cache_file), "intermediate", run_id=rid)
        if create_draft:
            manifest.record(
                str(work), str(draft), "draft", run_id=rid, draft=draft_name,
                owner={"kind": "draft", "ref": rid})
    rec = {"id": rid, "status": "failed", "series_dir": str(series),
           "params": {"series_dir": str(series), "draft_name": draft_name}}
    monkeypatch.setattr(runner.paths, "WORK_ROOT", str(work_root))
    monkeypatch.setattr(runner.paths, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(runner.paths, "known_roots", lambda: {
        "projects": str(projects), "series": str(series)})
    monkeypatch.setattr(runner.Runner, "get_run", staticmethod(
        lambda run_id: rec if run_id == rid else None))
    monkeypatch.setattr(runner.Runner, "_draft_activity", staticmethod(lambda _rid: ""))
    monkeypatch.setattr(audit, "default_path", lambda: str(tmp_path / "cleanup_audit.jsonl"))
    # 隔离 runs.jsonl：捕获 clean_run 回写的「已清理」标记，避免污染真实历史文件。
    captured = {}

    def _capture_record(snap):
        captured["last"] = snap

    monkeypatch.setattr(runner.Runner, "_append_run_record",
                        staticmethod(_capture_record))
    return SimpleNamespace(rid=rid, work=work, log=log, projects=projects,
                           draft=draft, cache=cache_file, captured=captured)


def test_history_clean_default_preserves_draft_and_writes_audit(tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)

    out = runner.Runner.clean_run(fx.rid)

    assert fx.draft.exists()
    assert not fx.cache.exists() and not fx.log.exists()
    assert out["blocked"] == [] and out["failed"] == []
    assert len(out["planned"]) == 2
    records = [json.loads(x) for x in (tmp_path / "cleanup_audit.jsonl")
               .read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1 and records[0]["action"] == "apply"
    assert all(it["scope"] != "draft" for it in records[0]["items"])


def test_history_clean_marks_run_record_with_audit(tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)

    runner.Runner.clean_run(fx.rid)

    snap = fx.captured.get("last")
    assert snap is not None, "clean_run 应回写「已清理」标记到 run 记录"
    assert snap["id"] == fx.rid
    assert snap["cleaned_at"]  # 非空本地时间戳
    assert snap["cleaned_count"] >= 1
    assert snap["cleaned_blocked"] == 0
    assert snap["cleaned_failed"] == 0
    assert snap["cleaned_include_drafts"] is False
    # 清理后复查：普通清理不动草稿，但中间文件/日志应清干净 → 零残留
    assert snap["cleaned_residual"] == 0
    assert snap["cleaned_residual_drafts"] == []
    # 原始字段应保留，不被清理标记覆盖丢失
    assert snap["status"] == "failed"


def test_history_clean_include_drafts_deletes_only_owned_draft(tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert not fx.draft.exists()
    assert not fx.cache.exists() and not fx.log.exists()
    assert out["blocked"] == [] and out["failed"] == []
    assert out["include_drafts"] is True
    assert out["residual"] == 0 and out["residual_drafts"] == []
    audit_rec = json.loads((tmp_path / "cleanup_audit.jsonl")
                           .read_text(encoding="utf-8").splitlines()[0])
    assert "draft" in {it["scope"] for it in audit_rec["items"]}


@pytest.mark.parametrize("entry_run,owner_run", [
    ("other", "run-clean"), ("run-clean", "other")])
def test_history_clean_include_drafts_blocks_wrong_ownership(
        tmp_path, monkeypatch, entry_run, owner_run):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)
    manifest.record(str(fx.work), str(fx.draft), "draft", run_id=entry_run,
                    draft="demo", owner={"kind": "draft", "ref": owner_run})

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert fx.draft.exists()
    assert any("归属" in b["reason"] for b in out["blocked"])
    # 草稿没删掉 → 复查必须报残留，界面才会保留「清理」入口
    assert out["residual"] >= 1
    assert "demo" in out["residual_drafts"]


def test_history_clean_include_drafts_blocks_other_run_reference(tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)
    other = tmp_path / "workdir" / "other"
    other.mkdir()
    manifest.record(str(other), str(fx.draft), "draft", run_id="other",
                    draft="demo", owner={"kind": "draft", "ref": "other"})

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert fx.draft.exists()
    assert any("其他 run" in b["reason"] for b in out["blocked"])


def test_history_clean_include_drafts_blocks_other_draft_media_reference(
        tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch, cache=False)
    media = fx.draft / "assets" / "a.mp4"
    media.parent.mkdir()
    media.write_bytes(b"video")
    other = fx.projects / "other"
    other.mkdir()
    (other / "draft_content.json").write_text(json.dumps({
        "materials": {"videos": [{"path": str(media)}]}}), encoding="utf-8")

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert fx.draft.exists()
    assert any("other" in b["reason"] for b in out["blocked"])


def test_history_clean_include_drafts_blocks_activity_and_draft_root(
        tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(runner.Runner, "_draft_activity",
                        staticmethod(lambda _rid: "任务仍在运行"))

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert fx.draft.exists()
    assert any("仍在运行" in b["reason"] for b in out["blocked"])

    root_fx = _history_cleanup_fixture(
        tmp_path / "root", monkeypatch, rid="root-run", draft_name="projects",
        create_draft=False, cache=False)
    manifest.record(str(root_fx.work), str(root_fx.projects), "draft",
                    run_id="root-run", draft="projects",
                    owner={"kind": "draft", "ref": "root-run"})
    out = runner.Runner.clean_run("root-run", include_drafts=True)

    assert root_fx.projects.exists()
    assert any("直接子目录" in b["reason"] for b in out["blocked"])


def test_history_clean_old_run_does_not_guess_draft_ownership(tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch, ledger=False)

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert fx.draft.exists()
    assert out["notes"] and "未按草稿名" in out["notes"][0]


def test_history_clean_fallback_does_not_claim_unregistered_clone(tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch, ledger=False)
    (fx.work / "cleanup_manifest.json").write_text(json.dumps({
        "version": 2, "run_id": fx.rid, "draft_names": ["demo"], "items": []
    }), encoding="utf-8")
    clone = fx.projects / "demo_b"
    clone.mkdir()
    (clone / "draft_content.json").write_text(
        json.dumps({"materials": {}}), encoding="utf-8")

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert not fx.draft.exists()  # draft_names 明确登记的基础版可以回退认领
    assert clone.exists()         # 只有同前缀，没有当前 run 的明确归属
    assert any(b["path"] == str(clone) and "归属" in b["reason"]
               for b in out["blocked"])
    assert "demo_b" in out["residual_drafts"]


def test_history_clean_merges_registered_clone_fallback_with_ledger_base(
        tmp_path, monkeypatch):
    fx = _history_cleanup_fixture(tmp_path, monkeypatch)
    clone = fx.projects / "demo_b"
    clone.mkdir()
    (clone / "draft_content.json").write_text(
        json.dumps({"materials": {}}), encoding="utf-8")
    ledger = manifest.load(str(fx.work))
    ledger["draft_names"].append("demo_b")  # 有名称归属，没有 scope=draft 条目
    (fx.work / "cleanup_manifest.json").write_text(
        json.dumps(ledger), encoding="utf-8")

    out = runner.Runner.clean_run(fx.rid, include_drafts=True)

    assert not fx.draft.exists() and not clone.exists()
    assert out["blocked"] == [] and out["failed"] == []
    assert out["residual"] == 0 and out["residual_drafts"] == []


def test_archive_plan_token_preserves_include_drafts_option(monkeypatch, tmp_path):
    import app as console_app

    calls = []

    def fake_cli(args, timeout=900):
        calls.append(args)
        return 0, "[计划] draft_dir: C:\\safe\\demo (1KB)", ["stream_manifest.py"] + args

    monkeypatch.setattr(console_app, "_run_manifest_cli", fake_cli)
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload

    planned = handler._handle_plan({
        "action": "clean", "draft": "demo", "include_drafts": True})
    assert planned["include_drafts"] is True
    assert "--include-drafts" in calls[-1] and "--dry-run" in calls[-1]
    executed = handler._handle_execute({"token": planned["token"]})
    assert executed["include_drafts"] is True
    assert "--include-drafts" in calls[-1] and "--dry-run" not in calls[-1]

    planned = handler._handle_plan({
        "action": "clean", "draft": "demo", "include_drafts": True,
        "intermediates_only": True})
    # 「连草稿清理」= intermediates_only + include_drafts：保留成品、删除草稿，
    # include_drafts 应原样保留并下发（见 manual_clean.allow_drafts）。
    assert planned["include_drafts"] is True
    assert "--intermediates-only" in calls[-1]
    assert "--include-drafts" in calls[-1]


def test_archive_clean_plan_keeps_both_steps_under_one_token(monkeypatch, tmp_path):
    import app as console_app

    calls = []
    text = "\n".join([
        "  ── 步骤 1/2：归档成品 ──",
        "  [计划] series_dir: C:\\safe\\demo (1KB)",
        "  ── 步骤 2/2：清理（中间产物 + 草稿，成品不动）──",
        "  [计划] jycache_dir: C:\\safe\\cache (2KB)"
        "（待删除——需在草稿删除成功后执行: demo）",
        '[plan-meta] {"action": "delete", "label": "jycache_dir", '
        '"kind": "jycache_dir", "path": "C:\\\\safe\\\\cache", "reason": "x", '
        '"depends_on": ["C:\\\\safe\\\\demo"], "draft_dependencies": ["demo"]}',
    ])

    def fake_cli(args, timeout=900):
        calls.append(args)
        return 0, text, ["stream_manifest.py"] + args

    monkeypatch.setattr(console_app, "_run_manifest_cli", fake_cli)
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload

    planned = handler._handle_plan({
        "action": "archive_clean", "draft": "demo", "include_drafts": True,
        "extra_drafts": ["other"]})
    assert calls[-1][0] == "archive" and "archive_clean" not in calls[-1]
    assert "--clean-after" in calls[-1] and "--include-drafts" in calls[-1]
    assert calls[-1][calls[-1].index("--extra-draft") + 1] == "other"
    assert planned["steps"] == ["archive", "clean"]
    assert planned["plan"]["move"] and planned["plan"]["move"][0]["label"] == "series_dir"
    assert planned["plan"]["delete"][0]["label"] == "jycache_dir"
    assert planned["plan"]["delete"][0]["meta"]["draft_dependencies"] == ["demo"]

    executed = handler._handle_execute({"token": planned["token"]})
    assert "--dry-run" not in calls[-1] and "--clean-after" in calls[-1]
    assert executed["steps"] == [{"step": "archive", "exit_code": 0},
                                 {"step": "clean", "exit_code": 0}]
    rows = [json.loads(x) for x in
            (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in rows] == ["plan", "execute"]
    assert rows[1]["steps"][1]["step"] == "clean"


def test_archive_clean_runs_clean_independently_when_archive_blocked(monkeypatch, tmp_path):
    # 2026-12-01 起 archive 失败不再跳过清理：clean 有独立校验，永远单独执行。
    # 归档受阻（rc=1）时清理步骤仍报告 exit_code=0，而非 None（旧行为）。
    import app as console_app

    text = "\n".join([
        "  ── 步骤 1/2：归档成品 ──",
        "  [冲突] demo: 成品三件套不完整",
        "  ── 步骤 2/2：清理（仅中间产物，成品不动）──",
        "  [完成] 清理完成：归档受阻也照常清理产物",
    ])
    monkeypatch.setattr(
        console_app, "_run_manifest_cli",
        lambda args, timeout=900: (1, text, ["stream_manifest.py"] + args))
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload

    planned = handler._handle_plan({"action": "archive_clean", "draft": "demo"})
    executed = handler._handle_execute({"token": planned["token"]})

    assert executed["steps"] == [{"step": "archive", "exit_code": 1},
                                 {"step": "clean", "exit_code": 0}]


def test_archive_plan_include_drafts_rejects_missing_draft_evidence(monkeypatch, tmp_path):
    import app as console_app

    monkeypatch.setattr(
        console_app, "_run_manifest_cli",
        lambda args, timeout=900: (
            0, "[计划] export_file: C:\\safe\\demo.mp4 (1KB)",
            ["stream_manifest.py"] + args))
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload

    with pytest.raises(ValueError, match="没有可核验的草稿路径"):
        handler._handle_plan({
            "action": "clean", "draft": "demo", "include_drafts": True})

    assert console_app.PLANS == {}


# ── 本批（实时收起 / 台账标志 / 批量 / 仅导出台账）focused 单测 ──────────

def _w(tmp, name, data):
    (tmp / (name + ".json")).write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_manifest_list_flags_real_products_and_residue(tmp_path, monkeypatch):
    import status
    monkeypatch.setattr(status, "MANIFEST_DIR", str(tmp_path))

    # 新鲜台账必须确有成品才可归档，空路径不再形成可处理项。
    fresh_export = tmp_path / "fresh.mp4"
    fresh_export.write_bytes(b"video")
    _w(tmp_path, "fresh", {"draft_name": "fresh",
                           "paths": {"export_file": str(fresh_export)}, "versions": {}})
    _w(tmp_path, "missing", {"draft_name": "missing", "paths": {
        "export_file": str(tmp_path / "missing.mp4"),
        "draft_dir": str(tmp_path / "missing_draft"),
        "workdir": str(tmp_path / "missing_work"),
        "jycache_dir": str(tmp_path / "missing_cache")},
        "versions": {"a": {"state": "ready"}}})

    # 归档成品路径即使大小写、斜杠或 .. 不同，也不能误算为待清理成品。
    pool = tmp_path / "pool"
    pool.mkdir()
    archived_export = pool / "Done.MP4"
    archived_export.write_bytes(b"video")
    archived_name = "done.mp4" if os.name == "nt" else "Done.MP4"
    done_export = os.path.join(str(tmp_path), "pool", "..", "pool", archived_name)
    archived_version = {"state": "archived", "export_file": str(archived_export),
                        "archived_to": str(pool)}
    _w(tmp_path, "done", {"draft_name": "done",
                          "paths": {"export_file": done_export},
                          "versions": {"a": archived_version}})

    # 已归档但仍有中间目录时允许补清理；cleaned 后仍在的原成品也可再清。
    work = tmp_path / "work"
    work.mkdir()
    _w(tmp_path, "archived_residue", {"draft_name": "archived_residue",
                                      "paths": {"export_file": str(archived_export),
                                                "workdir": str(work)},
                                      "versions": {"a": archived_version}})
    cleaned_export = tmp_path / "cleaned.mp4"
    cleaned_export.write_bytes(b"video")
    _w(tmp_path, "cleaned_export", {"draft_name": "cleaned_export",
                                    "paths": {"export_file": str(cleaned_export)},
                                    "versions": {"a": {"state": "cleaned"}}})

    out = {m["draft"]: m for m in status.manifest_list()}
    assert out["fresh"]["archive_ready"] is True
    assert out["fresh"]["has_residue"] is True
    assert out["missing"]["archive_ready"] is False
    assert out["missing"]["has_residue"] is False
    assert out["done"]["archive_ready"] is False
    assert out["done"]["has_residue"] is False
    assert out["archived_residue"]["archive_ready"] is False
    assert out["archived_residue"]["has_residue"] is True
    assert out["cleaned_export"]["archive_ready"] is False
    assert out["cleaned_export"]["has_residue"] is True


def test_snapshot_hides_terminal_after_retention():
    import time as _t
    r = runner.Runner()
    old = _t.strftime("%Y-%m-%dT%H:%M:%S", _t.localtime(_t.time() - 31 * 60))
    now = _t.strftime("%Y-%m-%dT%H:%M:%S")
    r._current = {"id": "old", "status": "succeeded", "ended_at": old, "mode": "batch"}
    snap = r.snapshot()
    assert snap["run"] is None
    assert snap["current_dismissed"]["id"] == "old"
    assert snap["current_dismissed"]["reason"] == "retention"
    # 终态但未超时 → 仍展示
    r._current = {"id": "new", "status": "succeeded", "ended_at": now, "mode": "batch"}
    assert r.snapshot()["run"] is not None
    # 运行中永不收起
    r._current = {"id": "run", "status": "running", "mode": "batch"}
    assert r.snapshot()["run"] is not None


def test_export_only_records_manifest_on_success(tmp_path, monkeypatch):
    r = runner.Runner()
    r._record = Mock()
    r._record_manifest = Mock()
    monkeypatch.setitem(sys.modules, "batch_runner", SimpleNamespace(
        _export_drafts_sequential=lambda drafts, *a, **k: {drafts[0]: True}))
    import export_config
    monkeypatch.setattr(export_config, "export_mp4_path",
                        lambda draft, d: str(tmp_path / f"{draft}.mp4"))
    monkeypatch.setattr(export_config, "get_projects_root",
                        lambda: str(tmp_path / "proj"))
    run = {"id": "e", "mode": "export_only", "status": "queued",
           "params": {"items": [{"draft": "hit", "profile": ""}],
                      "export_dir": str(tmp_path), "export_timeout": 1},
           "log_path": str(tmp_path / "r.log"),
           "drafts": [{"draft": "hit", "status": "pending"}],
           "artifacts": [], "stop_requested": False}
    r._execute_export_only(run)
    r._record_manifest.assert_called_once()
    args = r._record_manifest.call_args.args
    assert args[0] == "hit"
    assert args[1].endswith("hit.mp4")


def test_export_only_no_manifest_on_failure(tmp_path, monkeypatch):
    r = runner.Runner()
    r._record = Mock()
    r._record_manifest = Mock()
    monkeypatch.setitem(sys.modules, "batch_runner", SimpleNamespace(
        _export_drafts_sequential=lambda drafts, *a, **k: {}))
    run = {"id": "e", "mode": "export_only", "status": "queued",
           "params": {"items": [{"draft": "miss", "profile": ""}],
                      "export_dir": str(tmp_path), "export_timeout": 1},
           "log_path": str(tmp_path / "r.log"),
           "drafts": [{"draft": "miss", "status": "pending"}],
           "artifacts": [], "stop_requested": False}
    r._execute_export_only(run)
    r._record_manifest.assert_not_called()


def test_batch_plan_aggregates_per_draft(monkeypatch, tmp_path):
    import app as console_app
    monkeypatch.setattr(
        console_app, "_run_manifest_cli",
        lambda args, timeout=900: (
            0, "[计划] export_file: C:\\safe\\x.mp4 (1KB)",
            ["stream_manifest.py"] + args))
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload
    res = handler._handle_plan({"action": "archive", "drafts": ["d1", "d2"]})
    assert res["drafts"] == ["d1", "d2"]
    assert len(res["per_draft"]) == 2
    assert [pd["draft"] for pd in res["per_draft"]] == ["d1", "d2"]
    assert "totals" in res and "actionable" in res


def test_batch_plan_ignores_stale_primary_when_drafts_nonempty(monkeypatch, tmp_path):
    import app as console_app
    calls = []

    def fake_cli(args, timeout=900):
        calls.append(args)
        return 0, "[计划] export_file: C:\\safe\\x.mp4 (1KB)", ["stream_manifest.py"] + args

    monkeypatch.setattr(console_app, "_run_manifest_cli", fake_cli)
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload

    res = handler._handle_plan({
        "action": "archive", "draft": "已取消的A", "drafts": ["保留的B"]})

    assert res["draft"] == "保留的B" and res["drafts"] == ["保留的B"]
    assert len(calls) == 1
    assert calls[0][calls[0].index("--job") + 1] == "保留的B"


def test_batch_execute_aggregates_results(monkeypatch, tmp_path):
    import app as console_app
    monkeypatch.setattr(
        console_app, "_run_manifest_cli",
        lambda args, timeout=900: (0, "ok", ["stream_manifest.py"] + args))
    monkeypatch.setattr(console_app, "PLANS", {})
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(console_app, "RUNNER", SimpleNamespace(
        snapshot=lambda: {"run": None, "queue": 0}))
    handler = object.__new__(console_app.Handler)
    handler._json = lambda payload: payload
    planned = handler._handle_plan({"action": "clean", "drafts": ["d1", "d2"]})
    executed = handler._handle_execute({"token": planned["token"]})
    assert len(executed["results"]) == 2
    assert executed["drafts"] == ["d1", "d2"]


def test_read_manual_ops_only_executes_reversed(tmp_path, monkeypatch):
    import app as console_app
    f = tmp_path / "audit.jsonl"
    f.write_text("\n".join([
        json.dumps({"ts": "2024-01-01T00:00:00", "event": "plan", "token": "p"}),
        json.dumps({"ts": "2024-01-01T00:01:00", "event": "execute",
                    "token": "t1", "action": "archive", "draft": "d",
                    "exit_code": 0, "steps": []}),
        json.dumps({"ts": "2024-01-01T00:02:00", "event": "execute",
                    "token": "t2", "action": "clean", "drafts": ["a", "b"],
                    "exit_code": 0, "results": []}),
    ]) + "\n", encoding="utf-8")
    monkeypatch.setattr(console_app, "AUDIT_FILE", str(f))
    rows = console_app._read_manual_ops(limit=100)
    assert [r["token"] for r in rows] == ["t2", "t1"]


def _manual_reference_fixture(tmp_path, monkeypatch, *, external=False):
    projects = tmp_path / "projects"
    source = tmp_path / "series" / "demo"
    cache = source / "__jycache__"
    work = tmp_path / "work" / "demo"
    manifests_dir = tmp_path / "manifests"
    cache.mkdir(parents=True)
    work.mkdir(parents=True)
    manifests_dir.mkdir()
    media = cache / "s1.mp4"
    media.write_bytes(b"video")

    def make_draft(name, references=True):
        draft = projects / name
        draft.mkdir(parents=True)
        videos = [{"path": str(media)}] if references else []
        (draft / "draft_content.json").write_text(json.dumps({
            "materials": {"videos": videos}}), encoding="utf-8")
        return draft

    manifests = {}
    index = {}
    for prof, name in (("a", "demo"), ("b", "demo_b")):
        draft = make_draft(name)
        data = {"draft_name": name, "paths": {
            "source_dir": str(source), "jycache_dir": str(cache),
            "workdir": str(work), "draft_dir": str(draft)},
            "versions": {prof: {"state": "cleaned"}}}
        manifests[name] = (str(manifests_dir / (name + ".json")), data)
        (manifests_dir / (name + ".json")).write_text(
            json.dumps(data), encoding="utf-8")
        index[prof] = {"draft": name, "draft_dir": str(draft),
                       "export_file": "", "export_dir": "", "state": "cleaned"}
    other = make_draft("other", references=external) if external else None
    unrelated = make_draft("unrelated", references=False)

    monkeypatch.setattr(manual_clean, "_drafts_root", lambda: str(projects))
    monkeypatch.setattr(manual_clean.export_config, "get_export_dir",
                        lambda: str(tmp_path / "exports"))
    monkeypatch.setattr(manual_clean.sm, "MANIFEST_DIR", str(manifests_dir))
    return SimpleNamespace(projects=projects, source=source, cache=cache, work=work,
                           manifests=manifests, index=index, other=other,
                           unrelated=unrelated)


def _cache_item(items):
    return next(it for it in items if it["label"] == "jycache_dir")


def test_manual_clean_all_referencers_in_plan_create_delete_dependency(
        tmp_path, monkeypatch):
    fx = _manual_reference_fixture(tmp_path, monkeypatch)

    items, conflicts, errors = manual_clean.build_plan(
        fx.index, ["demo", "demo_b"], fx.manifests, include_drafts=True)

    assert not conflicts and not errors
    cache = _cache_item(items)
    assert cache["action"] == "delete"
    assert set(cache["draft_dependencies"]) == {"demo", "demo_b"}
    assert set(cache["depends_on"]) == {
        os.path.join(str(fx.projects), "demo"),
        os.path.join(str(fx.projects), "demo_b")}
    assert "需在草稿删除成功后执行" in cache["reason"]


def test_manual_clean_partial_referencers_can_be_verified_and_added(
        tmp_path, monkeypatch):
    fx = _manual_reference_fixture(tmp_path, monkeypatch, external=True)

    items, _, errors = manual_clean.build_plan(
        fx.index, ["demo", "demo_b"], fx.manifests, include_drafts=True)
    cache = _cache_item(items)
    assert not errors and cache["action"] == "keep"
    assert [r["draft"] for r in cache["referencers"]] == ["other"]
    assert cache["referencers"][0]["selectable"] is True
    assert set(cache["planned_referencers"]) == {"demo", "demo_b"}

    items, _, errors = manual_clean.build_plan(
        fx.index, ["demo", "demo_b"], fx.manifests, include_drafts=True,
        extra_drafts=["other"])
    cache = _cache_item(items)
    assert not errors and cache["action"] == "delete"
    assert set(cache["draft_dependencies"]) == {"demo", "demo_b", "other"}
    assert any(it["action"] == "delete" and it.get("draft") == "other"
               for it in items)


def test_manual_clean_rejects_unrelated_or_unverifiable_extra_draft(
        tmp_path, monkeypatch):
    fx = _manual_reference_fixture(tmp_path, monkeypatch, external=True)

    for selected in ("unrelated", "../outside"):
        items, _, errors = manual_clean.build_plan(
            fx.index, ["demo", "demo_b"], fx.manifests, include_drafts=True,
            extra_drafts=[selected])
        assert errors == [selected]
        assert _cache_item(items)["action"] == "keep"
        assert not any(it["action"] == "delete" and it.get("draft") == selected
                       for it in items)


def test_manual_clean_failed_draft_skips_dependent_intermediate(
        tmp_path, monkeypatch, capsys):
    fx = _manual_reference_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(manual_clean.mg, "acquire_export_lock",
                        lambda _owner: (True, ""))
    monkeypatch.setattr(manual_clean.mg, "release_export_lock", lambda: None)
    real_rmtree = manual_clean.shutil.rmtree
    base_draft = str(fx.projects / "demo")

    def fail_base(path, ignore_errors=False):
        if os.path.normcase(os.path.realpath(path)) == os.path.normcase(
                os.path.realpath(base_draft)):
            return
        return real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(manual_clean.shutil, "rmtree", fail_base)

    rc = manual_clean.run("demo", include_drafts=True)

    assert rc == 1
    assert os.path.isdir(base_draft)
    assert not (fx.projects / "demo_b").exists()
    assert fx.cache.exists()
    assert not fx.work.exists()
    assert "引用草稿未成功删除" in capsys.readouterr().out


def test_manual_clean_deletes_dependency_only_after_all_drafts_succeed(
        tmp_path, monkeypatch):
    fx = _manual_reference_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(manual_clean.mg, "acquire_export_lock",
                        lambda _owner: (True, ""))
    monkeypatch.setattr(manual_clean.mg, "release_export_lock", lambda: None)

    rc = manual_clean.run("demo", include_drafts=True)

    assert rc == 0
    assert not (fx.projects / "demo").exists()
    assert not (fx.projects / "demo_b").exists()
    assert not fx.cache.exists() and not fx.work.exists()
    assert fx.unrelated.exists()


# ── 任务排队：忙时不拒绝、FIFO 可见、停止不连带 ──────────────────────

class _AliveWorker:
    def is_alive(self):
        return True


class _FakeQueue:
    def __init__(self, items):
        self._items = list(items)

    def get(self):
        return self._items.pop(0)


def _queued_run(rid, draft="剧集"):
    return {"id": rid, "status": "queued", "mode": "batch",
            "draft_name": draft, "series_dir": "D:/series/" + rid,
            "queued_at": "2026-11-22T10:00:00", "stop_requested": False}


def test_enqueue_when_busy_queues():
    r = runner.Runner()
    r._record = Mock()
    r._worker = _AliveWorker()  # 不真正起线程
    r._current = {"id": "A", "status": "running", "mode": "batch",
                  "series_dir": "D:/series/A"}
    run_b = _queued_run("B")

    snap = r._enqueue(run_b)

    assert r._current["id"] == "A"
    assert r._pending == [run_b]
    assert snap["submitted"] == "B"
    assert snap["queued_position"] == 1
    assert snap["queue"] == 1
    assert [p["id"] for p in snap["pending"]] == ["B"]


def test_enqueue_when_idle_sets_current():
    r = runner.Runner()
    r._record = Mock()
    r._worker = _AliveWorker()
    r._current = None
    run_a = _queued_run("A")

    snap = r._enqueue(run_a)

    assert r._current is run_a
    assert r._pending == [run_a]
    assert snap["run"]["id"] == "A"
    assert snap["pending"] == []      # 队首已在实时状态卡展示，不重复
    assert snap["queued_position"] == 0


def test_loop_moves_pending_and_resets_stop():
    r = runner.Runner()
    r._record = Mock()
    run_b = _queued_run("B")
    r._pending = [run_b]
    r._current = {"id": "A", "status": "running"}
    r._stop_requested = True
    r._proc = object()
    r._queue = _FakeQueue([run_b, None])
    seen = {}

    def fake_execute(run):
        seen["id"] = run["id"]
        seen["stop"] = r._stop_requested
        seen["proc"] = r._proc

    r._execute = fake_execute
    r._loop()

    assert seen == {"id": "B", "stop": False, "proc": None}
    assert r._pending == []
    assert r._current is run_b


def test_stop_then_pending_runs():
    r = runner.Runner()
    r._record = Mock()
    r._current = {"id": "A", "status": "running", "stop_requested": False}
    r._proc = None

    out = r.stop()
    assert out["stopped"] is True
    assert r._stop_requested is True

    run_b = _queued_run("B")
    r._pending = [run_b]
    r._queue = _FakeQueue([run_b, None])
    seen = {}
    r._execute = lambda run: seen.update(stop=r._stop_requested)
    r._loop()

    assert seen["stop"] is False  # 停止 A 不连带停止排队中的 B

