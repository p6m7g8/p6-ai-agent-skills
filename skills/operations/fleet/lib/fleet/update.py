"""Moves the fleet's own code to the published main and restarts the fleet. Off unless the realm sets update."""
import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config

CODE = Path(__file__).resolve().parents[2]  # the fleet folder, links resolved
GIT = ["git", "-c", "core.hooksPath=/dev/null"]
RESTART_WAIT = 20 * 60  # seconds; a restart waits for running jobs, and 15 minutes is not enough


class Stop(Exception):
    """One clear line; nothing was changed, or what was is said."""


def git(top, *args, wait=60):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        got = subprocess.run([*GIT, "-C", str(top), *args], capture_output=True, text=True, timeout=wait, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Stop(f"git {args[0]} failed: {exc}") from None
    if got.returncode:
        lines = (got.stderr or got.stdout).strip().splitlines()
        raise Stop(f"git {args[0]} failed: {lines[0] if lines else got.returncode}")
    return got.stdout.strip()


def checkout_sha(code=CODE) -> str:
    return subprocess.run([*GIT, "-C", str(code), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def spawn(realm, sha, code=CODE):
    """Start the updater detached, its output added to update.log; None if that fails."""
    cmd = [sys.executable, "-B", str(Path(code) / "bin/fleet-update"), realm.name] + (["--running", sha] if sha else [])
    try:
        with open(realm.state / "update.log", "a", encoding="utf-8") as log:
            return subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return None


def runs(tree, *args, wait=60):
    """Whether bin/fleet in tree, run with these arguments, exits 0."""
    try:
        return subprocess.run([sys.executable, "-B", str(tree / "bin/fleet"), *args], cwd=tree, timeout=wait,
                              capture_output=True).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def others_up(realm):
    """Realms in the config folder that are up and do not update themselves."""
    from . import cli
    found = []
    for path in sorted(config.config_path(realm.name).parent.glob("*.json")):
        try:
            on = json.loads(path.read_text()).get("update") is True
        except (OSError, ValueError, AttributeError):
            on = False
        socket = realm.state.parent / path.stem / "admin.sock"
        if path.stem != realm.name and not on and cli.running(type("R", (), {"socket": socket})):
            found.append(path.stem)
    return found


def save(realm, sha, down):
    path = realm.state / "update.json"
    path.with_suffix(".tmp").write_text(json.dumps({"failed": sha, "down": down}))
    os.replace(path.with_suffix(".tmp"), path)


def tried_and_down(realm, sha):
    try:
        mark = json.loads((realm.state / "update.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(mark, dict) and mark.get("failed") == sha and mark.get("down") is True


def restart(realm, tree):
    """Run the restart of the code in tree. Returns (ok, words); a timeout is not ok."""
    try:
        got = subprocess.run([sys.executable, "-B", str(tree / "bin/fleet"), "restart", realm.name], cwd=tree,
                             capture_output=True, text=True, timeout=RESTART_WAIT)
    except subprocess.TimeoutExpired:
        return False, "timed out while waiting for running jobs"
    except OSError as exc:
        return False, str(exc)
    return got.returncode == 0, (got.stdout + got.stderr).strip()


def check(code):
    """The checkout that holds the code, and its branch. Refuses unless it is clean and on origin/HEAD's branch."""
    top = Path(git(Path(code).resolve(), "rev-parse", "--show-toplevel"))
    branch = git(top, "symbolic-ref", "--short", "HEAD")
    if git(top, "status", "--porcelain", "--untracked-files=no"):
        raise Stop(f"{top} has changes to tracked files; commit or undo them first")
    if branch != git(top, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/"):
        raise Stop(f"{top} is on {branch}, not the branch origin/HEAD names")
    return top, branch


def try_new(top, new):
    """Try the new code in a temporary folder. Returns whether it has the restart command."""
    tree = Path(tempfile.mkdtemp(prefix="fu"))
    try:
        git(top, "worktree", "add", "--detach", str(tree), new)
        if not runs(tree, "--help"):
            raise Stop(f"the new code {new[:8]} does not start (bin/fleet --help fails); nothing changed")
        return runs(tree, "restart", "--help")
    finally:
        subprocess.run([*GIT, "-C", str(top), "worktree", "remove", "--force", str(tree)], capture_output=True)
        shutil.rmtree(tree, ignore_errors=True)
        subprocess.run([*GIT, "-C", str(top), "worktree", "prune"], capture_output=True)


def finish(realm, top, old, new, moved, say):
    """Steps f and g: restart the fleet with the new code, and go back if that fails."""
    from . import cli
    ok, words = restart(realm, top)
    if ok:
        return say(f"restarted {realm.name} on {new[:8]}")
    if "stays down" in words:
        return say(f"a person took {realm.name} down during the update; it stays down. {words}")
    save(realm, new, down := not cli.running(realm))
    say(f"restart of {realm.name} failed: {words or 'no message'}")
    changed = git(top, "status", "--porcelain", "--untracked-files=no") or git(top, "rev-parse", "HEAD") != new
    if moved and changed:
        say(f"the checkout is no longer clean at {new[:8]}, so it was not moved back; fix it by hand")
    elif moved:
        git(top, "reset", "--keep", old)
        say(f"moved the code back to {old[:8]}")
    if down and moved and not changed and runs(top, "restart", "--help"):
        ok, words = restart(realm, top)
        say(f"the old code's restart {'brought the fleet back' if ok else 'failed too: ' + words}")
    if not cli.running(realm):
        say(f"{realm.name} is down: check {realm.state}/broker.log, then run `fleet up {realm.name}`")
    raise Stop(f"update to {new[:8]} failed; see above")


def update(realm, running=None, code=CODE, say=print):
    """One update. `running` is the commit the calling scaler runs; None means a person asked."""
    from . import cli
    top, branch = check(code)
    git(top, "fetch", "--no-tags", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", wait=120)
    if git(top, "rev-list", "--count", f"origin/{branch}..HEAD") != "0":
        raise Stop(f"{top} has commits that origin/{branch} lacks; it is not changed")
    with open(git(top, "rev-parse", "--absolute-git-dir") + "/fleet-update.lock", "a") as hold:
        try:
            fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("another update of this checkout is running") from None
        old, new, up = git(top, "rev-parse", "HEAD"), git(top, "rev-parse", f"origin/{branch}"), cli.running(realm)
        if running is not None and tried_and_down(realm, new):
            raise Stop(f"{new[:8]} took the fleet down before; not tried again by itself")
        if old == new and running in (None, new):
            return say(f"{realm.name} is already at {new[:8]}")
        if old == new:  # moved already, by hand or by a run that was cut off
            if up and not runs(top, "restart", "--help"):
                raise Stop("this version cannot restart a fleet: run `fleet down`, update by hand, then `fleet up`")
            return finish(realm, top, old, new, False, say) if up else say("the fleet is down; nothing to restart")
        can = try_new(top, new)
        if up and not can:
            raise Stop(f"{new[:8]} cannot restart a fleet: run `fleet down`, update by hand, then `fleet up`")
        if blocking := others_up(realm):
            raise Stop(f"{', '.join(blocking)} is up and does not have update on; the shared code is not moved")
        git(top, "merge", "--ff-only", new)
        say(f"moved the code from {old[:8]} to {new[:8]}")
        if up:
            finish(realm, top, old, new, True, say)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleet-update")
    parser.add_argument("realm")
    parser.add_argument("--running", help="the commit the calling scaler runs")
    args = parser.parse_args(argv)
    try:
        realm = config.load(args.realm)
        realm.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(realm.state / "update.run", "a", encoding="utf-8") as hold:  # not a *.lock: a restart waits for those
            try:
                fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            update(realm, args.running, say=lambda text: print(f"fleet-update: {text}", flush=True))
    except (Stop, config.ConfigError) as exc:
        sys.exit(f"fleet-update: {exc}")
