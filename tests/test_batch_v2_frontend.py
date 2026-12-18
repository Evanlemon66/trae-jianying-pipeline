"""阶段 3 前端契约：静态防回归 + 可选的真实浏览器 View 渲染。"""
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pipeline_ui" / "console" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
VIEW = (STATIC / "view.js").read_text(encoding="utf-8")
API = (STATIC / "api.js").read_text(encoding="utf-8")
STYLE = (STATIC / "style.css").read_text(encoding="utf-8")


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


def test_preset_multi_select_is_derived_from_versions():
    assert "function presetPickList(" in VIEW
    assert "预设组多选" in VIEW
    assert 'data-preset-toggle="${esc(p)}"' in VIEW
    toggle = APP[APP.index("  function togglePresetPick("):APP.index("  function changeMode(")]
    assert "job.versions.findIndex((v) => versionPreset(v) === profile)" in toggle
    # 默认组也可取消：取消到空时回落到一个默认组版本，并标记 presets_empty
    assert 'job.versions.push(newVersion(profile === def ? "" : profile));' in toggle
    assert "job.presets_empty = true;" in toggle
    assert "job.presets_empty = false;" in toggle
    assert "const on = !job.presets_empty && vi >= 0;" in VIEW
    assert "job.versions[vi].cover_image" in toggle
    assert "e.target.dataset.presetToggle" in APP


def test_confirmation_and_preview_show_final_execution_plan():
    assert "jobs.map" in APP and "j.plan_lines" in APP
    assert '${j.sequence}. ${name}\\n' in APP
    assert "最终执行参数" in VIEW and "j.plan_lines.join" in VIEW


def test_archive_payload_drops_stale_primary_after_cancellation():
    pw = pytest.importorskip("playwright.sync_api")
    start = APP.index("  function archivePlanPayload(")
    end = APP.index("\n  function checkedExtraDrafts", start)
    fn = APP[start:end]
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium 不可用：{exc}")
        page = browser.new_page()
        out = page.evaluate(f"""() => {{
          const state = {{archiveDraft: '已取消的A', archiveDrafts: ['保留的B'],
                          archiveAction: 'archive', archiveScope: 'inter'}};
          function currentArchiveAction() {{ return state.archiveAction; }}
          function currentScope() {{ return state.archiveScope; }}
          {fn}
          const payload = archivePlanPayload([]);
          return {{draft: payload.draft, drafts: payload.drafts,
                   primary: state.archiveDraft}};
        }}""")
        assert out == {"draft": "保留的B", "drafts": ["保留的B"],
                       "primary": "保留的B"}
        browser.close()


def test_single_job_view_hides_batch_only_controls():
    batch = VIEW[VIEW.index("  function batchEditor(state) {"):VIEW.index("  // ── 任务页")]
    assert "const multi = jobs.length > 1;" in batch
    assert '${multi ? jobEditor(state.form.defaults, -1, state, true, multi) : ""}' in batch
    assert "${multi ?" in VIEW and '"开始批次" : "开始任务"' in VIEW


