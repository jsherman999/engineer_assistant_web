// Toolbar dialogs: course library, saved results, review, progress, log triage, settings.
import {h, api, attempt, toast, modal, spinner, fmtDate, confirmDialog} from "./ui.js";
import {app, refresh, openCourse} from "./state.js";
import {courseList} from "./course.js";

export async function showCourses() {
  await refresh();
  const m = modal("Your Courses", [], {wide: true});
  const render = () => m.setContent(courseList(app.state.courses, {onChange: render, onOpen: m.close}));
  render();
}

/** Latest check of each lesson in the current attempt, plus the full history. */
export function resultsBody(r, {onCleared} = {}) {
  if (!r) return h("p.muted", "No saved lesson results yet. Finish a lesson challenge and it'll show up here.");
  const current = r.attempts.filter((a) => a.attempt === r.current_attempt);
  const rows = [];
  for (let i = 0; i <= r.lesson_count; i++) {
    const mine = current.filter((a) => a.lesson_idx === i).sort((a, b) => b.timestamp - a.timestamp);
    if (!mine.length) continue;
    const latest = mine[0];
    const title = i === r.lesson_count ? "Final Challenge" : `Lesson ${i + 1}: ${latest.lesson_title}`;
    rows.push(h("div.result-row",
      h(`span.pill.${latest.passed ? "pass" : "fail"}`, latest.passed ? "passed" : "not yet"),
      h("div.result-main", h("strong", title),
        h("p.muted.small", `${mine.length} check${mine.length === 1 ? "" : "s"} · ${fmtDate(latest.timestamp)}${mine.some((a) => a.hint_used) ? " · hint used" : ""}`),
        h("p.small", latest.detail),
        latest.command && h("code.small", `$ ${latest.command}`)),
      onCleared && h("button.link", {title: "Clear this lesson's results", onclick: async () => {
        const res = await attempt(() => api.post(`/api/courses/${r.course_id}/clear-lesson`, {idx: i}));
        if (res) onCleared(res.results);
      }}, "Clear")));
  }
  return [
    h("p.muted", `Attempt ${r.current_attempt} · ${r.passed_count}/${r.lesson_count} lessons passed · ${r.attempts.length} total checks${r.final_passed ? " · capstone passed" : ""}`),
    rows.length ? rows : h("p.muted", "No checks recorded in this attempt yet."),
  ];
}

export async function showResults(courseId) {
  const data = await attempt(() => api.get(`/api/courses/${courseId}`));
  if (!data) return;
  const m = modal(`Results — ${data.title}`, []);
  const render = (r) => m.setContent(resultsBody(r, {onCleared: (next) => { render(next); refresh(); }}));
  render(data.results);
}

export async function showReview() {
  const data = await attempt(() => api.get("/api/review"));
  if (!data) return;
  const m = modal("Review", [
    h("p.muted", "Coming back to something a few days later is what moves it into long-term memory. These are due."),
    data.items.length ? data.items.map((it) => h("div.result-row",
      h(`span.pill.${it.reason === "struggled" ? "fail" : it.reason === "needed_hint" ? "warn" : "info"}`, it.reason_label),
      h("div.result-main", h("strong", it.lesson_title),
        h("p.muted.small", `${it.course_title} · lesson ${it.lesson_idx + 1} · ${it.days_since} day${it.days_since === 1 ? "" : "s"} ago`)),
      h("button.primary", {onclick: () => { m.close(); openCourse(it.course_id, it.lesson_idx); }}, "Review")))
      : h("p", "Nothing is due right now. Lessons you finish come back here on a schedule: tomorrow if you didn't pass, in two days if you needed a hint, then at 3, 7, 21 and 60 days."),
  ]);
}

export async function showProgress() {
  const [data] = await Promise.all([attempt(() => api.get("/api/progress")), refresh()]);
  if (!data) return;
  modal("Your Progress", data.results.length ? data.results.map((r) => {
    const pct = r.lesson_count ? Math.round(100 * r.passed_count / r.lesson_count) : 0;
    return h("details.progress-course",
      h("summary", h("strong", r.title),
        h("span.muted", ` ${r.passed_count}/${r.lesson_count} · attempt ${r.current_attempt}`),
        h("div.bar", {role: "img", "aria-label": `${pct}% of lessons passed`}, h("div.fill", {style: `width:${pct}%`}))),
      resultsBody(r));
  }) : h("p.muted", "Nothing recorded yet. Finish a lesson challenge and it'll show up here."), {wide: true});
}

// ---------------------------------------------------------------- log triage

