/* app.js —— 状态与路由；不发裸请求（统一走 API），不拼业务 HTML（统一走 View） */
(function () {
  "use strict";

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function newVersion(profile) {
    return { profile: profile || "", cover_image: "", cover_fallback: "abort", coverInfo: null };
  }

  function newJobTemplate() {
    return {
      selection: { mode: "all", from: 1, to: "", n: 10 },
      cut: 0,
      draft_prefix: "",
      versions: [newVersion("")],
      presets_empty: false,   // true = 未勾选任何预设，回落到默认预设组
      export: { enabled: true, dir: "", resolution: null, timeout_min: null,
                retries: 2, delay_s: null, verify: true },
      ui: { vocal_mode: "none", normalize: false, subtitle_align: true }
    };
  }

  function copyData(value) {
    return JSON.parse(JSON.stringify(value));
  }

  const state = {
    page: "run",
    scroll: {},          // 每个页面的滚动位置，切页后恢复
    guide: null,         // 首屏环境盘点摘要（失败/警告数）
    historyQuery: "",
    historyStatus: "all",
    historyPage: 1,
    historyError: "",     // 历史接口失败原因（空串=正常）；失败时三张列表一起清空并出重试按钮
    historyTab: "console", // console / external / manual
    externalPage: 1,
    pageSize: 20,        // 历史 / 外部任务记录每页条数
    archQuery: "",
    config: null,
    series: [],
    stages: [],
    uiStages: [],        // UI 自动剪辑链路的阶段表（与串流不同）
    run: null,
    queue: 0,
    pending: [],            // 已提交、尚未开始执行的排队任务（FIFO）
    currentDismissed: null,  // 终态任务超时收起后，用于空态提示
    lock: null,
    external: null,
    manifests: [],
    archiveDraft: "",
    archiveDrafts: [],       // 归档页多选草稿（批量归档/清理）
    archiveAction: "archive",
    archiveScope: "inter",   // 清理范围：all 连成品 / drafts 连草稿 / inter 只中间
    lastPlan: null,
    history: [],
    externalHistory: [],
    manualHistory: [],
    detail: null,
    runTab: "edit",      // 任务页：edit=剪辑任务 / export=导出任务
    exMode: "single",    // single / batch
    exDrafts: null,      // null=未加载
    exSelected: [],
    exPresetMode: "as_is", // 预设导出模式：as_is 原样 / multi 多预设 / switch 换预设
    exProfiles: [],      // 勾选的新预设组（顺序即导出顺序）
    exCoverFallback: false,  // 组封面缺失时复用源草稿封面（关闭=抽帧/中止）
    form: {
      mode: "batch",
      series_manual: "",
      defaultsOpen: true,
      defaults: newJobTemplate(),
      jobs: [],           // 有序物化剧卡；选择顺序 = jobs 顺序 = 执行顺序
      seriesQuery: "",    // 剧集候选搜索词（不影响已选）
      error: null
    }
  };

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  // ── toast / busy ───────────────────────────────────────────────
  let toastTimer = null;
  function toast(msg, type, duration) {
    const el = $("#toast");
    const text = $("#toast-msg");
    if (!el || !text) return;
    text.textContent = msg;
    el.className = "toast show " + (type || "info");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = "toast"; }, duration || 4200);
  }

  function setBusy(btn, on) {
    if (!btn) return;
    btn.classList.toggle("busy", !!on);
    btn.disabled = !!on;
  }

  // ── 主题（三态：浅色 / 深色 / 跟随系统）────────────────────────
  // 存储的是「偏好」，dataset.theme 始终是解析后的 light|dark，
  // 这样 CSS 只需要认识两套 token，不必为 system 再复制一份深色变量。
  var THEME_PREFS = ["light", "dark", "system"];
  var THEME_LABEL = { light: "浅色", dark: "深色", system: "跟随系统" };

  function currentPref() {
    var p = document.documentElement.dataset.themePref;
    return THEME_PREFS.indexOf(p) >= 0 ? p : "system";
  }

  function systemPrefersDark() {
    return !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  }

  function applyTheme(pref) {
    if (THEME_PREFS.indexOf(pref) < 0) pref = "system";
    var dark = pref === "system" ? systemPrefersDark() : pref === "dark";
    document.documentElement.dataset.themePref = pref;
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    try { localStorage.setItem("jy-console-theme", pref); } catch (e) {}
    const label = $("#theme-label");
    if (label) label.textContent = THEME_LABEL[pref];
    const btn = $("#theme-toggle");
    if (btn) {
      btn.title = pref === "system"
        ? "主题：跟随系统（点击切换）"
        : "主题：" + THEME_LABEL[pref] + "（点击切换）";
    }
  }

  function initTheme() {
    applyTheme(currentPref());
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      const onSystemChange = () => { if (currentPref() === "system") applyTheme("system"); };
      if (mq.addEventListener) mq.addEventListener("change", onSystemChange);
      else if (mq.addListener) mq.addListener(onSystemChange);
    }
    const btn = $("#theme-toggle");
    if (btn) {
      btn.addEventListener("click", () => {
        const i = THEME_PREFS.indexOf(currentPref());
        applyTheme(THEME_PREFS[(i + 1) % THEME_PREFS.length]);
      });
    }
  }

  // ── 路由 ───────────────────────────────────────────────────────
  function showPage(name) {
    if (state.page && state.page !== name) state.scroll[state.page] = window.scrollY || 0;
    state.page = name;
    $$(".nav-item").forEach((t) => t.classList.toggle("active", t.dataset.page === name));
    $$(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + name));
    if (name === "doctor") { location.hash = "#/env"; return; }
    if (name === "env" && window.Env) window.Env.show();
    if (name === "archive") loadManifests();
    if (name === "history") loadHistory();
    if (name === "ui") loadUiAdmission();
    // 切页默认回到顶部；返回时恢复上次位置
    const top = state.scroll[name] || 0;
    requestAnimationFrame(() => window.scrollTo(0, top));
  }

  function goPage(name, after) {
    const h = "#/" + name;
    if (location.hash === h) {
      showPage(name);
      if (after) after();
    } else {
      location.hash = h;
      if (after) setTimeout(after, 0);
    }
  }

  // ── UI 准入页：独立检测「能不能跑 UI 自动剪辑」────────────────────────
  async function loadUiAdmission() {
    const el = document.getElementById("page-ui");
    if (!el) return;
    try {
      const d = await API.uiAdmission();
      state.uiAdmission = d;
      el.innerHTML = View.uiAdmission(d);
      // 执行中：日志自动滚到底部，用户实时看到最新进展
      if (d.running) {
        const logEl = document.getElementById("ui-run-log");
        if (logEl) logEl.scrollTop = logEl.scrollHeight;
      }
      // 准入执行中：轮询直到结束，用户能直接看到退出码与新生成的 json
      if (d.running && state.page === "ui") {
        setTimeout(() => { if (state.page === "ui") loadUiAdmission(); }, 4000);
      }
    } catch (e) {
      el.innerHTML = `<section class="card"><div class="card-body">加载失败：${escAttr(e.message)}</div></section>`;
    }
  }

  async function installUiDeps() {
    const res = await window.Dialog.confirm({
      title: "安装 UI 依赖",
      subtitle: "只装界面自动化基础包，使用当前 Python 3.12",
      text: "将按 requirements.txt 安装 pyautogui、uiautomation、pywin32、rapidocr_onnxruntime、opencv-python 等。\n不会安装 torch / demucs 等 AI 大包，也不会下载模型或 Chromium。",
      confirmText: "开始安装",
      danger: false
    });
    if (!res.ok) return;
    try {
      await API.envAction({ action: "deps.install.ui" });
      toast("UI 依赖安装已启动，正在打开安装进度…", "ok");
      goPage("env", () => { if (window.Env) window.Env.gotoGroup("depsDetail"); });
    } catch (err) {
      toast(err.message || String(err), "err");
    }
  }

  function bindUiAdmission() {
    document.addEventListener("click", async (e) => {
      if (e.target.closest("[data-ui-deps]")) { installUiDeps(); return; }
      if (e.target.closest("[data-ui-refresh]")) { loadUiAdmission(); return; }
      const sp = e.target.closest("[data-ui-stop]");
      if (sp) {
        if (sp.disabled) return;
        const res = await window.Dialog.confirm({
          title: "停止准入校准",
          subtitle: "确认停止当前执行？",
          text: "将强制结束准入脚本及其拉起的剪映进程。\n停止后可重新运行；未完成的校准不会保留。",
          confirmText: "停止",
          danger: true
        });
        if (!res.ok) return;
        try {
          const r = await API.stopUiAdmission();
          toast(r.message || "已停止", r.ok ? "ok" : "err");
          loadUiAdmission();
        } catch (err) {
          toast(err.message || String(err), "err");
        }
        return;
      }
      const rn = e.target.closest("[data-ui-run]");
      if (!rn) return;
      const res = await window.Dialog.confirm({
        title: "运行准入校准",
        subtitle: "admission_test.py --stop-after export",
        text: "将自动启动并操作剪映界面，通常需要几分钟。\n期间请勿操作鼠标键盘，也不要手动切换剪映窗口。",
        confirmText: "开始校准",
        danger: false
      });
      if (!res.ok) return;
      try {
        const r = await API.runUiAdmission();
        toast(r.message || "已启动", r.ok ? "ok" : "err");
        loadUiAdmission();
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  function bindNav() {
    $$(".nav-item").forEach((t) => {
      t.addEventListener("click", () => { location.hash = "#/" + t.dataset.page; });
    });
    // 状态栏胶囊：服务 → Console 服务页签；任务 / 导出锁 → 任务页
    // 有排队任务时，点「当前任务」额外滚到排队列表，直接看到排队的是什么。
    $$(".sb-link").forEach((el) => {
      el.addEventListener("click", () => {
        const target = el.dataset.goto;
        if (target === "env-service") {
          goPage("env", () => { if (window.Env) window.Env.openService(); });
        } else {
          const hasQueue = (state.pending || []).length > 0;
          goPage("run", hasQueue ? () => {
            requestAnimationFrame(() => {
              const box = document.querySelector("#status-area .pending-box");
              if (box) box.scrollIntoView({ behavior: "smooth", block: "center" });
            });
          } : null);
        }
      });
    });
    // 空态 / 引导条里的「去某页」按钮
    document.addEventListener("click", (e) => {
      const manualHistoryLink = e.target.closest("[data-goto-manual-history]");
      if (manualHistoryLink) {
        state.focusManualHistory = true;
        goPage("history");
        return;
      }
      const arcBtn = e.target.closest("[data-goto-archive-clean]");
      if (arcBtn) {
        e.preventDefault();
        e.stopPropagation();
        gotoArchiveClean(arcBtn.dataset.gotoArchiveClean);
        return;
      }
      const btn = e.target.closest("[data-goto-page]");
      if (btn) goPage(btn.dataset.gotoPage);
    });
    window.addEventListener("hashchange", () => {
      const n = (location.hash || "#/run").replace("#/", "") || "run";
      showPage(n);
    });
  }

  // ── 顶部状态栏 ─────────────────────────────────────────────────
  function setService(on) {
    const el = $("#sb-service");
    if (!el) return;
    el.innerHTML = on
      ? '<i class="dot ok"></i>已连接'
      : '<i class="dot err"></i>连接断开';
  }

  // 状态栏文本转义（app.js 没有共享的 esc）
  function escAttr(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function updateStatusbar() {
    const run = state.run;
    const taskEl = $("#sb-task");
    if (taskEl) {
      if (!run) {
        // 空闲/排队也带状态圆点，与左侧「服务」、右侧「导出锁」的展示保持一致
        if (state.queue > 0) {
          taskEl.innerHTML = '<i class="dot pending"></i>排队 ' + state.queue;
          taskEl.title = "当前没有运行中的任务，" + state.queue + " 个任务排队中";
        } else {
          taskEl.innerHTML = '<i class="dot ok"></i>空闲';
          taskEl.title = "当前没有运行中的任务";
        }
      } else {
        const label = { queued: "等待执行", running: "运行中",
                        succeeded: "成功", failed: "失败", stopped: "已停止" }[run.status] || run.status;
        const stage = run.stage ? run.stage.label : "等待阶段";
        // 任务名：优先剧名（series_dir 末段），没有则退回草稿名 / 运行 ID
        const series = (run.series_dir || "").split(/[\\/]/).filter(Boolean).pop() || "";
        const name = run.schema_version === 2
          ? `多剧批次 ${run.job_total || (run.jobs || []).length} 部`
          : (series || run.draft_name || run.id || "");
        // 状态色调：运行中=品牌蓝，成功=绿，失败=红，已停止=橙，等待=灰
        const tone = { running: "running", queued: "queued", succeeded: "succeeded",
                       failed: "failed", stopped: "stopped" }[run.status] || "queued";
        const dotTone = { running: "busy", queued: "pending", succeeded: "ok",
                          failed: "err", stopped: "warn" }[run.status] || "pending";
        // 顺序：剧名 · 阶段 · 状态（带色渲染）
        taskEl.innerHTML =
          (name ? `<span class="sb-task-name" title="${escAttr(name)}">${escAttr(name)}</span>
                   <span class="sb-task-dot">·</span>` : "")
          + `<span class="sb-task-stage">${escAttr(stage)}</span>
             <span class="sb-task-dot">·</span>
             <span class="sb-task-state ${tone}"><i class="dot ${dotTone}"></i>${escAttr(label)}</span>`;
        taskEl.title = "当前任务：" + (run.draft_name || run.series_dir || run.id || "");
      }
    }
    const lockEl = $("#sb-lock");
    if (lockEl) {
      const L = state.lock;
      if (!L) {
        lockEl.innerHTML = '<i class="dot pending"></i>读取中';
      } else if (L.state === "free") {
        lockEl.innerHTML = '<i class="dot ok"></i>空闲';
      } else if (L.state === "busy") {
        lockEl.innerHTML = '<i class="dot busy"></i>占用 pid=' + L.pid;
      } else if (L.state === "stale") {
        lockEl.innerHTML = '<i class="dot warn"></i>残留锁 pid=' + L.pid;
      } else {
        lockEl.innerHTML = '<i class="dot warn"></i>状态未知';
      }
    }
    const timeEl = $("#sb-time");
    if (timeEl) {
      const d = new Date();
      const p = (n) => String(n).padStart(2, "0");
      timeEl.textContent = p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
    }
  }

  async function refreshLock() {
    try {
      const res = await API.lock();
      state.lock = res.lock || null;
    } catch (err) {
      state.lock = null;
    }
    updateStatusbar();
  }

  async function refreshExternal() {
    try {
      state.external = await API.external();
    } catch (err) {
      state.external = null;
    }
    renderExternal();
  }

  function renderExternal() {
    const area = $("#external-area");
    if (area) area.innerHTML = View.externalCard(state.external);
  }

  // ── 任务页 ─────────────────────────────────────────────────────
  function renderRun() {
    $("#page-run").innerHTML = View.runForm(state);
    updateStatus();
    renderExternal();
    syncRun();
    applyRunTab();
  }

  function applyRunTab() {
    const page = $("#page-run");
    if (!page) return;
    const isExport = state.runTab === "export";
    const edit = $("#run-pane-edit", page);
    const exp = $("#run-pane-export", page);
    if (edit) edit.hidden = isExport;
    if (exp) exp.hidden = !isExport;
    page.querySelectorAll("[data-run-tab]").forEach((b) => {
      const on = b.dataset.runTab === state.runTab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    if (isExport) {
      updateExHint();
      initExportPane();
    }
  }

  async function initExportPane() {
    const page = $("#page-run");
    if (!page) return;
    if (!state.config) {
      try { state.config = await API.config(); } catch (e) { /* 不阻塞导出 */ }
    }
    if (state.exDrafts === null) {
      const list = $("#ex-draft-list", page);
      if (list) list.innerHTML = '<p class="hint">加载中…</p>';
      try {
        const res = await API.drafts();
        state.exDrafts = res.drafts || [];
      } catch (e) {
        state.exDrafts = [];
        toast("草稿列表读取失败：" + e.message, "err");
      }
    }
    renderDraftList();
    renderProfileList();
  }

  function renderProfileList() {
    const page = $("#page-run");
    const box = page && $("#ex-profile-list", page);
    if (!box) return;
    const cfg = state.config && state.config.presets ? state.config.presets : {};
    const ps = cfg.profiles || [];
    const dflt = cfg.default || "";
    if (!ps.length) {
      box.innerHTML = '<p class="hint">presets.json 未配置预设组（presets_a / presets_b）。</p>';
      return;
    }
    box.innerHTML = ps.map((p) => {
      const isDefault = !!dflt && p === dflt;
      const idx = state.exProfiles.indexOf(p);
      const on = idx >= 0;
      return `<label class="pick${on ? " on" : ""}"
        title="勾选后按该预设克隆导出；若它正好是草稿当前预设，会得到一份内容相同的副本">
        <input type="checkbox" data-ex-profile="${escHtml(p)}"${on ? " checked" : ""}>
        <span class="pick-name">${escHtml(p)}</span>
        ${isDefault ? '<em class="pick-tag">默认</em>' : ""}
        <span class="pick-order">${on ? idx + 1 : ""}</span>
      </label>`;
    }).join("");
  }

  function fmtAgo(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function renderDraftList() {
    const page = $("#page-run");
    const list = page && $("#ex-draft-list", page);
    if (!list) return;
    const input = $("#ex-search", page);
    const q = (input && input.value || "").trim().toLowerCase();
    const all = state.exDrafts || [];
    const items = all.filter((d) => !q || d.name.toLowerCase().includes(q));
    const countEl = $("#ex-count", page);
    if (countEl) countEl.textContent = `已选 ${state.exSelected.length} / ${all.length}`;
    if (!items.length) {
      list.innerHTML = '<p class="hint list-empty">没有匹配的草稿；确认草稿根是否正确，或点「刷新草稿」。</p>';
      return;
    }
    // 单剧导出：一次只允许勾一个草稿，已勾选后其余行禁用，取消后才能改选
    const single = state.exMode !== "batch";
    const taken = single && state.exSelected.length >= 1;
    // 已选置顶，便于在长列表里确认；导出顺序仍按勾选顺序（右侧序号）
    const ordered = items.slice().sort(function (a, b) {
      return (state.exSelected.indexOf(b.name) >= 0 ? 1 : 0)
        - (state.exSelected.indexOf(a.name) >= 0 ? 1 : 0);
    });
    list.innerHTML = ordered.slice(0, 300).map((d) => {
      const on = state.exSelected.indexOf(d.name) >= 0;
      const locked = taken && !on;
      const title = locked
        ? "单剧导出一次只导一个草稿，取消已勾选的草稿后才能改选"
        : d.name;
      return `<label class="pick row-pick${on ? " on" : ""}${locked ? " locked" : ""}" title="${escHtml(title)}">
        <input type="checkbox" data-ex-draft="${escHtml(d.name)}"${on ? " checked" : ""}${locked ? " disabled" : ""}>
        <span class="pick-main"><b class="pick-title">${escHtml(d.name)}</b><small class="pick-sub">${fmtAgo(d.mtime)}</small></span>
        <span class="pick-order">${on ? state.exSelected.indexOf(d.name) + 1 : ""}</span>
      </label>`;
    }).join("");
  }

  function exCounts() {
    let picked = state.exSelected.slice();
    if (state.exMode !== "batch") picked = picked.slice(0, 1);
    const mode = state.exPresetMode;
    const profiles = mode === "as_is" ? [] : state.exProfiles;
    // 原样：每草稿 1 份；换预设：每草稿 = 勾选数；多预设：草稿当前预设 1 份 + 勾选数
    let perDraft = 1;
    if (mode === "switch") perDraft = Math.max(profiles.length, 1);
    else if (profiles.length) perDraft = profiles.length + 1;
    return { drafts: picked.length, profiles: profiles.length, perDraft: perDraft,
             total: picked.length * perDraft };
  }

  function updateExHint() {
    const el = $("#ex-pick-hint");
    if (!el) return;
    const c = exCounts();
    const bits = [];
    if (state.exMode === "batch") bits.push("可勾选多个草稿，一次任务顺序导出。");
    if (state.exPresetMode === "multi" && c.profiles) {
      bits.push(`当前：${c.drafts} 个草稿 ×（草稿当前预设 1 + 已选 ${c.profiles} 个新预设）= 共 ${c.total} 份成品。`);
    } else if (state.exPresetMode === "switch" && c.profiles) {
      bits.push(`当前：${c.drafts} 个草稿 × 已选 ${c.profiles} 个新预设 = 共 ${c.profiles * c.drafts} 份成品（不含草稿当前预设版）。`);
    }
    el.textContent = bits.join(" ");
    el.hidden = !bits.length;
  }

  function exportPayload() {
    const page = $("#page-run");
    const dirEl = page && $("#ex-dir");
    const toEl = page && $("#ex-timeout");
    let picked = state.exSelected.slice();
    if (state.exMode !== "batch") picked = picked.slice(0, 1);
    const mode = state.exPresetMode;
    const profiles = mode === "as_is" ? [] : state.exProfiles.slice();
    const items = [];
    if (mode === "switch" && profiles.length) {
      // 换预设导出：只导出勾选的新预设版（每草稿每预设 1 份）
      picked.forEach((draft) => {
        profiles.forEach((profile) => items.push({ draft: draft, profile: profile }));
      });
    } else if (profiles.length) {
      picked.forEach((draft) => {
        // 草稿当前预设版先导一份，再按勾选的新预设各克隆一份
        items.push({ draft: draft });
        profiles.forEach((profile) => items.push({ draft: draft, profile: profile }));
      });
    } else {
      picked.forEach((draft) => items.push({ draft: draft }));
    }
    return {
      items: items,
      export_mode: mode,
      // 涉及换预设会克隆新草稿，导出根固定取 presets.json
      export_dir: (mode !== "as_is" || !dirEl) ? "" : dirEl.value.trim(),
      cover_fallback: (mode !== "as_is" && state.exCoverFallback) ? "source" : "",
      export_timeout: toEl ? (Number(toEl.value) || null) : null
    };
  }

  function renderGuide() {
    const box = $("#run-guide");
    if (box) box.innerHTML = View.guideBanner(state.guide);
  }

  function editorTarget(jobIndex) {
    return jobIndex < 0 ? state.form.defaults : state.form.jobs[jobIndex];
  }

  function setPath(target, path, value) {
    const keys = String(path).replace(/\[(\d+)\]/g, ".$1").split(".");
    let obj = target;
    for (let i = 0; i < keys.length - 1; i++) obj = obj[keys[i]];
    obj[keys[keys.length - 1]] = value;
  }

  function collectInput(input) {
    if (!input.dataset || input.dataset.jobIndex == null || !input.dataset.path) return;
    if (input.type === "radio" && !input.checked) return;
    const target = editorTarget(Number(input.dataset.jobIndex));
    if (!target) return;
    setPath(target, input.dataset.path, input.type === "checkbox" ? input.checked : input.value);
    state.form.error = null;
  }

  function collectForm() {
    const page = $("#page-run");
    if (!page) return;
    const modeEl = $('input[name="mode"]:checked', page);
    if (modeEl) state.form.mode = modeEl.value;
    const manual = $("#series-manual", page);
    if (manual) state.form.series_manual = manual.value.trim();
    $$('[data-job-index][data-path]', page).forEach(collectInput);
    saveForm();
  }

  // ── 表单持久化：刷新 / 重开页面后恢复选剧与参数（不存 error 等瞬时态） ──
  const FORM_STORAGE_KEY = "jy-console-form-v1";

  function _mergeFormObj(base, stored) {
    // 模板兜底：base 提供默认键，stored 覆盖并保留额外键（如 series_dir / open / presets_empty）
    const out = copyData(base);
    if (stored && typeof stored === "object") {
      for (const k in stored) out[k] = copyData(stored[k]);
    }
    return out;
  }

  function restoreForm() {
    try {
      const raw = localStorage.getItem(FORM_STORAGE_KEY);
      if (!raw) return;
      const data = JSON.parse(raw);
      if (!data || typeof data !== "object") return;
      if (data.mode === "ui" || data.mode === "batch") state.form.mode = data.mode;
      if (typeof data.seriesQuery === "string") state.form.seriesQuery = data.seriesQuery;
      if (typeof data.series_manual === "string") state.form.series_manual = data.series_manual;
      if (typeof data.defaultsOpen === "boolean") state.form.defaultsOpen = data.defaultsOpen;
      if (data.defaults) state.form.defaults = _mergeFormObj(newJobTemplate(), data.defaults);
      if (Array.isArray(data.jobs)) {
        state.form.jobs = data.jobs.map((j) => _mergeFormObj(newJobTemplate(), j));
      }
    } catch (e) { /* 坏数据 / 隐私模式：忽略，回落到空表单 */ }
  }

  function saveForm() {
    try {
      localStorage.setItem(FORM_STORAGE_KEY, JSON.stringify({
        mode: state.form.mode,
        seriesQuery: state.form.seriesQuery,
        series_manual: state.form.series_manual,
        defaultsOpen: state.form.defaultsOpen,
        defaults: state.form.defaults,
        jobs: state.form.jobs,
      }));
    } catch (e) { /* 存储失败忽略 */ }
  }

  function clearPreview() {
    state.form.error = null;
    const area = $("#preview-area");
    if (area) { area.innerHTML = ""; area.dataset.open = "0"; }
  }

  function renderEditor() {
    const box = $("#batch-editor");
    if (box) box.innerHTML = View.batchEditor(state);
    syncRun();
  }

  function selectSeries(path, on) {
    const i = state.form.jobs.findIndex((j) => j.series_dir === path);
    if (on && i < 0) {
      const job = copyData(state.form.defaults);
      job.series_dir = path;
      job.open = state.form.jobs.length === 0;
      state.form.jobs.push(job);
    } else if (!on && i >= 0) {
      state.form.jobs.splice(i, 1);
    }
    clearPreview();
    renderEditor();
  }

  function applyDefaults(jobIndex) {
    const old = state.form.jobs[jobIndex];
    if (!old) return;
    const job = copyData(state.form.defaults);
    job.series_dir = old.series_dir;
    job.open = old.open;
    state.form.jobs[jobIndex] = job;
    clearPreview();
    renderEditor();
  }

  // 预设组多选：勾选顺序 = 版本顺序；首版空 profile 视为默认组。
  // presets_empty=true 表示"一个预设都没勾"，此时仍保留一个默认组版本（空选 = 使用默认预设组）。
  function versionPreset(v) {
    if (v.profile) return v.profile;
    return (state.config && state.config.presets && state.config.presets.default) || "";
  }

  function defaultPreset() {
    return (state.config && state.config.presets && state.config.presets.default) || "";
  }

  function togglePresetPick(jobIndex, profile, on) {
    const job = editorTarget(jobIndex);
    if (!job) return;
    const def = defaultPreset();
    const vi = job.versions.findIndex((v) => versionPreset(v) === profile);
    if (on) {
      if (vi >= 0 && !job.presets_empty) { renderEditor(); return; }
      if (job.presets_empty) {
        // 空选兜底：直接把唯一的默认组版本改造成该预设（只选一个就用它）
        job.versions = [newVersion(profile === def ? "" : profile)];
        job.presets_empty = false;
      } else {
        job.versions.push(newVersion(profile === def ? "" : profile));
      }
      if (jobIndex >= 0) job.open = true;
    } else {
      if (vi < 0) { renderEditor(); return; }
      if (job.versions[vi].cover_image) {
        toast("该版本已上传封面，请在版本卡里用「删除版本」移除", "err");
        renderEditor();
        return;
      }
      job.versions.splice(vi, 1);
      if (!job.versions.length) {
        // 取消到空 = 没有选中预设，回落到默认组版本
        job.versions = [newVersion("")];
        job.presets_empty = true;
      }
    }
    clearPreview();
    renderEditor();
  }

  function changeMode(mode) {
    state.form.mode = mode;
    [state.form.defaults].concat(state.form.jobs).forEach((job) => {
      if (mode === "ui") {
        job.export.delay_s = null;
        job.export.verify = true;
        job.ui = job.ui || { vocal_mode: "none", normalize: false };
        if (job.ui.subtitle_align === undefined) job.ui.subtitle_align = true;
      } else {
        job.export.resolution = null;
        job.ui = null;
      }
    });
    clearPreview();
    renderEditor();
  }

  function syncRun() {
    const page = $("#page-run");
    if (!page) return;
    const hint = $("#mode-hint", page);
    const multi = state.form.jobs.length > 1;
    if (hint) {
      hint.textContent = state.form.mode === "ui"
        ? (multi ? "当前批次统一走 UI 自动剪辑；每剧可独立设置分辨率、人声模式与是否导出。"
                 : "当前任务走 UI 自动剪辑；可设置分辨率、人声模式与是否导出。")
        : (multi ? "当前批次统一走标准串流；每剧参数互不影响，严格按序号执行。"
                 : "当前任务走标准串流；参数只影响这一部剧。");
    }
    $$('[data-path="cut"]', page).forEach((cutEl) => {
      const note = $(`[data-cut-note="${cutEl.dataset.jobIndex}"]`, page);
      if (!note) return;
      const raw = String(cutEl.value).trim();
      const n = raw === "" ? 0 : Number(raw);
      if (!isFinite(n) || n < 0 || n > 3600) {
        note.textContent = "需在 0–3600 秒之间";
        note.className = "chip chip-warn";
      } else {
        note.textContent = n === 0 ? "0 = 不裁剪" : "裁剪 " + n + " 秒";
        note.className = n === 0 ? "chip" : "chip chip-brand";
      }
    });
    const versions = state.form.jobs.reduce((n, j) => n + j.versions.length, 0);
    const exports = state.form.jobs.reduce((n, j) => n + (j.export.enabled ? j.versions.length : 0), 0);
    $$('[data-batch-counts]', page).forEach((el) => {
      el.textContent = `${state.form.jobs.length} ${multi ? "剧" : "部剧"} · ${versions} 个版本 · 预计导出 ${exports} 份`;
    });
    const defaultSnapshot = JSON.stringify(materializeJob(state.form.defaults, false));
    state.form.jobs.forEach((job, i) => {
      const mark = $(`[data-customized="${i}"]`, page);
      if (mark) mark.hidden = JSON.stringify(materializeJob(job, false)) === defaultSnapshot;
    });

    const active = !!(state.run && (state.run.status === "running" || state.run.status === "queued"));
    const batch = !!(state.run && state.run.schema_version === 2);
    const stop = $("#btn-stop", page);
    if (stop) {
      stop.disabled = !active;
      stop.title = active ? (batch ? "停止当前子任务，并且不再启动后续剧" : "停止当前任务") : "当前没有运行中的任务";
      const label = stop.querySelector("span");
      if (label) label.textContent = batch ? "停止整批" : "停止";
    }
    const start = $("#btn-start", page);
    if (start) {
      const hasJobs = !!state.form.jobs.length;
      start.disabled = !hasJobs;
      if (!hasJobs) {
        start.title = "请先在左侧勾选至少一部剧";
      } else {
        start.title = active ? "提交后进入队列；当前任务结束后按剧卡顺序执行"
          : (multi ? "先自动检查批次，再确认提交" : "先自动检查任务，再确认提交");
      }
      const startLabel = start.querySelector("span");
      if (startLabel) startLabel.textContent = multi ? "开始批次" : "开始任务";
    }
    const preview = $("#btn-preview", page);
    if (preview) {
      preview.disabled = !state.form.jobs.length;
      const previewLabel = preview.querySelector("span");
      if (previewLabel) previewLabel.textContent = multi ? "检查批次（dry-run）" : "检查任务（dry-run）";
    }
    const dockNote = $(".action-dock .dock-note", page);
    if (dockNote) dockNote.textContent = (multi ? "严格按剧卡序号串行" : "单剧任务") + " · 子命令固定 --no-watch";
    saveForm();
  }

  function numberOrNull(v) {
    return v === "" || v == null ? null : Number(v);
  }

  function materializeJob(job, withSeries) {
    const selection = { mode: job.selection.mode || "all" };
    if (selection.mode === "range") {
      selection.from = numberOrNull(job.selection.from);
      selection.to = numberOrNull(job.selection.to);
    } else if (selection.mode === "first") {
      selection.n = numberOrNull(job.selection.n);
    }
    const out = {
      selection: selection,
      cut: numberOrNull(job.cut),
      draft_prefix: String(job.draft_prefix || "").trim(),
      versions: job.versions.map((v) => ({
        profile: String(v.profile || ""), cover_image: String(v.cover_image || ""),
        cover_fallback: v.cover_fallback === "source" ? "source" : "abort"
      })),
      export: {
        enabled: !!job.export.enabled,
        dir: String(job.export.dir || "").trim(),
        resolution: state.form.mode === "ui" ? (job.export.resolution || null) : null,
        timeout_min: numberOrNull(job.export.timeout_min),
        retries: numberOrNull(job.export.retries),
        delay_s: state.form.mode === "batch" ? numberOrNull(job.export.delay_s) : null,
        verify: state.form.mode === "ui" ? true : !!job.export.verify
      },
      ui: state.form.mode === "ui" ? {
        vocal_mode: (job.ui && job.ui.vocal_mode) || "none",
        normalize: !!(job.ui && job.ui.normalize),
        subtitle_align: !job.ui || job.ui.subtitle_align !== false
      } : null
    };
    if (withSeries) out.series_dir = job.series_dir;
    return out;
  }

  function payload() {
    return {
      schema_version: 2,
      mode: state.form.mode,
      defaults: materializeJob(state.form.defaults, false),
      jobs: state.form.jobs.map((job) => materializeJob(job, true))
    };
  }

  // 阶段表按链路区分：UI 自动剪辑（ui_pipeline）与串流（batch_runner）步骤不同；
  // 仅导出没有剪辑阶段，只保留一个「导出」阶段。
  const EXPORT_ONLY_STAGES = [{ key: "export", label: "导出", percent: 0 }];
  function stageList(mode) {
    if (mode === "export_only") return EXPORT_ONLY_STAGES;
    return (mode === "ui" ? state.uiStages : state.stages) || [];
  }

  function updateStatus() {
    // SSE 每秒刷新只更新内容，保留用户已展开的实时日志，避免 details 被重建后收回。
    function renderStatus(area) {
      if (!area) return;
      const openStates = {};
      Array.from(area.querySelectorAll("details[data-status-fold]")).forEach((el) => {
        openStates[el.dataset.statusFold] = el.open;
      });
      area.innerHTML = View.statusCard(state.run, state.queue,
        stageList(state.run && state.run.mode), state.currentDismissed,
        state.pending);
      Array.from(area.querySelectorAll("details[data-status-fold]")).forEach((el) => {
        if (Object.prototype.hasOwnProperty.call(openStates, el.dataset.statusFold)) {
          el.open = openStates[el.dataset.statusFold];
        }
      });
    }
    renderStatus($("#status-area"));
    renderStatus($("#status-area-export"));
    const stop = $("#btn-stop");
    if (stop) stop.disabled = !(state.run && (state.run.status === "running" || state.run.status === "queued"));
    const exStop = $("#btn-export-stop");
    if (exStop) exStop.disabled = !(state.run && state.run.status === "running");
    const exStart = $("#btn-export-start");
    if (exStart) exStart.disabled = false;  // 运行中也可提交，进入排队
    updateStatusbar();
  }

  // 批次进入终态后，自动折叠展开的子任务卡片（运行中为看日志展开的，完成后收回）
  function collapseTerminalBatch() {
    ["#status-area", "#status-area-export"].forEach((sel) => {
      const area = $(sel);
      if (!area) return;
      area.querySelectorAll("details.batch-child").forEach((el) => { el.open = false; });
    });
  }

  // 提交结果：忙时进入队列（第 N 位），空闲时立即执行
  function syncSubmitted(res) {
    state.run = res.run;
    state.queue = res.queue || 0;
    state.pending = res.pending || [];
  }

  function submittedToast(res, label) {
    const pos = (res && res.queued_position) || 0;
    const id = (res && (res.submitted || (res.run && res.run.id))) || "";
    if (pos > 0) toast("已加入队列（第 " + pos + " 位）：" + id, "warn");
    else toast(label + "：" + id, "ok");
  }

  // 重跑提交成功后：同步状态、跳运行页、提示并入队位次、滚到排队列表，
  // 让用户立刻看到任务已入队，避免误以为「没排队」而重复点击。
  function afterRerunOk(res, label) {
    syncSubmitted(res);
    location.hash = "#/run";
    updateStatus();
    submittedToast(res, label);
    if (res && res.queued_position > 0) {
      requestAnimationFrame(() => {
        const box = document.querySelector("#status-area .pending-box");
        if (box) box.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    }
    refreshLock();
  }

  // 重跑提交失败：重复重跑冲突用模态框强提示（必须确认），其它错误用长时 toast。
  async function reportRerunError(err) {
    const msg = (err && err.message) || "重跑提交失败";
    if (err && err.data && err.data.conflict_run_id) {
      await window.Dialog.alert({
        title: "重跑未提交：已有相同重跑在队列中",
        msg: msg,
        confirmText: "知道了"
      });
    } else {
      toast(msg, "err", 10000);
    }
  }

  // ── 逐版本封面上传：jobIndex=-1 表示顶部默认模板 ────────────────
  function coverVersion(el) {
    const drop = el.closest("[data-cover-drop]");
    if (!drop) return null;
    const job = editorTarget(Number(drop.dataset.jobIndex));
    return job && job.versions[Number(drop.dataset.versionIndex)];
  }

  async function uploadCoverFile(file, version) {
    if (!file || !version) return;
    if (!/^image\/(png|jpeg|webp)$/.test(file.type) &&
        !/\.(png|jpe?g|webp)$/i.test(file.name)) {
      toast("只支持 PNG / JPG / WEBP", "err");
      return;
    }
    if (file.size > 20 * 1024 * 1024) {
      toast("图片不能超过 20 MB", "err");
      return;
    }
    try {
      const res = await API.uploadCover(file);
      version.coverInfo = {
        path: res.path, name: res.name, width: res.width, height: res.height,
        size: res.size, warnings: res.warnings || [], url: URL.createObjectURL(file)
      };
      version.cover_image = res.path;
      clearPreview();
      renderEditor();
      const n = (res.warnings || []).length;
      toast(n ? "已上传，但尺寸不合规：" + res.warnings.join("；")
              : "封面上传成功：" + res.width + "×" + res.height,
            n ? "warn" : "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  function clearCover(version) {
    if (!version) return;
    version.coverInfo = null;
    version.cover_image = "";
    clearPreview();
    renderEditor();
    toast("已清除本版本封面；其它版本不受影响", "info");
  }

  function showBatchError(err) {
    const contract = err.contract || {};
    state.form.error = {
      message: err.message,
      job_index: contract.job_index,
      field: contract.field || "",
      code: contract.code || ""
    };
    const index = Number(contract.job_index);
    if (Number.isInteger(index) && state.form.jobs[index]) state.form.jobs[index].open = true;
    renderEditor();
    const area = $("#preview-area");
    if (area) {
      area.innerHTML = View.previewError(err);
      area.dataset.open = "1";
    }
    requestAnimationFrame(() => {
      const card = Number.isInteger(index) && $(`[data-job-card="${index}"]`);
      if (card) {
        card.open = true;
        card.scrollIntoView({ behavior: "smooth", block: "center" });
        const field = String(contract.field || "");
        const input = Array.from(card.querySelectorAll("[data-path],[data-cover-path]"))
          .find((el) => {
            const p = el.dataset.path || el.dataset.coverPath;
            return p === field || (p && field && (p.startsWith(field + ".") || field.startsWith(p + ".")));
          });
        if (input) {
          input.classList.add("field-invalid");
          if (input.matches("input,select")) input.focus();
        }
      }
    });
  }

  function bindRunPage() {
    const page = $("#page-run");
    page.addEventListener("input", (e) => {
      if (e.target.id === "ex-search") {
        renderDraftList();
        return;
      }
      if (e.target.id === "series-search") {
        const pos = e.target.selectionStart;
        state.form.seriesQuery = e.target.value;
        renderEditor();
        const box = $("#series-search", page);
        if (box) { box.focus(); box.setSelectionRange(pos, pos); }
        return;
      }
      if (e.target.id === "series-manual") {
        state.form.series_manual = e.target.value;
        saveForm();
        return;
      }
      if (e.target.dataset && e.target.dataset.jobIndex != null && e.target.dataset.path
          && e.target.type !== "checkbox" && e.target.type !== "radio" && e.target.tagName !== "SELECT") {
        const hadError = !!state.form.error;
        collectInput(e.target);
        clearPreview();
        if (hadError) renderEditor(); else syncRun();
      }
    });
    page.addEventListener("change", (e) => {
      if (e.target.dataset && e.target.dataset.exDraft != null) {
        const name = e.target.dataset.exDraft;
        const i = state.exSelected.indexOf(name);
        if (e.target.checked && i < 0) state.exSelected.push(name);
        if (!e.target.checked && i >= 0) state.exSelected.splice(i, 1);
        renderDraftList();
        updateExHint();
        return;
      }
      if (e.target.dataset && e.target.dataset.exProfile != null) {
        const name = e.target.dataset.exProfile;
        if (e.target.checked) {
          // 换预设导出每草稿只换 1 个预设：勾新的直接替换旧的（与后端校验一致）
          state.exProfiles = state.exPresetMode === "switch"
            ? [name]
            : (state.exProfiles.indexOf(name) >= 0 ? state.exProfiles : state.exProfiles.concat([name]));
        } else {
          state.exProfiles = state.exProfiles.filter((p) => p !== name);
        }
        renderProfileList();
        updateExHint();
        return;
      }
      if (e.target.id === "ex-cover-fallback") {
        state.exCoverFallback = e.target.checked;
        return;
      }
      if (e.target.name === "ex-mode") {
        state.exMode = e.target.value;
        // 切回单剧导出时只保留第一个勾选，避免遗留多选
        if (state.exMode !== "batch" && state.exSelected.length > 1) {
          state.exSelected = state.exSelected.slice(0, 1);
        }
        renderDraftList();
        updateExHint();
        return;
      }
      if (e.target.name === "ex-preset-mode") {
        state.exPresetMode = e.target.value;
        const wrapped = state.exPresetMode !== "as_is";
        // 换预设导出只换 1 个：从多选切过来时保留最后一次勾选
        if (state.exPresetMode === "switch" && state.exProfiles.length > 1) {
          state.exProfiles = state.exProfiles.slice(-1);
          renderProfileList();
        }
        const sec = $("#ex-profile-sec");
        if (sec) sec.hidden = !wrapped;
        const cap = $("#ex-preset-cap");
        if (cap) {
          cap.textContent = state.exPresetMode === "switch"
            ? "勾选 1 个新预设（换预设导出只换这一个）"
            : "勾选新预设 · 勾选顺序即导出顺序";
        }
        const dir = $("#ex-dir");
        if (dir) dir.disabled = wrapped;
        const dirHint = $("#ex-dir-hint");
        if (dirHint) {
          dirHint.textContent = wrapped
            ? "涉及换预设会克隆新草稿，固定使用 presets.json 的导出根，此输入已禁用。"
            : "";
        }
        const note = $("#ex-preset-note");
        if (note) {
          note.textContent = state.exPresetMode === "switch"
            ? "「草稿当前预设」= 草稿自身正在用的预设（通常为默认预设，也可能被改过）。换预设导出只克隆并导出你勾选的新预设，不导草稿当前预设版。"
            : "「草稿当前预设」= 草稿自身正在用的预设（通常为默认预设，也可能被改过）。多预设导出先按草稿当前预设导 1 份，再把勾选的新预设各克隆成「原名_预设名」导 1 份。";
        }
        updateExHint();
        return;
      }
      if (e.target.dataset && e.target.dataset.seriesPath != null) {
        selectSeries(e.target.dataset.seriesPath, e.target.checked);
        return;
      }
      if (e.target.dataset && e.target.dataset.presetToggle != null) {
        togglePresetPick(Number(e.target.dataset.jobIndex), e.target.dataset.presetToggle, e.target.checked);
        return;
      }
      if (e.target.dataset && e.target.dataset.coverFile != null) {
        const f = e.target.files && e.target.files[0];
        if (f) uploadCoverFile(f, coverVersion(e.target));
        e.target.value = "";
        return;
      }
      if (e.target.name === "mode") {
        changeMode(e.target.value);
        return;
      }
      if (e.target.dataset && e.target.dataset.jobIndex != null && e.target.dataset.path) {
        collectInput(e.target);
        clearPreview();
        if (e.target.type === "radio" || e.target.type === "checkbox" || e.target.tagName === "SELECT") {
          renderEditor();
        } else {
          syncRun();
        }
      }
    });
    page.addEventListener("keydown", (e) => {
      const drop = e.target.closest && e.target.closest("[data-cover-drop]");
      if (drop && e.target === drop && (e.key === "Enter" || e.key === " ")) {
        e.preventDefault();
        const fi = $("[data-cover-file]", drop);
        if (fi) fi.click();
      }
    });
    ["dragenter", "dragover"].forEach((ev) => {
      page.addEventListener(ev, (e) => {
        const drop = e.target.closest && e.target.closest("[data-cover-drop]");
        if (!drop) return;
        e.preventDefault();
        drop.classList.add("drag");
      });
    });
    page.addEventListener("dragleave", (e) => {
      const drop = e.target.closest && e.target.closest("[data-cover-drop]");
      if (drop) drop.classList.remove("drag");
    });
    page.addEventListener("drop", (e) => {
      const drop = e.target.closest && e.target.closest("[data-cover-drop]");
      if (!drop) return;
      e.preventDefault();
      drop.classList.remove("drag");
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) uploadCoverFile(f, coverVersion(drop));
    });
    page.addEventListener("toggle", (e) => {
      const card = e.target.closest && e.target.closest("[data-job-card]");
      if (card && e.target === card) {
        const job = state.form.jobs[Number(card.dataset.jobCard)];
        if (job) job.open = card.open;
      }
      if (e.target.id === "batch-defaults") state.form.defaultsOpen = e.target.open;
    }, true);

    // 刷新只更新候选项，不改已选顺序或任何剧卡参数。
    async function refreshSeriesList() {
      const btn = $("#btn-series-refresh", page);
      if (btn) { btn.disabled = true; btn.textContent = "刷新中…"; }
      try {
        const r = await API.series();
        state.series = r.series || [];
        renderEditor();
        toast(state.series.length ? ("剧集目录已刷新：" + state.series.length + " 个")
                                  : "素材根下未扫描到剧集目录",
              state.series.length ? "ok" : "warn");
      } catch (err) {
        toast("刷新失败：" + err.message, "err");
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = "刷新剧集"; }
      }
    }

    page.addEventListener("click", async (e) => {
      const clear = e.target.closest("[data-cover-clear]");
      if (clear) {
        clearCover(coverVersion(clear));
        return;
      }
      const drop = e.target.closest("[data-cover-drop]");
      if (drop) {
        const version = coverVersion(drop);
        if (version && !version.cover_image) {
          const fi = $("[data-cover-file]", drop);
          if (fi) fi.click();
        }
        return;
      }
      const btn = e.target.closest("button");
      if (!btn || !page.contains(btn)) return;
      const id = btn.id;
      try {
        if (btn.dataset.runTab) {
          state.runTab = btn.dataset.runTab;
          applyRunTab();
          return;
        }
        if (btn.dataset.applyDefaults != null) {
          applyDefaults(Number(btn.dataset.applyDefaults));
          toast("已应用批量默认值；剧目录与顺序保持不变", "ok");
          return;
        }
        if (id === "btn-apply-all-defaults") {
          if (!state.form.jobs.length) return;
          const conf = await window.Dialog.confirm({
            title: "应用批量默认值到全部剧",
            subtitle: "覆盖每卡的选集、裁剪、前缀、版本封面与导出参数",
            text: "各卡剧目录、选择顺序和折叠状态保持不变。",
            confirmText: "应用到全部剧"
          });
          if (!conf.ok) return;
          state.form.jobs.forEach((job, i) => applyDefaults(i));
          toast("已按当前顺序应用全部剧卡", "ok");
          return;
        }
        if (btn.dataset.addVersion != null) {
          const index = Number(btn.dataset.addVersion);
          const job = editorTarget(index);
          const used = job.versions.map((v) => v.profile);
          const profiles = (state.config && state.config.presets && state.config.presets.profiles) || [];
          const profile = profiles.find((p) => used.indexOf(p) < 0) || "";
          job.versions.push(newVersion(profile));
          if (index >= 0) job.open = true;
          clearPreview();
          renderEditor();
          return;
        }
        if (btn.dataset.removeVersion != null) {
          const job = editorTarget(Number(btn.dataset.jobIndex));
          const vi = Number(btn.dataset.removeVersion);
          if (job && vi > 0 && job.versions[vi]) job.versions.splice(vi, 1);
          clearPreview();
          renderEditor();
          return;
        }
        if (btn.dataset.removeJob != null) {
          const job = state.form.jobs[Number(btn.dataset.removeJob)];
          if (job) selectSeries(job.series_dir, false);
          return;
        }
        if (btn.dataset.clearDrafts != null) {
          if (!state.exSelected.length) return;
          state.exSelected = [];
          renderDraftList();
          updateExHint();
          return;
        }
        if (btn.dataset.clearSeries != null) {
          if (!state.form.jobs.length) return;
          const conf = await window.Dialog.confirm({
            title: "清空已选剧集",
            subtitle: "移除全部剧卡",
            text: "已填写的每剧参数会一起丢弃；源剧集目录与已有草稿不受影响。",
            tone: "danger",
            confirmText: "清空"
          });
          if (!conf.ok) return;
          state.form.jobs = [];
          clearPreview();
          renderEditor();
          return;
        }
        if (id === "btn-series-add") {
          collectForm();
          const path = state.form.series_manual;
          if (!path) { toast("请先填写白名单内的剧集绝对路径", "err"); return; }
          if (state.form.jobs.some((j) => j.series_dir === path)) {
            toast("该剧已在批次中", "info");
            return;
          }
          selectSeries(path, true);
          state.form.series_manual = "";
          renderEditor();
          return;
        }
        if (id === "btn-series-refresh") {
          await refreshSeriesList();
          return;
        }
        if (id === "btn-export-reload") {
          state.exDrafts = null;
          await initExportPane();
          toast("草稿列表已刷新", "ok");
          return;
        }
        if (id === "btn-export-stop") {
          const conf = await window.Dialog.confirm({
            title: "确认停止导出",
            subtitle: "将终止当前正在执行的导出任务",
            text: "正在导出的草稿若中断，半成品文件按现有清理规则处理。",
            tone: "danger",
            confirmText: "停止导出"
          });
          if (!conf.ok) return;
          const res = await API.stop();
          toast(res.stopped ? "已请求停止导出" : (res.reason || "未停止"),
                res.stopped ? "warn" : "info");
          return;
        }
        if (id === "btn-export-start") {
          if (state.exPresetMode !== "as_is" && !state.exProfiles.length) {
            toast(state.exPresetMode === "switch"
              ? "换预设导出需要至少勾选 1 个新预设"
              : "多预设导出需要至少勾选 1 个新预设", "err");
            return;
          }
          const p = exportPayload();
          if (!p.items.length) {
            toast("请先勾选要导出的草稿", "err");
            return;
          }
          const rebaseAll = state.exPresetMode !== "as_is" && state.exProfiles.length > 0;
          const draftSet = Array.from(new Set(p.items.map((it) => it.draft)));
          const conf = await window.Dialog.confirm({
            title: "确认导出",
            subtitle: state.exPresetMode === "switch" ? "克隆草稿、换预设后只导新预设一份"
              : rebaseAll ? "克隆草稿、换预设后导出" : "直接导出已存在的草稿",
            text: state.exMode === "batch"
              ? "批量导出会在同一次任务中顺序处理这些草稿。"
              : "",
            details: [
              "草稿数：" + draftSet.length,
              draftSet.slice(0, 6).join("、") + (draftSet.length > 6 ? " 等" : ""),
              "换预设：" + (rebaseAll
                ? state.exPresetMode === "switch"
                  ? state.exProfiles.join("、") + "（仅新预设版，不含草稿当前预设版）"
                  : state.exProfiles.join("、") + "（另含草稿当前预设版 1 份/草稿）"
                : "否"),
              "成品份数：" + p.items.length,
              "封面兜底：" + (rebaseAll
                ? (state.exCoverFallback
                    ? "缺组封面时复用源草稿封面"
                    : "缺组封面时抽帧，失败则中止")
                : "不涉及"),
              "导出目录：" + (p.export_dir || "（presets.json 默认）"),
              "单条超时：" + (p.export_timeout ? p.export_timeout + " 分钟（无进展判负）" : "停滞检测（有进展就不杀）")
            ],
            confirmText: "开始导出"
          });
          if (!conf.ok) return;
          setBusy(btn, true);
          try {
            const res = await API.runExportOnly(p);
            syncSubmitted(res);
            updateStatus();
            submittedToast(res, "导出任务已提交");
            refreshLock();
          } finally {
            setBusy(btn, false);
          }
          return;
        }
        if (id === "btn-preview") {
          const area = $("#preview-area");
          if (area.dataset.open === "1") {
            area.innerHTML = "";
            area.dataset.open = "0";
            return;
          }
          collectForm();
          setBusy(btn, true);
          try {
            area.innerHTML = View.previewBlock(await API.preview(payload()));
            area.dataset.open = "1";
          } finally {
            setBusy(btn, false);
          }
        } else if (id === "btn-start") {
          collectForm();
          const p = payload();
          if (!p.jobs.length) { toast("请先按执行顺序选择至少一部剧", "err"); return; }
          setBusy(btn, true);
          try {
            // 开始也必须先通过同一次物化参数的 dry-run，禁止绕过字段级错误。
            const check = await API.preview(p);
            const area = $("#preview-area");
            if (area) { area.innerHTML = View.previewBlock(check); area.dataset.open = "1"; }
            const jobs = check.jobs || [];
            const totalExports = jobs.reduce((n, j) => n + (j.export_count || 0), 0);
            const conf = await window.Dialog.confirm({
              title: "确认开始多剧批次",
              subtitle: "严格按以下顺序逐剧串行执行；期间剪映窗口会被自动操作",
              text: "检查已通过。失败剧默认不阻断后续剧；停止按钮会停止整批。",
              details: [
                "模式：" + (p.mode === "ui" ? "UI 自动剪辑" : "标准串流"),
                "执行顺序：" + jobs.map((j) => `${j.sequence}.${(j.series_dir || "").split(/[\\/]/).filter(Boolean).pop()}`).join(" → "),
                "总剧数：" + jobs.length,
                "选集 / 版本：" + jobs.map((j) => `${j.sequence}=${j.episode_count}集/${j.version_count}版`).join("，"),
                "实际导出份数：" + totalExports,
                ...jobs.map((j) => {
                  const name = (j.series_dir || "").split(/[\\/]/).filter(Boolean).pop();
                  return `${j.sequence}. ${name}\n${(j.plan_lines || []).join("\n")}`;
                })
              ],
              confirmText: "开始批次"
            });
            if (!conf.ok) return;
            const res = await API.start(p);
            syncSubmitted(res);
            updateStatus();
            submittedToast(res, "批次已提交");
            refreshLock();
          } finally {
            setBusy(btn, false);
            syncRun();
          }
        } else if (id === "btn-stop") {
          const batch = !!(state.run && state.run.schema_version === 2);
          const multi = !!(state.run && (state.run.account_total || 0) > 1);
          const conf = await window.Dialog.confirm({
            title: batch ? "确认停止整批" : "确认停止任务",
            subtitle: batch ? "终止当前子任务，并且不再启动后续剧" : "将终止当前正在执行的剪辑任务",
            text: batch
              ? "已完成剧的结果保留；当前剧标为停止，未开始剧不再执行。"
              : (multi ? "当前账号与后续账号会一并终止，半成品副本将被清理。"
                       : "任务会立即终止，已生成的中间结果按现有清理规则处理。"),
            tone: "danger",
            confirmText: batch ? "停止整批" : "停止任务"
          });
          if (!conf.ok) return;
          const res = await API.stop();
          toast(res.stopped
            ? (batch ? "已请求停止整批：不会启动后续剧"
                : (multi ? "已请求停止：当前账号与后续账号一并终止，半成品副本会清理"
                         : "已请求停止（pid " + res.pid + "）"))
            : (res.reason || "未停止"), res.stopped ? "warn" : "info");
        }
      } catch (err) {
        if (id === "btn-preview" || id === "btn-start") showBatchError(err);
        else toast(err.message, "err");
      }
    });
  }

  // ── 归档清理页 ─────────────────────────────────────────────────
  async function loadManifests() {
    const page = $("#page-archive");
    page.innerHTML = View.skeleton(5);
    try {
      const res = await API.manifests();
      state.manifests = res.manifests || [];
      pruneArchiveSelection();
      renderArchive();
    } catch (err) {
      toast(err.message, "err");
      state.manifests = [];
      renderArchive();
    }
  }

  function renderArchive() {
    $("#page-archive").innerHTML = View.archive(state);
  }

  // 多选与页面共用同一份可见性规则，隐藏项不会被默认选中或提交。
  function pruneArchiveSelection() {
    const eligible = (state.manifests || []).filter(function (m) {
      return View.archiveEligible(m, state.archiveAction || "archive");
    });
    const ok = {};
    eligible.forEach(function (m) { ok[m.draft] = true; });
    // 历史页「连成品清理」跳入：预选指定剧（含其各版本），动作已是「彻底清理」
    if (state._archivePreselect) {
      const target = state._archivePreselect;
      state._archivePreselect = null;
      const matched = eligible.filter(function (m) {
        return m.draft === target || String(m.draft || "").indexOf(target + "_") === 0;
      }).map(function (m) { return m.draft; });
      const finals = matched.length ? matched : eligible.filter(function (m) {
        return String(m.draft || "").indexOf(target) >= 0;
      }).map(function (m) { return m.draft; });
      if (finals.length) {
        state.archiveDrafts = finals;
        state.archiveDraft = finals[0];
        return;
      }
    }
    state.archiveDrafts = (state.archiveDrafts || []).filter(function (d) { return ok[d]; });
    if (!state.archiveDrafts.length && eligible.length) {
      state.archiveDrafts = [eligible[0].draft];
    }
    state.archiveDraft = state.archiveDrafts[0] || "";
  }

  // 历史页「连成品清理…」：跳到归档/清理页，预选该剧、选中「彻底清理」，
  // 复用该页的 dry-run 计划 + 确认流程，不在历史页直接删成品。
  function gotoArchiveClean(draftName) {
    if (!draftName) return;
    state.archiveAction = "clean";
    state._archivePreselect = draftName;
    goPage("archive");
  }

  function currentArchiveAction() {
    const el = $('input[name="arc-action"]:checked');
    state.archiveAction = el ? el.value
      : (["archive", "archive_clean", "clean"].includes(state.archiveAction) ? state.archiveAction : "archive");
    return state.archiveAction;
  }

  function currentScope() {
    const el = $('input[name="arc-scope"]:checked');
    state.archiveScope = el ? el.value : (state.archiveScope || "inter");
    return state.archiveScope;
  }

  function archivePlanPayload(extraDrafts) {
    const action = currentArchiveAction();
    // 三档优先级：all（全部产物）> drafts（中间+草稿）> inter（只中间）。
    // 纯归档（archive）不清理任何产物；归档并清理（archive_clean）固定全量；
    // 清理范围三档只对「彻底清理」有意义。
    const scope = currentScope();
    const intermediatesOnly = action === "clean" ? scope !== "all" : false;
    const includeDrafts = action === "archive_clean" ? true
      : (action === "clean" ? scope !== "inter" : false);
    const selectedDrafts = (state.archiveDrafts || []).slice();
    state.archiveDraft = selectedDrafts[0] || "";
    return {
      action: action,
      draft: state.archiveDraft,
      drafts: selectedDrafts,
      intermediates_only: intermediatesOnly,
      include_drafts: includeDrafts,
      extra_drafts: (extraDrafts || []).slice()
    };
  }

  function checkedExtraDrafts() {
    return Array.prototype.slice
      .call(document.querySelectorAll("[data-extra-draft]"))
      .filter(function (el) { return el.checked; })
      .map(function (el) { return el.dataset.extraDraft; });
  }

  function bindArchivePage() {
    const page = $("#page-archive");
    page.addEventListener("change", (e) => {
      const t = e.target;
      if (t && t.dataset && t.dataset.arcDraft) {
        const nm = t.dataset.arcDraft;
        const cur = state.archiveDrafts || [];
        state.archiveDrafts = t.checked
          ? (cur.indexOf(nm) < 0 ? cur.concat([nm]) : cur)
          : cur.filter(function (x) { return x !== nm; });
        state.archiveDraft = state.archiveDrafts[0] || "";
        state.lastPlan = null;
        renderArchive();
        return;
      }
      if (t.name === "arc-action") {
        state.archiveAction = t.value;
        state.lastPlan = null;
        pruneArchiveSelection();   // 动作切换：剔除在新动作下已处理完的选中项
        renderArchive();
        const area = $("#plan-area");
        if (area) area.innerHTML = `<p class="hint">动作已切换，请重新生成计划。</p>`;
      } else if (t.name === "arc-scope") {
        state.archiveScope = t.value;
        state.lastPlan = null;
        const area = $("#plan-area");
        if (area) area.innerHTML = `<p class="hint">清理范围已变更，请重新生成计划。</p>`;
      }
    });
    // 清单筛选（委托，重渲染后仍有效）
    page.addEventListener("input", (e) => {
      if (e.target.id !== "f-arc-q") return;
      state.archQuery = e.target.value;
      const pos = e.target.selectionStart;
      renderArchive();
      const q2 = $("#f-arc-q");
      if (q2) { q2.focus(); q2.setSelectionRange(pos, pos); }
    });
    page.addEventListener("click", async (e) => {
      const btn = e.target.closest("button");
      if (!btn || !page.contains(btn)) return;
      const id = btn.id;
      try {
        if (id === "btn-reload-manifests") {
          await loadManifests();
        } else if (id === "arc-sel-all") {
          const vis = Array.prototype.slice
            .call(document.querySelectorAll("[data-arc-draft]"))
            .map(function (el) { return el.dataset.arcDraft; });
          state.archiveDrafts = vis;
          state.archiveDraft = vis[0] || "";
          state.lastPlan = null;
          renderArchive();
        } else if (id === "arc-sel-none") {
          state.archiveDrafts = [];
          state.archiveDraft = "";
          state.lastPlan = null;
          renderArchive();
        } else if (id === "btn-plan" || id === "btn-plan-extra") {
          if (!(state.archiveDrafts || []).length) { toast("请先选择草稿", "err"); return; }
          setBusy(btn, true);
          const payload = archivePlanPayload(
            id === "btn-plan-extra" ? checkedExtraDrafts() : []);
          try {
            const res = await API.plan(payload);
            if (!!res.include_drafts !== payload.include_drafts) {
              state.lastPlan = null;
              throw new Error("后端未接受本次草稿清理选项，请重启 Console 后重新生成计划；尚未执行任何删除");
            }
            state.lastPlan = res;
            $("#plan-area").innerHTML = View.planBlock(res, false);
            toast(id === "btn-plan-extra"
              ? "已按所选引用者重新生成计划（dry-run）"
              : "计划已生成（dry-run，磁盘未变化）", "ok");
          } finally {
            setBusy(btn, false);
          }
        } else if (id === "btn-execute") {
          const token = btn.dataset.token;
          const planned = state.lastPlan || {};
          const action = planned.action || currentArchiveAction();
          const includeDrafts = !!planned.include_drafts;
          const plannedDrafts = Array.isArray(planned.drafts) && planned.drafts.length
            ? planned.drafts : (planned.draft ? [planned.draft] : []);
          const draftLine = plannedDrafts.length > 1
            ? "草稿：批量 " + plannedDrafts.length + " 部"
            : "草稿：" + (planned.draft || state.archiveDraft || "-");
          const conf = await window.Dialog.confirm({
            title: includeDrafts ? "确认连同剪映草稿删除" : "确认真实执行",
            subtitle: "将按上一步生成的 dry-run 计划改动磁盘",
            text: includeDrafts
              ? "会删除计划中的文件与剪映草稿，操作不可撤销。阻断项不会执行；依赖草稿的中间目录若草稿删除失败会被跳过。"
              : action === "archive_clean"
                ? "先清中间产物，再归档成品（封面不卡归档，只认 mp4+progress）；失败任务残留与草稿一并清理，有完整成品但归档冲突的版本会保留。"
                : action === "clean"
                  ? "会删除计划中的文件，保留草稿；阻断项不会执行。"
                  : "只移动并校验成品包，草稿与中间产物保持原位。",
            details: [
              draftLine,
              "动作：" + ({ archive: "纯归档", archive_clean: "归档并清理", clean: "清理" }[action] || action),
              "执行步骤：" + ((planned.steps || [action]).join(" → ")),
              "连同剪映草稿删除：" + (includeDrafts ? "是" : "否")
            ],
            tone: "danger",
            confirmText: "真实执行"
          });
          if (!conf.ok) return;
          setBusy(btn, true);
          try {
            const res = await API.execute({ token: token });
            // 先刷新草稿/清单列表（会重建整页），再把执行结果回填到计划区，
            // 否则先渲染结果会被 loadManifests 的重绘抹掉，看起来像"清理完没反应"。
            await loadManifests();
            const planArea = $("#plan-area");
            if (planArea) planArea.innerHTML = View.executeBlock(res);
            toast(res.exit_code === 0 ? "执行成功，列表已刷新"
              : "执行失败（退出码 " + res.exit_code + "）",
              res.exit_code === 0 ? "ok" : "err");
          } finally {
            btn.classList.remove("busy");
            btn.disabled = false;
          }
        }
      } catch (err) {
        toast(err.message, "err");
        if (id === "btn-plan") await loadManifests();
      }
    });
  }

  // ── 历史页 ─────────────────────────────────────────────────────
  async function loadHistory() {
    const page = $("#page-history");
    page.innerHTML = View.skeleton(6);
    try {
      const res = await API.runs();
      state.history = res.runs || [];
      state.externalHistory = res.external || [];
      state.manualHistory = res.manual_ops || [];
      state.historyError = "";
      state.detail = null;
      renderHistoryPage();
    } catch (err) {
      toast(err.message, "err");
      // 三个来源同一次请求失败，必须一起清空：只清前两个会留下上次的「归档清理 21」，
      // 造出「0 / 0 / 21」的半新半旧视图（2026-12-19 实测：后端没起时页面显示 21 条）。
      state.history = [];
      state.externalHistory = [];
      state.manualHistory = [];
      state.historyError = err.message || "请求失败";
      renderHistoryPage();
    }
  }

  function renderHistoryPage() {
    const page = $("#page-history");
    const focusManual = !!state.focusManualHistory;
    if (focusManual) state.historyTab = "manual";
    page.innerHTML = View.history(state);
    bindHistoryRows();
    initHistoryColResize();
    if (focusManual) {
      state.focusManualHistory = false;
      requestAnimationFrame(() => {
        const target = $("#manual-history");
        if (target) target.scrollIntoView({ block: "start" });
      });
    }
  }

  // 历史表格列宽：拖动表头右边缘调整，宽度记在 localStorage；双击边缘恢复默认
  const HISTORY_COL_DEFAULT = [180, 150, 112, 96, 118, 240, 92, 110, 260, 218];

  function initHistoryColResize() {
    const table = $("#page-history .history-table");
    if (!table) return;
    const cols = Array.from(table.querySelectorAll("colgroup > col"));
    const ths = Array.from(table.querySelectorAll("thead > tr > th"));
    if (!cols.length || cols.length !== ths.length) return;

    let saved = null;
    try { saved = JSON.parse(localStorage.getItem("jy-history-cols") || "null"); } catch (e) {}
    if (Array.isArray(saved) && saved.length === cols.length) {
      saved.forEach((w, i) => {
        if (i < cols.length - 1 && Number(w) > 40) cols[i].style.width = Math.round(w) + "px";
      });
    }
    // 操作列不开放拖拽，也不沿用旧缓存里可能过窄的宽度；按钮在列内自动换行。
    cols[cols.length - 1].style.width = HISTORY_COL_DEFAULT[cols.length - 1] + "px";

    function saveWidths() {
      const widths = ths.map((th) => Math.round(th.getBoundingClientRect().width));
      try { localStorage.setItem("jy-history-cols", JSON.stringify(widths)); } catch (e) {}
      // 保存后立即生效，避免表格按内容重新分配
      widths.forEach((w, i) => { cols[i].style.width = w + "px"; });
    }

    ths.forEach((th, i) => {
      if (i === ths.length - 1) return;   // 最后一列（操作）不提供拖拽
      const grip = document.createElement("span");
      grip.className = "col-resizer";
      grip.title = "拖动调整列宽，双击恢复默认";
      th.appendChild(grip);

      grip.addEventListener("mousedown", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const startX = e.clientX;
        const startW = th.getBoundingClientRect().width;
        document.body.classList.add("col-resizing");
        function onMove(ev) {
          const w = Math.max(60, Math.round(startW + (ev.clientX - startX)));
          cols[i].style.width = w + "px";
        }
        function onUp() {
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
          document.body.classList.remove("col-resizing");
          saveWidths();
        }
        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });

      grip.addEventListener("dblclick", (e) => {
        e.preventDefault();
        e.stopPropagation();
        cols[i].style.width = HISTORY_COL_DEFAULT[i] + "px";
        saveWidths();
      });
    });
  }

  function switchHistoryTab(name) {
    if (["console", "external", "manual"].indexOf(name) < 0) return;
    state.historyTab = name;
    const page = $("#page-history");
    if (!page) return;
    $$("[data-history-tab]", page).forEach((btn) => {
      const active = btn.dataset.historyTab === name;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
      btn.tabIndex = active ? 0 : -1;
    });
    ["console", "external", "manual"].forEach((key) => {
      const panel = $("#history-panel-" + key, page);
      if (panel) panel.hidden = key !== name;
    });
  }

  function bindHistoryRows() {
    // 事件委托：仅导出按钮（比行点击优先级高，stopPropagation 避免同时打开详情）
    const page = $("#page-history");
    if (page && !page.dataset.exportBound) {
      page.dataset.exportBound = "1";
      page.addEventListener("click", async (e) => {
        const tab = e.target.closest("[data-history-tab]");
        if (tab) {
          switchHistoryTab(tab.dataset.historyTab);
          return;
        }
        // 点下拉菜单项后收起下拉（不影响后续 closest 命中）
        const menuOpt = e.target.closest(".row-menu button");
        if (menuOpt) {
          const wrap = menuOpt.closest(".row-menu-wrap");
          if (wrap) wrap.open = false;
        }
        // 分页（内部 / 外部各一套）
        const hp = e.target.closest("[data-hpage]");
        if (hp) {
          state.historyPage = parseInt(hp.dataset.hpage, 10) || 1;
          renderHistoryPage();
          return;
        }
        const ep = e.target.closest("[data-epage]");
        if (ep) {
          state.externalPage = parseInt(ep.dataset.epage, 10) || 1;
          renderHistoryPage();
          return;
        }
        // 普通清理保留草稿；连草稿清理是独立的危险入口。jobId 非空 = 只清该子任务。
        const cleanRun = e.target.closest("[data-clean-run],[data-clean-drafts]");
        if (cleanRun) {
          e.stopPropagation();
          const includeDrafts = !!cleanRun.dataset.cleanDrafts;
          const rid = includeDrafts ? cleanRun.dataset.cleanDrafts : cleanRun.dataset.cleanRun;
          const jobId = cleanRun.dataset.job || "";
          const target = jobId ? `子任务：${jobId}\n主任务：${rid}` : `运行记录：${rid}`;
          const res = await window.Dialog.confirm({
            title: includeDrafts ? "连同剪映草稿清理" : "清理任务残留",
            subtitle: includeDrafts ? "危险：草稿删除后不可恢复" : "只删控制台日志与可安全删除的中间文件",
            text: includeDrafts
              ? `${target}\n只删除 cleanup_manifest 明确归属于${jobId ? "该子任务" : "当前任务"}的草稿，以及可安全删除的日志/中间文件。\n错误归属、活动任务、共享引用或路径异常都会阻断；旧任务不会按草稿名猜删。成品和断点状态仍保留。`
              : `${target}\n将删除 Console 日志与可安全删除的中间文件。\n会保留：成品、全部剪映草稿、断点状态及 pipeline/_work_* 中间目录。`,
            confirmText: includeDrafts ? "删除草稿与残留" : "清理",
            tone: "danger"
          });
          if (!res.ok) return;
          const btnLabel = cleanRun.textContent;
          try {
            cleanRun.disabled = true;
            cleanRun.textContent = includeDrafts ? "删除中…" : "清理中…";
            const out = await API.cleanRun(rid, includeDrafts, jobId);
            const mb = (out.freed || 0) / 1024 / 1024;
            const issues = (out.blocked || []).concat(out.failed || []);
            let msg = out.removed && out.removed.length
              ? `已清理成功：${out.removed.length} 项，释放 ${mb.toFixed(1)} MB`
              : "已检查：当前没有可清理的残留";
            if (issues.length) {
              msg += `；${issues.length} 项阻断/失败：${issues[0].reason || issues[0].error || "请查看审计"}`;
            } else if ((out.notes || []).length) {
              msg += "；" + out.notes[0];
            }
            const residual = Number(out.residual);
            if (!isNaN(residual) && residual > 0) {
              msg += `；仍有 ${residual} 项可清理残留，可再清理一次`;
            }
            toast(msg, issues.length || residual > 0 ? "warn" : "ok");
            // 刷新历史列表，让该行立即出现「已清理」徽标；详情若正打开也同步恢复。
            const detailOpen = !!(state.detail && state.detail.run
              && state.detail.run.id === rid);
            await loadHistory();
            if (detailOpen) {
              try {
                state.detail = await API.runDetail(rid);
                renderHistoryPage();   // 整页重绘才能把详情面板恢复出来
              } catch (e) { /* 列表已刷新，详情刷新失败忽略 */ }
            }
          } catch (err) {
            toast(err.message, "err");
            cleanRun.disabled = false;
            cleanRun.textContent = btnLabel;
          }
          return;
        }
        // 归档/清理记录：日志改为整宽行展开（原来挤在窄列里根本看不全）
        const mopLog = e.target.closest("[data-mop-log]");
        if (mopLog) {
          const idx = parseInt(mopLog.dataset.mopLog, 10);
          const detail = document.querySelector('[data-mop-detail="' + idx + '"]');
          if (!detail) return;
          const opening = detail.hasAttribute("hidden");
          if (opening) {
            const box = detail.querySelector("[data-mop-log-body]");
            if (box && !box.dataset.loaded) {
              const rec = (state.manualHistory || [])[idx] || {};
              box.innerHTML = window.View.logTailHtml(window.View.manualLogText(rec));
              box.dataset.loaded = "1";
            }
            detail.removeAttribute("hidden");
          } else {
            detail.setAttribute("hidden", "");
          }
          mopLog.setAttribute("aria-expanded", opening ? "true" : "false");
          mopLog.textContent = opening ? "收起日志"
            : (mopLog.dataset.mopLogLabel || "查看日志");
          return;
        }
        const mopCopy = e.target.closest("[data-copy-mop-log]");
        if (mopCopy) {
          const idx = parseInt(mopCopy.dataset.copyMopLog, 10);
          const rec = (state.manualHistory || [])[idx] || {};
          try {
            await navigator.clipboard.writeText(window.View.manualLogText(rec));
            toast("已复制本次执行日志", "ok");
          } catch (err) {
            toast("复制失败：" + err.message, "err");
          }
          return;
        }
        // 删除归档/清理执行记录（audit.jsonl 的 execute 行）
        const rerunMop = e.target.closest("[data-rerun-manual-op]");
        if (rerunMop) {
          e.stopPropagation();
          const id = rerunMop.dataset.rerunManualOp;
          const rec = (state.manualHistory || []).find(function (x) { return x.id === id; });
          if (!rec) { toast("未找到该记录，请刷新历史", "err"); return; }
          const drafts = rec.drafts || (rec.draft ? [rec.draft] : []);
          // 按上次的步骤状态决定这次补哪一步：清理已完成就只补归档，不再重复删。
          const ssteps = ((rec.results || [])[0] || {}).steps || rec.steps || [];
          const stOf = function (name) {
            const s = ssteps.filter(function (x) { return x.step === name; })[0];
            if (!s) return "";
            return s.status || (s.exit_code === 0 ? "done" : "failed");
          };
          const arcSt = stOf("archive");
          const arcPending = !!arcSt && ["done", "already", "planned"].indexOf(arcSt) < 0;
          let action = rec.action;
          let rerunNote = "";
          if (arcPending && rec.action === "archive_clean" && stOf("clean") === "done") {
            action = "archive";
            rerunNote = "上次清理已完成，本次只补归档（不再重复删除产物）";
          } else if (arcSt === "conflict") {
            rerunNote = "上次归档冲突：归档池已有同名目录，需先合并或改名";
          } else if (arcPending) {
            rerunNote = "上次归档未完成，本次重新执行归档";
          }
          const payload = {
            action: action,
            draft: drafts[0] || "",
            drafts: drafts,
            intermediates_only: !!rec.intermediates_only,
            include_drafts: !!rec.include_drafts,
            extra_drafts: rec.extra_drafts || []
          };
          rerunMop.disabled = true;
          try {
            const plan = await API.plan(payload);
            const planned = plan.action || action;
            const includeDrafts = !!plan.include_drafts;
            const actName = { archive: "纯归档", archive_clean: "归档并清理", clean: "清理" }[planned] || planned;
            const conflictTip = arcSt === "conflict"
              ? "归档池已有同名目录：请先合并（把池内多出的文件移回本地剧集目录，再删掉池内目录）"
                + "或改名，再重试；现在重试仍会冲突中止。\n" : "";
            const bodyText = includeDrafts
              ? "会删除计划中的文件与剪映草稿，操作不可撤销。阻断项不会执行。"
              : planned === "archive_clean"
                ? "先清中间产物，再归档成品（封面不卡归档），最后清失败任务残留与草稿。"
                : planned === "clean"
                  ? "会删除计划中的文件，保留草稿；阻断项不会执行。"
                  : "只把剧集目录整体移入归档池，成品与草稿保持原位（已清理过的不再重复删）。";
            const conf = await window.Dialog.confirm({
              title: includeDrafts ? "确认连同剪映草稿删除" : "确认重新执行",
              subtitle: rerunNote || "按上次相同参数重新执行（将改动磁盘）",
              text: conflictTip + bodyText,
              details: [
                drafts.length > 1 ? "草稿：批量 " + drafts.length + " 部" : "草稿：" + (drafts[0] || "-"),
                "动作：" + actName,
                "连同剪映草稿删除：" + (includeDrafts ? "是" : "否")
              ],
              tone: "danger",
              confirmText: "真实执行"
            });
            if (!conf.ok) return;
            const res = await API.execute({ token: plan.token });
            await loadHistory();
            const st = res.status || (res.exit_code === 0 ? "ok" : "fail");
            toast(st === "ok" ? "重新执行成功，已生成新记录"
              : st === "partial"
                ? "执行完成但归档未成功（退出码 " + res.exit_code + "），新记录里有原因"
                : "重新执行失败（退出码 " + res.exit_code + "），可在新记录里查看失败原因",
              st === "ok" ? "ok" : "err");
          } catch (err) {
            toast(err.message, "err");
          } finally {
            rerunMop.disabled = false;
          }
          return;
        }
        const delMop = e.target.closest("[data-del-manual-op]");
        if (delMop) {
          e.stopPropagation();
          const id = delMop.dataset.delManualOp;
          const all = id === "__all__";
          const res = await window.Dialog.confirm({
            title: all ? "清空归档 / 清理记录" : "删除这条记录",
            subtitle: "只删除 audit.jsonl 里的执行记录",
            text: all
              ? "将删除全部归档 / 清理执行记录。\n已导出的成品、草稿与日志文件都不会改动。"
              : "删除后该记录不再显示。\n已导出的成品、草稿与日志文件都不会改动。",
            confirmText: all ? "清空" : "删除",
            danger: true
          });
          if (!res.ok) return;
          try {
            delMop.disabled = true;
            const out = await API.deleteManualOps(all ? [] : [id], all);
            toast(`已删除 ${out.deleted || 0} 条记录`, "ok");
            await loadHistory();
          } catch (err) {
            toast(err.message, "err");
            delMop.disabled = false;
          }
          return;
        }
        // 删除内部记录
        const delRun = e.target.closest("[data-del-run]");
        if (delRun) {
          e.stopPropagation();
          const rid = delRun.dataset.delRun;
          const res = await window.Dialog.confirm({
            title: "删除历史记录",
            subtitle: "仅删除 runs.jsonl 里的这条记录",
            text: `运行记录：${rid}\n已导出的成品、日志文件不会删除。`,
            confirmText: "删除",
            danger: true
          });
          if (!res.ok) return;
          try {
            delRun.disabled = true;
            await API.deleteRun(rid);
            toast("已删除：" + rid, "ok");
            state.detail = null;
            await loadHistory();
          } catch (err) {
            toast(err.message, "err");
            delRun.disabled = false;
          }
          return;
        }
        // 删除外部记录（控制台侧隐藏，不动 job.json / _batch_state.json）
        const delExt = e.target.closest("[data-del-ext]");
        if (delExt) {
          e.stopPropagation();
          const rid = delExt.dataset.delExt;
          const res = await window.Dialog.confirm({
            title: "删除外部任务记录",
            subtitle: "只从控制台隐藏",
            text: `记录：${rid}\nwatcher 的 job.json / 手工串流的 _batch_state.json 不会改动。`,
            confirmText: "删除",
            danger: true
          });
          if (!res.ok) return;
          try {
            delExt.disabled = true;
            await API.deleteExternal(rid);
            toast("已删除：" + rid, "ok");
            await loadHistory();
          } catch (err) {
            toast(err.message, "err");
            delExt.disabled = false;
          }
          return;
        }
        // 历史行内「重新执行」：失败/停止的子任务或单任务，按本条相同配置重跑
        const rerunRowBtn = e.target.closest("[data-rerun-run]");
        if (rerunRowBtn) {
          e.stopPropagation();
          const rid = rerunRowBtn.dataset.rerunRun;
          const scope = rerunRowBtn.dataset.rerunScope || "all";
          const jobId = rerunRowBtn.dataset.rerunJob || "";
          const conf = await window.Dialog.confirm({
            title: "确认重新执行",
            subtitle: jobId ? "只重跑这条失败/停止的子任务，用它上次相同的配置参数"
                            : "按本次任务的历史物化参数重新提交",
            details: [
              "运行记录：" + rid,
              jobId ? ("子任务：" + jobId) : ("范围：" + scope),
              "提示：若上次失败是草稿损坏或剪映卡死，可先点「清理」再重跑；常规重跑无需清理。",
            ],
            confirmText: "重新执行",
          });
          if (!conf.ok) return;
          setBusy(rerunRowBtn, true);
          try {
            const res = await API.rerun(rid, scope, jobId);
            afterRerunOk(res, jobId ? "该子任务已重新提交" : "已按上次参数重跑");
          } catch (err) {
            await reportRerunError(err);
          } finally {
            setBusy(rerunRowBtn, false);
          }
          return;
        }
        const rerunBtn = e.target.closest("[data-rerun-detail]");
        if (rerunBtn) {
          e.stopPropagation();
          const rid = rerunBtn.dataset.run;
          const scope = rerunBtn.dataset.rerunScope || "all";
          const conf = await window.Dialog.confirm({
            title: scope === "failed" ? "仅重跑失败 / 停止剧" : "确认重跑",
            subtitle: scope === "failed" ? "只保留原批次的失败或停止剧，成功剧不会重跑" : "按历史物化参数创建全新任务",
            details: ["运行记录：" + rid, "范围：" + scope],
            confirmText: scope === "failed" ? "重跑失败剧" : "重跑"
          });
          if (!conf.ok) return;
          setBusy(rerunBtn, true);
          try {
            const res = await API.rerun(rid, scope);
            afterRerunOk(res, scope === "failed" ? "失败剧已重新提交" : "已按上次参数重跑");
          } catch (err) {
            await reportRerunError(err);
          } finally {
            setBusy(rerunBtn, false);
          }
          return;
        }
        const btn = e.target.closest("[data-export-only]");
        if (!btn) return;
        e.stopPropagation();
        const draft = btn.dataset.draft;
        const profile = btn.dataset.profile || "";
        const rid = btn.dataset.exportOnly;
        const res = await window.Dialog.confirm({
          title: "确认仅导出",
          subtitle: profile ? "按预设重建克隆后导出" : "草稿已就绪，直接串行导出（不重建草稿）",
          text: `草稿：${draft}\n`
            + (profile ? `预设：${profile}（先克隆再导出）\n` : "")
            + `导出根：默认 export_dir\n超时：停滞检测（有进展就不杀）/份`,
          confirmText: "开始仅导出"
        });
        if (!res.ok) return;
        try {
          btn.disabled = true; btn.textContent = "提交中…";
          const payload = profile
            ? { items: [{ draft: draft, profile: profile }] }
            : { draft_name: draft };
          const out = await API.runExportOnly(payload);
          toast("仅导出任务已提交：" + (out.run ? out.run.id : ""), "ok");
          location.hash = "#/run";
          state.run = out.run || state.run;
          refreshLock();
        } catch (err) {
          toast(err.message, "err");
          btn.disabled = false; btn.textContent = "仅导出";
        }
      });
    }
    if (page && !page.dataset.childLogBound) {
      page.dataset.childLogBound = "1";
      page.addEventListener("toggle", async (e) => {
        const fold = e.target.closest && e.target.closest("[data-batch-child]");
        if (!fold || e.target !== fold || !fold.open || fold.dataset.loaded === "1") return;
        fold.dataset.loaded = "1";
        const output = fold.querySelector("[data-child-log]");
        if (output) output.textContent = "加载中…";
        try {
          const detail = await API.runDetail(fold.dataset.parentRun, fold.dataset.batchChild);
          if (output && document.contains(output)) output.textContent = detail.child_log_tail || "（无子任务日志）";
        } catch (err) {
          if (output && document.contains(output)) output.textContent = "日志读取失败：" + err.message;
        }
      }, true);
    }
    // 每页条数：内部 / 外部各一个下拉，共用同一份偏好
    if (page && !page.dataset.pageSizeBound) {
      page.dataset.pageSizeBound = "1";
      page.addEventListener("change", (e) => {
        const sel = e.target.closest("[data-page-size]");
        if (!sel) return;
        state.pageSize = parseInt(sel.value, 10) || 20;
        if (sel.dataset.pageSize === "epage") state.externalPage = 1;
        else state.historyPage = 1;
        renderHistoryPage();
      });
    }
    $$("#page-history tr[data-run]").forEach((tr) => {
      tr.addEventListener("click", async (e) => {
        // 行内操作（删除/分页/仅导出）不触发行详情
        if (e.target.closest(".row-menu-wrap,.batch-history-fold,[data-clean-run],[data-clean-drafts],[data-del-run],[data-del-ext],[data-hpage],[data-epage],[data-export-only]")) return;
        try {
          state.detail = await API.runDetail(tr.dataset.run);
          const box = $("#history-detail");
          if (box) {
            box.innerHTML = View.historyDetail(state.detail);
            // 从批次子任务行进入时，直接展开对应的子任务详情
            const childId = tr.dataset.child;
            if (childId) {
              const fold = box.querySelector(`[data-batch-child="${childId}"]`);
              if (fold) fold.open = true;
            }
            box.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
    const reload = $("#btn-reload-history");
    if (reload) reload.addEventListener("click", loadHistory);
    const retry = $("#btn-retry-history");
    if (retry) retry.addEventListener("click", loadHistory);
    const purge = $("#btn-purge-history");
    if (purge) purge.addEventListener("click", async () => {
      const conf = await window.Dialog.confirm({
        title: "清理过期数据",
        subtitle: "删除 30 天前的日志 / 截图 / 工作目录，以及 90 天前的任务记录",
        details: ["运行中或排队中的任务不会被清理", "此操作不可恢复"],
        confirmText: "开始清理"
      });
      if (!conf.ok) return;
      try {
        purge.disabled = true;
        purge.textContent = "清理中…";
        const res = await API.purgeRuns();
        const p = res.purged || {};
        const freed = p.freed_bytes ? (p.freed_bytes / 1024 / 1024).toFixed(1) + " MB" : "0 MB";
        toast(`清理完成：删 ${p.records_removed || 0} 条记录 · ${p.logs_removed || 0} 个日志 · ${p.evidence_removed || 0} 张截图 · ${p.workdirs_removed || 0} 个工作目录 · 释放约 ${freed}`, "ok");
        loadHistory();
      } catch (err) {
        toast(err.message, "err");
      } finally {
        purge.disabled = false;
        purge.textContent = "清理过期数据";
      }
    });
    // 筛选：搜索 + 状态；重渲染后把焦点还给输入框
    const q = $("#f-history-q");
    if (q) {
      q.addEventListener("input", () => {
        state.historyQuery = q.value;
        state.historyPage = 1;
        const pos = q.selectionStart;
        renderHistoryPage();
        const q2 = $("#f-history-q");
        if (q2) { q2.focus(); q2.setSelectionRange(pos, pos); }
      });
    }
    const st = $("#f-history-status");
    if (st) st.addEventListener("change", () => {
      state.historyStatus = st.value;
      state.historyPage = 1;
      renderHistoryPage();
    });
  }

  // ── 实时状态（SSE） ─────────────────────────────────────────────
  function bindEvents() {
    // 失败/停止后的「重新执行」：状态卡每秒整块重渲染，只能走事件委托
    document.addEventListener("click", async (e) => {
      const btn = e.target.closest("#btn-rerun-current,[data-rerun-current]");
      if (!btn) return;
      const rid = btn.dataset.run;
      const scope = btn.dataset.rerunScope || "all";
      const conf = await window.Dialog.confirm({
        title: scope === "failed" ? "仅重跑失败 / 停止剧" : "确认重新执行",
        subtitle: scope === "failed" ? "保持原相对顺序，成功剧不会重跑" : "按本次任务的历史物化参数重新提交",
        details: ["运行记录：" + rid, "范围：" + scope],
        confirmText: scope === "failed" ? "重跑失败剧" : "重新执行"
      });
      if (!conf.ok) return;
      try {
        const res = await API.rerun(rid, scope);
        afterRerunOk(res, "已重新提交");
      } catch (err) {
        await reportRerunError(err);
      }
    });
    // 终态后从左侧勾选里剔除本轮成功的剧；失败/停止/未跑的保留，便于重跑。
    // 映射靠 series_dir（提交时与 form.jobs 同源）；单剧任务 run.jobs 为空，退回顶层 run.series_dir。
    function pruneSucceededJobs(run) {
      const jobs = state.form.jobs;
      if (!run || !jobs || !jobs.length) return;
      const okDirs = new Set();
      const children = run.jobs || [];
      if (children.length) {
        children.forEach((c) => {
          if (c && c.status === "succeeded" && c.series_dir) okDirs.add(c.series_dir);
        });
      } else if (run.status === "succeeded" && run.series_dir) {
        okDirs.add(run.series_dir);
      }
      if (!okDirs.size) return;
      const before = jobs.length;
      state.form.jobs = jobs.filter((j) => !okDirs.has(j.series_dir));
      if (state.form.jobs.length !== before) {
        saveForm();
        clearPreview();
        renderEditor();
      }
    }
    const es = API.events();
    es.onopen = () => setService(true);
    es.onerror = () => setService(false);
    es.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (data.type !== "state") return;
        const prev = state.run ? state.run.status : null;
        state.run = data.run;
        state.queue = data.queue || 0;
        state.pending = data.pending || [];
        if (data.current_dismissed) state.currentDismissed = data.current_dismissed;
        else state.currentDismissed = null;
        updateStatus();
        if (state.run && state.run.status !== prev
            && (state.run.status === "succeeded" || state.run.status === "failed"
                || state.run.status === "stopped")) {
          refreshLock();
          collapseTerminalBatch();
          // 只清掉本轮成功的剧，失败/停止/未跑的保留勾选便于重跑
          pruneSucceededJobs(state.run);
        }
      } catch (err) { /* 忽略坏帧 */ }
    };
  }

  // ── 启动 ───────────────────────────────────────────────────────
  async function boot() {
    initTheme();
    bindNav();
    bindUiAdmission();
    bindRunPage();
    bindArchivePage();
    // 环境页点了「完整检查」后，把任务页引导条也同步更新（用最新完整检查 summary 替换 boot 时的快速盘点）
    document.addEventListener("env:fullcheck", (e) => {
      const s = e.detail && e.detail.summary;
      if (!s) return;
      state.guide = state.guide || {};
      state.guide.fail = s.fail || 0;
      state.guide.warn = s.warn || 0;
      renderGuide();
    });
    try {
      const [cfg, series] = await Promise.all([API.config(), API.series()]);
      state.config = cfg;
      state.stages = cfg.stages || [];
      state.uiStages = cfg.ui_stages || [];
      state.series = series.series || [];
      state.guide = {
        fail: 0, warn: 0,
        noPresets: !(cfg.presets && (cfg.presets.profiles || []).length)
      };
      const cur = await API.current();
      state.run = cur.run;
      state.queue = cur.queue || 0;
      state.pending = cur.pending || [];
      state.currentDismissed = cur.current_dismissed || null;
    } catch (err) {
      toast("初始化失败：" + err.message, "err");
    }
    restoreForm();   // 刷新 / 重开页面后恢复上次选剧与参数，避免「完成后无法直接再跑」
    renderRun();
    // 首屏快速盘点：有失败/警告时在任务页给一条引导，而不是让用户自己找
    // 计数口径取服务端 guide（已剔除 watcher 警告；uiReady=UI 初始化已完成）
    API.envInventory().then((inv) => {
      const s = inv.summary || {};
      const g = inv.guide || null;
      state.guide = {
        fail: g ? (g.fail || 0) : (s.fail || 0),
        warn: g ? (g.warn || 0) : (s.warn || 0),
        uiReady: !!(g && g.ui_ready),
        watcherWarn: g ? (g.watcher_warn || 0) : 0,
        noPresets: !!(state.guide && state.guide.noPresets)
      };
      renderGuide();
    }).catch(() => {});
    bindEvents();
    // 点击外部关闭所有行内下拉菜单（仅导出 / 清理）
    document.addEventListener("click", (e) => {
      if (e.target.closest(".row-menu-wrap")) return;
      document.querySelectorAll(".row-menu-wrap[open]").forEach((w) => { w.open = false; });
    });
    refreshLock();
    refreshExternal();
    setInterval(refreshLock, 12000);
    setInterval(refreshExternal, 12000);
    setInterval(updateStatusbar, 1000);
    // SSE 可能被浏览器后台节流，兜底轮询捕获「终态超时收起」事件
    setInterval(async () => {
      try {
        const c = await API.current();
        if (c && c.current_dismissed) {
          state.currentDismissed = c.current_dismissed;
          state.run = null;
          updateStatus();
        } else if (c && c.run) {
          state.currentDismissed = null;
        } else if (state.currentDismissed) {
          // 后端回到干净空闲态（如重启后 _current 清零），清掉残留的收起提示
          state.currentDismissed = null;
          updateStatus();
        }
      } catch (e) { /* 忽略轮询错误 */ }
    }, 60000);
    showPage((location.hash || "#/run").replace("#/", "") || "run");
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
