"""Narrows a log down to the handful of things worth a person's attention.

Two stages, and the split is the point. Tier 0 is ordinary code — a pattern match and a
deduplication — and does the volume reduction for free, offline. Tier 1 sends only the
survivors to a model, which decides which of them actually matters.
"""
import os
import re

from . import typesafe

MAX_PROBLEMS = 255              # the model accepts at most 255 options in one ranking question
MAX_BYTES = 8 * 1024 * 1024     # only the tail of a very large log is read

SUGGESTED_PATHS = ["/var/log/syslog", "/var/log/auth.log", "/var/log/kern.log", "/var/log/dpkg.log",
                   "/var/log/apt/history.log", "/var/log/boot.log", "/var/log/dmesg",
                   "/var/log/cloud-init.log", "/var/log/unattended-upgrades/unattended-upgrades.log"]

# Matching is on *problem* wording, not topic words: keying on `thermal` would match every
# "thermal pressure nominal", which is the machine reporting that it is fine. Order matters:
# security and crash are checked before the broad `failure` vocabulary, which would swallow them.
CATEGORIES = [
    ("security", r"\b(unauthoriz\w*|authentication (fail\w*|error)|invalid user|failed password|new (user|group|account)|accepted (password|publickey|incoming connection)|session opened for user|sudo:|privilege escalation|\[UFW BLOCK\]|firewall blocked)"),
    ("crash", r"\b(panic|crashed|abort(ed)?|segfault|bad address|killed|terminated unexpectedly|hung|stalled|timed out|unresponsive|watchdog|core dumped|oops)\b"),
    ("resource", r"\b(ENOSPC|ENOMEM|out of (memory|space|disk)|oom-kill\w*|no (free )?space|exhausted|0 bytes|disk full|quota exceeded|thermal (pressure )?(critical|serious|heavy)|temperature above threshold)\b"),
    ("failure", r"\b(fail(s|ed|ure)?|error|denied|refused|unable to|cannot|couldn't|invalid|rejected|not (found|permitted|enough))\b"),
]
_COMPILED = [(name, re.compile(pattern, re.I)) for name, pattern in CATEGORIES]

_NORMALIZERS = [(re.compile(p), t) for p, t in [
    (r"^\w{3}\s+\d+\s[\d:]+", ""),                      # syslog timestamp
    (r"\d{4}-\d{2}-\d{2}[ T][\d:.,+-]+", ""),            # iso timestamp
    (r"\[\s*\d+\.\d+\]", "[]"),                          # kernel uptime stamp
    (r"\[\d+\]", "[]"),                                  # pids
    (r"\b0x[0-9a-fA-F]+\b", "0xX"),                      # hex addresses
    (r"\b[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}\b", "UUID"),
    (r"/[^\s\"']{4,}", "PATH"),
    (r"\b\d+\b", "N"),
    (r"\s+", " "),
]]


def readable_paths() -> list:
    return [p for p in SUGGESTED_PATHS if os.access(p, os.R_OK)]


def category(line: str):
    if not line:
        return None
    for name, regex in _COMPILED:
        if regex.search(line):
            return name
    return None


def signature(line: str) -> str:
    """Reduces a line to its shape, so the same problem reported a thousand times with
    different timestamps, pids and paths collapses to one entry."""
    for regex, template in _NORMALIZERS:
        line = regex.sub(template, line)
    return line.strip()[:160]


def scan(text: str, path: str) -> dict:
    """Tier 0. Returns the distinct problems in a log, most recent first. The unit is the
    distinct problem rather than the line: thousands of matching lines teach nothing, a
    hundred problems each with a count is the actual skill."""
    lines = text.split("\n")
    found = {}
    matched = 0
    for idx, line in enumerate(lines):
        cat = category(line)
        if not cat:
            continue
        matched += 1
        key = signature(line)
        entry = found.setdefault(key, {"signature": key, "example": line, "occurrences": 0, "category": cat})
        entry["occurrences"] += 1
        entry["last_line"] = idx + 1
    # Recency rather than frequency: what a person is asking about is usually what just
    # happened, and a rare problem is exactly what frequency ordering would hide.
    problems = sorted(found.values(), key=lambda p: p["last_line"], reverse=True)[:MAX_PROBLEMS]
    for i, p in enumerate(problems):
        p.update(id=i, weight=0.0)
    return {"path": path, "total_lines": len(lines), "matched_lines": matched, "problems": problems,
            "read_truncated": False, "ranked": False, "seriousness": None,
            "truncated": len(found) > MAX_PROBLEMS}


def scan_file(path: str) -> dict:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > MAX_BYTES:
            f.seek(size - MAX_BYTES)
        data = f.read(MAX_BYTES)
    result = scan(data.decode("utf-8", "replace"), path)
    # Shown, not hidden: `last_line` is then a position within the tail, not the whole file.
    result["read_truncated"] = size > MAX_BYTES
    return result


def apply_ranking(nouls: dict, probabilities: dict, result: dict) -> dict:
    if not probabilities:
        return result
    for p in result["problems"]:
        p["weight"] = float(probabilities.get(f"P{p['id']}", 0))
    problems = sorted(result["problems"], key=lambda p: (p["weight"], p["last_line"]), reverse=True)
    return {**result, "problems": problems, "ranked": True, "seriousness": nouls.get("serious")}


async def rank(result: dict) -> dict:
    """Tier 1. Sends only the deduplicated survivors and re-orders them by what the model
    thinks matters. Returns the Tier 0 result untouched when there's no key, no network, or a
    bad response — a pattern-matched, deduplicated list is already useful on its own."""
    if not typesafe.configured() or not result["problems"]:
        return result
    state = {"log_file": result["path"], "machine": "a student's Linux computer",
             "distinct_problems": [{"id": f"P{p['id']}", "times_seen": p["occurrences"],
                                    "example_line": p["example"][:200]} for p in result["problems"]]}
    try:
        answers = await typesafe.ask(
            state,
            nouls=[{"id": "serious",
                    "instructions": "Do these log problems include anything that actually threatens this machine's health, data, or security?",
                    "true": "Yes, at least one is a real problem worth acting on.",
                    "false": "No, these are routine application-level noise that can safely be ignored."}],
            choices=[{"id": "worst",
                      "instructions": "Which of these distinct log problems most deserves a system administrator's attention? Answer with its id.",
                      "options": {f"P{p['id']}": "This problem." for p in result["problems"]}}])
    except typesafe.TypeSafeError:
        return result
    return apply_ranking(answers["nouls"], answers["choices"].get("worst", {}), result)
