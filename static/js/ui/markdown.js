/**
 * 极简 Markdown 渲染器（零依赖）
 *
 * 为什么不用 marked / markdown-it：
 * 1. 它们默认允许内联 HTML，而分享链接里的 md 是「别人上传的文件」，
 *    同源执行脚本等于把整个网盘交出去；自己写就天然先转义再标记。
 * 2. 体积：整个文件不到 8KB，marked 压缩后 40KB 起，还要再配 DOMPurify。
 *
 * 支持：标题、段落、粗体/斜体/删除线、行内代码、围栏代码块、引用、
 *       有序/无序列表（含一层缩进）、表格、分隔线、链接、图片。
 * 不支持（按纯文本渲染）：内联 HTML、脚注、公式、任务列表的勾选框。
 */

import { t } from "../i18n.js";

const SAFE_URL = /^(https?:\/\/|mailto:|tel:|\/|#|\.\/|\.\.\/)/i;

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** 链接地址白名单：挡掉 javascript: / data: 这类能在同源执行脚本的协议 */
function safeUrl(raw) {
  const url = String(raw || "").trim();
  if (!url) return "";
  return SAFE_URL.test(url) ? url : "";
}

function inline(text) {
  let out = escapeHtml(text);

  // 行内代码先抽出来，避免里面的 * _ 被当成强调
  const codes = [];
  out = out.replace(/`([^`]+)`/g, (_, code) => {
    codes.push(code);
    return `\u0000${codes.length - 1}\u0000`;
  });

  // 图片 → 链接 → 强调（顺序不能反，链接文本里可能带星号）
  out = out.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;[^&]*&quot;)?\)/g, (_, alt, src) => {
    const url = safeUrl(unescapeEntities(src));
    if (!url) return alt;
    return `<img src="${escapeHtml(url)}" alt="${alt}" loading="lazy">`;
  });
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^&]*&quot;)?\)/g, (_, label, href) => {
    const url = safeUrl(unescapeEntities(href));
    if (!url) return label;
    const ext = /^https?:/i.test(url) ? ' target="_blank" rel="noopener noreferrer"' : "";
    return `<a href="${escapeHtml(url)}"${ext}>${label}</a>`;
  });

  out = out
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_]+)__/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    .replace(/(^|[^_])_([^_\n]+)_/g, "$1<em>$2</em>")
    .replace(/~~([^~]+)~~/g, "<del>$1</del>");

  out = out.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[Number(i)]}</code>`);
  return out;
}

