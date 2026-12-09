"""Matches shell lines that destroy data or wedge the machine, with the explanation shown
before they run. A teaching moment first and a safety net second: the student is told what
the command would do, then chooses. Ask mode is an unsandboxed shell in the real home
directory, so this is all that stands between a typo and a lost Documents folder."""
import re

_RULES = [
    (r"\brm\s+.*[*?]",
     "This deletes every file matching a wildcard.",
     "The shell expands `*` before `rm` ever sees it, so `rm *.txt` becomes `rm a.txt b.txt c.txt`. Run `ls` with the same pattern first to see exactly what will be removed."),
    (r"\bdd\b.*\bof=/dev/",
     "This writes raw bytes straight onto a device.",
     "`dd of=/dev/...` bypasses the filesystem and overwrites a disk directly. Aimed at the wrong device it destroys a drive's contents instantly — this is why it's nicknamed 'disk destroyer'."),
    (r":\(\)\s*\{.*\|.*&.*\}\s*;?\s*:",
     "This is a fork bomb.",
     "This defines a function that calls itself twice forever. Each copy spawns two more until the machine runs out of processes and stops responding. It's a classic demonstration of why resource limits exist."),
    (r"\bmkfs(\.[a-z0-9]+)?\b",
     "This formats a filesystem.",
     "`mkfs` creates a brand-new empty filesystem on a device, erasing whatever was there. It's how you prepare a fresh disk — never how you fix a full one."),
    (r"\bchmod\s+(-[a-zA-Z]+\s+)*777\b",
     "This makes files writable by everyone.",
     "`777` grants read, write, and execute to every user on the machine. It makes permission errors disappear by removing the protection entirely. Fix the owner or the specific bit you need instead — usually `chmod +x` or `chown`."),
    (r"\bcurl\b[^|]*\|\s*(sudo\s+)?(ba)?sh\b",
     "This runs code from the internet without reading it.",
     "`curl … | sh` downloads a script and executes it immediately, with your permissions. You never see what it does. Download it to a file, read it, then run it."),
    (r">\s*/dev/(sd|disk|nvme)",
     "This redirects output onto a raw disk device.",
     "Redirecting into `/dev/sd…` overwrites the drive's raw bytes, not a file on it. The filesystem on that device will be corrupted."),
]
_COMPILED = [(re.compile(p, re.I), h, e) for p, h, e in _RULES]


def _recursive_force_delete(line: str):
    """`rm` needs flag parsing, not a regex: the danger is recursive *and* force together,
    which can arrive as `-rf`, `-fr`, or `-r -f` in any order."""
    tokens = line.split()
    if "rm" not in tokens:
        return None
    flags = "".join(t[1:] for t in tokens if t.startswith("-") and not t.startswith("--"))
    if ("r" in flags or "R" in flags) and "f" in flags:
        return {
            "command": line,
            "headline": "This deletes a whole directory tree, permanently.",
            "explanation": "`rm -rf` removes a folder and everything inside it without asking and without a Trash. There is no undo. Check the path very carefully — a stray space (`rm -rf / home/me`) deletes far more than you meant.",
        }
    return None


def evaluate(line: str):
    """Returns {command, headline, explanation} for a dangerous line, or None when it's ordinary."""
    line = line.strip()
    if not line:
        return None
    danger = _recursive_force_delete(line)
    if danger:
        return danger
    for regex, headline, explanation in _COMPILED:
        if regex.search(line):
            return {"command": line, "headline": headline, "explanation": explanation}
    return None
