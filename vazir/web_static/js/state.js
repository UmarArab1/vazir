/* Общее состояние, утилиты и статус шапки для модулей Web UI vazir. */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const el = (id) => document.getElementById(id);

  const state = {
    status: {},
    sessions: [],
    models: [],
    repoFiles: [],
    attachments: [],
    queue: [],
    pendingConfirmId: null,
    thinkingEl: null,
    thinkingStartTs: 0,
    thinkingTimer: null,
    toolGroupEl: null,
    toolStats: { total: 0, ok: 0, fail: 0 },
    advCardEl: null,
    streamEl: null,
    streamBuf: "",
    turnUserEl: null,
    lastAssistantEl: null,
    stickToBottom: true,
    submitMode: localStorage.getItem("vazir_submit_mode") || "ctrl+enter",
    theme: C.getTheme(),
    liveStep: "",
    viewerFilePath: "",
    viewerSelStart: null,
    viewerSelEnd: null,
    gitDiffMode: localStorage.getItem("vazir_diff_mode") || "unified",
    gitActiveFile: "",
    gitCurrentDiff: "",
    activeTaskLogId: "",
    taskLogTimer: null,
    sseDisconnected: false,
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

  function applySubmitMode(mode) {
    state.submitMode = mode === "enter" ? "enter" : "ctrl+enter";
    localStorage.setItem("vazir_submit_mode", state.submitMode);
    const lbl = el("submit-mode-label");
    if (lbl) lbl.textContent = state.submitMode === "enter" ? "Enter" : "Ctrl+Enter";
  }

  function autoResizeInput() {
    const ta = el("chat-input");
    if (!ta) return;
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
    if (!pill) return;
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
      if (fav) fav.href = "vazir_logo/icons/brand/favicon_thinking.svg";
    } else if (mode === "confirm") {
      state.statusStartTs = 0;
      document.title = "vazir — (!) confirm";
      if (txtEl) txtEl.textContent = "confirm";
      pill.classList.add("confirm");
      if (fav) fav.href = "vazir_logo/icons/brand/favicon_confirm.svg";
    } else if (mode === "reconnecting") {
      state.statusStartTs = 0;
      document.title = "vazir — reconnecting...";
      if (txtEl) txtEl.textContent = "reconnecting…";
      pill.classList.add("reconnecting");
    } else {
      state.statusStartTs = 0;
      state.liveStep = "";
      document.title = "vazir — ✓ ready";
      if (txtEl) txtEl.textContent = "ready";
      if (fav) fav.href = "vazir_logo/vazir_app_icon.svg";
    }
  }

  function scrollFeedBottom(force) {
    const feed = el("chat-feed");
    if (!feed) return;
    if (force || state.stickToBottom) {
      feed.scrollTop = feed.scrollHeight;
      const btn = el("btn-scroll-bottom");
      if (btn) btn.classList.add("hidden");
    }
  }

  window.VazirApp = {
    state,
    el,
    applySubmitMode,
    autoResizeInput,
    notifyBackground,
    setTabStatus,
    scrollFeedBottom,
  };
})();
