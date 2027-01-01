/* Общие утилиты для страниц Web UI: токен, REST-запросы, тосты, тема и буфер обмена. */
(function () {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const urlToken = params.get("token") || "";
  if (urlToken) {
    try {
      sessionStorage.setItem("vazir_token", urlToken);
    } catch (_) {}
    if (window.history && typeof window.history.replaceState === "function") {
      params.delete("token");
      const qs = params.toString();
      const cleanUrl = window.location.pathname + (qs ? `?${qs}` : "") + window.location.hash;
      window.history.replaceState(null, "", cleanUrl);
    }
  }
  let storedToken = "";
  try {
    storedToken = sessionStorage.getItem("vazir_token") || "";
  } catch (_) {}
  const TOKEN = urlToken || storedToken;

  function authUrl(url) {
    if (!TOKEN) return url;
    const sep = url.includes("?") ? "&" : "?";
    return `${url}${sep}token=${encodeURIComponent(TOKEN)}`;
  }

  async function api(path, options) {
    const opts = Object.assign({ method: "GET", headers: {} }, options || {});
    if (TOKEN) opts.headers["X-Vazir-Token"] = TOKEN;
    if (opts.body && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  function toast(message, kind) {
    const box = document.getElementById("toast-container");
    if (!box) return;
    const node = document.createElement("div");
    node.className = `toast ${kind || "ok"}`;
    node.textContent = message;
    box.appendChild(node);
    setTimeout(() => node.remove(), 3200);
  }

  async function copyText(text, msg) {
    try {
      await navigator.clipboard.writeText(String(text || ""));
      toast(msg || "Скопировано в буфер", "ok");
    } catch (_) {
      toast("Не удалось скопировать", "err");
    }
  }

  function getTheme() {
    return localStorage.getItem("vazir_theme") || systemTheme();
  }

  function systemTheme() {
    return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }

  function icon(name, cls, size) {
    const sz = size || 14;
    const c = cls ? `ui-svg ${cls}` : "ui-svg";
    return `<svg class="${c}" width="${sz}" height="${sz}" aria-hidden="true"><use href="vazir_logo/icons.svg#icon-${name}"/></svg>`;
  }

  function applyTheme(theme) {
    const norm = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", norm);
    // Совпадение с системной темой не сохраняем, чтобы интерфейс продолжал следовать за ОС
    if (norm === systemTheme()) localStorage.removeItem("vazir_theme");
    else localStorage.setItem("vazir_theme", norm);
    const btn = document.getElementById("btn-theme");
    if (btn) btn.innerHTML = icon(norm === "light" ? "theme-moon" : "theme-sun", "", 16);
    return norm;
  }

  function bindNavTokenLinks() {
    document.querySelectorAll("a[href$='.html']").forEach((a) => {
      const href = a.getAttribute("href");
      if (href && TOKEN && !href.includes("token=")) {
        a.setAttribute("href", authUrl(href));
      }
    });
  }

  window.VazirCommon = {
    TOKEN,
    icon,
    authUrl,
    api,
    toast,
    copyText,
    getTheme,
    applyTheme,
    bindNavTokenLinks,
  };
})();
