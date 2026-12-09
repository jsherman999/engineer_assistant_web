"""Runs read-only inspection commands for the Ask-mode agent.

This is a *capability allowlist*, not a denylist: the model can only run commands listed
here, and only in the modes allowed per command, so a command nobody thought about is
refused by default. Everything runs as the student, never elevated. Where a real answer
needs privilege, the agent hands the student the exact command to run in the shell beside
the chat — they see the `sudo`, and they decide.
"""
import asyncio
import os
from dataclasses import dataclass, field

TIMEOUT = 10
OUTPUT_CAP = 8000
VERSION_PROBES = {"--version", "-v", "-V", "--help", "version"}


@dataclass
class Rule:
    denied: set = field(default_factory=set)   # arguments that turn a reader into a writer
    subcommands: set = None                    # when set, the first argument must be one of these
    allow_bare: bool = False                   # with `subcommands`: may also run with no arguments
    denied_prefixes: tuple = ()                # for `--output=file` style arguments


def _rules() -> dict:
    r = {}
    # Locating things, reading files, and figuring out what they are.
    for name in ["which", "whereis", "readlink", "realpath", "dirname", "basename",
                 "cat", "head", "tail", "wc", "strings", "stat", "column",
                 "ls", "du", "df", "grep", "findmnt"]:
        r[name] = Rule()
    r["tree"] = Rule(denied={"-o"})                      # -o writes the listing to a file
    r["file"] = Rule(denied={"-C", "--compile"})         # -C writes a compiled magic file
    # `find` can delete and execute; those modes are removed.
    r["find"] = Rule(denied={"-delete", "-exec", "-execdir", "-ok", "-okdir",
                             "-fls", "-fprint", "-fprint0", "-fprintf"})
    # Machine and OS facts.
    for name in ["uname", "arch", "hostname", "uptime", "date", "whoami", "id", "groups", "ps",
                 "lsb_release", "lscpu", "lsblk", "lsusb", "lspci", "free", "nproc", "getent"]:
        r[name] = Rule()
    r["sysctl"] = Rule(denied={"-w", "--write", "-p", "--load", "--system"})
    r["hostnamectl"] = Rule(subcommands={"status"}, allow_bare=True)
    r["timedatectl"] = Rule(subcommands={"status", "show"}, allow_bare=True)
    r["systemctl"] = Rule(subcommands={"status", "list-units", "list-unit-files", "list-timers",
                                       "is-active", "is-enabled", "is-failed", "show", "cat", "--version"})
    # Networking. `ip` reads by default; the verbs that change state are removed.
    for name in ["dig", "host", "nslookup", "ping", "ifconfig", "arp"]:
        r[name] = Rule()
    r["ss"] = Rule(denied={"-D", "-K", "--kill"}, denied_prefixes=("--diag",))
    r["ip"] = Rule(denied={"add", "del", "delete", "set", "flush", "change", "replace", "append",
                           "netns", "exec", "-batch", "-b", "-force", "monitor"})
    r["resolvectl"] = Rule(subcommands={"status", "query", "statistics"}, allow_bare=True)
    # Packages and the developer environment.
    # Read-only git only. `config`, `branch`, `tag`, `remote` and `stash` are left out because
    # each of them writes when given a bare argument (`git branch x`, `git config k v`).
    r["git"] = Rule(subcommands={"status", "log", "show", "diff", "describe", "rev-parse",
                                 "ls-files", "shortlog", "blame", "--version"},
                    denied_prefixes=("--output",))
    r["dpkg"] = Rule(subcommands={"-l", "-L", "-s", "-S", "--list", "--listfiles", "--status",
                                  "--search", "--version", "--print-architecture"})
    r["apt"] = Rule(subcommands={"list", "show", "policy", "search", "--version"})
    r["apt-cache"] = Rule(subcommands={"show", "policy", "search", "depends", "rdepends", "pkgnames"})
    r["snap"] = Rule(subcommands={"list", "info", "version", "find"})
    r["pip3"] = Rule(subcommands={"list", "show", "--version"})
    r["npm"] = Rule(subcommands={"list", "ls", "view", "--version", "-v"})
    for name in ["env", "printenv", "echo", "python3", "node", "ruby", "java", "gcc", "go",
                 "rustc", "bash", "podman", "docker"]:
        # Version probes only — an interpreter with a script or -c is arbitrary code execution.
        r[name] = Rule(subcommands=VERSION_PROBES)
    return r


RULES = _rules()

