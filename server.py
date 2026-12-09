#!/usr/bin/env python3
"""Engineer Assistant — web server. Serves the browser UI, the JSON API, and the
WebSocket-attached terminals. Run with `./run.sh`."""
import asyncio
import json
import os
import time
from pathlib import Path

from aiohttp import WSMsgType, web

from ea import agent, auth, claude, config, export, learning, store, triage, typesafe
from ea.terminal import Terminal, detect_runtime, strip_ansi

ROOT = Path(__file__).parent
STATIC = ROOT / "static"
IDLE_TIMEOUT = 30 * 60   # a session ends after this long without student activity
HOST = os.environ.get("EA_HOST", "0.0.0.0")
PORT = int(os.environ.get("EA_PORT", "8080"))


class State:
    """The one student's live session: what the desktop app kept in its AppSession."""

    def __init__(self):
        self.events = store.EventStore()
        self.courses = store.CourseStore()
        self.progress = store.ProgressStore()
        self.results = store.ResultsStore()
        self.sandbox = store.StudentSandbox()
        self.runtime = detect_runtime()
        self.session_id = None
        self.last_activity = time.time()
        self.ask_terminal = None
        self.course_terminal = None
        self.course_terminal_error = None
        self.ask_messages = []
        self.asking = False
        self.generating = False
        self.hints = set()          # (course_id, lesson_idx) where a hint was shown since the last check
        self.lesson_chats = {}      # (course_id, lesson_idx) -> messages
        self.seed_task = None

    def sid(self) -> str:
        """The current session id, opening a fresh session if the last one timed out."""
        if self.session_id is None:
            self.session_id = self.events.start_session()
        return self.session_id

    def note_activity(self) -> str:
        self.last_activity = time.time()
        return self.sid()

    def end_session(self, reason: str):
        if self.session_id:
            self.events.end_session(self.session_id, reason)
            self.session_id = None

    def log(self, type_: str, course=None, idx=None, **payload):
        self.events.append(type_, self.sid(), course_id=course["id"] if course else None,
                           lesson_idx=idx, payload=payload)

    def course(self, request) -> dict:
        course = self.courses.by_id(request.match_info["id"])
        if not course:
            raise web.HTTPNotFound(text="No such course.")
        return course

    def course_summary(self, course: dict) -> dict:
        return {"id": course["id"], "subject": course["subject"], "title": course["title"],
                "description": course["description"], "environment": course["environment"],
                "estimated_minutes": course["estimated_minutes"],
                "prerequisites": course["prerequisites"], "created_at": course["created_at"],
                "lesson_titles": [l["title"] for l in course["lessons"]],
                "progress": self.progress.get(course["id"]),
                "results": store.summarize(self.results.get(course["id"]))}

    def terminal_for(self, course_id: str):
        t = self.course_terminal
        return t if t and t.course_id == course_id else None


# ---------------------------------------------------------------- helpers

def st(request) -> State:
    return request.app["state"]


async def body(request) -> dict:
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Expected a JSON object.")
    return data


def text_field(data: dict, key: str, limit: int = 8000) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise web.HTTPBadRequest(text=f"`{key}` is required.")
    return value.strip()[:limit]


def lesson_idx(data: dict, course: dict, allow_final: bool = False) -> int:
    idx = data.get("idx")
    top = len(course["lessons"]) + (1 if allow_final else 0)
    if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < top:
        raise web.HTTPBadRequest(text="Bad lesson index.")
    return idx


class NDJSON:
    """A streamed response of JSON lines. Sending never raises: if the browser tab goes away
    the work still finishes and is saved."""

    def __init__(self):
        self.resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson",
                                                "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        self.alive = True

    async def open(self, request):
        await self.resp.prepare(request)
        return self

    async def send(self, **obj):
        if not self.alive:
            return
        try:
            await self.resp.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        except (ConnectionError, RuntimeError, asyncio.CancelledError):
            self.alive = False

    async def close(self):
        if self.alive:
            try:
                await self.resp.write_eof()
            except (ConnectionError, RuntimeError):
                pass
        return self.resp


