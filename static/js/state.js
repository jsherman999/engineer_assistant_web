// The small amount of state the pages share, and the hooks main.js fills in.
import {api} from "./ui.js";

export const app = {
  state: null,                                   // last /api/state
  mode: localStorage.getItem("ea-mode") || "ask",
  courseId: null,                                // the course open in the player, if any
  startLesson: null,                             // lesson to jump to when the player opens (review)
  render: () => {},                              // re-renders the main view
  chrome: () => {},                              // re-renders the top bar bits
};

export async function refresh() {
  app.state = await api.get("/api/state");
  app.chrome();
  return app.state;
}

export function setMode(mode) {
  app.mode = mode;
  localStorage.setItem("ea-mode", mode);
  app.render();
}

/** Opens a course in the player, optionally at a specific lesson. */
export function openCourse(courseId, lessonIdx = null) {
  app.courseId = courseId;
  app.startLesson = lessonIdx;
  app.mode = "course";
  localStorage.setItem("ea-mode", "course");
  app.render();
}
