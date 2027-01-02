/* Правая панель, дерево файлов, сессии, модели, расходы и логи фоновых задач. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

  function renderCostBreakdown(costMap, totalUsd) {
    const box = el("cost-breakdown");
    if (!box) return;
    const entries = Object.entries(costMap || {});
    if (!entries.length) {
      box.innerHTML = `<div class="empty-hint">Нет данных по моделям</div>`;
      return;
    }
    const denom = totalUsd > 0 ? totalUsd : entries.reduce((s, [, v]) => s + Number(v || 0), 0) || 1;
    box.innerHTML = entries
      .map(([name, val]) => {
        const num = Number(val || 0);
        const pct = Math.max(2, Math.min(100, Math.round((num / denom) * 100)));
        return (
          `<div class="cost-row">` +
          `<div class="cost-row-head"><span class="mono-cell">${R.escapeHtml(name)}</span><span>$${num.toFixed(4)}</span></div>` +
          `<div class="cost-bar-track"><div class="cost-bar-fill" style="width:${pct}%"></div></div>` +
          `</div>`
        );
      })
      .join("");
  }

  function renderFiles(files) {
    const box = el("files-list");
    if (!files.length) {
      box.innerHTML = `<div class="empty-hint">Файлы пока не затрагивались</div>`;
      return;
    }
    box.innerHTML = files
      .map(
        (f) =>
          `<div class="stack-row">` +
          `<span class="stack-row-path" data-open-file="${R.escapeHtml(f.path)}">${R.escapeHtml(f.path)}</span>` +
          `<span class="op-tag ${R.escapeHtml(f.op)}">${R.escapeHtml(f.op)}</span></div>`
      )
      .join("");
    box.querySelectorAll("[data-open-file]").forEach((node) => {
      node.addEventListener("click", () => A.viewFile(node.getAttribute("data-open-file")));
    });
  }

  function buildFileTree(paths) {
    const root = { dirs: {}, files: [] };
    for (const p of paths) {
      const parts = p.split("/");
      let cur = root;
      for (let i = 0; i < parts.length - 1; i++) {
        const seg = parts[i];
        if (!cur.dirs[seg]) cur.dirs[seg] = { dirs: {}, files: [] };
        cur = cur.dirs[seg];
      }
      cur.files.push({ name: parts[parts.length - 1], path: p });
    }
    return root;
  }

  function renderTreeNode(node, autoOpen) {
    const parts = [];
    for (const dirName of Object.keys(node.dirs).sort()) {
      parts.push(
        `<details class="tree-folder"${autoOpen ? " open" : ""}>` +
        `<summary>${C.icon("chevron-right", "chevron-icon", 12)}${C.icon("folder", "folder-ico-closed", 13)}${C.icon("folder-open", "folder-ico-open", 13)}<span>${R.escapeHtml(dirName)}</span></summary>` +
        `<div class="tree-children">${renderTreeNode(node.dirs[dirName], autoOpen)}</div>` +
        `</details>`
      );
    }
    for (const f of node.files.sort((a, b) => a.name.localeCompare(b.name))) {
      parts.push(
        `<div class="stack-row tree-file-row">` +
        `<span class="stack-row-path" data-repo-file="${R.escapeHtml(f.path)}" title="${R.escapeHtml(f.path)}">${C.icon("file-code", "", 12)} ${R.escapeHtml(f.name)}</span>` +
        `<button class="msg-action-btn" data-mention-file="${R.escapeHtml(f.path)}" title="Упомянуть @файл">${C.icon("at-sign", "", 12)}</button>` +
        `</div>`
      );
    }
    return parts.join("");
  }

  function renderRepoFiles() {
    const filter = (el("repo-files-filter").value || "").trim().toLowerCase();
    const box = el("repo-files-list");
    const list = state.repoFiles.filter((f) => !filter || f.toLowerCase().includes(filter)).slice(0, 400);
    if (!list.length) {
      box.innerHTML = `<div class="empty-hint">Файлы не найдены</div>`;
      return;
    }
    const tree = buildFileTree(list);
    box.innerHTML = `<div class="file-tree">${renderTreeNode(tree, Boolean(filter))}</div>`;
    box.querySelectorAll("[data-repo-file]").forEach((node) => {
      node.addEventListener("click", () => A.viewFile(node.getAttribute("data-repo-file")));
    });
    box.querySelectorAll("[data-mention-file]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.getAttribute("data-mention-file");
        const input = el("chat-input");
        input.value = (input.value ? input.value + " " : "") + `@${p} `;
        A.autoResizeInput();
        input.focus();
      });
    });
  }

  async function loadRepoFiles() {
    try {
      const res = await C.api("/api/files");
      state.repoFiles = res.files || [];
      renderRepoFiles();
    } catch (_) {
      el("repo-files-list").innerHTML = `<div class="empty-hint">Недоступно</div>`;
    }
  }

  async function refreshTaskLogs() {
    const tid = state.activeTaskLogId;
    if (!tid) return;
    try {
      const r = await C.api(`/api/tasks/${encodeURIComponent(tid)}/logs?tail=200`);
      el("task-logs-title").textContent = `Логи: ${tid}`;
      el("task-logs-status").textContent = r.running ? "running" : (r.status || "done");
      el("btn-task-logs-stop").classList.toggle("hidden", !r.running);
      const body = el("task-logs-body");
      body.textContent = r.output || "(вывод пока пуст)";
      body.scrollTop = body.scrollHeight;
      if (!r.running && state.taskLogTimer) {
        clearInterval(state.taskLogTimer);
        state.taskLogTimer = null;
      }
    } catch (err) {
      el("task-logs-body").textContent = err.message;
    }
  }

  function closeTaskLogs() {
    state.activeTaskLogId = "";
    if (state.taskLogTimer) {
      clearInterval(state.taskLogTimer);
      state.taskLogTimer = null;
    }
    el("task-logs-modal").classList.add("hidden");
  }

  async function openTaskLogs(tid) {
    state.activeTaskLogId = tid;
    el("task-logs-modal").classList.remove("hidden");
    await refreshTaskLogs();
    if (state.taskLogTimer) clearInterval(state.taskLogTimer);
    state.taskLogTimer = setInterval(refreshTaskLogs, 2000);
  }

  function renderSubagents(list) {
  const box = el("subagents-list");
  if (!box) return;
  const items = Array.isArray(list) ? list : [];
  if (!items.length) {
    box.innerHTML = `<div class="empty-hint">Нет активных субагентов</div>`;
    return;
  }
  box.innerHTML = items
    .map(
      (s) =>
        `<div class="stack-row subagent-row">` +
        `<img class="session-active-anim" src="vazir_logo/animations/tool-spinner.svg" alt="" width="14" height="14" />` +
        `<div class="subagent-meta">` +
        `<div><strong>[${R.escapeHtml(s.role || "subagent")}]</strong> ${R.escapeHtml((s.task || "").slice(0, 48))}</div>` +
        `<div class="session-meta">${R.escapeHtml(s.step || "выполняется...")}</div>` +
        `</div></div>`
    )
    .join("");
}

function renderBgNotify(info) {
  const bar = el("bg-notify-bar");
  if (!bar) return;
  if (!info) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }
  bar.classList.remove("hidden");
  const titleTxt = info.session_title || info.session_id || "Фоновая сессия";
  if (info.kind === "confirm") {
    bar.className = "bg-notify-bar warn";
    bar.innerHTML =
      `<span class="bg-notify-text">${C.icon("warning-triangle", "", 14)} ` +
      `Сессия «<strong>${R.escapeHtml(titleTxt)}</strong>» ждёт подтверждения: <code>${R.escapeHtml((info.title || "").slice(0, 72))}</code></span>` +
      `<div class="bg-notify-actions">` +
      `<button class="btn btn-primary btn-sm" id="btn-bg-allow">Разрешить</button>` +
      `<button class="btn btn-danger btn-sm" id="btn-bg-deny">Отклонить</button>` +
      (info.session_id ? `<button class="btn btn-ghost btn-sm" id="btn-bg-open">Открыть</button>` : "") +
      `</div>`;
    el("btn-bg-allow")?.addEventListener("click", async () => {
      try {
        await C.api("/api/confirm", { method: "POST", body: { id: info.id, choice: "allow" } });
        renderBgNotify(null);
      } catch (err) { C.toast(err.message, "err"); }
    });
    el("btn-bg-deny")?.addEventListener("click", async () => {
      try {
        await C.api("/api/confirm", { method: "POST", body: { id: info.id, choice: "deny" } });
        renderBgNotify(null);
      } catch (err) { C.toast(err.message, "err"); }
    });
    el("btn-bg-open")?.addEventListener("click", () => {
      renderBgNotify(null);
      loadSession(info.session_id);
    });
  } else {
    bar.className = "bg-notify-bar";
    bar.innerHTML =
      `<span class="bg-notify-text">${C.icon("check", "", 14)} ` +
      `Фоновая сессия «<strong>${R.escapeHtml(titleTxt)}</strong>» ${info.cancelled ? "остановлена" : "завершила ответ"}.</span>` +
      `<div class="bg-notify-actions">` +
      (info.session_id ? `<button class="btn btn-primary btn-sm" id="btn-bg-open">Открыть</button>` : "") +
      `<button class="btn btn-ghost btn-sm" id="btn-bg-dismiss">Скрыть</button>` +
      `</div>`;
    el("btn-bg-open")?.addEventListener("click", () => {
      renderBgNotify(null);
      loadSession(info.session_id);
    });
    el("btn-bg-dismiss")?.addEventListener("click", () => renderBgNotify(null));
  }
}

function renderTasks(tasks) {
    const box = el("tasks-list");
    if (!tasks.length) {
      box.innerHTML = `<div class="empty-hint">Нет активных процессов</div>`;
      return;
    }
    box.innerHTML = tasks
      .map(
        (t) =>
          `<div class="stack-row">` +
          `<span class="stack-row-path" data-logs-task="${R.escapeHtml(t.id)}" title="${R.escapeHtml(t.command)}">${R.escapeHtml(t.id)} · ${R.escapeHtml(t.status)}</span>` +
          `<button class="btn btn-ghost btn-sm" data-logs-task="${R.escapeHtml(t.id)}" title="Открыть логи">Логи</button>` +
          (t.running
            ? `<button class="btn btn-danger btn-sm" data-stop-task="${R.escapeHtml(t.id)}">Stop</button>`
            : `<span class="session-meta">${R.escapeHtml(t.uptime_sec)}s</span>`) +
          `</div>`
      )
      .join("");
    box.querySelectorAll("[data-logs-task]").forEach((node) => {
      node.addEventListener("click", () => openTaskLogs(node.getAttribute("data-logs-task")));
    });
    box.querySelectorAll("[data-stop-task]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await C.api(`/api/tasks/${encodeURIComponent(btn.getAttribute("data-stop-task"))}/stop`, { method: "POST" });
        refreshState();
      });
    });
  }

  async function loadCheckpoints() {
    const res = await C.api("/api/checkpoints");
    const box = el("checkpoints-list");
    const cps = res.checkpoints || [];
    if (!cps.length) {
      box.innerHTML = `<div class="empty-hint">Чекпоинтов нет</div>`;
      return;
    }
    box.innerHTML = cps
      .slice(0, 8)
      .map(
        (cp) =>
          `<div class="stack-row">` +
          `<span class="stack-row-path" title="${R.escapeHtml(cp.label || cp.id)}">${R.escapeHtml(cp.label || String(cp.id).slice(-10))}</span>` +
          `<button class="btn btn-ghost btn-sm" data-cp="${R.escapeHtml(cp.id)}">Откат</button></div>`
      )
      .join("");
    box.querySelectorAll("[data-cp]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const r = await C.api("/api/checkpoints/restore", {
            method: "POST",
            body: { checkpoint_id: btn.getAttribute("data-cp") },
          });
          C.toast(r.message || "Чекпоинт восстановлен", "ok");
          refreshState();
          loadCheckpoints();
        } catch (err) {
          C.toast(err.message, "err");
        }
      });
    });
  }

  function renderStatus(st) {
    state.status = st || {};
    if (st.live_step !== undefined) state.liveStep = st.live_step || "";
    const wsEl = el("project-name");
    const wsPath = st.workspace_path || st.project_name || "project";
    wsEl.textContent = wsPath;
    const wsBtn = el("btn-switch-workspace");
    if (wsBtn) wsBtn.title = `Воркспейс: ${wsPath} (нажмите для смены)`;
    el("session-heading").textContent = st.session_title || "Новая сессия";

    const access = String(st.access_level || "repo").toLowerCase();
    const accessLabel = st.access_label || (access === "full-control" ? "FULL" : access === "host-read" ? "INSPECT" : "WORKSPACE");
    const badgeAccess = el("badge-access");
    const accessIcon = access === "full-control" ? "shield-alert" : access === "host-read" ? "shield-eye" : "shield-repo";
    badgeAccess.innerHTML = `${C.icon(accessIcon, "", 11)}<span>${R.escapeHtml(accessLabel)}</span>`;
    badgeAccess.className = `badge badge-access ${access}`;
    el("access-select").value = access;

    const planMode = Boolean(st.plan_mode);
    const badgePlan = el("badge-plan");
    badgePlan.innerHTML = `${C.icon("list-todo", "", 11)}<span>PLAN</span>`;
    badgePlan.classList.toggle("hidden", !planMode);
    el("plan-label").textContent = planMode ? "План: вкл" : "План";
    el("btn-plan-toggle").classList.toggle("btn-active", planMode);

    const advMode = Boolean(st.adversarial_mode);
    const advBtn = el("btn-adversarial-toggle");
    if (advBtn) {
      advBtn.classList.toggle("btn-active", advMode);
      const advLbl = el("adversarial-label");
      if (advLbl) advLbl.textContent = advMode ? "Red/Blue Team: вкл" : "Red/Blue Team";
    }

    const confirmEdits = Boolean(st.confirm_edits);
    el("btn-confirm-edits").textContent = confirmEdits ? "EDITS: ASK" : "EDITS: AUTO";
    el("btn-confirm-edits").classList.toggle("btn-active", confirmEdits);

    const badgeTaint = el("badge-taint");
    badgeTaint.innerHTML = `${C.icon("warning-triangle", "", 11)}<span>TAINT</span>`;
    badgeTaint.classList.toggle("hidden", !st.untrusted_external);

    const modelName = st.active_model_label || st.next_model_label || st.last_model || st.active_model || st.selection_mode || "auto";
    el("badge-model").textContent = modelName;
    el("badge-model").classList.remove("hidden");
    el("model-select").value = st.active_model || "auto";
    const nextHint = el("next-model-hint");
    if (nextHint) {
      const showNext = !st.active_model && st.next_model_label;
      nextHint.classList.toggle("hidden", !showNext);
      if (showNext) nextHint.textContent = `→ ${st.next_model_label}`;
    }
    if (st.selection_mode) el("mode-select").value = st.selection_mode;
    if (st.thinking_level) el("think-select").value = st.thinking_level;

    const canUndo = Boolean(st.undo_available) && !st.busy;
    el("btn-undo").disabled = !canUndo;
    el("btn-undo-top").classList.toggle("hidden", !st.undo_available);
    el("btn-undo-top").disabled = Boolean(st.busy);
    el("btn-compact").disabled = Boolean(st.busy);
    el("btn-retry").classList.toggle("hidden", !state.hasUserMessages || Boolean(st.busy));
    const resumeBtn = el("btn-resume");
    if (resumeBtn) resumeBtn.classList.toggle("hidden", !st.can_resume || Boolean(st.busy));

    el("btn-cancel").classList.toggle("hidden", !st.busy);
    const steerBtn = el("btn-steer");
    if (steerBtn) steerBtn.classList.toggle("hidden", !st.busy);
    const sendBtn = el("btn-send");
    sendBtn.disabled = false;
    const sendSpan = sendBtn.querySelector("span");
    if (sendSpan) sendSpan.textContent = st.busy ? "В очередь" : "Отправить";

    if (!state.pendingConfirmId && !state.sseDisconnected) {
      A.setTabStatus(st.busy ? "thinking" : "ready");
    }

    const ctxTok = Number(st.context_tokens || 0);
    const ctxMax = Number(st.context_budget || 120000);
    const pct = ctxMax > 0 ? Math.min(100, Math.round((ctxTok / ctxMax) * 100)) : 0;
    el("ctx-label").textContent = `ctx ${R.formatTokens(ctxTok)} / ${R.formatTokens(ctxMax)} (${pct}%)`;
    el("cost-label").textContent = `$${Number(st.total_cost_usd || 0).toFixed(4)}`;
    const prog = el("ctx-progress");
    prog.style.width = `${pct}%`;
    el("ctx-ring").textContent = `${pct}%`;
    prog.className = `progress-fill ${pct >= 90 ? "crit" : pct >= 75 ? "warn" : ""}`;

    const steps = Number(st.total_steps || 0);
    el("steps-label").textContent = `${steps} шаг${steps === 1 ? "" : steps >= 2 && steps <= 4 ? "а" : "ов"}`;
    const inTok = Number(st.total_input_tokens || 0);
    const outTok = Number(st.total_output_tokens || 0);
    const cacheTok = Number(st.total_cached_tokens || 0);
    const thinkTok = Number(st.total_thinking_tokens || 0);
    let tokStr = `↑${R.formatTokens(inTok)} ↓${R.formatTokens(outTok)}`;
    if (cacheTok > 0) tokStr += ` · cache ${R.formatTokens(cacheTok)}`;
    if (thinkTok > 0) tokStr += ` · think ${R.formatTokens(thinkTok)}`;
    el("tokens-label").textContent = tokStr;

    renderCostBreakdown(st.cost_by_model || {}, Number(st.total_cost_usd || 0));
    A.renderPlan(st.plan_items || []);
    renderSubagents(st.active_subagents || []);
    renderFiles(st.files || []);
    renderTasks(st.tasks || []);
    if (st.pending_confirm && st.pending_confirm.session_id && st.pending_confirm.session_id !== st.session_id) {
      renderBgNotify({ ...st.pending_confirm, kind: "confirm" });
    }
    if (Array.isArray(st.active_session_ids)) renderSessionsList(st.session_id);
  }

  function startRenameSession(row, sessionObj) {
    const titleEl = row.querySelector(".session-title");
    if (!titleEl) return;
    const inp = document.createElement("input");
    inp.type = "text";
    inp.className = "input session-rename-input";
    inp.value = sessionObj.title || sessionObj.id;
    titleEl.replaceWith(inp);
    inp.focus();
    inp.select();
    let done = false;
    const commit = async (save) => {
      if (done) return;
      done = true;
      const nextTitle = inp.value.trim();
      if (save && nextTitle && nextTitle !== sessionObj.title) {
        try {
          await C.api(`/api/sessions/${encodeURIComponent(sessionObj.id)}`, {
            method: "PATCH",
            body: { title: nextTitle },
          });
          C.toast("Сессия переименована", "ok");
        } catch (err) {
          C.toast(err.message, "err");
        }
      }
      loadSessions();
    };
    inp.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") { ev.preventDefault(); commit(true); }
      if (ev.key === "Escape") { ev.preventDefault(); commit(false); }
    });
    inp.addEventListener("blur", () => commit(true));
  }

  function renderSessionsList(activeId) {
    const query = el("session-search").value.trim().toLowerCase();
    const box = el("sessions-list");
    const list = state.sessions.filter((s) => !query || (s.title || "").toLowerCase().includes(query) || s.id.includes(query));
    if (!list.length) {
      box.innerHTML = `<div class="empty-hint">Сессии не найдены</div>`;
      return;
    }
    const runningIds = new Set(state.status.active_session_ids || []);
    box.innerHTML = list
      .map(
        (s) => {
          const isRunning = runningIds.has(s.id);
          const spinHtml = isRunning
            ? `<img class="session-active-anim" src="vazir_logo/animations/tool-spinner.svg" alt="running" width="14" height="14" />`
            : "";
          return (
            `<div class="session-item ${s.id === activeId ? "active" : ""} ${isRunning ? "running" : ""}" data-sid="${R.escapeHtml(s.id)}">` +
            `<div style="min-width:0;flex:1">` +
            `<div class="session-title-row"><div class="session-title">${R.escapeHtml(s.title || s.id)}</div>${spinHtml}</div>` +
            `<div class="session-meta">${s.workspace_name ? `${R.escapeHtml(s.workspace_name)} · ` : ""}${s.message_count} msgs · $${Number(s.total_cost_usd || 0).toFixed(4)}</div>` +
            `</div>` +
            `<div class="session-row-actions">` +
            `<button class="session-act-btn" data-ren-sid="${R.escapeHtml(s.id)}" title="Переименовать">${C.icon("edit-pencil", "", 13)}</button>` +
            `<button class="session-del" data-del-sid="${R.escapeHtml(s.id)}" title="Удалить">${C.icon("trash", "", 13)}</button>` +
            `</div>` +
            `</div>`
          );
        }
      )
      .join("");

    if (A.decorateSessions) A.decorateSessions(box, list);
    box.querySelectorAll("[data-sid]").forEach((row) => {
      const sid = row.getAttribute("data-sid");
      const sObj = list.find((x) => x.id === sid);
      row.addEventListener("click", (ev) => {
        if (ev.target.closest("[data-del-sid]") || ev.target.closest("[data-ren-sid]") || ev.target.tagName === "INPUT") return;
        A.closeMobileDrawer();
        loadSession(sid);
      });
      row.addEventListener("dblclick", (ev) => {
        if (ev.target.closest("[data-del-sid]") || ev.target.closest("[data-ren-sid]") || !sObj) return;
        ev.stopPropagation();
        startRenameSession(row, sObj);
      });
    });
    box.querySelectorAll("[data-ren-sid]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const sid = btn.getAttribute("data-ren-sid");
        const sObj = list.find((x) => x.id === sid);
        const row = btn.closest("[data-sid]");
        if (row && sObj) startRenameSession(row, sObj);
      });
    });
    box.querySelectorAll("[data-del-sid]").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        const sid = btn.getAttribute("data-del-sid");
if (!window.confirm("Удалить сессию? Отменить это нельзя.")) return;
        try {
          await C.api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
        } catch (err) {
          C.toast(err.message, "err");
        }
        loadSessions();
      });
    });
  }

  async function loadSessions() {
    const res = await C.api("/api/sessions");
    state.sessions = res.sessions || [];
    renderSessionsList(res.active_id || state.status.session_id);
  }

  async function loadSession(sid) {
    try {
      const res = await C.api(`/api/sessions/${encodeURIComponent(sid)}`);
      renderStatus(res.status);
      A.renderMessages(res.messages, res.adversarial_events || []);
      loadSessions();
      loadRepoFiles();
      loadCheckpoints();
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function newSession() {
    try {
      const res = await C.api("/api/sessions/new", { method: "POST", body: { title: "Новая сессия" } });
      renderStatus(res.status);
      A.renderMessages([]);
      loadSessions();
      A.closeMobileDrawer();
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function loadModels() {
    const res = await C.api("/api/models");
    state.models = res.models || [];
    const sel = el("model-select");
    const opts = [`<option value="auto">auto (каскад)</option>`];
    for (const m of state.models) {
      const disp = m.model || m.name;
      opts.push(`<option value="${R.escapeHtml(m.name)}">${R.escapeHtml(disp)} (${R.escapeHtml(m.provider)})</option>`);
    }
    sel.innerHTML = opts.join("");
    sel.value = res.active_model || "auto";
  }

  async function refreshState() {
    const st = await C.api("/api/state");
    renderStatus(st);
  }

  async function loadInitialMessages() {
    const res = await C.api("/api/messages");
    if (res.status) renderStatus(res.status);
    A.renderMessages(res.messages || [], res.adversarial_events || []);
  }

  Object.assign(A, {
    renderStatus,
    renderSubagents,
    renderBgNotify,
    renderRepoFiles,
    loadRepoFiles,
    loadCheckpoints,
    renderSessionsList,
    loadSessions,
    loadSession,
    newSession,
    loadModels,
    refreshState,
    loadInitialMessages,
    refreshTaskLogs,
    closeTaskLogs,
    openTaskLogs,
  });
})();