def test_failed_rerun_scope_and_child_log_api_are_wired():
    assert 'data-rerun-scope="failed"' in VIEW
    assert "data-rerun-detail" in VIEW
    assert "data-rerun-current" in VIEW
    # 历史行内「重新执行」入口：子任务行带 data-rerun-job，单行不带
    assert "data-rerun-run" in VIEW
    assert "data-rerun-job" in VIEW
    assert "rerun: (id, scope, jobId)" in API
    assert 'job_id: jobId || ""' in API
    assert '"?child=" + encodeURIComponent(childId)' in API
    assert "API.rerun(rid, scope)" in APP
    assert "API.rerun(rid, scope, jobId)" in APP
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
            "config": {"presets": {"profiles": ["presets_a", "presets_b"],
                                   "default": "presets_a"}},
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
        batch_html = page.evaluate("""(run) => ({
          list: View.batchHistoryList(run),
          detail: View.batchDetailJobs(run),
        })""", parent)
        assert "batch-history-child" in batch_html["list"]
        assert 'data-batch-child="b1-j01"' in batch_html["detail"]
        legacy = {"id": "old-v1", "mode": "batch", "status": "succeeded", "params": {}}
        assert "old-v1" in page.evaluate("(run) => View.historyDetail({run, log_tail: ''})", legacy)

        single_state = dict(state, form=dict(state["form"], jobs=[first]))
        views = page.evaluate("""([multiState, singleState]) => {
          function read(s) {
            document.body.innerHTML = View.runForm(s);
            const boxes = Array.from(document.querySelectorAll('[data-preset-toggle]'));
            return {
              presets: boxes.length,
              checked: boxes.filter(x => x.checked).map(x => x.dataset.presetToggle),
              orders: boxes.map(x => (x.closest('.pick').querySelector('.pick-order') || {}).textContent || ""),
              hasDefaults: document.querySelector('#batch-defaults') !== null,
              titles: Array.from(document.querySelectorAll('[data-job-card] > summary h2')).map(x => x.textContent),
              start: (document.querySelector('#btn-start span') || {}).textContent,
              preview: (document.querySelector('#btn-preview span') || {}).textContent,
            };
          }
          return {multi: read(multiState), single: read(singleState)};
        }""", [state, single_state])
        assert views["multi"] == {
            "presets": 6, "checked": ["presets_a", "presets_a", "presets_a"],
            "orders": ["1", "", "1", "", "1", ""],
            "hasDefaults": True, "titles": ["01 · 剧B", "02 · 剧A"],
            "start": "开始批次", "preview": "检查批次（dry-run）",
        }
        assert views["single"] == {
            "presets": 2, "checked": ["presets_a"], "orders": ["1", ""],
            "hasDefaults": False, "titles": ["剧B"],
            "start": "开始任务", "preview": "检查任务（dry-run）",
        }

        two_ver = deepcopy(state)
        two_ver["form"]["jobs"][0]["versions"].append(
            {"profile": "presets_b", "cover_image": "",
             "cover_fallback": "abort", "coverInfo": None})
        export_ui = page.evaluate("""(base) => {
          function read(enabled) {
            const s = JSON.parse(JSON.stringify(base));
            s.form.jobs[0].export.enabled = enabled;
            document.body.innerHTML = View.runForm(s);
            const card = document.querySelector('[data-job-card="0"]');
            return {
              params: card.querySelectorAll('.export-params').length,
              fallback: card.querySelectorAll('[data-path$="cover_fallback"]').length,
              text: card.textContent,
            };
          }
          return {off: read(false), on: read(true)};
        }""", two_ver)
        assert export_ui["off"]["params"] == 0
        assert "未开启自动导出" in export_ui["off"]["text"]
        assert export_ui["on"]["params"] == 1
        # 首版不使用兜底策略，只有克隆版渲染 cover_fallback
        assert export_ui["on"]["fallback"] == 1
        assert export_ui["off"]["fallback"] == 1
        browser.close()


def test_history_child_rows_show_both_ids_and_cleanup_for_finished_jobs():
    """子任务行显示「主任务 ID + 子任务 job id」，且成功任务也有清理入口。"""
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium 不可用：{exc}")
        page = browser.new_page()
        page.set_content("<html><body></body></html>")
        page.add_script_tag(path=str(STATIC / "view.js"))

        state = {
            "history": [
                {"id": "b1", "schema_version": 2, "kind": "batch", "mode": "batch",
                 "status": "succeeded", "params": {}, "jobs": [
                     {"id": "b1-j01", "sequence": 1, "status": "succeeded",
                      "series_dir": r"D:\短剧\剧A", "draft_name": "d1",
                      "params": {"profiles": ["presets_a"]}},
                     {"id": "b1-j02", "sequence": 2, "status": "failed",
                      "series_dir": r"D:\短剧\剧B", "draft_name": "d2",
                      "params": {"profiles": ["presets_b"]}},
                 ]},
                {"id": "v1-ok", "mode": "batch", "status": "succeeded",
                 "series_dir": r"D:\短剧\剧C", "draft_name": "d0", "params": {}},
                # 普通清理（不含草稿）：中间文件虽零残留，但草稿仍在 → 入口必须保留
                {"id": "v1-partial", "mode": "batch", "status": "succeeded",
                 "series_dir": r"D:\短剧\剧D", "draft_name": "d3", "params": {},
                 "cleaned_at": "2026-12-01T00:00:00", "cleaned_count": 0,
                 "cleaned_include_drafts": False, "cleaned_residual": 0},
                # 连草稿清理且零残留 → 彻底清理，入口收起
                {"id": "v1-full", "mode": "batch", "status": "succeeded",
                 "series_dir": r"D:\短剧\剧E", "draft_name": "d4", "params": {},
                 "cleaned_at": "2026-12-01T00:00:00", "cleaned_count": 5,
                 "cleaned_include_drafts": True, "cleaned_residual": 0},
            ],
            "historyQuery": "", "historyStatus": "all", "historyPage": 1,
        }
        out = page.evaluate("""(state) => {
          document.body.innerHTML = View.history(state);
          const rows = Array.from(document.querySelectorAll('tr.batch-child-row'));
          const rowOf = (id) => document.querySelector(`tr[data-run="${id}"]`);
          return {
            parents: Array.from(document.querySelectorAll('.batch-id-parent')).map(x => x.textContent),
            children: Array.from(document.querySelectorAll('.batch-id-child')).map(x => x.textContent),
            oldChip: document.querySelectorAll('.batch-id .batch-seq').length,
            j01Clean: document.querySelectorAll('[data-clean-run][data-job="b1-j01"]').length,
            j02Clean: document.querySelectorAll('[data-clean-run][data-job="b1-j02"]').length,
            v1Clean: document.querySelectorAll('[data-clean-run="v1-ok"]').length,
            partialClean: document.querySelectorAll('[data-clean-run="v1-partial"]').length,
            fullClean: document.querySelectorAll('[data-clean-run="v1-full"]').length,
            fullDone: rowOf('v1-full') ? rowOf('v1-full').textContent.includes('已清理') : false,
            partialChip: rowOf('v1-partial') ? rowOf('v1-partial').textContent.includes('中间文件已清理') : false,
            rowCount: rows.length,
          };
        }""", state)
        assert out["parents"] == ["b1", "b1"]
        assert out["children"] == ["b1-j01", "b1-j02"]
        assert out["oldChip"] == 0
        assert out["j01Clean"] == 1, "成功的子任务也应有清理入口"
        assert out["j02Clean"] == 1
        assert out["v1Clean"] == 1, "成功的单剧任务也应有清理入口"
        assert out["partialClean"] == 1, "普通清理后草稿仍在，必须保留清理入口"
        assert out["partialChip"] is True, "普通清理应标注『中间文件已清理』而非笼统已清理"
        assert out["fullClean"] == 0, "连草稿清理且零残留才收起入口"
        assert out["fullDone"] is True
        assert out["rowCount"] == 2
        browser.close()


