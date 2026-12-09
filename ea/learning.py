"""Challenge verification, the course gate, and the spaced-repetition review planner."""
import re
import time

from . import claude, typesafe

DAY_MS = 86_400_000


# ---------------------------------------------------------------- verifier

def regex_matches(pattern: str, text: str) -> bool:
    if not pattern:
        return False
    try:
        return re.search(pattern, text, re.M) is not None
    except re.error:
        return False


async def verify(check: dict, terminal) -> tuple:
    """Runs a challenge's verify check. Returns (passed, detail). Deterministic checks first;
    `llm_judge` only when the course asks for it."""
    kind = check.get("type")
    if kind == "exit_code":
        want = check.get("exit_code") or 0
        got = terminal.last_exit
        if got is None:
            return False, "No command has been run yet."
        if got == want:
            return True, f"Last command exited {got}, as required."
        return False, f"Last command exited {got}; expected {want}."
    if kind == "stdout_regex":
        pattern = check.get("value") or ""
        if regex_matches(pattern, terminal.last_stdout):
            return True, f"Output matched /{pattern}/."
        return False, f"The last command's output did not match /{pattern}/."
    if kind in ("file_exists", "file_contains"):
        path = check.get("path")
        if not path:
            return False, "Challenge is missing a path to check."
        if kind == "file_exists":
            if await terminal.fs.exists(path):
                return True, f"Found {path}."
            return False, f"{path} does not exist yet."
        contents = await terminal.fs.read(path)
        if contents is None:
            return False, f"Could not read {path}."
        needle = check.get("value") or ""
        if needle in contents or regex_matches(needle, contents):
            return True, f"{path} contains the expected content."
        return False, f'{path} does not contain "{needle}" yet.'
    if kind == "llm_judge":
        try:
            from .terminal import strip_ansi
            return await claude.judge(check.get("value") or "", strip_ansi(terminal.transcript))
        except claude.ClaudeError as e:
            return False, f"Judge failed: {e}"
    return False, "Unknown verify type."


def fallback_hint(challenge: dict) -> str:
    v = challenge["verify"]
    kind = v.get("type")
    if kind == "exit_code":
        return f"Your last command needs to finish with exit code {v.get('exit_code') or 0}. Check its output for errors."
    if kind == "stdout_regex":
        return f"Run a command whose output matches /{v.get('value') or ''}/."
    if kind == "file_exists":
        return f"Create the file at {v.get('path') or 'the given path'} inside this sandbox."
    if kind == "file_contains":
        return f"Make sure {v.get('path') or 'the file'} contains \"{v.get('value') or ''}\"."
    return "Re-read the task and make sure your shell session clearly accomplishes it."


# ---------------------------------------------------------------- course gate

# Above this, a challenge is treated as impossible. Set high on purpose: wrongly rejecting a
# good course costs a full regeneration, so the bias is toward letting a doubtful one through.
GATE_THRESHOLD = 0.6


def _gate_entries(draft: dict) -> list:
    entries = [(lesson["title"], lesson["challenge"]) for lesson in draft["lessons"]]
    if draft.get("final_challenge"):
        entries.append(("Final Challenge", draft["final_challenge"]))
    return entries


def gate_state(draft: dict) -> dict:
    """What the gate judges: what each challenge asks for, and what will actually be on disk.
    `starter_state` is deliberately excluded — it is prose that describes a starting point
    without creating anything, so including it would let a course talk its way past the check."""
    challenges = []
    for title, challenge in _gate_entries(draft):
        files = challenge.get("starter_files") or []
        challenges.append({
            "title": title, "task": challenge["task"],
            "files_seeded_before_the_student_starts":
                [{"path": f["path"], "content": f["content"][:400]} for f in files]
                or "NONE — the sandbox is completely empty"})
    return {"environment": draft["environment"], "challenges": challenges}


def gate_questions(draft: dict) -> list:
    return [{
        "id": f"missing_file_{i}",
        "instructions": (f"Look only at `challenges[{i}]`. Does `challenges[{i}].task` refer to any file "
                         "as though it ALREADY EXISTS — asking the student to fix, repair, edit, read, "
                         "search, count, or inspect it — when that exact file is NOT in this challenge's "
                         "seeded files?"),
        "true": "Yes: the task treats some file as pre-existing content the student must work on, but that file was never seeded, so the student would find nothing there.",
        "false": "No: every file the task treats as pre-existing is seeded, or the task only asks the student to create new files from scratch.",
    } for i in range(len(_gate_entries(draft)))]


def gate_failures(answers: dict, draft: dict) -> list:
    return [{"lesson_idx": i, "title": title, "score": answers[f"missing_file_{i}"]}
            for i, (title, _) in enumerate(_gate_entries(draft))
            if answers.get(f"missing_file_{i}", 0) > GATE_THRESHOLD]


async def screen(draft: dict) -> list:
    """Screens a draft for challenges an empty sandbox can't support. Returns the impossible
    ones, or [] when the course is fine — and also when the gate isn't available: screening
    improves generation, it is never a dependency of it."""
    if not typesafe.configured():
        return []
    try:
        answers = await typesafe.ask(gate_state(draft), nouls=gate_questions(draft))
    except typesafe.TypeSafeError:
        return []
    return gate_failures(answers["nouls"], draft)


# ---------------------------------------------------------------- review planner

# Days to wait after a clean pass, indexed by how many times in a row they've passed it.
CLEAN_PASS_INTERVALS = [3, 7, 21, 60]
STRUGGLED_INTERVAL = 1
HINTED_INTERVAL = 2   # between the two: they got there, but not unaided
REASON_LABELS = {"struggled": "didn't pass last time", "needed_hint": "needed a hint",
                 "spaced_interval": "time for a refresh"}
_PRIORITY = {"struggled": 0, "needed_hint": 1, "spaced_interval": 2}


def schedule(history: list) -> tuple:
    """How long to wait before showing a lesson again, based on how it went: (days, reason)."""
    if not history or not history[-1]["passed"]:
        return STRUGGLED_INTERVAL, "struggled"
    if history[-1]["hint_used"]:
        return HINTED_INTERVAL, "needed_hint"
    streak = 0
    for attempt in reversed(history):
        if not attempt["passed"] or attempt["hint_used"]:
            break
        streak += 1
    return CLEAN_PASS_INTERVALS[min(max(streak - 1, 0), len(CLEAN_PASS_INTERVALS) - 1)], "spaced_interval"


def due_items(results: list, courses: list, now_ms: int = None) -> list:
    """Lessons due for another look, weakest first. Derived from the gradebook rather than a
    second database: it already records pass, hint and time, which is all a schedule needs."""
    now_ms = now_ms or int(time.time() * 1000)
    by_id = {c["id"]: c for c in courses}
    items = []
    for result in results:
        course = by_id.get(result["course_id"])
        if not course:
            continue
        for idx, lesson in enumerate(course["lessons"]):
            # Look across every attempt: a lesson passed two retakes ago is still learned.
            history = sorted((a for a in result["attempts"] if a["lesson_idx"] == idx),
                             key=lambda a: a["timestamp"])
            if not history:
                continue
            days, reason = schedule(history)
            last = history[-1]["timestamp"]
            if last + days * DAY_MS > now_ms:
                continue
            items.append({"course_id": course["id"], "course_title": course["title"], "lesson_idx": idx,
                          "lesson_title": lesson["title"], "last_seen": last, "reason": reason,
                          "reason_label": REASON_LABELS[reason],
                          "days_since": (now_ms - last) // DAY_MS})
    return sorted(items, key=lambda i: (_PRIORITY[i["reason"]], i["last_seen"]))
