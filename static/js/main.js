// Entry point: top bar, mode switching, and mounting the current view.
import {h, toast, spinner} from "./ui.js";
import {app, refresh, setMode} from "./state.js";
import {askView} from "./ask.js";
import {courseHome, playerView} from "./course.js";
import {showCourses, showReview, showProgress, showTriage, showSettings} from "./panels.js";
import {showInstructor} from "./instructor.js";

const viewEl = document.getElementById("view");
let current = null;
let renderToken = 0;

app.chrome = () => {
  document.querySelectorAll("#mode-switch button").forEach((b) => {
    b.classList.toggle("on", b.dataset.mode === app.mode);
    b.setAttribute("aria-selected", b.dataset.mode === app.mode);
  });
  const badge = document.getElementById("review-badge");
  badge.hidden = !app.state?.review_due;
  badge.textContent = app.state?.review_due || "";
  const menuBadge = document.getElementById("menu-badge");
  menuBadge.hidden = badge.hidden;
  menuBadge.textContent = badge.textContent;
  const banner = document.getElementById("banner");
  banner.hidden = !app.state || app.state.api_key_set;
  if (!banner.hidden) {
    banner.replaceChildren("No Anthropic API key is set, so chat, course generation, hints and grading won't work yet. ",
      h("button.link", {onclick: showSettings}, "Open Settings"));
  }
};

app.render = async () => {
  const token = ++renderToken;
  current?.dispose();
  current = null;
  app.chrome();
  viewEl.replaceChildren(h("div.loading", spinner("Loading…")));
  let view;
  try {
    if (app.mode === "ask") view = askView();
    else if (app.courseId) view = await playerView(app.courseId, app.startLesson);
    else view = courseHome();
  } catch (e) {
    if (token !== renderToken) return;
    toast(e.message, "error");
    app.courseId = null;
    view = app.mode === "ask" ? null : courseHome();
    if (!view) return;
  }
  if (token !== renderToken) return view.dispose();   // the user navigated again meanwhile
  app.startLesson = null;
  current = view;
  viewEl.replaceChildren(view.el);
  view.mount();
};

document.getElementById("mode-switch").addEventListener("click", (e) => {
  const mode = e.target.closest("button")?.dataset.mode;
  if (mode && mode !== app.mode) setMode(mode);
});

const ACTIONS = {courses: showCourses, review: showReview, progress: showProgress,
                 triage: showTriage, instructor: showInstructor, settings: showSettings};
const toolbar = document.getElementById("toolbar");
const menuToggle = document.getElementById("menu-toggle");
const setMenu = (open) => { toolbar.classList.toggle("open", open); menuToggle.setAttribute("aria-expanded", open); };
toolbar.addEventListener("click", (e) => {
  const action = e.target.closest("button")?.dataset.action;
  if (action) { setMenu(false); ACTIONS[action](); }
});
// On a phone the toolbar is a drop-down menu behind this button.
menuToggle.addEventListener("click", () => setMenu(!toolbar.classList.contains("open")));
document.addEventListener("pointerdown", (e) => {
  if (!e.target.closest("#toolbar, #menu-toggle")) setMenu(false);
});

// A phone's on-screen keyboard covers the bottom of the page without resizing it. Sizing the
// app to the visible area keeps the terminal prompt and the message box above the keyboard.
if (window.visualViewport) {
  const vv = window.visualViewport;
  const fitToVisible = () => {
    if (Math.abs(vv.scale - 1) > 0.01) return document.documentElement.style.removeProperty("--app-h");
    document.documentElement.style.setProperty("--app-h", `${vv.height}px`);
    window.scrollTo(0, 0);
  };
  vv.addEventListener("resize", fitToVisible);
  fitToVisible();
}

(async () => {
  try {
    await refresh();
  } catch (e) {
    return viewEl.replaceChildren(h("p.error", `Couldn't reach the server: ${e.message}`));
  }
  // A course whose sandbox is still running on the server is picked back up after a reload.
  if (app.mode === "course" && app.state.open_course_id) app.courseId = app.state.open_course_id;
  app.render();
  setInterval(() => refresh().catch(() => {}), 60000);
})();
