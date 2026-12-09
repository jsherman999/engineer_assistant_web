"""Paths, the config file, and small JSON helpers shared by every module."""
import json
import os
import tempfile
import time
from pathlib import Path

DATA_DIR = Path(os.environ.get("EA_DATA_DIR") or Path.home() / ".local/share/engineer-assistant")
# Sandbox working dirs are short, home-relative paths so the shell prompt stays readable.
STUDENTS_DIR = Path(os.environ.get("EA_STUDENTS_DIR") or Path.home() / "students")
COURSES_DIR = DATA_DIR / "courses"
EVENTS_FILE = DATA_DIR / "events.jsonl"
PROGRESS_FILE = DATA_DIR / "progress.json"
RESULTS_FILE = DATA_DIR / "results.json"
STUDENTS_FILE = DATA_DIR / "students.json"
CONFIG_FILE = DATA_DIR / "config.json"
ACCESS_CODE_FILE = DATA_DIR / "access-code.txt"

MODEL = os.environ.get("EA_MODEL", "claude-opus-5-5")
CONTAINER_IMAGE = "docker.io/library/ubuntu:latest"


def ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)  # holds the API key and the event log
    COURSES_DIR.mkdir(exist_ok=True)
    STUDENTS_DIR.mkdir(parents=True, exist_ok=True)


def now_ms() -> int:
    return int(time.time() * 1000)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, obj, mode: int = 0o600):
    """Atomic write: a crash mid-save must not leave a half-written gradebook."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def get(key: str, default=None):
    return read_json(CONFIG_FILE, {}).get(key, default)


def update(**values):
    cfg = read_json(CONFIG_FILE, {})
    for k, v in values.items():
        if v is None:
            cfg.pop(k, None)
        else:
            cfg[k] = v
    write_json(CONFIG_FILE, cfg)
