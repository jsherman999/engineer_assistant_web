// Course mode: generate a course from a subject, then play it lesson by lesson beside a
// sandboxed shell with auto-graded challenges.
import {h, api, attempt, toast, mdEl, spinner, confirmDialog, chatBox, modal, viewTabs} from "./ui.js";
import {app, refresh, openCourse} from "./state.js";
import {TermPane} from "./term.js";
import {showResults} from "./panels.js";

const ENV_LABEL = {host: "sandboxed shell", container: "Ubuntu container (root)"};

// ---------------------------------------------------------------- course list

export function progressLine(c) {
  const n = c.lesson_titles.length;
  const bits = [];
  if (c.progress?.completed && c.results?.passed_count >= n) bits.push("Completed");
  else if (c.progress) bits.push(`Resume at lesson ${c.progress.lesson_idx + 1}/${n}`);
  if (c.results) bits.push(`✓ ${c.results.passed_count}/${n} passed · attempt ${c.results.current_attempt}`);
  else bits.push(`${n} lessons · no results yet`);
  return bits.join(" · ");
}

/** Cards for every cached course, shared by the Course home page and the Courses dialog. */
export function courseList(courses, {onChange, onOpen} = {}) {
  if (!courses.length) return h("p.muted", "No courses yet. Name a subject above to generate one.");
  const open = (id) => { onOpen?.(); openCourse(id); };
  return h("div.course-list", courses.map((c) => h("article.course-card",
    h("div.course-main",
      h("h3", c.title),
      h("p.muted", c.description),
      h("p.meta", `${c.lesson_titles.length} lessons · ~${c.estimated_minutes} min · ${ENV_LABEL[c.environment] || c.environment}`),
      c.prerequisites.length ? h("p.meta", `Prereqs: ${c.prerequisites.join(", ")}`) : null,
      h("p.meta.strong", progressLine(c))),
    h("div.course-actions",
      h("button.primary", {onclick: () => open(c.id)}, c.progress ? "Resume" : "Start"),
      h("button", {title: "Start again from lesson 1 with a clean workspace; earlier results are kept", onclick: async () => {
        if (!await confirmDialog("Retake course", `Start “${c.title}” again from the first lesson with an empty workspace? Your earlier results stay in the gradebook.`, "Retake", {danger: false})) return;
        if (await attempt(() => api.post(`/api/courses/${c.id}/retake`))) open(c.id);
      }}, "Retake"),
      h("button", {onclick: () => showResults(c.id)}, "Results"),
      h("button.danger-text", {onclick: async () => {
        if (!await confirmDialog("Delete Course", `“${c.title}” and its saved progress, results and workspace files will be permanently removed.`, "Delete Course")) return;
        if (await attempt(() => api.del(`/api/courses/${c.id}`))) { await refresh(); onChange?.(); }
      }}, "Delete")))));
}

// ---------------------------------------------------------------- generation

/** Generates (or loads the cached) course for a subject behind a blocking overlay. */
export async function generateCourse(subject, force = false) {
  const phase = h("p", "Designing lessons, demos and challenges. This usually takes a minute or two.");
  const count = h("p.muted");
  const overlay = modal(force ? "Regenerating course" : "Building your course",
    [spinner(`“${subject}”`), phase, count], {dismissable: false});
  let result = null;
  try {
    await api.stream("/api/courses/generate", {subject, force}, (ev) => {
      if (ev.t === "progress") count.textContent = `${ev.chars.toLocaleString()} characters written so far…`;
      else if (ev.t === "phase") { phase.textContent = ev.v; count.textContent = ""; }
      else if (ev.t === "error") toast(ev.v, "error");
      else if (ev.t === "done") result = ev;
    });
  } catch (e) { toast(e.message, "error"); }
  overlay.close();
  await refresh();
  if (result) {
    toast(result.summary.replace(/\*\*/g, ""));
    openCourse(result.course_id);
  }
  return result;
}

