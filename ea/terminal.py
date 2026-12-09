"""A PTY-backed shell that lives on the server and is mirrored into the browser.

Three kinds, one class:
  ask        an unrestricted bash in the student's real home (a real terminal for this machine)
  host       a course shell under bubblewrap: the system is read-only, only the course's
             directory is writable, network allowed
  container  a course shell as root inside a disposable Ubuntu container (podman or docker)

It tees I/O into the event log and tracks the last command, its exit code and its output,
which is what challenge verification reads.
"""
import asyncio
import base64
import fcntl
import json
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import termios
from pathlib import Path

from . import config, guard
from .agent import run_process
from .sandboxfs import ContainerFS, HostFS
from .tee import ShellTeeParser

TRANSCRIPT_CAP = 20_000
SCROLLBACK_CAP = 200_000
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]|\r")

# Shell integration. PROMPT_COMMAND reports the exit code of the command that just finished;
# the DEBUG trap reports the command line about to run. The trap fires before *every* simple
# command, so it is armed once per prompt and reads the full line from history rather than
# $BASH_COMMAND — otherwise `a | b` or `a; b` would report only one piece.
BASHRC = r"""
__ea_armed=
__ea_pre() {
  [ -n "$__ea_armed" ] || return 0
  case "$BASH_COMMAND" in __ea_*) return 0 ;; esac
  __ea_armed=
  printf '\001EAC:%s\001' "$(HISTTIMEFORMAT= builtin history 1 | sed '1s/^ *[0-9]*[* ]*//')"
}
__ea_post() { local ec=$?; printf '\001EAX:%d\001' "$ec"; __ea_armed=1; return $ec; }
trap '__ea_pre' DEBUG
PROMPT_COMMAND=__ea_post
"""


def strip_ansi(text: str) -> str:
    return ANSI.sub("", text)


def detect_runtime():
    """A container engine for courses that need root. Podman first: it runs rootless."""
    for name in ("podman", "docker"):
        path = shutil.which(name, path=PATH)
        if path:
            return {"name": name, "path": path}
    return None


def container_name(course_id: str) -> str:
    return "ea-" + course_id.lower()


