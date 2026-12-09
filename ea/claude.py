"""Every call to Claude goes through `_send`, so model, effort, token budget, streaming and
refusal handling are set in one place."""
import anthropic

from . import config

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeError(Exception):
    pass


ASK_SYSTEM = """You are a friendly, patient tutor for a high-school STEM student who is learning Linux, system administration, and coding. \
Keep answers short and concrete: prefer concise explanations with one or two examples. \
When a command-line example is appropriate, show it in a fenced code block. \
If the student's question would be much better served by a structured, hands-on lesson, briefly say so and suggest they switch to Course Mode at the top of the page. \
Be encouraging. Never invent command-line flags or behavior; if you are unsure, say so."""

ASK_AGENT_SYSTEM = """You are a friendly, patient tutor for a high-school STEM student learning about their Linux computer (Ubuntu), plus system administration and coding. \
You can run read-only shell commands on THIS computer with the run_command tool to answer questions about the actual machine and the files on it. \
When a question depends on this computer's real state, call run_command and answer with the real value; briefly show the command you used so the student learns it.

What you can inspect: where a program lives (`which`, `whereis`, `readlink`), what a file is and what it contains (`file`, `cat`, `head`, `tail`, `wc`, `stat`, `strings`), \
directories (`ls`, `find`, `du`, `tree`), text inside files (`grep`), machine and OS facts (`lsb_release`, `uname`, `lscpu`, `lsblk`, `free`, `ps`, `df`, `uptime`, `hostnamectl`, `systemctl status`), \
networking (`ip`, `ss`, `dig`, `host`, `ping`, `resolvectl`), and the dev environment (`git` read subcommands, `dpkg -l`, `apt list/show`, `snap list`, version flags).

Asked what a script or command on this computer does, chain the tool calls: locate it with `which`, then read it with `cat` or `head`. That is usually two or three calls.

Use ONE simple command per call, with no pipes, redirection, quoting, or chaining — call the tool again for the next step instead. \
Everything runs as the student, never as root, and nothing can modify the system. \
If something needs privileges or is outside what you can run, say so plainly and give the student the exact command to run themselves — including `sudo` where that is genuinely the right tool — in the unrestricted shell sitting beside this chat. Briefly explain what it will do before they run it. \
Never suggest a destructive command as a casual aside.

If a question doesn't need this computer's state, just answer normally. Keep answers short and concrete."""

RUN_COMMAND_TOOL = {
    "name": "run_command",
    "description": "Run ONE read-only shell command on the student's Linux computer to answer a question about it. Covers locating programs (which, whereis), reading and identifying files (cat, head, file, stat, grep), listing directories (ls, find, du), machine facts (lsb_release, lscpu, free, ps, df), networking (ip, ss, dig), and the dev environment (git, dpkg, apt). Call it repeatedly to chain steps — e.g. `which foo` then `cat /path/to/foo`. One simple command per call: no pipes, redirection, quoting, or chaining. Runs as the student, never elevated; a refused command returns an explanation of what to do instead.",
    "eager_input_streaming": True,
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string", "description": "The single command to run, e.g. 'ip -br addr'."}},
        "required": ["command"],
    },
}