export function courseHome() {
  const input = h("input", {type: "text", placeholder: "e.g. bash pipes and redirection, file permissions, git basics…",
                            "aria-label": "Course subject", maxLength: 300});
  const form = h("form.subject-form", {onsubmit: (e) => {
    e.preventDefault();
    const subject = input.value.trim();
    if (subject) generateCourse(subject);
  }}, input, h("button.primary", {type: "submit"}, "Create course"));
  const list = h("div");
  const renderList = () => list.replaceChildren(courseList(app.state.courses, {onChange: renderList}));
  renderList();
  const el = h("div.course-home",
    h("h1", "What do you want to learn?"),
    h("p.muted", "Name a subject and Claude designs a short hands-on course: 3–5 lessons, each with a concept, commands to read, and a challenge you solve in a real sandboxed shell. Courses are saved, so asking for the same subject again reopens it."),
    form,
    !app.state.container_runtime && h("p.note", "No container engine found, so courses that need root (installing packages, managing users) aren't available. Install one with `sudo apt install podman`."),
    h("h2", "Your Courses"), list);
  return {el, mount: () => input.focus(), dispose() {}};
}

// ---------------------------------------------------------------- lesson rendering helpers

/** Rewrites the placeholder home directories a course invents into the sandbox's real one. */
export function rewriteHome(text, home) {
  if (!text || !home) return text || "";
  return text.replace(/\/(?:Users|home)\/[A-Za-z0-9._-]+/g, (match, offset) =>
    text.slice(offset).startsWith(home) ? match : home);
}

function verifyDescription(v) {
  switch (v.type) {
    case "exit_code": return `your last command exits with code ${v.exit_code ?? 0}`;
    case "stdout_regex": return `your last command's output matches /${v.value || ""}/`;
    case "file_exists": return `${v.path} exists`;
    case "file_contains": return `${v.path} contains “${v.value || ""}”`;
    case "llm_judge": return `Claude reads your shell session and judges: ${v.value || ""}`;
    default: return v.type;
  }
}

/** A demo command with its tokens clickable, so `tar -xzf` can be taken apart in place. */
function commandAnatomy(demo) {
  const meanings = new Map((demo.parts || []).map((p) => [p.token, p.meaning]));
  const note = h("div.anatomy-note", {"aria-live": "polite"});
  const line = h("div.cmd", h("span.prompt", "$ "));
  demo.command.split(/(\s+)/).forEach((tok) => {
    if (!tok.trim() || !meanings.has(tok)) return line.append(tok);
    line.append(h("button.tok", {type: "button", title: "What does this part do?", onclick: (e) => {
      const active = e.currentTarget.classList.contains("on");
      line.querySelectorAll(".tok.on").forEach((t) => t.classList.remove("on"));
      note.replaceChildren();
      if (!active) { e.currentTarget.classList.add("on"); note.append(h("code", tok), " — ", meanings.get(tok)); }
    }}, tok));
  });
  return [line, note];
}

/** Expected output, hidden until the student commits to a guess. */
function predictedOutput(text) {
  const box = h("div.predict");
  box.append(h("button.reveal", {type: "button", title: "Make a prediction first, then reveal the real output",
    onclick: () => box.replaceChildren(h("pre.output", text || "(no output)"))},
    "What do you think this prints? ", h("span.link", "Reveal")));
  return box;
}

function permissionBits(mode) {
  const m = String(mode || "").trim();
  if (/^[0-7]{3,4}$/.test(m)) {
    return [...m.slice(-3)].flatMap((d) => [4, 2, 1].map((bit) => (+d & bit) !== 0));
  }
  const nine = m.length >= 10 ? m.slice(-9) : m.slice(0, 9);
  return nine.length === 9 ? [...nine].map((c) => c !== "-") : null;
}

/** One of four diagram renderers the player owns; a lesson only picks a type and supplies data. */
function lessonVisual(v, home) {
  let body = null;
  if (v.type === "tree" && v.items?.length) {
    const paths = [...new Set(v.items.map((p) => rewriteHome(p, home)))].sort();
    body = h("div.v-tree", paths.map((p) => {
      const isDir = p.endsWith("/");
      const parts = p.replace(/\/$/, "").split("/").filter(Boolean);
      return h("div.v-node", {style: `padding-left:${(parts.length - 1) * 18}px`},
        h(`span.v-icon${isDir ? ".dir" : ""}`, isDir ? "▸" : "·"), parts[parts.length - 1] + (isDir ? "/" : ""));
    }));
  } else if (v.type === "flow" && v.items?.length) {
    body = h("ol.v-flow", v.items.map((s) => h("li", s)));
  } else if (v.type === "pipeline" && v.stages?.length) {
    body = h("div.v-pipeline", v.stages.flatMap((s, i) => [
      i > 0 && h("div.v-pipe", {"aria-hidden": "true"}, "|"),
      h("div.v-stage", h("code", s.command), s.output && h("pre.output", rewriteHome(s.output, home)), s.note && h("p.muted", s.note)),
    ]));
  } else if (v.type === "permissions") {
    const bits = permissionBits(v.mode);
    if (bits) {
      body = h("div.v-perms",
        v.path && h("p", h("code", rewriteHome(v.path, home)), "  ", h("code", v.mode)),
        h("div.v-groups", ["owner", "group", "others"].map((who, g) => {
          const mine = bits.slice(g * 3, g * 3 + 3);
          const octal = mine[0] * 4 + mine[1] * 2 + mine[2] * 1;
          return h("div.v-group", h("div.v-who", who),
            h("div.v-bits", ["read", "write", "execute"].map((name, j) =>
              h(`span.v-bit${mine[j] ? ".on" : ""}`, {title: `${name}: ${mine[j] ? "allowed" : "not allowed"}`}, mine[j] ? "rwx"[j] : "-"))),
            h("div.v-octal", `= ${octal}`));
        })));
    }
  }
  if (!body) return null;
  return h("figure.visual", body, v.caption && h("figcaption", v.caption));
}