def test_history_operation_column_has_label_and_contained_layout():
    assert "<th>阶段</th><th>操作</th>" in VIEW
    assert VIEW.count("history-operation-cell") == 2  # 单任务行 + 批量子任务行
    assert "flex-wrap: wrap" in STYLE
    assert "justify-content: flex-start" in STYLE
    # 操作列不沿用旧 localStorage 中可能过窄的缓存宽度。
    assert "if (i < cols.length - 1 && Number(w) > 40)" in APP
    assert "cols[cols.length - 1].style.width = HISTORY_COL_DEFAULT[cols.length - 1]" in APP


def test_history_action_buttons_do_not_overlap_stage_content():
    """四个行内按钮并存时，也只能在操作列内换行，不能盖住阶段列。"""
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium 不可用：{exc}")
        page = browser.new_page(viewport={"width": 1600, "height": 900})
        page.set_content("<html><body></body></html>")
        page.add_style_tag(path=str(STATIC / "style.css"))
        page.add_script_tag(path=str(STATIC / "view.js"))
        state = {
            "history": [{
                "id": "failed-with-actions", "mode": "batch", "status": "failed",
                "series_dir": r"D:\短剧\测试剧", "draft_name": "draft-1", "params": {},
                "stage": {"label": "导出（含多账号）"},
                "error_line": "失败原因：HTTP Request failed: 403；这里是一段较长的阶段输出，用于验证它只在阶段列内换行。",
            }],
            "historyQuery": "", "historyStatus": "all", "historyPage": 1,
        }
        out = page.evaluate("""(state) => {
          document.body.innerHTML = View.history(state);
          const row = document.querySelector('tr[data-run="failed-with-actions"]');
          const stage = row.children[8].getBoundingClientRect();
          const operation = row.children[9].getBoundingClientRect();
          const actions = row.querySelector('.history-actions');
          const actionBox = actions.getBoundingClientRect();
          const buttons = Array.from(actions.querySelectorAll(':scope > button, :scope > details > summary'))
            .map((el) => el.getBoundingClientRect());
          return {
            headers: Array.from(document.querySelectorAll('.history-table thead th'))
              .map((el) => el.textContent),
            stageRight: stage.right,
            operationLeft: operation.left,
            operationRight: operation.right,
            actionLeft: actionBox.left,
            actionRight: actionBox.right,
            flexWrap: getComputedStyle(actions).flexWrap,
            minButtonLeft: Math.min(...buttons.map((b) => b.left)),
            maxButtonRight: Math.max(...buttons.map((b) => b.right)),
          };
        }""", state)
        assert out["headers"][-2:] == ["阶段", "操作"]
        assert out["flexWrap"] == "wrap"
        assert out["actionLeft"] >= out["stageRight"]
        assert out["minButtonLeft"] >= out["operationLeft"]
        assert out["actionRight"] <= out["operationRight"]
        assert out["maxButtonRight"] <= out["operationRight"]
        browser.close()
