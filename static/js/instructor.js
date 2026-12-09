// The PIN-gated instructor dashboard: recorded sessions with a timeline and terminal replay,
// and a per-course gradebook.
import {h, api, attempt, toast, modal, fmtDate, confirmDialog, spinner} from "./ui.js";
import {refresh} from "./state.js";
import {resultsBody} from "./panels.js";

export async function showInstructor() {
  const status = await attempt(() => api.get("/api/instructor/status"));
  if (!status) return;
  if (status.unlocked) return dashboard();
  const m = modal("Instructor dashboard", []);
  const pinInput = (label) => h("input", {type: "password", inputMode: "numeric", maxLength: 6, placeholder: label, "aria-label": label, autocomplete: "off"});
  const error = h("p.error", {role: "alert"});
  const submit = async (path, data, after) => {
    error.textContent = "";
    try { after(await api.post(path, data)); } catch (e) { error.textContent = e.message; }
  };

  const unlock = () => {
    const pin = pinInput("PIN");
    m.setContent([
      h("p.muted", "Enter the instructor PIN to see recorded sessions and the gradebook."),
      h("form.subject-form", {onsubmit: (e) => { e.preventDefault(); submit("/api/instructor/unlock", {pin: pin.value}, () => { m.close(); dashboard(); }); }},
        pin, h("button.primary", {type: "submit"}, "Unlock")),
      error, h("button.link", {onclick: forgot}, "Forgot PIN?")]);
    pin.focus();
  };
  const forgot = () => {
    const recovery = h("input", {type: "text", placeholder: "Recovery code (XXXX-XXXX-XXXX)", "aria-label": "Recovery code", autocomplete: "off"});
    const pin = pinInput("New PIN");
    m.setContent([
      h("p.muted", "Enter your recovery code and a new PIN."),
      h("form.stack", {onsubmit: (e) => { e.preventDefault(); submit("/api/instructor/reset", {recovery: recovery.value, pin: pin.value}, () => { m.close(); dashboard(); }); }},
        recovery, pin, h("div.actions", h("button", {type: "button", onclick: unlock}, "Cancel"), h("button.primary", {type: "submit"}, "Reset PIN"))),
      error]);
  };
  const setup = () => {
    const pin = pinInput("New PIN");
    m.setContent([
      h("p.muted", "Set a 4–6 digit PIN. The student won't see the dashboard unless this PIN is entered."),
      h("form.subject-form", {onsubmit: (e) => { e.preventDefault(); submit("/api/instructor/setup", {pin: pin.value}, (r) => {
        m.setContent([
          h("p", "Write this down now. It's the only way to reset the PIN if you forget it — it is not shown again."),
          h("pre.code.recovery", r.recovery_code),
          h("div.actions", h("button.primary", {onclick: () => { m.close(); dashboard(); }}, "I've saved it — open dashboard"))]);
      }); }}, pin, h("button.primary", {type: "submit"}, "Create PIN")),
      error]);
    pin.focus();
  };
  status.configured ? unlock() : setup();
}

const QUIET = new Set(["shell_stdin", "shell_stdout", "shell_stderr"]);

function duration(s) {
  if (!s.ended_at) return "in progress";
  const min = Math.round((s.ended_at - s.started_at) / 60000);
  return min < 1 ? "<1m" : `${min}m`;
}

/** Plays a session's recorded shell output back into a terminal, with long pauses shortened. */
function replay(session) {
  const chunks = session.events.filter((e) => e.type === "shell_stdout");
  if (!chunks.length) return toast("This session has no recorded shell output.");
  const shells = [...new Set(chunks.map((e) => e.course_id))];
  const host = h("div.term-host.replay");
  const term = new window.Terminal({fontSize: 12, scrollback: 5000, disableStdin: true, theme: {background: "#14171c", foreground: "#d6dee8"}});
  const fit = new window.FitAddon.FitAddon();
  term.loadAddon(fit);
  let timer = null, speed = 4;
  const status = h("span.muted");
  const play = (shell) => {
    clearTimeout(timer);
    term.reset();
    const mine = chunks.filter((e) => e.course_id === shell);
    let i = 0;
    const step = () => {
      if (i >= mine.length) return void (status.textContent = "End of recording.");
      term.write(mine[i].payload.text.replace(/\r?\n/g, "\r\n"));
      status.textContent = `${i + 1}/${mine.length} · ${new Date(mine[i].ts).toLocaleTimeString()}`;
      const gap = i + 1 < mine.length ? mine[i + 1].ts - mine[i].ts : 0;
      i++;
      timer = setTimeout(step, Math.min(gap, 1500) / speed);
    };
    step();
  };
  const picker = h("select", {"aria-label": "Which shell", onchange: (e) => play(e.target.value)},
    shells.map((s) => h("option", {value: s}, s === "ask" ? "Ask-mode shell" : `Course shell ${s.slice(0, 8)}`)));
  const speedSel = h("select", {"aria-label": "Playback speed", onchange: (e) => { speed = +e.target.value; }},
    [1, 4, 16].map((x) => h("option", {value: x, selected: x === 4}, `${x}× speed`)));
  modal("Terminal replay", [h("div.actions.left", picker, speedSel, h("button", {onclick: () => play(picker.value)}, "Restart"), status), host],
    {wide: true, onClose: () => { clearTimeout(timer); term.dispose(); }});
  term.open(host);
  fit.fit();
  play(shells[0]);
}

function bars(title, values, labels, cls) {
  const max = Math.max(1, ...values);
  return h("div.chart", h("h4", title), h("div.chart-bars", {role: "img", "aria-label": `${title}: ${values.map((v, i) => `${labels[i]} ${v}`).join(", ")}`},
    values.map((v, i) => h("div.chart-col", h("div.chart-val", String(v)),
      h(`div.chart-bar.${cls}`, {style: `height:${Math.round(72 * v / max)}px`}), h("div.chart-label", labels[i])))));
}

