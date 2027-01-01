/* Рендер Markdown, таблиц, подсветка diff и безопасное экранирование без внешних сборщиков. */
(function () {
  "use strict";

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatInline(raw) {
    const codeTokens = [];
    let s = String(raw == null ? "" : raw).replace(/`([^`\n]+)`/g, (_, inner) => {
      const id = codeTokens.length;
      codeTokens.push(`<code>${escapeHtml(inner)}</code>`);
      return `\u0000CODE${id}\u0000`;
    });
    s = escapeHtml(s);
    s = s.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    s = s.replace(/(^|\s)\*([^*\n]+)\*(?=\s|$|[.,!?;:])/g, "$1<em>$2</em>");
    s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeTokens[Number(idx)] || "");
    return s;
  }

  function splitTableRow(line) {
    const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
    return trimmed.split("|").map((c) => c.trim());
  }

  function isTableSep(line) {
    const trimmed = line.trim();
    return /^\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?$/.test(trimmed);
  }

  const _LANG_KW = {
    py: /\b(def|class|return|import|from|as|if|elif|else|for|while|break|continue|pass|try|except|finally|raise|with|yield|lambda|async|await|and|or|not|in|is|None|True|False|assert|del|global|nonlocal)\b/,
    js: /\b(function|const|let|var|return|if|else|for|while|do|break|continue|switch|case|default|try|catch|finally|throw|new|class|extends|super|import|export|from|as|async|await|typeof|instanceof|in|of|null|undefined|true|false|this|void)\b/,
    go: /\b(func|package|import|type|struct|interface|return|if|else|for|range|switch|case|default|break|continue|go|defer|chan|select|map|var|const|nil|true|false|err)\b/,
    rs: /\b(fn|let|mut|const|struct|enum|impl|trait|pub|mod|use|match|if|else|for|while|loop|break|continue|return|async|await|where|ref|move|self|Self|true|false|Some|None|Ok|Err)\b/,
    sh: /\b(if|then|else|elif|fi|for|while|do|done|case|esac|function|return|exit|export|local|echo|cd|source|true|false)\b/,
  };

  function normalizeLang(raw) {
    const low = String(raw || "").toLowerCase().trim();
    if (["py", "python", "pyi"].includes(low)) return "py";
    if (["js", "jsx", "ts", "tsx", "mjs", "cjs", "javascript", "typescript"].includes(low)) return "js";
    if (["go", "golang"].includes(low)) return "go";
    if (["rs", "rust"].includes(low)) return "rs";
    if (["sh", "bash", "zsh", "shell", "ps1"].includes(low)) return "sh";
    if (["json", "jsonc"].includes(low)) return "json";
    if (["yml", "yaml", "toml"].includes(low)) return "yaml";
    if (["html", "htm", "xml", "svg"].includes(low)) return "html";
    if (["css", "scss", "less"].includes(low)) return "css";
    return "text";
  }

  function highlightCode(rawCode, rawLang) {
    const text = String(rawCode || "");
    const lang = normalizeLang(rawLang);
    if (lang === "text") return escapeHtml(text);

    let tokenRe;
    if (lang === "py" || lang === "yaml" || lang === "sh") {
      tokenRe = /(#[^\n]*|"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|@[A-Za-z_][A-Za-z0-9_.]*|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;
    } else if (lang === "html") {
      tokenRe = /(<!--[\s\S]*?-->|<\/?[A-Za-z0-9_:-]+|\/?>|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')/g;
    } else if (lang === "css") {
      tokenRe = /(\/\*[\s\S]*?\*\/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|#[0-9a-fA-F]{3,8}\b|--[a-zA-Z0-9-]+|\b\d+(?:\.\d+)?(?:px|rem|em|%|vh|vw|s|ms)?\b|@[a-zA-Z-]+)/g;
    } else {
      tokenRe = /(\/\/[^\n]*|\/\*[\s\S]*?\*\/|`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;
    }

    const kwRe = _LANG_KW[lang] || null;
    return text.replace(tokenRe, (tok) => {
      const esc = escapeHtml(tok);
      if (lang === "py" || lang === "yaml" || lang === "sh") {
        if (tok.startsWith("#")) return `<span class="tok-com">${esc}</span>`;
        if (tok.startsWith('"') || tok.startsWith("'")) return `<span class="tok-str">${esc}</span>`;
        if (tok.startsWith("@") && lang === "py") return `<span class="tok-dec">${esc}</span>`;
        if (/^\d/.test(tok)) return `<span class="tok-num">${esc}</span>`;
        if (lang === "yaml" && /^(true|false|null|~)$/i.test(tok)) return `<span class="tok-kw">${esc}</span>`;
        if (kwRe && kwRe.test(tok)) return `<span class="tok-kw">${esc}</span>`;
        return esc;
      }
      if (lang === "html") {
        if (tok.startsWith("<!--")) return `<span class="tok-com">${esc}</span>`;
        if (tok.startsWith('"') || tok.startsWith("'")) return `<span class="tok-str">${esc}</span>`;
        if (tok.startsWith("<") || tok === ">" || tok === "/>") return `<span class="tok-kw">${esc}</span>`;
        return esc;
      }
      if (lang === "css") {
        if (tok.startsWith("/*")) return `<span class="tok-com">${esc}</span>`;
        if (tok.startsWith('"') || tok.startsWith("'")) return `<span class="tok-str">${esc}</span>`;
        if (tok.startsWith("@") || tok.startsWith("--")) return `<span class="tok-dec">${esc}</span>`;
        if (tok.startsWith("#") || /^\d/.test(tok)) return `<span class="tok-num">${esc}</span>`;
        return esc;
      }
      if (tok.startsWith("//") || tok.startsWith("/*")) return `<span class="tok-com">${esc}</span>`;
      if (tok.startsWith('"') || tok.startsWith("'") || tok.startsWith("`")) return `<span class="tok-str">${esc}</span>`;
      if (/^\d/.test(tok)) return `<span class="tok-num">${esc}</span>`;
      if (lang === "json" && /^(true|false|null)$/.test(tok)) return `<span class="tok-kw">${esc}</span>`;
      if (kwRe && kwRe.test(tok)) return `<span class="tok-kw">${esc}</span>`;
      return esc;
    });
  }

  function inferLangFromPath(path) {
    const clean = String(path || "");
    const dot = clean.lastIndexOf(".");
    return dot >= 0 ? clean.slice(dot + 1) : "text";
  }

  function renderCodeBlock(lang, code) {
    const langName = escapeHtml(lang || "text");
    const clean = String(code || "").replace(/\n$/, "");
    return (
      `<div class="code-block">` +
      `<div class="code-head"><span class="code-lang">${langName}</span>` +
      `<button type="button" class="code-copy-btn code-wrap-btn" data-wrap-code>Перенос</button>` +
      `<button type="button" class="code-copy-btn copy-btn" data-copy-code>` +
      `<svg class="ui-svg" width="13" height="13" aria-hidden="true"><use href="vazir_logo/icons.svg#icon-copy"/></svg>` +
      `<span>Копировать</span></button></div>` +
      `<pre data-lang="${langName}"><code>${highlightCode(clean, lang)}</code></pre>` +
      `</div>`
    );
  }

  function renderMarkdown(text) {
    const src = String(text == null ? "" : text).replace(/\r\n/g, "\n");
    const blocks = [];
    const codeRe = /```([a-zA-Z0-9_+\-.]*)\n([\s\S]*?)```/g;
    let last = 0;
    let match;
    while ((match = codeRe.exec(src)) !== null) {
      if (match.index > last) {
        blocks.push({ type: "text", val: src.slice(last, match.index) });
      }
      blocks.push({ type: "code", lang: match[1] || "text", val: match[2] });
      last = codeRe.lastIndex;
    }
    if (last < src.length) {
      const tail = src.slice(last);
      const unclosed = tail.match(/```([a-zA-Z0-9_+\-.]*)\n([\s\S]*)$/);
      if (unclosed) {
        const before = tail.slice(0, unclosed.index);
        if (before) blocks.push({ type: "text", val: before });
        blocks.push({ type: "code", lang: unclosed[1] || "text", val: unclosed[2] });
      } else {
        blocks.push({ type: "text", val: tail });
      }
    }

    const html = [];
    for (const block of blocks) {
      if (block.type === "code") {
        html.push(renderCodeBlock(block.lang, block.val));
        continue;
      }
      const lines = block.val.split("\n");
      let listTag = "";
      const closeList = () => {
        if (listTag) {
          html.push(`</${listTag}>`);
          listTag = "";
        }
      };

      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const trimmed = line.trim();
        if (!trimmed) {
          closeList();
          continue;
        }
        if (/^(-{3,}|\*{3,})$/.test(trimmed)) {
          closeList();
          html.push("<hr>");
          continue;
        }
        if (trimmed.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
          closeList();
          const headers = splitTableRow(trimmed);
          const rows = [];
          i += 2;
          while (i < lines.length && lines[i].trim().includes("|")) {
            rows.push(splitTableRow(lines[i]));
            i += 1;
          }
          i -= 1;
          html.push(
            `<div class="table-wrap"><table><thead><tr>` +
            headers.map((h) => `<th>${formatInline(h)}</th>`).join("") +
            `</tr></thead><tbody>` +
            rows.map((r) => `<tr>${headers.map((_, ci) => `<td>${formatInline(r[ci] || "")}</td>`).join("")}</tr>`).join("") +
            `</tbody></table></div>`
          );
          continue;
        }
        const hMatch = trimmed.match(/^(#{1,4})\s+(.*)$/);
        if (hMatch) {
          closeList();
          const lvl = hMatch[1].length;
          html.push(`<h${lvl}>${formatInline(hMatch[2])}</h${lvl}>`);
          continue;
        }
        if (trimmed.startsWith("> ")) {
          closeList();
          html.push(`<blockquote>${formatInline(trimmed.slice(2))}</blockquote>`);
          continue;
        }
        if (/^[-*]\s+/.test(trimmed)) {
          if (listTag !== "ul") {
            closeList();
            listTag = "ul";
            html.push("<ul>");
          }
          html.push(`<li>${formatInline(trimmed.replace(/^[-*]\s+/, ""))}</li>`);
          continue;
        }
        if (/^\d+\.\s+/.test(trimmed)) {
          if (listTag !== "ol") {
            closeList();
            listTag = "ol";
            html.push("<ol>");
          }
          html.push(`<li>${formatInline(trimmed.replace(/^\d+\.\s+/, ""))}</li>`);
          continue;
        }
        closeList();
        html.push(`<p>${formatInline(line)}</p>`);
      }
      closeList();
    }
    return html.join("");
  }

  function diffStats(diffText) {
    let added = 0;
    let removed = 0;
    for (const ln of String(diffText || "").split("\n")) {
      if (ln.startsWith("+++") || ln.startsWith("---")) continue;
      if (ln.startsWith("+")) added += 1;
      else if (ln.startsWith("-")) removed += 1;
    }
    return { added, removed };
  }

  function renderDiffLines(diffText) {
    const lines = String(diffText || "").split("\n");
    return lines
      .map((ln) => {
        let cls = "diff-line";
        if (ln.startsWith("+++") || ln.startsWith("---") || ln.startsWith("diff --git") || ln.startsWith("index ")) {
          cls += " diff-meta";
        } else if (ln.startsWith("@@")) {
          cls += " diff-hunk";
        } else if (ln.startsWith("+")) {
          cls += " diff-add";
        } else if (ln.startsWith("-")) {
          cls += " diff-del";
        }
        return `<span class="${cls}">${escapeHtml(ln)}</span>`;
      })
      .join("");
  }

  function renderDiffSplit(diffText) {
    const lines = String(diffText || "").split("\n");
    let oldLn = 0;
    let newLn = 0;
    const rows = [];
    for (let i = 0; i < lines.length; i++) {
      const ln = lines[i];
      if (ln.startsWith("+++") || ln.startsWith("---") || ln.startsWith("diff --git") || ln.startsWith("index ")) {
        rows.push(`<tr class="diff-split-meta"><td colspan="4">${escapeHtml(ln)}</td></tr>`);
        continue;
      }
      const hMatch = ln.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (hMatch) {
        oldLn = Number(hMatch[1]);
        newLn = Number(hMatch[2]);
        rows.push(`<tr class="diff-split-hunk"><td colspan="4">${escapeHtml(ln)}</td></tr>`);
        continue;
      }
      if (ln.startsWith("-")) {
        const dels = [];
        const adds = [];
        while (i < lines.length && lines[i].startsWith("-") && !lines[i].startsWith("---")) {
          dels.push(lines[i].slice(1));
          i += 1;
        }
        while (i < lines.length && lines[i].startsWith("+") && !lines[i].startsWith("+++")) {
          adds.push(lines[i].slice(1));
          i += 1;
        }
        i -= 1;
        const count = Math.max(dels.length, adds.length);
        for (let k = 0; k < count; k++) {
          const hasL = k < dels.length;
          const hasR = k < adds.length;
          rows.push(
            `<tr>` +
            `<td class="diff-split-num ${hasL ? "diff-split-del" : ""}">${hasL ? oldLn++ : ""}</td>` +
            `<td class="diff-split-code ${hasL ? "diff-split-del" : ""}">${hasL ? escapeHtml(dels[k]) : ""}</td>` +
            `<td class="diff-split-num ${hasR ? "diff-split-add" : ""}">${hasR ? newLn++ : ""}</td>` +
            `<td class="diff-split-code ${hasR ? "diff-split-add" : ""}">${hasR ? escapeHtml(adds[k]) : ""}</td>` +
            `</tr>`
          );
        }
        continue;
      }
      if (ln.startsWith("+")) {
        rows.push(
          `<tr>` +
          `<td class="diff-split-num"></td><td class="diff-split-code"></td>` +
          `<td class="diff-split-num diff-split-add">${newLn++}</td>` +
          `<td class="diff-split-code diff-split-add">${escapeHtml(ln.slice(1))}</td>` +
          `</tr>`
        );
        continue;
      }
      if (ln.startsWith(" ")) {
        rows.push(
          `<tr>` +
          `<td class="diff-split-num">${oldLn++}</td><td class="diff-split-code">${escapeHtml(ln.slice(1))}</td>` +
          `<td class="diff-split-num">${newLn++}</td><td class="diff-split-code">${escapeHtml(ln.slice(1))}</td>` +
          `</tr>`
        );
      } else if (ln.length) {
        rows.push(`<tr><td colspan="4" class="diff-split-code">${escapeHtml(ln)}</td></tr>`);
      }
    }
    return `<table class="diff-split-table"><tbody>${rows.join("")}</tbody></table>`;
  }

  function renderNumberedCode(content, lang) {
    const rawLines = String(content || "").replace(/\r\n/g, "\n").split("\n");
    const rows = rawLines.map((raw, idx) => {
      const m = raw.match(/^\s*(\d+)\s*\|\s?(.*)$/);
      const lnNum = m ? Number(m[1]) : idx + 1;
      const codeTxt = m ? m[2] : raw;
      return (
        `<tr class="code-line-row" data-line="${lnNum}">` +
        `<td class="code-line-num">${lnNum}</td>` +
        `<td class="code-line-text">${highlightCode(codeTxt, lang)}</td>` +
        `</tr>`
      );
    });
    return `<table class="code-lines-table"><tbody>${rows.join("")}</tbody></table>`;
  }

  function formatTokens(n) {
    const num = Number(n || 0);
    if (num >= 1000) return (num / 1000).toFixed(num >= 10000 ? 0 : 1) + "k";
    return String(num);
  }

  window.VazirRender = {
    escapeHtml,
    highlightCode,
    inferLangFromPath,
    renderMarkdown,
    renderDiffLines,
    renderDiffSplit,
    renderNumberedCode,
    diffStats,
    formatTokens,
  };
})();