function panel(kind, title, ...children) {
  return h(`section.panel.${kind}`, h("h3", title), children);
}

// ---------------------------------------------------------------- the player

export async function playerView(courseId, startLesson) {
  const opened = await api.post(`/api/courses/${courseId}/open`);
  const data = await api.get(`/api/courses/${courseId}`);
  const course = data.course;
  const n = course.lessons.length;
  let idx = opened.lesson_idx;
  let results = data.results;
  let home = opened.terminal?.home || "";
  let outcome = null, finalOutcome = null;
  let chatDrawer = null;

  const content = h("div.lesson-scroll");
  const rail = h("div.rail", {role: "tablist", "aria-label": "Lessons"});
  const errorStrip = h("div.error-strip", {hidden: true});
  const tree = h("div.tree-body");
  const treeCount = h("span.muted");

  const post = (name, body = {}) => api.post(`/api/courses/${courseId}/${name}`, {idx, ...body});

  // ---- terminal pane
  let pane = null;
  const refreshTree = async () => {
    const r = await api.get(`/api/courses/${courseId}/tree`).catch(() => null);
    if (!r) return;
    treeCount.textContent = `${r.paths.length} item${r.paths.length === 1 ? "" : "s"}`;
    tree.replaceChildren(...(r.paths.length ? r.paths.map((p) => {
      const parts = p.replace(/\/$/, "").split("/");
      return h("div.v-node", {style: `padding-left:${(parts.length - 1) * 14}px`},
        h(`span.v-icon${p.endsWith("/") ? ".dir" : ""}`, p.endsWith("/") ? "▸" : "·"), parts[parts.length - 1] + (p.endsWith("/") ? "/" : ""));
    }) : [h("p.muted", "Empty — files you create appear here.")]));
  };
  const showErrorStrip = (exit) => {
    errorStrip.hidden = !exit;
    if (!exit) return;
    const help = h("div.error-help");
    errorStrip.replaceChildren(
      h("span", `That command failed (exit ${exit}).`),
      h("button", {onclick: async (e) => {
        e.currentTarget.disabled = true;
        help.replaceChildren(spinner("Reading the error…"));
        const r = await attempt(() => post("error-help"));
        help.replaceChildren(r ? mdEl(r.text) : "");
        e.currentTarget.disabled = false;
      }}, "Explain this error"), help);
  };
  if (opened.terminal) {
    pane = new TermPane("course", {
      title: course.environment === "container" ? "Container shell" : "Sandbox shell",
      restartLabel: "Reset sandbox",
      onRestart: async () => {
        const what = course.environment === "container"
          ? "This throws the container away and starts a fresh one."
          : "This deletes every file in this course's workspace and restarts the shell.";
        if (await confirmDialog("Reset sandbox", `${what} The current lesson's starter files are put back.`, "Reset sandbox")) {
          await pane.restart(true, idx);
          showErrorStrip(0);
        }
      },
      handlers: {
        onCommand: (m) => { showErrorStrip(m.exit); refreshTree(); },
        onSeeded: refreshTree,
        onStatus: (info) => { if (info.home) home = info.home; },
      },
    });
  }

  // ---- lesson content
  const renderRail = () => {
    const passed = new Set(results?.passed_lessons || []);
    rail.replaceChildren(...course.lessons.map((l, i) => h(
      `button.rail-step${i === idx ? ".current" : ""}${passed.has(i) ? ".passed" : ""}`,
      {role: "tab", "aria-selected": i === idx, title: `Lesson ${i + 1}: ${l.title}${passed.has(i) ? " (passed)" : ""}`,
       onclick: () => goTo(i)}, passed.has(i) ? "✓" : String(i + 1))));
  };

  const explainBack = () => {
    const box = h("div.explain-back");
    const ask = () => {
      const input = h("textarea", {rows: 2, placeholder: "Your explanation…", "aria-label": "Your explanation"});
      const send = h("button.primary", {onclick: async () => {
        const answer = input.value.trim();
        if (!answer) return;
        send.disabled = true;
        box.append(spinner("Reading your explanation…"));
        const r = await attempt(() => post("explain", {answer}));
        if (!r) { box.querySelector(".spin-wrap")?.remove(); send.disabled = false; return; }
        box.replaceChildren(h("h4", "In one sentence — why did that work?"), h("p.you", answer), mdEl(r.feedback, "feedback"),
          h("button.link", {onclick: ask}, "Answer again"));
      }}, "Send");
      box.replaceChildren(h("h4", "In one sentence — why did that work?"), input, send,
        h("p.muted.small", "Optional — but explaining it is what makes it stick."));
    };
    ask();
    return box;
  };

  const challengeBlock = (challenge, {final}) => {
    const result = h("div.outcome", {"aria-live": "polite"});
    const hintBox = h("div.hint-box");
    const extra = h("div");
    const show = (o) => {
      result.replaceChildren();
      extra.replaceChildren();
      if (!o) return;
      result.append(h(`div.verdict.${o.passed ? "pass" : "fail"}`, h("strong", o.passed ? "Passed. " : "Not yet. "), o.detail));
      if (o.passed && !final) extra.append(explainBack());
    };
    show(final ? finalOutcome : outcome);
    const check = h("button.primary", {onclick: async () => {
      check.disabled = true;
      result.replaceChildren(spinner("Checking…"));
      const r = await attempt(() => post("check", final ? {idx: n} : {}));
      check.disabled = false;
      if (!r) return result.replaceChildren();
      results = r.results;
      if (final) finalOutcome = r; else outcome = r;
      show(r);
      renderRail();
      refresh().catch(() => {});
    }}, final ? "Check Final Challenge" : "Check Challenge");
    const hint = !final && h("button", {onclick: async () => {
      hint.disabled = true;
      hintBox.replaceChildren(spinner("Thinking of a hint…"));
      const r = await attempt(() => post("hint"));
      hintBox.replaceChildren(r ? h("div.hint", h("strong", "Hint: "), r.hint) : "");
      hint.disabled = false;
    }}, "Show hint");
    const skip = !final && idx < n - 1 && h("button.link", {
      title: "Move on without passing this challenge — recorded for your instructor",
      onclick: () => goTo(idx + 1, {skipped: true})}, "Skip");
    return [
      mdEl(rewriteHome(challenge.task, home)),
      challenge.starter_state && h("p.muted", h("strong", "Starting point: "), rewriteHome(challenge.starter_state, home)),
      challenge.starter_files?.length ? h("p.muted.small", `Already in your sandbox: ${challenge.starter_files.map((f) => f.path).join(", ")}`) : null,
      h("p.muted.small", h("strong", "Passes when: "), verifyDescription(challenge.verify)),
      h("div.actions.left", check, hint, skip), hintBox, result, extra,
    ];
  };

  const renderLesson = () => {
    const lesson = course.lessons[idx];
    const visual = lesson.visual && lessonVisual(lesson.visual, home);
    content.replaceChildren(...[
      h("div.lesson-head", h("p.kicker", `Lesson ${idx + 1} of ${n}`), h("h2", lesson.title)),
      panel("concept", "Concept", mdEl(rewriteHome(lesson.concept_md, home)), visual),
      panel("demos", "Demos — read these before you try", lesson.demos.map((d) => h("div.demo",
        commandAnatomy(d), h("p", d.explanation), predictedOutput(rewriteHome(d.expected_output, home))))),
      panel("practice", "Practice", mdEl(rewriteHome(lesson.practice_prompt, home)),
        h("p.muted.small", "Try it in the sandboxed shell — beside this lesson, or under the Terminal tab on a phone.")),
      panel("challenge", "Challenge", challengeBlock(lesson.challenge, {final: false})),
      lesson.recap_md && panel("recap", "Recap — you can now", mdEl(lesson.recap_md)),
      idx === n - 1 && course.final_challenge && panel("final", "Final Challenge — put the whole course together",
        challengeBlock(course.final_challenge, {final: true})),
      h("div.lesson-nav",
        h("button", {disabled: idx === 0, onclick: () => goTo(idx - 1)}, "← Previous"),
        idx < n - 1 ? h("button.primary", {onclick: () => goTo(idx + 1, {finished: true})}, "Next lesson →")
                    : h("button.primary", {onclick: exit}, "Finish and exit")),
    ].filter(Boolean));   // optional sections are false when the lesson has none
    content.scrollTop = 0;
    renderRail();
    chatDrawer?.close();
  };

  async function goTo(target, {finished = false, skipped = false} = {}) {
    if (target === idx || target < 0 || target >= n) return;
    const prev = idx;
    if (!await attempt(() => api.post(`/api/courses/${courseId}/lesson`, {idx: target, prev, finished, skipped}))) return;
    idx = target;
    outcome = null; finalOutcome = null;
    showErrorStrip(0);
    renderLesson();
  }

  async function exit() {
    await attempt(() => post("exit"));
    app.courseId = null;
    await refresh();
    app.render();
  }

  // ---- lesson-scoped chat
  const openChat = async () => {
    if (chatDrawer) return chatDrawer.close();
    const lessonAtOpen = idx;
    const chat = chatBox({
      placeholder: "Question about this lesson…",
      empty: "Ask anything about this lesson — Claude sees the concept and challenge.",
      async onSend(text) {
        chat.add("user", text);
        const reply = chat.add("assistant", "");
        await attempt(() => api.stream(`/api/courses/${courseId}/chat`, {idx: lessonAtOpen, text},
          (ev) => { if (ev.t === "text") reply.append(ev.v); }));
      },
    });
    const existing = await api.get(`/api/courses/${courseId}/chat?idx=${lessonAtOpen}`).catch(() => ({messages: []}));
    chat.load(existing.messages);
    const drawer = h("aside.drawer", {"aria-label": "Ask Claude about this lesson"},
      h("div.pane-bar", h("strong", "Ask Claude"), h("span.spacer"),
        h("button.icon", {onclick: () => chatDrawer.close(), title: "Close", "aria-label": "Close"}, "✕")), chat.el);
    el.append(drawer);
    chatDrawer = {close() { drawer.remove(); chatDrawer = null; }};
    drawer.querySelector("textarea").focus();
  };

  const el = h("div.player",
    h("div.player-bar",
      h("div.player-title", h("strong", course.title), h("span.env", ENV_LABEL[course.environment] || course.environment)),
      rail, h("span.spacer"),
      h("div.player-actions",
        h("button.ask-btn", {onclick: openChat, title: "Ask Claude a question about this lesson"}, "Ask Claude"),
        h("button", {title: "Discard the cached course and generate a fresh one for this subject", "aria-label": "Regenerate course", onclick: async () => {
          if (!await confirmDialog("Regenerate course", "Discard this version of the course and have Claude write a fresh one for the same subject? Your results are kept.", "Regenerate", {danger: false})) return;
          app.courseId = null;
          app.render();
          generateCourse(course.subject, true);
        }}, h("span.narrow-only", {"aria-hidden": "true"}, "↻"), h("span.wide-only", "Regenerate")),
        h("button", {onclick: exit}, "Exit", h("span.wide-only", " Course")))),
    h("div.player-body",
      content,
      h("div.player-side",
        pane ? pane.el : h("div.term-missing", h("strong", "Terminal unavailable."), h("p", opened.terminal_error || "The sandbox could not be started.")),
        errorStrip,
        h("details.tree", {open: true}, h("summary", "Files in your sandbox ", treeCount), tree))));

  el.append(viewTabs(el, [{id: "lesson", label: "Lesson"}, {id: "terminal", label: "Terminal"},
                          {id: "ask", label: "Ask Claude", action: openChat}]).el);

  if (startLesson != null && startLesson !== idx && startLesson >= 0 && startLesson < n) {
    await api.post(`/api/courses/${courseId}/lesson`, {idx: startLesson}).then(() => { idx = startLesson; }).catch(() => {});
  }
  renderLesson();
  return {el, mount() { pane?.mount(); refreshTree(); }, dispose() { pane?.dispose(); chatDrawer?.close(); }};
}
