// The small part of Markdown the advisor writes (headings, bold, code, lists, tables), built as DOM nodes.
import { h } from "./ui.js";

const INLINE = /(\*\*[^*]+\*\*|`[^`]+`|\[[SFMP]\d+\])/;

function inline(text, onCite) {
  return text.split(INLINE).filter(Boolean).map((part) => {
    if (/^\*\*[^*]+\*\*$/.test(part)) return h("strong", {}, inline(part.slice(2, -2), onCite));
    if (/^`[^`]+`$/.test(part)) return h("code", {}, part.slice(1, -1));
    const cite = part.match(/^\[([SFMP]\d+)\]$/);
    if (cite) return h("button", { type: "button", class: "cite", "aria-label": `Ver fuente ${cite[1]}`,
                                   onclick: () => onCite(cite[1]) }, cite[1]);
    return document.createTextNode(part);
  });
}

const ITEM = /^(\s*)([-*•]|\d+[.)])(?:\s+(.*))?$/;
const isRow = (l) => /^\s*\|.*\|\s*$/.test(l ?? "");
const cells = (l) => l.trim().slice(1, -1).split("|").map((c) => c.trim());

function list(lines, onCite) {
  const root = { indent: -1, el: null, last: null };
  const stack = [root];
  let top = null;
  for (const line of lines) {
    const [, space, mark, text] = line.match(ITEM);
    if (!text) continue;
    while (stack.length > 1 && stack.at(-1).indent > space.length) stack.pop();
    if (stack.at(-1).indent < space.length) {
      const el = h(/\d/.test(mark) ? "ol" : "ul");
      if (stack.at(-1).last) stack.at(-1).last.append(el);
      else top = el;
      stack.push({ indent: space.length, el, last: null });
    }
    const li = h("li", {}, inline(text, onCite));
    stack.at(-1).el.append(li);
    stack.at(-1).last = li;
  }
  return top;
}

export function markdown(text, onCite) {
  const out = h("div", { class: "md" });
  const lines = text.split("\n");
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    const heading = line.match(/^#{1,6}\s+(.*)$/);
    if (!line.trim() || /^\s*-{3,}\s*$/.test(line)) { i++; continue; }
    if (heading) {
      out.append(h("h3", {}, inline(heading[1], onCite)));
      i++;
    } else if (isRow(line) && /^[\s|:-]+$/.test(lines[i + 1] ?? "")) {
      const head = cells(line);
      const rows = [];
      for (i += 2; isRow(lines[i]); i++) rows.push(cells(lines[i]));
      out.append(h("div", { class: "scroll" }, h("table", {},
        h("thead", {}, h("tr", {}, head.map((c) => h("th", { scope: "col" }, inline(c, onCite))))),
        h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, inline(c, onCite)))))))));
    } else if (ITEM.test(line)) {
      const block = [];
      while (i < lines.length && ITEM.test(lines[i])) block.push(lines[i++]);
      out.append(list(block, onCite) ?? "");
    } else {
      const block = [];
      while (i < lines.length && lines[i].trim() && !ITEM.test(lines[i]) && !/^#{1,6}\s/.test(lines[i])
             && !(isRow(lines[i]) && block.length)) block.push(lines[i++]);
      const joined = block.join(" ");
      out.append(h("p", { class: joined.startsWith("Aviso: ") && "disclaimer" }, inline(joined, onCite)));
    }
  }
  return out;
}
