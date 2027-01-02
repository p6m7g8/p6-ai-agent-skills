"""`fleet restart REALM`: stop a running fleet and start it again on the code now on disk, with the same windows.

Open windows and their marks go to restart.json before the first closes; it goes when all are open again. `fleet down`
writes {"down": true} over it; only `fleet up` removes that, and a restart that sees it, at each hold, opens nothing."""
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

from . import broker, config, launcher, sandbox, secret
from .gate import Refused

DRAIN = 600  # seconds to wait for running jobs
DOWN = {"down": True}  # all of restart.json once a person took the fleet down


def path(realm):
    return realm.state / "restart.json"


def taken_down(realm) -> bool:
    with contextlib.suppress(OSError, ValueError):
        return json.loads(path(realm).read_text()) == DOWN
    return False


NAME = re.compile(r"(?:([a-z][a-z0-9-]{1,19})\.)?(?:(top)|(dispatcher|worker|checker)([1-9][0-9]{0,2}))")


def command_for(realm, name):
    """The (name, command) of a window, built from a checked name. None for any other name."""
    if name in launcher.HELPERS:
        return launcher.helper_window(realm, name)
    found = NAME.fullmatch(name) if isinstance(name, str) else None
    if found and (found[1] or found[2] or found[3] == "dispatcher"):  # worker1 alone is no window
        return (launcher.control_for(realm, found[1] or "") if found[2] else
                launcher.window_for(realm, found[1] or "", found[3], int(found[4])))


def load(realm) -> dict:
    """{name: was an extra} from the record; {} with no record. SystemExit if it is unreadable or odd."""
    try:
        raw = json.loads(path(realm).read_text())
        names = {} if raw == DOWN else raw["names"]
        if not (isinstance(names, dict) and all(isinstance(x, bool) for x in names.values())
                and all(command_for(realm, name) for name in names)):
            raise ValueError("bad names")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError) as exc:  # UnicodeDecodeError is a ValueError
        raise SystemExit(f"fleet: {path(realm)} is not a record this fleet wrote ({type(exc).__name__}); nothing "
                         f"was opened or closed. Remove it, or run fleet down") from None
    return names


def save(realm, names, keep=False):
    """Replace the record atomically, for its owner only; no names: remove it (keep: write it empty). The mark stays."""
    if taken_down(realm) and names is not DOWN:
        return
    if not names and not keep:
        return path(realm).unlink(missing_ok=True)
    realm.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path(realm).with_suffix(".tmp")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        out.write(json.dumps(names if names is DOWN else {"names": names}))
    os.replace(temp, path(realm))


def ancestry():
    """The command lines of this process's parents, nearest first. Empty if `ps` cannot tell."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=10)
        table = {int(r[0]): (int(r[1]), r[2]) for r in (s.split(None, 2) for s in out.stdout.splitlines())}
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return []
    found, pid = [], os.getpid()
    while pid in table and len(found) < 40:
        pid, line = table[pid]
        found.append(line)
    return found


def inside(lines) -> bool:
    """True if one of these command lines is a fleet window's own process (`.../bin/fleet worker ...`)."""
    inner, words = {*launcher.HELPERS, "worker", "top", "follow"}, [line.split() for line in lines]
    return any(w.endswith("bin/fleet") and one[at + 1] in inner for one in words for at, w in enumerate(one[:-1]))


def code_starts() -> bool:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        done = subprocess.run([sys.executable, "-B", launcher.BIN, "--help"], capture_output=True, timeout=60)
        return done.returncode == 0
    return False


def check(realm, starts):
    try:
        config.load(realm.name)
        secret.read(realm, "claude")
        if not starts():
            raise config.ConfigError("the code on disk does not start")
    except (config.ConfigError, sandbox.SandboxError) as exc:
        raise SystemExit(f"fleet: restart stopped, nothing closed: {exc}") from None