function unescapeEntities(text) {
  return text.replace(/&amp;/g, "&").replace(/&quot;/g, '"').replace(/&#39;/g, "'");
}

/* ------------------------------------------------------------------ */
/* 轻量语法高亮（零依赖）                                               */
/* 先按「字符串 / 注释 / 关键字 / 数字 / 标签」切成 token，再逐段 escape 后 */
/* 包 <span>，绝不对转义后的文本二次替换——从根上杜绝高亮引入内联 HTML。   */
/* ------------------------------------------------------------------ */
const HL_KEYWORDS = {
  js: /\b(?:const|let|var|function|return|if|else|for|while|await|async|class|new|import|from|export|default|try|catch|throw|typeof|instanceof|this|null|undefined|true|false|break|continue|switch|case|do|in|of|yield)\b/g,
  py: /\b(?:def|class|return|if|elif|else|for|while|import|from|as|with|try|except|finally|raise|yield|lambda|pass|break|continue|global|nonlocal|assert|and|or|not|in|is|None|True|False|async|await)\b/g,
  bash: /\b(?:if|then|else|elif|fi|for|in|do|done|while|case|esac|function|return|export|source|echo|cd|set|local|sudo|apt|npm|git|curl|wget|python|pip)\b/g,
  sql: /\b(?:SELECT|FROM|WHERE|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|TABLE|DROP|ALTER|JOIN|LEFT|RIGHT|INNER|OUTER|ON|AS|AND|OR|NOT|NULL|ORDER|BY|GROUP|HAVING|LIMIT|DISTINCT|PRIMARY|KEY|FOREIGN|REFERENCES)\b/gi,
  go: /\b(?:func|package|import|return|if|else|for|range|var|const|type|struct|interface|map|chan|go|defer|switch|case|break|continue|nil|true|false)\b/g,
  rust: /\b(?:fn|let|mut|const|static|struct|enum|impl|trait|use|pub|mod|match|if|else|for|while|loop|return|break|continue|as|ref|self|Self|Some|None|Ok|Err|true|false)\b/g,
  java: /\b(?:public|private|protected|class|interface|extends|implements|static|final|void|return|if|else|for|while|new|import|package|try|catch|throw|throws|this|super|null|true|false|int|long|double|float|boolean|String)\b/g,
  c: /\b(?:int|char|float|double|void|long|short|unsigned|signed|struct|enum|typedef|return|if|else|for|while|switch|case|break|continue|const|static|include|define|sizeof|NULL|true|false)\b/g,
};
const HL_BUILTIN = {
  js: /\b(?:console|document|window|Math|JSON|Promise|Array|Object|String|Number|Boolean|Map|Set|Date|RegExp|Error)\b/g,
  py: /\b(?:print|len|range|str|int|float|list|dict|set|tuple|open|super|isinstance|enumerate|zip|map|filter|self|cls)\b/g,
};

/** 把一段纯文本按 kind 包成 span；kind=plain 时只 escape */
function tok(kind, text) {
  const safe = escapeHtml(text);
  return kind === "plain" ? safe : `<span class="tok-${kind}">${safe}</span>`;
}

/**
 * 扫描一行，按优先级识别：注释 → 字符串 → 数字 → 关键字 → 内置 → 标签/属性。
 * 用正则 lastIndex 单次推进，不回头，避免嵌套误判。
 */
function highlightLine(line, lang) {
  if (lang === "plain" || !lang) return tok("plain", line);
  const kw = HL_KEYWORDS[lang];
  const builtin = HL_BUILTIN[lang];
  const out = [];
  let i = 0;
  let last = 0; // 上一次已输出的位置：token 前的普通文本靠它补齐，不能直接用游标 i
  const matchAt = (re, at) => {
    if (!re) return null;
    re.lastIndex = at;
    const m = re.exec(line);
    return m && m.index === at ? m : null;
  };
  const emit = (kind, end) => {
    if (i > last) out.push(tok("plain", line.slice(last, i)));
    out.push(tok(kind, line.slice(i, end)));
    i = end;
    last = end;
  };

  while (i < line.length) {
    const ch = line[i];
    const two = line.slice(i, i + 2);

    // 行注释（# 在 bash/py、// 在 c 系/js、-- 在 sql）：吃掉整行剩余
    const lineComment = ((lang === "py" || lang === "bash") && ch === "#") ||
      ((lang === "js" || lang === "c") && two === "//") ||
      (lang === "sql" && two === "--");
    if (lineComment) {
      emit("comment", line.length);
      break;
    }
    // 字符串：' " ` （含内部转义跳过）
    if (ch === '"' || ch === "'" || ch === "`") {
      let j = i + 1;
      while (j < line.length) {
        if (line[j] === "\\") { j += 2; continue; }
        if (line[j] === ch) { j += 1; break; }
        j += 1;
      }
      emit("str", j);
      continue;
    }
    // HTML 标签：<tag / </tag / <!...
    if (lang === "html" && ch === "<" && /[a-zA-Z!/]/.test(line[i + 1] || "")) {
      const m = /^<\/?[a-zA-Z][\w:-]*/.exec(line.slice(i));
      if (m) {
        emit("tag", i + m[0].length);
        continue;
      }
    }
    // 数字（前面不能紧贴单词）
    if (/[0-9]/.test(ch) && !/[A-Za-z0-9_]/.test(line[i - 1] || "")) {
      const m = /^\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/.exec(line.slice(i));
      if (m) {
        emit("num", i + m[0].length);
        continue;
      }
    }
    // 关键字 / 内置：只在单词边界起始处匹配
    if (/[A-Za-z_]/.test(ch) && !/[A-Za-z0-9_]/.test(line[i - 1] || "")) {
      const km = matchAt(kw, i);
      if (km) {
        emit("kw", i + km[0].length);
        continue;
      }
      const bm = matchAt(builtin, i);
      if (bm) {
        emit("builtin", i + bm[0].length);
        continue;
      }
    }
    i += 1;
  }
  if (last < line.length) out.push(tok("plain", line.slice(last)));
  return out.join("");
}

/** CSS/JSON 没有关键字表，但它们的属性名 / 字符串同样值得着色，复用通用扫描 */
function highlightCode(body, lang) {
  return body.split("\n").map((line) => highlightLine(line, lang)).join("\n");
}

/* 代码块「复制」：document 级委托，只注册一次，聊天 / 分享 / 预览三处自动生效。
   复制的内容从同容器里的 <pre> 取 textContent（原始代码，非高亮后的 DOM）。 */
if (typeof document !== "undefined" && !document.__mdCodeCopyBound) {
  document.__mdCodeCopyBound = true;
  document.addEventListener("click", async (event) => {
    const btn = event.target.closest?.("[data-code-copy]");
    if (!btn) return;
    const box = btn.closest(".md-code");
    const code = box?.querySelector("pre code");
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code.textContent || "");
      const old = btn.textContent;
      btn.textContent = t("已复制");
      btn.classList.add("is-done");
      window.setTimeout(() => {
        btn.textContent = old;
        btn.classList.remove("is-done");
      }, 1400);
    } catch {
      /* 剪贴板不可用（非安全上下文等）：静默，用户可手动选中复制 */
    }
  });
}

