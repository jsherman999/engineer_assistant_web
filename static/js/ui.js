// Shared plumbing: DOM builder, API calls, streamed responses, markdown, modals, toasts.

/** h("div.card#id", {onclick, title}, child, "text", [more]) */
export function h(spec, ...rest) {
  const [tagAndId, ...classes] = spec.split(".");
  const [tag, id] = tagAndId.split("#");
  const el = document.createElement(tag || "div");
  if (id) el.id = id;
  if (classes.length) el.className = classes.join(" ");
  let children = rest;
  if (rest[0] && typeof rest[0] === "object" && !(rest[0] instanceof Node) && !Array.isArray(rest[0])) {
    for (const [k, v] of Object.entries(rest[0])) {
      if (v === false || v == null) continue;
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "html") el.innerHTML = v;
      else if (k in el && k !== "list") el[k] = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    children = rest.slice(1);
  }
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

export class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function request(method, path, data) {
  const r = await fetch(path, {
    method, headers: data === undefined ? {} : {"Content-Type": "application/json"},
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  if (r.status === 401) { location.href = "/login"; throw new ApiError(401, "Signed out."); }
  if (!r.ok) throw new ApiError(r.status, (await r.text()).replace(/^\d{3}: /, "") || r.statusText);
  return r;
}

export const api = {
  get: async (path) => (await request("GET", path)).json(),
  post: async (path, data = {}) => (await request("POST", path, data)).json(),
  del: async (path) => (await request("DELETE", path)).json(),
  /** POSTs and calls onEvent for each JSON line of the streamed reply. */
  async stream(path, data, onEvent) {
    const r = await request("POST", path, data);
    const reader = r.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      buf += decoder.decode(value, {stream: true});
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, nl); buf = buf.slice(nl + 1);
        if (line.trim()) onEvent(JSON.parse(line));
      }
    }
  },
};

export function toast(message, kind = "info") {
  const el = h(`div.toast.${kind}`, message);
  document.getElementById("toasts").append(el);
  setTimeout(() => el.remove(), kind === "error" ? 8000 : 4000);
}

/** Runs an async action, surfacing any failure as a toast. Returns undefined on failure. */
export async function attempt(fn) {
  try { return await fn(); } catch (e) { if (e.status !== 401) toast(e.message, "error"); }
}

export function modal(title, content, {wide = false, onClose, dismissable = true} = {}) {
  const root = document.getElementById("modal-root");
  const close = () => { backdrop.remove(); document.removeEventListener("keydown", onKey); onClose?.(); };
  const onKey = (e) => { if (e.key === "Escape" && dismissable && root.lastChild === backdrop) close(); };
  const body = h("div.modal-body", content);
  const backdrop = h("div.backdrop", {onmousedown: (e) => { if (e.target === backdrop && dismissable) close(); }},
    h(`div.modal${wide ? ".wide" : ""}`, {role: "dialog", "aria-modal": "true", "aria-label": title},
      h("div.modal-head", h("h2", title),
        dismissable && h("button.icon", {onclick: close, title: "Close", "aria-label": "Close"}, "✕")),
      body));
  root.append(backdrop);
  document.addEventListener("keydown", onKey);
  return {close, body, setContent: (c) => body.replaceChildren(...[c].flat())};
}

export function confirmDialog(title, message, actionLabel, {danger = true} = {}) {
  return new Promise((resolve) => {
    let answered = false;
    const done = (v) => { answered = true; m.close(); resolve(v); };
    const m = modal(title, [
      h("p", message),
      h("div.actions", h("button", {onclick: () => done(false)}, "Cancel"),
        h(`button.${danger ? "danger" : "primary"}`, {onclick: () => done(true)}, actionLabel)),
    ], {onClose: () => { if (!answered) resolve(false); }});
  });
}

export const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

