/* Клиент локального Web UI vazir: чат, SSE, автодополнение, Git & Commit, поиск, оглавление и уведомления. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const api = C.api;
  const toast = C.toast;
  const copyText = C.copyText;

  const state = {
    status: {},
    sessions: [],
    repoFiles: [],
    attachments: [],
    pendingConfirmId: null,
    thinkingEl: null,
    thinkingStartTs: 0,
    thinkingTimer: null,
    toolGroupEl: null,
    toolStats: { total: 0, ok: 0, fail: 0 },
    streamEl: null,
    streamBuf: "",
    turnUserEl: null,
    lastAssistantEl: null,
    stickToBottom: true,
    submitMode: localStorage.getItem("vazir_submit_mode") || "ctrl+enter",
    theme: C.getTheme(),
    liveStep: "",
    viewerFilePath: "",
    hasUserMessages: false,
    acItems: [],
    acIndex: 0,
    acRange: null,
    acMode: "",
    paletteFiltered: [],
    paletteIndex: 0,
    source: null,
    statusStartTs: 0,
    statusTimer: null,
  };

  const el = (id) => document.getElementById(id);

  function applySubmitMode(mode) {
    state.submitMode = mode === "enter" ? "enter" : "ctrl+enter";
    localStorage.setItem("vazir_submit_mode", state.submitMode);
    const lbl = el("submit-mode-label");
    if (lbl) lbl.textContent = state.submitMode === "enter" ? "Enter" : "Ctrl+Enter";
  }

  function autoResizeInput() {
    const ta = el("chat-input");
    ta.style.height = "auto";
    ta.style.height = `${Math.min(200, Math.max(44, ta.scrollHeight))}px`;
  }

  function notifyBackground(title, body) {
    if (localStorage.getItem("vazir_notify") !== "1" || !document.hidden) return;
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      new Notification(title, { body: String(body || "").slice(0, 140), icon: "vazir_logo/vazir_48.png" });
    } catch (_) {}
  }

  function setTabStatus(mode) {
    const pill = el("status-pill");
    const txtEl = el("status-text");
    const thinkSvg = pill.querySelector(".status-thinking-svg");
    const confirmSvg = pill.querySelector(".status-confirm-svg");
    const dotEl = pill.querySelector(".status-dot");
    const fav = el("favicon");
    if (state.statusTimer) {
      clearInterval(state.statusTimer);
      state.statusTimer = null;
    }
    pill.className = "status-pill";
    if (thinkSvg) thinkSvg.classList.toggle("hidden", mode !== "thinking");
    if (confirmSvg) confirmSvg.classList.toggle("hidden", mode !== "confirm");
    if (dotEl) dotEl.classList.toggle("hidden", mode === "thinking" || mode === "confirm");

    if (mode === "thinking") {
      state.statusStartTs = state.statusStartTs || Date.now();
      const updateTimer = () => {
        const sec = ((Date.now() - state.statusStartTs) / 1000).toFixed(0);
        const prefix = state.liveStep ? `${state.liveStep} · ` : "thinking ";
        if (txtEl) txtEl.textContent = `${prefix}${sec}s`;
      };
      updateTimer();
      state.statusTimer = setInterval(updateTimer, 500);
      document.title = "vazir — ⏳ thinking...";
      pill.classList.add("thinking");
      fav.href = "vazir_logo/icons/brand/favicon_thinking.svg";
    } else if (mode === "confirm") {
      state.statusStartTs = 0;
      document.title = "vazir — (!) confirm";
      if (txtEl) txtEl.textContent = "confirm";
      pill.classList.add("confirm");
      fav.href = "vazir_logo/icons/brand/favicon_confirm.svg";
    } else {
      state.statusStartTs = 0;
      state.liveStep = "";
      document.title = "vazir — ✓ ready";
      if (txtEl) txtEl.textContent = "ready";
      fav.href = "vazir_logo/vazir_app_icon.svg";
    }
  }

  function scrollFeedBottom(force) {
    const feed = el("chat-feed");
    if (force || state.stickToBottom) {
      feed.scrollTop = feed.scrollHeight;
      el("btn-scroll-bottom").classList.add("hidden");
    }
  }

  function updatePromptOutline() {
    const box = el("prompt-outline");
    const users = Array.from(el("chat-feed").querySelectorAll(".msg.user"));
    state.hasUserMessages = users.length > 0;
    el("btn-retry").classList.toggle("hidden", !state.hasUserMessages || Boolean(state.status.busy));
    if (!users.length) {
      box.innerHTML = `<div class="empty-hint">Пока нет запросов</div>`;
      return;
    }
    box.innerHTML = users
      .map((node, idx) => {
        const raw = (node.dataset.rawContent || "").replace(/\s+/g, " ").trim();
        const label = raw.length > 42 ? raw.slice(0, 39) + "..." : raw || "Изображение";
        return `<div class="stack-row"><span class="stack-row-path" data-jump-user="${idx}">${idx + 1}. ${R.escapeHtml(label)}</span></div>`;
      })
      .join("");
    box.querySelectorAll("[data-jump-user]").forEach((row) => {
      row.addEventListener("click", () => {
        const target = users[Number(row.getAttribute("data-jump-user"))];
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    });
  }

  function attachMessageActions(card, role, rawContent, index) {
    const actions = card.querySelector(".msg-actions");
    if (!actions) return;
    actions.innerHTML = "";
    if (rawContent && (role === "user" || role === "assistant")) {
      const copyBtn = document.createElement("button");
      copyBtn.className = "msg-action-btn copy-btn";
      copyBtn.innerHTML = `${C.icon("copy", "", 12)}<span>Копировать</span>`;
      copyBtn.addEventListener("click", () => {
        copyText(rawContent, "Сообщение скопировано");
        copyBtn.classList.add("copied");
        setTimeout(() => copyBtn.classList.remove("copied"), 1000);
      });
      actions.appendChild(copyBtn);
    }
    if (typeof index === "number" && (role === "user" || role === "assistant")) {
      const forkBtn = document.createElement("button");
      forkBtn.className = "msg-action-btn";
      forkBtn.setAttribute("data-fork-index", String(index));
      forkBtn.innerHTML = `${C.icon("fork", "", 12)}<span>Fork</span>`;
      forkBtn.addEventListener("click", () => forkSession(index));
      actions.appendChild(forkBtn);
    }
  }

  function appendMessage(role, content, index, extras) {
    const feed = el("chat-feed");
    const welcome = feed.querySelector(".welcome-empty");
    if (welcome) welcome.remove();
    const card = document.createElement("article");
    card.className = `msg ${role} vazir-enter`;
    const label = role === "user" ? "Вы" : role === "assistant" ? "vazir" : "Ошибка";
    let thumbsHtml = "";
    if (extras && Array.isArray(extras.thumbs) && extras.thumbs.length) {
      thumbsHtml =
        `<div class="msg-images-note">` +
        extras.thumbs.map((t) => `<img class="msg-img-thumb" src="${t}" alt="attachment" />`).join("") +
        `</div>`;
    } else if (extras && extras.imagesCount > 0) {
      thumbsHtml = `<div class="msg-images-note"><span class="msg-img-badge">${C.icon("image", "", 13)} Изображений: ${extras.imagesCount}</span></div>`;
    }
    const bodyHtml =
      role === "assistant"
        ? R.renderMarkdown(content)
        : R.escapeHtml(content).replace(/\n/g, "<br>");
    card.innerHTML =
      `<div class="msg-head"><span>${R.escapeHtml(label)}</span><div class="msg-actions"></div></div>` +
      thumbsHtml +
      `<div class="msg-body">${bodyHtml}</div>`;
    card.dataset.rawContent = content || "";
    attachMessageActions(card, role, content, index);
    feed.appendChild(card);
    if (role === "user") updatePromptOutline();
    scrollFeedBottom(false);
    return card;
  }

  function ensureThinkingBox() {
    if (!state.thinkingEl) {
      const feed = el("chat-feed");
      const welcome = feed.querySelector(".welcome-empty");
      if (welcome) welcome.remove();
      const det = document.createElement("details");
      det.className = "thinking-box active vazir-enter";
      det.open = localStorage.getItem("vazir_expand_think") === "1";
      state.thinkingStartTs = Date.now();
      det.innerHTML =
        `<summary>` +
        `${C.icon("chevron-right", "chevron-icon", 14)}` +
        `<img class="thinking-pulse-icon" src="vazir_logo/animations/thinking-pulse.svg" alt="" width="14" height="14" />` +
        `<span class="thinking-label">Мысли модели (0.0s)</span>` +
        `</summary><pre></pre>`;
      feed.appendChild(det);
      state.thinkingEl = det;
      state.thinkingTimer = setInterval(() => {
        if (!state.thinkingEl) return;
        const sec = ((Date.now() - state.thinkingStartTs) / 1000).toFixed(1);
        const lbl = state.thinkingEl.querySelector(".thinking-label");
        if (lbl) lbl.textContent = `Мысли модели (${sec}s)`;
      }, 200);
    }
    return state.thinkingEl;
  }

  function finishThinkingBox() {
    if (state.thinkingTimer) {
      clearInterval(state.thinkingTimer);
      state.thinkingTimer = null;
    }
    if (state.thinkingEl) {
      state.thinkingEl.classList.remove("active");
      const pulse = state.thinkingEl.querySelector(".thinking-pulse-icon");
      if (pulse) pulse.outerHTML = C.icon("brain", "", 13);
      const sec = ((Date.now() - state.thinkingStartTs) / 1000).toFixed(1);
      const lbl = state.thinkingEl.querySelector(".thinking-label");
      if (lbl) lbl.textContent = `Мысли модели (${sec}s)`;
      state.thinkingEl = null;
    }
  }

  function ensureToolGroup() {
    if (!state.toolGroupEl) {
      const feed = el("chat-feed");
      const welcome = feed.querySelector(".welcome-empty");
      if (welcome) welcome.remove();
      const det = document.createElement("details");
      det.className = "tool-group vazir-enter";
      det.open = false;
      det.innerHTML =
        `<summary>` +
        `<span class="tg-left">${C.icon("chevron-right", "chevron-icon", 13)}${C.icon("wrench", "", 13)}<span class="tg-title">Инструменты (0)</span></span>` +
        `<span class="tg-status">выполнение...</span>` +
        `</summary>` +
        `<div class="tool-group-list"></div>`;
      feed.appendChild(det);
      state.toolGroupEl = det;
      state.toolStats = { total: 0, ok: 0, fail: 0 };
    }
    return state.toolGroupEl;
  }

  function updateToolGroupSummary() {
    if (!state.toolGroupEl) return;
    const { total, ok, fail } = state.toolStats;
    state.toolGroupEl.querySelector(".tg-title").textContent = `Инструменты (${total})`;
    const pending = total - ok - fail;
    const stEl = state.toolGroupEl.querySelector(".tg-status");
    if (pending > 0) stEl.innerHTML = `${pending} активно`;
    else if (fail > 0) stEl.innerHTML = `${C.icon("check", "", 12)} ${ok} · ${C.icon("x-circle", "", 12)} ${fail}`;
    else stEl.innerHTML = `${C.icon("check", "", 12)} ${ok} готово`;
  }

  function appendToolRow(text, status, outputText) {
    const group = ensureToolGroup();
    const list = group.querySelector(".tool-group-list");
    const spinIcon = `<img src="vazir_logo/animations/tool-spinner.svg" alt="" width="13" height="13" />`;
    if (status === "running") {
      state.toolStats.total += 1;
      const row = document.createElement("div");
      row.className = "tool-row running";
      row.innerHTML = `<div class="tool-row-line">${spinIcon}<span>${R.escapeHtml(text)}</span></div>`;
      list.appendChild(row);
    } else {
      const pendingRow = Array.from(list.querySelectorAll(".tool-row.running")).shift();
      const ok = status === "ok";
      if (ok) state.toolStats.ok += 1;
      else state.toolStats.fail += 1;
      const targetRow = pendingRow || document.createElement("div");
      if (!pendingRow) {
        state.toolStats.total += 1;
        list.appendChild(targetRow);
      }
      targetRow.className = `tool-row ${ok ? "ok" : "fail"}`;
      targetRow.innerHTML =
        `<div class="tool-row-line">${C.icon(ok ? "check" : "x-circle", "", 13)}<span>${R.escapeHtml(text)}</span></div>` +
        (outputText ? `<pre class="tool-row-out">${R.escapeHtml(outputText)}</pre>` : "");
      if (!ok) group.open = true;
    }
    updateToolGroupSummary();
    scrollFeedBottom(false);
  }

  function appendDiffCard(path, diffText) {
    const feed = el("chat-feed");
    const welcome = feed.querySelector(".welcome-empty");
    if (welcome) welcome.remove();
    const card = document.createElement("div");
    card.className = "diff-card vazir-enter";
    const safePath = R.escapeHtml(path || "diff");
    const stats = R.diffStats(diffText);
    const revertBtn = path
      ? `<button class="btn btn-ghost btn-sm" data-revert="${safePath}">${C.icon("undo", "", 12)}<span>Откатить</span></button>`
      : "";
    card.innerHTML =
      `<div class="diff-head">` +
      `<div class="diff-title-wrap">${C.icon("git-diff", "", 13)}<span class="diff-path" data-open-diff-file="${safePath}">${safePath}</span>` +
      `<span class="diff-stats"><span class="stat-add">+${stats.added}</span><span class="stat-del">-${stats.removed}</span></span></div>` +
      `<div class="diff-actions"><button class="btn btn-ghost btn-sm copy-btn" data-copy-diff>${C.icon("copy", "", 12)}<span>Копировать</span></button>${revertBtn}</div>` +
      `</div>` +
      `<pre class="diff-body">${R.renderDiffLines(diffText)}</pre>`;
    feed.appendChild(card);
    const openNode = card.querySelector("[data-open-diff-file]");
    if (openNode && path) openNode.addEventListener("click", () => viewFile(path));
    const copyBtn = card.querySelector("[data-copy-diff]");
    if (copyBtn) {
      copyBtn.addEventListener("click", () => {
        copyText(diffText, "Diff скопирован");
        copyBtn.classList.add("copied");
        setTimeout(() => copyBtn.classList.remove("copied"), 1000);
      });
    }
    const rb = card.querySelector("[data-revert]");
    if (rb) rb.addEventListener("click", () => restoreFile(path));
    scrollFeedBottom(false);
  }

  function renderWelcome() {
    const feed = el("chat-feed");
    feed.innerHTML =
      `<div class="welcome-empty vazir-enter">` +
      `<div class="welcome-anim-wrap" id="welcome-anim-wrap"></div>` +
      `<p class="welcome-sub">Опишите задачу, прикрепите скриншот (Ctrl+V) или добавьте контекст через <code>@файл</code>.</p>` +
      `<div class="starter-grid">` +
      `<button class="starter-card" data-prompt="Изучи структуру репозитория и кратко объясни архитектуру проекта."><span class="starter-title">${C.icon("cpu", "", 14)}Обзор архитектуры</span><span class="starter-desc">Карта модулей и точек входа</span></button>` +
      `<button class="starter-card" data-prompt="Сделай краткое ревью git diff и укажи потенциальные риски."><span class="starter-title">${C.icon("git-diff", "", 14)}Ревью git diff</span><span class="starter-desc">Поиск багов и регрессий</span></button>` +
      `<button class="starter-card" data-prompt="Запусти тесты проекта и проанализируй ошибки, если они есть."><span class="starter-title">${C.icon("terminal", "", 14)}Запустить тесты</span><span class="starter-desc">Проверка и диагностика падений</span></button>` +
      `<button class="starter-card" data-prompt="Составь пошаговый план реализации задачи через update_plan без правки файлов."><span class="starter-title">${C.icon("list-todo", "", 14)}План задачи</span><span class="starter-desc">Декомпозиция в режиме планирования</span></button>` +
      `</div>` +
      `</div>`;
    const wrap = el("welcome-anim-wrap");
    const tpl = el("tpl-welcome-logo");
    if (wrap && tpl && tpl.content) {
      wrap.appendChild(tpl.content.cloneNode(true));
    } else if (wrap) {
      wrap.innerHTML = `<img class="welcome-anim-logo" src="vazir_logo/animations/vazir_cli_logo_animated_transparent.svg" alt="vazir" />`;
    }
    feed.querySelectorAll(".starter-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        el("chat-input").value = btn.getAttribute("data-prompt") || "";
        autoResizeInput();
        el("chat-input").focus();
      });
    });
    updatePromptOutline();
  }

  function renderMessages(messages) {
    const feed = el("chat-feed");
    feed.innerHTML = "";
    state.streamEl = null;
    state.streamBuf = "";
    finishThinkingBox();
    state.toolGroupEl = null;
    state.turnUserEl = null;
    state.lastAssistantEl = null;

    let rendered = 0;
    const list = messages || [];
    for (let i = 0; i < list.length; i++) {
      const m = list[i];
      if (m.role === "user") {
        state.toolGroupEl = null;
        const txt = m.content === "[Прикреплённое изображение]" ? "Прикреплённое изображение" : m.content;
        if (txt && txt.trim()) {
          appendMessage("user", txt, m.index, { imagesCount: m.images_count || (m.has_images ? 1 : 0) });
          rendered += 1;
        }
      } else if (m.role === "assistant") {
        if (Array.isArray(m.tool_calls) && m.tool_calls.length) {
          for (const tc of m.tool_calls) {
            const nextTool = list.slice(i + 1).find((x) => x.role === "tool" && x.tool_call_id === tc.id);
            const rawOut = nextTool ? String(nextTool.content || "") : "";
            const ok = nextTool ? !rawOut.startsWith("ERROR") && !rawOut.startsWith("FAIL") : true;
            const argsStr = tc.arguments ? JSON.stringify(tc.arguments) : "";
            const shortArgs = argsStr.length > 90 ? argsStr.slice(0, 87) + "..." : argsStr;
            appendToolRow(`${tc.name}(${shortArgs})`, ok ? "ok" : "fail", rawOut.slice(0, 1200));
            rendered += 1;
          }
        }
        if (m.content && m.content.trim()) {
          state.toolGroupEl = null;
          appendMessage("assistant", m.content, m.index);
          rendered += 1;
        }
      }
    }
    if (!rendered) renderWelcome();
    else updatePromptOutline();
    scrollFeedBottom(true);
  }

  function renderPlan(items) {
    const bar = el("plan-bar");
    const box = el("plan-items");
    if (!Array.isArray(items) || !items.length) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    const doneCount = items.filter((it) => it.status === "done").length;
    el("plan-summary").textContent = `${doneCount}/${items.length}`;
    el("plan-progress").style.width = `${Math.round((doneCount / items.length) * 100)}%`;
    const icons = {
      done: C.icon("check", "", 12),
      in_progress: C.icon("circle-dot", "", 12),
      pending: C.icon("circle", "", 12),
    };
    box.innerHTML = items
      .map((it) => {
        const st = it.status || "pending";
        return `<span class="plan-item ${R.escapeHtml(st)}">${icons[st] || icons.pending} ${R.escapeHtml(it.text || "")}</span>`;
      })
      .join("");
  }

  function renderStatus(st) {
    state.status = st || {};
    if (st.live_step !== undefined) state.liveStep = st.live_step || "";
    el("project-name").textContent = st.project_name || "project";
    el("session-heading").textContent = st.session_title || "Новая сессия";

    const access = String(st.access_level || "repo").toLowerCase();
    const badgeAccess = el("badge-access");
    badgeAccess.textContent = access.toUpperCase();
    badgeAccess.className = `badge badge-access ${access}`;
    el("access-select").value = access;

    const planMode = Boolean(st.plan_mode);
    el("badge-plan").classList.toggle("hidden", !planMode);
    el("btn-plan-toggle").textContent = planMode ? "PLAN: ON" : "PLAN: OFF";
    el("btn-plan-toggle").classList.toggle("btn-active", planMode);

    const confirmEdits = Boolean(st.confirm_edits);
    el("btn-confirm-edits").textContent = confirmEdits ? "EDITS: ASK" : "EDITS: AUTO";
    el("btn-confirm-edits").classList.toggle("btn-active", confirmEdits);

    el("badge-taint").classList.toggle("hidden", !st.untrusted_external);

    const modelName = st.active_model || st.last_model || st.selection_mode || "auto";
    el("badge-model").textContent = modelName;
    el("badge-model").classList.remove("hidden");
    el("model-select").value = st.active_model || "auto";
    if (st.selection_mode) el("mode-select").value = st.selection_mode;
    if (st.thinking_level) el("think-select").value = st.thinking_level;

    const canUndo = Boolean(st.undo_available) && !st.busy;
    el("btn-undo").disabled = !canUndo;
    el("btn-undo-top").classList.toggle("hidden", !st.undo_available);
    el("btn-undo-top").disabled = Boolean(st.busy);
    el("btn-compact").disabled = Boolean(st.busy);
    el("btn-retry").classList.toggle("hidden", !state.hasUserMessages || Boolean(st.busy));

    el("btn-cancel").classList.toggle("hidden", !st.busy);
    el("btn-send").disabled = Boolean(st.busy);
    if (!state.pendingConfirmId) {
      setTabStatus(st.busy ? "thinking" : "ready");
    }

    const ctxTok = Number(st.context_tokens || 0);
    const ctxMax = Number(st.context_budget || 120000);
    const pct = ctxMax > 0 ? Math.min(100, Math.round((ctxTok / ctxMax) * 100)) : 0;
    el("ctx-label").textContent = `ctx ${R.formatTokens(ctxTok)} / ${R.formatTokens(ctxMax)} (${pct}%)`;
    el("cost-label").textContent = `$${Number(st.total_cost_usd || 0).toFixed(4)}`;
    const prog = el("ctx-progress");
    prog.style.width = `${pct}%`;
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

    renderPlan(st.plan_items || []);
    renderFiles(st.files || []);
    renderTasks(st.tasks || []);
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
      node.addEventListener("click", () => viewFile(node.getAttribute("data-open-file")));
    });
  }

  function renderRepoFiles() {
    const filter = (el("repo-files-filter").value || "").trim().toLowerCase();
    const box = el("repo-files-list");
    const list = state.repoFiles.filter((f) => !filter || f.toLowerCase().includes(filter)).slice(0, 80);
    if (!list.length) {
      box.innerHTML = `<div class="empty-hint">Файлы не найдены</div>`;
      return;
    }
    box.innerHTML = list
      .map(
        (p) =>
          `<div class="stack-row">` +
          `<span class="stack-row-path" data-repo-file="${R.escapeHtml(p)}" title="${R.escapeHtml(p)}">${R.escapeHtml(p)}</span>` +
          `<button class="msg-action-btn" data-mention-file="${R.escapeHtml(p)}" title="Упомянуть @файл">${C.icon("at-sign", "", 12)}</button>` +
          `</div>`
      )
      .join("");
    box.querySelectorAll("[data-repo-file]").forEach((node) => {
      node.addEventListener("click", () => viewFile(node.getAttribute("data-repo-file")));
    });
    box.querySelectorAll("[data-mention-file]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.getAttribute("data-mention-file");
        const input = el("chat-input");
        input.value = (input.value ? input.value + " " : "") + `@${p} `;
        autoResizeInput();
        input.focus();
      });
    });
  }

  async function loadRepoFiles() {
    try {
      const res = await api("/api/files");
      state.repoFiles = res.files || [];
      renderRepoFiles();
    } catch (_) {
      el("repo-files-list").innerHTML = `<div class="empty-hint">Недоступно</div>`;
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
          `<span class="stack-row-path" title="${R.escapeHtml(t.command)}">${R.escapeHtml(t.id)} · ${R.escapeHtml(t.status)}</span>` +
          (t.running
            ? `<button class="btn btn-danger btn-sm" data-stop-task="${R.escapeHtml(t.id)}">Stop</button>`
            : `<span>${R.escapeHtml(t.uptime_sec)}s</span>`) +
          `</div>`
      )
      .join("");
    box.querySelectorAll("[data-stop-task]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/tasks/${encodeURIComponent(btn.getAttribute("data-stop-task"))}/stop`, { method: "POST" });
        refreshState();
      });
    });
  }

  async function loadCheckpoints() {
    const res = await api("/api/checkpoints");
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
          const r = await api("/api/checkpoints/restore", {
            method: "POST",
            body: { checkpoint_id: btn.getAttribute("data-cp") },
          });
          toast(r.message || "Чекпоинт восстановлен", "ok");
          refreshState();
          loadCheckpoints();
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
  }

  async function restoreFile(path) {
    try {
      const r = await api("/api/checkpoints/restore", { method: "POST", body: { path } });
      toast(r.message || `Файл откачен: ${path}`, "ok");
      refreshState();
    } catch (err) {
      toast(`Не удалось откатить ${path}: ${err.message}`, "err");
    }
  }

  async function undoLastTask() {
    try {
      const r = await api("/api/undo", { method: "POST" });
      renderStatus(r.status);
      loadCheckpoints();
      toast(r.message || "Последняя задача откачена", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function retryLastTurn() {
    try {
      const r = await api("/api/retry", { method: "POST", body: {} });
      if (Array.isArray(r.messages)) renderMessages(r.messages);
      state.turnUserEl = appendMessage("user", r.prompt || "");
      state.toolGroupEl = null;
      state.streamEl = null;
      state.lastAssistantEl = null;
      state.liveStep = "Повтор запроса...";
      setTabStatus("thinking");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function compactHistory() {
    try {
      const r = await api("/api/compact", { method: "POST" });
      renderStatus(r.status);
      if (Array.isArray(r.messages)) renderMessages(r.messages);
      toast(r.message || "История сжата", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function openGitModal() {
    el("git-modal").classList.remove("hidden");
    await refreshGitModal();
  }

  async function refreshGitModal() {
    try {
      const [st, df] = await Promise.all([api("/api/git/status"), api("/api/diff")]);
      el("git-status-body").textContent = st.summary || "Рабочая копия чиста.";
      el("git-diff-body").innerHTML = R.renderDiffLines(df.diff || "Изменений нет.");
    } catch (err) {
      el("git-status-body").textContent = err.message;
    }
  }

  async function exportSessionMd() {
    try {
      const sid = state.status.session_id || "current";
      const r = await api(`/api/sessions/${encodeURIComponent(sid)}/export?format=md`);
      const blob = new Blob([r.content || ""], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = r.filename || "vazir_session.md";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast(`Экспортировано: ${a.download}`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function viewFile(path) {
    try {
      const res = await api(`/api/file?path=${encodeURIComponent(path)}`);
      state.viewerFilePath = path;
      el("viewer-title").textContent = path;
      el("viewer-range-box").classList.remove("hidden");
      el("viewer-line-start").value = "";
      el("viewer-line-end").value = "";
      el("viewer-body").dataset.rawText = res.content || "";
      el("viewer-body").textContent = res.content || "";
      el("viewer-modal").classList.remove("hidden");
    } catch (err) {
      toast(err.message, "err");
    }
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
          await api(`/api/sessions/${encodeURIComponent(sessionObj.id)}`, {
            method: "PATCH",
            body: { title: nextTitle },
          });
          toast("Сессия переименована", "ok");
        } catch (err) {
          toast(err.message, "err");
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
    box.innerHTML = list
      .map(
        (s) =>
          `<div class="session-item ${s.id === activeId ? "active" : ""}" data-sid="${R.escapeHtml(s.id)}">` +
          `<div style="min-width:0;flex:1">` +
          `<div class="session-title">${R.escapeHtml(s.title || s.id)}</div>` +
          `<div class="session-meta">${s.message_count} msgs · $${Number(s.total_cost_usd || 0).toFixed(4)}</div>` +
          `</div>` +
          `<div class="session-row-actions">` +
          `<button class="session-act-btn" data-ren-sid="${R.escapeHtml(s.id)}" title="Переименовать">${C.icon("edit-pencil", "", 13)}</button>` +
          `<button class="session-del" data-del-sid="${R.escapeHtml(s.id)}" title="Удалить">${C.icon("trash", "", 13)}</button>` +
          `</div>` +
          `</div>`
      )
      .join("");
    box.querySelectorAll("[data-sid]").forEach((row) => {
      const sid = row.getAttribute("data-sid");
      const sObj = list.find((x) => x.id === sid);
      row.addEventListener("click", (ev) => {
        if (ev.target.closest("[data-del-sid]") || ev.target.closest("[data-ren-sid]") || ev.target.tagName === "INPUT") return;
        closeMobileDrawer();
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
        await api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
        loadSessions();
      });
    });
  }

  async function loadSessions() {
    const res = await api("/api/sessions");
    state.sessions = res.sessions || [];
    renderSessionsList(res.active_id || state.status.session_id);
  }

  async function loadSession(sid) {
    try {
      const res = await api(`/api/sessions/${encodeURIComponent(sid)}`);
      renderStatus(res.status);
      renderMessages(res.messages);
      loadSessions();
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function newSession() {
    try {
      const res = await api("/api/sessions/new", { method: "POST", body: { title: "Новая сессия" } });
      renderStatus(res.status);
      renderMessages([]);
      loadSessions();
      closeMobileDrawer();
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function forkSession(messageIndex) {
    try {
      const res = await api("/api/sessions/fork", {
        method: "POST",
        body: { message_index: messageIndex },
      });
      renderStatus(res.status);
      renderMessages(res.messages);
      loadSessions();
      toast("Создана альтернативная ветка сессии (Fork)", "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function loadModels() {
    const res = await api("/api/models");
    const sel = el("model-select");
    const opts = [`<option value="auto">auto (каскад)</option>`];
    for (const m of res.models || []) {
      opts.push(`<option value="${R.escapeHtml(m.name)}">${R.escapeHtml(m.name)} (${R.escapeHtml(m.provider)})</option>`);
    }
    sel.innerHTML = opts.join("");
    sel.value = res.active_model || "auto";
  }

  async function refreshState() {
    const st = await api("/api/state");
    renderStatus(st);
  }

  async function loadInitialMessages() {
    const res = await api("/api/messages");
    if (res.status) renderStatus(res.status);
    renderMessages(res.messages || []);
  }

  function renderAttachments() {
    const bar = el("attachments-bar");
    if (!state.attachments.length) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    bar.classList.remove("hidden");
    bar.innerHTML = state.attachments
      .map(
        (a, i) =>
          `<span class="attach-pill">` +
          `<img class="attach-thumb" src="${a.preview}" alt="${R.escapeHtml(a.label)}" />` +
          `<span>${R.escapeHtml(a.label)}</span>` +
          `<button type="button" data-rm-att="${i}" title="Удалить">${C.icon("close", "", 12)}</button></span>`
      )
      .join("");
    bar.querySelectorAll("[data-rm-att]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.attachments.splice(Number(btn.getAttribute("data-rm-att")), 1);
        renderAttachments();
      });
    });
  }

  const slashCommands = [
    { cmd: "/diff", hint: "Git статус, diff и коммит", run: () => openGitModal() },
    { cmd: "/plan", hint: "Переключить PLAN mode", run: () => el("btn-plan-toggle").click() },
    { cmd: "/undo", hint: "Откатить последнюю задачу", run: () => undoLastTask() },
    { cmd: "/retry", hint: "Повторить последний запрос", run: () => retryLastTurn() },
    { cmd: "/compact", hint: "Сжать историю контекста", run: () => compactHistory() },
    { cmd: "/settings", hint: "Открыть настройки", run: () => { window.location.href = C.authUrl("settings.html"); } },
    { cmd: "/doctor", hint: "Проверить модели (--ping)", run: () => el("btn-doctor-ping").click() },
    { cmd: "/new", hint: "Создать новую сессию", run: () => newSession() },
    { cmd: "/export", hint: "Экспорт сессии в Markdown", run: () => exportSessionMd() },
    { cmd: "/untaint", hint: "Сбросить флаг [TAINT]", run: () => el("badge-taint").click() },
  ];

  function hideAutocomplete() {
    el("autocomplete-menu").classList.add("hidden");
    state.acItems = [];
    state.acMode = "";
  }

  function renderAutocomplete() {
    const menu = el("autocomplete-menu");
    if (!state.acItems.length) {
      hideAutocomplete();
      return;
    }
    menu.classList.remove("hidden");
    menu.innerHTML = state.acItems
      .map(
        (it, idx) =>
          `<div class="ac-item ${idx === state.acIndex ? "active" : ""}" data-ac-idx="${idx}">` +
          `<span>${R.escapeHtml(it.label)}</span><span class="ac-hint">${R.escapeHtml(it.hint || "")}</span></div>`
      )
      .join("");
    menu.querySelectorAll("[data-ac-idx]").forEach((row) => {
      row.addEventListener("mousedown", (ev) => {
        ev.preventDefault();
        applyAutocomplete(Number(row.getAttribute("data-ac-idx")));
      });
    });
  }

  function applyAutocomplete(idx) {
    const item = state.acItems[idx];
    if (!item) return;
    const ta = el("chat-input");
    if (state.acMode === "slash" && item.run) {
      ta.value = "";
      autoResizeInput();
      hideAutocomplete();
      item.run();
      return;
    }
    if (state.acMode === "file" && state.acRange) {
      const val = ta.value;
      const before = val.slice(0, state.acRange.start);
      const after = val.slice(state.acRange.end);
      const inserted = `@${item.label} `;
      ta.value = before + inserted + after;
      const pos = before.length + inserted.length;
      ta.setSelectionRange(pos, pos);
      autoResizeInput();
    }
    hideAutocomplete();
    ta.focus();
  }

  async function updateAutocomplete() {
    const ta = el("chat-input");
    const val = ta.value;
    const pos = ta.selectionStart || 0;
    const head = val.slice(0, pos);

    const slashMatch = head.match(/^\/([^\s]*)$/);
    if (slashMatch) {
      const q = slashMatch[1].toLowerCase();
      state.acMode = "slash";
      state.acIndex = 0;
      state.acItems = slashCommands
        .filter((c) => c.cmd.slice(1).includes(q) || c.hint.toLowerCase().includes(q))
        .map((c) => ({ label: c.cmd, hint: c.hint, run: c.run }));
      renderAutocomplete();
      return;
    }

    const fileMatch = head.match(/(^|\s)@([^\s@]*)$/);
    if (fileMatch) {
      const q = fileMatch[2].toLowerCase();
      if (!state.repoFiles.length) await loadRepoFiles();
      state.acMode = "file";
      state.acIndex = 0;
      state.acRange = { start: pos - fileMatch[2].length - 1, end: pos };
      state.acItems = state.repoFiles
        .filter((p) => !q || p.toLowerCase().includes(q))
        .slice(0, 12)
        .map((p) => ({ label: p, hint: "файл" }));
      renderAutocomplete();
      return;
    }

    hideAutocomplete();
  }

  async function sendChat() {
    const input = el("chat-input");
    const text = input.value.trim();
    if (text.startsWith("/") && !text.includes(" ")) {
      const match = slashCommands.find((c) => c.cmd === text.toLowerCase());
      if (match) {
        input.value = "";
        autoResizeInput();
        hideAutocomplete();
        match.run();
        return;
      }
    }
    const images = state.attachments.map((a) => ({ mime_type: a.mime_type, data: a.data }));
    const thumbs = state.attachments.map((a) => a.preview);
    if (!text && !images.length) return;

    input.value = "";
    autoResizeInput();
    hideAutocomplete();
    state.attachments = [];
    renderAttachments();

    state.toolGroupEl = null;
    state.streamEl = null;
    state.lastAssistantEl = null;
    state.stickToBottom = true;
    state.liveStep = "Отправка...";
    state.turnUserEl = appendMessage("user", text || "Прикреплённое изображение", null, { thumbs });
    setTabStatus("thinking");
    try {
      await api("/api/chat", { method: "POST", body: { message: text, images } });
    } catch (err) {
      appendMessage("error", err.message);
      setTabStatus("ready");
    }
  }

  function showConfirmModal(payload) {
    state.pendingConfirmId = payload.id;
    el("confirm-title").textContent =
      payload.kind === "edit" ? `Подтвердить правку: ${payload.title}` : "Подтвердить команду";
    const detailEl = el("confirm-detail");
    if (payload.kind === "edit" && payload.detail) {
      detailEl.innerHTML = R.renderDiffLines(payload.detail);
    } else {
      detailEl.textContent = payload.detail || payload.title || "";
    }
    el("confirm-taint-warn").classList.toggle("hidden", !payload.tainted);
    el("btn-confirm-allow-all").disabled = Boolean(payload.tainted);
    el("confirm-modal").classList.remove("hidden");
    setTabStatus("confirm");
    notifyBackground("vazir: требуется подтверждение", payload.title || "");
  }

  async function answerConfirm(choice) {
    const cid = state.pendingConfirmId;
    state.pendingConfirmId = null;
    el("confirm-modal").classList.add("hidden");
    setTabStatus("thinking");
    if (!cid) return;
    try {
      await api("/api/confirm", { method: "POST", body: { id: cid, choice } });
    } catch (err) {
      appendMessage("error", err.message);
    }
  }

  function filterChatMessages(query) {
    const q = query.trim().toLowerCase();
    const msgs = Array.from(el("chat-feed").querySelectorAll(".msg"));
    let hits = 0;
    let firstHit = null;
    for (const node of msgs) {
      node.classList.remove("search-dim", "search-hit");
      if (!q) continue;
      const raw = (node.dataset.rawContent || node.textContent || "").toLowerCase();
      if (raw.includes(q)) {
        node.classList.add("search-hit");
        hits += 1;
        if (!firstHit) firstHit = node;
      } else {
        node.classList.add("search-dim");
      }
    }
    el("chat-search-count").textContent = q ? `Найдено: ${hits}` : "";
    if (firstHit) firstHit.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  const paletteCommands = [
    { label: "Новая сессия", hint: "/new", run: () => newSession() },
    { label: "Открыть настройки", hint: "settings", run: () => { window.location.href = C.authUrl("settings.html"); } },
    { label: "Git: статус, diff и коммит", hint: "/diff", run: () => openGitModal() },
    { label: "Повторить последний запрос", hint: "/retry", run: () => retryLastTurn() },
    { label: "Сжать историю контекста", hint: "/compact", run: () => compactHistory() },
    { label: "Откатить последнюю задачу", hint: "/undo", run: () => undoLastTask() },
    { label: "Экспорт сессии в Markdown", hint: "/export", run: () => exportSessionMd() },
    { label: "Doctor --ping", hint: "health", run: () => el("btn-doctor-ping").click() },
    { label: "Переключить PLAN mode", hint: "/plan", run: () => el("btn-plan-toggle").click() },
    { label: "Переключить тему (Dark/Light)", hint: "theme", run: () => { state.theme = C.applyTheme(state.theme === "dark" ? "light" : "dark"); } },
    { label: "Сбросить [TAINT]", hint: "/untaint", run: () => el("badge-taint").click() },
    { label: "Скрыть/показать панель", hint: "layout", run: () => el("app-shell").classList.toggle("right-collapsed") },
  ];

  function openPalette() {
    el("palette-modal").classList.remove("hidden");
    el("palette-input").value = "";
    state.paletteIndex = 0;
    renderPalette("");
    el("palette-input").focus();
  }

  function renderPalette(q) {
    const low = q.trim().toLowerCase();
    const box = el("palette-list");
    const items = paletteCommands.filter((c) => !low || c.label.toLowerCase().includes(low) || c.hint.includes(low));
    state.paletteFiltered = items;
    if (state.paletteIndex >= items.length) state.paletteIndex = Math.max(0, items.length - 1);
    box.innerHTML = items
      .map(
        (c, idx) =>
          `<div class="palette-item ${idx === state.paletteIndex ? "active" : ""}" data-pidx="${idx}">` +
          `<span>${R.escapeHtml(c.label)}</span><span class="session-meta">${R.escapeHtml(c.hint)}</span></div>`
      )
      .join("");
    box.querySelectorAll("[data-pidx]").forEach((row) => {
      row.addEventListener("click", () => {
        el("palette-modal").classList.add("hidden");
        items[Number(row.getAttribute("data-pidx"))].run();
      });
    });
  }

  function connectSSE() {
    if (state.source) state.source.close();
    const es = new EventSource(C.authUrl("/api/stream"));
    state.source = es;

    es.addEventListener("state", (ev) => {
      renderStatus(JSON.parse(ev.data));
    });
    es.addEventListener("thinking_start", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      state.liveStep = data.live_step || "Размышляю...";
      ensureThinkingBox();
      setTabStatus("thinking");
    });
    es.addEventListener("thinking", (ev) => {
      const data = JSON.parse(ev.data);
      const box = ensureThinkingBox();
      box.querySelector("pre").textContent += data.text || "";
      setTabStatus("thinking");
    });
    es.addEventListener("thinking_stream_end", () => {
      finishThinkingBox();
    });
    es.addEventListener("token", (ev) => {
      const data = JSON.parse(ev.data);
      if (!state.streamEl) {
        finishThinkingBox();
        state.liveStep = "Генерирую ответ...";
        state.streamBuf = "";
        state.streamEl = appendMessage("assistant", "");
        state.streamEl.classList.add("streaming");
      }
      state.streamBuf += data.text || "";
      state.streamEl.dataset.rawContent = state.streamBuf;
      state.streamEl.querySelector(".msg-body").innerHTML = R.renderMarkdown(state.streamBuf);
      scrollFeedBottom(false);
    });
    es.addEventListener("stream_end", () => {
      if (state.streamEl) {
        state.streamEl.classList.remove("streaming");
        state.lastAssistantEl = state.streamEl;
      }
      state.streamEl = null;
      state.streamBuf = "";
    });
    es.addEventListener("tool_call", (ev) => {
      finishThinkingBox();
      if (state.streamEl) {
        state.streamEl.classList.remove("streaming");
        state.lastAssistantEl = state.streamEl;
        state.streamEl = null;
      }
      const data = JSON.parse(ev.data);
      if (data.live_step) state.liveStep = data.live_step;
      appendToolRow(data.message || "", "running");
    });
    es.addEventListener("tool_result", (ev) => {
      const data = JSON.parse(ev.data);
      if (data.live_step) state.liveStep = data.live_step;
      appendToolRow(data.message || "", data.ok ? "ok" : "fail");
    });
    es.addEventListener("diff", (ev) => {
      const data = JSON.parse(ev.data);
      appendDiffCard(data.path || "", data.diff || "");
    });
    es.addEventListener("plan", (ev) => {
      const data = JSON.parse(ev.data);
      renderPlan(data.items || []);
    });
    es.addEventListener("confirm_request", (ev) => {
      showConfirmModal(JSON.parse(ev.data));
    });
    es.addEventListener("error", (ev) => {
      if (ev.data) {
        try {
          const data = JSON.parse(ev.data);
          appendMessage("error", data.message || "Ошибка");
        } catch (_) {}
      }
    });
    es.addEventListener("done", (ev) => {
      const data = JSON.parse(ev.data);
      const elapsed = state.statusStartTs ? (Date.now() - state.statusStartTs) / 1000 : 0;
      finishThinkingBox();
      if (state.streamEl) {
        state.streamEl.classList.remove("streaming");
        state.lastAssistantEl = state.streamEl;
        state.streamEl = null;
      }
      state.streamBuf = "";
      if (Array.isArray(data.messages)) {
        const msgs = data.messages;
        const lastUser = [...msgs].reverse().find((m) => m.role === "user");
        const lastAsst = [...msgs].reverse().find((m) => m.role === "assistant" && m.content && m.content.trim());
        if (state.turnUserEl && lastUser) {
          attachMessageActions(state.turnUserEl, "user", state.turnUserEl.dataset.rawContent, lastUser.index);
        }
        if (state.lastAssistantEl && lastAsst) {
          attachMessageActions(state.lastAssistantEl, "assistant", lastAsst.content, lastAsst.index);
        } else if (!state.lastAssistantEl && lastAsst && !data.cancelled) {
          appendMessage("assistant", lastAsst.content, lastAsst.index);
        }
      }
      if (data.cancelled) {
        appendMessage("error", data.answer || "Задача остановлена пользователем.");
      } else if (elapsed >= 15) {
        notifyBackground("vazir: задача завершена", data.answer || "Ответ готов");
      }
      state.turnUserEl = null;
      state.lastAssistantEl = null;
      state.toolGroupEl = null;
      if (data.status) renderStatus(data.status);
      updatePromptOutline();
      loadSessions();
      loadCheckpoints();
      loadRepoFiles();
      setTabStatus("ready");
    });
  }

  function addImageFile(file) {
    if (!file || !file.type || !file.type.startsWith("image/")) return false;
    const reader = new FileReader();
    reader.onload = () => {
      const raw = String(reader.result || "");
      const b64 = raw.includes(",") ? raw.split(",", 2)[1] : raw;
      state.attachments.push({
        label: file.name || "screenshot.png",
        mime_type: file.type,
        data: b64,
        preview: raw,
      });
      renderAttachments();
    };
    reader.readAsDataURL(file);
    return true;
  }

  function handleDroppedFiles(fileList) {
    for (const file of Array.from(fileList || [])) {
      if (!addImageFile(file)) {
        const input = el("chat-input");
        input.value = (input.value ? input.value + " " : "") + `@${file.name} `;
        autoResizeInput();
        input.focus();
      }
    }
  }

  function openMobileDrawer() {
    el("sidebar-left").classList.add("open");
    el("drawer-backdrop").classList.remove("hidden");
  }

  function closeMobileDrawer() {
    el("sidebar-left").classList.remove("open");
    el("drawer-backdrop").classList.add("hidden");
  }

  function bindEvents() {
    C.bindNavTokenLinks();
    el("btn-theme").addEventListener("click", () => {
      state.theme = C.applyTheme(state.theme === "dark" ? "light" : "dark");
    });
    el("btn-submit-mode").addEventListener("click", () => {
      applySubmitMode(state.submitMode === "enter" ? "ctrl+enter" : "enter");
    });

    el("btn-mobile-menu").addEventListener("click", openMobileDrawer);
    el("btn-close-left").addEventListener("click", closeMobileDrawer);
    el("drawer-backdrop").addEventListener("click", closeMobileDrawer);

    el("btn-new-session").addEventListener("click", newSession);
    el("btn-send").addEventListener("click", sendChat);
    el("btn-retry").addEventListener("click", retryLastTurn);
    el("btn-cancel").addEventListener("click", () => api("/api/cancel", { method: "POST" }));
    el("btn-toggle-right").addEventListener("click", () => el("app-shell").classList.toggle("right-collapsed"));
    el("btn-palette").addEventListener("click", openPalette);
    el("btn-diff").addEventListener("click", openGitModal);
    el("btn-git-panel").addEventListener("click", openGitModal);
    el("btn-undo").addEventListener("click", undoLastTask);
    el("btn-undo-top").addEventListener("click", undoLastTask);
    el("btn-compact").addEventListener("click", compactHistory);
    el("btn-export-md").addEventListener("click", exportSessionMd);

    el("btn-search-chat").addEventListener("click", () => {
      const bar = el("chat-search-bar");
      bar.classList.toggle("hidden");
      if (!bar.classList.contains("hidden")) el("chat-search-input").focus();
      else filterChatMessages("");
    });
    el("btn-chat-search-close").addEventListener("click", () => {
      el("chat-search-bar").classList.add("hidden");
      el("chat-search-input").value = "";
      filterChatMessages("");
    });
    el("chat-search-input").addEventListener("input", (ev) => filterChatMessages(ev.target.value));

    el("session-search").addEventListener("input", () => renderSessionsList(state.status.session_id));
    el("repo-files-filter").addEventListener("input", renderRepoFiles);

    el("access-select").addEventListener("change", async (ev) => {
      const r = await api("/api/settings", { method: "POST", body: { access_level: ev.target.value } });
      renderStatus(r.status);
    });
    el("model-select").addEventListener("change", async (ev) => {
      const r = await api("/api/models/select", { method: "POST", body: { model: ev.target.value } });
      renderStatus(r.status);
    });
    el("mode-select").addEventListener("change", async (ev) => {
      const r = await api("/api/settings", { method: "POST", body: { selection_mode: ev.target.value } });
      renderStatus(r.status);
    });
    el("think-select").addEventListener("change", async (ev) => {
      const r = await api("/api/settings", { method: "POST", body: { thinking_level: ev.target.value } });
      renderStatus(r.status);
    });
    el("btn-plan-toggle").addEventListener("click", async () => {
      const r = await api("/api/settings", { method: "POST", body: { plan_mode: !state.status.plan_mode } });
      renderStatus(r.status);
    });
    el("btn-confirm-edits").addEventListener("click", async () => {
      const r = await api("/api/settings", { method: "POST", body: { confirm_edits: !state.status.confirm_edits } });
      renderStatus(r.status);
    });
    el("badge-taint").addEventListener("click", async () => {
      const r = await api("/api/settings", { method: "POST", body: { untaint: true } });
      renderStatus(r.status);
      toast("Флаг TAINT сброшен", "ok");
    });
    el("btn-doctor-ping").addEventListener("click", async () => {
      state.viewerFilePath = "";
      el("viewer-range-box").classList.add("hidden");
      el("viewer-title").textContent = "Doctor --ping";
      el("viewer-body").dataset.rawText = "";
      el("viewer-body").textContent = "Выполняется проверка моделей...";
      el("viewer-modal").classList.remove("hidden");
      const r = await api("/api/doctor/ping", { method: "POST" });
      const txt = (r.checks || []).map((c) => `[${c.status}] ${c.category}: ${c.message}`).join("\n");
      el("viewer-body").dataset.rawText = txt;
      el("viewer-body").textContent = txt;
    });

    el("btn-confirm-deny").addEventListener("click", () => answerConfirm("deny"));
    el("btn-confirm-allow").addEventListener("click", () => answerConfirm("allow"));
    el("btn-confirm-allow-all").addEventListener("click", () => answerConfirm("allow_all"));
    el("btn-viewer-close").addEventListener("click", () => el("viewer-modal").classList.add("hidden"));
    el("btn-viewer-copy").addEventListener("click", () => {
      copyText(el("viewer-body").dataset.rawText || el("viewer-body").textContent || "", "Содержимое скопировано");
    });
    el("btn-viewer-mention").addEventListener("click", () => {
      if (!state.viewerFilePath) return;
      const s = el("viewer-line-start").value.trim();
      const e = el("viewer-line-end").value.trim();
      let ref = `@${state.viewerFilePath}`;
      if (s && e) ref += `:L${s}-L${e}`;
      else if (s) ref += `:L${s}`;
      const ta = el("chat-input");
      ta.value = (ta.value ? ta.value + " " : "") + ref + " ";
      autoResizeInput();
      el("viewer-modal").classList.add("hidden");
      ta.focus();
    });

    el("btn-git-close").addEventListener("click", () => el("git-modal").classList.add("hidden"));
    el("btn-git-refresh").addEventListener("click", refreshGitModal);
    el("btn-git-stage-all").addEventListener("click", async () => {
      try {
        const r = await api("/api/git/commit", { method: "POST", body: { action: "stage_all" } });
        toast(r.message || "Staged", "ok");
        refreshGitModal();
      } catch (err) {
        toast(err.message, "err");
      }
    });
    el("btn-git-gen-msg").addEventListener("click", async () => {
      try {
        const r = await api("/api/git/commit", { method: "POST", body: { action: "generate" } });
        el("git-commit-msg").value = r.message || "";
        toast("Сообщение сгенерировано", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });
    el("btn-git-commit").addEventListener("click", async () => {
      const msg = el("git-commit-msg").value.trim();
      if (!msg) return toast("Введите сообщение коммита", "err");
      try {
        const r = await api("/api/git/commit", { method: "POST", body: { action: "commit", message: msg } });
        el("git-commit-msg").value = "";
        toast(r.message || "Коммит создан", "ok");
        refreshGitModal();
      } catch (err) {
        toast(err.message, "err");
      }
    });

    ["palette-modal", "viewer-modal", "git-modal"].forEach((mid) => {
      el(mid).addEventListener("click", (ev) => {
        if (ev.target === el(mid)) el(mid).classList.add("hidden");
      });
    });

    el("palette-input").addEventListener("input", (ev) => {
      state.paletteIndex = 0;
      renderPalette(ev.target.value);
    });
    el("palette-input").addEventListener("keydown", (ev) => {
      if (!state.paletteFiltered.length) return;
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        state.paletteIndex = (state.paletteIndex + 1) % state.paletteFiltered.length;
        renderPalette(el("palette-input").value);
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        state.paletteIndex = (state.paletteIndex - 1 + state.paletteFiltered.length) % state.paletteFiltered.length;
        renderPalette(el("palette-input").value);
      } else if (ev.key === "Enter") {
        ev.preventDefault();
        const picked = state.paletteFiltered[state.paletteIndex];
        if (picked) {
          el("palette-modal").classList.add("hidden");
          picked.run();
        }
      }
    });

    const feed = el("chat-feed");
    feed.addEventListener("scroll", () => {
      const dist = feed.scrollHeight - feed.scrollTop - feed.clientHeight;
      state.stickToBottom = dist < 80;
      el("btn-scroll-bottom").classList.toggle("hidden", state.stickToBottom);
    });
    feed.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-copy-code]");
      if (!btn) return;
      const block = btn.closest(".code-block");
      const codeEl = block ? block.querySelector("code") : null;
      if (codeEl) {
        copyText(codeEl.textContent || "", "Код скопирован");
        btn.classList.add("copied");
        btn.innerHTML = `${C.icon("check", "", 13)}<span>Скопировано</span>`;
        setTimeout(() => {
          btn.classList.remove("copied");
          btn.innerHTML = `${C.icon("copy", "", 13)}<span>Копировать</span>`;
        }, 1400);
      }
    });
    el("btn-scroll-bottom").addEventListener("click", () => {
      state.stickToBottom = true;
      scrollFeedBottom(true);
    });

    const ta = el("chat-input");
    ta.addEventListener("input", () => {
      autoResizeInput();
      updateAutocomplete();
    });
    ta.addEventListener("paste", (ev) => {
      const items = ev.clipboardData && ev.clipboardData.items;
      if (!items) return;
      for (const it of items) {
        if (it.type && it.type.startsWith("image/")) {
          const f = it.getAsFile();
          if (f) addImageFile(f);
        }
      }
    });
    ta.addEventListener("keydown", (ev) => {
      const acOpen = !el("autocomplete-menu").classList.contains("hidden");
      if (acOpen && state.acItems.length) {
        if (ev.key === "ArrowDown") {
          ev.preventDefault();
          state.acIndex = (state.acIndex + 1) % state.acItems.length;
          renderAutocomplete();
          return;
        }
        if (ev.key === "ArrowUp") {
          ev.preventDefault();
          state.acIndex = (state.acIndex - 1 + state.acItems.length) % state.acItems.length;
          renderAutocomplete();
          return;
        }
        if (ev.key === "Enter" || ev.key === "Tab") {
          ev.preventDefault();
          applyAutocomplete(state.acIndex);
          return;
        }
        if (ev.key === "Escape") {
          ev.preventDefault();
          hideAutocomplete();
          return;
        }
      }
      if (state.submitMode === "enter" && ev.key === "Enter" && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey) {
        ev.preventDefault();
        sendChat();
      }
    });

    el("file-picker").addEventListener("change", (ev) => {
      handleDroppedFiles(ev.target.files);
      ev.target.value = "";
    });

    const dz = el("drop-zone");
    dz.addEventListener("dragover", (ev) => {
      ev.preventDefault();
      el("drop-overlay").classList.remove("hidden");
    });
    dz.addEventListener("dragleave", (ev) => {
      if (!dz.contains(ev.relatedTarget)) el("drop-overlay").classList.add("hidden");
    });
    dz.addEventListener("drop", (ev) => {
      ev.preventDefault();
      el("drop-overlay").classList.add("hidden");
      handleDroppedFiles(ev.dataTransfer.files);
    });

    document.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
        ev.preventDefault();
        sendChat();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        openPalette();
      } else if (ev.key === "Escape") {
        if (!el("autocomplete-menu").classList.contains("hidden")) {
          hideAutocomplete();
        } else if (!el("palette-modal").classList.contains("hidden")) {
          el("palette-modal").classList.add("hidden");
        } else if (!el("git-modal").classList.contains("hidden")) {
          el("git-modal").classList.add("hidden");
        } else if (!el("viewer-modal").classList.contains("hidden")) {
          el("viewer-modal").classList.add("hidden");
        } else if (!el("confirm-modal").classList.contains("hidden")) {
          answerConfirm("deny");
        } else if (state.status.busy) {
          api("/api/cancel", { method: "POST" });
        }
      }
    });
  }

  async function boot() {
    state.theme = C.applyTheme(state.theme);
    applySubmitMode(state.submitMode);
    bindEvents();
    await Promise.all([loadInitialMessages(), loadModels(), loadSessions(), loadCheckpoints(), loadRepoFiles()]);
    connectSSE();
    setInterval(() => refreshState().catch(() => {}), 8000);
  }

  boot().catch((err) => appendMessage("error", `Ошибка инициализации Web UI: ${err.message}`));
})();