class Terminal:
    def __init__(self, kind: str, course_id: str, workdir: Path, events, session_id, runtime=None,
                 on_activity=None):
        self.kind = kind                      # "ask" | "host" | "container"
        self.course_id = course_id
        self.workdir = Path(workdir)
        self.events = events
        self.session_id = session_id          # callable: the current session id
        self.runtime = runtime
        self.on_activity = on_activity or (lambda: None)
        self.clients = set()
        self.proc = None
        self.master = None
        self.running = False
        self.status = ""
        self.size = (24, 80)
        self._reset_state()

    def _reset_state(self):
        self.parser = ShellTeeParser()
        self.last_exit = None
        self.last_stdout = ""
        self.last_command = None
        self.transcript = ""
        self.scrollback = bytearray()
        self.completed = 0
        self.line = ""
        self.pending_danger = None
        self._started_seen = False

    # ------------------------------------------------------------ identity

    @property
    def home(self) -> str:
        """What `pwd` prints at the start — used to correct home paths a course invents."""
        if self.kind == "ask":
            return str(Path.home())
        return "/root" if self.kind == "container" else str(self.workdir)

    @property
    def fs(self):
        if self.kind == "container":
            return ContainerFS(self.runtime["path"], container_name(self.course_id))
        return HostFS(self.workdir)

    def info(self) -> dict:
        return {"running": self.running, "status": self.status, "kind": self.kind,
                "home": self.home, "last_exit": self.last_exit, "last_command": self.last_command}

    # ------------------------------------------------------------ lifecycle

    def _argv_env_cwd(self):
        label = self.workdir.name
        rc = self.workdir / ".ea_bashrc"
        env = {"PATH": PATH, "TERM": "xterm-256color", "LANG": "C.UTF-8", "SHELL": "/bin/bash"}
        if self.kind == "ask":
            home = str(Path.home())
            rc.write_text(f"PS1='\\w \\$ '\nHISTFILE={self.workdir}/.bash_history\n" + BASHRC)
            env.update(HOME=home, USER=os.environ.get("USER", ""), PATH=f"{home}/.local/bin:{PATH}")
            self.status = "Full shell — this computer, unrestricted (network and installs allowed)."
            return ["/bin/bash", "--rcfile", str(rc), "-i"], env, home
        if self.kind == "host":
            wd = str(self.workdir)
            rc.write_text(f"PS1='{label}:\\w\\$ '\n" + BASHRC)
            env.update(HOME=wd, USER=os.environ.get("USER", "student"))
            argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                    "--tmpfs", "/tmp",
                    # Hide this app's data (API key, gradebook) and the session bus, which would
                    # otherwise be a way to start processes outside the sandbox.
                    "--tmpfs", str(config.DATA_DIR), "--tmpfs", f"/run/user/{os.getuid()}",
                    "--bind", wd, wd, "--unshare-pid", "--die-with-parent", "--chdir", wd,
                    "--", "/bin/bash", "--rcfile", str(rc), "-i"]
            self.status = f"Sandboxed bash — writes confined to {label}/; network allowed."
            return argv, env, wd
        # container: the rc file travels as base64 so quoting survives the `bash -c` round-trip.
        rc_text = f"PS1='{label}:\\w\\$ '\n" + BASHRC
        b64 = base64.b64encode(rc_text.encode()).decode()
        bootstrap = f"printf %s {b64} | base64 -d > /root/.bashrc; exec bash -i"
        env.update(HOME=str(Path.home()), XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        argv = [self.runtime["path"], "run", "--rm", "-it", "--name", container_name(self.course_id),
                "--hostname", label, "-w", "/root", config.CONTAINER_IMAGE, "bash", "-c", bootstrap]
        self.status = (f"{self.runtime['name']}: Ubuntu container, you are root. "
                       "The first run downloads the image, which can take a minute.")
        return argv, env, None

    async def start(self):
        if self.running:
            return
        self.workdir.mkdir(parents=True, exist_ok=True)
        if self.kind == "container":
            if not self.runtime:
                raise RuntimeError("No container engine is installed for this course.")
            # Clear any container a previous run left behind so `run --name` doesn't collide.
            await run_process(self.runtime["path"], ["rm", "-f", container_name(self.course_id)], timeout=30)
        argv, env, cwd = self._argv_env_cwd()
        master, slave = pty.openpty()
        self._set_size(master, *self.size)
        try:
            self.proc = subprocess.Popen(
                argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                start_new_session=True,
                # Make the PTY the shell's controlling terminal so Ctrl-C and job control work.
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        finally:
            os.close(slave)
        self.master = master
        self.running = True
        asyncio.get_running_loop().add_reader(master, self._on_readable)
        self._broadcast_json({"type": "status", **self.info()})

    def _teardown(self):
        if self.master is not None:
            try:
                asyncio.get_running_loop().remove_reader(self.master)
            except (RuntimeError, ValueError):
                pass
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGHUP)
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if self.proc:
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None
        self.running = False

    async def stop(self):
        self._teardown()
        if self.kind == "container" and self.runtime:
            await run_process(self.runtime["path"], ["rm", "-f", container_name(self.course_id)], timeout=30)
        self.status = "Shell stopped."
        self._broadcast_json({"type": "status", **self.info()})

    async def restart(self, wipe: bool = False):
        """Restarts the shell. With `wipe`, a course sandbox is emptied first (a container is
        always fresh, since it is removed on stop)."""
        await self.stop()
        if wipe and self.kind == "host":
            for item in self.workdir.iterdir():
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
        self._reset_state()
        self._broadcast_json({"type": "reset"})
        try:
            await self.start()
        except Exception as e:  # noqa: BLE001 — surfaced to the student in the status bar
            self.status = f"Restart failed: {e}"
            self._broadcast_json({"type": "status", **self.info()})

    # ------------------------------------------------------------ output

    def _on_readable(self):
        try:
            data = os.read(self.master, 65536)
        except OSError:
            data = b""
        if not data:
            self._teardown()
            self.status = "Shell exited."
            self._broadcast_json({"type": "status", **self.info()})
            return
        display, events = self.parser.consume(data)
        if display:
            self.transcript = (self.transcript + display.decode("utf-8", "replace"))[-TRANSCRIPT_CAP:]
            self.scrollback += display
            if len(self.scrollback) > SCROLLBACK_CAP:
                del self.scrollback[:len(self.scrollback) - SCROLLBACK_CAP]
            self._log("shell_stdout", display)
            for q in self.clients:
                q.put_nowait(display)
        for event in events:
            if event[0] == "started":
                self.last_command = event[1]
                self._started_seen = True
            elif self._started_seen:
                # Only a command that actually started counts: pressing Return on an empty
                # line redraws the prompt but must not overwrite the last command's result.
                self._started_seen = False
                self.last_exit, self.last_stdout = event[1], strip_ansi(event[2]).strip("\n")
                self.completed += 1
                self._broadcast_json({"type": "cmd", "exit": self.last_exit, "command": self.last_command})

    def _log(self, type_: str, data: bytes):
        self.events.append(type_, self.session_id(), course_id=self.course_id,
                           payload={"text": data.decode("utf-8", "replace")})

    def _broadcast_json(self, obj: dict):
        text = json.dumps(obj)
        for q in self.clients:
            q.put_nowait(text)

    # ------------------------------------------------------------ input

    def write(self, data: bytes):
        if self.master is None:
            return
        try:
            os.write(self.master, data)
        except OSError:
            pass

    def ingest_input(self, data: bytes):
        """Logs keystrokes and forwards them, holding back the Return that would run a
        destructive command until the student decides."""
        self.on_activity()
        self._log("shell_stdin", data)
        for i, byte in enumerate(data):
            if byte in (0x0D, 0x0A):
                line, self.line = self.line, ""
                danger = None if self.pending_danger else guard.evaluate(line)
                if danger:
                    self.pending_danger = danger
                    self.write(data[:i])
                    self._broadcast_json({"type": "danger", **danger})
                    return
            elif byte in (0x7F, 0x08):
                self.line = self.line[:-1]
            elif byte in (0x03, 0x15):
                self.line = ""
            elif 0x20 <= byte <= 0x7E:
                self.line += chr(byte)
            # Arrow keys, escapes, UTF-8 continuation bytes: ignored. Anything mis-tracked
            # fails open (the command runs) rather than blocking a legitimate command.
        self.write(data)

    def decide_danger(self, run: bool):
        pending, self.pending_danger = self.pending_danger, None
        if not pending:
            return
        self.events.append("destructive_blocked", self.session_id(), course_id=self.course_id,
                           payload={"command": pending["command"], "headline": pending["headline"],
                                    "ran_anyway": run})
        self.line = ""
        self.write(b"\r" if run else b"\x15")  # Ctrl-U clears the line
        self._broadcast_json({"type": "danger_done"})

    @staticmethod
    def _set_size(fd: int, rows: int, cols: int):
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def resize(self, rows: int, cols: int):
        rows, cols = max(2, min(rows, 500)), max(10, min(cols, 1000))
        self.size = (rows, cols)
        if self.master is not None:
            self._set_size(self.master, rows, cols)

    # ------------------------------------------------------------ clients

    def attach(self) -> asyncio.Queue:
        """A new browser view. It first receives the scrollback so a page reload keeps context."""
        q = asyncio.Queue()
        if self.scrollback:
            q.put_nowait(bytes(self.scrollback))
        q.put_nowait(json.dumps({"type": "status", **self.info()}))
        if self.pending_danger:
            q.put_nowait(json.dumps({"type": "danger", **self.pending_danger}))
        self.clients.add(q)
        return q

    def detach(self, q: asyncio.Queue):
        self.clients.discard(q)