def same_origin(request) -> bool:
    """A page on another site must not be able to drive this API or the terminals."""
    origin = request.headers.get("Origin")
    return origin is None or origin.split("://", 1)[-1] == request.host


@web.middleware
async def gate(request, handler):
    path = request.path
    if request.method not in ("GET", "HEAD") or path.startswith("/ws/"):
        if not same_origin(request):
            raise web.HTTPForbidden(text="Cross-origin request refused.")
    public = path in ("/login", "/api/login") or path == "/static/style.css"
    if not public and not auth.valid_token("site", request.cookies.get(auth.SITE_COOKIE)):
        if path.startswith(("/api/", "/ws/")):
            raise web.HTTPUnauthorized(text="Sign in first.")
        raise web.HTTPFound("/login")
    if path.startswith("/api/instructor/") and path not in (
            "/api/instructor/status", "/api/instructor/setup", "/api/instructor/unlock", "/api/instructor/reset"):
        if not auth.valid_token("instructor", request.cookies.get(auth.INSTRUCTOR_COOKIE)):
            raise web.HTTPForbidden(text="Instructor PIN required.")
    response = await handler(request)
    if path.startswith("/static/") or path in ("/", "/login"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def set_cookie(response, name: str, kind: str, ttl: int):
    response.set_cookie(name, auth.make_token(kind, ttl), max_age=ttl, httponly=True, samesite="Strict")


# ---------------------------------------------------------------- pages and sign-in

async def page_index(request):
    return web.FileResponse(STATIC / "index.html")


async def page_login(request):
    return web.FileResponse(STATIC / "login.html")


async def api_login(request):
    data = await body(request)
    wait = auth.locked_out()
    if wait:
        raise web.HTTPTooManyRequests(text=f"Too many wrong tries. Wait {wait} seconds.")
    if not auth.check_access_code(str(data.get("code", ""))):
        raise web.HTTPForbidden(text="That access code isn't right.")
    response = web.json_response({"ok": True})
    set_cookie(response, auth.SITE_COOKIE, "site", auth.SITE_TTL)
    return response


async def api_logout(request):
    response = web.json_response({"ok": True})
    response.del_cookie(auth.SITE_COOKIE)
    response.del_cookie(auth.INSTRUCTOR_COOKIE)
    return response


async def api_state(request):
    s = st(request)
    env_key = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    courses = s.courses.list_all()
    return web.json_response({
        "api_key_set": bool(config.get("anthropic_api_key")) or env_key,
        "typesafe_set": typesafe.configured(),
        "model": config.MODEL,
        "container_runtime": s.runtime["name"] if s.runtime else None,
        "courses": [s.course_summary(c) for c in courses],
        "review_due": len(learning.due_items(s.results.all(), courses)),
        "ask_messages": s.ask_messages,
        "busy": {"asking": s.asking, "generating": s.generating},
        "open_course_id": s.course_terminal.course_id if s.course_terminal else None,
        "instructor": {"configured": auth.pin_configured(),
                       "unlocked": auth.valid_token("instructor", request.cookies.get(auth.INSTRUCTOR_COOKIE))},
    })


async def api_settings(request):
    data = await body(request)
    for key in ("anthropic_api_key", "typesafe_api_key"):
        if isinstance(data.get(key), str):
            config.update(**{key: data[key].strip() or None})
    if isinstance(data.get("access_code"), str):
        if len(data["access_code"]) < 8:
            raise web.HTTPBadRequest(text="Use an access code of at least 8 characters.")
        auth.set_access_code(data["access_code"])
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- ask mode

async def api_ask(request):
    s = st(request)
    text = text_field(await body(request), "text")
    if s.asking:
        raise web.HTTPConflict(text="Still answering the previous question.")
    s.asking = True
    s.note_activity()
    s.ask_messages.append({"role": "user", "text": text})
    s.log("chat_user", text=text, mode="ask")
    history = list(s.ask_messages)
    reply = {"role": "assistant", "text": ""}
    s.ask_messages.append(reply)
    out = await NDJSON().open(request)

    async def on_text(chunk):
        reply["text"] += chunk
        await out.send(t="text", v=chunk)

    async def run_command(command):
        # Agentic: Claude runs read-only commands, gated by the allowlist. Each one is shown in
        # the chat so the student sees what ran, and logged for the instructor.
        allowed, output = await agent.run(command)
        marker = f"$ {command}" + ("" if allowed else "  ⚠︎ refused")
        await on_text(("\n\n" if reply["text"] else "") + marker + "\n\n")
        s.log("agent_command", command=command, output=output, allowed=allowed)
        return output

    try:
        await claude.ask_agent(history, run_command, on_text)
        s.log("chat_assistant", text=reply["text"], mode="ask")
    except claude.ClaudeError as e:
        await on_text(f"\n\n_Error: {e}_")
        await out.send(t="error", v=str(e))
    finally:
        if not reply["text"].strip():
            reply["text"] = "_(no answer)_"
        s.asking = False
    await out.send(t="done")
    return await out.close()


async def api_ask_clear(request):
    s = st(request)
    if s.asking:
        raise web.HTTPConflict(text="Still answering the previous question.")
    s.ask_messages.clear()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- terminals

async def ws_terminal(request):
    s = st(request)
    term = s.ask_terminal if request.match_info["which"] == "ask" else s.course_terminal
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 20)
    await ws.prepare(request)
    if term is None:
        await ws.send_str(json.dumps({"type": "status", "running": False, "status": "Terminal unavailable."}))
        await ws.close()
        return ws
    queue = term.attach()

    async def pump():
        while True:
            item = await queue.get()
            await (ws.send_bytes(item) if isinstance(item, bytes) else ws.send_str(item))

    pump_task = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                term.ingest_input(msg.data)
            elif msg.type == WSMsgType.TEXT:
                try:
                    obj = json.loads(msg.data)
                except ValueError:
                    continue
                if obj.get("type") == "resize" and isinstance(obj.get("rows"), int) and isinstance(obj.get("cols"), int):
                    term.resize(obj["rows"], obj["cols"])
                elif obj.get("type") == "danger":
                    term.decide_danger(bool(obj.get("run")))
    finally:
        pump_task.cancel()
        term.detach(queue)
    return ws