// 围栏语言标记：ASCII 之外也收中文（AI 常写 ```前端 / ```样式 这类标记）
const RE_FENCE = /^\s*(```+|~~~+)\s*([^\s`]*)\s*$/;

/** 语言标记 → 展示名 + 高亮器种类。未知语言照常展示原文（不高亮）。 */
const LANG_ALIASES = {
  html: "html", htm: "html", xml: "html", 前端: "html", 网页: "html",
  css: "css", scss: "css", less: "css", 样式: "css",
  js: "js", javascript: "js", ts: "js", typescript: "js", jsx: "js", tsx: "js", 脚本: "js",
  json: "json", 配置: "json",
  py: "py", python: "py", python3: "py",
  sh: "bash", bash: "bash", shell: "bash", zsh: "bash", 命令: "bash",
  sql: "sql", go: "go", rust: "rust", java: "java", c: "c", cpp: "c", "c++": "c",
  md: "md", markdown: "md", text: "plain", txt: "plain",
};
const LANG_LABELS = {
  html: "HTML", css: "CSS", js: "JavaScript", json: "JSON", py: "Python",
  bash: "Bash", sql: "SQL", go: "Go", rust: "Rust", java: "Java", c: "C/C++",
  md: "Markdown", plain: "Text",
};
const RE_HEADING = /^\s{0,3}(#{1,6})\s+(.*)$/;
const RE_HR = /^\s{0,3}([-*_])\s*(?:\1\s*){2,}$/;
const RE_QUOTE = /^\s{0,3}>\s?(.*)$/;
const RE_UL = /^(\s*)[-*+]\s+(.*)$/;
const RE_OL = /^(\s*)(\d{1,9})[.)]\s+(.*)$/;
const RE_TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

function isTableRow(line) {
  return /\|/.test(line) && line.trim().length > 2;
}

function splitRow(line) {
  const body = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return body.split("|").map((cell) => cell.trim());
}

