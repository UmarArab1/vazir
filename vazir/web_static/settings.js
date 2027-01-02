/* Клиент страницы настроек settings.html. */
(function () {
  "use strict";

  const C = window.VazirCommon;
  const R = window.VazirRender;
  const el = (id) => document.getElementById(id);

  let currentTheme = C.applyTheme(C.getTheme());

  function fillSelect(selectEl, options, value) {
    selectEl.innerHTML = options
      .map((opt) => `<option value="${R.escapeHtml(opt.value)}">${R.escapeHtml(opt.label)}</option>`)
      .join("");
    if (value !== undefined && value !== null) selectEl.value = String(value);
  }

  function switchTab(tabName) {
    document.querySelectorAll(".settings-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-tab") === tabName);
    });
    document.querySelectorAll(".settings-pane").forEach((pane) => {
      pane.classList.toggle("active", pane.getAttribute("data-pane") === tabName);
    });
  }

  function renderData(data) {
    const r = data.routing || {};
    const b = data.budget || {};
    const p = data.project || {};
    const pr = data.prompts || {};
    const ui = data.ui || {};
    const tools = data.tools || {};

    const modelOpts = [{ value: "auto", label: "auto (каскад)" }].concat(
      (data.models || []).map((m) => ({ value: m.name, label: `${m.model || m.name} (${m.provider})` }))
    );
    fillSelect(el("set-active-model"), modelOpts, r.active_model || "auto");
    fillSelect(el("set-selection-mode"), (r.selection_modes || []).map((v) => ({ value: v, label: v })), r.selection_mode);
    fillSelect(el("set-thinking-level"), (r.thinking_levels || []).map((v) => ({ value: v, label: v })), r.thinking_level);
    el("set-cooldown-sec").value = Number(r.cooldown_sec || 0);
    el("set-allow-fallback").checked = Boolean(r.allow_fallback);

    const tbody = el("models-table-body");
    tbody.innerHTML = (data.model_details || [])
      .map(
        (m) =>
          `<tr>` +
          `<td><strong>${R.escapeHtml(m.model)}</strong></td>` +
          `<td>${R.escapeHtml(m.provider)}</td>` +
          `<td class="mono-cell">${R.escapeHtml(m.name)}</td>` +
          `<td>${R.escapeHtml(m.tier)}</td>` +
          `<td>${m.context_window ? R.formatTokens(m.context_window) : "—"}</td>` +
          `<td class="${m.has_key ? "ok-cell" : "err-cell"}">${m.has_key ? "✓ задан" : "✗ нет"}</td>` +
          `<td>${m.cooldown_remaining ? `${m.cooldown_remaining}s` : "—"}</td>` +
          `</tr>`
      )
      .join("");
    el("models-missing-box").textContent = (data.missing || []).join(" · ");
    renderProviderKeys(data.providers || []);

    fillSelect(el("set-access-level"), (p.access_levels || []).map((v) => ({ value: v, label: v.toUpperCase() })), p.access_level);
    el("set-max-steps").value = Number(b.max_steps || 20);
    el("set-max-cost").value = Number(b.max_cost_usd || 1.0);
    el("set-warn-ratio").value = Number(b.budget_warn_ratio || 0.8);
    el("set-max-ctx").value = Number(b.max_context_tokens || 120000);
    el("set-max-tool-out").value = Number(b.max_tool_output_chars || 16000);
    el("set-cmd-timeout").value = Number(p.command_timeout || 120);
    el("set-plan-mode").checked = Boolean(p.plan_mode);
    el("set-confirm-edits").checked = Boolean(p.confirm_edits);
    el("set-auto-lsp").checked = Boolean(p.auto_lsp_check);
    el("set-auto-map").checked = Boolean(p.auto_context_map);
    el("set-notes-enabled").checked = Boolean(p.notes_enabled);
    el("set-allow-local-net").checked = Boolean(p.allow_local_net);
    el("set-verify-cmds").value = (p.verification_commands || []).join("\n");

    const attr = data.attribution || {};
    if (el("set-attr-mode")) el("set-attr-mode").value = attr.mode || "co_author";
    if (el("set-attr-name")) el("set-attr-name").value = attr.co_author_name || "Vazir AI";
    if (el("set-attr-email")) el("set-attr-email").value = attr.co_author_email || "vazir-ai[bot]@users.noreply.github.com";
    if (el("set-attr-pr-badge")) el("set-attr-pr-badge").checked = attr.pr_badge !== false;
    if (el("set-attr-dco")) el("set-attr-dco").checked = Boolean(attr.dco_signoff);

    fillSelect(el("set-active-prompt"), (pr.prompt_modes || []).map((v) => ({ value: v, label: v })), pr.active_prompt);
    el("set-custom-prompt").value = pr.custom_prompt || "";
    el("effective-prompt-preview").textContent = pr.effective_prompt || "";

    el("set-web-submit").value = localStorage.getItem("vazir_submit_mode") || "ctrl+enter";
    el("set-web-auto-expand-think").checked = localStorage.getItem("vazir_expand_think") === "1";
    el("set-web-notifications").checked = localStorage.getItem("vazir_notify") === "1";
    el("set-cli-submit").value = ui.submit_key || "enter";
    el("set-notify-threshold").value = Number(ui.notify_threshold_sec || 15);
    el("set-auto-save-model").checked = Boolean(ui.auto_save_model);
    el("set-show-logo").checked = Boolean(ui.show_logo);

    renderTools(tools);
  }

  function renderProviderKeys(providers) {
    const box = el("provider-keys-grid");
    if (!box) return;
    box.innerHTML = (providers || [])
      .map((p) => {
        const isKey = Boolean(p.env_key);
        const isConfigured = isKey ? Boolean(p.configured) : Boolean(p.base_url);
        const dotCls = isKey ? (p.configured ? "ok" : "idle") : "ok";
        const statusTxt = isKey
          ? (p.configured ? `✓ Активен (${R.escapeHtml(p.masked || "задан")})` : "— Не настроен")
          : "Локальный сервер";
        const keyFieldHtml = isKey
          ? `<div class="provider-input-wrap">` +
            `<input class="input mono-cell" type="password" data-cred-key="${R.escapeHtml(p.env_key)}" placeholder="${R.escapeHtml(p.configured ? `Оставить (${p.masked}) или ввести новый` : p.placeholder)}" autocomplete="off" />` +
            `<button class="btn-icon" type="button" data-toggle-secret="${R.escapeHtml(p.id)}" title="Показать / скрыть ключ">${C.icon("eye", "", 15)}</button>` +
            `</div>`
          : `<input class="input mono-cell" type="text" data-ollama-url="1" value="${R.escapeHtml(p.base_url || p.default_url || "")}" placeholder="${R.escapeHtml(p.placeholder)}" autocomplete="off" />`;

        const advHtml = (isKey && p.has_base_url && p.base_url_env)
          ? `<details class="provider-advanced">` +
            `<summary><span>Дополнительно (Base URL)</span></summary>` +
            `<input class="input input-sm mono-cell" type="text" data-base-url-env="${R.escapeHtml(p.base_url_env)}" value="${R.escapeHtml(p.base_url || "")}" placeholder="${R.escapeHtml(p.default_url || "")}" autocomplete="off" />` +
            `</details>`
          : "";

        const portalLink = p.portal_url
          ? `<a class="btn btn-ghost btn-sm" href="${R.escapeHtml(p.portal_url)}" target="_blank" rel="noopener noreferrer">Получить ключ ↗</a>`
          : "";

        const connectGhBtn = p.id === "github"
          ? `<button class="btn btn-primary btn-sm" type="button" data-connect-github="1">${C.icon("plug", "", 13)}<span>Connect GitHub</span></button>`
          : "";

        return (
          `<article class="provider-card" data-provider-card="${R.escapeHtml(p.id)}">` +
          `<div class="provider-card-head">` +
          `<div class="provider-card-title"><span class="provider-status-dot ${dotCls}" data-status-dot="${R.escapeHtml(p.id)}"></span><strong>${R.escapeHtml(p.label)}</strong></div>` +
          `<span class="provider-status-badge ${isConfigured ? "ok-cell" : "session-meta"}" data-status-badge="${R.escapeHtml(p.id)}">${statusTxt}</span>` +
          `</div>` +
          keyFieldHtml +
          advHtml +
          `<div class="provider-test-msg hidden" data-test-msg="${R.escapeHtml(p.id)}"></div>` +
          `<div class="provider-card-foot">` +
          connectGhBtn +
          `<button class="btn btn-sm" type="button" data-test-provider="${R.escapeHtml(p.id)}">${C.icon("activity", "", 13)}<span>Проверить связь</span></button>` +
          portalLink +
          `</div>` +
          `</article>`
        );
      })
      .join("");

    box.querySelectorAll("[data-toggle-secret]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const card = btn.closest("[data-provider-card]");
        const inp = card?.querySelector("[data-cred-key]");
        if (!inp) return;
        const reveal = inp.type === "password";
        inp.type = reveal ? "text" : "password";
        btn.innerHTML = C.icon(reveal ? "eye-off" : "eye", "", 15);
      });
    });

    box.querySelectorAll("[data-connect-github]").forEach((btn) => {
  btn.addEventListener("click", () => startGitHubDeviceFlow(btn));
});