async def api_terminal_restart(request):
    s = st(request)
    data = await body(request)
    term = s.ask_terminal if request.match_info["which"] == "ask" else s.course_terminal
    if term is None:
        raise web.HTTPNotFound(text="No terminal to restart.")
    s.note_activity()
    await term.restart(wipe=bool(data.get("wipe")) and term.kind != "ask")
    if term.kind != "ask" and isinstance(data.get("idx"), int):
        course = s.courses.by_id(term.course_id)
        if course and 0 <= data["idx"] < len(course["lessons"]):
            seed(s, course, data["idx"])
    return web.json_response(term.info())


# ---------------------------------------------------------------- course generation

def container_guidance(s: State):
    if s.runtime is None:
        return ('No container engine is installed on this computer, so you MUST use the "host" '
                "environment and design every lesson to work without root.")
    return None


async def screened_draft(s: State, subject: str, out: NDJSON) -> dict:
    """Generates a draft and screens it for challenges the empty sandbox can't support. A
    failure is usually a one-off slip, so the first bad draft is thrown away and regenerated;
    only a second failure is reported."""
    last = {"chars": 0}

    async def on_progress(chars):
        if chars - last["chars"] >= 400:
            last["chars"] = chars
            await out.send(t="progress", chars=chars)

    first = await claude.generate_course(subject, container_guidance(s), on_progress)
    await out.send(t="phase", v="Checking the challenges can be completed…")
    if not await learning.screen(first):
        return first
    await out.send(t="phase", v="A challenge needed a file the course didn't create — regenerating…")
    last["chars"] = 0
    second = await claude.generate_course(subject, container_guidance(s), on_progress)
    failures = await learning.screen(second)
    if failures:
        named = ", ".join(f"“{f['title']}”" for f in failures)
        verb, it = ("asks", "it") if len(failures) == 1 else ("ask", "they")
        raise claude.ClaudeError(
            f"{named} {verb} the student to work on files the course never creates, so {it} can't be "
            "completed in an empty sandbox. Regenerating didn't fix it — try rewording the subject.")
    return second


