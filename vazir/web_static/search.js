/* Клиент страницы полнотекстового поиска по всем глобальным сессиям (search.html). */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const R = window.VazirRender;
  const el = (id) => document.getElementById(id);

  let currentTheme = C.applyTheme(C.getTheme());
  let timer = null;

  function highlightText(text, query) {
    const raw = String(text || "");
    const q = String(query || "").trim();
    if (!q) return R.escapeHtml(raw);
    const low = raw.toLowerCase();
    const qLow = q.toLowerCase();
    const idx = low.indexOf(qLow);
    if (idx < 0) return R.escapeHtml(raw);
    const before = R.escapeHtml(raw.slice(0, idx));
    const mid = R.escapeHtml(raw.slice(idx, idx + q.length));
    const after = R.escapeHtml(raw.slice(idx + q.length));
    return `${before}<mark class="search-hit-mark">${mid}</mark>${after}`;
  }

  function renderWorkspaces(workspaces, selected) {
    const sel = el("search-workspace-filter");
    if (!sel) return;
    const cur = selected || sel.value || "";
    const opts = [`<option value="">Все воркспейсы</option>`].concat(
      (workspaces || []).map((ws) => `<option value="${R.escapeHtml(ws)}">${R.escapeHtml(ws)}</option>`)
    );
    sel.innerHTML = opts.join("");
    sel.value = cur;
  }

  function renderResults(data) {
    const box = el("search-results");
    const countEl = el("search-count");
    const list = data.results || [];
    const q = data.query || "";
    countEl.textContent = q
      ? `Найдено сессий: ${list.length}`
      : `Всего глобальных сессий: ${list.length}`;

    if (!list.length) {
      box.innerHTML = `<div class="empty-hint search-empty">По вашему запросу ничего не найдено.</div>`;
      return;
    }
    box.innerHTML = list
      .map((s) => {
        const wsLabel = s.workspace_path || s.workspace_name || "без воркспейса";
        const model = s.active_model || s.selection_mode || "auto";
        const dateStr = (s.updated_at || s.created_at || "").replace("T", " ").slice(0, 16);
        const snip = s.snippet ? `<div class="search-card-snippet">${highlightText(s.snippet, q)}</div>` : "";
        const matchBadge = s.matched_in ? `<span class="badge badge-model">${R.escapeHtml(s.matched_in)}</span>` : "";
        return (
          `<article class="search-card vazir-enter" data-open-sid="${R.escapeHtml(s.id)}">` +
          `<div class="search-card-head">` +
          `<strong class="search-card-title">${highlightText(s.title || s.id, q)}</strong>` +
          matchBadge +
          `</div>` +
          `<div class="search-card-ws mono-cell" title="${R.escapeHtml(wsLabel)}">` +
          `${C.icon("folder", "", 12)}<span>${R.escapeHtml(wsLabel)}</span>` +
          `</div>` +
          snip +
          `<div class="search-card-foot session-meta">` +
          `<span>${R.escapeHtml(model)} · ${s.message_count} msgs · $${Number(s.total_cost_usd || 0).toFixed(4)}</span>` +
          `<span>${R.escapeHtml(dateStr)}</span>` +
          `</div>` +
          `</article>`
        );
      })
      .join("");
    box.querySelectorAll("[data-open-sid]").forEach((card) => {
      card.addEventListener("click", () => {
        const sid = card.getAttribute("data-open-sid");
        window.location.href = C.authUrl(`index.html?session=${encodeURIComponent(sid)}`);
      });
    });
  }

  async function runSearch() {
    const q = (el("global-search-input")?.value || "").trim();
    const ws = (el("search-workspace-filter")?.value || "").trim();
    try {
      const r = await C.api(
        `/api/sessions/search?q=${encodeURIComponent(q)}&workspace=${encodeURIComponent(ws)}`
      );
      renderWorkspaces(r.workspaces || [], ws);
      renderResults(r);
    } catch (err) {
      C.toast(err.message, "err");
    }
  }

  function bind() {
    C.bindNavTokenLinks();
    el("btn-theme").addEventListener("click", () => {
      currentTheme = C.applyTheme(currentTheme === "dark" ? "light" : "dark");
    });
    el("global-search-input").addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(runSearch, 140);
    });
    el("search-workspace-filter").addEventListener("change", runSearch);
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") window.location.href = C.authUrl("index.html");
    });
  }

  bind();
  runSearch();
})();
