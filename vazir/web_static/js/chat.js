/* Лента чата, стриминг, инструменты (+ живой вывод cmd_line), очередь сообщений и автодополнение. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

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
        C.copyText(rawContent, "Сообщение скопировано");
        copyBtn.classList.add("copied");
        setTimeout(() => copyBtn.classList.remove("copied"), 1000);
      });
      actions.appendChild(copyBtn);
    }
    if (role === "user" && rawContent) {
      const editBtn = document.createElement("button");
      editBtn.className = "msg-action-btn";
      editBtn.innerHTML = `${C.icon("edit-pencil", "", 12)}<span>Изменить</span>`;
      editBtn.addEventListener("click", () => {
        el("chat-input").value = rawContent;
        A.autoResizeInput();
        el("chat-input").focus();
      });
      actions.appendChild(editBtn);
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
    const headLabelHtml = role === "assistant"
      ? `<span class="msg-agent-head"><img class="msg-agent-anim" src="vazir_logo/vazir_mark.svg" alt="" width="16" height="16" /><span>${R.escapeHtml(label)}</span></span>`
      : `<span>${R.escapeHtml(label)}</span>`;
    const bodyHtml = role === "assistant" ? R.renderMarkdown(content) : R.escapeHtml(content).replace(/\n/g, "<br>");
    card.innerHTML =
      `<div class="msg-head">${headLabelHtml}<div class="msg-actions"></div></div>` +
      thumbsHtml +
      `<div class="msg-body">${bodyHtml}</div>`;
    card.dataset.rawContent = content || "";
    if (role === "user" && (content || "").length > 700) {
      card.classList.add("collapsed");
      card.insertAdjacentHTML("beforeend", `<button class="msg-action-btn" data-expand>Показать полностью</button>`);
    }
    attachMessageActions(card, role, content, index);
    feed.appendChild(card);
    if (role === "user") updatePromptOutline();
    A.scrollFeedBottom(false);
    return card;
  }

  function setAssistantStreaming(card, isStreaming) {
  if (!card) return;
  card.classList.toggle("streaming", Boolean(isStreaming));
  const img = card.querySelector(".msg-agent-anim");
  if (img) {
    img.src = isStreaming
      ? "vazir_logo/animations/vazir-thinking-loader.svg"
      : "vazir_logo/vazir_mark.svg";
    img.width = isStreaming ? 18 : 16;
    img.height = isStreaming ? 18 : 16;
  }
}

async function steerChat() {
  const input = el("chat-input");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  A.autoResizeInput();
  hideAutocomplete();
  try {
    await C.api("/api/steer", {
      method: "POST",
      body: { message: text, session_id: state.status.session_id || "" },
    });
    appendToolRow(`↳ Направлено: ${text.slice(0, 80)}`, "ok");
    C.toast("Корректировка передана агенту", "ok");
  } catch (err) {
    C.toast(err.message, "err");
  }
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
      const pre = state.thinkingEl.querySelector("pre");
      if (!pre || !pre.textContent.trim()) {
        state.thinkingEl.remove();
        state.thinkingEl = null;
        return;
      }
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
      const prevOut = targetRow.querySelector(".tool-row-out");
      const finalOut = outputText || (prevOut ? prevOut.textContent : "");
      targetRow.className = `tool-row ${ok ? "ok" : "fail"}`;
      targetRow.innerHTML =
        `<div class="tool-row-line">${C.icon(ok ? "check" : "x-circle", "", 13)}<span>${R.escapeHtml(text)}</span></div>` +
        (finalOut ? `<pre class="tool-row-out">${R.escapeHtml(finalOut)}</pre>` : "");
      if (!ok) group.open = true;
    }
    updateToolGroupSummary();
    A.scrollFeedBottom(false);
  }

  function appendCmdLine(line) {
    const group = state.toolGroupEl;
    if (!group) return;
    const list = group.querySelector(".tool-group-list");
    const running = list ? list.querySelector(".tool-row.running") : null;
    if (!running) return;
    let out = running.querySelector(".tool-row-out");
    if (!out) {
      out = document.createElement("pre");
      out.className = "tool-row-out";
      running.appendChild(out);
    }
    const lines = (out.textContent ? out.textContent + "\n" : "") + String(line || "");
    const trimmed = lines.split("\n").slice(-80).join("\n");
    out.textContent = trimmed;
    out.scrollTop = out.scrollHeight;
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
    if (openNode && path) openNode.addEventListener("click", () => A.viewFile(path));
    const copyBtn = card.querySelector("[data-copy-diff]");
    if (copyBtn) {
      copyBtn.addEventListener("click", () => {
        C.copyText(diffText, "Diff скопирован");
        copyBtn.classList.add("copied");
        setTimeout(() => copyBtn.classList.remove("copied"), 1000);
      });
    }
    const rb = card.querySelector("[data-revert]");
    if (rb) rb.addEventListener("click", () => restoreFile(path));
    A.scrollFeedBottom(false);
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
    if (wrap && tpl && tpl.content) wrap.appendChild(tpl.content.cloneNode(true));
    else if (wrap) wrap.innerHTML = `<img class="welcome-anim-logo" src="vazir_logo/animations/vazir_cli_logo_animated_transparent.svg" alt="vazir" />`;
    if (A.renderRecent) A.renderRecent();
    feed.querySelectorAll(".starter-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        el("chat-input").value = btn.getAttribute("data-prompt") || "";
        A.autoResizeInput();
        el("chat-input").focus();
      });
    });
    updatePromptOutline();
  }

  function formatToolCallLabel(tc) {
    if (tc.label) return tc.label;
    const a = tc.arguments || {};
    const name = tc.name || "";
    if (name === "run_subagent") {
      return `Субагент [${a.role || "explorer"}]: ${String(a.task || "").slice(0, 80)}`;
    }
    if (name === "read_file") {
      const rng = a.start_line || a.end_line ? ` (${a.start_line || 1}-${a.end_line || "EOF"})` : "";
      return `Чтение ${a.path || ""}${rng}`;
    }
    if (name === "apply_patch" || name === "write_file" || name === "replace_symbol") {
      return `Правка ${a.path || ""}`;
    }
    if (name === "grep") return `Поиск /${a.pattern || ""}/`;
    if (name === "find_files") return `Поиск файлов ${a.pattern || "*"}`;
    if (name === "run_command") return `$ ${String(a.command || "").slice(0, 90)}`;
    if (name === "git_status") return "git status";
    if (name === "git_diff") return `git diff ${a.path || ""}`.trim();
    if (name === "git_log") return `git log (n=${a.count || 10})`;
    const argsStr = tc.arguments ? JSON.stringify(tc.arguments) : "";
    const shortArgs = argsStr.length > 90 ? argsStr.slice(0, 87) + "..." : argsStr;
    return `${name}(${shortArgs})`;
  }

  function createAdversarialCard() {
    const feed = el("chat-feed");
    const welcome = feed.querySelector(".welcome-empty");
    if (welcome) welcome.remove();
    const det = document.createElement("details");
    det.className = "adversarial-card vazir-enter";
    det.open = true;
    det.innerHTML =
      `<summary class="adv-card-head">` +
      `<span class="tg-left">${C.icon("chevron-right", "chevron-icon", 13)}${C.icon("shield-alert", "", 14)}<span>Red Team / Blue Team</span></span>` +
      `<span class="adv-status adv-status-running">Состязание...</span>` +
      `</summary>` +
      `<div class="adv-rounds"></div>`;
    feed.appendChild(det);
    return det;
  }

  function applyAdversarialEventToCard(card, data) {
    if (!card || !data) return;
    const roundsBox = card.querySelector(".adv-rounds");
    const stEl = card.querySelector(".adv-status");
    const phase = String(data.phase || "");
    const role = String(data.role || "");
    const status = String(data.status || "");
    const roundNum = Number(data.round || 1);
    const vectors = Array.isArray(data.vectors) ? data.vectors : [];

    if (phase === "attack" || role === "adversary") {
      const step = document.createElement("div");
      step.className = "adv-step adv-step-attack";
      const vecHtml = vectors.length
        ? `<div class="adv-vectors">${vectors.map((v) => `<span class="adv-vector-chip">${R.escapeHtml(v)}</span>`).join("")}</div>`
        : "";
      step.innerHTML =
        `<div class="adv-step-head"><span class="adv-badge adv-badge-red">[RED TEAM: ATTACK]</span><span class="session-meta">Раунд ${roundNum}</span></div>` +
        `<div class="adv-step-msg">${R.escapeHtml(data.message || "")}</div>` +
        vecHtml;
      roundsBox.appendChild(step);
      if (stEl && !status) {
        stEl.className = "adv-status adv-status-running";
        stEl.textContent = `Атака (раунд ${roundNum})`;
      }
    } else if (phase === "defense" || role === "coder") {
      const step = document.createElement("div");
      step.className = "adv-step adv-step-defense";
      step.innerHTML =
        `<div class="adv-step-head"><span class="adv-badge adv-badge-blue">[BLUE TEAM: DEFENSE]</span><span class="session-meta">Раунд ${roundNum}</span></div>` +
        `<div class="adv-step-msg">${R.escapeHtml(data.message || "")}</div>`;
      roundsBox.appendChild(step);
      if (stEl && !status) {
        stEl.className = "adv-status adv-status-running";
        stEl.textContent = `Защита (раунд ${roundNum})`;
      }
    }

    if (status === "hardened") {
      if (stEl) {
        stEl.className = "adv-status adv-status-hardened";
        stEl.textContent = `✓ HARDENED${data.vulns_blocked ? ` (${data.vulns_blocked})` : ""}`;
      }
      if (data.message || data.adversarial_tests_path) {
        const foot = document.createElement("div");
        foot.className = "adv-step adv-step-summary";
        foot.textContent = `${data.message || ""}${data.adversarial_tests_path ? ` · ${data.adversarial_tests_path}` : ""}`;
        roundsBox.appendChild(foot);
      }
    } else if (status === "breached") {
      if (stEl) {
        stEl.className = "adv-status adv-status-breached";
        stEl.textContent = "⚠ VULNERABILITY DETECTED";
      }
      if (data.message || data.adversarial_tests_path) {
        const foot = document.createElement("div");
        foot.className = "adv-step adv-step-summary";
        foot.textContent = `${data.message || ""}${data.adversarial_tests_path ? ` · ${data.adversarial_tests_path}` : ""}`;
        roundsBox.appendChild(foot);
      }
    }
  }

  function handleAdversarialEvent(data) {
    if (!state.advCardEl || (data.run_id && state.advCardEl.dataset.runId && state.advCardEl.dataset.runId !== data.run_id)) {
      state.advCardEl = createAdversarialCard();
      if (data.run_id) state.advCardEl.dataset.runId = data.run_id;
    }
    applyAdversarialEventToCard(state.advCardEl, data);
    if (data.live_step) state.liveStep = data.live_step;
    A.scrollFeedBottom(false);
    if (data.status === "hardened" || data.status === "breached") {
      state.advCardEl = null;
    }
  }

  function renderAdversarialHistory(events) {
    if (!Array.isArray(events) || !events.length) return;
    const groups = new Map();
    for (const ev of events) {
      const key = ev.run_id || "default";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(ev);
    }
    for (const [, evList] of groups) {
      const card = createAdversarialCard();
      card.open = false;
      for (const ev of evList) applyAdversarialEventToCard(card, ev);
    }
  }

  function renderMessages(messages, adversarialEvents) {
    const feed = el("chat-feed");
    feed.innerHTML = "";
    state.streamEl = null;
    state.streamBuf = "";
    finishThinkingBox();
    state.toolGroupEl = null;
    state.advCardEl = null;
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
          const thumbs = Array.isArray(m.images)
            ? m.images.filter((im) => im && im.data).map((im) => `data:${im.mime_type || "image/png"};base64,${im.data}`)
            : [];
          appendMessage("user", txt, m.index, {
            imagesCount: m.images_count || (m.has_images ? 1 : 0),
            thumbs,
          });
          rendered += 1;
        }
      } else if (m.role === "assistant") {
        if (Array.isArray(m.tool_calls) && m.tool_calls.length) {
          for (const tc of m.tool_calls) {
            const nextTool = list.slice(i + 1).find((x) => x.role === "tool" && x.tool_call_id === tc.id);
            const rawOut = nextTool ? String(nextTool.content || "") : "";
            const ok = typeof tc.result_ok === "boolean"
              ? tc.result_ok
              : (nextTool ? !rawOut.startsWith("ERROR") && !rawOut.startsWith("FAIL") : true);
            const displayTitle = formatToolCallLabel(tc);
            const subLines = Array.isArray(tc.sub_logs) && tc.sub_logs.length ? tc.sub_logs.join("\n") : "";
            const outParts = [];
            if (subLines) outParts.push(subLines);
            if (rawOut.trim()) outParts.push(rawOut.slice(0, 1400));
            const rowText = (tc.result_label && !subLines) ? tc.result_label : displayTitle;
            appendToolRow(rowText, ok ? "ok" : "fail", outParts.join("\n\n"));
            if (tc.diff) appendDiffCard((tc.arguments && tc.arguments.path) || "", tc.diff);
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
    if (Array.isArray(adversarialEvents) && adversarialEvents.length) {
      renderAdversarialHistory(adversarialEvents);
      rendered += 1;
    }
    if (!rendered) renderWelcome();
    else updatePromptOutline();
    A.scrollFeedBottom(true);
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
      .map((it) => `<span class="plan-item ${R.escapeHtml(it.status || "pending")}">${icons[it.status] || icons.pending} ${R.escapeHtml(it.text || "")}</span>`)
      .join("");
  }

  function renderQueue() {
    const bar = el("queue-bar");
    if (!bar) return;
    if (!state.queue.length) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    bar.classList.remove("hidden");
    bar.innerHTML =
      `<span class="queue-caption">В очереди (${state.queue.length}):</span>` +
      state.queue
        .map(
          (item, idx) =>
            `<span class="queue-pill">` +
            `<span data-edit-queue="${idx}" title="Изменить">${R.escapeHtml((item.text || "Изображение").slice(0, 36))}</span>` +
            `<button type="button" data-up-queue="${idx}" title="Раньше">↑</button>` +
            `<button type="button" data-rm-queue="${idx}" title="Убрать">${C.icon("close", "", 11)}</button>` +
            `</span>`
        )
        .join("");
    bar.querySelectorAll("[data-rm-queue]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.queue.splice(Number(btn.getAttribute("data-rm-queue")), 1);
        renderQueue();
      });
    });
  }

  function formatAttachSize(bytes) {
    const n = Number(bytes || 0);
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${n} B`;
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
      .map((a, i) => {
        let lead = "";
        let meta = "";
        if (a.kind === "dir") {
          lead = `<span class="attach-file-ico">${C.icon("folder", "", 14)}</span>`;
          meta = ` (${a.fileCount || 0} файлов)`;
        } else if (a.kind === "file") {
          lead = `<span class="attach-file-ico">${C.icon("file-code", "", 14)}</span>`;
          meta = a.size ? ` (${formatAttachSize(a.size)})` : "";
        } else {
          lead = `<img class="attach-thumb" src="${a.preview}" alt="${R.escapeHtml(a.label)}" />`;
        }
        return (
          `<span class="attach-pill" title="${R.escapeHtml(a.label)}">` +
          lead +
          `<span>${R.escapeHtml(a.label)}${R.escapeHtml(meta)}</span>` +
          `<button type="button" data-rm-att="${i}" title="Удалить">${C.icon("close", "", 12)}</button></span>`
        );
      })
      .join("");
    bar.querySelectorAll("[data-rm-att]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.attachments.splice(Number(btn.getAttribute("data-rm-att")), 1);
        renderAttachments();
      });
    });
  }

  async function restoreFile(path) {
    try {
      const r = await C.api("/api/checkpoints/restore", { method: "POST", body: { path } });
      C.toast(r.message || `Файл откачен: ${path}`, "ok");
      A.refreshState();
    } catch (err) {
      C.toast(`Не удалось откатить ${path}: ${err.message}`, "err");
    }
  }

  async function undoLastTask() {
    try {
      const r = await C.api("/api/undo", { method: "POST" });
      A.renderStatus(r.status);
      A.loadCheckpoints();
      C.toast(r.message || "Последняя задача откачена", "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function resumeLastTurn() {
    try {
      await C.api("/api/resume", { method: "POST", body: {} });
      state.toolGroupEl = null;
      state.advCardEl = null;
      state.streamEl = null;
      state.lastAssistantEl = null;
      state.liveStep = "Продолжаю с места остановки...";
      A.setTabStatus("thinking");
      C.toast("Продолжаю прерванный ход", "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function retryLastTurn() {
    try {
      const r = await C.api("/api/retry", { method: "POST", body: {} });
      if (Array.isArray(r.messages)) renderMessages(r.messages);
      state.turnUserEl = appendMessage("user", r.prompt || "");
      state.toolGroupEl = null;
      state.advCardEl = null;
      state.streamEl = null;
      state.lastAssistantEl = null;
      state.liveStep = "Повтор запроса...";
      A.setTabStatus("thinking");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function compactHistory() {
    try {
      const r = await C.api("/api/compact", { method: "POST" });
      A.renderStatus(r.status);
      if (Array.isArray(r.messages)) renderMessages(r.messages);
      C.toast(r.message || "История сжата", "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function forkSession(messageIndex) {
    try {
      const res = await C.api("/api/sessions/fork", { method: "POST", body: { message_index: messageIndex } });
      A.renderStatus(res.status);
      renderMessages(res.messages);
      A.loadSessions();
      C.toast("Создана альтернативная ветка сессии (Fork)", "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function exportSessionFile(fmt, mime) {
    try {
      const sid = state.status.session_id || "current";
      const r = await C.api(`/api/sessions/${encodeURIComponent(sid)}/export?format=${encodeURIComponent(fmt)}`);
      const blob = new Blob([r.content || ""], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = r.filename || `vazir_session.${fmt}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      C.toast(`Экспортировано: ${a.download}`, "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function exportSessionMd() {
    return exportSessionFile("md", "text/markdown;charset=utf-8");
  }

  async function exportSessionHtml() {
    return exportSessionFile("html", "text/html;charset=utf-8");
  }

  const slashCommands = [
    { cmd: "/review", hint: "Ревью diff субагентом", run: () => dispatchPrompt("Вызови субагента reviewer для независимого ревью текущего git diff.", [], []) },
{ cmd: "/diff", hint: "Git статус, diff и коммит", run: () => A.openGitModal() },
    { cmd: "/plan", hint: "Переключить PLAN mode", run: () => el("btn-plan-toggle").click() },
    { cmd: "/undo", hint: "Откатить последнюю задачу", run: () => undoLastTask() },
    { cmd: "/retry", hint: "Повторить последний запрос", run: () => retryLastTurn() },
    { cmd: "/compact", hint: "Сжать историю контекста", run: () => compactHistory() },
    { cmd: "/settings", hint: "Открыть настройки", run: () => { window.location.href = C.authUrl("settings.html"); } },
    { cmd: "/tickets", hint: "Открыть бэклог тикетов", run: () => { window.location.href = C.authUrl("tickets.html"); } },
    { cmd: "/doctor", hint: "Проверить модели (--ping)", run: () => el("btn-doctor-ping").click() },
    { cmd: "/new", hint: "Создать новую сессию", run: () => A.newSession() },
    { cmd: "/export", hint: "Экспорт сессии в Markdown", run: () => exportSessionMd() },
{ cmd: "/export-html", hint: "Экспорт сессии в интерактивный HTML", run: () => exportSessionHtml() },
    { cmd: "/untaint", hint: "Сбросить флаг [TAINT]", run: () => el("badge-taint").click() },
  ];

  function hideAutocomplete() {
    el("autocomplete-menu").classList.add("hidden");
    state.acItems = [];
    state.acMode = "";
  }

  function renderAutocomplete() {
    const menu = el("autocomplete-menu");
    if (!state.acItems.length) return hideAutocomplete();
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
      A.autoResizeInput();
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
      A.autoResizeInput();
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
      if (!state.repoFiles.length) await A.loadRepoFiles();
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

  async function dispatchPrompt(text, images, thumbs) {
    state.toolGroupEl = null;
    state.advCardEl = null;
    state.streamEl = null;
    state.lastAssistantEl = null;
    state.stickToBottom = true;
    state.liveStep = "Отправка...";
    state.turnUserEl = appendMessage("user", text || "Прикреплённое изображение", null, { thumbs });
    A.setTabStatus("thinking");
    try {
      await C.api("/api/chat", { method: "POST", body: { message: text, images } });
    } catch (err) {
      appendMessage("error", err.message);
      A.setTabStatus("ready");
    }
  }

  async function sendChat() {
    const input = el("chat-input");
    const text = input.value.trim();
    if (text.startsWith("/") && !text.includes(" ")) {
      const match = slashCommands.find((c) => c.cmd === text.toLowerCase());
      if (match) {
        input.value = "";
        A.autoResizeInput();
        hideAutocomplete();
        match.run();
        return;
      }
    }
    const imgAtts = state.attachments.filter((a) => !a.kind || a.kind === "image");
    const docAtts = state.attachments.filter((a) => a.kind === "file" || a.kind === "dir");
    const images = imgAtts.map((a) => ({ mime_type: a.mime_type, data: a.data }));
    const thumbs = imgAtts.map((a) => a.preview);
    let fullText = text;
    if (docAtts.length) {
      const blocks = [];
      for (const att of docAtts) {
        if (att.kind === "dir") {
          const tree = (att.files || []).map((f) => `  - ${f.path} (${formatAttachSize(f.size)})`).join("\n");
          blocks.push(`[ATTACHED FOLDER: ${att.label} | ${att.fileCount || 0} файлов]\n${tree}`);
          for (const f of (att.files || [])) {
            if (f.content) {
              blocks.push(`[ATTACHED FILE: ${f.path}]\n${f.content}`);
            }
          }
        } else {
          blocks.push(`[ATTACHED FILE: ${att.label}]\n${att.content || ""}`);
        }
      }
      fullText = [text || "Проанализируй прикреплённые файлы.", ...blocks].join("\n\n");
    }
    if (!fullText && !images.length) return;

    input.value = "";
    A.autoResizeInput();
    hideAutocomplete();
    state.attachments = [];
    renderAttachments();

    if (state.status.busy) {
      state.queue.push({ text: fullText, images, thumbs });
      renderQueue();
      C.toast("Сообщение добавлено в очередь", "ok");
      return;
    }
    await dispatchPrompt(fullText, images, thumbs);
  }

  async function flushNextQueued() {
    if (state.status.busy || !state.queue.length) return;
    const next = state.queue.shift();
    renderQueue();
    await dispatchPrompt(next.text, next.images, next.thumbs);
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

  function showConfirmModal(payload) {
    state.pendingConfirmId = payload.id;
    const isNote = String(payload.title || "").startsWith("Записать в .ai/NOTES.md:");
    el("confirm-title").textContent =
      payload.kind === "edit" ? `Подтвердить правку: ${payload.title}` : isNote ? "Сохранить заметку проекта?" : "Подтвердить команду";
    const detailEl = el("confirm-detail");
    if (payload.kind === "edit" && payload.detail) detailEl.innerHTML = R.renderDiffLines(payload.detail);
    else detailEl.textContent = payload.detail || payload.title || "";
    el("confirm-taint-warn").classList.toggle("hidden", !payload.tainted);
    el("btn-confirm-allow-all").disabled = Boolean(payload.tainted);
    el("confirm-modal").classList.remove("hidden");
    A.setTabStatus("confirm");
    A.notifyBackground("vazir: требуется подтверждение", payload.title || "");
  }

  async function answerConfirm(choice) {
    const cid = state.pendingConfirmId;
    state.pendingConfirmId = null;
    el("confirm-modal").classList.add("hidden");
    A.setTabStatus("thinking");
    if (!cid) return;
    try {
      await C.api("/api/confirm", { method: "POST", body: { id: cid, choice } });
    } catch (err) {
      appendMessage("error", err.message);
    }
  }

  Object.assign(A, {
    updatePromptOutline,
    attachMessageActions,
    appendMessage,
    ensureThinkingBox,
    finishThinkingBox,
    appendToolRow,
    appendCmdLine,
    appendDiffCard,
    renderWelcome,
    renderMessages,
    renderPlan,
    renderQueue,
    renderAttachments,
    undoLastTask,
    resumeLastTurn,
    retryLastTurn,
    compactHistory,
    exportSessionMd,
    exportSessionHtml,
    hideAutocomplete,
    renderAutocomplete,
    applyAutocomplete,
    updateAutocomplete,
    setAssistantStreaming,
    steerChat,
    sendChat,
    flushNextQueued,
    filterChatMessages,
    showConfirmModal,
    answerConfirm,
    handleAdversarialEvent,
  });
})();
