/* Клиент страницы тикетов (.ai/tickets) для пакетного запуска backlog из Web UI. */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const R = window.VazirRender;
  const el = (id) => document.getElementById(id);

  let currentTheme = C.applyTheme(C.getTheme());
  let source = null;
  let activeBranchName = "";
  let pendingConfirmId = null;

  function showConfirmModal(payload) {
    if (!payload || !payload.id) return;
    const modal = el("confirm-modal");
    if (!modal) return;
    pendingConfirmId = payload.id;
    el("confirm-title").textContent =
      payload.kind === "edit" ? `Подтвердить правку: ${payload.title}` : "Подтвердить команду (Backlog)";
    const detailEl = el("confirm-detail");
    if (payload.kind === "edit" && payload.detail) detailEl.innerHTML = R.renderDiffLines(payload.detail);
    else detailEl.textContent = payload.detail || payload.title || "";
    el("confirm-taint-warn").classList.toggle("hidden", !payload.tainted);
    el("btn-confirm-allow-all").disabled = Boolean(payload.tainted);
    modal.classList.remove("hidden");
  }

  function hideConfirmModal() {
    pendingConfirmId = null;
    el("confirm-modal")?.classList.add("hidden");
  }

  async function answerConfirm(choice) {
    const cid = pendingConfirmId;
    hideConfirmModal();
    if (!cid) return;
    try {
      await C.api("/api/confirm", { method: "POST", body: { id: cid, choice } });
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  function renderLogs(logs) {
    const box = el("backlog-logs");
    if (!Array.isArray(logs) || !logs.length) {
      box.textContent = "Здесь появится лог автономного решения тикетов из .ai/tickets/.";
      return;
    }
    box.textContent = logs.map((e) => `[${(e.level || "info").toUpperCase()}] ${e.message || ""}`).join("\n");
    box.scrollTop = box.scrollHeight;
  }

  function renderTickets(data) {
    const box = el("tickets-list");
    const running = Boolean(data.running);
    el("btn-run-backlog").disabled = running || !(data.tickets || []).length;
    const loader = el("backlog-loader");
    if (loader) loader.classList.toggle("hidden", !running);
    const stTxt = el("backlog-status-text") || el("backlog-status");
    stTxt.textContent = running
      ? "выполняется..."
      : data.last_exit_code === 0
        ? "завершено (OK)"
        : data.last_exit_code != null
          ? `ошибка (${data.last_exit_code})`
          : "ожидание";

    const list = data.tickets || [];
    if (!list.length) {
      box.innerHTML = `<div class="empty-hint">Тикетов в .ai/tickets/ пока нет.</div>`;
    } else {
      box.innerHTML = list
        .map(
          (t) =>
            `<article class="ticket-card vazir-enter">` +
            `<div class="ticket-card-head">` +
            `<div><strong>${R.escapeHtml(t.title)}</strong><div class="session-meta">${R.escapeHtml(t.filename)} · ${R.escapeHtml(t.updated_at)}</div></div>` +
            `<div class="ticket-card-actions">` +
            `<button class="btn btn-ghost btn-sm" data-edit-ticket="${R.escapeHtml(t.filename)}" title="Редактировать">${C.icon("edit-pencil", "", 13)}</button>` +
            `<button class="btn btn-ghost btn-sm" data-del-ticket="${R.escapeHtml(t.filename)}" title="Удалить">${C.icon("trash", "", 13)}</button>` +
            `</div>` +
            `</div>` +
            `<pre class="ticket-preview">${R.escapeHtml(t.content.slice(0, 600))}</pre>` +
            `<div class="ticket-edit-box hidden" data-edit-box="${R.escapeHtml(t.filename)}">` +
            `<textarea class="input mono-area" rows="6" data-edit-area="${R.escapeHtml(t.filename)}">${R.escapeHtml(t.content)}</textarea>` +
            `<div class="ticket-edit-actions">` +
            `<button class="btn btn-ghost btn-sm" data-cancel-edit="${R.escapeHtml(t.filename)}">Отмена</button>` +
            `<button class="btn btn-primary btn-sm" data-save-edit="${R.escapeHtml(t.filename)}">${C.icon("check", "", 12)}<span>Сохранить</span></button>` +
            `</div></div>` +
            `</article>`
        )
        .join("");
      box.querySelectorAll("[data-del-ticket]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const name = btn.getAttribute("data-del-ticket");
if (!window.confirm(`Удалить тикет ${name}?`)) return;
          try {
            const res = await C.api(`/api/tickets/${encodeURIComponent(name)}`, { method: "DELETE" });
            renderTickets(res);
            C.toast(`Удалён тикет: ${name}`, "ok");
                  } catch (err) {
                    C.toast(err.message, "err");
                  }
                });
              });
              box.querySelectorAll(".ticket-card").forEach((card) => {
                const editBox = card.querySelector(".ticket-edit-box");
                const preview = card.querySelector(".ticket-preview");
                const area = card.querySelector("[data-edit-area]");
                const toggle = (editing) => {
                  editBox.classList.toggle("hidden", !editing);
                  preview.classList.toggle("hidden", editing);
                };
                card.querySelector("[data-edit-ticket]").addEventListener("click", () => {
                  toggle(true);
                  area.focus();
                });
                card.querySelector("[data-cancel-edit]").addEventListener("click", () => {
                  area.value = area.defaultValue;
                  toggle(false);
                });
                card.querySelector("[data-save-edit]").addEventListener("click", async () => {
                  const name = area.getAttribute("data-edit-area");
                  try {
                    const res = await C.api(`/api/tickets/${encodeURIComponent(name)}`, {
                      method: "PATCH",
                      body: { content: area.value },
                    });
                    renderTickets(res);
                    C.toast(`Сохранён тикет: ${name}`, "ok");
                  } catch (err) {
                    C.toast(err.message, "err");
                  }
                });
              });
    }
    renderLogs(data.logs || []);
