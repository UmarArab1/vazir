/* SSE-подключение с индикатором обрыва/переподключения, догрузкой истории и cmd_line. */
(function () {
  "use strict";

  const R = window.VazirRender;
  const C = window.VazirCommon;
  const A = window.VazirApp;
  const { state } = A;

  function connectSSE() {
    if (state.source) state.source.close();
    const es = new EventSource(C.authUrl("/api/stream"));
    state.source = es;

    let gotReplay = false;
    es.onopen = () => {
      if (state.sseDisconnected) {
        state.sseDisconnected = false;
        C.toast("Связь восстановлена", "ok");
        setTimeout(() => {
          if (!gotReplay && !state.streamEl) A.loadInitialMessages().catch(() => {});
          gotReplay = false;
        }, 250);
      }
    };

    es.onerror = (ev) => {
      if (ev && ev.data) return;
      if (!state.sseDisconnected) {
        state.sseDisconnected = true;
        A.setTabStatus("reconnecting");
      }
    };

    es.addEventListener("state", (ev) => {
      const st = JSON.parse(ev.data);
      A.renderStatus(st);
      if (!st.busy) {
        state.idleCost = st.total_cost_usd;
        if (!state.holdQueue) A.flushNextQueued();
      }
    });
    const isForActiveSession = (data) =>
      !data || !data.session_id || !state.status.session_id || data.session_id === state.status.session_id;

    es.addEventListener("thinking_start", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      state.liveStep = data.live_step || "Размышляю...";
      A.setTabStatus("thinking");
    });
    es.addEventListener("thinking", (ev) => {
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) return;
      if (!data.text) return;
      const box = A.ensureThinkingBox();
      box.querySelector("pre").textContent += data.text;
      A.setTabStatus("thinking");
    });
    es.addEventListener("thinking_stream_end", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      A.finishThinkingBox();
    });
    es.addEventListener("token", (ev) => {
      if (ev.lastEventId) gotReplay = true;
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) return;
      if (!state.streamEl) {
        A.finishThinkingBox();
        state.liveStep = "Генерирую ответ...";
        state.streamBuf = "";
        state.streamEl = A.appendMessage("assistant", "");
        A.setAssistantStreaming(state.streamEl, true);
      }
      state.streamBuf += data.text || "";
      state.streamEl.dataset.rawContent = state.streamBuf;
      const card = state.streamEl;
      if (!card.dataset.pending) {
        card.dataset.pending = "1";
        requestAnimationFrame(() => {
          delete card.dataset.pending;
          card.querySelector(".msg-body").innerHTML = R.renderMarkdown(card.dataset.rawContent);
          A.scrollFeedBottom(false);
        });
      }
    });
    es.addEventListener("stream_end", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      if (state.streamEl) {
        A.setAssistantStreaming(state.streamEl, false);
        state.lastAssistantEl = state.streamEl;
      }
      state.streamEl = null;
      state.streamBuf = "";
    });
    es.addEventListener("steering", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      A.appendToolRow(`⚡ Steering: ${data.message || ""}`, "ok");
    });
    es.addEventListener("tool_call", (ev) => {
      if (ev.lastEventId) gotReplay = true;
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) return;
      A.finishThinkingBox();
      if (state.streamEl) {
        A.setAssistantStreaming(state.streamEl, false);
        state.lastAssistantEl = state.streamEl;
        state.streamEl = null;
      }
      if (data.live_step) state.liveStep = data.live_step;
      A.appendToolRow(data.message || "", "running");
    });
    es.addEventListener("console", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (A.handleConsoleEvent) A.handleConsoleEvent(data);
    });
    es.addEventListener("cmd_line", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      A.appendCmdLine(data.line || "");
    });
    es.addEventListener("subagent", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      if (data.live_step) state.liveStep = data.live_step;
      if (Array.isArray(data.active_subagents)) A.renderSubagents(data.active_subagents);
      A.appendCmdLine(`↳ ${data.message || ""}`);
    });
    es.addEventListener("tool_result", (ev) => {
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) return;
      if (data.live_step) state.liveStep = data.live_step;
      A.appendToolRow(data.message || "", data.ok ? "ok" : "fail", data.output || "");
    });
    es.addEventListener("diff", (ev) => {
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) return;
      A.appendDiffCard(data.path || "", data.diff || "");
    });
    es.addEventListener("plan", (ev) => {
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) return;
      A.renderPlan(data.items || []);
    });
    es.addEventListener("adversarial", (ev) => {
      const data = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(data)) return;
      if (A.handleAdversarialEvent) A.handleAdversarialEvent(data);
    });
    es.addEventListener("confirm_request", (ev) => {
      const payload = JSON.parse(ev.data || "{}");
      if (!isForActiveSession(payload) && A.renderBgNotify) {
        A.renderBgNotify({ ...payload, kind: "confirm" });
        A.notifyBackground("vazir: требуется подтверждение в фоне", payload.title || "");
        return;
      }
      A.showConfirmModal(payload);
    });
    es.addEventListener("error", (ev) => {
      if (ev.data) {
        try {
          const data = JSON.parse(ev.data);
          if (isForActiveSession(data)) A.appendMessage("error", data.message || "Ошибка");
          else C.toast(data.message || "Ошибка в фоновой сессии", "err");
        } catch (_) {}
      }
    });
    es.addEventListener("done", (ev) => {
      const data = JSON.parse(ev.data);
      if (!isForActiveSession(data)) {
        if (data.status) A.renderStatus(data.status);
        A.loadSessions();
        if (A.renderBgNotify) {
          A.renderBgNotify({
            kind: "done",
            session_id: data.session_id || "",
            session_title: data.session_title || "",
            cancelled: Boolean(data.cancelled),
          });
        }
        C.toast(data.cancelled ? "Фоновая сессия остановлена" : "Ответ готов в фоновой сессии", "ok");
        return;
      }
      const elapsed = state.statusStartTs ? (Date.now() - state.statusStartTs) / 1000 : 0;
      A.finishThinkingBox();
      if (state.streamEl) {
        A.setAssistantStreaming(state.streamEl, false);
        state.lastAssistantEl = state.streamEl;
        state.streamEl = null;
      }
      state.streamBuf = "";
      if (Array.isArray(data.messages)) {
        const msgs = data.messages;
        const lastUser = [...msgs].reverse().find((m) => m.role === "user");
        const lastAsst = [...msgs].reverse().find((m) => m.role === "assistant" && m.content && m.content.trim());
        if (state.turnUserEl && lastUser) {
          A.attachMessageActions(state.turnUserEl, "user", state.turnUserEl.dataset.rawContent, lastUser.index);
        }
        if (state.lastAssistantEl && lastAsst) {
          A.attachMessageActions(state.lastAssistantEl, "assistant", lastAsst.content, lastAsst.index);
        } else if (!state.lastAssistantEl && lastAsst && !data.cancelled) {
          A.appendMessage("assistant", lastAsst.content, lastAsst.index);
        }
      }
      if (data.cancelled) {
        A.appendMessage("error", data.answer || "Задача остановлена пользователем.");
      } else if (elapsed >= 15) {
        A.notifyBackground("vazir: задача завершена", data.answer || "Ответ готов");
      }
      if (state.lastAssistantEl && elapsed && data.status) {
        const cost = Math.max(0, data.status.total_cost_usd - (state.idleCost || 0));
        state.lastAssistantEl.insertAdjacentHTML("beforeend", `<div class="session-meta">${elapsed.toFixed(0)} с · $${cost.toFixed(4)}</div>`);
      }
      state.turnUserEl = null;
      state.lastAssistantEl = null;
      state.toolGroupEl = null;
      state.advCardEl = null;
      if (data.status) A.renderStatus(data.status);
      A.updatePromptOutline();
      A.loadSessions();
      A.loadCheckpoints();
      A.loadRepoFiles();
      A.setTabStatus("ready");
      state.holdQueue = Boolean(data.cancelled);
    });
  }

  A.connectSSE = connectSSE;
})();
