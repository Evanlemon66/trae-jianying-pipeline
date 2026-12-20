/* view.js —— 只负责把数据渲染成 HTML；不发请求、不持有业务状态 */
(function () {
  "use strict";

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  /* 内联 SVG：图标与空态插画，不引 CDN / 图标字体 */
  const ICON = {
    play: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.6v12.8a1 1 0 0 0 1.53.85l9.8-6.4a1 1 0 0 0 0-1.7l-9.8-6.4A1 1 0 0 0 8 5.6z"/></svg>',
    stop: '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>',
    terminal: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4.5" width="18" height="15" rx="3"/><path d="M7.5 10l2.5 2.5-2.5 2.5M13 15h3.5"/></svg>',
    refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11.5A8 8 0 1 0 17.7 17"/><path d="M20 5v6h-6"/></svg>',
    check: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6.5L9.2 17.3 4 12.1"/></svg>',
    alert: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3.5l8.5 15.5h-17L12 3.5z"/><path d="M12 9.5v4M12 16.5h.01"/></svg>',
    x: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg>',
    shield: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l7 3v5.6c0 4.4-2.9 7.9-7 9.4-4.1-1.5-7-5-7-9.4V6l7-3z"/><path d="M9 12l2 2 4-4"/></svg>',
    archive: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 8h16v11.5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V8z"/><path d="M3 4h18v4H3z"/><path d="M10 12h4"/></svg>',
    clock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>'
  };

  const ART = {
    inbox: '<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 34l6-18h28l6 18v14a4 4 0 0 1-4 4H16a4 4 0 0 1-4-4V34z"/><path d="M12 34h12l3 6h10l3-6h12"/><path d="M26 24h12"/></svg>',
    shield: '<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M32 8l18 7v14c0 11-7.4 20-18 24-10.6-4-18-13-18-24V15l18-7z"/><path d="M24 32l6 6 10-12"/></svg>',
    archive: '<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 21h42v29H11z"/><path d="M9 12h46v9H9z"/><path d="M27 31h10"/></svg>',
    clock: '<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="32" cy="32" r="20"/><path d="M32 20v13l9 6"/></svg>'
  };

  const STATUS_TEXT = {
    queued: "等待执行", running: "运行中", succeeded: "成功",
    failed: "失败", stopped: "已停止", pending: "待执行"
  };
  const MODE_TEXT = { batch: "标准串流", ui: "UI 自动剪辑", export_only: "仅导出" };
  const ERROR_CLASS_TEXT = {
    subprocess_exit_nonzero: "子进程退出码非 0",
    runner_internal: "执行器内部异常",
    spawn_failed: "启动子进程失败",
    import_failed: "模块导入失败",
    export_failed: "导出失败",
    console_restart: "Console 重启中断"
  };

  // 失败原因：优先用捕获到的错误行（error_line），退回日志末尾一行（last_line）
  function failureReason(r) {
    if (!r) return "";
    return String(r.error_line || r.last_line || "").trim()
      .replace(/^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\s*/, "");
  }

  function errorClassText(r) {
    const c = r && r.error_class;
    return c ? (ERROR_CLASS_TEXT[c] || c) : "";
  }

  function errScore(line) {
    const s = String(line || "");
    if (!s) return 0;
    // [vc-asr]/[vc-tr] 的「<引擎> 失败:」是可恢复降级噪音（剪映云 403 后
    // 由 bijian / 本地 ASR 接住）；终态「✗ ASR 全链失败」不含此前缀，
    // 这里降权避免盖住真正的根因（logFailureReason 已有 s>0 守卫）。
    if (/\[(?:vc-asr|vc-tr)\]/.test(s)) return 0;
    if (s.indexOf("未通过") >= 0 || s.indexOf("⛔") >= 0) return 3;
    if (/traceback/i.test(s) || s.indexOf("[错误]") >= 0
        || s.indexOf("✗") >= 0 || s.indexOf("失败:") >= 0) return 2;
    if (s.indexOf("❌") >= 0) return 1;
    return 0;
  }

  // 从日志尾部再挑一条更具体的错误（如「导出后校验未通过…」），比汇总行更能说明根因
  function logFailureReason(d) {
    const lines = String((d && d.log_tail) || "").split(/\r?\n/);
    let best = "", score = 0;
    lines.forEach(function (raw) {
      const s = errScore(raw);
      if (s > 0 && s >= score) { score = s; best = raw.trim(); }
    });
    return best.replace(/^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\s*/, "");
  }

  function bestFailureReason(r, d) {
    const a = failureReason(r);
    const b = logFailureReason(d);
    if (!a) return b;
    if (!b) return a;
    return errScore(b) >= errScore(a) ? b : a;
  }

  // 渲染日志尾部：逐行转义，把「保留/阻断/缺件」关键行上色。
  // 批量执行里原先只说「详情见下」却不渲染内容，这里补上可展开明细。
  function renderLogTail(text) {
    const raw = String(text || "");
    if (!raw) return '<p class="hint my-6">（无日志）</p>';
    const keepRe = /\[保留\]|已保留|保留防误删|不动成品与草稿/;
    const warnRe = /归档未通过|成品不完整|导出未完成|封面缺失|封面无法读取|尺寸过小|比例异常|缺失（期望|\[错误\]|\[跳过\]|失败:|⛔|未通过|traceback/i;
    const lines = raw.split(/\r?\n/).map(function (ln) {
      const e = esc(ln);
      if (keepRe.test(ln)) return `<span class="log-line log-keep">${e}</span>`;
      if (warnRe.test(ln)) return `<span class="log-line log-warn">${e}</span>`;
      return e;
    });
    return `<pre class="light log-tail">${lines.join("\n")}</pre>`;
  }

  function runTypeTag(r) {
    if (r.mode === "export_only") return `<span class="chip chip-brand">仅导出</span>`;
    if (r.schema_version === 2) return `<span class="chip chip-brand">多剧批次 · ${(r.jobs || []).length} 剧</span>`;
    const p = r.params || {};
    const hasArt = !!r.artifact;
    if (!p.export && !hasArt) return `<span class="chip chip-warn">仅剪辑</span>`;
    return `<span class="chip chip-ok">剪辑+导出</span>`;
  }

  function presetCell(r) {
    const p = r.params || {};
    if (r.schema_version === 2) {
      const count = (p.jobs || []).reduce((n, j) => n + ((j.versions || []).length), 0);
      return `<span class="chip chip-quiet">${(r.jobs || []).length} 剧 · ${count} 版</span>`;
    }
    let profiles = [];
    if (r.mode === "export_only" && Array.isArray(p.items) && p.items.length) {
      p.items.forEach(function (it) {
        const name = it.profile || "默认";
        if (profiles.indexOf(name) < 0) profiles.push(name);
      });
    } else {
      profiles = (p.profiles || (p.profile ? [p.profile] : [])).slice();
    }
    if (!profiles.length) return `<span class="hint">跟随默认配置</span>`;
    return esc(profiles.map(function (x) { return x === "default" ? "默认" : x; }).join("、"));
  }

  function exportTargets(r) {
    // 可「仅导出」的草稿：按账号状态判断——没成功（失败/停止/只克隆完）就给一次补导出的机会，
    // 不能因为同一次运行里 A 号成功，就把 B 号的按钮一起隐藏。
    // 返回 {draft, profile}：多预设任务按账号列出对应预设；profile 非空表示
    // 「基础草稿 → 按预设克隆 → 导出」，profile 为空表示直接导出该草稿。
    if (r.mode === "export_only") return [];
    if (r.schema_version === 2) {
      return (r.jobs || []).reduce((all, child) => all.concat(exportTargets(child)), []);
    }
    const accts = r.accounts || [];
    const base = r.draft_name || (accts[0] && accts[0].draft) || "";
    if (accts.length > 1 && base) {
      return accts.map(function (a, i) {
        if (a.status === "exporting" || a.status === "ok") return null;
        // 第 0 个账号就是基础草稿本身，不能再换预设；其余账号按预设重建克隆
        return { draft: base, profile: i === 0 ? "" : (a.profile || "") };
      }).filter(function (t) { return t && t.draft; });
    }
    if (!r.draft_name || r.status === "succeeded") return [];
    return [{ draft: r.draft_name, profile: "" }];
  }
  const ACCT_TEXT = {
    pending: "待处理", building: "建稿中", cloning: "克隆中", cloned: "草稿就绪",
    exporting: "导出中", ok: "成功", failed: "失败", stopped: "已停止", cleaned: "已清理"
  };
  const OUTCOME_TEXT = {
    all_ok: "全部成功", partial: "部分成功", all_failed: "全失败", stopped: "已停止"
  };
  const OUTCOME_TONE = { all_ok: "ok", partial: "warn", all_failed: "fail", stopped: "warn" };

  function fmtSec(s) {
    if (s == null) return "";
    const n = Math.round(Number(s) || 0);
    if (n < 60) return n + "s";
    return Math.floor(n / 60) + "m " + (n % 60) + "s";
  }

  function opt(value, label, selected) {
    return `<option value="${esc(value)}"${String(value) === String(selected) ? " selected" : ""}>${esc(label)}</option>`;
  }

  // 统一搜索框：剧集与草稿列表共用同一套外观
  function searchField(id, placeholder, value) {
    return `<span class="search-field">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/></svg>
      <input id="${esc(id)}" type="search" value="${esc(value || "")}" placeholder="${esc(placeholder)}">
    </span>`;
  }

  function badge(st) {
    return `<span class="badge ${esc(st)}"><i></i>${esc(STATUS_TEXT[st] || st)}</span>`;
  }

  function empty(art, title, desc, cta) {
    return `<div class="empty"><span class="empty-art">${ART[art] || ART.inbox}</span>
      <b>${esc(title)}</b><span>${esc(desc)}</span>
      ${cta ? `<button type="button" class="btn btn-secondary btn-sm" data-goto-page="${esc(cta.page)}">${esc(cta.label)}</button>` : ""}</div>`;
  }

  // 首次使用引导：环境未就绪时在任务页顶部给一条可跳转的提示。
  // 2026-12-18：① UI 初始化已完成（guide.uiReady）时纯警告不再打扰；
  //             ② watcher 相关警告由服务端从计数里剔除（guide.watcher_warn 只展示）。
  //             有 fail 或缺预设时仍然提示（真实阻断必须让用户看到）。
  function guideBanner(guide) {
    if (!guide) return "";
    if (guide.uiReady && !guide.fail && !guide.noPresets) return "";
    const bits = [];
    if (guide.noPresets) bits.push("presets.json 里还没有预设组（presets_a / presets_b）");
    if (guide.fail) bits.push(guide.fail + " 项环境检查未通过");
    else if (guide.warn) bits.push(guide.warn + " 项环境检查有警告");
    if (!bits.length) return "";
    const tone = (guide.fail || guide.noPresets) ? "fail" : "warn";
    return `<div class="notice ${tone} guide-banner">
      <span>环境提示：${esc(bits.join("；"))}，可能影响任务执行。</span>
      <button type="button" class="btn btn-secondary btn-sm notice-action" data-goto-page="env">去环境初始化</button>
    </div>`;
  }

  function skeleton(lines) {
    const widths = [92, 76, 84, 62, 88, 70];
    let out = "";
    for (let i = 0; i < (lines || 5); i++) {
      out += `<div class="sk-line" style="width:${widths[i % widths.length]}%"></div>`;
    }
    return `<section class="card"><div class="card-body"><div class="sk">${out}</div></div></section>`;
  }

  // ── 封面上传 ───────────────────────────────────────────────────
  function coverBox(cov) {
    if (!cov) {
      return `<div class="up-empty">
        <svg viewBox="0 0 48 48" width="34" height="34" fill="none" aria-hidden="true">
          <rect x="5" y="9" width="38" height="30" rx="5" stroke="currentColor" stroke-width="2.2"/>
          <circle cx="17" cy="20" r="3.4" stroke="currentColor" stroke-width="2.2"/>
          <path d="M7.5 34l9.5-9 7 6.5 6-5 10 9" stroke="currentColor" stroke-width="2.2"
                stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
        <div class="up-title"><b>点击选择</b> 或把图片拖到这里</div>
        <p class="hint">PNG / JPG / WEBP · 单张 ≤20MB · 建议 9:16 竖版、短边 ≥720px</p>
      </div>`;
    }
    const kb = Math.max(1, Math.round((cov.size || 0) / 1024));
    const warn = (cov.warnings || []).length
      ? `<div class="up-warn">${esc(cov.warnings.join("；"))}</div>`
      : `<div class="up-ok">尺寸符合 9:16 · 短边 ≥720px</div>`;
    return `<div class="up-preview">
      <img class="cover-thumb" src="${esc(cov.url || "")}" alt="封面预览">
      <div class="up-meta">
        <div class="up-name">${esc(cov.name || "")}</div>
        <div class="up-dim">${cov.width} × ${cov.height} · ${kb} KB</div>
        ${warn}
        <div class="up-actions">
          <button type="button" class="btn btn-secondary btn-sm" data-cover-clear>清除本版封面</button>
        </div>
      </div>
    </div>`;
  }

  // ── 预设组多选（勾选顺序 = 账号顺序）───────────────────────────
  function profilePicks(state) {
    const cfg = state.config || {};
    const presets = (cfg.presets && cfg.presets.profiles) || [];
    const picked = state.form.profiles || [];
    const ui = state.form.mode === "ui";
    if (!presets.length) {
      return `<div class="pick-list" data-ui="${ui ? "1" : "0"}">
        <p class="hint m-0">presets.json 未配置预设组（presets_a / presets_b）。</p>
      </div>`;
    }
    const rows = presets.map(function (p) {
      const idx = picked.indexOf(p);
      const on = idx >= 0;
      return `<label class="pick${on ? " on" : ""}">
        <input type="checkbox" data-preset="${esc(p)}"${on ? " checked" : ""}>
        <span class="pick-name">${esc(p)}</span>
        <span class="pick-order">${on ? idx + 1 : ""}</span>
      </label>`;
    }).join("");
    return `<div class="pick-list" data-ui="${ui ? "1" : "0"}">${rows}</div>`;
  }

  function profileHint(state) {
    const list = state.form.profiles || [];
    if (state.form.mode === "ui") {
      if (list.length > 1) {
        return `已选 ${list.length} 组：剪辑只跑一次（第 1 组），其余组复制草稿只换预设层再串行导出 ${list.length} 份成品。`;
      }
      return "UI 自动剪辑链路：剪辑只跑一次；多账号请额外勾选其余预设组（复制草稿换预设，不重跑 ASR/翻译/人声分离）。";
    }
    if (list.length > 1) {
      return `已选 ${list.length} 组（顺序即账号顺序）：第一组正常建稿，其余复制草稿只换预设层，串行导出 ${list.length} 份成品。`;
    }
    if (list.length === 1) return "单预设：只生成 1 份草稿与成品，与改动前完全一致。";
    return "未选择 = 跟随 presets.json 的 default_preset_profile。";
  }

  // ── v2 多剧批次：默认模板 + 有序物化剧卡 ────────────────────────
  function selectionText(sel) {
    sel = sel || {};
    if (sel.mode === "range") return `第 ${sel.from || "?"}–${sel.to || "?"} 集`;
    if (sel.mode === "first") return `前 ${sel.n || "?"} 集`;
    return "全集";
  }

  function fieldError(state, jobIndex, path) {
    const err = state.form.error;
    if (!err || err.job_index == null || Number(err.job_index) !== jobIndex || !err.field) return false;
    return path === err.field || path.startsWith(err.field + ".") || err.field.startsWith(path + ".");
  }

  function inputAttrs(jobIndex, path, state) {
    return `data-job-index="${jobIndex}" data-path="${esc(path)}"${fieldError(state, jobIndex, path) ? ' class="field-invalid" aria-invalid="true"' : ""}`;
  }

  // 预设组多选：勾选顺序 = 版本顺序，勾选状态由 versions 派生
  function presetPickList(job, jobIndex, state) {
    const cfg = (state.config && state.config.presets) || {};
    const presets = cfg.profiles || [];
    if (presets.length < 2) return "";
    const def = cfg.default || "";
    const rows = presets.map(function (p) {
      // 空选（presets_empty）时全部不勾；否则按版本里的 profile 映射勾选状态
      const vi = job.versions.findIndex(function (v) { return (v.profile || def) === p; });
      const on = !job.presets_empty && vi >= 0;
      return `<label class="pick preset-pick${on ? " on" : ""}" title="${esc(p)}">
        <input type="checkbox" data-preset-toggle="${esc(p)}" data-job-index="${jobIndex}"${on ? " checked" : ""}>
        <span class="pick-name">${esc(p)}${p === def ? "<small>默认组</small>" : ""}</span>
        <span class="pick-order">${on ? vi + 1 : ""}</span>
        ${on && job.versions[vi].cover_image ? '<span class="chip chip-quiet">有封面</span>' : ""}
      </label>`;
    }).join("");
    return `<div class="preset-picker"><div class="field-head"><label>预设组多选</label>
        <span class="hint">勾选顺序 = 版本顺序</span></div>
      <div class="pick-list preset-picks">${rows}</div>
      <p class="hint">${job.presets_empty
        ? `当前未勾选预设：将使用默认预设组（${esc(def || "presets.json")}）构建 1 个版本。`
        : "勾选几个就建几个版本；全部取消则回落到默认预设组。只留一个预设时，就用它作为首版。"}</p></div>`;
  }

  function versionEditor(job, jobIndex, vi, state) {
    const v = job.versions[vi];
    const presets = (state.config && state.config.presets && state.config.presets.profiles) || [];
    let profileOpts = opt("", vi === 0 ? "默认首组（presets.json）" : "请选择克隆预设", v.profile);
    if (v.profile && presets.indexOf(v.profile) < 0) profileOpts += opt(v.profile, v.profile + "（当前值）", v.profile);
    profileOpts += presets.map((p) => opt(p, p, v.profile)).join("");
    const path = `versions[${vi}].cover_image`;
    return `<div class="version-card">
      <div class="version-head">
        <span class="acct-no">${vi + 1}</span>
        <b>${vi === 0 ? "首组 / 原草稿" : "克隆预设版"}</b>
        ${vi > 0 ? `<button type="button" class="btn btn-danger-ghost btn-sm" data-job-index="${jobIndex}" data-remove-version="${vi}">删除版本</button>` : ""}
      </div>
      <div class="inline-2">
        <div class="field"><label>预设组</label>
          <select ${inputAttrs(jobIndex, `versions[${vi}].profile`, state)}>${profileOpts}</select>
        </div>
        ${vi === 0 ? `<div class="field"><label>首版封面来源</label>
          <p class="hint">上传优先；未上传依次取 04_covers/cover_04_vertical、剧目录 封面.png，都没有才首集抽帧。</p></div>`
        : `<div class="field"><label>该组封面缺失时</label>
          <select ${inputAttrs(jobIndex, `versions[${vi}].cover_fallback`, state)}>
            ${opt("abort", "抽帧兜底；抽不到则失败", v.cover_fallback)}
            ${opt("source", "复用源草稿封面（A 版）", v.cover_fallback)}
          </select>
          <span class="hint">仅在该组未上传、且没有自己组的竖版封面时生效。</span></div>`}
      </div>
      <div class="field"><label>本版封面 <span class="unit">独立上传 / 预览 / 清除</span></label>
        <div class="uploader${fieldError(state, jobIndex, path) ? " field-invalid" : ""}" data-cover-drop
             data-cover-path="${esc(path)}" data-job-index="${jobIndex}" data-version-index="${vi}"
             tabindex="0" role="button" aria-label="上传第 ${vi + 1} 版封面">
          ${coverBox(v.coverInfo)}
          <input type="file" data-cover-file accept=".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp" hidden>
        </div>
        ${v.cover_image ? `<p class="hint mono">${esc(v.cover_image)}</p>`
          : (vi === 0
            ? '<p class="hint">未上传：先找剧集目录 cover_job/04_covers/cover_04_vertical.*，再找剧目录根的 封面.png，都没有才首集抽帧。</p>'
            : '<p class="hint">未上传：先找 04_covers/&lt;组&gt;_group 里该组自己的竖版封面，找不到才用上面的兜底策略。</p>')}
      </div>
    </div>`;
  }

  function jobEditor(job, index, state, isDefaults, multi) {
    const jobIndex = isDefaults ? -1 : index;
    const mode = state.form.mode;
    const sel = job.selection || {};
    const exp = job.export || {};
    const title = isDefaults ? "批量默认值"
      : (multi ? `${String(index + 1).padStart(2, "0")} · ${baseName(job.series_dir)}` : baseName(job.series_dir));
    const invalid = state.form.error && state.form.error.job_index != null
      && Number(state.form.error.job_index) === jobIndex;
    // 未开启自动导出时收起导出参数；若后端恰好报导出字段错误，仍需展开以便定位
    const exportErr = !!(state.form.error && Number(state.form.error.job_index) === jobIndex
      && String(state.form.error.field || "").indexOf("export.") === 0);
    const showExport = !!exp.enabled || exportErr;
    const open = isDefaults ? state.form.defaultsOpen : job.open;
    return `<details class="card acc batch-job${invalid ? " contract-invalid" : ""}"
        ${isDefaults ? 'id="batch-defaults"' : `data-job-card="${index}"`}${open ? " open" : ""}>
      <summary><h2>${esc(title)}</h2>
        ${isDefaults ? '<span class="acc-hint">只影响新卡；已有卡须显式应用</span>'
          : `<span class="chip chip-warn" data-customized="${index}" hidden>已自定义</span><span class="acc-hint">${esc(selectionText(sel))} · ${job.versions.length} 版</span>`}
      </summary>
      <div class="card-body">
        ${isDefaults ? `<div class="notice info">修改这里不会覆盖已有剧卡。新增剧卡时深拷贝当前模板；也可用下方按钮显式覆盖。</div>
          <div class="actions"><button type="button" class="btn btn-secondary btn-sm" id="btn-apply-all-defaults"${state.form.jobs.length ? "" : " disabled"}>应用到全部剧</button></div>`
        : `<div class="job-source"><span class="mono">${esc(job.series_dir)}</span>
            <div class="actions">
              ${multi ? `<button type="button" class="btn btn-secondary btn-sm" data-apply-defaults="${index}">应用批量默认值到此剧</button>` : ""}
              <button type="button" class="btn btn-danger-ghost btn-sm" data-remove-job="${index}">移出批次</button>
            </div></div>`}
        <div class="form-section"><h3 class="sec-title">选集与草稿</h3>
          <div class="field"><label>选集范围</label><div class="seg">
            ${[["range", "集数区间"], ["first", "前 N 集"], ["all", "全集"]].map(function (p) {
              return `<label><input type="radio" name="sel-${jobIndex}" value="${p[0]}" ${inputAttrs(jobIndex, "selection.mode", state)}${sel.mode === p[0] ? " checked" : ""}>${p[1]}</label>`;
            }).join("")}
          </div></div>
          ${sel.mode === "range" ? `<div class="row">
            <input type="number" min="1" ${inputAttrs(jobIndex, "selection.from", state)} value="${esc(sel.from)}" aria-label="起始集"><span class="sep">—</span>
            <input type="number" min="1" ${inputAttrs(jobIndex, "selection.to", state)} value="${esc(sel.to)}" aria-label="结束集"><span class="hint">集</span></div>` : ""}
          ${sel.mode === "first" ? `<div class="row"><input type="number" min="1" ${inputAttrs(jobIndex, "selection.n", state)} value="${esc(sel.n)}" aria-label="前 N 集"><span class="hint">集</span></div>` : ""}
          <div class="inline-2">
            <div class="field"><label>裁剪开头（秒）</label>
              <input type="number" min="0" max="3600" step="0.1" ${inputAttrs(jobIndex, "cut", state)} value="${esc(job.cut)}">
              <span class="chip" data-cut-note="${jobIndex}">0 = 不裁剪</span></div>
            <div class="field"><label>草稿名前缀</label>
              <input type="text" ${inputAttrs(jobIndex, "draft_prefix", state)} value="${esc(job.draft_prefix)}" placeholder="留空 = 当前剧目录名"></div>
          </div>
        </div>
        <div class="form-section"><h3 class="sec-title">有序版本与逐版封面</h3>
          ${presetPickList(job, jobIndex, state)}
          <div class="version-list">${job.versions.map((v, vi) => versionEditor(job, jobIndex, vi, state)).join("")}</div>
          <button type="button" class="btn btn-secondary btn-sm" data-add-version="${jobIndex}">添加空版本</button>
          <p class="hint">版本顺序即建稿 / 导出顺序。首版：上传 → 04_covers/cover_04_vertical → 剧目录 封面.png → 抽帧；克隆版：上传 → 自己组的 04_covers/&lt;组&gt;_group 竖版封面 → 兜底策略。</p>
        </div>
        <div class="form-section"><h3 class="sec-title">导出</h3>
          <label class="switch-row"><input type="checkbox" ${inputAttrs(jobIndex, "export.enabled", state)}${exp.enabled ? " checked" : ""}><span>本剧完成后自动导出成品（标准串流 / UI 自动剪辑都可关闭）</span></label>
          ${showExport ? `<div class="export-params">
            <div class="inline-2">
              <div class="field"><label>导出目录</label><input type="text" ${inputAttrs(jobIndex, "export.dir", state)} value="${esc(exp.dir)}" placeholder="留空 = presets.json 默认"></div>
              <div class="field"><label>超时（分钟）</label><input type="number" min="1" max="600" ${inputAttrs(jobIndex, "export.timeout_min", state)} value="${esc(exp.timeout_min)}" placeholder="留空 = 停滞检测（连续 35 分钟无进展才判负；有进展就不杀，不按总时长限制）"></div>
              <div class="field"><label>重试次数</label><input type="number" min="0" max="5" ${inputAttrs(jobIndex, "export.retries", state)} value="${esc(exp.retries)}"></div>
              <div class="field"><label>每集间隔（秒）</label><input type="number" min="0" step="0.5" ${inputAttrs(jobIndex, "export.delay_s", state)} value="${esc(exp.delay_s)}"${mode === "ui" ? ' disabled title="UI 自动剪辑不支持每集间隔"' : ""}></div>
            </div>
            ${mode === "ui" ? `<div class="field"><label>导出分辨率</label><select ${inputAttrs(jobIndex, "export.resolution", state)}>
              ${["", "480P", "720P", "1080P", "2K", "4K"].map((r) => opt(r, r || "沿用剪映当前值", exp.resolution || "")).join("")}</select></div>` : ""}
            ${mode === "batch" ? `<label class="switch-row"><input type="checkbox" ${inputAttrs(jobIndex, "export.verify", state)}${exp.verify ? " checked" : ""}><span>导出后执行成品校验（export.verify）</span></label>` : '<p class="hint">UI 模式固定 export.verify=true，不允许绕过 exporter 门禁；每集间隔固定为 null。</p>'}
          </div>` : '<p class="hint">未开启自动导出：只产出草稿，不生成成品；之后可在「导出任务」里补导出。</p>'}
        </div>
        ${mode === "ui" ? `<div class="form-section"><h3 class="sec-title">UI 模式专属</h3><div class="inline-2 ui-options">
          <div class="field"><label>人声模式</label><select ${inputAttrs(jobIndex, "ui.vocal_mode", state)}>
            ${opt("none", "不处理（none）", job.ui.vocal_mode)}${opt("vocal", "仅保留人声", job.ui.vocal_mode)}${opt("background", "仅保留背景声", job.ui.vocal_mode)}</select></div>
          <div class="field"><label>视频转码</label><label class="switch-row"><input type="checkbox" ${inputAttrs(jobIndex, "ui.normalize", state)}${job.ui.normalize ? " checked" : ""}><span>转码 HEVC → H.264</span></label><p class="hint">首次建稿耗时会显著增加</p></div>
          <div class="field"><label>字幕对齐</label><label class="switch-row"><input type="checkbox" ${inputAttrs(jobIndex, "ui.subtitle_align", state)}${job.ui.subtitle_align !== false ? " checked" : ""}><span>英文字幕位置对齐串流</span></label><p class="hint">导出前把英文轨位置统一为串流标准（默认开启）</p></div>
        </div></div>` : ""}
      </div>
    </details>`;
  }

  function batchEditor(state) {
    const jobs = state.form.jobs || [];
    const multi = jobs.length > 1;
    const selected = jobs.map((j) => j.series_dir);
    const known = {};
    (state.series || []).forEach((s) => { known[s.path] = s; });
    jobs.forEach((j) => {
      if (!known[j.series_dir]) known[j.series_dir] = { path: j.series_dir, name: baseName(j.series_dir), episodes: "?" };
    });
    const candidates = (state.series || []).slice();
    jobs.forEach((j) => {
      if (!(state.series || []).some((s) => s.path === j.series_dir)) candidates.push(known[j.series_dir]);
    });
    const q = String(state.form.seriesQuery || "").trim().toLowerCase();
    // 已选按加入顺序置顶，未选保持扫描顺序
    const picked = candidates.filter(function (s) { return selected.indexOf(s.path) >= 0; })
      .sort(function (a, b) { return selected.indexOf(a.path) - selected.indexOf(b.path); });
    const rest = candidates.filter(function (s) {
      return selected.indexOf(s.path) < 0 && (!q || s.name.toLowerCase().indexOf(q) >= 0);
    });
    const seriesRows = picked.concat(rest).map(function (s) {
      const order = selected.indexOf(s.path);
      const on = order >= 0;
      return `<label class="pick row-pick${on ? " on" : ""}" title="${esc(s.path)}">
        <input type="checkbox" data-series-path="${esc(s.path)}"${on ? " checked" : ""}>
        <span class="pick-main"><b class="pick-title">${esc(s.name)}</b><small class="pick-sub">${esc(s.episodes)} 集</small></span>
        <span class="pick-order">${on ? order + 1 : ""}</span></label>`;
    }).join("");
    const seriesEmpty = candidates.length
      ? "没有匹配的剧名；清空搜索框可看全部。"
      : "未扫描到剧集，可使用下方白名单绝对路径。";
    return `<section class="card"><div class="card-head"><h2>执行链路</h2><span class="card-sub">一次批次只使用一种链路</span></div>
      <div class="card-body"><div class="choice-grid">
        <label class="choice"><input type="radio" name="mode" value="batch"${state.form.mode !== "ui" ? " checked" : ""}><span class="choice-text"><b>标准串流</b><span>pipeline/batch_runner.py</span></span></label>
        <label class="choice"><input type="radio" name="mode" value="ui"${state.form.mode === "ui" ? " checked" : ""}><span class="choice-text"><b>UI 自动剪辑</b><span>pipeline_ui/ui_pipeline.py</span></span></label>
      </div><p class="hint" id="mode-hint"></p></div></section>
      <section class="card"><div class="card-head"><h2>${multi ? "源剧集多选" : "选择剧集"}</h2><span class="card-sub" data-batch-counts></span></div><div class="card-body">
        <div class="list-toolbar">
          ${searchField("series-search", "搜索剧名", state.form.seriesQuery || "")}
          <span class="count-chip" data-series-count>已选 ${picked.length} / ${candidates.length}</span>
          ${picked.length ? '<button type="button" class="btn btn-secondary btn-sm" data-clear-series>清空</button>' : ""}
          <button type="button" class="btn btn-secondary btn-sm" id="btn-series-refresh">刷新</button>
        </div>
        <div class="pick-list list-rows list-panel series-picks">${seriesRows || `<p class="hint list-empty">${seriesEmpty}</p>`}</div>
        <div class="row manual-series"><input type="text" id="series-manual" value="${esc(state.form.series_manual || "")}" placeholder="白名单内的剧集绝对路径"><button type="button" class="btn btn-secondary" id="btn-series-add">添加路径</button></div>
        <div class="notice info">${multi
          ? "剪辑任务只接受源剧集目录；已有草稿请在「导出任务」tab 中选择。取消选择只移除该项，其它剧顺序不变。"
          : "剪辑任务只接受源剧集目录；已有草稿请在「导出任务」tab 中选择。选中第 2 部剧会自动切换为批次编排。"}</div>
      </div></section>
      ${multi ? jobEditor(state.form.defaults, -1, state, true, multi) : ""}
      <div class="batch-job-list">${jobs.map((job, i) => jobEditor(job, i, state, false, multi)).join("")}</div>
      ${jobs.length ? "" : empty("inbox", "尚未选择剧集", "可依次勾选多部剧；选择顺序就是卡片、dry-run 与实际执行顺序。")}`;
  }

  // ── 任务页 ─────────────────────────────────────────────────────
  function runForm(state) {
    const isBatch = !!(state.run && state.run.schema_version === 2);
    const multi = (state.form.jobs || []).length > 1;
    const active = !!(state.run && (state.run.status === "running" || state.run.status === "queued"));
    return `
    <div class="page-head">
      <div>
        <h1>提交任务</h1>
        <p>单队列串行执行 · 同一时间只跑一个任务，Console 不接管 watcher</p>
      </div>
      <div class="head-actions">
        <span class="chip chip-quiet">P0</span>
      </div>
    </div>

    <div id="run-guide">${guideBanner(state.guide)}</div>

    <div class="env-tabs" id="run-tabs" role="tablist" aria-label="任务类型">
      <button type="button" class="env-tab${state.runTab === "export" ? "" : " active"}" data-run-tab="edit"
              role="tab" aria-selected="${state.runTab === "export" ? "false" : "true"}">剪辑任务</button>
      <button type="button" class="env-tab${state.runTab === "export" ? " active" : ""}" data-run-tab="export"
              role="tab" aria-selected="${state.runTab === "export" ? "true" : "false"}">导出任务</button>
    </div>

    <div id="run-pane-edit"${state.runTab === "export" ? " hidden" : ""}>
    <div class="run-grid">
      <div class="stack">
        <div class="stack" id="batch-editor">${batchEditor(state)}</div>
        <div id="preview-area"></div>
        <div class="action-dock">
          <button type="button" class="btn btn-primary btn-lg" id="btn-start"${state.form.jobs.length ? "" : " disabled"}>${ICON.play}<span>${multi ? "开始批次" : "开始任务"}</span></button>
          <button type="button" class="btn btn-secondary" id="btn-preview"${state.form.jobs.length ? "" : " disabled"}>${ICON.terminal}<span>${multi ? "检查批次（dry-run）" : "检查任务（dry-run）"}</span></button>
          <button type="button" class="btn btn-danger-ghost" id="btn-stop"${active ? "" : " disabled"}>${ICON.stop}<span>${isBatch ? "停止整批" : "停止"}</span></button>
          <span class="dock-note">${multi ? "严格按剧卡序号串行" : "单剧任务"} · 子命令固定 --no-watch</span>
        </div>
      </div>
      <div class="stack run-aside">
        <div class="stack" id="status-area" aria-live="polite"></div>
        <div id="external-area"></div>
      </div>
    </div>
    </div>

    <div id="run-pane-export"${state.runTab === "export" ? "" : " hidden"}>
      <div class="run-grid">
        <div class="stack">
          <section class="card">
            <div class="card-head"><h2>导出任务</h2>
              <span class="card-sub">单剧或批量导出已有草稿；预设可选原样 / 多预设 / 换预设导出</span></div>
            <div class="card-body">
              <div class="form-section">
                <h3 class="sec-title">导出模式</h3>
                <div class="choice-grid">
                  <label class="choice"><input type="radio" name="ex-mode" value="single"
                    ${state.exMode === "batch" ? "" : "checked"}>
                    <span class="choice-text"><b>单剧导出</b><span>一次只导出 1 个草稿</span></span></label>
                  <label class="choice"><input type="radio" name="ex-mode" value="batch"
                    ${state.exMode === "batch" ? "checked" : ""}>
                    <span class="choice-text"><b>批量导出</b><span>一次任务顺序导出多个草稿</span></span></label>
                </div>
              </div>

              <div class="form-section">
                <h3 class="sec-title">选择草稿</h3>
                <div class="list-toolbar">
                  ${searchField("ex-search", "搜索草稿名", "")}
                  <span class="count-chip" id="ex-count" data-ex-count></span>
                  <button type="button" class="btn btn-secondary btn-sm" data-clear-drafts>清空</button>
                </div>
                <div id="ex-draft-list" class="pick-list list-rows list-panel"><p class="hint list-empty">加载中…</p></div>
                <p class="hint" id="ex-pick-hint" hidden></p>
              </div>

              <div class="form-section">
                <h3 class="sec-title">预设导出</h3>
                <div class="choice-grid">
                  <label class="choice"><input type="radio" name="ex-preset-mode" value="as_is"
                    ${state.exPresetMode === "as_is" ? "checked" : ""}>
                    <span class="choice-text"><b>原样导出</b><span>按草稿当前预设导 1 份，不换预设</span></span></label>
                  <label class="choice"><input type="radio" name="ex-preset-mode" value="multi"
                    ${state.exPresetMode === "multi" ? "checked" : ""}>
                    <span class="choice-text"><b>多预设导出</b><span>草稿当前预设 1 份 + 勾选的新预设各 1 份</span></span></label>
                  <label class="choice"><input type="radio" name="ex-preset-mode" value="switch"
                    ${state.exPresetMode === "switch" ? "checked" : ""}>
                    <span class="choice-text"><b>换预设导出</b><span>只导勾选的新预设 1 份，不动原草稿</span></span></label>
                </div>
                <div id="ex-profile-sec"${state.exPresetMode === "as_is" ? " hidden" : ""}>
                  <p class="field-label" id="ex-preset-cap">${state.exPresetMode === "switch"
                    ? "勾选 1 个新预设（换预设导出只换这一个）"
                    : "勾选新预设 · 勾选顺序即导出顺序"}</p>
                  <div id="ex-profile-list" class="pick-list"><p class="hint">加载中…</p></div>
                  <p class="hint" id="ex-preset-note">${state.exPresetMode === "switch"
                    ? "「草稿当前预设」= 草稿自身正在用的预设（通常为默认预设，也可能被改过）。换预设导出只克隆并导出你勾选的新预设，不导草稿当前预设版。"
                    : "「草稿当前预设」= 草稿自身正在用的预设（通常为默认预设，也可能被改过）。多预设导出先按草稿当前预设导 1 份，再把勾选的新预设各克隆成「原名_预设名」导 1 份。"}</p>
                  <p class="hint">导出根固定取 presets.json；勾选的预设若正好等于草稿当前预设，会得到一份内容相同的副本。</p>
                  <label class="switch-row">
                    <input type="checkbox" id="ex-cover-fallback" ${state.exCoverFallback ? "checked" : ""}>
                    <span>缺少预设组封面时，复用源草稿封面</span>
                  </label>
                  <p class="hint">仅在该预设组没有配置竖版封面时生效；有组封面时始终优先组封面。关闭 = 从源草稿主轨视频抽帧兜底，抽不到则中止；打开 = 直接用源草稿（当前版）的封面。</p>
                </div>
              </div>

              <div class="form-section">
                <h3 class="sec-title">输出</h3>
                <div class="field">
                  <label>导出目录</label>
                  <input id="ex-dir" placeholder="留空 = presets.json 的 export_dir"
                    ${state.exPresetMode === "as_is" ? "" : "disabled"}>
                  <p class="hint" id="ex-dir-hint">${state.exPresetMode === "as_is"
                    ? ""
                    : "涉及换预设会克隆新草稿，固定使用 presets.json 的导出根，此输入已禁用。"}</p>
                </div>
                <div class="field">
                  <label>单条超时（分钟）</label>
                  <input id="ex-timeout" type="number" min="5" placeholder="留空 = 停滞检测（连续 35 分钟无进展才判负；有进展就不杀）">
                </div>
              </div>
            </div>
          </section>

          <div class="action-dock">
            <button type="button" class="btn btn-primary btn-lg" id="btn-export-start">开始导出</button>
            <button type="button" class="btn btn-secondary" id="btn-export-reload">刷新草稿</button>
            <button type="button" class="btn btn-danger-ghost" id="btn-export-stop"
              ${state.run && state.run.status === "running" ? "" : "disabled"}>停止</button>
            <span class="dock-note">与剪辑任务共用单队列</span>
          </div>
        </div>

        <div class="stack run-aside">
          <div class="stack" id="status-area-export" aria-live="polite"></div>
        </div>
      </div>
    </div>`;
  }

  function timeline(run, stages) {
    if (!stages || !stages.length) return "";
    const finished = run && run.status === "succeeded";
    const cur = run && run.stage;
    // 阶段串行执行：当前阶段之前的阶段必然已完成，用顺序判定而不是 percent
    // （percent 可能为空，会让已完成阶段误显示「未开始」）。
    let curIdx = -1;
    if (cur) {
      for (let i = 0; i < stages.length; i++) {
        if (stages[i].key === cur.key) { curIdx = i; break; }
      }
    }
    return `<ol class="timeline">` + stages.map(function (s, i) {
      let st = "pending";
      if (finished) {
        st = "done";
      } else if (curIdx >= 0) {
        if (i === curIdx) st = "current";
        else if (i < curIdx) st = "done";
      }
      const hint = st === "done" ? "已完成" : st === "current" ? "进行中" : "未开始";
      const dot = st === "done" ? `<span class="tl-dot">${ICON.check}</span>`
                                : `<span class="tl-dot"></span>`;
      return `<li class="tl ${st}">${dot}<span class="tl-label">${esc(s.label)}</span>
        <span class="tl-hint">${hint}</span></li>`;
    }).join("") + `</ol>`;
  }

  // ── 多账号成品清单 ─────────────────────────────────────────────
  function accountList(run) {
    const accs = run.accounts || [];
    if (accs.length < 2) return "";
    const done = accs.filter(function (a) {
      return a.status === "ok" || a.status === "cloned";
    }).length;
    const rows = accs.map(function (a, i) {
      const st = a.status || "pending";
      const cur = run.status === "running" && run.account_index === i + 1;
      const tone = st === "ok" || st === "cloned" ? "ok"
        : st === "failed" ? "fail"
        : st === "stopped" ? "warn" : "quiet";
      return `<div class="acct${cur ? " cur" : ""}">
        <span class="acct-no">${i + 1}</span>
        <div class="acct-body">
          <div class="acct-top">
            <b>${esc(a.profile)}</b>
            <span class="tag ${tone}">${esc(ACCT_TEXT[st] || st)}</span>
            ${a.export_s != null ? `<span class="acct-time">${esc(fmtSec(a.export_s))}</span>` : ""}
          </div>
          <span class="acct-draft mono">${esc(a.draft || "—")}</span>
          ${a.artifact ? `<span class="acct-art mono" title="${esc(a.artifact)}">${esc(a.artifact)}</span>` : ""}
          ${a.reason ? `<span class="acct-reason">${esc(a.reason)}</span>` : ""}
        </div>
      </div>`;
    }).join("");
    const out = run.outcome
      ? `<span class="tag ${OUTCOME_TONE[run.outcome] || "quiet"}">${esc(OUTCOME_TEXT[run.outcome] || run.outcome)}</span>`
      : "";
    return `<div class="acct-wrap">
      <div class="acct-head"><b>账号成品</b>${out}
        <span class="acct-sum">${done}/${accs.length} 完成</span></div>
      <div class="acct-list">${rows}</div>
      ${(run.cleaned_drafts || []).length
        ? `<p class="hint">已清理半成品草稿：<span class="mono">${esc(run.cleaned_drafts.join("、"))}</span></p>`
        : ""}
    </div>`;
  }

  // ── 仅导出：逐草稿串行进度（没有剪辑阶段） ─────────────────────
  const DRAFT_STATUS_TEXT = {
    pending: "待导出", exporting: "导出中", ok: "完成",
    failed: "失败", stopped: "已停止"
  };
  const DRAFT_TONE = { pending: "quiet", exporting: "brand", ok: "ok",
                       failed: "fail", stopped: "warn" };

  // 导出体积：>=1GB 用 GB，其余 MB；null 返回空串
  function sizeText(mb) {
    if (mb == null) return "";
    return mb >= 1024 ? (mb / 1024).toFixed(2) + " GB" : Math.round(mb) + " MB";
  }
  // 已用时长：run.started_at / ended_at 都是 "YYYY-MM-DDTHH:MM:SS"（本地时间）
  function elapsedText(start, end) {
    if (!start) return "";
    const t0 = Date.parse(start);
    const t1 = end ? Date.parse(end) : Date.now();
    if (!isFinite(t0) || !isFinite(t1) || t1 <= t0) return "";
    return fmtSec((t1 - t0) / 1000);
  }

  // 时间戳统一成 "YYYY-MM-DD HH:MM:SS"（后端用 ISO 的 T 分隔）
  function fmtTs(s) {
    return String(s == null ? "" : s).replace("T", " ");
  }

  function exportOnlyCard(run, queue, pending) {
    pending = pending || [];
    const st = run.status || "queued";
    let drafts = run.drafts && run.drafts.length ? run.drafts : null;
    if (!drafts) {
      // 旧记录没有 drafts 字段：降级成单行，状态取 run 状态
      drafts = [{ draft: run.draft_name || "—",
                  status: st === "succeeded" ? "ok"
                    : st === "running" ? "exporting"
                    : st === "failed" ? "failed" : st === "stopped" ? "stopped" : "pending",
                  artifact: run.artifact }];
    }
    const total = drafts.length;
    const done = drafts.filter(function (d) { return d.status === "ok"; }).length;
    const failed = drafts.filter(function (d) { return d.status === "failed"; }).length;
    const cur = drafts.filter(function (d) { return d.status === "exporting"; })[0];
    const curPct = cur && cur.percent_value != null ? Math.round(cur.percent_value) : null;
    // 没有预期总体积（导出侧「无估算」）时 pct 保持 null，前端走不定长动画，
    // 只用体积/速率体现实时推进，绝不写死 0%。
    let pct = null;
    if (st === "succeeded") pct = 100;
    else if (total === 1) pct = curPct;
    else if (done > 0 || curPct != null) pct = Math.round(run.percent || 0);
    pct = pct == null ? null : Math.max(0, Math.min(100, pct));

    const e = run.export || {};
    const exported = e.exported_mb != null ? e.exported_mb
      : (cur && cur.exported_mb != null ? cur.exported_mb : null);
    const totalMB = e.total_mb != null ? e.total_mb : (cur ? cur.total_mb : null);
    const rate = e.rate_mbps != null ? e.rate_mbps : (cur ? cur.rate_mbps : null);
    const used = elapsedText(run.started_at, run.ended_at);
    const alive = st === "running" || st === "queued";

    const title = (cur && cur.draft)
      || (drafts.filter(function (d) { return d.artifact; })[0] || drafts[0] || {}).draft
      || run.draft_name || "导出任务";
    const descBits = [];
    if (st === "queued") descBits.push("等待开始");
    else if (st === "running") descBits.push(cur ? "正在导出" : "准备中");
    if (exported != null && st !== "queued") {
      descBits.push("已导出 " + sizeText(exported)
        + (totalMB != null ? " / " + sizeText(totalMB) : ""));
    }
    if (rate) descBits.push(rate + " MB/s");
    if (used) descBits.push("已用 " + used);
    if (st === "running" && run.eta_s != null) {
      descBits.push("预计剩余 " + (run.eta_s < 60 ? "不到 1 分钟"
        : "约 " + Math.round(run.eta_s / 60) + " 分钟"));
    }

    const terminal = st === "stopped" || st === "failed";
    const ring = pct != null && !terminal
      ? `<div class="ring" style="--pct:${pct}%">
           <div class="ring-label"><b>${pct}%</b><span>导出进度</span></div>
         </div>`
      : `<div class="ring${terminal ? "" : " indet"}">
           <div class="ring-label"><b class="sm">${st === "queued" ? "待开始"
             : st === "stopped" ? "已停止" : st === "failed" ? "失败"
             : (sizeText(exported) || "编码中")}</b><span>${st === "running" && exported
             ? "已导出" : ""}</span></div>
         </div>`;

    // 单稿时进度条放主区，避免下面再重复一行草稿
    const heroBar = total === 1 && alive
      ? (pct != null
          ? `<div class="hero-bar"><i style="width:${pct}%"></i></div>`
          : `<div class="hero-bar indet"><i></i></div>`)
      : "";

    const chips = [];
    if (total > 1) {
      chips.push((done + "/" + total + " 完成") + (failed ? " · 失败 " + failed : ""));
    }
    if (alive && queue > 0) chips.push("队列 " + queue);
    const chipRow = chips.length
      ? `<div class="hero-meta">` + chips.map(function (c) {
          return `<span class="chip">${esc(c)}</span>`;
        }).join("") + `</div>`
      : "";

    const rows = total > 1 ? drafts.map(function (d, i) {
      const on = d.status === "exporting";
      const p = on && d.percent_value != null ? Math.round(d.percent_value) : null;
      const meta = [];
      if (on && d.exported_mb != null) meta.push("已导出 " + sizeText(d.exported_mb));
      if (on && d.rate_mbps) meta.push(d.rate_mbps + " MB/s");
      if (on && d.eta_s != null) meta.push("约剩 " + fmtSec(d.eta_s));
      if (d.seconds != null && d.status === "ok") meta.push("耗时 " + fmtSec(d.seconds));
      return `<div class="draft-row${on ? " cur" : ""}">
        <span class="acct-no">${i + 1}</span>
        <div class="draft-body">
          <div class="draft-top">
            <span class="tag ${DRAFT_TONE[d.status] || "quiet"}">${esc(DRAFT_STATUS_TEXT[d.status] || d.status)}</span>
            <span class="draft-name">${esc(d.draft)}${d.profile ? ` <span class="chip-quiet">${esc(d.profile)}</span>` : ""}</span>
            ${p != null ? `<span class="draft-pct">${p}%</span>` : ""}
          </div>
          ${on ? (p != null
            ? `<div class="draft-bar"><i style="width:${p}%"></i></div>`
            : `<div class="draft-bar indet"><i></i></div>`) : ""}
          ${meta.length ? `<div class="draft-meta">${esc(meta.join(" · "))}</div>` : ""}
          ${d.artifact
            ? `<div class="acct-art mono" title="${esc(d.artifact)}">${esc(d.artifact)}</div>`
            : ""}
        </div>
      </div>`;
    }).join("") : "";

    function kv(k, v, mono, span2) {
      return `<div class="kv-item${span2 ? " span-2" : ""}">
        <span class="k">${esc(k)}</span>
        <span class="v${mono ? " mono" : ""}">${v}</span></div>`;
    }
    const kvRows = [];
    const exportDir = (run.params && run.params.export_dir) || "";
    if (exportDir) kvRows.push(kv("导出目录", esc(exportDir), true, true));
    const artifact = (cur && cur.artifact)
      || (drafts.filter(function (d) { return d.artifact; })[0] || {}).artifact;
    if (artifact) kvRows.push(kv("成品", esc(artifact), true, true));
    if (run.error_class) kvRows.push(kv("错误分类", `<b class="err">${esc(run.error_class)}</b>`));
    if (run.error_line) kvRows.push(kv("错误输出", esc(run.error_line), true, true));
    if (run.started_at) kvRows.push(kv("开始", esc(fmtTs(run.started_at))));
    if (run.ended_at) kvRows.push(kv("结束", esc(fmtTs(run.ended_at))));

    // 实时日志：后端给的是导出流程最后几条节点（log_lines），旧记录降级到单行 last_line
    const logLines = run.log_lines && run.log_lines.length
      ? run.log_lines : (run.last_line ? [run.last_line] : []);
    const logText = logLines.length ? logLines.join("\n") : "（暂无输出）";

    return `<section class="card">
      <div class="card-head">
        <div><h2>仅导出</h2><p class="card-sub">串行导出 · 进度实时同步</p></div>
        ${badge(st)}
      </div>
      <div class="card-body">
        <div class="hero">
          ${ring}
          <div class="hero-info">
            <div class="hero-title">${esc(title)}</div>
            <div class="hero-desc">${esc(descBits.join(" · "))}</div>
            ${heroBar}
            ${chipRow}
          </div>
        </div>
        ${rows ? `<div class="draft-list">${rows}</div>` : ""}
        <div class="kv mt-16">${kvRows.join("")}</div>
        ${pendingList(pending)}
        <details class="log-fold" data-status-fold="export-log">
          <summary>实时日志 <span class="hint">点开查看最新输出</span></summary>
          <pre class="light">${esc(logText)}</pre>
        </details>
        ${(st === "failed" || st === "stopped") && run.id
          ? `<div class="action-dock mt-12">
              <button type="button" class="btn btn-primary btn-sm" id="btn-rerun-current"
                data-run="${esc(run.id)}">${ICON.refresh}<span>重新执行</span></button>
              <span class="dock-note">按本次参数重新提交</span>
            </div>`
          : ""}
      </div>
    </section>`;
  }

  function baseName(p) {
    return String(p || "").split(/[\\/]/).filter(Boolean).pop() || "";
  }

  // 排队列表：后端只给精简字段（id/mode/draft_name/series_dir/queued_at）
  // 每行两行信息：剧名 + 链路（首行），草稿名 + 入队时间（次行），让排队任务可辨认。
  function pendingList(pending) {
    if (!pending || !pending.length) return "";
    const rows = pending.map(function (p, i) {
      const j0 = (p.jobs && p.jobs[0]) || {};
      const series = baseName(p.series_dir || j0.series_dir);
      const draft = p.draft_name || j0.draft_name || "";
      const title = series || draft || "（未命名）";
      // 剧名与草稿名不同时才补第二行，避免重复信息
      const sub = draft && draft !== title ? `草稿：${draft}` : "";
      return `<div class="pending-row">
        <span class="pending-idx" title="排队位次">${i + 1}</span>
        <div class="pending-body">
          <div class="pending-line">
            <span class="chip chip-quiet">${esc(MODE_TEXT[p.mode] || p.mode || "任务")}</span>
            <span class="pending-title" title="${esc(title)}">${esc(title)}</span>
          </div>
          ${sub ? `<div class="pending-sub" title="${esc(sub)}">${esc(sub)}</div>` : ""}
        </div>
        <span class="pending-meta" title="入队时间">${esc(fmtTs(p.queued_at || ""))}</span>
      </div>`;
    }).join("");
    return `<div class="pending-box" id="pending-box">
      <div class="pending-head">排队中<span class="chip chip-brand">${pending.length}</span>
        <span class="hint">按提交顺序依次执行</span></div>
      <div class="pending-list">${rows}</div>
    </div>`;
  }

  // 排队批次可展开卡片（A1）：在当前 batch 的子任务列表下方，把每个排队
  // batch 渲染成可展开卡片，显示其子任务参数。排队中还没有进度/日志，
  // 只展示参数与入队信息；轮到它跑时会升格为「实时状态」当前任务。
  function pendingBatchSection(pending) {
    if (!pending || !pending.length) return "";
    const blocks = pending.map(function (p, pi) {
      const jobs = p.jobs || [];
      const series = baseName(p.series_dir || (jobs[0] && jobs[0].series_dir));
      const title = series || p.draft_name || (jobs[0] && jobs[0].draft_name) || "（未命名）";
      const rerun = p.rerun_of
        ? `<span class="chip chip-quiet" title="重跑自 ${esc(p.rerun_of)}">重跑自 ${esc(String(p.rerun_of).slice(-5))}</span>`
        : "";
      const jobRows = jobs.map(function (j, ji) {
        const seq = (j.sequence != null ? j.sequence : (ji + 1));
        const jtitle = j.title || `${String(seq).padStart(2, "0")} · ${baseName(j.series_dir)}`;
        return `<div class="kv">
          <div class="kv-item span-2"><span class="k">剧名</span><span class="v">${esc(jtitle)}</span></div>
          <div class="kv-item"><span class="k">子任务 ID</span><span class="v mono">${esc(j.id || "")}</span></div>
          <div class="kv-item"><span class="k">版本数</span><span class="v">${esc(j.versions || 1)}</span></div>
          <div class="kv-item span-2"><span class="k">剧目录</span><span class="v mono">${esc(j.series_dir || "")}</span></div>
          <div class="kv-item"><span class="k">草稿</span><span class="v mono">${esc(j.draft_name || "—")}</span></div>
          <div class="kv-item"><span class="k">封面来源</span><span class="v">${esc(j.cover_source || "auto")}</span></div>
        </div>`;
      }).join("");
      return `<details class="acc batch-child pending-batch" data-pending-run="${esc(p.id || "")}">
        <summary><h2>排队 ${pi + 1} · ${esc(title)}</h2>
          <span class="acc-hint">${jobs.length} 部 · 入队 ${esc(fmtTs(p.queued_at || ""))}</span>${badge("queued")}${rerun}</summary>
        <div class="card-body">
          <p class="hint">该批次尚未开始，轮到后会在此处显示实时进度与日志。主任务 ID：<span class="mono">${esc(p.id || "")}</span></p>
          ${jobRows}
        </div></details>`;
    }).join("");
    return `<div class="pending-batches">
      <div class="pending-batches-head"><span class="chip chip-brand">排队批次</span><span class="hint">按提交顺序依次执行 · 点击展开查看子任务参数</span></div>
      ${blocks}
    </div>`;
  }

  function batchStatusCard(run, queue, stages, pending, head) {
    const jobs = run.jobs || [];
    const succeeded = jobs.filter((j) => j.status === "succeeded").length;
    const failed = jobs.filter((j) => j.status === "failed" || j.status === "stopped");
    const pct = run.percent == null ? null : Math.max(0, Math.min(100, run.percent));
    const children = jobs.map(function (child, i) {
      const current = child.id === run.current_job_id || child.status === "running";
      // 「错误」只在终态失败/停止时展示：运行中 last_line 是最新一行普通输出
      // （如「等待分离产物…增长中」），直接当错误会把正常进度标成报错。
      const reason = (child.status === "failed" || child.status === "stopped")
        ? failureReason(child) : "";
      return `<details class="acc batch-child${current ? " current" : ""}" data-status-fold="${esc(child.id)}"${current ? " open" : ""}>
        <summary><h2>${esc(child.title || `${String(i + 1).padStart(2, "0")} · ${baseName(child.series_dir)}`)}</h2>
          <span class="acc-hint">${esc(child.stage ? child.stage.label : (child.not_started ? "未执行" : "等待执行"))}</span>${badge(child.status || "queued")}</summary>
        <div class="card-body">
          <div class="kv">
            <div class="kv-item span-2"><span class="k">剧目录</span><span class="v mono">${esc(child.series_dir)}</span></div>
            <div class="kv-item"><span class="k">子任务 ID</span><span class="v mono">${esc(child.id)}</span></div>
            <div class="kv-item"><span class="k">进度</span><span class="v">${child.percent == null ? "—" : esc(child.percent) + "%"}</span></div>
            <div class="kv-item"><span class="k">草稿</span><span class="v mono">${esc(child.draft_name || "—")}</span></div>
            <div class="kv-item"><span class="k">执行结果</span><span class="v">${child.exit_code == null ? "—" : esc(child.exit_code)}</span></div>
            ${child.artifact ? `<div class="kv-item span-2"><span class="k">成品</span><span class="v mono">${esc(child.artifact)}</span></div>` : ""}
            ${reason ? `<div class="kv-item span-2"><span class="k">错误</span><span class="v mono err">${esc(reason)}</span></div>` : ""}
          </div>
          ${timeline(child, stages)}${accountList(child)}
          <details class="log-fold" data-status-fold="log-${esc(child.id)}"><summary>子任务最新输出</summary><pre class="light">${esc(child.last_line || "（暂无输出）")}</pre></details>
        </div></details>`;
    }).join("");
    return `<section class="card batch-status">${head}<div class="card-body">
      <div class="hero"><div class="ring" style="--pct:${pct == null ? 0 : pct}%"><div class="ring-label"><b>${pct == null ? "—" : pct + "%"}</b><span>整批进度</span></div></div>
        <div class="hero-info"><div class="hero-title">${esc(run.stage ? run.stage.label : "等待批次启动")}</div>
          <div class="hero-sub">${succeeded}/${jobs.length} 剧成功 · ${run.job_finished || 0}/${jobs.length} 剧已结束</div>
          <div class="hero-meta"><span class="chip chip-brand">${esc(MODE_TEXT[run.mode] || run.mode)}</span><span class="chip">队列 ${queue || 0}</span>
            ${run.outcome ? `<span class="chip chip-warn">${esc(OUTCOME_TEXT[run.outcome] || run.outcome)}</span>` : ""}</div>
        </div></div>
      ${["succeeded","failed","stopped"].indexOf(run.status) >= 0 ? `<div class="notice mt-10">批次已结束，可直接开始新任务或调整左侧选剧</div>` : ""}
      ${pendingList(pending)}
      ${run.error_line ? `<div class="notice danger">${esc(run.error_line)}</div>` : ""}
      <div class="log-box"><div class="log-head">父调度最新输出</div><pre class="light">${esc(run.last_line || "（暂无输出）")}</pre></div>
      ${failed.length && ["succeeded", "failed", "stopped"].indexOf(run.status) >= 0 ? `<div class="action-dock batch-rerun-actions">
        <button type="button" class="btn btn-primary btn-sm" data-rerun-current data-run="${esc(run.id)}" data-rerun-scope="failed">${ICON.refresh}<span>仅重跑失败 / 停止剧</span></button>
        <button type="button" class="btn btn-primary btn-sm" data-rerun-current data-run="${esc(run.id)}" data-rerun-scope="all">${ICON.refresh}<span>重跑整批</span></button>
        <span class="dock-note">失败重跑保持原相对顺序，成功剧不会重跑</span></div>` : ""}
    </div></section><div class="batch-child-list">${children}${pendingBatchSection(pending)}</div>`;
  }

  function statusCard(run, queue, stages, dismissed, pending) {
    pending = pending || [];
    const head = `<div class="card-head">
      <div><h2>实时状态</h2><p class="card-sub">SSE 推送 · 1s 采样 · 15s 心跳</p></div>
      ${run ? badge(run.status || "queued") : ""}
    </div>`;

    if (!run) {
      let notice = "";
      if (dismissed && dismissed.id) {
        const st = dismissed.status || "";
        notice = `<div class="dismissed-note">
          <span>该任务（${esc(dismissed.id)}${st ? "，" + esc(st) : ""}）已结束超过 30 分钟，已自动收起 —
            可在「历史记录」中查看。</span>
          <a class="btn btn-primary btn-sm" href="#/history">查看历史</a>
        </div>`;
      }
      const queueBlock = pending.length
        ? pendingList(pending)
          + `<p class="hint mt-12">当前无运行任务，排队任务将按顺序开始。</p>`
        : empty("inbox", "暂无运行任务",
            "提交后会在这里显示当前剧、阶段进度、导出指标与错误分类。");
      return `<section class="card">${head}<div class="card-body">
        ${notice}
        ${queueBlock}
      </div></section>`;
    }
    if (run.schema_version === 2) return batchStatusCard(run, queue, stages, pending, head);
    if (run.mode === "export_only") return exportOnlyCard(run, queue, pending);

    const st = run.status || "queued";
    // 进度：优先真实 percent；阶段内进度还没落盘时退回「阶段起点百分比」，
    // 两者都没有则显示 —（不把"无法估算"误显示成 0%）。
    const hasPct = run.percent != null;
    const stageBasePct = run.stage && typeof run.stage.percent === "number"
      ? run.stage.percent : null;
    const rawPct = hasPct ? run.percent : stageBasePct;
    const pct = rawPct == null ? null : Math.max(0, Math.min(100, rawPct));
    const pctText = pct == null ? "—" : pct + "%";
    const pctBasis = hasPct ? "阶段权重" : (pct == null ? "无估算" : "阶段起点");
    const stageLabel = run.stage_label || (run.stage ? run.stage.label : "等待阶段输出");
    const etaLine = st === "running"
      ? `<div class="hero-sub">预计剩余 ${run.eta_s == null ? "估算中"
          : (run.eta_s < 60 ? "&lt;1 分钟" : "约 " + Math.round(run.eta_s / 60) + " 分钟")}</div>`
      : "";

    function kv(k, v, mono, span2) {
      return `<div class="kv-item${span2 ? " span-2" : ""}">
        <span class="k">${esc(k)}</span>
        <span class="v${mono ? " mono" : ""}">${v}</span></div>`;
    }

    const rows = [];
    rows.push(kv("剧目录", esc(run.series_dir), true, true));
    rows.push(kv("草稿", run.draft_name ? esc(run.draft_name) : "—", true));
    rows.push(kv("链路", esc(MODE_TEXT[run.mode] || run.mode)));
    rows.push(kv("队列", String(queue || 0)));
    if (run.error_class) rows.push(kv("错误分类", `<b class="err">${esc(run.error_class)}</b>`));
    if (run.error_line) rows.push(kv("错误输出", esc(run.error_line), true, true));
    if (run.artifact) rows.push(kv("产物", esc(run.artifact), true, true));
    if (run.exit_code != null) {
      rows.push(kv("执行结果", run.exit_code === 0 ? "成功"
        : `<b class="err">失败（退出码 ${esc(run.exit_code)}）</b>`));
    }
    if (run.started_at) rows.push(kv("开始", esc(fmtTs(run.started_at))));
    if (run.ended_at) rows.push(kv("结束", esc(fmtTs(run.ended_at))));

    let chips = "";
    if (run.export) {
      const e = run.export, bits = [];
      if (e.status) bits.push("导出 " + e.status);
      if (e.percent_value != null) bits.push("导出 " + e.percent_value + "%");
      if (e.rate_mbps) bits.push(e.rate_mbps + " MB/s");
      if (e.eta_s != null) bits.push("约剩 " + Math.max(1, Math.round(e.eta_s / 60)) + " 分钟");
      if (e.exported_mb != null && e.total_mb != null) bits.push(e.exported_mb + "/" + e.total_mb + " MB");
      if (bits.length) {
        chips = `<div class="chip-row">` +
          bits.map(function (b) { return `<span class="chip">${esc(b)}</span>`; }).join("") +
          `</div>`;
      }
    }

    let jobLine = "";
    if (run.job) {
      const j = run.job;
      jobLine = `<p class="hint">台账 job.json：stage=${esc(j.stage || "-")} ·
        revision=${esc(j.revision || "-")} · video.status=${esc(j.video_status || "-")} ·
        export_state=${esc(j.export_state || "-")}</p>`;
    }

    return `<section class="card">${head}
      <div class="card-body">
        <div class="task-block-label">当前任务</div>
        <div class="hero">
          <div class="ring" style="--pct:${pct == null ? 0 : pct}%">
            <div class="ring-label">
              <b>${pctText}</b>
              <span>${pctBasis}</span>
            </div>
          </div>
          <div class="hero-info">
            <div class="hero-title">${esc(stageLabel)}</div>
            <div class="hero-sub mono">${esc((run.series_dir || "").split(/[\\/]/).filter(Boolean).pop() || "")}</div>
            ${etaLine}
            <div class="hero-meta">
              <span class="chip chip-brand">${esc(MODE_TEXT[run.mode] || run.mode)}</span>
              <span class="chip">队列 ${queue || 0}</span>
              ${(run.accounts || []).length > 1
                ? `<span class="chip chip-warn">账号 ${run.account_index || 1}/${run.account_total}</span>`
                : ""}
              <span class="chip">${esc(run.progress_basis || "阶段权重")}</span>
            </div>
          </div>
        </div>
        ${pendingList(pending)}
        ${timeline(run, stages)}
        ${accountList(run)}
        <div class="kv mt-16">${rows.join("")}</div>
        ${chips}
        ${jobLine}
        <div class="log-box">
          <div class="log-head">最新输出</div>
          <pre class="light">${esc(run.last_line || "（暂无输出）")}</pre>
        </div>
        ${(st === "failed" || st === "stopped") && run.id
          ? `<div class="action-dock mt-12">
              <button type="button" class="btn btn-primary btn-sm" id="btn-rerun-current"
                data-run="${esc(run.id)}">${ICON.refresh}<span>重新执行</span></button>
              <span class="dock-note">按本次参数重新提交（同一剧目录 / 选集 / 预设）</span>
            </div>`
          : ""}
      </div>
    </section>`;
  }

  function previewBlock(res) {
    if (res.schema_version === 2) {
      const jobs = res.jobs || [];
      const episodes = jobs.reduce((n, j) => n + (j.episode_count || 0), 0);
      const versions = jobs.reduce((n, j) => n + (j.version_count || 0), 0);
      const exports = jobs.reduce((n, j) => n + (j.export_count || 0), 0);
      const rows = jobs.map(function (j, i) {
        const warnings = (j.cover_plan || []).filter((c) => c.source === "auto" && c.cover_fallback === "source");
        return `<details class="acc preview-job"${i === 0 ? " open" : ""}>
          <summary><h2>${String(j.sequence || i + 1).padStart(2, "0")} · ${esc(baseName(j.series_dir))}</h2>
            <span class="acc-hint">${j.episode_count} 集 · ${j.version_count} 版 · 导出 ${j.export_count} 份</span></summary>
          <div class="card-body">
            <div class="kv">
              <div class="kv-item span-2"><span class="k">剧目录</span><span class="v mono">${esc(j.series_dir)}</span></div>
              <div class="kv-item"><span class="k">选集</span><span class="v">${esc(selectionText(j.selection))}</span></div>
              <div class="kv-item"><span class="k">草稿</span><span class="v mono">${esc(j.draft_name || "由标准串流生成")}</span></div>
              <div class="kv-item span-2"><span class="k">版本 / 封面</span><span class="v">${(j.cover_plan || []).map((c, vi) =>
                `<span class="chip ${c.source === "explicit" ? "chip-ok" : "chip-quiet"}">${vi + 1}.${esc(c.profile || "默认")} · ${c.source === "explicit" ? "自定义图" : "自动解析"} · ${esc(c.cover_fallback)}</span>`).join(" ")}</span></div>
            </div>
            ${warnings.length ? `<div class="notice warn">${warnings.length} 个版本明确允许缺组封面时复用源草稿封面。</div>` : ""}
            ${(j.plan_lines || []).length ? `<div class="log-head">最终执行参数</div><pre class="light">${esc(j.plan_lines.join("\n"))}</pre>` : ""}
            <div class="log-head">实际命令</div><pre class="light">${esc(j.cmd)}</pre>
          </div></details>`;
      }).join("");
      return `<section class="card preview-success"><div class="card-head"><div><h2>批次检查通过</h2><p class="card-sub">dry-run 仅解析与校验，不创建任务或启动进程</p></div>
        <span class="chip chip-brand">${esc(MODE_TEXT[res.mode] || res.mode)}</span></div>
        <div class="card-body"><div class="chip-row">
          <span class="chip chip-brand">${res.job_total || jobs.length} 剧</span><span class="chip">${episodes} 集</span>
          <span class="chip">${versions} 个版本</span><span class="chip chip-ok">实际导出 ${exports} 份</span></div>
          <p class="hint">执行顺序：${jobs.map((j) => `${j.sequence}.${baseName(j.series_dir)}`).join(" → ")}</p>
        </div></section>${rows}`;
    }
    const profs = res.profiles || [];
    return `<section class="card">
      <div class="card-head"><div><h2>命令行预览</h2><p class="card-sub">仅预览，不会执行</p></div>
        <span class="chip chip-brand">${esc(MODE_TEXT[res.mode] || res.mode)}</span></div>
      <div class="card-body"><pre>${esc(res.cmd)}</pre>
        ${res.draft_name ? `<p class="hint">草稿名：<span class="mono">${esc(res.draft_name)}</span></p>` : ""}
        ${profs.length > 1 ? `<p class="hint">多账号顺序：${esc(profs.join(" → "))}，串行导出 ${profs.length} 份成品。</p>` : ""}
      </div></section>`;
  }

  function previewError(err) {
    const c = (err && err.contract) || {};
    const where = c.job_index != null && c.job_index >= 0
      ? `第 ${Number(c.job_index) + 1} 张剧卡${c.field ? ` · ${c.field}` : ""}`
      : (c.field || "批次参数");
    return `<section class="card contract-error"><div class="card-head"><h2>批次检查未通过</h2><span class="chip chip-warn">${esc(c.code || "参数错误")}</span></div>
      <div class="card-body"><div class="notice danger"><b>${esc(where)}</b>：${esc(err.message || err)}</div>
      <p class="hint">已定位并展开对应剧卡；修正后请重新检查。存在错误时不会启动批次。</p></div></section>`;
  }

  // ── 归档清理页 ─────────────────────────────────────────────────
  function archiveEligible(m, action) {
    if (!m) return false;
    const draft = String(m.draft || "").toLowerCase();
    if (draft.indexOf("ui_pipeline_") === 0) return false;
    if (m.archive_ready === false && m.has_residue === false) return false;
    // 纯归档只搬剧集目录，与成品是否完整无关（失败的剧也要能归档）；
    // 归档并清理 / 彻底清理才按「是否有残留」判定候选资格。
    if (action === "archive") return true;
    return m.has_residue !== false;
  }

  function archive(state) {
    const all = state.manifests || [];
    // 两个归档动作语义不同（2026-12-05 确认），不要合并：
    //   archive       纯归档：只迁剧集目录 + 回写清单/job 状态，产物一律不动
    //   archive_clean 归档并清理：删成品/草稿/中间产物，再迁剧集目录
    const arcAction = ["archive", "archive_clean", "clean"].includes(state.archiveAction)
      ? state.archiveAction : "archive";
    const q = String(state.archQuery || "").trim().toLowerCase();
    const candidates = all.filter(function (m) {
      const draft = String(m.draft || "").toLowerCase();
      return draft.indexOf("ui_pipeline_") !== 0
        && !(m.archive_ready === false && m.has_residue === false);
    });
    const eligible = candidates.filter(function (m) { return archiveEligible(m, arcAction); });
    const suppressedCount = all.length - candidates.length;
    const hiddenCount = candidates.length - eligible.length;
    const actionDesc = {
      archive: "纯归档：只把剧集目录整体迁移到归档目录（源视频、cover_job 随目录走，"
        + "原位置不留副本），并回写清单与 job 状态；本地成品、剪映草稿、中间产物一律不动。",
      archive_clean: "归档并清理 = 删除该剧全部成品（mp4/封面/progress）+ 剪映草稿 + 中间产物，"
        + "然后把剧集目录整体迁移到归档目录；成品不保留在归档里，删除不可撤销。"
        + "只想迁目录不删产物请用「纯归档」；只想删产物不动目录请用「清理」。",
      clean: "清理会删除成品与中间产物，不可撤销；勾选只清中间产物时保留成品。成品不完整（缺 mp4/progress）时按残留一并清理，不中止。"
    }[arcAction];
    const list = q
      ? eligible.filter(function (m) { return String(m.draft || "").toLowerCase().indexOf(q) >= 0; })
      : eligible;
    const sel = state.archiveDrafts || [];
    function versChips(m) {
      const v = m.versions || {};
      const ks = Object.keys(v);
      if (!ks.length) return `<span class="chip chip-quiet">待处理</span>`;
      return ks.map(function (k) {
        const st = (v[k] || {}).state || "";
        const tone = st === "archived" ? "ok" : st === "cleaned" ? "fail" : "warn";
        return `<span class="chip chip-${tone}">${esc(k)}=${esc(st || "未处理")}</span>`;
      }).join("");
    }

    return `
    <div class="page-head">
      <div><h1>归档 / 清理</h1><p>先出计划，确认后才执行；纯归档只迁剧集目录，归档并清理才会删除成品、草稿与中间产物</p></div>
      <div class="head-actions">
        <button type="button" class="btn btn-secondary btn-sm" id="btn-reload-manifests">${ICON.refresh}<span>刷新清单</span></button>
      </div>
    </div>
    <div class="grid-2">
      <section class="card">
        <div class="card-head"><h2>生成计划</h2><span class="card-sub">dry-run</span></div>
        <div class="card-body">
          ${all.length ? "" : `<div class="notice warn">清单目录为空：pipeline/_stream_manifests 下没有记录。
            <button type="button" class="btn btn-secondary btn-sm notice-action" data-goto-page="run">去提交任务</button></div>`}
          ${all.length ? `<div class="filter-bar">
            <input type="search" id="f-arc-q" placeholder="筛选草稿名"
                   value="${esc(state.archQuery || "")}" aria-label="筛选草稿">
            <span class="hint">共 ${all.length} 个 · 显示 ${list.length} 个</span>
          </div>` : ""}
          <div class="field">
            <label>选择草稿 <em class="req">*</em> <span class="hint">已选 ${sel.length} 部 · 可多选</span></label>
            ${suppressedCount ? `<div class="notice info arc-hidden-note"><span>已默认隐藏 ${suppressedCount} 个内部自检测试项、无实际产物或只剩归档成品的台账。</span></div>` : ""}
            ${hiddenCount ? `<div class="notice info arc-hidden-note"><span>已隐藏 ${hiddenCount} 个当前动作无需处理的草稿。</span><button type="button" class="btn btn-secondary btn-sm notice-action" data-goto-manual-history>查看归档 / 清理记录</button></div>` : ""}
            ${all.length ? `<div class="arc-pick">
              <div class="arc-pick-bar">
                <button type="button" class="btn btn-secondary btn-sm" id="arc-sel-all">全选</button>
                <button type="button" class="btn btn-secondary btn-sm" id="arc-sel-none">清空</button>
                <span class="hint">显示 ${list.length} / ${eligible.length} · 已选 ${sel.length}</span>
              </div>
              <div class="arc-list">
                ${list.length ? list.map(function (m) {
                  const checked = sel.indexOf(m.draft) >= 0 ? " checked" : "";
                  return `<label class="arc-row${checked ? " is-on" : ""}">
                    <input type="checkbox" data-arc-draft="${esc(m.draft)}"${checked}>
                    <span class="arc-name" title="${esc(m.draft)}">${esc(m.draft)}</span>
                    <span class="arc-vers">${versChips(m)}</span>
                  </label>`;
                }).join("") : `<div class="hint p-12">没有匹配的草稿</div>`}
              </div>
            </div>` : `<div class="hint">清单为空</div>`}
          </div>
          <div class="field">
            <div class="arc-action-head">
              <label class="field-label">动作</label>
              <span class="hint">先出 dry-run 计划，确认后才执行；保留项会区分「仍被草稿引用」与「安全规则禁止删除」。</span>
            </div>
            <div class="seg">
              <label><input type="radio" name="arc-action" value="archive"${arcAction === "archive" ? " checked" : ""}>纯归档</label>
              <label><input type="radio" name="arc-action" value="archive_clean"${arcAction === "archive_clean" ? " checked" : ""}>归档并清理</label>
              <label><input type="radio" name="arc-action" value="clean"${arcAction === "clean" ? " checked" : ""}>清理</label>
            </div>
            <p class="hint arc-action-desc${arcAction === "clean" ? " hint-danger" : ""}">${arcAction === "clean" ? "⚠ " : ""}${esc(actionDesc)}</p>
          </div>
          ${arcAction === "clean" ? `
          <div class="field">
            <div class="hint mb-6">清理范围（强度从高到低）</div>
            ${[["all", "连成品清理", "删除全部产物：成品 + 中间产物 + 剪映草稿"],
               ["drafts", "连草稿清理", "删除中间产物 + 剪映草稿，保留成品"],
               ["inter", "普通清理", "只删除中间产物，成品与草稿都保留"]
              ].map(function (o) {
                const cur = state.archiveScope || "inter";
                return `<label class="switch-row">
                  <input type="radio" name="arc-scope" value="${o[0]}"${cur === o[0] ? " checked" : ""}>
                  <span><b>${o[1]}</b>：${o[2]}</span>
                </label>`;
              }).join("")}
          </div>` : ""}
          <div class="actions">
            <button type="button" class="btn btn-primary" id="btn-plan"${sel.length ? "" : " disabled"}>${ICON.archive}<span>生成计划（已选 ${sel.length} 部）</span></button>
          </div>
        </div>
      </section>

      <section class="card">
        <div class="card-head"><h2>执行计划</h2><span class="card-sub">删什么 / 搬什么 / 保留什么</span></div>
        <div class="card-body">
          <div id="plan-area">
            ${empty("archive", "还没有计划", "选择草稿与动作后点「生成计划」，这里会按待删除、待搬运、保留分组列出。")}
          </div>
        </div>
      </section>
    </div>`;
  }

  function planBlock(res, awaiting) {
    if (res.error) return `<div class="errbox">${esc(res.error)}</div>`;
    if (Array.isArray(res.drafts) && res.drafts.length > 1) return batchPlanBlock(res, awaiting);
    const p = res.plan || {};
    const action = res.action;
    const includeDrafts = !!res.include_drafts;

    function itemRow(it, cls) {
      const meta = it.meta || {};
      const dep = (meta.depends_on && meta.depends_on.length)
        ? `<div class="plan-note">需在草稿删除成功后执行；任一依赖草稿未删成功则跳过该目录</div>`
        : "";
      return `<div class="plan-item ${cls || ""}">
        <span><b>${esc(it.label)}</b>：${esc(it.detail)}</span>
        ${it.size ? `<span class="sz">${esc(it.size)}</span>` : ""}
        ${dep}</div>`;
    }

    function group(title, arr, cls) {
      if (!arr || !arr.length) return "";
      return `<div class="plan-group"><h4>${esc(title)}（${arr.length}）</h4>` +
        arr.map(function (it) { return itemRow(it, cls); }).join("") + `</div>`;
    }

    function refRows(it) {
      const meta = it.meta || {};
      const refs = meta.referencers || [];
      if (!refs.length) return "";
      const rows = refs.map(function (r) {
        const dis = (r.selectable && includeDrafts) ? "" : " disabled";
        const why = r.reason ? `（${esc(r.reason)}）` : "";
        return `<label class="switch-row">
          <input type="checkbox" data-extra-draft="${esc(r.draft)}"${dis}>
          <span>${esc(r.draft)}${why}</span></label>`;
      }).join("");
      const cta = includeDrafts
        ? `<button type="button" class="btn btn-secondary btn-sm" id="btn-plan-extra">${ICON.refresh}<span>重新生成计划（含所选引用者）</span></button>`
        : `<div class="plan-note">勾选“连同剪映草稿一起删除”后，可把可核验的引用者加入同一计划一起清理。</div>`;
      return `<div class="plan-refs">
        ${rows}${cta}</div>`;
    }

    const keepReferenced = (p.keep || []).filter(function (it) {
      return it.meta && (it.meta.referencers || []).length;
    });
    const keepOther = (p.keep || []).filter(function (it) {
      return !(it.meta && (it.meta.referencers || []).length);
    });
    const blockedProtect = (p.blocked || []).filter(function (it) {
      return it.type === "受保护";
    });
    const blockedOther = (p.blocked || []).filter(function (it) {
      return it.type !== "受保护";
    });

    const steps = p.steps || [];
    const stepLine = steps.length
      ? steps.map(function (s) {
          return `<span class="tag quiet">${s.index}/${s.total} ${esc(s.name === "archive" ? "归档" : "清理")}</span>`;
        }).join(" → ")
      : "";
    const moveTitle = action === "clean" ? "待搬运" : "待迁移（剧集目录整体入归档池）";
    const deleteTitle = action === "clean" ? "待删除" : "待清理";

    return `
      <div class="notice info">这是 dry-run 计划，磁盘未发生任何变化；确认后才会执行。</div>
      ${stepLine ? `<p class="hint">执行步骤：${stepLine}</p>` : ""}
      ${includeDrafts ? `<div class="notice danger"><b>本计划已开启「连同剪映草稿一起删除」。</b>执行前请逐项核对待删除列表。</div>` : ""}
      <p class="hint mono wrap-any">${esc(res.cmd)}</p>
      ${group(moveTitle, p.move, "move")}
      ${group(deleteTitle, p.delete, "delete")}
      ${keepReferenced.length ? `<div class="plan-group"><h4>保留 · 仍被草稿引用（${keepReferenced.length}）</h4>
        ${keepReferenced.map(function (it) { return itemRow(it, "keep") + refRows(it); }).join("")}</div>` : ""}
      ${group("保留 · 安全规则禁止删除", blockedProtect, "keep")}
      ${group("保留 · 其他", keepOther, "keep")}
      ${group("阻断 / 冲突 / 错误", blockedOther, "delete")}
      ${group("跳过 / 告警", p.skip)}
      ${p.notes && p.notes.length ? `<p class="hint">${esc(p.notes.join("；"))}</p>` : ""}
      ${p.total ? `<p class="hint"><b>${esc(p.total)}</b></p>` : ""}
      ${awaiting ? `<div class="notice danger">
        <b>此操作会真实移动 / 删除文件，且不可撤销。</b>再次点击下方按钮立即执行。</div>` : ""}
      <div class="actions">
        <button type="button" class="btn ${awaiting ? "btn-danger" : "btn-danger-ghost"}" id="btn-execute"
          data-token="${esc(res.token)}" data-awaited="${awaiting ? "1" : "0"}">
          ${ICON.check}<span>${awaiting ? "确认执行（立即生效）" : "确认执行"}</span></button>
      </div>`;
  }

  function miniPlan(p) {
    if (!p) return "";
    function rows(arr, cls) {
      return (arr || []).map(function (it) {
        return `<div class="plan-item ${cls || ""}"><span><b>${esc(it.label)}</b>：${esc(it.detail)}</span>${it.size ? `<span class="sz">${esc(it.size)}</span>` : ""}</div>`;
      }).join("");
    }
    let out = "";
    if ((p.move || []).length) out += `<div class="plan-group"><h4>待搬运（${p.move.length}）</h4>${rows(p.move, "move")}</div>`;
    if ((p.delete || []).length) out += `<div class="plan-group"><h4>待删除（${p.delete.length}）</h4>${rows(p.delete, "delete")}</div>`;
    if ((p.blocked || []).length) out += `<div class="plan-group"><h4>阻断（${p.blocked.length}）</h4>${rows(p.blocked, "keep")}</div>`;
    if ((p.skip || []).length) out += `<div class="plan-group"><h4>跳过（${p.skip.length}）</h4>${rows(p.skip, "")}</div>`;
    if ((p.keep || []).length) out += `<div class="plan-group"><h4>保留（${p.keep.length}）</h4>${rows(p.keep, "keep")}</div>`;
    return out;
  }

  function batchPlanBlock(res, awaiting) {
    const totals = res.totals || {};
    const per = res.per_draft || [];
    const drafts = res.drafts || [];
    const actionable = res.actionable !== false;
    const parts = [];
    parts.push(`<div class="notice info">批量计划（dry-run，磁盘未变）：共 <b>${drafts.length}</b> 部草稿；先看汇总，再展开每稿核对。</div>`);
    if (!actionable) parts.push(`<div class="notice warn">所选草稿均已处理完，无可执行内容；执行按钮已禁用。</div>`);
    parts.push(`<div class="plan-totals">` +
      `<span class="tag">待搬运 ${esc(totals.move || 0)}</span>` +
      `<span class="tag">待删除 ${esc(totals.delete || 0)}</span>` +
      `<span class="tag">阻断 ${esc(totals.blocked || 0)}</span>` +
      `<span class="tag">跳过 ${esc(totals.skip || 0)}</span></div>`);
    const body = per.map(function (pd, i) {
      const p = pd.plan || {};
      const skip = pd.skip_reason;
      const head = `<b>${i + 1}. ${esc(pd.draft)}</b>` +
        (skip ? ` <span class="tag warn">跳过：${esc(skip)}</span>` : "") +
        ` <span class="hint">搬 ${(p.move || []).length} / 删 ${(p.delete || []).length} / 阻 ${(p.blocked || []).length}</span>`;
      // 即便该稿被标记跳过（如连草稿清理因无可核验草稿路径被跳过），也要照常展示它的
      // 待删除/待搬运/阻断明细——否则「无变更项」会掩盖实际要删的成品，存在误删风险。
      const rows = miniPlan(p);
      return `<details class="pd-block"${i === 0 ? " open" : ""}><summary>${head}</summary>${rows || '<p class="hint py-8">无变更项</p>'}</details>`;
    }).join("");
    parts.push(`<div class="pd-wrap">${body}</div>`);
    if (actionable) parts.push(`<div class="actions"><button type="button" class="btn ${awaiting ? "btn-danger" : "btn-danger-ghost"}" id="btn-execute" data-token="${esc(res.token)}" data-awaited="${awaiting ? "1" : "0"}">${ICON.check}<span>${awaiting ? "确认执行（立即生效）" : "确认执行"}</span></button></div>`);
    return parts.join("");
  }

  function batchExecuteBlock(res) {
    const results = res.results || [];
    const fail = results.some(function (r) { return r.exit_code !== 0; });
    const rows = results.map(function (r, i) {
      const ok = r.exit_code === 0;
      const steps = (r.steps || []).map(function (s) {
        const name = ({ archive: "归档", clean: "清理" }[s.step] || s.step);
        return `<span class="tag ${s.exit_code === 0 ? "ok" : s.exit_code == null ? "quiet" : "fail"}">${esc(name)}:${s.exit_code == null ? "未执行" : s.exit_code}</span>`;
      }).join(" ");
      const reason = logFailureReason(r);
      const reasonLine = reason ? `<div class="hint mt-4 hint-warn">根因：${esc(reason)}</div>` : "";
      return `<div class="ex-row ${ok ? "ok" : "err"}">`
        + `<div><b>${i + 1}. ${esc(r.draft)}</b> 退出码 ${esc(r.exit_code)} ${steps}</div>`
        + reasonLine
        + `<details${ok ? "" : " open"}><summary class="hint sum-toggle">查看日志明细（缺件 / 保留 / 删除）</summary>`
        + renderLogTail(r.log_tail) + `</details>`
        + `</div>`;
    }).join("");
    const head = fail
      ? `<div class="errbox">批量执行存在失败：失败草稿已自动展开，请查看明细。归档目标已存在会整体中止（不删不搬），请先人工处理目标目录；有产物未删掉时剧集目录暂不迁移，可处理后重跑。</div>`
      : `<div class="okbox">批量执行成功</div>`;
    return head + `<div class="ex-wrap">${rows}</div>`;
  }

  function executeBlock(res) {
    if (Array.isArray(res.results) && res.results.length > 1) return batchExecuteBlock(res);
    const ok = res.exit_code === 0;
    const steps = res.steps || [];
    const stepLine = steps.length
      ? `<div class="hint mb-8">步骤结论：` + steps.map(function (s) {
          const name = ({ archive: "归档", clean: "清理" }[s.step] || s.step);
          const code = s.exit_code == null ? "未执行" : ("退出码 " + s.exit_code);
          return `<span class="tag ${s.exit_code === 0 ? "ok" : s.exit_code == null ? "quiet" : "fail"}">${esc(name)}：${esc(code)}</span>`;
        }).join(" ") + `</div>`
      : "";
    return `<div class="${ok ? "okbox" : "errbox"}">
      ${ok ? "执行成功" : `执行失败（退出码 ${esc(res.exit_code)}，详情见日志）`}</div>
      ${stepLine}
      <div class="mt-12">${renderLogTail(res.log_tail || res.log || "")}</div>`;
  }

  // ── 历史页 ─────────────────────────────────────────────────────
  function outcomeCell(r) {
    const accs = r.accounts || [];
    const drafts = r.drafts || [];
    const targets = r.schema_version === 2 ? (r.jobs || []) : (accs.length ? accs : drafts);
    if (!r.outcome || targets.length < 2) return `<span class="hint">—</span>`;
    const ok = targets.filter(function (x) {
      return x.status === "ok" || x.status === "cloned" || x.status === "succeeded";
    }).length;
    const legacy = { ok: "all_ok", fail: "all_failed" };
    const outcome = legacy[r.outcome] || r.outcome;
    const text = outcome === "stopped" ? "完成后停止" : (OUTCOME_TEXT[outcome] || outcome);
    return `<span class="tag ${OUTCOME_TONE[outcome] || "quiet"}">${ok}/${targets.length} ${esc(text)}</span>`;
  }

  // 清理结果徽标：clean_run 回写的 cleaned_* 字段决定文案与色调。
  // 三种态：成功清理 N 项（ok）/ 部分阻断（warn）/ 已检查无残留（quiet）。
  function cleanedTitle(r) {
    if (!r || !r.cleaned_at) return "";
    const n = Number(r.cleaned_count) || 0;
    const blocked = (Number(r.cleaned_blocked) || 0) + (Number(r.cleaned_failed) || 0);
    const mb = (Number(r.cleaned_freed) || 0) / 1024 / 1024;
    const parts = ["清理于 " + (fmtTs(r.cleaned_at) || r.cleaned_at)];
    if (n > 0) parts.push("释放 " + mb.toFixed(1) + " MB");
    if (blocked > 0) parts.push(blocked + " 项阻断/失败");
    if (r.cleaned_include_drafts) parts.push("连草稿清理");
    else parts.push("普通清理（不含草稿）");
    const rv = Number(r.cleaned_residual);
    if (!isNaN(rv) && rv > 0) parts.push("仍有 " + rv + " 项残留");
    return parts.join("；");
  }

  // 清理后复查的残留数：null = 旧记录没有复查结果（未知，允许再清一次）
  function cleanResidual(r) {
    const v = r.cleaned_residual;
    if (v === undefined || v === null) return null;
    const n = Number(v);
    return isNaN(n) || n < 0 ? null : n;
  }

  // 只有「连草稿清理」且复查零残留，才算彻底清理干净（收起入口、显示✅）。
  // 普通清理不含草稿：即使中间文件无残留，草稿仍在 → 不能收起「连草稿清理」入口，
  // 也不能笼统显示「已清理」让用户误以为草稿被删了。
  function isFullyCleaned(r) {
    return !!(r && r.cleaned_at) && r.cleaned_include_drafts === true && cleanResidual(r) === 0;
  }

  function cleanedChip(r) {
    if (!r || !r.cleaned_at) return "";
    const n = Number(r.cleaned_count) || 0;
    const blocked = (Number(r.cleaned_blocked) || 0) + (Number(r.cleaned_failed) || 0);
    const mb = (Number(r.cleaned_freed) || 0) / 1024 / 1024;
    const residual = cleanResidual(r);
    const withDrafts = r.cleaned_include_drafts === true;
    let tone, text, tip;
    if (!withDrafts) {
      // 普通清理：只删日志与中间文件，剪映草稿始终保留，必须如实标注口径。
      tone = residual > 0 ? "warn" : "quiet";
      text = residual > 0 ? `中间文件已清理 · 残留 ${residual}` : "中间文件已清理";
      tip = "本次为普通清理，只删除日志与中间文件；剪映草稿仍保留。"
        + (residual > 0 ? `仍有 ${residual} 项中间文件残留。` : "中间文件已无残留。")
        + "如需删除草稿，请用「连草稿清理」。";
    } else if (residual === null) {
      tone = "warn";
      text = `已清理 ${n} 项`;
      tip = `已清理 ${n} 项，释放 ${mb.toFixed(1)} MB；上次未做残留复查，可再清理一次`;
    } else if (residual > 0) {
      tone = "warn";
      text = `已清理 ${n} 项 · 残留 ${residual}`;
      const drafts = (r.cleaned_residual_drafts || []).length;
      tip = `已清理 ${n} 项，释放 ${mb.toFixed(1)} MB；仍有 ${residual} 项可清理残留`
        + (drafts ? `（含 ${drafts} 个草稿）` : "") + "，可再清理一次";
    } else if (blocked > 0) {
      tone = "warn";
      text = `部分清理 ${blocked}`;
      tip = `部分清理：${blocked} 项被阻断/失败，详见详情面板`;
    } else if (n > 0) {
      tone = "ok";
      // 状态列只有 92px，带体积的文案会溢出压到「结论」列；体积放到悬停提示里
      text = `已清理 ${n} 项`;
      tip = `已清理 ${n} 项，释放 ${mb.toFixed(1)} MB；已确认无残留`;
    } else {
      tone = "quiet";
      text = "已清理 · 无残留";
      tip = "已检查过，当前没有可清理的残留";
    }
    return `<span class="chip chip-${tone}" title="${esc(tip)}">${esc(text)}</span>`;
  }

  function accountTable(r) {
    const accs = r.accounts || [];
    if (accs.length < 2) return "";
    const body = accs.map(function (a, i) {
      const st = a.status || "pending";
      const tone = st === "ok" || st === "cloned" ? "ok"
        : st === "failed" ? "fail"
        : st === "stopped" ? "warn" : "quiet";
      return `<tr>
        <td class="num">${i + 1}</td>
        <td>${esc(a.profile)}</td>
        <td class="mono">${esc(a.draft || "-")}</td>
        <td><span class="tag ${tone}">${esc(ACCT_TEXT[st] || st)}</span></td>
        <td class="num">${esc(fmtSec(a.export_s) || "-")}</td>
        <td class="mono wrap-any">${esc(a.artifact || "-")}</td>
        <td>${esc(a.reason || "-")}</td>
      </tr>`;
    }).join("");
    return `<div class="acct-wrap">
      <div class="acct-head"><b>账号成品</b>
        <span class="tag ${OUTCOME_TONE[r.outcome] || "quiet"}">${esc(OUTCOME_TEXT[r.outcome] || "—")}</span>
      </div>
      <div class="table-wrap"><table>
        <thead><tr><th>#</th><th>账号</th><th>草稿名</th><th>状态</th><th>导出耗时</th>
          <th>成品路径</th><th>失败原因</th></tr></thead>
        <tbody>${body}</tbody></table></div>
      ${(r.cleaned_drafts || []).length
        ? `<p class="hint">已清理半成品草稿：<span class="mono">${esc(r.cleaned_drafts.join("、"))}</span></p>`
        : ""}
    </div>`;
  }

  const SOURCE_TEXT = { watcher: "watcher", manual: "手工串流" };

  // 外部任务记录：只读聚合 watcher 的 job.json 与手工串流的 _batch_state.json，
  // 不写 runs.jsonl，因此不可点击、不支持重跑。
  function externalHistory(rows, state) {
    const list = rows || [];
    const st = state || {};
    if (!list.length) {
      return `<section class="card">
        <div class="card-head"><div><h2>外部任务记录</h2>
          <p class="card-sub">watcher 自动执行 / 手工命令行串流 · 删除只隐藏控制台记录，不动源文件</p></div></div>
        <div class="card-body"><p class="hint">暂无外部任务记录：watcher 尚未执行过，或素材根下没有 cover_job/job.json。</p></div>
      </section>`;
    }
    const size = pageSizeOf(st);
    const pages = Math.max(1, Math.ceil(list.length / size));
    const page = Math.min(Math.max(1, st.externalPage || 1), pages);
    const body = list.slice((page - 1) * size, page * size).map(function (r) {
      const note = r.last_error ? ("失败原因：" + r.last_error) : (r.detail || "-");
      return `<tr>
        <td><span class="chip chip-quiet">${esc(SOURCE_TEXT[r.source] || r.source || "")}</span></td>
        <td>${esc(r.series || "-")}${r.draft
          ? `<div class="hint mono wrap-any">${esc(r.draft)}</div>` : ""}</td>
        <td class="mono">${esc(fmtTs(r.ended_at) || "-")}</td>
        <td>${badge(r.status || "")}</td>
        <td class="num">${r.percent == null ? "-" : esc(r.percent) + "%"}</td>
        <td>${esc(r.stage || "-")}</td>
        <td class="wrap-any" title="${esc(note)}">${esc(note)}</td>
        <td class="mono wrap-any">${esc(r.artifact || "-")}</td>
        <td><button type="button" class="btn btn-secondary btn-sm" data-del-ext="${esc(r.id)}"
          title="从控制台隐藏这条外部记录（不改 job.json / _batch_state.json）">删除</button></td>
      </tr>`;
    }).join("");
    return `<section class="card">
      <div class="card-head"><div><h2>外部任务记录</h2>
        <p class="card-sub">watcher 自动执行 / 手工命令行串流 · 删除只隐藏控制台记录，不动源文件</p></div>
        <span class="chip chip-quiet">${list.length} 条${
          list.length > size ? ` · 第 ${page}/${pages} 页` : ""}</span></div>
      <div class="card-body"><div class="table-wrap"><table>
        <thead><tr><th>来源</th><th>剧 / 草稿</th><th>结束时间</th><th>状态</th>
          <th>进度</th><th>阶段</th><th>说明</th><th>成品路径</th><th></th></tr></thead>
        <tbody>${body}</tbody></table></div>${pager(list.length, page, "epage", size)}</div>
    </section>`;
  }

  // 历史分页：控制台数据量小，前端分页即可（搜索/筛选先过滤再切片）
  const PAGE_SIZE_DEFAULT = 20;
  const PAGE_SIZES = [10, 20, 50, 100];

  function pageSizeOf(st) {
    const n = parseInt((st || {}).pageSize, 10);
    return PAGE_SIZES.indexOf(n) >= 0 ? n : PAGE_SIZE_DEFAULT;
  }

  function pager(total, page, attr, size) {
    if (!total) return "";
    const ps = size || PAGE_SIZE_DEFAULT;
    const pages = Math.max(1, Math.ceil(total / ps));
    const cur = Math.min(Math.max(1, page || 1), pages);
    const btn = (p, label, dis, on) =>
      `<button type="button" class="btn btn-secondary btn-sm${on ? " active" : ""}"
         data-${attr}="${p}"${dis ? " disabled" : ""}>${label}</button>`;
    let nums = "";
    const start = Math.max(1, Math.min(cur - 2, pages - 4));
    for (let p = start; p <= Math.min(pages, start + 4); p++) {
      nums += btn(p, p, false, p === cur);
    }
    const sizeSel = `<label class="pager-size">每页
      <select data-page-size="${attr}">${PAGE_SIZES.map(function (n) {
        return `<option value="${n}"${n === ps ? " selected" : ""}>${n}</option>`;
      }).join("")}</select> 条</label>`;
    return `<div class="pager">${btn(cur - 1, "上一页", cur <= 1)}${nums}
      ${btn(cur + 1, "下一页", cur >= pages)}${sizeSel}</div>`;
  }

  // 归档/清理步骤的机器状态（后端解析 [state] 行得到）
  const STEP_STATE_TEXT = {
    done: "完成", already: "已归档", planned: "仅计划",
    skipped: "跳过", conflict: "冲突", failed: "失败", missing: "缺失"
  };
  const STEP_REASON_TEXT = {
    no_source_dir: "清单无剧集目录",
    source_missing: "源目录不存在",
    source_not_under_root: "源目录不在扫描根下",
    target_exists: "归档池已有同名目录",
    clean_incomplete: "产物未删净",
    move_error: "迁移失败",
    export_lock: "导出锁被占用",
    no_archive_root: "未配置归档池",
    profile_unsupported: "不支持按版本归档",
    archive_root_in_source: "归档池在源目录内",
    pool_dir_missing: "池内目录丢失",
    not_recorded: "无清单记录",
    dry_run: "仅预演"
  };
  const MOP_STATUS = {
    ok: { tone: "ok", text: "成功" },
    partial: { tone: "warn", text: "未完成" },
    fail: { tone: "fail", text: "失败" }
  };

  // 一次执行的全部日志：批量按「草稿 (exit N)」分段
  function manualLogText(rec) {
    return ((rec && rec.results) || []).map(function (res) {
      return "=== " + (res.draft || "") + " (exit " + res.exit_code + ") ===\n"
        + (res.log_tail || "");
    }).join("\n\n");
  }

  function stepStatusOf(s) {
    return s.status || (s.exit_code == null ? "skipped"
      : s.exit_code === 0 ? "done" : "failed");
  }

  function manualHistory(rows) {
    const list = rows || [];
    const ACT = { archive: "纯归档", archive_clean: "归档并清理", clean: "清理" };
    if (!list.length) {
      return `<section class="card">
        <div class="card-head"><div><h2 id="manual-history">归档 / 清理记录</h2>
          <p class="card-sub">仅记录 Console 真实执行；dry-run、watcher 与命令行处理不写入</p></div></div>
        <div class="card-body"><p class="hint">暂无记录：在「归档 / 清理」页真实执行后会出现在这里。</p></div>
      </section>`;
    }
    const body = list.map(function (r, i) {
      const status = r.status || (r.exit_code === 0 ? "ok" : "fail");
      const ok = status === "ok";
      const badge = MOP_STATUS[status] || MOP_STATUS.fail;
      const logTail = manualLogText(r);
      const isBatch = Array.isArray(r.drafts) && r.drafts.length > 1;
      const drafts = r.drafts || (r.draft ? [r.draft] : []);
      const stepTag = function (s) {
        const name = ({ archive: "归档", clean: "清理" }[s.step] || s.step);
        const st = stepStatusOf(s);
        const tone = (st === "done" || st === "already") ? "ok"
          : st === "planned" ? "quiet"
            : st === "skipped" ? "warn" : "fail";
        const why = STEP_REASON_TEXT[s.reason] || "";
        const label = (STEP_STATE_TEXT[st] || st) + (why ? "·" + why : "");
        const tip = s.detail ? ` title="${esc(s.detail)}"` : "";
        return `<span class="tag ${tone}"${tip}>${esc(name)}:${esc(label)}</span>`;
      };
      const steps = isBatch
        ? `<div class="mop-steps">${(r.results || []).map(function (res) {
            return `<div class="mop-step-line"><span class="mop-step-draft mono">${esc(res.draft)}</span>`
              + (res.steps || []).map(stepTag).join(" ")
              + `</div>`;
          }).join("")}</div>`
        : (r.steps || []).map(stepTag).join(" ");
      const opts = [];
      // 三档清理范围：all 连成品 / drafts 连草稿 / inter 只中间
      if (!r.intermediates_only && r.include_drafts) opts.push("连成品清理");
      else if (r.intermediates_only && r.include_drafts) opts.push("连草稿清理");
      else if (r.intermediates_only) opts.push("普通清理（只中间产物）");
      if ((r.extra_drafts || []).length) opts.push("含引用者 " + r.extra_drafts.length);
      const draftCell = isBatch
        ? `<details><summary>批量 · ${drafts.length} 部</summary><div class="hint mono py-6">${drafts.map(esc).join("<br>")}</div></details>`
        : esc(r.draft || "-");
      // 归档未做成时，按钮语义是「补归档」而不是笼统的重新执行
      const firstSteps = ((r.results || [])[0] || {}).steps || r.steps || [];
      const arc = firstSteps.filter(function (s) { return s.step === "archive"; })[0];
      const arcPending = !!arc
        && ["done", "already", "planned"].indexOf(stepStatusOf(arc)) < 0;
      const reason = bestFailureReason(r, { log_tail: logTail });
      return `<tr class="mop-row">
        <td class="mono">${esc(fmtTs(r.ts) || r.ts || "")}</td>
        <td>${draftCell}</td>
        <td>${esc(ACT[r.action] || r.action || "-")}</td>
        <td><span class="tag ${badge.tone}">${badge.text}</span></td>
        <td>${steps || '<span class="hint">-</span>'}</td>
        <td>${opts.length ? opts.map(function (o) { return `<span class="chip chip-quiet">${esc(o)}</span>`; }).join(" ") : '<span class="hint">-</span>'}</td>
        <td><button type="button" class="btn btn-secondary btn-sm" data-mop-log="${i}"
          data-mop-log-label="${ok ? "查看日志" : "查看日志 / 失败原因"}"
          aria-expanded="false" aria-controls="mop-log-${i}">${ok ? "查看日志" : "查看日志 / 失败原因"}</button></td>
        <td><button type="button" class="btn btn-secondary btn-sm" data-rerun-manual-op="${esc(r.id)}"
          title="${arcPending ? "归档没有完成：重新生成计划并补做归档（已完成的清理不会重复删）"
            : ok ? "该任务已成功，无需重新执行"
              : "用本次相同参数跳转到「归档/清理」页并生成计划，确认后重新执行"}">${arcPending ? "补归档" : "重新执行"}</button>
          <button type="button" class="btn btn-secondary btn-sm" data-del-manual-op="${esc(r.id)}"
          title="删除这条记录（只删记录，不影响已导出的成品与日志）">删除</button></td>
      </tr>
      <tr class="mop-detail" id="mop-log-${i}" data-mop-detail="${i}" hidden><td colspan="8">
        <div class="mop-log-head">
          <span class="mop-log-title">${ok ? "执行日志" : "失败原因与完整日志"}</span>
          ${reason ? `<span class="mop-log-err mono">${esc(reason)}</span>` : ""}
          <span class="hint">${logTail.length} 字符</span>
          <button type="button" class="btn btn-secondary btn-sm" data-copy-mop-log="${i}">复制日志</button>
        </div>
        <div class="mop-log-body" data-mop-log-body="${i}"></div>
      </td></tr>`;
    }).join("");
    return `<section class="card">
      <div class="card-head"><div><h2 id="manual-history">归档 / 清理记录</h2>
        <p class="card-sub">仅记录 Console 真实执行；dry-run、watcher 与命令行处理不写入</p></div>
        <button type="button" class="btn btn-secondary btn-sm" data-del-manual-op="__all__"
          title="清空全部归档/清理记录（只删记录，不影响成品与日志）">清空记录</button></div>
      <div class="card-body"><div class="table-wrap"><table>
        <thead><tr><th>时间</th><th>草稿</th><th>动作</th><th>状态</th><th>步骤结论</th><th>选项</th><th>日志 / 失败原因</th><th>操作</th></tr></thead>
        <tbody>${body}</tbody></table></div></div>
    </section>`;
  }

  function batchHistoryList(r) {
    if (r.schema_version !== 2) return "";
    const jobs = r.jobs || [];
    return `<details class="batch-history-fold"><summary>展开 ${jobs.length} 部子任务</summary>
      <div class="batch-history-children">${jobs.map((j, i) => `<div class="batch-history-child">
        <span class="mono">${String(j.sequence || i + 1).padStart(2, "0")}</span><span>${esc(baseName(j.series_dir))}</span>${badge(j.status || "queued")}
        ${j.draft_name ? `<span class="hint mono">${esc(j.draft_name)}</span>` : ""}</div>`).join("")}</div></details>`;
  }

  function history(state) {
    const all = state.history || [];
    // 接口失败时三张列表已被一起清空，这里给明确的失败态 + 重试，不能伪装成「暂无记录」
    const loadErr = String(state.historyError || "");
    const q = String(state.historyQuery || "").trim().toLowerCase();
    const st = state.historyStatus || "all";
    const list = all.filter(function (r) {
      if (st !== "all" && r.status !== st) return false;
      if (!q) return true;
      return [r.id, r.series_dir, r.mode, r.status, r.stage && r.stage.label,
        ...(r.jobs || []).map((j) => `${j.title || ""} ${j.series_dir || ""} ${j.draft_name || ""}`)]
        .filter(Boolean).join(" ").toLowerCase().indexOf(q) >= 0;
    });
    const size = pageSizeOf(state);
    const pages = Math.max(1, Math.ceil(list.length / size));
    const page = Math.min(Math.max(1, state.historyPage || 1), pages);
    // v2 批次：每个子任务单独一行，行首标注所属批次与序号，不再折叠合并
    function childRow(r, j, i) {
      const draft = j.draft_name || "";
      const seriesTitle = (j.series_dir || "").split(/[\\/]/).filter(Boolean).pop() || "";
      const versions = (j.params && j.params.profiles) || [];
      const targets = exportTargets(j);
      const exportMenu = targets.length === 1
        ? `<button type="button" class="btn btn-secondary btn-sm" data-export-only="${esc(r.id)}"
            data-draft="${esc(targets[0].draft)}" data-profile="${esc(targets[0].profile || "")}"
            title="对这部子任务的草稿执行仅导出">仅导出</button>`
        : targets.length
          ? `<details class="row-menu-wrap"><summary class="btn btn-secondary btn-sm" title="仅导出（可选目标）">仅导出 ▾</summary>
              <div class="row-menu">${targets.map(function (t) {
                const label = t.profile ? "仅导出 · " + esc(t.profile) : "仅导出";
                return `<button type="button" class="btn btn-secondary btn-sm" data-export-only="${esc(r.id)}"
                    data-draft="${esc(t.draft)}" data-profile="${esc(t.profile || "")}">${label}</button>`;
              }).join("")}</div></details>`
          : "";
      const failed = j.status === "failed" || j.status === "stopped";
      const reason = failed ? failureReason(j) : "";
      const reasonShort = reason.length > 56 ? reason.slice(0, 56) + "…" : reason;
      const concl = j.outcome ? outcomeCell(j)
        : `<span class="hint">${j.status === "succeeded" ? "全部成功"
          : j.status === "failed" ? "失败"
          : j.status === "stopped" ? "已停止" : "—"}</span>`;
      // 子任务清理：只清该子账本，后端按 job_id 定位（父记录里的 jobs[]）。
      // 成功/失败/停止的子任务都可清理，只有进行中不可清；彻底清理后收起入口。
      const cleanable = j.status !== "running" && j.status !== "queued";
      // 清理菜单：草稿/中间未清时给「普通/连草稿」；只要有草稿名就给「连成品清理」跳转
      // （跳归档/清理页复用 dry-run 确认流程）。草稿已清但成品还在时，菜单只剩「连成品清理」。
      const cleanMenu = cleanable && (!isFullyCleaned(j) || draft)
        ? `<details class="row-menu-wrap"><summary class="btn btn-secondary btn-sm" title="清理该子任务（可选范围）">清理 ▾</summary>
            <div class="row-menu">
              ${!isFullyCleaned(j) ? `
              <button type="button" class="btn btn-secondary btn-sm" data-clean-run="${esc(r.id)}" data-job="${esc(j.id)}"
                title="清理该子任务的 Console 日志与可安全删除的中间文件（保留成品、状态和草稿）">普通清理</button>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-clean-drafts="${esc(r.id)}" data-job="${esc(j.id)}"
                title="仅删除账本明确归属于该子任务的剪映草稿；成品 mp4 始终保留。活动、共享引用或归属异常会阻断">连草稿清理·保成品</button>` : ""}
              ${draft ? `<button type="button" class="btn btn-danger-ghost btn-sm" data-goto-archive-clean="${esc(draft)}"
                title="跳转到「归档/清理」页，预选该剧并选中「清理」（连成品 mp4 一起删，不可撤销）。先出 dry-run 计划，你确认后才执行">连成品清理…</button>` : ""}
            </div></details>`
        : "";
      const cleanDone = isFullyCleaned(j)
        ? `<span class="clean-done" title="${esc(cleanedTitle(j))}">✅ 已清理</span>` : "";
      const cleaned = cleanedChip(j);
      // 子任务行显示「主任务 ID + 子任务 job id」两个完整 ID
      const parentId = String(r.id);
      const childJobId = String(j.id || (parentId + "-j" + String(j.sequence || i + 1).padStart(2, "0")));
      return `<tr class="clickable batch-child-row" data-run="${esc(r.id)}" data-child="${esc(j.id)}">
        <td class="mono cell-clip" title="主任务 ${esc(parentId)}\n子任务 ${esc(childJobId)}">
          <div class="batch-id"><span class="batch-id-parent">${esc(parentId)}</span><span class="batch-id-child">${esc(childJobId)}</span></div></td>
        <td class="mono cell-clip" title="${esc(fmtTs(j.started_at || j.queued_at) || "")}">${esc(fmtTs(j.started_at || j.queued_at) || "")}</td>
        <td>${esc(MODE_TEXT[r.mode] || r.mode)}</td>
        <td><span class="chip chip-brand">子任务 · ${versions.length || 1} 版</span></td>
        <td>${versions.length ? esc(versions.join("、")) : '<span class="hint">默认组</span>'}</td>
        <td><div class="history-title" title="${esc(seriesTitle)}">${esc(seriesTitle || "-")}</div>
          ${draft ? `<div class="history-sub" title="${esc(draft)}">${esc(draft)}</div>` : ""}</td>
        <td>${badge(j.status || "queued")}${cleaned ? `<div class="history-sub clean-sub">${cleaned}</div>` : ""}</td>
        <td>${concl}</td>
        <td class="${reason ? "cell-fail" : "cell-clip"}" title="${esc(reason || (j.stage ? j.stage.label : ""))}">${esc(j.stage ? j.stage.label : "-")}${reason ? `<div class="history-sub err" title="${esc(reason)}">失败原因：${esc(reasonShort)}</div>` : ""}</td>
        <td class="history-operation-cell"><div class="history-actions">${failed ? `<button type="button" class="btn btn-secondary btn-sm"
            data-rerun-run="${esc(parentId)}" data-rerun-scope="failed" data-rerun-job="${esc(childJobId)}"
            title="用本条相同配置重新执行该子任务（同批次其它子任务不动）">重新执行</button>` : ""}${cleanDone}${cleanMenu}${exportMenu}
          <button type="button" class="btn btn-secondary btn-sm" data-del-run="${esc(r.id)}"
            title="删除整个批次记录">删除</button></div></td>
      </tr>`;
    }

    const rows = list.slice((page - 1) * size, page * size).map(function (r) {
      if (r.schema_version === 2 && (r.jobs || []).length) {
        return r.jobs.map(function (j, i) { return childRow(r, j, i); }).join("");
      }
      const draft = r.draft_name || (r.params && r.params.draft_name) || "";
      const seriesTitle = (r.series_dir || "").split(/[\\/]/).filter(Boolean).pop() || "";
      const draftLabel = draft + ((r.drafts || []).length > 1 ? ` 等 ${r.drafts.length} 稿` : "");
      const primaryTitle = r.schema_version === 2
        ? `多剧批次 · ${(r.jobs || []).length} 部` : (seriesTitle || draftLabel || "-");
      const secondaryTitle = r.schema_version === 2
        ? (r.rerun_of ? `重跑自 ${r.rerun_of}` : "按子任务序号串行")
        : (seriesTitle && draftLabel ? draftLabel : "");
      const targets = exportTargets(r);
      const exportMenu = targets.length === 1
        ? `<button type="button" class="btn btn-secondary btn-sm" data-export-only="${esc(r.id)}"
            data-draft="${esc(targets[0].draft)}" data-profile="${esc(targets[0].profile || "")}"
            title="${esc(targets[0].profile ? `按预设 ${targets[0].profile} 重建克隆后导出` : `对草稿 ${targets[0].draft} 执行仅导出`)}">仅导出</button>`
        : targets.length
          ? `<details class="row-menu-wrap"><summary class="btn btn-secondary btn-sm" title="仅导出（可选目标）">仅导出 ▾</summary>
              <div class="row-menu">${targets.map(function (t) {
                const label = t.profile ? "仅导出 · " + esc(t.profile) : "仅导出";
                const title = t.profile
                  ? `按预设 ${t.profile} 重建克隆后导出`
                  : `对草稿 ${t.draft} 执行仅导出`;
                return `<button type="button" class="btn btn-secondary btn-sm" data-export-only="${esc(r.id)}"
                    data-draft="${esc(t.draft)}" data-profile="${esc(t.profile || "")}"
                    title="${esc(title)}">${label}</button>`;
              }).join("")}</div></details>`
          : "";
      // 清理入口：已结束（成功/失败/停止）都可清理，进行中不给入口。
      // 草稿/中间未清时给「普通/连草稿」；只要有草稿名就给「连成品清理」跳转（复用归档页 dry-run 确认）。
      const cleanableV1 = r.status !== "running" && r.status !== "queued";
      const cleanMenu = cleanableV1 && (!isFullyCleaned(r) || draft)
        ? `<details class="row-menu-wrap"><summary class="btn btn-secondary btn-sm" title="清理（可选范围）">清理 ▾</summary>
            <div class="row-menu">
              ${!isFullyCleaned(r) ? `
              <button type="button" class="btn btn-secondary btn-sm" data-clean-run="${esc(r.id)}"
                title="清理 Console 日志与可安全删除的中间文件（保留成品、状态和草稿）">普通清理</button>
              <button type="button" class="btn btn-danger-ghost btn-sm" data-clean-drafts="${esc(r.id)}"
                title="仅删除账本明确归属于此任务的剪映草稿；成品 mp4 始终保留。活动、共享引用或归属异常会阻断">连草稿清理·保成品</button>` : ""}
              ${draft ? `<button type="button" class="btn btn-danger-ghost btn-sm" data-goto-archive-clean="${esc(draft)}"
                title="跳转到「归档/清理」页，预选该剧并选中「清理」（连成品 mp4 一起删，不可撤销）。先出 dry-run 计划，你确认后才执行">连成品清理…</button>` : ""}
            </div></details>`
        : "";
      const failedV1 = r.status === "failed" || r.status === "stopped";
      const failedReason = failedV1 ? failureReason(r) : "";
      const cleaned = cleanedChip(r);
      const stageTitle = failedReason || (r.stage ? r.stage.label : "-");
      return `<tr class="clickable" data-run="${esc(r.id)}">
        <td class="mono cell-clip" title="${esc(r.id)}">${esc(r.id)}</td>
        <td class="mono cell-clip" title="${esc(fmtTs(r.started_at || r.queued_at) || "")}">${esc(fmtTs(r.started_at || r.queued_at) || "")}</td>
        <td>${esc(MODE_TEXT[r.mode] || r.mode)}</td>
        <td>${runTypeTag(r)}</td>
        <td>${presetCell(r)}</td>
        <td><div class="history-title" title="${esc(primaryTitle)}">${esc(primaryTitle)}</div>${secondaryTitle ? `<div class="history-sub" title="${esc(secondaryTitle)}">${esc(secondaryTitle)}</div>` : ""}${batchHistoryList(r)}</td>
        <td>${badge(r.status || "")}${cleaned ? `<div class="history-sub clean-sub">${cleaned}</div>` : ""}</td>
        <td>${outcomeCell(r)}</td>
        <td class="${failedReason ? "cell-fail" : "cell-clip"}" title="${esc(stageTitle)}">${esc(r.stage ? r.stage.label : "-")}${failedReason ? `<div class="history-sub err" title="${esc(failedReason)}">失败原因：${esc(failedReason.length > 56 ? failedReason.slice(0, 56) + "…" : failedReason)}</div>` : ""}</td>
        <td class="history-operation-cell" data-stop><div class="history-actions">${failedV1 ? `<button type="button" class="btn btn-secondary btn-sm"
            data-rerun-run="${esc(r.id)}" data-rerun-scope="all"
            title="按本次相同配置参数重新执行">重新执行</button>` : ""}${isFullyCleaned(r) ? `<span class="clean-done" title="${esc(cleanedTitle(r))}">✅ 已清理</span>` : ""}${cleanMenu}${exportMenu}
          <button type="button" class="btn btn-secondary btn-sm" data-del-run="${esc(r.id)}"
            title="删除这条历史记录（不影响已导出的成品与日志）">删除</button></div></td>
      </tr>`;
    }).join("");

    const statusOpts = [["all", "全部状态"], ["running", "运行中"], ["queued", "等待执行"],
      ["succeeded", "成功"], ["failed", "失败"], ["stopped", "已停止"]]
      .map(function (p) {
        return `<option value="${p[0]}"${st === p[0] ? " selected" : ""}>${p[1]}</option>`;
      }).join("");
    const externalCount = (state.externalHistory || []).length;
    const manualCount = (state.manualHistory || []).length;
    const totalCount = all.length + externalCount + manualCount;

    const activeTab = ["console", "external", "manual"].indexOf(state.historyTab) >= 0
      ? state.historyTab : "console";
    function tab(name, label, count) {
      const active = activeTab === name;
      return `<button type="button" class="env-tab history-tab${active ? " active" : ""}"
        id="history-tab-${name}" data-history-tab="${name}" role="tab"
        aria-selected="${active ? "true" : "false"}" aria-controls="history-panel-${name}"
        tabindex="${active ? "0" : "-1"}">${label}<span class="history-tab-count">${count}</span></button>`;
    }
    function panel(name, content) {
      return `<div class="env-tab-panel history-panel" id="history-panel-${name}"
        role="tabpanel" aria-labelledby="history-tab-${name}"${activeTab === name ? "" : " hidden"}>${content}</div>`;
    }
    const consolePanel = `<section class="card">
      <div class="card-body">
        ${all.length ? `<div class="filter-bar">
          <input type="search" id="f-history-q" placeholder="搜索运行 ID / 剧目录 / 链路"
                 value="${esc(state.historyQuery || "")}" aria-label="搜索历史记录">
          <select id="f-history-status" aria-label="按状态筛选">${statusOpts}</select>
          <span class="hint">Console ${all.length} 条 · 筛选后 ${list.length} 条${
            list.length > size ? ` · 第 ${page}/${pages} 页` : ""} · 拖动表头右缘可调列宽</span>
        </div>` : ""}
        ${rows ? `<div class="table-wrap"><table class="history-table">
          <colgroup>
            <col><col><col><col><col><col><col><col><col><col>
          </colgroup>
          <thead><tr><th>运行 ID</th><th>开始时间</th><th>链路</th><th>类型</th><th>预设</th>
          <th>剧 / 草稿</th><th>状态</th><th>结论</th><th>阶段</th><th>操作</th></tr></thead>
          <tbody>${rows}</tbody></table></div>${pager(list.length, page, "hpage", size)}`
        : (loadErr
          ? `<div class="empty"><b>历史记录加载失败</b><span>${esc(loadErr)}</span>
              <span class="hint">Console 后端可能未启动；启动后点「重试」即可恢复，记录本身不会丢。</span>
              <button type="button" class="btn btn-secondary btn-sm" id="btn-retry-history">重试</button></div>`
          : (all.length
          ? `<div class="empty"><b>没有符合条件的记录</b><span>换个关键词或把状态切回「全部状态」。</span></div>`
          : empty("clock", "暂无 Console 运行记录",
            "只有从 Console 提交的任务才写入 runs.jsonl；watcher 自动执行与手工命令行串流见「外部任务」页签。",
            { label: "去提交任务", page: "run" })))}
      </div>
    </section><div id="history-detail"></div>`;

    return `
    <div class="page-head">
      <div><h1>历史记录</h1>
        <p>落盘：${esc((state.config && state.config.runs_file) || "pipeline_ui/_console/runs.jsonl")}</p></div>
      <div class="head-actions">
        <span class="chip chip-quiet" title="Console ${all.length} 条，外部任务 ${externalCount} 条，归档/清理 ${manualCount} 条">任务总数 ${totalCount} 条</span>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-purge-history"
          title="删除 30 天前的日志/截图/工作目录，90 天前的任务记录；运行中或排队中的任务不会动">清理过期数据</button>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-reload-history">${ICON.refresh}<span>刷新</span></button>
      </div>
    </div>
    <div class="env-tabs history-tabs" role="tablist" aria-label="历史记录分类">
      ${tab("console", "Console 任务", all.length)}
      ${tab("external", "外部任务", externalCount)}
      ${tab("manual", "归档清理记录", manualCount)}
    </div>
    ${panel("console", consolePanel)}
    ${panel("external", externalHistory(state.externalHistory, state))}
    ${panel("manual", manualHistory(state.manualHistory))}`;
  }

  function batchDetailJobs(r) {
    if (r.schema_version !== 2) return "";
    return `<div class="batch-detail-jobs"><h3>子任务（执行顺序）</h3>${(r.jobs || []).map((j, i) => {
      const reason = (j.status === "failed" || j.status === "stopped") ? failureReason(j) : "";
      return `<details class="acc batch-detail-job" data-batch-child="${esc(j.id)}" data-parent-run="${esc(r.id)}">
        <summary><h2>${esc(j.title || `${String(i + 1).padStart(2, "0")} · ${baseName(j.series_dir)}`)}</h2>
          <span class="acc-hint">${esc(j.stage ? j.stage.label : "—")}</span>${badge(j.status || "queued")}</summary>
        <div class="card-body"><div class="kv">
          <div class="kv-item"><span class="k">子任务 ID</span><span class="v mono">${esc(j.id)}</span></div>
          <div class="kv-item"><span class="k">草稿</span><span class="v mono">${esc(j.draft_name || "—")}</span></div>
          <div class="kv-item span-2"><span class="k">剧目录</span><span class="v mono">${esc(j.series_dir)}</span></div>
          <div class="kv-item span-2"><span class="k">成品</span><span class="v mono">${esc(j.artifact || "—")}</span></div>
          ${reason ? `<div class="kv-item span-2"><span class="k">失败原因</span><span class="v err mono">${esc(reason)}</span></div>` : ""}
          <div class="kv-item span-2"><span class="k">参数快照</span><span class="v mono">${esc(JSON.stringify(j.params || {}))}</span></div>
          <div class="kv-item span-2"><span class="k">日志</span><span class="v mono">${esc(j.log_path || "—")}</span></div>
        </div>${accountTable(j)}<div class="log-box"><div class="log-head">子任务日志尾部</div><pre class="light" data-child-log>正在等待展开加载…</pre></div></div></details>`;
    }).join("")}</div>`;
  }

  function historyDetail(d) {
    if (!d) return "";
    const r = d.run || {};
    // 成功任务的 error_line 为空，bestFailureReason 会回退到日志末行，误标成失败原因。
    const failReason = (r.status === "failed" || r.status === "stopped") ? bestFailureReason(r, d) : "";
    const failedJobs = (r.jobs || []).filter((j) => j.status === "failed" || j.status === "stopped");
    function kv(k, v, mono) {
      return `<div class="kv-item"><span class="k">${esc(k)}</span>
        <span class="v${mono ? " mono" : ""}">${v}</span></div>`;
    }
    return `<section class="card mt-16">
      <div class="card-head">
        <div><h2>运行详情</h2><p class="card-sub mono">${esc(r.id)}</p></div>
        <div class="head-actions">
          ${r.schema_version === 2 && failedJobs.length ? `<button type="button" class="btn btn-primary btn-sm" data-rerun-detail data-run="${esc(r.id)}" data-rerun-scope="failed">${ICON.refresh}<span>仅重跑失败 / 停止剧</span></button>` : ""}
          <button type="button" class="btn btn-primary btn-sm" data-rerun-detail data-run="${esc(r.id)}" data-rerun-scope="all">
            ${ICON.refresh}<span>${r.schema_version === 2 ? "重跑整批" : "按上次参数重跑"}</span></button>
        </div>
      </div>
      <div class="card-body">
        <div class="kv">
          ${kv("剧目录", r.schema_version === 2 ? `共 ${(r.jobs || []).length} 部，详见下方子任务` : esc(r.series_dir), true)}
          ${kv("封面来源", r.schema_version === 2 ? "逐剧逐版本见子任务参数快照" : (r.cover_source === "upload"
                ? "上传图片 · <span class=\"mono\">" + esc(r.cover_image || "") + "</span>"
                : r.cover_source === "path"
                  ? "指定路径 · <span class=\"mono\">" + esc(r.cover_image || "") + "</span>"
                  : "剧目录自动探测（封面.png / 04_covers）"))}
          ${kv("状态", badge(r.status || ""))}
          ${kv("开始 / 结束", esc(fmtTs(r.started_at) || "-") + " → " + esc(fmtTs(r.ended_at) || "-"))}
          ${kv("执行结果", r.exit_code == null ? "-" : (r.exit_code === 0 ? "成功"
                : `<b class="err">失败（退出码 ${esc(r.exit_code)}）</b>`))}
          ${kv("失败阶段", esc(r.stage ? r.stage.label : "-") + (errorClassText(r) ? " · " + esc(errorClassText(r)) : ""))}
          ${failReason ? `<div class="kv-item span-2"><span class="k">失败原因</span><span class="v mono err wrap-any-normal">${esc(failReason)}</span></div>` : ""}
          ${r.cleaned_at ? (function () {
            const n = Number(r.cleaned_count) || 0;
            const blocked = (Number(r.cleaned_blocked) || 0) + (Number(r.cleaned_failed) || 0);
            const mb = (Number(r.cleaned_freed) || 0) / 1024 / 1024;
            const segs = [n > 0 ? ("已清理 " + n + " 项，释放 " + mb.toFixed(1) + " MB") : "已清理（无残留可删）"];
            if (blocked > 0) segs.push(blocked + " 项阻断/失败");
            segs.push("时间 " + (fmtTs(r.cleaned_at) || r.cleaned_at));
            if (r.cleaned_include_drafts) segs.push("含草稿");
            const rv = Number(r.cleaned_residual);
            if (!isNaN(rv)) {
              segs.push(rv === 0 ? "复查：无残留" : ("复查：仍有 " + rv + " 项可清理残留"));
            }
            const rd = (r.cleaned_residual_drafts || []);
            if (rd.length) segs.push("残留草稿 " + esc(rd.join("、")));
            if (r.cleaned_audit_path) segs.push('审计 <span class="mono">' + esc(r.cleaned_audit_path) + "</span>");
            return kv("清理", segs.join("；"));
          })() : ""}
          ${kv("产物", esc(r.artifact || "-"), true)}
          <div class="kv-item span-2"><span class="k">参数</span>
            <span class="v mono">${esc(JSON.stringify(r.params || {}))}</span></div>
          <div class="kv-item span-2"><span class="k">日志</span>
            <span class="v mono">${esc(r.log_path || "-")}</span></div>
        </div>
        ${batchDetailJobs(r)}
        ${accountTable(r)}
        <div class="log-box">
          <div class="log-head">日志尾部（最多 300 行）</div>
          <pre>${esc(d.log_tail || "（无日志）")}</pre>
        </div>
      </div>
    </section>`;
  }

  // ── 外部任务 / watcher（只读卡片）───────────────────────────────
  const WATCHER_STATE_TEXT = {
    running: "运行中", lock_only_dead: "残留锁", stale: "心跳过期", stopped: "未运行"
  };

  function externalCard(d) {
    const head = `<div class="card-head">
      <div><h2>外部任务 · 只读</h2>
        <p class="card-sub">watcher / 命令行串流 · 只展示，不提供停止</p></div>
      <span class="chip chip-quiet">${d && d.tasks ? d.tasks.length + " 个在跑" : "—"}</span>
    </div>`;
    if (!d) {
      return `<section class="card">${head}<div class="card-body">
        <p class="hint">暂时读不到外部任务状态（接口不可用或正在启动）。</p>
      </div></section>`;
    }
    const w = d.watcher || {};
    const hb = w.heartbeat || {};
    const pids = ((w.process || {}).pids || []).join(", ") || "—";
    const tasks = d.tasks || [];
    const rows = tasks.map(function (t) {
      const beat = t.heartbeat || {};
      return `<tr>
        <td><span class="chip chip-quiet">${esc(t.source || "")}</span></td>
        <td>${esc(t.series || "—")}</td>
        <td>${esc(t.stage || "—")}
          <div class="hint mt-2">${esc(t.detail || "")}</div></td>
        <td>${t.percent == null ? "—" : esc(t.percent) + "%"}</td>
        <td>${esc(beat.age_text || "—")}</td>
        <td class="mono wrap-any">${esc(t.task_dir || "—")}</td>
      </tr>`;
    }).join("");
    const body = rows
      ? `<div class="table-wrap"><table class="env-table">
          <thead><tr><th>来源</th><th>剧集</th><th>阶段</th><th>进度</th>
            <th>心跳</th><th>任务目录</th></tr></thead>
          <tbody>${rows}</tbody></table></div>`
      : `<div class="empty">当前没有检测到 watcher 或命令行任务</div>`;
    return `<section class="card">${head}
      <div class="card-body">
        <div class="kv">
          <div class="kv-item"><span class="k">watcher</span>
            <span class="v">${esc(WATCHER_STATE_TEXT[w.state] || w.state || "未知")}</span></div>
          <div class="kv-item"><span class="k">心跳</span>
            <span class="v">${esc(hb.age_text || "无心跳")}
              <span class="hint"> ${esc(hb.updated_at || "")}</span></span></div>
          <div class="kv-item"><span class="k">进程</span>
            <span class="v mono">${esc(pids)}</span></div>
          <div class="kv-item"><span class="k">扫描时间</span>
            <span class="v">${esc(d.scanned_at || "")}</span></div>
        </div>
        ${body}
      </div>
    </section>`;
  }

  // ── UI 准入：独立判定「现在能不能直接跑 UI 自动剪辑」─────────────────
  // 与环境初始化页分离：那边管依赖/目录，这里只看准入脚本与校准 json。
  function uiAdmission(d) {
    if (!d) return skeleton();
    const head = d.ok
      ? '<span class="tag ok">可以执行 UI 自动剪辑</span>'
      : '<span class="tag fail">暂不能执行 UI 自动剪辑</span>';
    const run = d.running;
    const stopping = !!(run && run.status === "stopping");
    const stopBtn = run
      ? `<button type="button" class="btn btn-danger" data-ui-stop ${stopping ? "disabled" : ""}>${stopping ? "停止中…" : "停止"}</button>`
      : "";
    const rows = (d.checks || []).map((c) => {
      const tag = c.status === "ok" ? '<span class="tag ok">通过</span>'
        : c.status === "fail" ? '<span class="tag fail">未通过</span>'
        : '<span class="tag">提示</span>';
      return `<tr>
        <td>${esc(c.name)}${c.required ? "" : ' <span class="hint">提示项</span>'}</td>
        <td>${tag}</td>
        <td>${esc(c.detail)}${c.fix ? `<div class="hint">→ ${esc(c.fix)}</div>` : ""}</td>
      </tr>`;
    }).join("");
    const avail = (d.available || []).map((a) => `<tr>
        <td>${esc(a.file)}</td><td>${esc(a.screen || "-")}</td>
        <td>${a.dpi == null ? "-" : esc(String(a.dpi))}</td>
        <td>${esc(a.version || "-")}</td><td>${esc(a.calibrated_at || "-")}</td>
      </tr>`).join("");
    const last = d.last_run;
    return `<section class="card">
      <div class="card-head"><div><h2>UI 准入检测</h2>
        <p class="card-sub">判定依据：准入脚本是否成功执行 + 是否生成本环境的校准 json。独立于环境初始化页。</p></div>
        <div>
          <button type="button" class="btn btn-secondary" data-ui-deps>安装 UI 依赖</button>
          <button type="button" class="btn btn-secondary" data-ui-refresh>重新检测</button>
          <button type="button" class="btn btn-primary" data-ui-run ${run ? "disabled" : ""}>运行准入校准</button>
          ${stopBtn}
        </div></div>
      <div class="card-body">
        <p>${head} <span class="hint">检测时间 ${esc(d.generated_at || "")}</span></p>
        <p class="hint">${esc(d.summary || "")}</p>
        ${run ? `<p class="hint">准入校准执行中（${esc(run.started_at)}），期间请勿操作鼠标键盘。<br>日志：${esc(run.log_path)} · 每 4 秒自动刷新</p>
          <pre class="hint log-scroll" id="ui-run-log">${esc((run.log_tail || []).join("\n")) || "（等待日志输出…）"}</pre>` : ""}
      </div>
    </section>
    <section class="card">
      <div class="card-head"><div><h2>检验项</h2>
        <p class="card-sub">「未通过」的必检项会阻断 UI 任务；提示项不影响判定</p></div></div>
      <div class="card-body"><div class="table-wrap"><table>
        <thead><tr><th>项目</th><th>结果</th><th>说明</th></tr></thead>
        <tbody>${rows}</tbody></table></div></div>
    </section>
    <section class="card">
      <div class="card-head"><div><h2>已生成的环境校准</h2>
        <p class="card-sub">每个分辨率 / DPI / 剪映版本组合各一份；其中任何一项变了都要重新校准</p></div></div>
      <div class="card-body"><div class="table-wrap"><table>
        <thead><tr><th>文件</th><th>分辨率</th><th>DPI</th><th>剪映版本</th><th>校准时间</th></tr></thead>
        <tbody>${avail || '<tr><td colspan="5" class="hint">尚无校准文件</td></tr>'}</tbody></table></div>
        ${last ? `<p class="hint">最近准入执行：${esc(last.started_at)} · 退出码 ${last.exit_code} · 耗时 ${last.duration_s}s<br>日志：${esc(last.log_path)}</p>` : ""}
        ${last && last.log_tail ? `<pre class="hint log-scroll">失败日志末尾：\n${esc(last.log_tail.join("\n"))}</pre>` : ""}
        <p class="hint">命令行等价：${esc(d.admission_cmd || "")}</p>
      </div>
    </section>`;
  }

  window.View = {
    runForm, batchEditor, coverBox, statusCard, previewBlock, previewError, skeleton, archive, archiveEligible, planBlock,
    executeBlock, history, historyDetail, profilePicks, profileHint, externalCard,
    batchHistoryList, batchDetailJobs,
    uiAdmission,
    guideBanner,
    manualLogText,
    logTailHtml: renderLogTail
  };
})();
