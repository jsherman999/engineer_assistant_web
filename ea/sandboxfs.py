"""The file operations a challenge needs — check, read, seed, list — against either a host
sandbox directory or a running container, so one verifier works for both."""
import base64
import os
import re
import shlex
from pathlib import Path

from .agent import run_process

_GENERIC_HOME = re.compile(r"^/(?:Users|home)/[^/]+/?(.*)$")


class HostFS:
    """Host sandbox: paths resolve against the course's working directory (the shell's HOME)."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _candidates(self, path: str) -> list:
        if path == "~":
            return [self.root]
        if path.startswith("~/"):
            return [self.root / path[2:]]
        if path.startswith("/"):
            out = [Path(path)]
            # Courses sometimes hardcode a guessed home like /home/student/notes.txt; when the
            # literal path is missing, reinterpret it relative to the sandbox home.
            m = _GENERIC_HOME.match(path)
            if m:
                out.append(self.root / m.group(1))
            return out
        return [self.root / path]

    async def exists(self, path: str) -> bool:
        return any(c.exists() for c in self._candidates(path))

    async def read(self, path: str):
        for c in self._candidates(path):
            try:
                return c.read_text(errors="replace")
            except OSError:
                continue
        return None

    async def write(self, path: str, content: str, executable: bool = False):
        """Seeds a starter file. The path comes from a model and this runs outside the sandbox,
        so the target is confined to the sandbox root, symlinks included."""
        target = self._candidates(path)[-1]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            resolved = target.parent.resolve() / target.name
            if not resolved.is_relative_to(self.root):
                return
            fd = os.open(resolved, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                         0o755 if executable else 0o644)
            with os.fdopen(fd, "w") as f:
                f.write(content)
            os.chmod(resolved, 0o755 if executable else 0o644)
        except OSError:
            pass

    async def list_tree(self, max_depth: int = 4, limit: int = 200) -> list:
        """Home-relative paths, directories ending in `/`. Dotfiles are ours, not the student's."""
        out = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            rel = Path(dirpath).relative_to(self.root)
            depth = len(rel.parts)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for d in dirnames:
                out.append(str(rel / d) + "/")
            out += [str(rel / f) for f in sorted(filenames) if not f.startswith(".")]
            if depth + 1 >= max_depth:
                dirnames[:] = []
            if len(out) >= limit:
                break
        return sorted(out)[:limit]


class ContainerFS:
    """Container sandbox: paths are checked inside the running container via `<engine> exec`.
    The container's home and working dir are /root."""

    def __init__(self, engine: str, name: str):
        self.engine, self.name = engine, name

    @staticmethod
    def _candidates(path: str) -> list:
        if path == "~":
            return ["/root"]
        if path.startswith("~/"):
            return ["/root/" + path[2:]]
        out = [path]
        m = _GENERIC_HOME.match(path)
        if m:
            out.append("/root/" + m.group(1))
        if not path.startswith("/"):
            out.append("/root/" + path)
        return out

    async def _sh(self, script: str):
        return await run_process(self.engine, ["exec", self.name, "sh", "-c", script])

    async def exists(self, path: str) -> bool:
        for c in self._candidates(path):
            if (await self._sh(f"test -e {shlex.quote(c)}"))[0] == 0:
                return True
        return False

    async def read(self, path: str):
        for c in self._candidates(path):
            code, out = await self._sh(f"cat -- {shlex.quote(c)}")
            if code == 0:
                return out
        return None

    async def write(self, path: str, content: str, executable: bool = False):
        # base64 so newlines, quotes, and shell metacharacters survive the `sh -c` round-trip.
        target = shlex.quote(self._candidates(path)[-1])
        b64 = base64.b64encode(content.encode()).decode()
        script = f'mkdir -p "$(dirname {target})" && printf %s {b64} | base64 -d > {target}'
        if executable:
            script += f" && chmod +x {target}"
        await self._sh(script)

    async def list_tree(self, max_depth: int = 4, limit: int = 200) -> list:
        common = f"-mindepth 1 -maxdepth {max_depth} -not -path '*/.*'"
        code, out = await self._sh(
            f"cd /root || exit 1\nfind . {common} -type d | sed 's|$|/|'\nfind . {common} ! -type d")
        if code != 0:
            return []
        return sorted(line[2:] for line in out.splitlines() if line.startswith("./") and len(line) > 2)[:limit]