async def api_generate(request):
    s = st(request)
    data = await body(request)
    subject = text_field(data, "subject", 300)
    force = bool(data.get("force"))
    if s.generating:
        raise web.HTTPConflict(text="A course is already being generated.")
    s.generating = True
    s.note_activity()
    s.log("chat_user", text=subject, mode="course")
    out = await NDJSON().open(request)
    try:
        existing = s.courses.load(subject)
        cached = bool(existing) and not force
        if cached:
            course = existing
        else:
            draft = await screened_draft(s, subject, out)
            # Regenerating keeps the previous id so progress, results and the sandbox dir stay
            # attached instead of being orphaned under an id nothing references any more.
            course = store.make_course(subject, draft, existing["id"] if existing else None)
            s.courses.save(course)
        s.log("course_generated", course, subject=subject, title=course["title"],
              environment=course["environment"], lesson_count=len(course["lessons"]), was_cached=cached)
        summary = (f"{'Loaded cached' if cached else 'Generated'} course: **{course['title']}** — "
                   f"{len(course['lessons'])} lessons.")
        s.log("chat_assistant", course, text=summary, mode="course")
        await out.send(t="done", course_id=course["id"], cached=cached, summary=summary)
    except claude.ClaudeError as e:
        await out.send(t="error", v=f"Could not generate course: {e}")
    finally:
        s.generating = False
    return await out.close()


# ---------------------------------------------------------------- course player

async def wait_for_container(term: Terminal, seconds: int = 300) -> bool:
    """The first run pulls an image, so the container may not exist for a while."""
    from ea.terminal import container_name
    for _ in range(seconds):
        if not term.running:
            return False
        code, _ = await agent.run_process(term.runtime["path"], ["exec", container_name(term.course_id), "true"])
        if code == 0:
            return True
        await asyncio.sleep(1)
    return False


def seed(s: State, course: dict, idx: int):
    """Writes the lesson's `starter_files` into the sandbox so challenges that assume a
    starting point are solvable. Runs on every lesson entry; it overwrites by path."""
    term = s.terminal_for(course["id"])
    if term is None:
        return
    files = list(course["lessons"][idx]["challenge"].get("starter_files") or [])
    if idx == len(course["lessons"]) - 1 and course.get("final_challenge"):
        files += course["final_challenge"].get("starter_files") or []
    if not files:
        return

    async def run():
        if term.kind == "container" and not await wait_for_container(term):
            return
        fs = term.fs
        for f in files:
            await fs.write(f["path"], f["content"], bool(f.get("executable")))
        term._broadcast_json({"type": "seeded"})

    if s.seed_task and not s.seed_task.done():
        s.seed_task.cancel()
    s.seed_task = asyncio.create_task(run())


async def api_course(request):
    s = st(request)
    course = s.course(request)
    term = s.terminal_for(course["id"])
    return web.json_response({"course": course, **s.course_summary(course),
                              "terminal": term.info() if term else None,
                              "terminal_error": s.course_terminal_error if not term else None})


async def api_course_open(request):
    """Opens a course at its resume point and starts (or re-attaches to) its sandbox shell."""
    s = st(request)
    course = s.course(request)
    s.note_activity()
    progress = s.progress.get(course["id"]) or {}
    idx = max(0, min(progress.get("lesson_idx", 0), len(course["lessons"]) - 1))
    term = s.terminal_for(course["id"])
    if term is None or not term.running:
        if s.course_terminal:
            await s.course_terminal.stop()
        s.course_terminal, s.course_terminal_error = None, None
        kind = "container" if course["environment"] == "container" else "host"
        if kind == "container" and s.runtime is None:
            s.course_terminal_error = ("This course needs a container engine. Install one with "
                                       "`sudo apt install podman`, restart Engineer Assistant, then reopen the course.")
        else:
            term = Terminal(kind, course["id"], s.sandbox.directory(course["id"]), s.events, s.sid,
                            runtime=s.runtime, on_activity=s.note_activity)
            try:
                await term.start()
                s.course_terminal = term
            except Exception as e:  # noqa: BLE001 — shown to the student instead of a blank pane
                term, s.course_terminal_error = None, f"Sandbox failed to start: {e}"
    s.hints.discard((course["id"], idx))
    seed(s, course, idx)
    s.log("lesson_start", course, idx, lesson_title=course["lessons"][idx]["title"])
    return web.json_response({"lesson_idx": idx, "terminal": term.info() if term else None,
                              "terminal_error": s.course_terminal_error})


