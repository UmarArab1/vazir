/* Универсальная командная палитра (Ctrl+K): команды, файлы, сессии и модели. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

  function baseCommands() {
    return [
      { group: "Команды", label: "Новая сессия", hint: "/new", run: () => A.newSession() },
      { group: "Команды", label: "Глобальный поиск по сессиям", hint: "Ctrl+Shift+F", run: () => { window.location.href = C.authUrl("search.html"); } },
{ group: "Команды", label: "Сменить воркспейс (папку проекта)", hint: "workspace", run: () => A.openWorkspaceModal() },
{ group: "Команды", label: "Мастер первой настройки (API-ключи)", hint: "/setup", run: () => A.openSetupModal(true) },
{ group: "Команды", label: "Открыть настройки", hint: "settings", run: () => { window.location.href = C.authUrl("settings.html"); } },
      { group: "Команды", label: "Бэклог тикетов", hint: "/tickets", run: () => { window.location.href = C.authUrl("tickets.html"); } },
      { group: "Команды", label: "Git: статус, diff и коммит", hint: "/diff", run: () => A.openGitModal() },
      { group: "Команды", label: "Продолжить прерванный ход", hint: "/resume-turn", run: () => A.resumeLastTurn() },
{ group: "Команды", label: "Повторить последний запрос", hint: "/retry", run: () => A.retryLastTurn() },
      { group: "Команды", label: "Сжать историю контекста", hint: "/compact", run: () => A.compactHistory() },
      { group: "Команды", label: "Откатить последнюю задачу", hint: "/undo", run: () => A.undoLastTask() },
      { group: "Команды", label: "Встроенная консоль (терминал)", hint: "Ctrl+`", run: () => A.toggleConsole() },
{ group: "Команды", label: "Экспорт сессии в Markdown", hint: "/export", run: () => A.exportSessionMd() },
{ group: "Команды", label: "Экспорт сессии в HTML-отчёт", hint: "/export html", run: () => A.exportSessionHtml() },
      { group: "Команды", label: "Doctor --ping", hint: "health", run: () => el("btn-doctor-ping").click() },
      { group: "Команды", label: "Переключить PLAN mode", hint: "/plan", run: () => el("btn-plan-toggle").click() },
      { group: "Команды", label: "Переключить тему (Dark/Light)", hint: "theme", run: () => { state.theme = C.applyTheme(state.theme === "dark" ? "light" : "dark"); } },
      { group: "Команды", label: "Сбросить [TAINT]", hint: "/untaint", run: () => el("badge-taint").click() },
      { group: "Команды", label: "Скрыть/показать панель", hint: "layout", run: () => el("app-shell").classList.toggle("right-collapsed") },
    ];
  }

  function buildItems(query) {
    const low = query.trim().toLowerCase();
    const match = (s) => !low || String(s || "").toLowerCase().includes(low);
    const items = [];

    for (const c of baseCommands()) {
      if (match(c.label) || match(c.hint)) items.push(c);
    }

    for (const m of state.models || []) {
      const disp = m.model || m.name;
      if (match(disp) || match(m.name) || match(m.provider) || match("модель model")) {
        items.push({
          group: "Модели",
          label: disp,
          hint: m.provider,
          run: async () => {
            const r = await C.api("/api/models/select", { method: "POST", body: { model: m.name } });
            A.renderStatus(r.status);
            C.toast(`Модель: ${disp}`, "ok");
          },
        });
      }
    }

    const sessLimit = low ? 10 : 5;
    let sessCount = 0;
    for (const s of state.sessions || []) {
      if (sessCount >= sessLimit) break;
      if (match(s.title) || match(s.id)) {
        items.push({
          group: "Сессии",
          label: s.title || s.id,
          hint: `${s.message_count} msgs`,
          run: () => A.loadSession(s.id),
        });
        sessCount += 1;
      }
    }

    const fileLimit = low ? 15 : 8;
    let fileCount = 0;
    for (const p of state.repoFiles || []) {
      if (fileCount >= fileLimit) break;
      if (match(p)) {
        items.push({
          group: "Файлы",
          label: p,
          hint: "открыть",
          run: () => A.viewFile(p),
        });
        fileCount += 1;
      }
    }

    return items;
  }

  function renderPalette(q) {
    const box = el("palette-list");
    const items = buildItems(q);
    state.paletteFiltered = items;
    if (state.paletteIndex >= items.length) state.paletteIndex = Math.max(0, items.length - 1);
    let lastGroup = "";
    const html = [];
    items.forEach((c, idx) => {
      if (c.group !== lastGroup) {
        html.push(`<div class="palette-group">${R.escapeHtml(c.group)}</div>`);
        lastGroup = c.group;
      }
      html.push(
        `<div class="palette-item ${idx === state.paletteIndex ? "active" : ""}" data-pidx="${idx}">` +
        `<span class="palette-label">${R.escapeHtml(c.label)}</span><span class="session-meta">${R.escapeHtml(c.hint)}</span></div>`
      );
    });
    box.innerHTML = html.length ? html.join("") : `<div class="empty-hint">Ничего не найдено</div>`;
    const activeRow = box.querySelector(".palette-item.active");
    if (activeRow) activeRow.scrollIntoView({ block: "nearest" });
    box.querySelectorAll("[data-pidx]").forEach((row) => {
      row.addEventListener("click", () => {
        el("palette-modal").classList.add("hidden");
        items[Number(row.getAttribute("data-pidx"))].run();
      });
    });
  }

  function openPalette() {
    el("palette-modal").classList.remove("hidden");
    el("palette-input").value = "";
    state.paletteIndex = 0;
    renderPalette("");
    el("palette-input").focus();
  }

  A.renderPalette = renderPalette;
  A.openPalette = openPalette;
})();
