/* Дополнения UI: черновик, история ввода, клавиши, очередь, закрепление и недавние сессии. */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const R = window.VazirRender;
  const A = window.VazirApp;
  const { state, el } = A;
  const input = el("chat-input");
  const typing = (ev) => /^(INPUT|TEXTAREA|SELECT)$/.test(ev.target.tagName);

  function setInput(text) {
    input.value = text;
    A.autoResizeInput();
    input.focus();
  }

  const draft = localStorage.getItem("vazir_draft");
  if (draft) setInput(draft);
  window.addEventListener("pagehide", () => localStorage.setItem("vazir_draft", input.value));

  let back = 0;
  input.addEventListener("input", () => { back = 0; });
  input.addEventListener("keydown", (ev) => {
    if (ev.key !== "ArrowUp" && ev.key !== "ArrowDown") return;
    if (ev.defaultPrevented || (!back && input.value)) return;
    const past = Array.from(el("chat-feed").querySelectorAll(".msg.user"), (n) => n.dataset.rawContent).reverse();
    const next = Math.max(0, Math.min(past.length, back + (ev.key === "ArrowUp" ? 1 : -1)));
    if (next === back) return;
    ev.preventDefault();
    back = next;
    setInput(back ? past[back - 1] : "");
  });

  document.addEventListener("keydown", (ev) => {
    if (!el("confirm-modal").classList.contains("hidden")) {
      const choice = ev.code === "KeyY" ? "allow" : ev.code === "KeyN" ? "deny" : "";
      if (choice && !ev.ctrlKey && !ev.metaKey) {
        ev.preventDefault();
        A.answerConfirm(choice);
      }
    } else if (ev.key === "?" && !typing(ev)) {
      A.showTextModal("Горячие клавиши", [
        "Ctrl+Enter   отправить",
        "Ctrl+K       командная палитра",
        "↑ / ↓        прошлые запросы (в пустом поле)",
        "Y / N        разрешить / отклонить",
        "Esc          закрыть окно или остановить задачу",
      ].join("\n"));
    }
  });

  el("chat-feed").addEventListener("click", (ev) => {
    const wrap = ev.target.closest("[data-wrap-code]");
    if (wrap) wrap.closest(".code-block").classList.toggle("wrap");
    const more = ev.target.closest("[data-expand]");
    if (more) more.textContent = more.closest(".msg").classList.toggle("collapsed") ? "Показать полностью" : "Свернуть";
  });

  el("queue-bar").addEventListener("click", (ev) => {
    const edit = ev.target.closest("[data-edit-queue]");
    const up = ev.target.closest("[data-up-queue]");
    if (edit) {
      const [item] = state.queue.splice(Number(edit.dataset.editQueue), 1);
      item.images.forEach((im, i) => state.attachments.push({ ...im, label: "image", preview: item.thumbs[i] }));
      A.renderAttachments();
      setInput(item.text);
    } else if (up) {
      const i = Number(up.dataset.upQueue);
      if (i > 0) state.queue.splice(i - 1, 2, state.queue[i], state.queue[i - 1]);
    } else {
      return;
    }
    A.renderQueue();
  });

  const pins = () => JSON.parse(localStorage.getItem("vazir_pins") || "[]");

  function groupName(session) {
    const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(session.updated_at).setHours(0, 0, 0, 0)) / 864e5);
    return days <= 0 ? "Сегодня" : days === 1 ? "Вчера" : "Раньше";
  }

  A.decorateSessions = (box, list) => {
    const pinned = pins();
    const rows = new Map(Array.from(box.querySelectorAll("[data-sid]"), (r) => [r.dataset.sid, r]));
    const sorted = [...list].sort((a, b) => pinned.includes(b.id) - pinned.includes(a.id));
    let last = "";
    for (const s of sorted) {
      const row = rows.get(s.id);
      const isPinned = pinned.includes(s.id);
      const group = isPinned ? "Закреплённые" : groupName(s);
      if (group !== last) box.insertAdjacentHTML("beforeend", `<div class="section-caption">${group}</div>`);
      last = group;
      const pin = document.createElement("button");
      pin.className = "session-act-btn";
      pin.title = isPinned ? "Открепить" : "Закрепить";
      pin.textContent = isPinned ? "★" : "☆";
      pin.addEventListener("click", (ev) => {
        ev.stopPropagation();
        localStorage.setItem("vazir_pins", JSON.stringify(isPinned ? pinned.filter((id) => id !== s.id) : [...pinned, s.id]));
        A.renderSessionsList(state.status.session_id);
      });
      row.querySelector(".session-row-actions").prepend(pin);
      box.appendChild(row);
    }
    A.renderRecent();
  };

  A.renderRecent = () => {
    const welcome = document.querySelector(".welcome-empty");
    if (!welcome) return;
    welcome.querySelector(".welcome-recent")?.remove();
    const box = document.createElement("div");
    box.className = "welcome-recent";
    const recent = state.sessions.filter((s) => s.message_count && s.id !== state.status.session_id).slice(0, 3);
    box.innerHTML = recent.map((s) => `<button class="btn btn-ghost btn-sm" data-recent="${R.escapeHtml(s.id)}">${R.escapeHtml(s.title || s.id)}</button>`).join("");
    box.querySelectorAll("[data-recent]").forEach((b) => b.addEventListener("click", () => A.loadSession(b.dataset.recent)));
    welcome.appendChild(box);
  };

  const shell = el("app-shell");
  const narrow = window.matchMedia("(max-width: 1080px)").matches;
  shell.classList.toggle("right-collapsed", narrow || localStorage.getItem("vazir_right_closed") === "1");
  if (!narrow && localStorage.getItem("vazir_left_closed") === "1") shell.classList.add("left-collapsed");
  new MutationObserver(() => {
    if (!narrow) {
      localStorage.setItem("vazir_right_closed", shell.classList.contains("right-collapsed") ? "1" : "0");
      localStorage.setItem("vazir_left_closed", shell.classList.contains("left-collapsed") ? "1" : "0");
    }
  }).observe(shell, { attributes: true, attributeFilter: ["class"] });
})();