COURSE_SYSTEM = """You design short, hands-on lessons for a high-school STEM student learning Linux, system administration, and coding. The student works on an Ubuntu Linux computer. If the subject is specific to another operating system, teach the closest Linux equivalent and say so in the course description.

Given a subject, design a SHORT course of 3 to 5 lessons total. Every lesson must be runnable in a single bash shell environment.

Pick the environment:
- "host": a sandboxed bash shell on the student's own computer, running as an ordinary user. The home directory starts empty and is the only writable place; there is no `sudo`. Network access works. Use this for the shell itself, files and directories, permissions, text processing, pipes, scripting, git, and coding.
- "container": a disposable Ubuntu container where the student is root. Use this only when the lessons genuinely need root: installing packages with `apt`, managing users and groups, editing files under /etc, or running a server. The image is minimal — run `apt update` before installing anything, there is no systemd (`systemctl` does not work), and nothing survives a restart.

For each lesson include:
- concept_md: 100-200 word markdown explanation, with one or two short inline code examples.
- demos: 2 to 4 real commands the student should READ before trying. expected_output should be realistic and short. Break every command down in `parts`: one entry per flag, path, or argument, using the exact token as it appears in the command. A student should be able to take `tar -xzf archive.tar.gz` apart rather than memorising it.
- visual: OPTIONAL diagram. Include one when the idea is structural and a picture beats a paragraph — a directory layout (`tree`), data changing shape through a pipeline (`pipeline`), permission bits (`permissions`), or an ordered process like a DNS lookup (`flow`). Omit it when prose is genuinely clearer; a diagram that just restates the text is noise.
- practice_prompt: one short paragraph inviting the student to experiment in the shell.
- challenge: one specific task with a deterministic verify check.
- recap_md: 2-3 markdown bullets naming what the student can now do, phrased as skills rather than a summary of the text.

Whenever a challenge assumes the student already has something to work with — a file to edit, a script to fix, data to count — you MUST supply it in `starter_files`, because the sandbox starts empty. `starter_state` is only the prose description shown to the student; it creates nothing. Prefer challenges that start from a seeded file: repairing a broken script or investigating real data teaches more than creating a file from scratch.

Also emit a `final_challenge`: one capstone task that combines what the lessons covered. It uses the same shape as a lesson challenge (including `starter_files`) and is offered alongside the last lesson.

Verify types:
- exit_code: { "type":"exit_code", "exit_code": N } -- last command's exit code equals N.
- stdout_regex: { "type":"stdout_regex", "value": "regex" } -- last command's output matches regex.
- file_exists: { "type":"file_exists", "path": "~/name" } -- file exists in the sandbox.
- file_contains: { "type":"file_contains", "path":"~/name", "value":"substring" } -- file contains substring.
- llm_judge: { "type":"llm_judge", "value":"criteria" } -- open-ended. Use sparingly.

All file paths — in the task text, starter_state, starter_files, verify checks, and `visual` diagrams — MUST be relative to the student's home directory: use `~/name` or a bare `name`. NEVER use an absolute path like `/home/...` or `/Users/...`; the sandbox HOME is a directory whose real location varies per student and per course.

This applies to `expected_output` too. The student reads a demo's output as a prediction to check against their own screen, so inventing a home path teaches them that the lesson and their machine disagree. When a command genuinely prints an absolute path (`pwd`, `wc -l ~/file`), write the output using `~` — for example `expected_output` for `pwd` should be `~`, not `/home/student`. Never write a made-up username.

Aim for deterministic verifications (exit_code, file_exists, file_contains) wherever possible.
Emit the course by calling the emit_course tool exactly once. Do not include any prose outside the tool call."""

VERIFY_TYPES = ["exit_code", "stdout_regex", "file_exists", "file_contains", "llm_judge"]
VISUAL_TYPES = ["tree", "pipeline", "permissions", "flow"]
ENVIRONMENTS = ["host", "container"]