box.querySelectorAll("[data-test-provider]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const prov = btn.getAttribute("data-test-provider");
        const card = btn.closest("[data-provider-card]");
        const keyInp = card?.querySelector("[data-cred-key]");
        const urlInp = card?.querySelector("[data-base-url-env], [data-ollama-url]");
        const msgBox = card?.querySelector(`[data-test-msg="${prov}"]`);
        const dot = card?.querySelector(`[data-status-dot="${prov}"]`);
        const badge = card?.querySelector(`[data-status-badge="${prov}"]`);
        btn.disabled = true;
        if (msgBox) {
          msgBox.className = "provider-test-msg session-meta";
          msgBox.textContent = "Проверка связи...";
        }
        try {
          const r = await C.api("/api/keys/test", {
            method: "POST",
            body: {
              provider: prov,
              api_key: keyInp ? keyInp.value.trim() : "",
              base_url: urlInp ? urlInp.value.trim() : "",
            },
          });
          if (r.ok) {
            const cnt = typeof r.models_count === "number" && r.models_count > 0 ? ` · моделей: ${r.models_count}` : "";
            const txt = `${r.message || "Подключение успешно"}${cnt}`;
            if (msgBox) {
              msgBox.className = "provider-test-msg ok-cell";
              msgBox.textContent = `✓ ${txt}`;
            }
            if (dot) dot.className = "provider-status-dot ok";
            if (badge) {
              badge.className = "provider-status-badge ok-cell";
              badge.textContent = "✓ Подключён";
            }
            C.toast(`${prov}: ${txt}`, "ok");
          } else {
            const errTxt = r.error || "Ошибка доступа";
            if (msgBox) {
              msgBox.className = "provider-test-msg err-cell";
              msgBox.textContent = `✗ ${errTxt}`;
            }
            if (dot) dot.className = "provider-status-dot err";
            if (badge) {
              badge.className = "provider-status-badge err-cell";
              badge.textContent = "✗ Ошибка доступа";
            }
            C.toast(`${prov}: ${errTxt}`, "err");
          }
        } catch (err) {
          if (msgBox) {
            msgBox.className = "provider-test-msg err-cell";
            msgBox.textContent = `✗ ${err.message}`;
          }
          if (dot) dot.className = "provider-status-dot err";
          C.toast(err.message, "err");
        } finally {
          btn.disabled = false;
        }
      });
    });
  }
