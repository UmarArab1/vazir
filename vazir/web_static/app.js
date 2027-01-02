/* Точка входа Web UI vazir: привязка обработчиков и инициализация модулей (js/*). */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

  const SKIP_DIRS = new Set([
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    "target", ".pytest_cache", ".mypy_cache", ".ai_backups", ".next",
  ]);
  const MAX_TEXT_ATTACH_BYTES = 120 * 1024;
  const MAX_FOLDER_TOTAL_BYTES = 350 * 1024;

  function isSecretAttachPath(relPath) {
    const parts = String(relPath || "").replace(/\\/g, "/").split("/");
    const name = (parts[parts.length - 1] || "").toLowerCase();
    if (parts.some((p) => p.toLowerCase() === ".ssh" || p.toLowerCase() === ".aws")) return true;
    if (name.startsWith(".env") && !name.endsWith(".example") && !name.endsWith(".sample")) return true;
    return /\.(pem|key|p12|pfx|keystore|jks)$/.test(name) || name === "id_rsa" || name === "id_ed25519";
  }

  function shouldSkipRelPath(relPath) {
    const parts = String(relPath || "").replace(/\\/g, "/").split("/");
    return parts.slice(0, -1).some((p) => SKIP_DIRS.has(p)) || isSecretAttachPath(relPath);
  }

  function addImageFile(file) {
    if (!file || !file.type || !file.type.startsWith("image/")) return false;
    const reader = new FileReader();
    reader.onload = () => {
      const raw = String(reader.result || "");
      const b64 = raw.includes(",") ? raw.split(",", 2)[1] : raw;
      state.attachments.push({
        kind: "image",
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

  async function readFileAsAttachmentText(file, maxBytes) {
    if (file.size > maxBytes) {
      return `[файл слишком большой: ${file.size} байт, показаны первые ${Math.round(maxBytes / 1024)} KB]\n` +
        await file.slice(0, maxBytes).text().catch(() => "");
    }
    const buf = await file.arrayBuffer();
    const view = new Uint8Array(buf.slice(0, 1024));
    if (view.includes(0)) {
      return `[бинарный файл: ${file.size} байт]`;
    }
    try {
      return new TextDecoder("utf-8", { fatal: false }).decode(buf);
    } catch (_) {
      return `[не удалось декодировать файл: ${file.size} байт]`;
    }
  }

  async function addAnyFile(file, relLabel) {
    if (!file) return;
    const lbl = relLabel || file.webkitRelativePath || file.name || "file";
    if (isSecretAttachPath(lbl)) {
      C.toast(`Пропущен секретный файл: ${lbl}`, "err");
      return;
    }
    if (file.type && file.type.startsWith("image/")) {
      addImageFile(file);
      return;
    }
    const content = await readFileAsAttachmentText(file, MAX_TEXT_ATTACH_BYTES);
    state.attachments.push({
      kind: "file",
      label: lbl,
      size: file.size,
      content,
    });
    A.renderAttachments();
  }

  async function addFolderFiles(fileList, folderLabel) {
    const files = Array.from(fileList || []).filter((f) => {
      const rel = f.webkitRelativePath || f._relPath || f.name;
      return rel && !shouldSkipRelPath(rel);
    });
    if (!files.length) {
      C.toast("В папке нет подходящих файлов (или все пропущены фильтрами).", "err");
      return;
    }
    const firstRel = (files[0].webkitRelativePath || files[0]._relPath || "").replace(/\\/g, "/");
    const rootName = folderLabel || firstRel.split("/")[0] || "folder";
    let budget = MAX_FOLDER_TOTAL_BYTES;
    const packed = [];
    for (const f of files.slice(0, 40)) {
      const rel = (f.webkitRelativePath || f._relPath || f.name).replace(/\\/g, "/");
      let content = "";
      if (budget > 0 && !(f.type && f.type.startsWith("image/")) && f.size <= MAX_TEXT_ATTACH_BYTES) {
        const chunk = await readFileAsAttachmentText(f, Math.min(budget, MAX_TEXT_ATTACH_BYTES));
        if (!chunk.startsWith("[бинарный файл")) {
          content = chunk;
          budget -= content.length;
        }
      }
      packed.push({ path: rel, size: f.size, content });
    }
    state.attachments.push({
      kind: "dir",
      label: rootName,
      fileCount: files.length,
      files: packed,
    });
    A.renderAttachments();
    C.toast(`Прикреплена папка «${rootName}»: ${files.length} файл(ов)`, "ok");
  }

  async function readEntryFiles(entry, prefix) {
    if (entry.isFile) {
      return new Promise((resolve) => {
        entry.file((f) => {
          f._relPath = prefix ? `${prefix}/${f.name}` : f.name;
          resolve([f]);
        }, () => resolve([]));
      });
    }
    if (entry.isDirectory && !SKIP_DIRS.has(entry.name)) {
      const reader = entry.createReader();
      const out = [];
      while (true) {
        const batch = await new Promise((resolve) => reader.readEntries(resolve, () => resolve([])));
        if (!batch || !batch.length) break;
        for (const child of batch) {
          const nextPref = prefix ? `${prefix}/${entry.name}` : entry.name;
          out.push(...await readEntryFiles(child, nextPref));
        }
        if (out.length >= 200) break;
      }
      return out;
    }
    return [];
  }

  async function handleDroppedFiles(fileList, dataTransferItems) {
    if (dataTransferItems && dataTransferItems.length) {
      const entries = [];
      for (const it of Array.from(dataTransferItems)) {
        if (typeof it.webkitGetAsEntry === "function") {
          const en = it.webkitGetAsEntry();
          if (en) entries.push(en);
        }
      }
      if (entries.some((e) => e.isDirectory)) {
        for (const en of entries) {
          if (en.isDirectory) {
            const subFiles = await readEntryFiles(en, "");
            await addFolderFiles(subFiles, en.name);
          } else {
            const single = await readEntryFiles(en, "");
            for (const sf of single) await addAnyFile(sf, sf._relPath || sf.name);
          }
        }
        return;
      }
    }
    for (const file of Array.from(fileList || [])) {
      await addAnyFile(file);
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
    el("btn-resume")?.addEventListener("click", A.resumeLastTurn);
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
    el("btn-export-html")?.addEventListener("click", A.exportSessionHtml);
    el("btn-toggle-console")?.addEventListener("click", () => A.toggleConsole());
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
    el("btn-adversarial-toggle")?.addEventListener("click", async () => {
      const r = await C.api("/api/settings", { method: "POST", body: { adversarial_mode: !state.status.adversarial_mode } });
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
    el("dir-picker")?.addEventListener("change", (ev) => {
      addFolderFiles(ev.target.files);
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
      handleDroppedFiles(ev.dataTransfer.files, ev.dataTransfer.items);
    });

    document.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.key.toLowerCase() === "f") {
        ev.preventDefault();
        window.location.href = C.authUrl("search.html");
      } else if ((ev.ctrlKey || ev.metaKey) && (ev.key === "`" || ev.code === "Backquote")) {
        ev.preventDefault();
        A.toggleConsole();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
        ev.preventDefault();
        A.sendChat();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        A.openPalette();
      } else if (ev.key === "Escape" && !ev.defaultPrevented) {
        if (!el("autocomplete-menu").classList.contains("hidden")) A.hideAutocomplete();
        else if (!el("workspace-modal")?.classList.contains("hidden")) el("workspace-modal")?.classList.add("hidden");
        else if (!el("setup-modal")?.classList.contains("hidden")) el("setup-modal")?.classList.add("hidden");
        else if (!el("palette-modal").classList.contains("hidden")) el("palette-modal").classList.add("hidden");
        else if (!el("task-logs-modal").classList.contains("hidden")) A.closeTaskLogs();
        else if (!el("git-modal").classList.contains("hidden")) el("git-modal").classList.add("hidden");
        else if (!el("viewer-modal").classList.contains("hidden")) el("viewer-modal").classList.add("hidden");
        else if (!el("confirm-modal").classList.contains("hidden")) A.answerConfirm("deny");
        else if (state.status.busy) C.api("/api/cancel", { method: "POST" });
      }
    });
  }

  async function browseWorkspace(pathStr) {
  const R = window.VazirRender;
  const r = await C.api(`/api/workspace/browse?path=${encodeURIComponent(pathStr || "")}`);
  if (el("ws-path-input")) el("ws-path-input").value = r.current || "";
  const chips = el("ws-quick-chips");
  if (chips) {
    const items = [{ label: "Home", path: r.home }].concat(
      (r.drives || []).map((d) => ({ label: d, path: d }))
    );
    chips.innerHTML = items
      .map((x) => `<button class="btn btn-ghost btn-sm" data-ws-browse="${R.escapeHtml(x.path)}">${R.escapeHtml(x.label)}</button>`)
      .join("");
    chips.querySelectorAll("[data-ws-browse]").forEach((b) => {
      b.addEventListener("click", () => browseWorkspace(b.getAttribute("data-ws-browse")));
    });
  }
  const dirsBox = el("ws-dirs-list");
  if (dirsBox) {
    const rows = [];
    if (r.parent) {
      rows.push(`<div class="stack-row" data-ws-browse="${R.escapeHtml(r.parent)}"><span class="stack-row-path">.. (вверх)</span></div>`);
    }
    for (const d of (r.dirs || [])) {
      rows.push(
        `<div class="stack-row" data-ws-browse="${R.escapeHtml(d.path)}">` +
        `<span class="stack-row-path">${C.icon("folder", "", 12)} ${R.escapeHtml(d.name)}</span>` +
        `</div>`
      );
    }
    dirsBox.innerHTML = rows.join("") || `<div class="empty-hint">Подпапок нет</div>`;
    dirsBox.querySelectorAll("[data-ws-browse]").forEach((row) => {
      row.addEventListener("click", () => browseWorkspace(row.getAttribute("data-ws-browse")));
    });
  }
  const recBox = el("ws-recent-list");
  if (recBox) {
    recBox.innerHTML = (r.recent || [])
      .map(
        (p) =>
          `<div class="stack-row" data-ws-pick="${R.escapeHtml(p)}">` +
          `<span class="stack-row-path" title="${R.escapeHtml(p)}">${R.escapeHtml(p)}</span>` +
          `</div>`
      )
      .join("") || `<div class="empty-hint">Нет недавних</div>`;
    recBox.querySelectorAll("[data-ws-pick]").forEach((row) => {
      row.addEventListener("click", () => applyWorkspaceSwitch(row.getAttribute("data-ws-pick")));
    });
  }
}

async function applyWorkspaceSwitch(targetPath) {
  if (!targetPath) return;
  try {
    const r = await C.api("/api/workspace/switch", { method: "POST", body: { path: targetPath } });
    el("workspace-modal")?.classList.add("hidden");
    if (r.status) A.renderStatus(r.status);
    await Promise.all([A.loadRepoFiles(), A.loadCheckpoints(), A.loadSessions()]);
    C.toast(r.message || "Воркспейс переключён", "ok");
  } catch (err) {
    C.toast(err.message, "err");
  }
}

async function openWorkspaceModal() {
  try {
    await browseWorkspace(state.status.workspace_path || "");
    el("workspace-modal")?.classList.remove("hidden");
  } catch (err) {
    C.toast(err.message, "err");
  }
}
A.openWorkspaceModal = openWorkspaceModal;

function bindWorkspaceModal() {
  el("btn-switch-workspace")?.addEventListener("click", openWorkspaceModal);
  el("btn-ws-close")?.addEventListener("click", () => el("workspace-modal")?.classList.add("hidden"));
  el("btn-ws-go")?.addEventListener("click", () => browseWorkspace(el("ws-path-input")?.value || ""));
  el("btn-ws-select")?.addEventListener("click", () => applyWorkspaceSwitch(el("ws-path-input")?.value || ""));
  el("ws-path-input")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      browseWorkspace(ev.target.value);
    }
  });
}

function renderSetupModal(info) {
    const grid = el("setup-providers-grid");
    if (!grid) return;
    const R = window.VazirRender;
    grid.innerHTML = (info.providers || [])
      .map((p) => {
        const isKey = Boolean(p.env_key);
        const stBadge = isKey
          ? `<span class="${p.configured ? "ok-cell" : "session-meta"}">${p.configured ? `✓ ${R.escapeHtml(p.masked || "задан")}` : "не задан"}</span>`
          : `<span class="session-meta">URL</span>`;
        const inpType = isKey ? "password" : "text";
        const valAttr = isKey ? "" : ` value="${R.escapeHtml(p.base_url || "")}"`;
        const ph = isKey ? (p.configured ? `Оставить (${p.masked})` : p.placeholder) : p.placeholder;
        const attr = isKey ? `data-setup-key="${R.escapeHtml(p.env_key)}"` : `data-setup-ollama="1"`;
        return (
          `<label class="field">` +
          `<span>${R.escapeHtml(p.label)} · ${stBadge}</span>` +
          `<input class="input mono-cell" type="${inpType}" ${attr} placeholder="${R.escapeHtml(ph)}"${valAttr} autocomplete="off" />` +
          `</label>`
        );
      })
      .join("");
    const r = info.routing || {};
    const d = info.defaults || {};
    if (el("setup-selection-mode") && r.selection_mode) el("setup-selection-mode").value = r.selection_mode;
    if (el("setup-access-level") && d.access_level) {
      const accMap = { repo: "workspace", "host-read": "inspect", "full-control": "full" };
      el("setup-access-level").value = accMap[d.access_level] || "workspace";
    }
    if (el("setup-confirm-edits")) el("setup-confirm-edits").checked = Boolean(d.confirm_edits);
  }

  async function openSetupModal(forceOpen) {
    try {
      const info = await C.api("/api/setup");
      if (!forceOpen && (!info.setup_needed || localStorage.getItem("vazir_setup_dismissed") === "1")) return;
      renderSetupModal(info);
      el("setup-modal")?.classList.remove("hidden");
    } catch (_) {}
  }
  A.openSetupModal = openSetupModal;

  function bindSetupModal() {
    const modal = el("setup-modal");
    if (!modal) return;
    const closeSkip = async () => {
      localStorage.setItem("vazir_setup_dismissed", "1");
      modal.classList.add("hidden");
      try { await C.api("/api/setup", { method: "POST", body: { skip: true } }); } catch (_) {}
    };
    el("btn-setup-close")?.addEventListener("click", () => modal.classList.add("hidden"));
    el("btn-setup-skip")?.addEventListener("click", closeSkip);
    el("btn-setup-save")?.addEventListener("click", async () => {
      const btn = el("btn-setup-save");
      const keys = {};
      modal.querySelectorAll("[data-setup-key]").forEach((inp) => {
        const v = inp.value.trim();
        if (v === "-") keys[inp.getAttribute("data-setup-key")] = null;
        else if (v) keys[inp.getAttribute("data-setup-key")] = v;
      });
      const ollamaInp = modal.querySelector("[data-setup-ollama]");
      const body = {
        keys,
        ollama_url: ollamaInp ? ollamaInp.value.trim() : "",
        selection_mode: el("setup-selection-mode")?.value || "auto",
        access_level: el("setup-access-level")?.value || "workspace",
        confirm_edits: Boolean(el("setup-confirm-edits")?.checked),
        refresh_models: true,
      };
      btn.disabled = true;
      try {
        const r = await C.api("/api/setup", { method: "POST", body });
        localStorage.setItem("vazir_setup_dismissed", "1");
        modal.classList.add("hidden");
        await A.loadModels();
        if (r.status) A.renderStatus(r.status);
        const added = (r.refresh && r.refresh.added) || 0;
        C.toast(`Настройка сохранена! Добавлено моделей: ${added}`, "ok");
      } catch (err) {
        C.toast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });
  }

  const consoleState = {
    history: [],
    histIdx: -1,
    rawBuf: "",
    lastCmd: "",
    running: false,
    initialized: false,
    renderPending: false,
  };

  function stripNonSgrAnsi(text) {
    return String(text || "")
      .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "")
      .replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, (m) => (m.endsWith("m") ? m : ""))
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "");
  }

  function ansiToHtml(raw) {
    const R = window.VazirRender;
    const clean = stripNonSgrAnsi(raw);
    const re = /\x1b\[([0-9;]*)m/g;
    let out = "";
    let last = 0;
    let cls = [];
    let m;
    while ((m = re.exec(clean)) !== null) {
      if (m.index > last) {
        const chunk = R.escapeHtml(clean.slice(last, m.index));
        out += cls.length ? `<span class="${cls.join(" ")}">${chunk}</span>` : chunk;
      }
      const codes = (m[1] || "0").split(";").map((x) => parseInt(x, 10) || 0);
      for (const c of codes) {
        if (c === 0) cls = [];
        else if (c === 1) { if (!cls.includes("ansi-bold")) cls.push("ansi-bold"); }
        else if (c === 2) { if (!cls.includes("ansi-dim")) cls.push("ansi-dim"); }
        else if (c === 22) cls = cls.filter((x) => x !== "ansi-bold" && x !== "ansi-dim");
        else if (c === 39) cls = cls.filter((x) => !/^ansi-(3|9)\d$/.test(x));
        else if ((c >= 30 && c <= 37) || (c >= 90 && c <= 97)) {
          cls = cls.filter((x) => !/^ansi-(3|9)\d$/.test(x));
          cls.push(`ansi-${c}`);
        }
      }
      last = re.lastIndex;
    }
    if (last < clean.length) {
      const chunk = R.escapeHtml(clean.slice(last));
      out += cls.length ? `<span class="${cls.join(" ")}">${chunk}</span>` : chunk;
    }
    return out;
  }

  function scheduleConsoleRender() {
    if (consoleState.renderPending) return;
    consoleState.renderPending = true;
    requestAnimationFrame(() => {
      consoleState.renderPending = false;
      const out = el("console-output");
      if (!out) return;
      out.innerHTML = ansiToHtml(consoleState.rawBuf);
      out.scrollTop = out.scrollHeight;
    });
  }

  function appendConsoleChunk(chunk) {
    if (!chunk) return;
    consoleState.rawBuf += String(chunk);
    if (consoleState.rawBuf.length > 64000) {
      consoleState.rawBuf = consoleState.rawBuf.slice(-64000);
    }
    scheduleConsoleRender();
  }

  function renderConsoleMeta(st) {
    if (!st) return;
    consoleState.running = Boolean(st.running);
    if (st.cwd && el("console-cwd")) el("console-cwd").textContent = st.cwd;
    const badge = el("console-backend-badge");
    if (badge) {
      const map = { pty: "PTY", conpty: "ConPTY", pipe: "SHELL" };
      badge.textContent = st.running ? (map[st.backend] || "ON") : "OFF";
    }
    const sel = el("console-shell-select");
    if (sel && Array.isArray(st.shells) && st.shells.length) {
      const curVal = st.shell_id || sel.value || st.shells[0].id;
      const R = window.VazirRender;
      sel.innerHTML = st.shells
        .map((s) => `<option value="${R.escapeHtml(s.id)}">${R.escapeHtml(s.label)}</option>`)
        .join("");
      sel.value = curVal;
    }
  }

  function estimateConsoleDims() {
    const out = el("console-output");
    if (!out) return { cols: 100, rows: 24 };
    const cols = Math.max(40, Math.floor((out.clientWidth - 24) / 7.4));
    const rows = Math.max(6, Math.floor((out.clientHeight - 16) / 18));
    return { cols, rows };
  }

  async function initSystemConsole() {
    try {
      const st = await C.api("/api/console/status");
      renderConsoleMeta(st);
      if (typeof st.scrollback === "string" && st.scrollback) {
        consoleState.rawBuf = st.scrollback;
        scheduleConsoleRender();
      }
      if (!st.running) {
        const started = await C.api("/api/console/start", {
          method: "POST",
          body: { shell: st.shell_id || "", cwd: state.status.workspace_path || "" },
        });
        renderConsoleMeta(started);
      }
      const dims = estimateConsoleDims();
      C.api("/api/console/resize", { method: "POST", body: dims }).catch(() => {});
      consoleState.initialized = true;
    } catch (err) {
      appendConsoleChunk(`[ERROR] ${err.message}\n`);
    }
  }

  function toggleConsole(forceOpen) {
    const panel = el("web-console-panel");
    if (!panel) return;
    const shouldOpen = typeof forceOpen === "boolean" ? forceOpen : panel.classList.contains("hidden");
    panel.classList.toggle("hidden", !shouldOpen);
    el("btn-toggle-console")?.classList.toggle("btn-active", shouldOpen);
    if (shouldOpen) {
      const savedH = Number(localStorage.getItem("vazir_console_h") || 0);
      if (savedH >= 140 && savedH <= window.innerHeight * 0.75) {
        panel.style.height = `${savedH}px`;
      }
      if (!consoleState.initialized || !consoleState.running) {
        initSystemConsole();
      }
      el("console-input")?.focus();
    }
  }
  A.toggleConsole = toggleConsole;

  function handleConsoleEvent(data) {
    if (!data) return;
    if (data.cwd && el("console-cwd")) el("console-cwd").textContent = data.cwd;
    if (data.kind === "data") {
      appendConsoleChunk(data.data || "");
    } else if (data.kind === "line") {
      appendConsoleChunk(`${data.line || ""}\n`);
    } else if (data.kind === "exit") {
      consoleState.running = false;
      const badge = el("console-backend-badge");
      if (badge) badge.textContent = "OFF";
      appendConsoleChunk(`\n[Процесс терминала завершён, код: ${data.code ?? 0}]\n`);
    }
  }
  A.handleConsoleEvent = handleConsoleEvent;

  async function runConsoleInput() {
    const inp = el("console-input");
    if (!inp) return;
    const cmd = inp.value;
    const trimmed = cmd.trim();
    inp.value = "";
    if (trimmed) {
      consoleState.history.push(trimmed);
      consoleState.histIdx = consoleState.history.length;
      consoleState.lastCmd = trimmed;
    }
    try {
      if (trimmed.toLowerCase() === "clear" || trimmed.startsWith("/")) {
        const r = await C.api("/api/console/run", { method: "POST", body: { command: trimmed } });
        if (r.cwd && el("console-cwd")) el("console-cwd").textContent = r.cwd;
        if (r.clear) {
          consoleState.rawBuf = "";
          scheduleConsoleRender();
        } else if (r.sync) {
          appendConsoleChunk(`\n> ${trimmed}\n${r.output || ""}\n`);
        }
        return;
      }
      await C.api("/api/console/input", {
        method: "POST",
        body: { data: cmd, append_newline: true },
      });
    } catch (err) {
      appendConsoleChunk(`\n[ERROR] ${err.message}\n`);
    }
  }

  function bindConsoleResizer() {
    const handle = el("console-resizer");
    const panel = el("web-console-panel");
    if (!handle || !panel) return;
    handle.addEventListener("mousedown", (ev) => {
      ev.preventDefault();
      const startY = ev.clientY;
      const startH = panel.getBoundingClientRect().height;
      const onMove = (me) => {
        const maxH = Math.floor(window.innerHeight * 0.72);
        const nextH = Math.max(140, Math.min(maxH, Math.round(startH + (startY - me.clientY))));
        panel.style.height = `${nextH}px`;
        localStorage.setItem("vazir_console_h", String(nextH));
      };
      const onUp = () => {
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
        C.api("/api/console/resize", { method: "POST", body: estimateConsoleDims() }).catch(() => {});
      };
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    });
  }

  function bindConsole() {
    bindConsoleResizer();
    el("btn-console-close")?.addEventListener("click", () => toggleConsole(false));
    el("btn-console-clear")?.addEventListener("click", async () => {
      consoleState.rawBuf = "";
      scheduleConsoleRender();
      try { await C.api("/api/console/clear", { method: "POST", body: {} }); } catch (_) {}
    });
    el("btn-console-run")?.addEventListener("click", runConsoleInput);
    el("btn-console-sigint")?.addEventListener("click", () => C.api("/api/console/interrupt", { method: "POST", body: {} }).catch(() => {}));
    el("btn-console-restart")?.addEventListener("click", async () => {
      const shell = el("console-shell-select")?.value || "";
      consoleState.rawBuf = "";
      scheduleConsoleRender();
      try {
        const st = await C.api("/api/console/restart", { method: "POST", body: { shell, cwd: state.status.workspace_path || "" } });
        renderConsoleMeta(st);
        C.toast(`Терминал перезапущен (${st.shell_label || shell})`, "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("console-shell-select")?.addEventListener("change", async (ev) => {
      consoleState.rawBuf = "";
      scheduleConsoleRender();
      try {
        const st = await C.api("/api/console/restart", {
          method: "POST",
          body: { shell: ev.target.value, cwd: state.status.workspace_path || "" },
        });
        renderConsoleMeta(st);
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-console-fix-error")?.addEventListener("click", () => {
      const ta = el("chat-input");
      if (!ta) return;
      const plain = stripNonSgrAnsi(consoleState.rawBuf).slice(-2500);
      ta.value = `Разбери вывод из системного терминала${consoleState.lastCmd ? ` (\`${consoleState.lastCmd}\`)` : ""} и помоги исправить проблему:\n\n\`\`\`\n${plain}\n\`\`\``;
      A.autoResizeInput();
      ta.focus();
    });
    el("console-output")?.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "c" && !window.getSelection().toString()) {
        ev.preventDefault();
        C.api("/api/console/interrupt", { method: "POST", body: {} }).catch(() => {});
      }
    });
    el("console-input")?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runConsoleInput();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "c" && !window.getSelection().toString() && !ev.target.value) {
        ev.preventDefault();
        C.api("/api/console/interrupt", { method: "POST", body: {} }).catch(() => {});
      } else if (ev.key === "ArrowUp" && consoleState.history.length) {
        ev.preventDefault();
        consoleState.histIdx = Math.max(0, consoleState.histIdx - 1);
        ev.target.value = consoleState.history[consoleState.histIdx] || "";
      } else if (ev.key === "ArrowDown" && consoleState.history.length) {
        ev.preventDefault();
        consoleState.histIdx = Math.min(consoleState.history.length, consoleState.histIdx + 1);
        ev.target.value = consoleState.history[consoleState.histIdx] || "";
      }
    });
  }

  async function boot() {
    state.theme = C.applyTheme(state.theme);
    A.applySubmitMode(state.submitMode);
    bindEvents();
    bindSetupModal();
    bindWorkspaceModal();
    bindConsole();
    await Promise.all([A.loadInitialMessages(), A.loadModels(), A.loadSessions(), A.loadCheckpoints(), A.loadRepoFiles()]);
    const curUrl = new URL(window.location.href);
    const sidParam = curUrl.searchParams.get("session");
    if (sidParam) {
      curUrl.searchParams.delete("session");
      window.history.replaceState(null, "", curUrl.pathname + curUrl.search + curUrl.hash);
      await A.loadSession(sidParam);
    }
    A.connectSSE();
    openSetupModal(false);
    setInterval(() => A.refreshState().catch(() => {}), 8000);
  }

  boot().catch((err) => A.appendMessage("error", `Ошибка инициализации Web UI: ${err.message}`));
})();