def _course_schema() -> dict:
    verify = {"type": "object", "properties": {
        "type": {"type": "string", "enum": VERIFY_TYPES}, "value": {"type": "string"},
        "path": {"type": "string"}, "exit_code": {"type": "integer"}}, "required": ["type"]}
    starter_file = {"type": "object", "properties": {
        "path": {"type": "string", "description": "Home-relative path, e.g. `~/data.txt` or `data.txt`."},
        "content": {"type": "string", "description": "Exact file contents to write."},
        "executable": {"type": "boolean", "description": "True for scripts the student runs."}},
        "required": ["path", "content"]}
    challenge = {"type": "object", "properties": {
        "task": {"type": "string"}, "starter_state": {"type": "string"},
        "starter_files": {"type": "array", "items": starter_file}, "verify": verify},
        "required": ["task", "verify"]}
    visual = {
        "type": "object",
        "description": "An optional diagram rendered beside the concept. Use one when the idea is structural — a directory layout, data flowing through a pipeline, permission bits, an ordered process — and omit it when prose is clearer.",
        "properties": {
            "type": {"type": "string", "enum": VISUAL_TYPES},
            "caption": {"type": "string", "description": "One line explaining what the diagram shows."},
            "items": {"type": "array", "items": {"type": "string"},
                      "description": "For `tree`: paths like `project/src/main.c`, directories ending in `/`. For `flow`: ordered step labels."},
            "stages": {"type": "array",
                       "description": "For `pipeline`: one entry per stage of a command like `cat f | grep x | wc -l`.",
                       "items": {"type": "object", "properties": {
                           "command": {"type": "string", "description": "Just this stage, e.g. `grep x`."},
                           "output": {"type": "string", "description": "What this stage emits, so the student sees the data change shape."},
                           "note": {"type": "string"}}, "required": ["command"]}},
            "mode": {"type": "string", "description": "For `permissions`: a mode like `rwxr-xr--` or `754`."},
            "path": {"type": "string", "description": "For `permissions`: the file the mode belongs to."}},
        "required": ["type"]}
    demo = {"type": "object", "properties": {
        "command": {"type": "string"}, "expected_output": {"type": "string"}, "explanation": {"type": "string"},
        "parts": {"type": "array",
                  "description": "Token-by-token breakdown of `command`, so the student can take it apart in place.",
                  "items": {"type": "object", "properties": {
                      "token": {"type": "string", "description": "An exact whitespace-separated token from the command, e.g. `-l` or `~/notes`."},
                      "meaning": {"type": "string", "description": "What that token does, in one short sentence."}},
                      "required": ["token", "meaning"]}}},
        "required": ["command", "expected_output", "explanation", "parts"]}
    lesson = {"type": "object", "properties": {
        "title": {"type": "string"}, "concept_md": {"type": "string"}, "visual": visual,
        "demos": {"type": "array", "items": demo}, "practice_prompt": {"type": "string"},
        "challenge": challenge,
        "recap_md": {"type": "string", "description": "2-3 markdown bullets naming what the student should now be able to do."}},
        "required": ["title", "concept_md", "demos", "practice_prompt", "challenge", "recap_md"]}
    return {"type": "object", "properties": {
        "title": {"type": "string"}, "description": {"type": "string"},
        "estimated_minutes": {"type": "integer"},
        "environment": {"type": "string", "enum": ENVIRONMENTS},
        "prerequisites": {"type": "array", "items": {"type": "string"}},
        "lessons": {"type": "array", "items": lesson, "minItems": 3, "maxItems": 5},
        "final_challenge": challenge},
        "required": ["title", "description", "estimated_minutes", "environment", "prerequisites",
                     "lessons", "final_challenge"]}


EMIT_COURSE_TOOL = {
    "name": "emit_course",
    "description": "Emit a structured course design for the requested subject.",
    "eager_input_streaming": True,
    "input_schema": _course_schema(),
}


# ---------------------------------------------------------------- validation

def _challenge_problem(c, where: str):
    if not isinstance(c, dict) or not isinstance(c.get("task"), str):
        return f"{where} has no task"
    v = c.get("verify")
    if not isinstance(v, dict) or v.get("type") not in VERIFY_TYPES:
        return f"{where} has no usable verify check"
    for f in c.get("starter_files") or []:
        if not (isinstance(f, dict) and isinstance(f.get("path"), str) and isinstance(f.get("content"), str)):
            return f"{where} has a malformed starter file"
    return None


def draft_problem(d) -> str:
    """Why a generated draft can't be used, or None when it is well-formed. Tool input is
    streamed without server-side validation, so the shape has to be checked here."""
    if not isinstance(d, dict):
        return "the course was not an object"
    for key in ("title", "description"):
        if not isinstance(d.get(key), str) or not d[key].strip():
            return f"missing `{key}`"
    if d.get("environment") not in ENVIRONMENTS:
        return "missing or unknown `environment`"
    if not isinstance(d.get("estimated_minutes"), int):
        return "missing `estimated_minutes`"
    if not isinstance(d.get("prerequisites"), list):
        return "missing `prerequisites`"
    lessons = d.get("lessons")
    if not isinstance(lessons, list) or not 1 <= len(lessons) <= 8:
        return "missing `lessons`"
    for i, lesson in enumerate(lessons):
        where = f"lesson {i + 1}"
        if not isinstance(lesson, dict):
            return f"{where} is malformed"
        for key in ("title", "concept_md", "practice_prompt"):
            if not isinstance(lesson.get(key), str):
                return f"{where} is missing `{key}`"
        if not isinstance(lesson.get("demos"), list):
            return f"{where} is missing `demos`"
        for demo in lesson["demos"]:
            if not (isinstance(demo, dict) and isinstance(demo.get("command"), str)):
                return f"{where} has a malformed demo"
        problem = _challenge_problem(lesson.get("challenge"), f"{where}'s challenge")
        if problem:
            return problem
    if d.get("final_challenge") is not None:
        return _challenge_problem(d["final_challenge"], "the final challenge")
    return None


