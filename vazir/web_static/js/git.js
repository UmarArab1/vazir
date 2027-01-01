/* Git-модал: пофайловый список, Stage/Unstage/Revert, Unified/Split diff и авто-коммит. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

  function renderGitDiffView() {
    const box = el("git-diff-body");
    const diff = state.gitCurrentDiff || "Изменений нет.";
    el("btn-diff-unified").classList.toggle("btn-active", state.gitDiffMode === "unified");
    el("btn-diff-split").classList.toggle("btn-active", state.gitDiffMode === "split");
    box.innerHTML = state.gitDiffMode === "split" ? R.renderDiffSplit(diff) : R.renderDiffLines(diff);
  }

  async function loadGitDiff(path, staged) {
    const qs = new URLSearchParams();
    if (path) qs.set("path", path);
    if (staged) qs.set("staged", "1");
    const df = await C.api(`/api/diff${qs.toString() ? "?" + qs.toString() : ""}`);
    state.gitCurrentDiff = df.diff || "Изменений нет.";
    renderGitDiffView();
  }

  async function refreshGitModal() {
    try {
      const st = await C.api("/api/git/status");
      const filesBox = el("git-files-list");
      const items = st.files || [];
      if (!items.length) {
        filesBox.innerHTML = `<div class="empty-hint">Рабочая копия чиста</div>`;
      } else {
        filesBox.innerHTML =
          `<div class="stack-row git-file-row ${state.gitActiveFile === "" ? "active" : ""}" data-git-file="">` +
          `<span class="stack-row-path">Все изменения</span></div>` +
          items
            .map(
              (f) =>
                `<div class="stack-row git-file-row ${state.gitActiveFile === f.path ? "active" : ""}" data-git-file="${R.escapeHtml(f.path)}">` +
                `<span class="stack-row-path" title="${R.escapeHtml(f.path)}">${R.escapeHtml(f.path)}</span>` +
                `<span class="git-file-code">${R.escapeHtml(f.code)}</span>` +
                `<button class="msg-action-btn" data-git-act="${f.staged ? "unstage_file" : "stage_file"}" data-git-path="${R.escapeHtml(f.path)}" title="${f.staged ? "Unstage" : "Stage"}">${C.icon(f.staged ? "minus" : "plus", "", 12)}</button>` +
                (f.untracked ? "" : `<button class="msg-action-btn" data-git-act="revert_file" data-git-path="${R.escapeHtml(f.path)}" title="Откатить">${C.icon("undo", "", 11)}</button>`) +
                `</div>`
            )
            .join("");
        filesBox.querySelectorAll("[data-git-file]").forEach((row) => {
          row.addEventListener("click", (ev) => {
            if (ev.target.closest("[data-git-act]")) return;
            state.gitActiveFile = row.getAttribute("data-git-file") || "";
            refreshGitModal();
          });
        });
        filesBox.querySelectorAll("[data-git-act]").forEach((btn) => {
          btn.addEventListener("click", async (ev) => {
            ev.stopPropagation();
            const action = btn.getAttribute("data-git-act");
            const path = btn.getAttribute("data-git-path");
if (action === "revert_file" && !window.confirm(`Откатить изменения в ${path}?`)) return;
            try {
              await C.api("/api/git/commit", { method: "POST", body: { action, path } });
              C.toast(`${action}: ${path}`, "ok");
              refreshGitModal();
            } catch (err) {
              C.toast(err.message, "err");
            }
          });
        });
      }
      await loadGitDiff(state.gitActiveFile, false);
    } catch (err) {
      el("git-diff-body").textContent = err.message;
    }
  }

  async function openGitModal() {
    state.gitActiveFile = "";
    el("git-modal").classList.remove("hidden");
    await refreshGitModal();
  }

  A.renderGitDiffView = renderGitDiffView;
  A.refreshGitModal = refreshGitModal;
  A.openGitModal = openGitModal;
})();