if (data.running && data.pending_confirm) {
  showConfirmModal(data.pending_confirm);
}
  }

  async function loadTickets() {
    const res = await C.api("/api/tickets");
    renderTickets(res);
  }

  async function viewBranch(branchName) {
    try {
      activeBranchName = branchName;
      const r = await C.api(`/api/tickets/branches/diff?branch=${encodeURIComponent(branchName)}`);
      el("branch-diff-title").textContent = `${r.base}..${r.branch}`;
      el("branch-log-box").textContent = r.log || "(нет новых коммитов)";
      el("branch-diff-box").innerHTML = R.renderDiffLines(r.diff || "");
      el("branch-diff-wrap").classList.remove("hidden");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  async function loadBranches() {
    const box = el("branches-list");
    try {
      const r = await C.api("/api/tickets/branches");
      const list = r.branches || [];
      if (!list.length) {
        box.innerHTML = `<div class="empty-hint">Нет веток vazir/*</div>`;
        return;
      }
      box.innerHTML = list
        .map(
          (b) =>
            `<div class="stack-row branch-item" data-branch="${R.escapeHtml(b.name)}">` +
            `<span class="stack-row-path">${C.icon("git-branch", "", 12)} ${R.escapeHtml(b.name)}</span>` +
            `<span class="session-meta">${R.escapeHtml(b.date)}</span>` +
            `</div>`
        )
        .join("");
      box.querySelectorAll("[data-branch]").forEach((row) => {
        row.addEventListener("click", () => viewBranch(row.getAttribute("data-branch")));
      });
    } catch (_) {
      box.innerHTML = `<div class="empty-hint">Недоступно</div>`;
    }
  }

  function connectSSE() {
    if (source) source.close();
    source = new EventSource(C.authUrl("/api/stream"));
    source.addEventListener("backlog", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (data.entry) {
        const box = el("backlog-logs");
        const prefix = `[${(data.entry.level || "info").toUpperCase()}] `;
        if (box.textContent.startsWith("Здесь появится лог")) box.textContent = "";
        box.textContent += (box.textContent ? "\n" : "") + prefix + (data.entry.message || "");
        box.scrollTop = box.scrollHeight;
      }
      if (data.running === false) {
        hideConfirmModal();
        loadTickets().catch(() => {});
        loadBranches().catch(() => {});
      } else if (data.running === true) {
        const loader = el("backlog-loader");
        if (loader) loader.classList.remove("hidden");
        const stTxt = el("backlog-status-text") || el("backlog-status");
        stTxt.textContent = "выполняется...";
        el("btn-run-backlog").disabled = true;
      }
    });
  }

  function bind() {
    C.bindNavTokenLinks();
    el("btn-theme").addEventListener("click", () => {
      currentTheme = C.applyTheme(currentTheme === "dark" ? "light" : "dark");
    });
    el("btn-refresh-tickets").addEventListener("click", () => loadTickets().catch((e) => C.toast(e.message, "err")));
const impBtn = el("btn-import-gh-tickets");
if (impBtn) {
  impBtn.addEventListener("click", async () => {
    const label = window.prompt("Фильтр label GitHub Issues (пусто — все открытые):", "") || "";
    try {
      const r = await C.api("/api/tickets/import-github", { method: "POST", body: { label } });
      renderTickets(r);
      C.toast(`Импортировано из GitHub: ${(r.imported || []).length}`, "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  });
}
const mergeBtn = el("btn-merge-branch");
if (mergeBtn) {
  mergeBtn.addEventListener("click", async () => {
    if (!activeBranchName) return;
    if (!window.confirm(`Выполнить merge ветки ${activeBranchName} в текущую базовую ветку?`)) return;
    try {
      const r = await C.api("/api/tickets/branches/merge", {
        method: "POST",
        body: { branch: activeBranchName },
      });
      C.toast(r.message || "Merge выполнен", "ok");
      el("branch-diff-wrap").classList.add("hidden");
      loadBranches();
    } catch (err) {
      C.toast(err.message, "err");
    }
  });
}
const delBrBtn = el("btn-delete-branch");
if (delBrBtn) {
  delBrBtn.addEventListener("click", async () => {
    if (!activeBranchName) return;
    if (!window.confirm(`Удалить ветку ${activeBranchName}? Это действие необратимо.`)) return;
    try {
      const r = await C.api("/api/tickets/branches/delete", {
        method: "POST",
        body: { branch: activeBranchName },
      });
      C.toast(r.message || "Ветка удалена", "ok");
      el("branch-diff-wrap").classList.add("hidden");
      activeBranchName = "";
      loadBranches();
    } catch (err) {
      C.toast(err.message, "err");
    }
  });
}
const prBtn = el("btn-create-branch-pr");
if (prBtn) {
  prBtn.addEventListener("click", async () => {
    if (!activeBranchName) return;
    const title = window.prompt("Заголовок Draft PR:", `Backlog: ${activeBranchName}`);
    if (!title) return;
    try {
      const r = await C.api("/api/tickets/branches/pr", {
        method: "POST",
        body: { branch: activeBranchName, title, draft: true },
      });
      C.toast(r.message || "PR создан", "ok");
    } catch (err) {
      C.toast(err.message, "err");
    }
  });
}
    el("btn-create-ticket").addEventListener("click", async () => {
      const title = el("ticket-title").value.trim();
      const content = el("ticket-content").value.trim();
      if (!title && !content) return C.toast("Введите заголовок или описание тикета", "err");
      try {
        const res = await C.api("/api/tickets", { method: "POST", body: { title, content } });
        el("ticket-title").value = "";
        el("ticket-content").value = "";
        renderTickets(res);
        C.toast(`Создан тикет: ${res.filename}`, "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-confirm-deny")?.addEventListener("click", () => answerConfirm("deny"));
    el("btn-confirm-allow")?.addEventListener("click", () => answerConfirm("allow"));
    el("btn-confirm-allow-all")?.addEventListener("click", () => answerConfirm("allow_all"));
    el("btn-run-backlog").addEventListener("click", async () => {
      try {
        const adv = Boolean(el("chk-backlog-adversarial")?.checked);
        await C.api("/api/tickets/run", { method: "POST", body: { adversarial: adv } });
        C.toast("Запущена обработка тикетов (backlog)", "ok");
        loadTickets();
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
  }

  el("btn-refresh-branches").addEventListener("click", () => loadBranches());
  el("btn-close-branch-diff").addEventListener("click", () => el("branch-diff-wrap").classList.add("hidden"));
  bind();
  loadTickets().catch((err) => C.toast(err.message, "err"));
  loadBranches();
  connectSSE();
})();
