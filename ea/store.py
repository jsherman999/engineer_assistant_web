"""On-disk state: the append-only event log, cached courses, progress, the gradebook,
and the student<N> sandbox directory map."""
import json
import re
import shutil
import threading
import uuid
from pathlib import Path

from . import config
from .config import now_ms, read_json, write_json


def slug(subject: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")
    return out[:80]


# ---------------------------------------------------------------- event log

class EventStore:
    """Append-only JSONL. Every chat message and shell chunk lands here for the instructor."""

    def __init__(self, path: Path = None):
        self.path = path or config.EVENTS_FILE
        self.path.touch(exist_ok=True)
        self._lock = threading.Lock()

    def append(self, type_: str, session_id: str, course_id=None, lesson_idx=None, payload=None):
        line = json.dumps({
            "session_id": session_id, "ts": now_ms(), "type": type_,
            "course_id": course_id, "lesson_idx": lesson_idx, "payload": payload or {},
        }, ensure_ascii=False)
        try:
            with self._lock, open(self.path, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass  # recording is best-effort: it must never interrupt a lesson

    def start_session(self) -> str:
        sid = str(uuid.uuid4()).upper()
        self.append("session_start", sid)
        return sid

    def end_session(self, sid: str, reason: str):
        self.append("session_end", sid, payload={"reason": reason})

    def read(self) -> list:
        events = []
        try:
            with open(self.path) as f:
                for line in f:
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        return events


def sessions(events: list) -> list:
    """Groups events into sessions, newest first."""
    grouped = {}
    for e in events:
        grouped.setdefault(e["session_id"], []).append(e)
    out = []
    for sid, group in grouped.items():
        start = next((e["ts"] for e in group if e["type"] == "session_start"), min(e["ts"] for e in group))
        end = next((e["ts"] for e in group if e["type"] == "session_end"), None)
        count = lambda t: sum(1 for e in group if e["type"] == t)
        out.append({
            "id": sid, "started_at": start, "ended_at": end, "events": group,
            "chat_count": count("chat_user"), "passed": count("challenge_pass"),
            "failed": count("challenge_fail"), "hints": count("hint_used"),
            "courses": len({e["course_id"] for e in group if e.get("course_id") and e["course_id"] != "ask"}),
        })
    return sorted(out, key=lambda s: s["started_at"], reverse=True)


# ---------------------------------------------------------------- courses

class CourseStore:
    def __init__(self, directory: Path = None):
        self.dir = directory or config.COURSES_DIR

    def _path(self, subject: str) -> Path:
        return self.dir / f"{slug(subject) or 'course'}.json"

    def load(self, subject: str):
        return read_json(self._path(subject), None)

    def save(self, course: dict):
        write_json(self._path(course["subject"]), course, 0o644)

    def list_all(self) -> list:
        courses = [c for c in (read_json(p, None) for p in self.dir.glob("*.json")) if c]
        return sorted(courses, key=lambda c: c.get("created_at", 0), reverse=True)

    def by_id(self, course_id: str):
        return next((c for c in self.list_all() if c["id"] == course_id), None)

    def delete(self, course: dict):
        self._path(course["subject"]).unlink(missing_ok=True)


def make_course(subject: str, draft: dict, course_id: str = None) -> dict:
    return {"id": course_id or str(uuid.uuid4()).upper(), "subject": subject,
            "created_at": now_ms(), **draft}


# ---------------------------------------------------------------- progress

class ProgressStore:
    def __init__(self, path: Path = None):
        self.path = path or config.PROGRESS_FILE

    def get(self, course_id: str):
        return read_json(self.path, {}).get(course_id)

    def set(self, course_id: str, lesson_idx: int, completed: bool):
        data = read_json(self.path, {})
        data[course_id] = {"lesson_idx": lesson_idx, "completed": completed}
        write_json(self.path, data)

    def remove(self, course_id: str):
        data = read_json(self.path, {})
        data.pop(course_id, None)
        write_json(self.path, data)


# ---------------------------------------------------------------- gradebook

class ResultsStore:
    """Per-course gradebook. The capstone is recorded at index `lesson_count`, past the real
    lessons, so it never collides with a lesson's results."""

    def __init__(self, path: Path = None):
        self.path = path or config.RESULTS_FILE

    def _load(self) -> dict:
        return read_json(self.path, {})

    def get(self, course_id: str):
        return self._load().get(course_id)

    def all(self) -> list:
        return sorted(self._load().values(), key=lambda r: r["title"])

    def _ensure(self, data: dict, course: dict) -> dict:
        cr = data.setdefault(course["id"], {"course_id": course["id"], "current_attempt": 1, "attempts": []})
        # Keep metadata current in case the course was regenerated.
        cr.update(subject=course["subject"], title=course["title"], lesson_count=len(course["lessons"]))
        return cr

    def record(self, course: dict, lesson_idx: int, lesson_title: str, passed: bool,
               detail: str, command: str, hint_used: bool) -> dict:
        data = self._load()
        cr = self._ensure(data, course)
        attempt = {"id": str(uuid.uuid4()), "attempt": cr["current_attempt"], "lesson_idx": lesson_idx,
                   "lesson_title": lesson_title, "passed": passed, "detail": detail,
                   "command": command, "hint_used": hint_used, "timestamp": now_ms()}
        cr["attempts"].append(attempt)
        write_json(self.path, data)
        return attempt

    def start_new_attempt(self, course: dict) -> int:
        data = self._load()
        cr = self._ensure(data, course)
        cr["current_attempt"] += 1
        write_json(self.path, data)
        return cr["current_attempt"]

    def clear_lesson(self, course_id: str, lesson_idx: int, attempt=None):
        """Scoped to `attempt` so clearing the lesson you're retaking keeps earlier history."""
        data = self._load()
        cr = data.get(course_id)
        if not cr:
            return
        cr["attempts"] = [a for a in cr["attempts"]
                          if not (a["lesson_idx"] == lesson_idx and (attempt is None or a["attempt"] == attempt))]
        write_json(self.path, data)

    def remove(self, course_id: str):
        data = self._load()
        data.pop(course_id, None)
        write_json(self.path, data)


def summarize(cr: dict) -> dict:
    """Adds the derived counts the UI shows next to a course."""
    if not cr:
        return None
    cur, n = cr["current_attempt"], cr["lesson_count"]
    passed = {a["lesson_idx"] for a in cr["attempts"] if a["attempt"] == cur and a["passed"] and a["lesson_idx"] < n}
    final = any(a["attempt"] == cur and a["passed"] and a["lesson_idx"] == n for a in cr["attempts"])
    return {**cr, "passed_lessons": sorted(passed), "passed_count": len(passed), "final_passed": final}


# ---------------------------------------------------------------- sandbox dirs

class StudentSandbox:
    """Maps each course to `~/students/student<N>`. A course keeps one workspace across
    sessions; a retake allocates a fresh one. The counter only ever climbs."""

    def __init__(self, root: Path = None, map_file: Path = None):
        self.root = root or config.STUDENTS_DIR
        self.map_file = map_file or config.STUDENTS_FILE

    def _load(self) -> dict:
        return read_json(self.map_file, {"counter": 0, "by_course": {}})

    def _dir(self, n: int) -> Path:
        d = self.root / f"student{n}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def directory(self, course_id: str) -> Path:
        existing = self._load()["by_course"].get(course_id)
        return self._dir(existing[-1]) if existing else self.allocate_fresh(course_id)

    def allocate_fresh(self, course_id: str) -> Path:
        state = self._load()
        state["counter"] += 1
        state["by_course"].setdefault(course_id, []).append(state["counter"])
        write_json(self.map_file, state)
        return self._dir(state["counter"])

    def ask_directory(self) -> Path:
        d = self.root / "ask"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def remove(self, course_id: str):
        state = self._load()
        for n in state["by_course"].pop(course_id, []):
            shutil.rmtree(self.root / f"student{n}", ignore_errors=True)
        write_json(self.map_file, state)
