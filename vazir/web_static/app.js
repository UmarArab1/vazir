/* Точка входа Web UI vazir: привязка обработчиков и инициализация модулей (js/*). */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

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
      A.renderAttachments();
    };
    reader.readAsDataURL(file);
    return true;
  }

  function handleDroppedFiles(fileList) {
    for (const file of Array.from(fileList || [])) {
      if (!addImageFile(file)) {
        const input = el("chat-input");
        input.value = (input.value ? input.value + " " : "") + `@${file.name} `;
        A.autoResizeInput();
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

  A.openMobileDrawer = openMobileDrawer;
  A.closeMobileDrawer = closeMobileDrawer;

  function bindEvents() {
    C.bindNavTokenLinks();

    el("btn-theme").addEventListener("click", () => {
      state.theme = C.applyTheme(state.theme === "dark" ? "light" : "dark");
    });
    el("btn-submit-mode").addEventListener("click", () => {
      A.applySubmitMode(state.submitMode === "enter" ? "ctrl+enter" : "enter");
    });

    el("btn-mobile-menu").addEventListener("click", openMobileDrawer);
    el("btn-close-left").addEventListener("click", closeMobileDrawer);
    el("drawer-backdrop").addEventListener("click", closeMobileDrawer);

    el("btn-new-session").addEventListener("click", A.newSession);
    el("btn-send").addEventListener("click", A.sendChat);
    const steerBtn = el("btn-steer");
    if (steerBtn) steerBtn.addEventListener("click", A.steerChat);
    el("btn-retry").addEventListener("click", A.retryLastTurn);
    el("btn-cancel").addEventListener("click", () => C.api("/api/cancel", { method: "POST" }));
    el("btn-toggle-right").addEventListener("click", () => el("app-shell").classList.toggle("right-collapsed"));
const btnLeft = el("btn-toggle-left");
if (btnLeft) btnLeft.addEventListener("click", () => el("app-shell").classList.toggle("left-collapsed"));
    el("btn-palette").addEventListener("click", A.openPalette);
    el("btn-diff").addEventListener("click", A.openGitModal);
    el("btn-git-panel").addEventListener("click", A.openGitModal);
    el("btn-undo").addEventListener("click", A.undoLastTask);
    el("btn-undo-top").addEventListener("click", A.undoLastTask);
    el("btn-compact").addEventListener("click", A.compactHistory);
    el("btn-export-md").addEventListener("click", A.exportSessionMd);
    el("btn-cost-breakdown").addEventListener("click", () => el("cost-breakdown").classList.toggle("hidden"));

    el("btn-diff-unified").addEventListener("click", () => {
      state.gitDiffMode = "unified";
      localStorage.setItem("vazir_diff_mode", "unified");
      A.renderGitDiffView();
    });
    el("btn-diff-split").addEventListener("click", () => {
      state.gitDiffMode = "split";
      localStorage.setItem("vazir_diff_mode", "split");
      A.renderGitDiffView();
    });

    el("btn-search-chat").addEventListener("click", () => {
      const bar = el("chat-search-bar");
      bar.classList.toggle("hidden");
      if (!bar.classList.contains("hidden")) el("chat-search-input").focus();
      else A.filterChatMessages("");
    });
    el("btn-chat-search-close").addEventListener("click", () => {
      el("chat-search-bar").classList.add("hidden");
      el("chat-search-input").value = "";
      A.filterChatMessages("");
    });
    el("chat-search-input").addEventListener("input", (ev) => A.filterChatMessages(ev.target.value));

    el("session-search").addEventListener("input", () => A.renderSessionsList(state.status.session_id));
    el("repo-files-filter").addEventListener("input", A.renderRepoFiles);

    el("access-select").addEventListener("change", async (ev) => {
      const r = await C.api("/api/settings", { method: "POST", body: { access_level: ev.target.value } });
      A.renderStatus(r.status);
    });
    el("model-select").addEventListener("change", async (ev) => {
      const r = await C.api("/api/models/select", { method: "POST", body: { model: ev.target.value } });
      A.renderStatus(r.status);
    });
    el("mode-select").addEventListener("change", async (ev) => {
      const r = await C.api("/api/settings", { method: "POST", body: { selection_mode: ev.target.value } });
      A.renderStatus(r.status);
    });
    el("think-select").addEventListener("change", async (ev) => {
      const r = await C.api("/api/settings", { method: "POST", body: { thinking_level: ev.target.value } });
      A.renderStatus(r.status);
    });
    el("btn-plan-toggle").addEventListener("click", async () => {
      const r = await C.api("/api/settings", { method: "POST", body: { plan_mode: !state.status.plan_mode } });
      A.renderStatus(r.status);
    });
    el("btn-confirm-edits").addEventListener("click", async () => {
      const r = await C.api("/api/settings", { method: "POST", body: { confirm_edits: !state.status.confirm_edits } });
      A.renderStatus(r.status);
    });
    el("badge-taint").addEventListener("click", async () => {
      const r = await C.api("/api/settings", { method: "POST", body: { untaint: true } });
      A.renderStatus(r.status);
      C.toast("Флаг TAINT сброшен", "ok");
    });
    el("btn-doctor-ping").addEventListener("click", async () => {
      A.showTextModal("Doctor --ping", "Выполняется проверка моделей...");
      const r = await C.api("/api/doctor/ping", { method: "POST" });
      const txt = (r.checks || []).map((c) => `[${c.status}] ${c.category}: ${c.message}`).join("\n");
      A.showTextModal("Doctor --ping", txt);
    });

    el("btn-confirm-deny").addEventListener("click", () => A.answerConfirm("deny"));
    el("btn-confirm-allow").addEventListener("click", () => A.answerConfirm("allow"));
    el("btn-confirm-allow-all").addEventListener("click", () => A.answerConfirm("allow_all"));
    el("btn-viewer-close").addEventListener("click", () => el("viewer-modal").classList.add("hidden"));
    el("btn-viewer-copy").addEventListener("click", () => {
      C.copyText(el("viewer-body").dataset.rawText || el("viewer-body").textContent || "", "Содержимое скопировано");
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
      A.autoResizeInput();
      el("viewer-modal").classList.add("hidden");
      ta.focus();
    });

    el("btn-task-logs-close").addEventListener("click", A.closeTaskLogs);
    el("btn-task-logs-refresh").addEventListener("click", A.refreshTaskLogs);
    el("btn-task-logs-stop").addEventListener("click", async () => {
      if (!state.activeTaskLogId) return;
      await C.api(`/api/tasks/${encodeURIComponent(state.activeTaskLogId)}/stop`, { method: "POST" });
      await A.refreshTaskLogs();
      A.refreshState();
    });

    el("btn-git-close").addEventListener("click", () => el("git-modal").classList.add("hidden"));
    el("btn-git-refresh").addEventListener("click", A.refreshGitModal);
    el("btn-git-stage-all").addEventListener("click", async () => {
      try {
        const r = await C.api("/api/git/commit", { method: "POST", body: { action: "stage_all" } });
        C.toast(r.message || "Staged", "ok");
        A.refreshGitModal();
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-git-gen-msg").addEventListener("click", async () => {
      const btn = el("btn-git-gen-msg");
      const statIco = btn.querySelector(".git-gen-static");
      const animIco = btn.querySelector(".git-gen-spark");
      btn.disabled = true;
      if (statIco) statIco.classList.add("hidden");
      if (animIco) animIco.classList.remove("hidden");
      try {
        const r = await C.api("/api/git/commit", { method: "POST", body: { action: "generate" } });
        el("git-commit-msg").value = r.message || "";
        C.toast("Сообщение сгенерировано", "ok");
      } catch (err) {
        C.toast(err.message, "err");
      } finally {
        btn.disabled = false;
        if (statIco) statIco.classList.remove("hidden");
        if (animIco) animIco.classList.add("hidden");
      }
    });
    el("btn-git-commit").addEventListener("click", async () => {
      const msg = el("git-commit-msg").value.trim();
      if (!msg) return C.toast("Введите сообщение коммита", "err");
      try {
        const r = await C.api("/api/git/commit", { method: "POST", body: { action: "commit", message: msg } });
        el("git-commit-msg").value = "";
        C.toast(r.message || "Коммит создан", "ok");
        A.refreshGitModal();
      } catch (err) {
        C.toast(err.message, "err");
      }
    });

    ["palette-modal", "viewer-modal", "git-modal", "task-logs-modal"].forEach((mid) => {
      el(mid).addEventListener("click", (ev) => {
        if (ev.target === el(mid)) {
          if (mid === "task-logs-modal") A.closeTaskLogs();
          else el(mid).classList.add("hidden");
        }
      });
    });

    el("palette-input").addEventListener("input", (ev) => {
      state.paletteIndex = 0;
      A.renderPalette(ev.target.value);
    });
    el("palette-input").addEventListener("keydown", (ev) => {
      if (!state.paletteFiltered.length) return;
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        state.paletteIndex = (state.paletteIndex + 1) % state.paletteFiltered.length;
        A.renderPalette(el("palette-input").value);
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        state.paletteIndex = (state.paletteIndex - 1 + state.paletteFiltered.length) % state.paletteFiltered.length;
        A.renderPalette(el("palette-input").value);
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
        C.copyText(codeEl.textContent || "", "Код скопирован");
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
      A.scrollFeedBottom(true);
    });

    const ta = el("chat-input");
    ta.addEventListener("input", () => {
      A.autoResizeInput();
      A.updateAutocomplete();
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
          A.renderAutocomplete();
          return;
        }
        if (ev.key === "ArrowUp") {
          ev.preventDefault();
          state.acIndex = (state.acIndex - 1 + state.acItems.length) % state.acItems.length;
          A.renderAutocomplete();
          return;
        }
        if (ev.key === "Enter" || ev.key === "Tab") {
          ev.preventDefault();
          A.applyAutocomplete(state.acIndex);
          return;
        }
        if (ev.key === "Escape") {
          ev.preventDefault();
          A.hideAutocomplete();
          return;
        }
      }
      if (state.submitMode === "enter" && ev.key === "Enter" && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey) {
        ev.preventDefault();
        A.sendChat();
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
        A.sendChat();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        A.openPalette();
      } else if (ev.key === "Escape" && !ev.defaultPrevented) {
        if (!el("autocomplete-menu").classList.contains("hidden")) A.hideAutocomplete();
        else if (!el("palette-modal").classList.contains("hidden")) el("palette-modal").classList.add("hidden");
        else if (!el("task-logs-modal").classList.contains("hidden")) A.closeTaskLogs();
        else if (!el("git-modal").classList.contains("hidden")) el("git-modal").classList.add("hidden");
        else if (!el("viewer-modal").classList.contains("hidden")) el("viewer-modal").classList.add("hidden");
        else if (!el("confirm-modal").classList.contains("hidden")) A.answerConfirm("deny");
        else if (state.status.busy) C.api("/api/cancel", { method: "POST" });
      }
    });
  }

  async function boot() {
    state.theme = C.applyTheme(state.theme);
    A.applySubmitMode(state.submitMode);
    bindEvents();
    await Promise.all([A.loadInitialMessages(), A.loadModels(), A.loadSessions(), A.loadCheckpoints(), A.loadRepoFiles()]);
    A.connectSSE();
    setInterval(() => A.refreshState().catch(() => {}), 8000);
  }

  boot().catch((err) => A.appendMessage("error", `Ошибка инициализации Web UI: ${err.message}`));
})();
