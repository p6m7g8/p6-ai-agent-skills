"""Builds the sandbox around one job. Everything is denied unless listed here."""
import json
import os
import shutil
import subprocess
from pathlib import Path

SRT = Path(__file__).resolve().parents[2] / "srt"
CLAUDE_HOSTS = ("api.anthropic.com", "claude.ai", "platform.claude.com")
# Places every user process can reach. Shared temp folders and the system log would let two realms pass
# notes, and reading a terminal device takes what the person types there.
HIDDEN = ("/Users", "/Volumes", "/private/tmp", "/private/var/folders", "/private/var/tmp", "/Library/Keychains",
          "/private/var/log", "/private/var/db/diagnostics", "/private/var/db/uuidtext", "/dev/ttys*")
NO_WRITE = ("/private/tmp/claude", "/tmp/claude")
DENIED_TOOLS = "SendMessage,ListAgents,WebFetch,WebSearch,CronCreate,ScheduleWakeup,RemoteTrigger"


class SandboxError(RuntimeError):
    """The sandbox is missing or could not be built."""


def modules(realm) -> Path:
    return realm.state / "srt"


def install(realm):
    """Install the pinned sandbox runtime for this realm."""
    target = modules(realm)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("package.json", "package-lock.json"):
        shutil.copy(SRT / name, target / name)
    subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=target, check=True,
                   stdout=subprocess.DEVNULL)


def profile(realm, box: Path, web=False) -> dict:
    """A web researcher reads what strangers wrote, so it gets no host but Claude's own."""
    hosts = CLAUDE_HOSTS if web else (*CLAUDE_HOSTS, *realm.domains)
    return {
        "network": {"allowedDomains": list(hosts), "deniedDomains": [], "strictAllowlist": True},
        "filesystem": {"denyRead": list(HIDDEN), "allowRead": [str(box)], "allowWrite": [str(box)],
                       "denyWrite": [*NO_WRITE, str(box / "work/.git/commondir")]},
        "allowAppleEvents": False,
    }


def prepare(realm, job_id: int, attempt: int) -> Path:
    """Make a new, empty box for one attempt at one job."""
    box = realm.state / "jobs" / f"{job_id}.{attempt}"
    if box.exists():
        shutil.rmtree(box)
    for part in ("work", "home", "tmp", "requests"):
        (box / part).mkdir(parents=True, mode=0o700)
    return box


def environment(box: Path, token: str = "") -> dict:
    """A clean environment: nothing from the caller's shell gets in."""
    env = {
        "HOME": str(box / "home"), "TMPDIR": str(box / "tmp"), "CLAUDE_CODE_TMPDIR": str(box / "tmp"),
        "CLAUDE_CONFIG_DIR": str(box / "home/.claude"), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "DISABLE_AUTOUPDATER": "1",
        "GIT_AUTHOR_NAME": "fleet", "GIT_AUTHOR_EMAIL": "fleet@localhost",
        "GIT_COMMITTER_NAME": "fleet", "GIT_COMMITTER_EMAIL": "fleet@localhost",
    }
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    return env


def command(realm, box: Path, argv: list, web=False) -> list:
    """The command line that runs argv inside the box. The profile file sits outside it."""
    if not (modules(realm) / "node_modules").is_dir():
        raise SandboxError("sandbox runtime missing; run: fleet init " + realm.name)
    path = box.with_suffix(box.suffix + ".json")
    path.write_text(json.dumps(profile(realm, box, web)))
    path.chmod(0o600)
    node = shutil.which("node")
    if not node:
        raise SandboxError("node is not installed")
    return [node, str(SRT / "sandbox.mjs"), str(modules(realm)), str(path), *argv]


def popen(realm, box: Path, argv: list, token: str = "", web=False, **more) -> subprocess.Popen:
    more.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.Popen(command(realm, box, argv, web), cwd=box / "work", env=environment(box, token), **more)


def claude_argv(model: str, budget: float, role: Path, web=False, effort="") -> list:
    """Web search runs on Claude's side, so it needs no new host. What is searched for does leave, though.

    With web, search is the only tool: no shell, and no files.
    """
    exe = shutil.which("claude")
    if not exe:
        raise SandboxError("claude is not installed")
    return [os.path.realpath(exe), "--print", "--model", model, "--permission-mode", "bypassPermissions",
            "--output-format", "stream-json", "--verbose", "--max-budget-usd", str(budget),
            "--setting-sources", "", "--strict-mcp-config",
            *(("--tools", "WebSearch") if web else ("--disallowedTools", DENIED_TOOLS)),
            *(("--effort", effort) if effort else ()),
            "--append-system-prompt-file", str(role)]
