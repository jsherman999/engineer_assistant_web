// A browser view of a server-side shell: xterm.js on a WebSocket, plus the pane chrome
// (status line, zoom, restart) and the destructive-command prompt.
import {h, modal, api, attempt} from "./ui.js";

const THEME = {background: "#14171c", foreground: "#d6dee8", cursor: "#5ceb73", selectionBackground: "#3b4a63"};
const encoder = new TextEncoder();
// Keys a phone keyboard doesn't have. Shown only on touch devices.
const KEYS = [["Tab", "\t", "Tab (complete)"], ["↑", "\x1b[A", "Previous command"], ["↓", "\x1b[B", "Next command"],
              ["←", "\x1b[D", "Left"], ["→", "\x1b[C", "Right"], ["Ctrl-C", "\x03", "Ctrl-C (stop)"],
              ["Ctrl-D", "\x04", "Ctrl-D (end of input)"], ["Esc", "\x1b", "Escape"]];

export class TermPane {
  /** which: "ask" | "course". handlers: onCommand({exit, command}), onStatus(info), onSeeded() */
  constructor(which, {title, green = false, restartLabel = "Restart shell", onRestart, handlers = {}} = {}) {
    this.which = which;
    this.handlers = handlers;
    this.disposed = false;
    this.fontSize = +localStorage.getItem(`ea-font-${which}`) || 13;
    this.statusEl = h("span.term-status");
    this.host = h("div.term-host");
    this.el = h("section.term-pane", {"aria-label": title},
      h("div.term-bar",
        h("strong", title), this.statusEl, h("span.spacer"),
        h("button.icon", {title: "Smaller text", "aria-label": "Smaller text", onclick: () => this.zoom(-1)}, "A−"),
        h("button.icon", {title: "Larger text", "aria-label": "Larger text", onclick: () => this.zoom(1)}, "A+"),
        h("button", {onclick: () => (onRestart ? onRestart() : this.restart(false))}, restartLabel)),
      this.host,
      h("div.term-keys", {"aria-label": "Extra keys"}, KEYS.map(([label, seq, name]) => h("button", {
        "aria-label": name, title: name,
        onpointerdown: (e) => e.preventDefault(),   // keep the on-screen keyboard open
        onclick: () => { this.send(encoder.encode(seq)); this.term.focus(); },
      }, label))));
    this.term = new window.Terminal({
      fontFamily: 'ui-monospace, "DejaVu Sans Mono", Menlo, Consolas, monospace', fontSize: this.fontSize,
      cursorBlink: true, scrollback: 5000, theme: green ? {...THEME, foreground: "#5ceb73"} : THEME,
    });
    this.fit = new window.FitAddon.FitAddon();
    this.term.loadAddon(this.fit);
    this.term.onData((data) => this.send(encoder.encode(data)));
    this.observer = new ResizeObserver(() => this.refit());
  }

  /** Call once the pane is in the document. */
  mount() {
    this.term.open(this.host);
    this.observer.observe(this.host);
    this.refit();
    this.connect();
  }

  refit() {
    if (!this.host.clientWidth || !this.host.clientHeight) return;
    try { this.fit.fit(); } catch { return; }
    this.sendJSON({type: "resize", rows: this.term.rows, cols: this.term.cols});
  }

  zoom(delta) {
    this.fontSize = Math.min(Math.max(this.fontSize + delta, 9), 26);
    localStorage.setItem(`ea-font-${this.which}`, this.fontSize);
    this.term.options.fontSize = this.fontSize;
    this.refit();
  }

  connect() {
    if (this.disposed) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = this.ws = new WebSocket(`${proto}//${location.host}/ws/term/${this.which}`);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => { this.term.reset(); this.refit(); };  // the server replays its scrollback
    ws.onmessage = (e) => {
      if (typeof e.data !== "string") return this.term.write(new Uint8Array(e.data));
      const msg = JSON.parse(e.data);
      if (msg.type === "status") {
        this.statusEl.textContent = msg.status || "";
        this.el.classList.toggle("stopped", !msg.running);
        this.handlers.onStatus?.(msg);
      } else if (msg.type === "cmd") this.handlers.onCommand?.(msg);
      else if (msg.type === "seeded") this.handlers.onSeeded?.();
      else if (msg.type === "reset") this.term.reset();
      else if (msg.type === "danger") this.showDanger(msg);
      else if (msg.type === "danger_done") this.dangerModal?.close();
    };
    ws.onclose = () => { if (!this.disposed) setTimeout(() => this.connect(), 1500); };
  }

  send(bytes) { if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(bytes); }
  sendJSON(obj) { if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(obj)); }

  /** The student pressed Return on a command that can't be undone; the Return is being held. */
  showDanger(danger) {
    this.dangerModal?.close();
    let decided = false;
    const decide = (run) => { decided = true; this.sendJSON({type: "danger", run}); this.dangerModal?.close(); this.term.focus(); };
    this.dangerModal = modal("Hold on — read this first", [
      h("p.danger-headline", danger.headline),
      h("pre.code", danger.command),
      h("p", danger.explanation.replace(/`/g, "")),
      h("div.actions",
        h("button.primary", {onclick: () => decide(false)}, "Cancel the command"),
        h("button.danger", {onclick: () => decide(true)}, "Run it anyway")),
    ], {onClose: () => { this.dangerModal = null; if (!decided) this.sendJSON({type: "danger", run: false}); }});
  }

  async restart(wipe, idx) {
    await attempt(() => api.post(`/api/term/${this.which}/restart`, {wipe, idx}));
    this.term.focus();
  }

  focus() { this.term.focus(); }

  dispose() {
    this.disposed = true;
    this.observer.disconnect();
    this.dangerModal?.close();
    this.ws?.close();
    this.term.dispose();
  }
}