# Characters that would allow chaining, redirection, substitution, or quoting tricks. With
# `;` or `$(…)` available, any permitted command becomes a launcher for a forbidden one.
BLOCKED = set(";|&`$><()\n\r\\\"'")

# Paths whose contents should never be read aloud into a chat transcript. This one *is* a
# denylist, and that's fine: it guards against incidental leakage while answering an innocent
# question, not against someone determined.
SENSITIVE = [".ssh/", ".aws/", ".gnupg", ".env", "id_rsa", "id_ed25519", "id_ecdsa", ".netrc",
             "credentials", ".pem", ".p12", ".key", "keyring", ".git-credentials", ".npmrc",
             ".pypirc", ".docker/config.json", "secrets", "shadow", "engineer-assistant/config.json",
             "access-code"]

SEARCH_DIRS = ["/usr/bin", "/bin", "/usr/sbin", "/sbin", "/usr/local/bin", "/snap/bin"]


def check_arguments(name: str, args: list, rule: Rule):
    """Returns a refusal reason, or None when the arguments are acceptable."""
    for arg in args:
        if arg in rule.denied or (rule.denied_prefixes and arg.startswith(rule.denied_prefixes)):
            return f"`{name} {arg}` can modify or execute things, so it isn't available. Use {name} without {arg}."
    if rule.subcommands is not None:
        allowed = ", ".join(sorted(rule.subcommands))
        if not args:
            if not rule.allow_bare:
                return f"`{name}` needs one of these subcommands here: {allowed}."
        elif args[0] not in rule.subcommands:
            return f"`{name} {args[0]}` isn't available. Allowed: {allowed}."
    return None


def sensitive_argument(args: list):
    for arg in args:
        lower = arg.lower()
        if any(marker in lower for marker in SENSITIVE):
            return arg
    return None


def locate(name: str):
    for d in SEARCH_DIRS:
        candidate = os.path.join(d, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


async def run_process(path: str, args: list, timeout: float = TIMEOUT, cwd: str = None):
    """Runs a program with stdout and stderr merged. Returns (exit_code, output)."""
    env = {**os.environ, "PAGER": "cat", "SYSTEMD_PAGER": "", "GIT_PAGER": "cat", "TERM": "dumb"}
    try:
        proc = await asyncio.create_subprocess_exec(
            path, *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=env, cwd=cwd or os.path.expanduser("~"))
    except OSError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return proc.returncode, out.decode("utf-8", "replace")
    except asyncio.TimeoutError:
        proc.kill()
        out = await proc.stdout.read() if proc.stdout else b""
        await proc.wait()
        return -1, out.decode("utf-8", "replace") + f"\n(stopped after {int(timeout)}s — the command didn't finish)"


async def run(command: str):
    """Gates a model-proposed command through the allowlist. Returns (allowed, output)."""
    def refuse(why):
        return False, f"Refused: {why}"

    trimmed = command.strip()
    if not trimmed:
        return refuse("empty command.")
    if BLOCKED & set(trimmed):
        return refuse("shell operators (pipes, redirection, chaining, quotes) aren't allowed. "
                      "Run one simple command; call the tool again for the next step.")
    tokens = trimmed.split()
    name, args = tokens[0], tokens[1:]
    if "/" in name:
        return refuse("use a bare command name, not a path.")
    rule = RULES.get(name)
    if rule is None:
        return refuse(f"`{name}` is not available. Readable commands: {', '.join(sorted(RULES))}.")
    violation = check_arguments(name, args, rule)
    if violation:
        return refuse(violation)
    sensitive = sensitive_argument(args)
    if sensitive:
        return refuse(f"`{sensitive}` looks like it holds credentials, so it isn't readable here. "
                      "If you genuinely need it, open it yourself in the shell beside the chat.")
    path = locate(name)
    if not path:
        return False, f"Could not find `{name}` on this computer."
    # No shell is involved, so expand `~` ourselves; nothing else is interpreted.
    args = [os.path.expanduser(a) if a.startswith("~") else a for a in args]
    code, output = await run_process(path, args)
    if len(output) > OUTPUT_CAP:
        output = output[:OUTPUT_CAP] + "\n…(truncated)"
    lower = output.lower()
    if code != 0 and ("permission denied" in lower or "operation not permitted" in lower):
        return True, output + ("\n(This needs privileges the tutor doesn't have. Tell the student to run it "
                               "themselves — with `sudo` if appropriate — in the shell beside the chat.)")
    return True, output or "(no output)"