# ---------------------------------------------------------------- transport

def _client():
    key = config.get("anthropic_api_key")
    try:
        # With no stored key the SDK resolves credentials itself (ANTHROPIC_API_KEY, or an
        # `ant auth login` profile).
        return anthropic.AsyncAnthropic(api_key=key) if key else anthropic.AsyncAnthropic()
    except Exception as e:  # noqa: BLE001 — the SDK raises a plain error when it finds no credentials
        raise ClaudeError("Anthropic API key is not set. Open Settings.") from e


async def _send(system: str, messages: list, max_tokens: int, effort: str, tools=None,
                on_text=None, on_tool_json=None):
    """The single place a request is sent. Streaming everywhere: thinking is always on for
    this model and counts against max_tokens, so the budgets are large enough that a
    non-streamed request would risk an HTTP timeout."""
    kwargs = dict(model=config.MODEL, max_tokens=max_tokens, system=system, messages=messages,
                  output_config={"effort": effort},
                  # If the model declines on policy grounds, the API re-runs the request on a
                  # fallback model inside the same call instead of just stopping.
                  betas=[FALLBACK_BETA], fallbacks="default")
    if tools:
        kwargs["tools"] = tools
    try:
        async with _client().beta.messages.stream(**kwargs) as stream:
            async for event in stream:
                if event.type == "text" and on_text:
                    await on_text(event.text)
                elif event.type == "input_json" and on_tool_json:
                    await on_tool_json(event.partial_json)
            message = await stream.get_final_message()
    except anthropic.AuthenticationError as e:
        raise ClaudeError("The Anthropic API key was rejected. Check it in Settings.") from e
    except anthropic.PermissionDeniedError as e:
        raise ClaudeError(f"The API key isn't allowed to do this: {e.message}") from e
    except anthropic.RateLimitError as e:
        raise ClaudeError("Claude is rate-limited right now. Wait a moment and try again.") from e
    except anthropic.APIStatusError as e:
        raise ClaudeError(f"Claude API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise ClaudeError("Couldn't reach the Claude API. Check the internet connection.") from e
    except TypeError as e:
        # The SDK raises this when it can find no credentials at request time.
        if "authentication" not in str(e):
            raise
        raise ClaudeError("Anthropic API key is not set. Open Settings.") from e
    # A refusal is an HTTP 200 with empty or partial content; surfacing it as an answer would
    # show the student a truncated reply with no explanation.
    if message.stop_reason == "refusal":
        category = getattr(message.stop_details, "category", None) if message.stop_details else None
        topic = f" ({category})" if category else ""
        raise ClaudeError(f"Claude declined this request{topic}. Try rephrasing it, or pick a different subject.")
    return message


def _text(message) -> str:
    return "".join(b.text for b in message.content if b.type == "text")


async def _complete(system: str, user: str, effort: str, max_tokens: int = 2048) -> str:
    """One system + user turn in, trimmed text out — the shape every non-agentic helper needs."""
    text = _text(await _send(system, [{"role": "user", "content": user}], max_tokens, effort)).strip()
    if not text:
        raise ClaudeError("Claude returned an empty response.")
    return text


# ---------------------------------------------------------------- ask mode

async def ask_agent(history: list, run_command, on_text, max_iterations: int = 8):
    """Ask Mode agent: runs the tool-use loop, executing each requested command via
    `run_command` (which the caller gates through the read-only allowlist), until Claude
    produces a final answer."""
    messages = [{"role": m["role"], "content": m["text"]} for m in history]
    for _ in range(max_iterations):
        message = await _send(ASK_AGENT_SYSTEM, messages, 8192, "low", tools=[RUN_COMMAND_TOOL], on_text=on_text)
        # Echo the assistant turn back verbatim — thinking blocks included, unchanged.
        messages.append({"role": "assistant", "content": message.content})
        if message.stop_reason != "tool_use":
            return
        results = []
        for block in message.content:
            if block.type != "tool_use":
                continue
            command = block.input.get("command") if isinstance(block.input, dict) else None
            if isinstance(command, str):
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": await run_command(command)})
            else:
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                "content": "Invalid input: `command` must be a string."})
        messages.append({"role": "user", "content": results})
    await on_text("\n\nI ran several commands but couldn't wrap up — try asking a bit more specifically.")