async def api_course_lesson(request):
    """Moves to a lesson: records the move, saves the resume point, seeds its files."""
    s = st(request)
    course = s.course(request)
    data = await body(request)
    idx = lesson_idx(data, course)
    s.note_activity()
    prev = data.get("prev")
    if isinstance(prev, int) and 0 <= prev < len(course["lessons"]) and data.get("finished"):
        s.log("lesson_complete", course, prev, lesson_title=course["lessons"][prev]["title"], finished=True)
    if data.get("skipped") and isinstance(prev, int):
        # Recorded so the instructor can see the student moved on without passing.
        s.log("skip_used", course, prev, from_panel="challenge")
    s.progress.set(course["id"], idx, idx >= len(course["lessons"]) - 1)
    s.hints.discard((course["id"], idx))
    s.lesson_chats.pop((course["id"], idx), None)
    seed(s, course, idx)
    s.log("lesson_start", course, idx, lesson_title=course["lessons"][idx]["title"])
    return web.json_response({"ok": True})


async def api_course_exit(request):
    s = st(request)
    course = s.course(request)
    idx = lesson_idx(await body(request), course)
    if s.terminal_for(course["id"]):
        await s.course_terminal.stop()
        s.course_terminal = None
    s.progress.set(course["id"], idx, idx >= len(course["lessons"]) - 1)
    s.log("lesson_complete", course, idx, lesson_title=course["lessons"][idx]["title"], finished=False)
    return web.json_response({"ok": True})


async def api_course_check(request):
    """Verify → record → log, for both a lesson's challenge and the capstone (index = lesson count)."""
    s = st(request)
    course = s.course(request)
    idx = lesson_idx(await body(request), course, allow_final=bool(course.get("final_challenge")))
    is_final = idx == len(course["lessons"])
    challenge = course["final_challenge"] if is_final else course["lessons"][idx]["challenge"]
    title = "Final Challenge" if is_final else course["lessons"][idx]["title"]
    s.note_activity()
    term = s.terminal_for(course["id"])
    if term is None:
        return web.json_response({"passed": False, "detail": "Start the sandbox shell first."})
    command = term.last_command or ""
    s.log("challenge_attempt", course, idx, command=command)
    passed, detail = await learning.verify(challenge["verify"], term)
    hint_used = (course["id"], idx) in s.hints
    s.hints.discard((course["id"], idx))
    s.results.record(course, idx, title, passed, detail, command, hint_used)
    s.log("challenge_pass" if passed else "challenge_fail", course, idx,
          verify_type=challenge["verify"]["type"], **{"evidence" if passed else "reason": detail})
    return web.json_response({"passed": passed, "detail": detail,
                              "results": store.summarize(s.results.get(course["id"]))})


async def api_course_hint(request):
    s = st(request)
    course = s.course(request)
    idx = lesson_idx(await body(request), course)
    lesson = course["lessons"][idx]
    s.note_activity()
    s.hints.add((course["id"], idx))
    term = s.terminal_for(course["id"])
    try:
        text = await claude.hint(lesson["title"], lesson["concept_md"], lesson["challenge"]["task"],
                                 strip_ansi(term.transcript) if term else "")
    except claude.ClaudeError:
        text = learning.fallback_hint(lesson["challenge"])
    s.log("hint_used", course, idx, hint_text=text)
    return web.json_response({"hint": text})