function inline(text) {
  // Code spans first, kept aside so their contents aren't touched by the other rules.
  const codes = [];
  let s = esc(text).replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
       .replace(/(^|[\s(])\*([^*\s][^*\n]*?)\*(?=[\s).,;:!?]|$)/g, "$1<em>$2</em>")
       .replace(/(^|[\s(])_([^_\s][^_\n]*?)_(?=[\s).,;:!?]|$)/g, "$1<em>$2</em>")
       .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[+i]}</code>`);
}

/** A small, safe markdown renderer: everything is escaped before any tag is produced. */
export function md(text) {
  const lines = String(text ?? "").replace(/\r/g, "").split("\n");
  const out = [];
  let i = 0;
  const isBullet = (l) => /^\s*[-*•]\s+/.test(l);
  const isNumber = (l) => /^\s*\d+[.)]\s+/.test(l);
  const isRow = (l) => /^\s*\|.*\|\s*$/.test(l);
  while (i < lines.length) {
    const line = lines[i];
    if (/^\s*```/.test(line)) {
      const code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      i++;
      out.push(`<pre class="code"><code>${esc(code.join("\n"))}</code></pre>`);
    } else if (/^\$ /.test(line)) {
      // A command the Ask agent ran on this machine.
      const refused = line.includes("⚠︎ refused");
      out.push(`<div class="agent-cmd${refused ? " refused" : ""}">${esc(line)}</div>`);
      i++;
    } else if (/^#{1,6}\s/.test(line)) {
      const level = Math.min(line.match(/^#+/)[0].length + 2, 6);
      out.push(`<h${level}>${inline(line.replace(/^#+\s*/, ""))}</h${level}>`);
      i++;
    } else if (isRow(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
      const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
      const head = cells(line);
      const rows = [];
      for (i += 2; i < lines.length && isRow(lines[i]); i++) rows.push(cells(lines[i]));
      out.push(`<div class="table-wrap"><table><thead><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>` +
               rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("") + "</tbody></table></div>");
    } else if (isBullet(line) || isNumber(line)) {
      const ordered = isNumber(line);
      const test = ordered ? isNumber : isBullet;
      const items = [];
      for (; i < lines.length && test(lines[i]); i++) items.push(inline(lines[i].replace(/^\s*([-*•]|\d+[.)])\s+/, "")));
      const tag = ordered ? "ol" : "ul";
      out.push(`<${tag}>${items.map((x) => `<li>${x}</li>`).join("")}</${tag}>`);
    } else if (!line.trim()) {
      i++;
    } else {
      const para = [];
      for (; i < lines.length && lines[i].trim() && !/^\s*```/.test(lines[i]) && !/^\$ /.test(lines[i]) &&
             !/^#{1,6}\s/.test(lines[i]) && !isBullet(lines[i]) && !isNumber(lines[i]); i++) para.push(lines[i]);
      out.push(`<p>${inline(para.join("\n")).replace(/\n/g, "<br>")}</p>`);
    }
  }
  return out.join("");
}

export const mdEl = (text, cls = "") => h(`div.md${cls ? "." + cls : ""}`, {html: md(text)});

export function fmtDate(ms) {
  return new Date(ms).toLocaleString(undefined, {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
}

export const spinner = (label) => h("span.spin-wrap", h("span.spinner", {"aria-hidden": "true"}), label);

/** A chat column: scrolling messages plus an input row. */
export function chatBox({placeholder, onSend, empty}) {
  const list = h("div.chat-list");
  const input = h("textarea", {placeholder, rows: 1, "aria-label": placeholder});
  const button = h("button.primary", {type: "submit"}, "Send");
  let busy = false;
  const setBusy = (b) => { busy = b; button.disabled = b; button.textContent = b ? "…" : "Send"; };
  const submit = async (e) => {
    e?.preventDefault();
    const text = input.value.trim();
    if (!text || busy) return;
    input.value = ""; input.style.height = "";
    setBusy(true);
    try { await onSend(text); } finally { setBusy(false); input.focus(); }
  };
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) submit(e); });
  input.addEventListener("input", () => { input.style.height = ""; input.style.height = Math.min(input.scrollHeight, 140) + "px"; });
  const form = h("form.chat-input", {onsubmit: submit}, input, button);
  const showEmpty = () => { if (!list.children.length && empty) list.append(h("div.chat-empty", empty)); };
  const add = (role, text) => {
    list.querySelector(".chat-empty")?.remove();
    const bubble = h(`div.bubble.${role}`);
    let pending = false, current = text;
    const render = () => { pending = false; bubble.innerHTML = md(current) || '<span class="typing">…</span>'; list.scrollTop = list.scrollHeight; };
    render();
    list.append(bubble);
    list.scrollTop = list.scrollHeight;
    return {append(chunk) { current += chunk; if (!pending) { pending = true; requestAnimationFrame(render); } }};
  };
  showEmpty();
  return {el: h("div.chat", list, form), add, setBusy,
          clear() { list.replaceChildren(); showEmpty(); },
          load(messages) { list.replaceChildren(); messages.forEach((m) => add(m.role, m.text)); showEmpty(); }};
}

/** A tab bar for narrow screens, where two panes don't fit side by side. `root` gets
 *  data-tab=<id>; the stylesheet shows only the matching pane. A tab with `action` runs it
 *  instead of switching. On wide screens the bar is hidden and every pane shows. */
export function viewTabs(root, tabs, initial) {
  const nav = h("nav.view-tabs", {"aria-label": "Sections"});
  const select = (id) => {
    root.dataset.tab = id;
    for (const b of nav.children) b.classList.toggle("on", b.dataset.id === id);
  };
  for (const t of tabs) {
    const b = h("button", {onclick: () => (t.action ? t.action() : select(t.id))}, t.label);
    b.dataset.id = t.id;
    nav.append(b);
  }
  select(initial || tabs[0].id);
  return {el: nav, select};
}