def running_jobs(realm) -> int:
    with contextlib.closing(sqlite3.connect(f"{realm.db.as_uri()}?mode=ro", uri=True, timeout=10)) as db:
        return db.execute("SELECT COUNT(*) FROM jobs WHERE state = 'running'").fetchone()[0]


def drain(realm, windows, wait, sleep, retired, beat=5):
    """Retire the workers (refused while one has a job), wait for no job to run. "" if none runs, else why not."""
    for waited in range(0, wait + beat, beat):
        names = [n for n in windows.all() if launcher.role_of(n) in config.ROLES]
        try:
            for name in set(names) - retired:
                with contextlib.suppress(Refused):  # it has a running job
                    broker.call(realm.socket, "retire", name=name)
                    retired.add(name)
            if retired.issuperset(names) and running_jobs(realm) == 0:
                return ""
        except (sqlite3.Error, OSError) as exc:
            return f"the {'job database' if isinstance(exc, sqlite3.Error) else 'broker'} could not be read ({exc})"
        if waited < wait:
            sleep(beat)
    return f"jobs are still running after {wait} seconds"


def close_all(realm, windows, only=None):
    """Add the open windows to the record, never dropping a name in it, then close those this fleet can rebuild."""
    mine = [n for n in windows.all() if command_for(realm, n) and (only is None or n in only)]
    names = {**{n: n in windows.extras() for n in mine}, **load(realm)}
    save(realm, names, keep=True)  # even empty: a record says a restart was begun
    for name in mine:
        windows.close(name)


def reopen(realm, windows):
    for name, extra in load(realm).items():
        if name not in windows.all() and launcher.group_of(name) not in windows.closed():  # a closed epic stays shut
            windows.open(*command_for(realm, name), extra=extra)
    save(realm, {})


def idle(realm, up) -> bool:  # read inside a hold, so no `fleet down` is half way
    why = ("was taken down with fleet down and stays down" if taken_down(realm) else
           "" if up or path(realm).exists() else "is not running and has no record")  # a crash leaves windows only
    if why:
        print(f"{realm.name} {why}; nothing started or opened. Start it with fleet up {realm.name}.")
    return bool(why)


def run(realm, wait=DRAIN, windows=None, sleep=time.sleep, lines=ancestry, starts=code_starts):
    from . import cli
    windows = windows or launcher.Windows(realm)
    if inside(lines()):
        raise SystemExit("fleet: restart would close the window it runs in; run it from another terminal")
    load(realm)  # an odd record stops it here
    if not taken_down(realm) and (cli.running(realm) or path(realm).exists()):
        check(realm, starts)
    try:
        with windows.hold():  # up, down, and the scaler wait; the lock is free again while the helpers stop
            if idle(realm, up := cli.running(realm)):
                return
            retired, why = set(), "interrupted"
            try:
                why = drain(realm, windows, wait, sleep, retired) if up else ""
            finally:  # also on Ctrl-C: a retired worker gets no work until its window is opened again (says hello)
                if why:
                    close_all(realm, windows, retired)
                    reopen(realm, windows)
            if why:
                raise SystemExit(f"fleet: {why}; nothing was stopped and the fleet works as before. Try again later.")
            if idle(realm, up):  # a fleet down came during the drain
                return
            close_all(realm, windows)
            if up:
                broker.call(realm.socket, "quit")
        try:
            cli.wait_gone(realm)  # also after a cut off run: old helpers may still hold their locks
            with windows.hold():  # the helpers start and the broker answers inside this one hold
                if idle(realm, True):
                    return
                close_all(realm, windows)  # a window the scaler opened while the lock was free
                cli.start_helpers(realm)
                reopen(realm, windows)
        except SystemExit as exc:  # the helpers did not stop, or the broker did not start
            raise SystemExit(f"{exc.code}; run fleet restart {realm.name} again") from None
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired, sqlite3.Error) as exc:
        raise SystemExit(f"fleet: restart did not finish ({exc}); run fleet restart {realm.name} again") from None
    print(f"{realm.name} restarted: {len(windows.all())} windows open")
