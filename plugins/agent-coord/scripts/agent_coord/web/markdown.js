/* Dependency-free Markdown for message bodies. Raw HTML is always text.
 * This intentionally supports a small, safe subset rather than embedded HTML,
 * images, or arbitrary URL schemes. Incomplete streamed blocks remain readable.
 */
(function (root) {
  "use strict";
  const escape = value => String(value).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const link = (url, label) => '<a href="' + escape(url.replace(/^agentcoord:/i, "agentcoord:")) + '" target="_blank" rel="noopener noreferrer">' + label + "</a>";
  function safeURL(value) {
    if (!value || /[\s\u0000-\u001f\u007f\\]/.test(value)) return false;
    if (/^agentcoord:/i.test(value)) {
      const navigation = typeof module !== "undefined" && module.exports ? require("./navigation.js") : root.agentCoordNavigation;
      return navigation?.safe(value) || false;
    }
    return /^(https?:\/\/|mailto:)/i.test(value) || (!/^[a-z][a-z\d+.-]*:/i.test(value) && !value.startsWith("//"));
  }
  function inline(text, depth = 0, allowLinks = true, plain = false) {
    if (depth > 16) return plain ? text : escape(text);
    let out = "", i = 0;
    while (i < text.length) {
      const rest = text.slice(i);
      let match;
      if ((match = /^\\([\\`*_{}\[\]()#+.!>~|\-])/.exec(rest))) {
        out += plain ? match[1] : escape(match[1]); i += match[0].length; continue;
      }
      if ((match = /^(`+)([\s\S]*?[^`])\1(?!`)/.exec(rest))) {
        const code = match[2].replace(/\n/g, " ");
        out += plain ? code : "<code>" + escape(code) + "</code>"; i += match[0].length; continue;
      }
      if (allowLinks && (match = /^\[([^\]\n]+)\]\((<[^>\n]+>|[^\s()]*(?:\([^\s()]*\)[^\s()]*)*)(?:\s+"[^"\n]*")?\)/.exec(rest))) {
        const url = match[2].replace(/^<|>$/g, "");
        // Labels cannot contain links of their own.
        const label = inline(match[1], depth + 1, false, plain);
        out += !plain && safeURL(url) ? link(url, label) : label;
        i += match[0].length; continue;
      }
      if (allowLinks && (match = /^<(https?:\/\/[^<>\s]+|mailto:[^<>\s]+|agentcoord:\/\/[^<>\s]+)>/i.exec(rest)) && safeURL(match[1])) {
        out += plain ? match[1] : link(match[1], escape(match[1]));
        i += match[0].length; continue;
      }
      if (!plain && allowLinks && (i === 0 || /[\s([{"'“‘]/.test(text[i - 1])) &&
          (match = /^agentcoord:\/\/[^\s<>"'`]+/i.exec(rest))) {
        // Sentence punctuation and closing prose delimiters are not URL data.
        // Encoded punctuation in message destinations remains untouched.
        const url = match[0].replace(/[.,;:!?)\]}]+$/, "");
        if (safeURL(url)) {
          out += link(url, escape(url));
          i += url.length; continue;
        }
      }
      let formatted = false;
      for (const [mark, tag] of [["***", "strong"], ["**", "strong"], ["__", "strong"], ["~~", "del"], ["*", "em"], ["_", "em"]]) {
        if (!rest.startsWith(mark) || /\s/.test(rest[mark.length] || " ")) continue;
        if (mark.includes("_") && /[\w]/.test(text[i - 1] || "")) continue;
        const end = text.indexOf(mark, i + mark.length);
        if (end <= i + mark.length || /\s/.test(text[end - 1])) continue;
        // A plain preview cannot show deletion. Keep its markers, and avoid
        // interpreting wildcards and identifiers as emphasis.
        const content = text.slice(i + mark.length, end);
        if (plain && (tag === "del" || /[\w*./-]/.test(text[i - 1] || "") ||
            /[\w*/-]/.test(text[end + mark.length] || "") || content.startsWith("/") ||
            (mark === "__" && /^\w+$/.test(content)))) continue;
        const body = inline(content, depth + 1, allowLinks, plain);
        out += plain ? body : "<" + tag + ">" + (mark === "***" ? "<em>" + body + "</em>" : body) + "</" + tag + ">";
        i = end + mark.length; formatted = true; break;
      }
      if (formatted) continue;
      if (plain) out += text[i];
      else if (text[i] === "\n") out += "<br>\n";
      else out += escape(text[i]);
      i++;
    }
    return out;
  }
  const listItem = line => /^(\s*)([-+*]|\d+[.)])\s+(.*)$/.exec(line);
  const fence = line => /^\s{0,3}(`{3,}|~{3,})(.*)$/.exec(line);
  const rule = line => /^\s{0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$/.test(line);
  function cells(line) {
    return line.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "").split(/(?<!\\)\|/).map(cell => cell.trim());
  }
  function tableRule(line) {
    const columns = cells(line);
    return line.includes("|") && columns.every(cell => /^:?-{3,}:?$/.test(cell)) ? columns : null;
  }
  function blocks(lines, depth = 0) {
    if (depth > 16) return "<p>" + inline(lines.join("\n")) + "</p>";
    let out = "", i = 0;
    const startsBlock = line => fence(line) || /^\s{0,3}#{1,6}\s/.test(line) || /^\s{0,3}>/.test(line) || listItem(line) || rule(line);
    while (i < lines.length) {
      const line = lines[i];
      let match;
      if (!line.trim()) { i++; continue; }
      if ((match = fence(line))) {
        const marker = match[1], code = [];
        i++;
        while (i < lines.length && !new RegExp("^\\s{0,3}" + marker[0] + "{" + marker.length + ",}\\s*$").test(lines[i])) code.push(lines[i++]);
        const closed = i < lines.length;
        if (closed) i++;
        const source = escape(code.join("\n"));
        // Only explicit, complete OpenUI fences opt in. The escaped source stays
        // readable if the renderer fails, and ordinary code never executes.
        out += closed && /^(openui|openui-lang)$/i.test(match[2].trim())
          ? '<section class="openui-block"><div class="openui-preview"></div><details class="openui-source"><summary>OpenUI source</summary><pre><code>' + source + '</code></pre></details></section>'
          : "<pre><code>" + source + "</code></pre>";
        continue;
      }
      if ((match = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line))) {
        const tag = "h" + match[1].length;
        out += "<" + tag + ">" + inline(match[2]) + "</" + tag + ">"; i++; continue;
      }
      if (rule(line)) { out += "<hr>"; i++; continue; }
      if (/^\s{0,3}>/.test(line)) {
        const quote = [];
        while (i < lines.length && /^\s{0,3}>/.test(lines[i])) quote.push(lines[i++].replace(/^\s{0,3}> ?/, ""));
        out += "<blockquote>" + blocks(quote, depth + 1) + "</blockquote>"; continue;
      }
      if ((match = listItem(line))) {
        const indent = match[1].length, ordered = /^\d/.test(match[2]), tag = ordered ? "ol" : "ul";
        out += "<" + tag + (ordered ? ' start="' + Number.parseInt(match[2], 10) + '"' : "") + ">";
        while (i < lines.length) {
          const item = listItem(lines[i]);
          if (!item || item[1].length !== indent || /^\d/.test(item[2]) !== ordered) break;
          const body = [item[3]], contentIndent = item[0].length - item[3].length;
          i++;
          while (i < lines.length) {
            if (!lines[i].trim()) {
              if (i + 1 < lines.length && /^\s+\S/.test(lines[i + 1]) && lines[i + 1].search(/\S/) > indent) { body.push(""); i++; continue; }
              break;
            }
            if (lines[i].search(/\S/) <= indent) break;
            body.push(lines[i].slice(Math.min(contentIndent, lines[i].search(/\S/))));
            i++;
          }
          const task = /^\[([ xX])\]\s+/.exec(body[0]);
          if (task) body[0] = body[0].slice(task[0].length);
          out += "<li>" + (task ? '<input type="checkbox" disabled aria-label="Task"' + (task[1] !== " " ? " checked" : "") + "> " : "") + blocks(body, depth + 1) + "</li>";
          while (i < lines.length && !lines[i].trim()) i++;
        }
        out += "</" + tag + ">"; continue;
      }
      const columns = i + 1 < lines.length && tableRule(lines[i + 1]);
      if (line.includes("|") && columns && cells(line).length === columns.length) {
        const row = (values, tag) => "<tr>" + columns.map((column, n) => {
          const align = column.startsWith(":") ? (column.endsWith(":") ? "center" : "left") : column.endsWith(":") ? "right" : "left";
          return "<" + tag + ' style="text-align:' + align + '">' + inline(values[n] || "") + "</" + tag + ">";
        }).join("") + "</tr>";
        out += '<div class="markdown-table"><table><thead>' + row(cells(line), "th") + "</thead><tbody>";
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) out += row(cells(lines[i++]), "td");
        out += "</tbody></table></div>"; continue;
      }
      const paragraph = [line]; i++;
      while (i < lines.length && lines[i].trim() && !startsBlock(lines[i])) {
        if (i + 1 < lines.length && lines[i].includes("|") && tableRule(lines[i + 1])) break;
        paragraph.push(lines[i++]);
      }
      out += "<p>" + inline(paragraph.join("\n")) + "</p>";
    }
    return out;
  }
  const api = {
    render: text => blocks(String(text ?? "").replace(/\r\n?/g, "\n").split("\n")),
    // Unescaped output for textContent only.
    inlineText: text => inline(text, 0, true, true),
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.messageMarkdown = api;
})(globalThis);
