"""统一清理账本、策略、安全门禁与 TOCTOU 回归。"""
import json
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "pipeline"))
from cleanup import engine, manifest, policies  # noqa: E402


def test_manifest_v1_read_is_compatible_and_does_not_rewrite(tmp_path):
    work = tmp_path / "run-1"
    work.mkdir()
    target = work / "x.log"
    target.write_text("x", encoding="utf-8")
    mp = work / manifest.MANIFEST_NAME
    mp.write_text(json.dumps({"items": [{"path": str(target), "scope": "log"}]}),
                  encoding="utf-8")

    data = manifest.load(str(work))

    assert data["version"] == 1
    assert data["items"][0]["safe"] is True
    assert data["items"][0]["owner"] == {}
    assert "version" not in json.loads(mp.read_text(encoding="utf-8"))


def test_manifest_v2_records_owner_and_small_state_hash(tmp_path):
    work = tmp_path / "20261119-test"
    work.mkdir()
    state = work / "_state.json"
    state.write_text('{"completed": []}', encoding="utf-8")

    manifest.record(str(work), str(state), "state", "断点", draft="demo")
    data = manifest.load(str(work))

    assert data["version"] == 2
    assert data["run_id"] == work.name
    assert data["draft_names"] == ["demo"]
    item = data["items"][0]
    assert item["owner"] == {"kind": "workdir", "ref": work.name}
    assert item["hash"].startswith("sha256:")
    assert item["size"] == state.stat().st_size


def test_validate_hard_blocks_unsafe_active_and_shared_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    media = cache / "a.mp4"
    media.write_bytes(b"video")
    items, _ = engine.plan([
        engine.Artifact(str(media), "intermediate", safe=False),
        engine.Artifact(str(cache), "intermediate"),
    ], ("intermediate",), roots=[str(tmp_path)])

    valid, blocked = engine.validate(
        items, roots=[str(tmp_path)], active_check=lambda _a: "任务仍活动",
        reference_owners={"other": {str(media)}}, require_references=True)

    assert valid == []
    assert len(blocked) == 2
    assert all(b["reason"] for b in blocked)


def test_apply_rechecks_fingerprint_and_writes_audit(tmp_path):
    target = tmp_path / "run.log"
    target.write_text("before", encoding="utf-8")
    items, _ = engine.plan([engine.Artifact(str(target), "log")], ("log",),
                           roots=[str(tmp_path)])
    target.write_text("after!", encoding="utf-8")

    result = engine.apply(items, dry_run=False, audit_path=str(tmp_path / "audit.jsonl"))

    assert target.read_text(encoding="utf-8") == "after!"
    assert result["deleted"] == []
    assert "size/mtime" in result["blocked"][0]["reason"]
    audit = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8"))
    assert audit["blocked"] == result["blocked"]


def test_validate_draft_blocks_other_drafts_media_references(tmp_path):
    projects = tmp_path / "projects"
    draft = projects / "demo"
    draft.mkdir(parents=True)
    media = draft / "assets" / "a.mp4"
    media.parent.mkdir()
    media.write_bytes(b"video")
    items, _ = engine.plan([
        engine.Artifact(str(draft), "draft", run_id="run-1", draft="demo",
                        owner={"kind": "draft", "ref": "run-1"}),
    ], ("draft",), roots=[str(projects)])

    valid, blocked = engine.validate(
        items, roots=[str(projects)], reference_owners={
            "demo": {str(media)}, "other": {str(media)}},
        require_references=True, ignore_references=["demo"],
        require_owner=True, run_id="run-1")

    assert valid == []
    assert "other" in blocked[0]["reason"]


def test_policy_c_preserves_resume_state_cache_draft_and_logs_by_default():
    assert policies.select("c", include_drafts=True) == ()
    assert policies.select("c", include_logs=True) == ("log",)
    assert "intermediate" not in policies.select("c", include_logs=True)
    with pytest.raises(ValueError):
        policies.check_request("c", mode="ui")


def test_policy_a_requires_upload_and_archive_confirmation():
    with pytest.raises(ValueError):
        policies.check_request("a", mode="stream", confirmed_upload=True)
    policies.check_request("a", mode="stream", confirmed_upload=True,
                           confirmed_archive=True)