async def api_course_explain(request):
    """Explain-back: the student says why their solution worked and Claude responds."""
    s = st(request)
    course = s.course(request)
    data = await body(request)
    idx = lesson_idx(data, course)
    answer = text_field(data, "answer", 2000)
    lesson = course["lessons"][idx]
    s.note_activity()
    try:
        feedback = await claude.review_explanation(lesson["challenge"]["task"], lesson["concept_md"], answer)
    except claude.ClaudeError as e:
        feedback = f"Couldn't check that right now: {e}"
    s.log("explain_back", course, idx, answer=answer, feedback=feedback)
    return web.json_response({"feedback": feedback})


async def api_course_error_help(request):
    """Explains the failure the student just hit, without making them leave the terminal."""
    s = st(request)
    course = s.course(request)
    idx = lesson_idx(await body(request), course)
    term = s.terminal_for(course["id"])
    if term is None or not term.last_exit:
        raise web.HTTPBadRequest(text="The last command didn't fail.")
    s.note_activity()
    lesson = course["lessons"][idx]
    try:
        text = await claude.explain_error(term.last_command or "(unknown command)", term.last_stdout[-4000:],
                                          term.last_exit, f"{lesson['title']} — {lesson['challenge']['task']}")
    except claude.ClaudeError as e:
        text = f"Couldn't explain that right now: {e}"
    return web.json_response({"text": text})


async def api_course_chat(request):
    """The lesson-scoped Ask sidebar: Claude sees the concept and the challenge."""
    s = st(request)
    course = s.course(request)
    data = await body(request)
    idx = lesson_idx(data, course)
    text = text_field(data, "text")
    lesson = course["lessons"][idx]
    s.note_activity()
    chat = s.lesson_chats.setdefault((course["id"], idx), [])
    chat.append({"role": "user", "text": text})
    history = list(chat)
    reply = {"role": "assistant", "text": ""}
    chat.append(reply)
    s.log("chat_user", course, idx, text=text, mode="ask")
    out = await NDJSON().open(request)

    async def on_text(chunk):
        reply["text"] += chunk
        await out.send(t="text", v=chunk)

    try:
        await claude.lesson_chat(
            history, f"Lesson: {lesson['title']}\nConcept: {lesson['concept_md']}\nChallenge: {lesson['challenge']['task']}",
            on_text)
        s.log("chat_assistant", course, idx, text=reply["text"], mode="ask")
    except claude.ClaudeError as e:
        await on_text(f"\n\n_Error: {e}_")
    if not reply["text"].strip():
        reply["text"] = "_(no answer)_"
    await out.send(t="done")
    return await out.close()


async def api_course_chat_get(request):
    s = st(request)
    course = s.course(request)
    try:
        idx = int(request.query.get("idx", ""))
    except ValueError:
        raise web.HTTPBadRequest(text="Bad lesson index.")
    return web.json_response({"messages": s.lesson_chats.get((course["id"], idx), [])})


async def api_course_tree(request):
    s = st(request)
    term = s.terminal_for(s.course(request)["id"])
    return web.json_response({"paths": await term.fs.list_tree() if term and term.running else []})


async def api_course_retake(request):
    """Restarts a course from the first lesson, keeping prior results as an earlier attempt.
    A retake also gets a clean workspace — otherwise the challenges are already solved."""
    s = st(request)
    course = s.course(request)
    if s.terminal_for(course["id"]):
        await s.course_terminal.stop()
        s.course_terminal = None
    s.results.start_new_attempt(course)
    s.progress.set(course["id"], 0, False)
    s.sandbox.allocate_fresh(course["id"])
    return web.json_response({"ok": True})


async def api_course_clear_lesson(request):
    s = st(request)
    course = s.course(request)
    idx = lesson_idx(await body(request), course, allow_final=True)
    current = (s.results.get(course["id"]) or {}).get("current_attempt")
    s.results.clear_lesson(course["id"], idx, current)
    return web.json_response({"results": store.summarize(s.results.get(course["id"]))})


