/* Просмотрщик файлов с подсветкой синтаксиса, нумерацией строк и вставкой @file:L1-L2. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state, el } = A;

  function updateSelectionHighlight() {
    const body = el("viewer-body");
    const s = state.viewerSelStart;
    const e = state.viewerSelEnd != null ? state.viewerSelEnd : s;
    const minL = s != null ? Math.min(s, e) : null;
    const maxL = s != null ? Math.max(s, e) : null;
    el("viewer-line-start").value = minL != null ? String(minL) : "";
    el("viewer-line-end").value = maxL != null && maxL !== minL ? String(maxL) : "";
    body.querySelectorAll(".code-line-row").forEach((row) => {
      const ln = Number(row.getAttribute("data-line"));
      row.classList.toggle("selected", minL != null && ln >= minL && ln <= maxL);
    });
  }

  async function viewFile(path) {
    try {
      const res = await C.api(`/api/file?path=${encodeURIComponent(path)}`);
      state.viewerFilePath = path;
      state.viewerSelStart = null;
      state.viewerSelEnd = null;
      el("viewer-title").textContent = path;
      el("viewer-range-box").classList.remove("hidden");
      el("viewer-line-start").value = "";
      el("viewer-line-end").value = "";
      const body = el("viewer-body");
      body.dataset.rawText = res.content || "";
      const lang = R.inferLangFromPath ? R.inferLangFromPath(path) : "text";
      body.innerHTML = R.renderNumberedCode(res.content || "", lang);
      body.querySelectorAll(".code-line-row").forEach((row) => {
        row.addEventListener("click", (ev) => {
          const ln = Number(row.getAttribute("data-line"));
          if (ev.shiftKey && state.viewerSelStart != null) {
            state.viewerSelEnd = ln;
          } else if (state.viewerSelStart != null && state.viewerSelEnd == null && ln !== state.viewerSelStart) {
            state.viewerSelEnd = ln;
          } else {
            state.viewerSelStart = ln;
            state.viewerSelEnd = null;
          }
          updateSelectionHighlight();
        });
      });
      el("viewer-modal").classList.remove("hidden");
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  function showTextModal(title, text) {
    state.viewerFilePath = "";
    el("viewer-range-box").classList.add("hidden");
    el("viewer-title").textContent = title;
    const body = el("viewer-body");
    body.dataset.rawText = text || "";
    body.textContent = text || "";
    el("viewer-modal").classList.remove("hidden");
  }

  A.viewFile = viewFile;
  A.showTextModal = showTextModal;
})();