export async function showTriage() {
  const paths = (await attempt(() => api.get("/api/triage/paths")))?.paths || [];
  const input = h("input", {type: "text", placeholder: "or a path…", "aria-label": "Log file path"});
  const out = h("div.triage-out", h("p.muted", "Pick a log to triage."));
  const run = async (path) => {
    if (!path) return;
    input.value = path;
    out.replaceChildren(spinner(`Scanning ${path}…`));
    const r = await attempt(() => api.post("/api/triage", {path}));
    if (!r) return out.replaceChildren(h("p.muted", "Pick a log to triage."));
    const head = [
      h("p", h("strong", `${r.total_lines.toLocaleString()} lines`), " → ", h("strong", `${r.matched_lines.toLocaleString()} matched a problem pattern`),
        " → ", h("strong", `${r.problems.length.toLocaleString()} distinct problems`), r.truncated ? ` (showing the ${r.problems.length} most recent kinds)` : ""),
      r.read_truncated && h("p.note", "This file is large, so only its last 8 MB was read. Line numbers count from the start of that part."),
      r.ranked ? h("p.muted", `Ranked by the model, most important first.${r.seriousness == null ? "" : ` Chance something here is genuinely serious: ${Math.round(r.seriousness * 100)}%.`}`)
               : h("p.muted", `Most recent first${app.state.typesafe_set ? "" : " — add a TypeSafe key in Settings to have these ranked"}.`),
    ];
    if (!r.problems.length) {
      return out.replaceChildren(...head.slice(0, 1), h("p", "Nothing in this log matches a problem pattern. That is a real answer, not a failure — most log lines are the machine saying it is fine."));
    }
    out.replaceChildren(...head, h("div.problems", r.problems.map((p) => h("div.problem",
      h("div.problem-meta", h(`span.pill.cat-${p.category}`, p.category), h("span.count", `×${p.occurrences.toLocaleString()}`),
        h("span.muted.small", `last at line ${p.last_line.toLocaleString()}`),
        r.ranked && h("span.muted.small", `weight ${(p.weight * 100).toFixed(1)}%`)),
      h("pre.output", p.example)))));
  };
  modal("Log Triage", [
    h("p.muted", "A real log has tens of thousands of lines and maybe three that matter. This finds them the way an administrator would: match the problem words, collapse the repeats, then judge what's left."),
    h("div.chips", paths.map((p) => h("button.chip", {onclick: () => run(p)}, p))),
    h("form.subject-form", {onsubmit: (e) => { e.preventDefault(); run(input.value.trim()); }}, input, h("button.primary", {type: "submit"}, "Triage")),
    out,
  ], {wide: true});
}

// ---------------------------------------------------------------- settings

export async function showSettings() {
  await refresh();
  const s = app.state;
  const keyRow = (label, field, isSet, help) => {
    const input = h("input", {type: "password", placeholder: isSet ? "•••••••• (stored — type to replace)" : "Paste key", autocomplete: "off", "aria-label": label});
    const status = h(`span.pill.${isSet ? "pass" : "warn"}`, isSet ? "Key is set" : "No key set");
    const save = async (value) => {
      if (!await attempt(() => api.post("/api/settings", {[field]: value}))) return;
      toast(value ? "Saved." : "Removed.");
      m.close(); showSettings();
    };
    return h("div.setting", h("h3", label, " ", status), h("p.muted.small", help),
      h("form.subject-form", {onsubmit: (e) => { e.preventDefault(); if (input.value.trim()) save(input.value.trim()); }},
        input, h("button.primary", {type: "submit"}, "Save"),
        isSet && h("button", {type: "button", onclick: () => save("")}, "Remove")));
  };
  const code = h("input", {type: "password", placeholder: "New access code (8+ characters)", autocomplete: "new-password", "aria-label": "New access code"});
  const m = modal("Settings", [
    keyRow("Anthropic API Key", "anthropic_api_key", s.api_key_set,
      `Needed for chat, courses, hints and grading. Stored on this computer in a file only its owner can read. Get a key at console.anthropic.com. Model: ${s.model}.`),
    keyRow("TypeSafe API Key (optional)", "typesafe_api_key", s.typesafe_set,
      "Screens generated courses for challenges the sandbox can't support, and ranks log-triage results. Without a key, both work exactly as before, just unscreened and unranked."),
    h("div.setting", h("h3", "Container engine"),
      h("p", s.container_runtime ? `${s.container_runtime} detected — courses that need root run in a disposable Ubuntu container.`
                                 : "None detected — courses that need root are disabled. Install one with `sudo apt install podman` and restart Engineer Assistant.")),
    h("div.setting", h("h3", "Access code"),
      h("p.muted.small", "Everyone who opens this site on your network must enter it. Changing it does not sign out browsers already signed in."),
      h("form.subject-form", {onsubmit: async (e) => {
        e.preventDefault();
        if (await attempt(() => api.post("/api/settings", {access_code: code.value}))) { code.value = ""; toast("Access code changed."); }
      }}, code, h("button.primary", {type: "submit"}, "Change"))),
    h("div.actions", h("button", {onclick: async () => {
      if (await confirmDialog("Sign out", "Sign this browser out of Engineer Assistant?", "Sign out", {danger: false})) {
        await api.post("/api/logout"); location.href = "/login";
      }
    }}, "Sign out")),
  ]);
}