async function dashboard() {
  const body = h("div.dash");
  const m = modal("Instructor dashboard", body, {wide: true});
  m.body.parentElement.classList.add("full");
  let tab = "sessions";

  const sessionsTab = async () => {
    const detail = h("div.dash-detail", h("p.muted", "Select a session."));
    const list = h("div.dash-list", spinner("Loading sessions…"));
    body.replaceChildren(tabs(), h("div.dash-cols", list, detail));
    const data = await attempt(() => api.get("/api/instructor/sessions"));
    if (!data) return;
    const select = async (s, row) => {
      list.querySelectorAll(".on").forEach((x) => x.classList.remove("on"));
      row.classList.add("on");
      detail.replaceChildren(spinner("Loading…"));
      const full = await attempt(() => api.get(`/api/instructor/sessions/${s.id}`));
      if (!full) return;
      let showShell = false;
      const timeline = h("div.timeline");
      const draw = () => timeline.replaceChildren(...full.events.filter((e) => showShell || !QUIET.has(e.type)).map((e) =>
        h(`div.tl-row.${e.type}`, h("span.tl-time", new Date(e.ts).toLocaleTimeString()), h("span.tl-type", e.type.replace(/_/g, " ")),
          h("pre", e.desc))));
      draw();
      detail.replaceChildren(
        h("p", h("strong", fmtDate(full.started_at)), ` · ${duration(full)} · ${full.chat_count} chats · ${full.passed} passed / ${full.failed} failed · ${full.hints} hints · ${full.courses} courses`),
        h("div.actions.left",
          h("button", {onclick: () => replay(full)}, "Replay terminal"),
          h("a.button", {href: `/api/instructor/sessions/${s.id}/export`}, "Export HTML"),
          h("label.check", h("input", {type: "checkbox", onchange: (e) => { showShell = e.target.checked; draw(); }}), " Show raw shell input/output")),
        timeline);
    };
    list.replaceChildren(...(data.sessions.length ? data.sessions.map((s) => {
      const row = h("button.dash-row", {onclick: () => select(s, row)},
        h("strong", fmtDate(s.started_at)), s.id === data.current && h("span.pill.info", "now"),
        h("span.muted.small", `${duration(s)} · ${s.chat_count} chats · ✓${s.passed} ✗${s.failed}`));
      return row;
    }) : [h("p.muted", "No recorded sessions yet.")]));
  };

  const gradebookTab = async () => {
    body.replaceChildren(tabs(), spinner("Loading gradebook…"));
    const data = await attempt(() => api.get("/api/instructor/gradebook"));
    if (!data) return;
    body.replaceChildren(tabs(), data.results.length ? h("div.gradebook", data.results.map((r) => {
      const labels = Array.from({length: r.lesson_count}, (_, i) => `L${i + 1}`);
      const per = (fn) => labels.map((_, i) => r.attempts.filter((a) => a.lesson_idx === i && fn(a)).length);
      return h("section.grade-course",
        h("h3", r.title, !r.course_exists && h("span.muted", " (course deleted)")),
        h("div.charts", bars("Checks per lesson", per(() => true), labels, "checks"), bars("Hints used", per((a) => a.hint_used), labels, "hints")),
        resultsBody(r),
        h("details", h("summary", `All ${r.attempts.length} recorded checks`), h("div.table-wrap", h("table",
          h("thead", h("tr", ["When", "Attempt", "Lesson", "Result", "Command", "Detail"].map((x) => h("th", x)))),
          h("tbody", [...r.attempts].sort((a, b) => b.timestamp - a.timestamp).map((a) => h("tr",
            h("td", fmtDate(a.timestamp)), h("td", String(a.attempt)),
            h("td", a.lesson_idx === r.lesson_count ? "Final" : `${a.lesson_idx + 1}: ${a.lesson_title}`),
            h("td", a.passed ? "passed" : "not yet", a.hint_used ? " (hint)" : ""), h("td", h("code", a.command)), h("td", a.detail))))))),
        h("div.actions.left",
          h("button.danger-text", {onclick: async () => {
            if (!await confirmDialog("Delete History", `All saved lesson results for “${r.title}” will be permanently removed. The course itself is kept.`, "Delete History")) return;
            if (await attempt(() => api.del(`/api/instructor/courses/${r.course_id}/history`))) { refresh(); gradebookTab(); }
          }}, "Delete History"),
          h("button.danger-text", {onclick: async () => {
            if (!await confirmDialog("Delete Course", `“${r.title}” and its saved progress, results and workspace files will be permanently removed.`, "Delete Course")) return;
            if (await attempt(() => api.del(`/api/instructor/courses/${r.course_id}`))) { refresh(); gradebookTab(); }
          }}, "Delete Course")));
    })) : h("p.muted", "No saved lesson results yet."));
  };

  function tabs() {
    const go = (t) => { tab = t; (t === "sessions" ? sessionsTab : gradebookTab)(); };
    return h("div.dash-tabs",
      h("div.segmented", h(`button${tab === "sessions" ? ".on" : ""}`, {onclick: () => go("sessions")}, "Sessions"),
        h(`button${tab === "gradebook" ? ".on" : ""}`, {onclick: () => go("gradebook")}, "Gradebook")),
      h("span.spacer"),
      h("button", {onclick: async () => { await api.post("/api/instructor/lock"); m.close(); toast("Dashboard locked."); }}, "Lock"));
  }
  sessionsTab();
}