async def purge_course(s: State, course_id: str):
    """Removes a course and everything tied to it: cached JSON, progress, results, sandbox."""
    if s.terminal_for(course_id):
        await s.course_terminal.stop()
        s.course_terminal = None
    course = s.courses.by_id(course_id)
    if course:
        s.courses.delete(course)
    s.progress.remove(course_id)
    s.results.remove(course_id)
    s.sandbox.remove(course_id)


async def api_course_delete(request):
    await purge_course(st(request), request.match_info["id"])
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- review, progress, log triage

async def api_review(request):
    s = st(request)
    return web.json_response({"items": learning.due_items(s.results.all(), s.courses.list_all())})


async def api_progress(request):
    s = st(request)
    return web.json_response({"results": [store.summarize(r) for r in s.results.all()]})


async def api_triage_paths(request):
    return web.json_response({"paths": triage.readable_paths()})


async def api_triage(request):
    s = st(request)
    data = await body(request)
    path = os.path.expanduser(text_field(data, "path", 1000))
    s.note_activity()
    try:
        result = await asyncio.to_thread(triage.scan_file, path)
    except OSError as e:
        raise web.HTTPBadRequest(text=f"Couldn't read {path}: {e.strerror or e}")
    if data.get("rank", True):
        result = await triage.rank(result)
    return web.json_response(result)


# ---------------------------------------------------------------- instructor dashboard

async def api_instructor_status(request):
    return web.json_response({"configured": auth.pin_configured(),
                              "unlocked": auth.valid_token("instructor", request.cookies.get(auth.INSTRUCTOR_COOKIE))})


def instructor_response(payload: dict):
    response = web.json_response(payload)
    set_cookie(response, auth.INSTRUCTOR_COOKIE, "instructor", auth.INSTRUCTOR_TTL)
    return response


async def api_instructor_setup(request):
    pin = str((await body(request)).get("pin", ""))
    if auth.pin_configured():
        raise web.HTTPConflict(text="A PIN is already set.")
    if not auth.valid_pin(pin):
        raise web.HTTPBadRequest(text="Use a 4–6 digit PIN.")
    return instructor_response({"recovery_code": auth.setup_pin(pin)})


async def api_instructor_unlock(request):
    pin = str((await body(request)).get("pin", ""))
    wait = auth.locked_out()
    if wait:
        raise web.HTTPTooManyRequests(text=f"Too many wrong tries. Wait {wait} seconds.")
    if not auth.verify_pin(pin):
        raise web.HTTPForbidden(text="Wrong PIN.")
    return instructor_response({"ok": True})


async def api_instructor_reset(request):
    data = await body(request)
    wait = auth.locked_out()
    if wait:
        raise web.HTTPTooManyRequests(text=f"Too many wrong tries. Wait {wait} seconds.")
    if not auth.reset_pin(str(data.get("recovery", "")), str(data.get("pin", ""))):
        raise web.HTTPForbidden(text="That recovery code or new PIN isn't valid.")
    return instructor_response({"ok": True})


async def api_instructor_lock(request):
    response = web.json_response({"ok": True})
    response.del_cookie(auth.INSTRUCTOR_COOKIE)
    return response


async def api_instructor_sessions(request):
    s = st(request)
    sessions = await asyncio.to_thread(lambda: store.sessions(s.events.read()))
    return web.json_response({"current": s.session_id,
                              "sessions": [{k: v for k, v in x.items() if k != "events"} for x in sessions]})


def find_session(s: State, sid: str) -> dict:
    session = next((x for x in store.sessions(s.events.read()) if x["id"] == sid), None)
    if not session:
        raise web.HTTPNotFound(text="No such session.")
    return session


async def api_instructor_session(request):
    session = await asyncio.to_thread(find_session, st(request), request.match_info["sid"])
    for e in session["events"]:
        e["desc"] = export.describe(e)
    return web.json_response(session)


async def api_instructor_export(request):
    session = await asyncio.to_thread(find_session, st(request), request.match_info["sid"])
    return web.Response(text=export.session_html(session), content_type="text/html", headers={
        "Content-Disposition": f'attachment; filename="session-{session["id"]}.html"'})