/** 列表：同缩进连续行归为一组，缩进更深的当作子列表 */
function buildList(lines, start) {
  const baseIndent = lines[start].match(RE_UL)?.[1].length ?? lines[start].match(RE_OL)?.[1].length ?? 0;
  const ordered = RE_OL.test(lines[start]) && !RE_UL.test(lines[start]);
  const items = [];
  let i = start;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      const next = lines[i + 1] || "";
      if (RE_UL.test(next) || RE_OL.test(next)) {
        i += 1;
        continue;
      }
      break;
    }
    const ul = line.match(RE_UL);
    const ol = line.match(RE_OL);
    const match = ul || ol;
    if (!match) {
      // 续行（懒换行）并入上一条
      if (items.length && /^\s{2,}/.test(line)) {
        items[items.length - 1].text += " " + line.trim();
        i += 1;
        continue;
      }
      break;
    }
    const indent = match[1].length;
    if (indent < baseIndent) break;
    if (indent > baseIndent) {
      const sub = buildList(lines, i);
      items[items.length - 1].children = sub.html;
      i = sub.next;
      continue;
    }
    items.push({ text: ul ? match[2] : match[3], children: "" });
    i += 1;
  }
  const tag = ordered ? "ol" : "ul";
  const html = `<${tag}>${items
    .map((it) => `<li>${inline(it.text)}${it.children}</li>`)
    .join("")}</${tag}>`;
  return { html, next: i };
}

export function renderMarkdown(source) {
  const lines = String(source || "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i += 1;
      continue;
    }

    const fence = line.match(RE_FENCE);
    if (fence) {
      const marker = fence[1][0];
      const lang = fence[2];
      const body = [];
      i += 1;
      while (i < lines.length && !new RegExp(`^\\s*${marker}{3,}\\s*$`).test(lines[i])) {
        body.push(lines[i]);
        i += 1;
      }
      i += 1; // 跳过收尾的 ```
      const kind = LANG_ALIASES[lang.toLowerCase()] || "plain";
      const label = LANG_LABELS[kind] || escapeHtml(lang) || "Text";
      const code = highlightCode(body.join("\n"), kind);
      out.push(
        `<div class="md-code"><div class="md-code__bar"><span class="md-code__lang">${escapeHtml(label)}</span>` +
        `<button type="button" class="md-code__copy" data-code-copy title="${escapeHtml(t("复制代码"))}">${escapeHtml(t("复制"))}</button></div>` +
        `<pre><code class="language-${escapeHtml(kind)}">${code}</code></pre></div>`
      );
      continue;
    }

    const heading = line.match(RE_HEADING);
    if (heading) {
      const level = heading[1].length;
      out.push(`<h${level}>${inline(heading[2].replace(/\s+#+\s*$/, ""))}</h${level}>`);
      i += 1;
      continue;
    }

    if (RE_HR.test(line)) {
      out.push("<hr>");
      i += 1;
      continue;
    }

    if (RE_QUOTE.test(line)) {
      const quote = [];
      while (i < lines.length && RE_QUOTE.test(lines[i])) {
        quote.push(lines[i].match(RE_QUOTE)[1]);
        i += 1;
      }
      out.push(`<blockquote>${renderMarkdown(quote.join("\n"))}</blockquote>`);
      continue;
    }

    // 表格：表头 + 分隔行
    if (isTableRow(line) && RE_TABLE_SEP.test(lines[i + 1] || "")) {
      const head = splitRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && isTableRow(lines[i])) {
        rows.push(splitRow(lines[i]));
        i += 1;
      }
      const th = head.map((c) => `<th>${inline(c)}</th>`).join("");
      const tb = rows
        .map((row) => `<tr>${row.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`)
        .join("");
      out.push(`<div class="md-table"><table><thead><tr>${th}</tr></thead><tbody>${tb}</tbody></table></div>`);
      continue;
    }

    if (RE_UL.test(line) || RE_OL.test(line)) {
      const list = buildList(lines, i);
      out.push(list.html);
      i = list.next;
      continue;
    }

    // 段落：连续普通行合并
    const para = [];
    while (i < lines.length) {
      const cur = lines[i];
      if (!cur.trim() || RE_FENCE.test(cur) || RE_HEADING.test(cur) || RE_HR.test(cur) ||
          RE_QUOTE.test(cur) || RE_UL.test(cur) || RE_OL.test(cur)) {
        break;
      }
      if (isTableRow(cur) && RE_TABLE_SEP.test(lines[i + 1] || "")) break;
      para.push(cur.trim());
      i += 1;
    }
    if (para.length) out.push(`<p>${para.map(inline).join("<br>")}</p>`);
  }

  return out.join("\n");
}
