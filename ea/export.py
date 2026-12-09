"""Human-readable descriptions of logged events, and a self-contained HTML export of a session."""
import html
import time


def describe(e: dict) -> str:
    """One-liner for an event, used by both the export and the dashboard timeline."""
    p, t = e.get("payload") or {}, e["type"]
    s = lambda key, default="": str(p.get(key, default) or default)
    if t == "session_start":
        return "session started"
    if t == "session_end":
        return f"session ended ({s('reason', '?')})"
    if t in ("chat_user", "chat_assistant", "shell_stdin", "shell_stdout", "shell_stderr"):
        return s("text")
    if t == "lesson_start":
        return f"started lesson: {s('lesson_title', '?')}"
    if t == "lesson_complete":
        return f"{'finished' if p.get('finished') else 'left'} lesson: {s('lesson_title', '?')}"
    if t == "challenge_attempt":
        return f"attempt: {s('command')}"
    if t == "challenge_pass":
        return f"PASS ({s('verify_type', '?')}): {s('evidence')}"
    if t == "challenge_fail":
        return f"not yet ({s('verify_type', '?')}): {s('reason')}"
    if t == "hint_used":
        return f"hint revealed: {s('hint_text')}"
    if t == "skip_used":
        return f"skipped {s('from_panel')}"
    if t == "course_generated":
        return f"generated course: {s('title') or s('subject', '?')}"
    if t == "agent_command":
        mark = "" if p.get("allowed") else " [refused]"
        return f"agent ran{mark}: {s('command')} → {s('output')}"
    if t == "explain_back":
        return f"explained: \"{s('answer')}\" → {s('feedback')}"
    if t == "destructive_blocked":
        ran = "ran anyway" if p.get("ran_anyway") else "cancelled"
        return f"destructive command warned ({ran}): {s('command')} — {s('headline')}"
    return t


def session_html(session: dict) -> str:
    rows = []
    for e in session["events"]:
        ts = time.strftime("%H:%M:%S", time.localtime(e["ts"] / 1000))
        rows.append(f'<div class="row {html.escape(e["type"])}"><span class="ts">{ts}</span>'
                    f'<span class="type">{html.escape(e["type"])}</span><pre>{html.escape(describe(e))}</pre></div>')
    started = time.strftime("%b %d, %Y %H:%M", time.localtime(session["started_at"] / 1000))
    duration = (f"{(session['ended_at'] - session['started_at']) // 60000} min"
                if session.get("ended_at") else "—")
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Session {html.escape(session['id'])}</title>
<style>
  body {{ font: 14px system-ui, sans-serif; margin: 24px; color: #222; }}
  h1 {{ font-size: 18px; }} .meta {{ color: #666; margin-bottom: 16px; }}
  .row {{ display: grid; grid-template-columns: 70px 150px 1fr; gap: 8px; padding: 4px 0; border-top: 1px solid #eee; }}
  .ts {{ color: #999; }} .type {{ color: #555; font-weight: 600; }}
  pre {{ margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; font: 12px ui-monospace, monospace; }}
  .chat_user pre {{ color: #0a58ca; }} .chat_assistant pre {{ color: #198754; }}
  .shell_stdout pre, .shell_stdin pre {{ color: #444; }}
  .challenge_pass pre {{ color: #198754; }} .challenge_fail pre {{ color: #b02a37; }}
</style></head><body>
<h1>Engineer Assistant — Session</h1>
<div class="meta">{started} · duration {duration} · {session['chat_count']} chats ·
{session['passed']} passed / {session['failed']} failed · {session['hints']} hints</div>
{chr(10).join(rows)}
</body></html>"""