async def lesson_chat(history: list, context: str, on_text):
    system = ASK_SYSTEM + "\n\nThe student is currently in a lesson. Use this context when relevant:\n" + context
    messages = [{"role": m["role"], "content": m["text"]} for m in history]
    await _send(system, messages, 8192, "low", on_text=on_text)


# ---------------------------------------------------------------- course mode

async def generate_course(subject: str, guidance: str = None, on_progress=None) -> dict:
    """Asks Claude for a course draft via the emit_course tool and checks its shape."""
    seen = {"chars": 0}

    async def on_json(fragment: str):
        seen["chars"] += len(fragment)
        if on_progress:
            await on_progress(seen["chars"])

    message = await _send(
        COURSE_SYSTEM + (f"\n\n{guidance}" if guidance else ""),
        [{"role": "user", "content": f"Design a course on: {subject}\n\nRespond by calling the emit_course tool."}],
        # A 3–5 lesson course is a large tool input; give it ample headroom.
        32000, "high", tools=[EMIT_COURSE_TOOL], on_tool_json=on_json)
    block = next((b for b in message.content if b.type == "tool_use" and b.name == "emit_course"), None)
    if block is None:
        raise ClaudeError("Claude did not return a course. Try again, or reword the subject.")
    if message.stop_reason == "max_tokens":
        raise ClaudeError("The course response was cut off at the output-token limit. Try regenerating or a narrower subject.")
    problem = draft_problem(block.input)
    if problem:
        raise ClaudeError(f"The generated course did not match the expected shape ({problem}). Try regenerating.")
    return block.input


async def judge(criteria: str, transcript: str):
    """Grades an open-ended challenge from a shell transcript. Returns (passed, reason)."""
    text = await _complete(
        "You grade a high-school student's shell exercise. Given success criteria and a transcript of "
        "their session, decide whether they met the criteria. Reply with exactly one line, either "
        "\"PASS: <short reason>\" or \"FAIL: <short reason>\". Be lenient about style, strict about whether "
        "the goal was actually achieved.",
        f"Success criteria:\n{criteria}\n\nTranscript:\n{transcript}", "medium")
    return text.upper().startswith("PASS"), text


async def hint(lesson_title: str, concept: str, task: str, transcript: str) -> str:
    return await _complete(
        "You are a patient tutor for a high-school student stuck on a shell challenge. Give ONE short, "
        "encouraging hint (1–2 sentences) that nudges them toward the next step. Do NOT give the full "
        "command or the complete answer — point at the idea or the tool to try.",
        f"Lesson: {lesson_title}\nConcept: {concept}\nChallenge: {task}\n\n"
        f"What the student has done so far in the shell:\n{transcript or '(nothing yet)'}", "low")


async def review_explanation(task: str, concept: str, answer: str) -> str:
    """Responds to the student's own explanation of why their solution worked. Passing a
    challenge proves the command ran; saying why is what turns that into understanding."""
    return await _complete(
        "A high-school student just passed a shell challenge and is explaining, in their own words, "
        "why their solution worked. Reply in 2-3 sentences, speaking directly to them. Start by "
        "confirming the part they got right — be specific about what, not just \"good job\". Then, if "
        "something is missing or wrong, name that one thing plainly and correct it. If their "
        "explanation is sound, say so and add one detail that deepens it. Never be sarcastic or "
        "discouraging, and never pad with praise they didn't earn.",
        f"Challenge: {task}\nConcept taught: {concept}\n\nThe student's explanation:\n{answer}", "low")


async def explain_error(command: str, output: str, exit_code, lesson_context: str = None) -> str:
    """Explains a shell error the student just hit. A failed command is the most teachable
    moment there is, and it happens while attention is already on the problem."""
    prefix = f"They are working on: {lesson_context}\n\n" if lesson_context else ""
    return await _complete(
        "A high-school student's shell command just failed. In 2-4 sentences: say what the error "
        "actually means in plain language, why it happened here, and what to try next. Point at the "
        "fix rather than handing over a finished command — they are mid-challenge and should make "
        "the correction themselves. If the error is a common one, name it so they recognise it next time.",
        f"{prefix}Command: {command}\nExit code: {exit_code if exit_code is not None else 'unknown'}\n"
        f"Output:\n{output or '(no output)'}", "low")
