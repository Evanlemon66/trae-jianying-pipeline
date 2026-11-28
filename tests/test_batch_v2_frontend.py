"""阶段 3 前端契约：静态防回归 + 可选的真实浏览器 View 渲染。"""
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pipeline_ui" / "console" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
VIEW = (STATIC / "view.js").read_text(encoding="utf-8")
API = (STATIC / "api.js").read_text(encoding="utf-8")


def test_payload_is_fully_materialized_v2_without_v1_top_level_fields():
    start = APP.index("  function materializeJob(")
    end = APP.index("  // 阶段表按链路区分", start)
    block = APP[start:end]
    assert "schema_version: 2" in block
    assert "defaults: materializeJob(state.form.defaults, false)" in block
    assert "jobs: state.form.jobs.map((job) => materializeJob(job, true))" in block
    assert "out.series_dir = job.series_dir" in block
    assert 'profile: String(v.profile || "")' in block
    assert 'cover_image: String(v.cover_image || "")' in block
    assert "series_dir: f.series_dir" not in block
    assert "profiles: f.profiles" not in block


def test_selection_order_and_default_application_are_explicit():
    assert "const job = copyData(state.form.defaults);" in APP
    assert "job.series_dir = path;" in APP
    assert "state.form.jobs.push(job);" in APP
    apply = APP[APP.index("  function applyDefaults("):APP.index("  function changeMode(")]
    assert "job.series_dir = old.series_dir;" in apply
    assert "job.open = old.open;" in apply
    assert "state.form.jobs[jobIndex] = job;" in apply


def test_each_version_has_scoped_cover_controls_and_error_paths():
    assert 'data-cover-path="${esc(path)}"' in VIEW
    assert 'data-job-index="${jobIndex}" data-version-index="${vi}"' in VIEW
    assert "data-cover-file" in VIEW
    assert "data-cover-clear" in VIEW
    assert 'id="cover-file"' not in VIEW
    assert 'id="cover-drop"' not in VIEW
    assert 'id="cover-clear"' not in VIEW
    assert 'id="cover-thumb"' not in VIEW
    assert "function previewError(err)" in VIEW
    assert "c.job_index" in VIEW and "c.field" in VIEW


def test_failed_rerun_scope_and_child_log_api_are_wired():
    assert 'data-rerun-scope="failed"' in VIEW
    assert "data-rerun-detail" in VIEW
    assert "data-rerun-current" in VIEW
    assert "rerun: (id, scope)" in API
    assert '{ scope: scope || "all" }' in API
    assert '"?child=" + encodeURIComponent(childId)' in API
    assert "API.rerun(rid, scope)" in APP
    assert "API.runDetail(fold.dataset.parentRun, fold.dataset.batchChild)" in APP


def _template():
    return {
        "selection": {"mode": "all", "from": 1, "to": "", "n": 10},
        "cut": 0,
        "draft_prefix": "",
        "versions": [{"profile": "presets_a", "cover_image": "",
                      "cover_fallback": "abort", "coverInfo": None}],
        "export": {"enabled": True, "dir": "", "resolution": None,
                   "timeout_min": 60, "retries": 2, "delay_s": None, "verify": True},
        "ui": {"vocal_mode": "none", "normalize": False},
    }


def test_view_renders_ordered_cards_and_v2_parent_children_in_real_browser():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium 不可用：{exc}")
        page = browser.new_page()
        page.set_content("<html><body></body></html>")
        page.add_script_tag(path=str(STATIC / "view.js"))
        defaults = _template()
        first = dict(deepcopy(defaults), series_dir=r"D:\短剧\剧B", open=True)
        second = dict(deepcopy(defaults), series_dir=r"D:\短剧\剧A", open=False)
        state = {
            "series": [{"path": r"D:\短剧\剧B", "name": "剧B", "episodes": 2},
                       {"path": r"D:\短剧\剧A", "name": "剧A", "episodes": 3}],
            "config": {"presets": {"profiles": ["presets_a", "presets_b"]}},
            "runTab": "edit", "run": None, "guide": None,
            "form": {"mode": "batch", "defaultsOpen": True, "defaults": defaults,
                     "jobs": [first, second], "series_manual": "", "error": None},
        }
        rendered = page.evaluate("""(state) => {
          document.body.innerHTML = View.runForm(state);
          const ids = Array.from(document.querySelectorAll('[id]')).map(x => x.id);
          return {
            titles: Array.from(document.querySelectorAll('[data-job-card] > summary h2')).map(x => x.textContent),
            covers: document.querySelectorAll('[data-job-card] [data-cover-file]').length,
            uniqueIds: new Set(ids).size === ids.length,
            editHasDraftPicker: document.querySelector('#run-pane-edit #ex-draft-list') !== null,
            exportHasSeriesPicker: document.querySelector('#run-pane-export [data-series-path]') !== null,
          };
        }""", state)
        assert rendered == {
            "titles": ["01 · 剧B", "02 · 剧A"], "covers": 2, "uniqueIds": True,
            "editHasDraftPicker": False, "exportHasSeriesPicker": False,
        }

        child = {"id": "b1-j01", "title": "01 · 剧B", "status": "failed",
                 "series_dir": r"D:\短剧\剧B", "params": {}, "jobs": []}
        parent = {"id": "b1", "schema_version": 2, "kind": "batch", "mode": "batch",
                  "status": "succeeded", "outcome": "partial", "jobs": [child],
                  "params": {"jobs": []}, "job_total": 1, "job_finished": 1}
        status = page.evaluate("""(run) => {
          const html = View.statusCard(run, 0, [], null, []);
          return {failedScope: html.includes('data-rerun-scope="failed"'),
                  child: html.includes('data-status-fold="b1-j01"')};
        }""", parent)
        assert status == {"failedScope": True, "child": True}
        legacy = {"id": "old-v1", "mode": "batch", "status": "succeeded", "params": {}}
        assert "old-v1" in page.evaluate("(run) => View.historyDetail({run, log_tail: ''})", legacy)
        browser.close()