let ghDevicePollTimer = null;

function stopGitHubDevicePoll() {
  if (ghDevicePollTimer) {
    clearInterval(ghDevicePollTimer);
    ghDevicePollTimer = null;
  }
  el("github-device-modal")?.classList.add("hidden");
}

async function startGitHubDeviceFlow(btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await C.api("/api/auth/github/device/start", { method: "POST", body: {} });
    const modal = el("github-device-modal");
    const codeEl = el("gh-device-user-code");
    const openLink = el("btn-open-gh-device");
    const statusEl = el("gh-device-poll-status");
    if (!r.ok || !r.user_code) {
      throw new Error(r.error || "Не удалось запустить авторизацию GitHub");
    }
    if (codeEl) codeEl.textContent = r.user_code;
    if (openLink) openLink.href = r.verification_uri || "https://github.com/login/device";
    if (statusEl) {
      statusEl.innerHTML = `<img src="vazir_logo/animations/tool-spinner.svg" alt="" width="16" height="16" /><span>Ожидание подтверждения на GitHub...</span>`;
    }
    modal?.classList.remove("hidden");
    C.copyText(r.user_code, `Код ${r.user_code} скопирован в буфер!`);

    const devCode = r.device_code;
    let pollInterval = Math.max(5000, Number(r.interval || 5) * 1000);
    stopGitHubDevicePoll();

    const doPoll = async () => {
      try {
        const pr = await C.api("/api/auth/github/device/poll", {
          method: "POST",
          body: { device_code: devCode },
        });
        if (pr.status === "approved") {
          stopGitHubDevicePoll();
          C.toast(pr.message || "GitHub успешно подключён!", "ok");
          await loadAll();
        } else if (pr.status === "slow_down") {
          pollInterval = Math.max(pollInterval + 5000, Number(pr.interval || 10) * 1000);
          clearInterval(ghDevicePollTimer);
          ghDevicePollTimer = setInterval(doPoll, pollInterval);
        } else if (pr.ok === false) {
          stopGitHubDevicePoll();
          C.toast(pr.error || "Ошибка авторизации GitHub", "err");
        }
      } catch (_) {}
    };
    ghDevicePollTimer = setInterval(doPoll, pollInterval);
  } catch (err) {
    C.toast(err.message, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderTools(tools) {
    const mcpRows = tools.mcp || [];
    el("mcp-table-body").innerHTML = mcpRows.length
      ? mcpRows
          .map((row) => `<tr>${row.map((c) => `<td>${R.escapeHtml(c)}</td>`).join("")}</tr>`)
          .join("")
      : `<tr><td colspan="5" class="empty-hint">MCP-серверы не настроены</td></tr>`;

    const lspRows = tools.lsp || [];
    el("lsp-list").innerHTML = lspRows.length
      ? lspRows.map((x) => `<div class="stack-row"><span>${R.escapeHtml(x.lang)}</span><span class="session-meta">${R.escapeHtml(x.cmd)}</span></div>`).join("")
      : `<div class="empty-hint">LSP-серверы не найдены</div>`;

    const skillItems = [].concat(
      (tools.skills || []).map((s) => ({ name: s.name, meta: `skill · ${s.source}` })),
      (tools.commands || []).map((c) => ({ name: c.name, meta: `cmd · ${c.source}` }))
    );
    el("skills-list").innerHTML = skillItems.length
      ? skillItems.map((x) => `<div class="stack-row"><span>${R.escapeHtml(x.name)}</span><span class="session-meta">${R.escapeHtml(x.meta)}</span></div>`).join("")
      : `<div class="empty-hint">Навыки и команды не найдены</div>`;

    const exts = tools.extensions || [];
    const extBox = el("extensions-list");
    extBox.innerHTML = exts.length
      ? exts
          .map(
            (e) =>
              `<div class="stack-row ext-item-row">` +
              `<span><strong>${R.escapeHtml(e.name)}</strong> <span class="session-meta">v${R.escapeHtml(e.version || "0")} · ${R.escapeHtml(e.source)}</span></span>` +
              `<button class="btn btn-ghost btn-sm" data-rm-ext="${R.escapeHtml(e.name)}" title="Удалить">${C.icon("trash", "", 13)}</button>` +
              `</div>`
          )
          .join("")
      : `<div class="empty-hint">Расширения не установлены</div>`;
    extBox.querySelectorAll("[data-rm-ext]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.getAttribute("data-rm-ext");
        try {
          const r = await C.api("/api/extensions/remove", { method: "POST", body: { name } });
          await loadAll();
          C.toast(r.message || `Удалено: ${name}`, "ok");
        } catch (err) {
          C.toast(err.message, "err");
        }
      });
    });

    const hooks = tools.hooks || [];
    el("hooks-table-body").innerHTML = hooks.length
      ? hooks
          .map(
            (h) =>
              `<tr>` +
              `<td>${R.escapeHtml(h.event)}</td>` +
              `<td class="mono-cell">${R.escapeHtml(h.matcher)}</td>` +
              `<td class="mono-cell">${R.escapeHtml(h.command)}</td>` +
              `<td>${R.escapeHtml(h.source)}</td>` +
              `<td class="${h.trusted ? "ok-cell" : "err-cell"}"><span class="hook-trust">${C.icon(h.trusted ? "shield-check" : "shield-off", "", 13)}<span>${h.trusted ? "да" : "нет"}</span></span></td>` +
              `</tr>`
          )
          .join("")
      : `<tr><td colspan="5" class="empty-hint">Хуки не настроены</td></tr>`;
  }

  async function loadAll() {
    const [full, notes] = await Promise.all([C.api("/api/settings/full"), C.api("/api/notes")]);
    renderData(full);
    el("notes-editor").value = notes.content || "";
  }

  async function saveAll() {
    localStorage.setItem("vazir_submit_mode", el("set-web-submit").value);
    localStorage.setItem("vazir_expand_think", el("set-web-auto-expand-think").checked ? "1" : "0");
    const wantsNotify = el("set-web-notifications").checked;
    localStorage.setItem("vazir_notify", wantsNotify ? "1" : "0");
    if (wantsNotify && "Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }

    const persist = el("chk-persist").checked;
    const modelTarget = el("set-active-model").value;
    await C.api("/api/models/select", { method: "POST", body: { model: modelTarget } });

    const payload = {
      persist,
      selection_mode: el("set-selection-mode").value,
      thinking_level: el("set-thinking-level").value,
      cooldown_sec: Number(el("set-cooldown-sec").value || 0),
      allow_fallback: el("set-allow-fallback").checked,
      access_level: el("set-access-level").value,
      max_steps: Number(el("set-max-steps").value || 20),
      max_cost_usd: Number(el("set-max-cost").value || 1.0),
      budget_warn_ratio: Number(el("set-warn-ratio").value || 0.8),
      max_context_tokens: Number(el("set-max-ctx").value || 120000),
      max_tool_output_chars: Number(el("set-max-tool-out").value || 16000),
      command_timeout: Number(el("set-cmd-timeout").value || 120),
      plan_mode: el("set-plan-mode").checked,
      confirm_edits: el("set-confirm-edits").checked,
      auto_lsp_check: el("set-auto-lsp").checked,
      auto_context_map: el("set-auto-map").checked,
      notes_enabled: el("set-notes-enabled").checked,
      allow_local_net: el("set-allow-local-net").checked,
      verification_commands: el("set-verify-cmds").value.split("\n").map((s) => s.trim()).filter(Boolean),
      attribution: {
        mode: el("set-attr-mode")?.value || "co_author",
        co_author_name: el("set-attr-name")?.value.trim() || "Vazir AI",
        co_author_email: el("set-attr-email")?.value.trim() || "vazir-ai[bot]@users.noreply.github.com",
        pr_badge: Boolean(el("set-attr-pr-badge")?.checked),
        dco_signoff: Boolean(el("set-attr-dco")?.checked),
      },
      active_prompt: el("set-active-prompt").value,
      custom_prompt: el("set-custom-prompt").value,
      submit_key: el("set-cli-submit").value,
      notify_threshold_sec: Number(el("set-notify-threshold").value || 15),
      auto_save_model: el("set-auto-save-model").checked,
      show_logo: el("set-show-logo").checked,
    };
    await C.api("/api/settings/full", { method: "POST", body: payload });
    await loadAll();
    C.toast(persist ? "Настройки применены и сохранены в конфиг" : "Настройки применены для сессии", "ok");
  }

  let dirty = false;

  function bind() {
    document.querySelector(".settings-content").addEventListener("input", (ev) => {
      if (ev.target.id !== "ext-install-src") dirty = true;
    });
    window.addEventListener("beforeunload", (ev) => {
      if (dirty) ev.preventDefault();
    });
    C.bindNavTokenLinks();
    el("btn-theme").addEventListener("click", () => {
      currentTheme = C.applyTheme(currentTheme === "dark" ? "light" : "dark");
    });
    document.querySelectorAll(".settings-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    });
    el("btn-close-gh-device")?.addEventListener("click", stopGitHubDevicePoll);
el("btn-copy-gh-code")?.addEventListener("click", () => {
  const code = el("gh-device-user-code")?.textContent || "";
  if (code) C.copyText(code, "Код скопирован");
});
el("btn-save-settings").addEventListener("click", () => {
      saveAll().then(() => { dirty = false; }).catch((err) => C.toast(err.message, "err"));
    });
    el("btn-discover-ollama").addEventListener("click", async () => {
      try {
        const r = await C.api("/api/models/discover", {
          method: "POST",
          body: { persist: el("chk-persist").checked },
        });
        await loadAll();
        C.toast(`Ollama: найдено ${r.discovered.length}, добавлено ${r.added}`, "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    const refCloudBtn = el("btn-refresh-cloud-models");
    if (refCloudBtn) {
      refCloudBtn.addEventListener("click", async () => {
        refCloudBtn.disabled = true;
        try {
          const r = await C.api("/api/models/refresh", {
            method: "POST",
            body: { persist: el("chk-persist").checked },
          });
          await loadAll();
          C.toast(`Модели обновлены: добавлено ${r.added || 0} (всего ${r.total_models || 0})`, "ok");
        } catch (err) {
          C.toast(err.message, "err");
        } finally {
          refCloudBtn.disabled = false;
        }
      });
    }
    const saveKeysBtn = el("btn-save-provider-keys");
    if (saveKeysBtn) {
      saveKeysBtn.addEventListener("click", async () => {
        const keys = {};
        document.querySelectorAll("[data-cred-key]").forEach((inp) => {
          const v = inp.value.trim();
          if (v === "-") keys[inp.getAttribute("data-cred-key")] = null;
          else if (v) keys[inp.getAttribute("data-cred-key")] = v;
        });
        const baseUrls = {};
        document.querySelectorAll("[data-base-url-env]").forEach((inp) => {
          const envK = inp.getAttribute("data-base-url-env");
          const v = inp.value.trim();
          if (envK) baseUrls[envK] = v;
        });
        const ollamaInp = document.querySelector("[data-ollama-url]");
        const body = { keys, base_urls: baseUrls, refresh_models: true };
        if (ollamaInp && ollamaInp.value.trim()) body.ollama_url = ollamaInp.value.trim();
        saveKeysBtn.disabled = true;
        try {
          const r = await C.api("/api/setup", { method: "POST", body });
          await loadAll();
          dirty = false;
          const added = (r.refresh && r.refresh.added) || 0;
          C.toast(`Ключи сохранены. Добавлено моделей: ${added}`, "ok");
        } catch (err) {
          C.toast(err.message, "err");
        } finally {
          saveKeysBtn.disabled = false;
        }
      });
    }
    el("btn-clear-all-keys")?.addEventListener("click", async () => {
      if (!window.confirm("Удалить все сохранённые API-ключи из credentials.json?")) return;
      try {
        await C.api("/api/keys/clear", { method: "POST", body: {} });
        await loadAll();
        dirty = false;
        C.toast("Все сохранённые ключи очищены", "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-save-attribution")?.addEventListener("click", async () => {
      try {
        await C.api("/api/settings/attribution", {
          method: "POST",
          body: {
            persist: el("chk-persist").checked,
            mode: el("set-attr-mode")?.value || "co_author",
            co_author_name: el("set-attr-name")?.value.trim() || "Vazir AI",
            co_author_email: el("set-attr-email")?.value.trim() || "vazir-ai[bot]@users.noreply.github.com",
            pr_badge: Boolean(el("set-attr-pr-badge")?.checked),
            dco_signoff: Boolean(el("set-attr-dco")?.checked),
          },
        });
        dirty = false;
        C.toast("Настройки авторства сохранены", "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-save-notes").addEventListener("click", async () => {
      try {
        await C.api("/api/notes", { method: "POST", body: { content: el("notes-editor").value } });
        await loadAll();
        dirty = false;
        C.toast("Заметки .ai/NOTES.md сохранены", "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-import-mcp").addEventListener("click", async () => {
      try {
        const r = await C.api("/api/mcp/import", { method: "POST", body: {} });
        await loadAll();
        C.toast(r.count ? `Импортировано MCP: ${r.count} (${(r.imported || []).join(", ")})` : "Новых MCP-серверов не найдено", "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-install-ext").addEventListener("click", async () => {
      const src = el("ext-install-src").value.trim();
      if (!src) return C.toast("Укажите путь или git URL", "err");
      try {
        const r = await C.api("/api/extensions/install", { method: "POST", body: { source: src } });
        el("ext-install-src").value = "";
        await loadAll();
        C.toast(r.message || "Расширение установлено", "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-reload-mcp").addEventListener("click", async () => {
      try {
        const r = await C.api("/api/mcp/reload", { method: "POST", body: {} });
        await loadAll();
        C.toast(`Обновлено: навыков ${r.skills_count}, команд ${r.commands_count}`, "ok");
      } catch (err) {
        C.toast(err.message, "err");
      }
    });
    el("btn-run-doctor").addEventListener("click", async () => {
      el("doctor-output").textContent = "Выполняется диагностика...";
      try {
        const r = await C.api("/api/doctor/ping", { method: "POST", body: {} });
        el("doctor-output").textContent = (r.checks || [])
          .map((c) => `[${c.status}] ${c.category}: ${c.message}`)
          .join("\n");
      } catch (err) {
        el("doctor-output").textContent = err.message;
      }
    });
  }

  bind();
  loadAll().catch((err) => C.toast(err.message, "err"));
})();