async def api_instructor_gradebook(request):
    s = st(request)
    known = {c["id"] for c in s.courses.list_all()}
    return web.json_response({"results": [{**store.summarize(r), "course_exists": r["course_id"] in known}
                                          for r in s.results.all()]})


async def api_instructor_delete_history(request):
    st(request).results.remove(request.match_info["id"])
    return web.json_response({"ok": True})


async def api_instructor_delete_course(request):
    await purge_course(st(request), request.match_info["id"])
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- lifecycle

async def idle_watch(app):
    """A session ends after 30 minutes without activity; the next interaction opens a fresh
    one, so a server left running overnight doesn't produce one 14-hour "session"."""
    s = app["state"]
    while True:
        await asyncio.sleep(60)
        if s.session_id and time.time() - s.last_activity >= IDLE_TIMEOUT:
            s.end_session("idle")


async def on_startup(app):
    config.ensure_dirs()
    code = auth.ensure_access_code()
    if code:
        print(f"\n  First run: the access code is  {code}\n  (also saved in {config.ACCESS_CODE_FILE})\n", flush=True)
    s = app["state"] = State()
    s.sid()
    s.ask_terminal = Terminal("ask", "ask", s.sandbox.ask_directory(), s.events, s.sid,
                              on_activity=s.note_activity)
    await s.ask_terminal.start()
    app["idle_task"] = asyncio.create_task(idle_watch(app))


async def on_cleanup(app):
    s = app["state"]
    app["idle_task"].cancel()
    for term in (s.ask_terminal, s.course_terminal):
        if term:
            await term.stop()
    s.end_session("quit")


def make_app() -> web.Application:
    app = web.Application(middlewares=[gate], client_max_size=1 << 20)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    r = app.router
    r.add_get("/", page_index)
    r.add_get("/login", page_login)
    r.add_static("/static", STATIC)
    r.add_post("/api/login", api_login)
    r.add_post("/api/logout", api_logout)
    r.add_get("/api/state", api_state)
    r.add_post("/api/settings", api_settings)
    r.add_post("/api/ask", api_ask)
    r.add_post("/api/ask/clear", api_ask_clear)
    r.add_get("/ws/term/{which:ask|course}", ws_terminal)
    r.add_post("/api/term/{which:ask|course}/restart", api_terminal_restart)
    r.add_post("/api/courses/generate", api_generate)
    r.add_get("/api/courses/{id}", api_course)
    r.add_delete("/api/courses/{id}", api_course_delete)
    for name, handler in [("open", api_course_open), ("lesson", api_course_lesson), ("exit", api_course_exit),
                          ("check", api_course_check), ("hint", api_course_hint),
                          ("explain", api_course_explain), ("error-help", api_course_error_help),
                          ("chat", api_course_chat), ("retake", api_course_retake),
                          ("clear-lesson", api_course_clear_lesson)]:
        r.add_post(f"/api/courses/{{id}}/{name}", handler)
    r.add_get("/api/courses/{id}/chat", api_course_chat_get)
    r.add_get("/api/courses/{id}/tree", api_course_tree)
    r.add_get("/api/review", api_review)
    r.add_get("/api/progress", api_progress)
    r.add_get("/api/triage/paths", api_triage_paths)
    r.add_post("/api/triage", api_triage)
    r.add_get("/api/instructor/status", api_instructor_status)
    r.add_post("/api/instructor/setup", api_instructor_setup)
    r.add_post("/api/instructor/unlock", api_instructor_unlock)
    r.add_post("/api/instructor/reset", api_instructor_reset)
    r.add_post("/api/instructor/lock", api_instructor_lock)
    r.add_get("/api/instructor/sessions", api_instructor_sessions)
    r.add_get("/api/instructor/sessions/{sid}", api_instructor_session)
    r.add_get("/api/instructor/sessions/{sid}/export", api_instructor_export)
    r.add_get("/api/instructor/gradebook", api_instructor_gradebook)
    r.add_delete("/api/instructor/courses/{id}/history", api_instructor_delete_history)
    r.add_delete("/api/instructor/courses/{id}", api_instructor_delete_course)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host=HOST, port=PORT)
