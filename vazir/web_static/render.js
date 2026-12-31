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

  function renderCodeBlock(lang, code) {
    const langName = escapeHtml(lang || "text");
    return (
      `<div class="code-block">` +
      `<div class="code-head"><span class="code-lang">${langName}</span>` +
      `<button type="button" class="code-copy-btn copy-btn" data-copy-code>` +
      `<svg class="ui-svg" width="13" height="13" aria-hidden="true"><use href="vazir_logo/icons.svg#icon-copy"/></svg>` +
      `<span>Копировать</span></button></div>` +
      `<pre data-lang="${langName}"><code>${escapeHtml(String(code || "").replace(/\n$/, ""))}</code></pre>` +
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

  function formatTokens(n) {
    const num = Number(n || 0);
    if (num >= 1000) return (num / 1000).toFixed(num >= 10000 ? 0 : 1) + "k";
    return String(num);
  }

  window.VazirRender = {
    escapeHtml,
    renderMarkdown,
    renderDiffLines,
    diffStats,
    formatTokens,
  };
})();
