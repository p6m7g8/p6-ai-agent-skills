"""Opens, focuses, and closes the fleet's own iTerm windows. Nothing else here uses osascript."""
import contextlib
import fcntl
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import colors, layout
from .handover import clean

BIN = Path(__file__).resolve().parents[2] / "bin/fleet"
HELPERS = ("broker", "scaler", "github-writer", "slack", "inbox", "reader")  # see `fleet follow`
SAFE = re.compile(r"[\w./ -]+")

OPEN = """on run argv
  set {theTitle, theCommand} to {item 1 of argv, item 2 of argv}
  set theRed to (item 3 of argv) as integer
  set theGreen to (item 4 of argv) as integer
  set theBlue to (item 5 of argv) as integer
  tell application "iTerm2"
    set w to (create window with default profile)
    set windowId to id of w
    try
      tell current session of w
        set background color to {theRed, theGreen, theBlue}
        set name to theTitle
        write text theCommand
      end tell
    on error message
      close w
      error message
    end try
  end tell
  return windowId
end run"""
FOCUS = """on run argv
  tell application "iTerm2"
    select (first window whose id is ((item 1 of argv) as integer))
    activate
  end tell
end run"""
CLOSE = """on run argv
  tell application "iTerm2" to close (first window whose id is ((item 1 of argv) as integer))
end run"""
SCREEN = """use framework "AppKit"
on run argv
  set scr to (current application's NSScreen's screens())'s objectAtIndex:0 -- the one with the menu bar
  set vis to (scr's visibleFrame()) as list
  set fh to item 2 of item 2 of ((scr's frame()) as list)
  return "" & (item 1 of item 1 of vis) & " " & (item 2 of item 1 of vis) & " " & (item 1 of item 2 of vis) & " " & ¬
    (item 2 of item 2 of vis) & " " & fh
end run"""
PLACE = """on run argv
  tell application "iTerm2"
    repeat with i from 1 to (count argv) by 5
      try
        set box to {item (i + 1) of argv, item (i + 2) of argv, item (i + 3) of argv, item (i + 4) of argv}
        set bounds of (first window whose id is ((item i of argv) as integer)) to {(item 1 of box) as integer, \
          (item 2 of box) as integer, (item 3 of box) as integer, (item 4 of box) as integer}
      end try
    end repeat
  end tell
end run"""
SHORT = 5  # seconds for a layout call: the windows lock is held meanwhile


def osascript(script, *args):
    wait = SHORT if script in (SCREEN, PLACE) else 30
    done = subprocess.run(["osascript", "-e", script, *map(str, args)], capture_output=True, text=True, timeout=wait)
    if done.returncode:
        raise OSError(done.stderr.strip()[:200] or "osascript failed")
    return done.stdout.strip()


def model_label(realm, role, model="") -> str:
    """`model/effort` as a window title and `fleet top` show it: no `claude-` prefix, `default` for no effort. The
    model is the one given (from the ledger), else the one the config names for the role; empty if neither."""
    model = model or realm.models.get(role, "")
    return f"{model.removeprefix('claude-')}/{realm.efforts.get(role, 'default')}" if model else ""


def window_title(realm, name):
    """The title shown on a window: `REALM (role) N [model/effort]`, then the epic for a group. A control window has
    no number: `REALM (control)`, then its epic. Display only."""
    epic, _, short = name.rpartition(".")  # an epic name holds no dot
    if short == "top":
        return f"{realm.name} (control)" + (f" {epic}" if epic else "")
    if name in HELPERS:  # a helper's window has no number: it follows that helper's log
        return f"{realm.name} ({name})"
    role, number = re.fullmatch(r"([a-z]+)(\d+)", short).groups()
    title = f"{realm.name} ({role}) {number} [{model_label(realm, role)}]"
    return f"{title} {epic}" if epic else title


def announce(realm, name, out=None):
    """Make this window's terminal show its title (OSC 0), as iTerm's profile otherwise shows the job name.

    Writes only to a terminal, and never raises: a title is display only and must not stop a worker."""
    try:
        out = out or sys.stdout
        if not out.isatty():
            return
        title = "".join(c for c in clean(window_title(realm, name)) if c not in "\n\t")
        out.write(f"\x1b]0;{title}\x07")
        out.flush()
    except Exception:  # an odd name, a closed terminal
        pass


def mark_lock(hold, text):
    """Write the pid of a helper that holds this lock file (or `stopped` for a clean end), for `fleet top`.

    Call it only while holding the lock. Display only: it never raises."""
    try:
        hold.truncate(0)
        hold.write(text + "\n")
        hold.flush()
    except (OSError, ValueError):
        pass


PLAN_SLOTS = 4  # planning rounds one dispatcher window runs at once; plans take 30 to 90 seconds


def role_of(name) -> str:
    return name.split(".")[-1].rstrip("0123456789")


def group_of(name) -> str:
    """The epic a window belongs to, or "" for the main group."""
    return name.rpartition(".")[0]


def count_role(names, role) -> int:
    """Windows of one role; `up` and the scaler both count for max_workers this way. The global dispatcher is left
    out, so that it can never starve the epics."""
    return sum(role_of(name) == role and (role != "dispatcher" or bool(group_of(name))) for name in names)


def control_for(realm, epic):
    """The (name, command) of the control window: global, or the one of an epic."""
    if not epic:
        return "top", f"{BIN} top {realm.name}"
    return f"{epic}.top", f"{BIN} top {realm.name} --epic {epic}"


def helper_window(realm, name):
    """The (name, command) of the window that follows one helper's log."""
    return name, f"{BIN} follow {realm.name} {name}"


def window_for(realm, epic, role, n):
    """The (name, command) of one dispatcher, worker, or checker window."""
    prefix = f"{epic}." if epic else ""
    command = f"{BIN} worker {realm.name} {prefix}{role}{n} {role}"
    return f"{prefix}{role}{n}", command + (f" --epic {epic}" if epic else "")


class Windows:
    """Remembers the windows this fleet opened, so it never touches any other.

    up, down, and the scaler hold `hold()` from first read to last change. Its file is not `*.lock` (see wait_gone).
    extras.json lists the names the scaler opened as extras. Only those may be closed by the scaler.
    """

    def __init__(self, realm, run=osascript):
        self.realm, self.run, self.path = realm, run, realm.state / "windows.json"
        self.marks = realm.state / "extras.json"
        self.slots = realm.state / "slots.json"
        self.depth = self.changed = 0

    @contextlib.contextmanager
    def hold(self):
        """Lock windows.json. Holding it again here is fine; a second flock would block."""
        if not self.depth:
            self.realm.state.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock = open(self.realm.state / "windows.hold", "a", encoding="utf-8")
            fcntl.flock(lock, fcntl.LOCK_EX)
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
            if not self.depth:
                try:
                    if self.changed:
                        self.arrange()
                finally:
                    self.changed = 0
                    lock.close()

    def arrange(self):
        """Lay this realm's windows out again on the screen. Display only: it never raises, takes no focus, and
        touches no window that is not in windows.json. Call it only while holding `hold()`."""
        try:
            ids = {n: w for n, w in self.all().items() if type(w) is int}
            if not ids:
                return
            x, y, w, h, full = (int(float(v)) for v in self.run(SCREEN).split())
            rects = layout.arrange(list(ids), layout.to_top((x, y, w, h), full))
            self.run(PLACE, *(v for n, r in rects.items() for v in (ids[n], *r)))
        except Exception:  # no screen, no iTerm, an odd answer, a timeout
            pass

    def all(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def extras(self) -> set:
        """Names the scaler opened as extras. A missing or unreadable file means none: then nothing can close."""
        try:
            found = json.loads(self.marks.read_text())
        except (FileNotFoundError, ValueError):
            return set()
        return {n for n in found if isinstance(n, str)} if isinstance(found, list) else set()

    def closed(self) -> set:
        """Epics a person closed with `down --epic`: the scaler leaves them shut until `up --epic`."""
        try:
            found = json.loads((self.realm.state / "closed.json").read_text())
        except (FileNotFoundError, ValueError):
            return set()
        return {n for n in found if isinstance(n, str)} if isinstance(found, list) else set()

    def set_closed(self, epic, shut=True):
        with self.hold():
            old = self.closed()
            new = old | {epic} if shut else old - {epic}
            if new != old:
                self._save(sorted(new), self.realm.state / "closed.json")

    def _save(self, windows, path=None):
        path = path or self.path
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(windows))
        temp.chmod(0o600)
        os.replace(temp, path)

    def _mark(self, add=(), drop=()):
        """Change the marks; call it only while holding `hold()`."""
        old = self.extras()
        new = (old | set(add)) - set(drop)
        if new != old:
            self._save(sorted(new), self.marks)

    def adopt(self, names):
        """Make these windows the user's, for `up` asking for a name the scaler opened. The scaler never closes them."""
        with self.hold():
            self._mark(drop=names)

    def slot(self, group) -> int:
        """The color slot of a group: 0 for the main group, else the lowest free one from 1.

        A group keeps its slot while any of its windows is open. Call it only while holding `hold()`."""
        if not group:
            return 0
        try:
            found = json.loads(self.slots.read_text())
        except (FileNotFoundError, ValueError):
            found = {}
        open_now = {group_of(n) for n in self.all()}
        found = found if isinstance(found, dict) else {}
        slots = {g: s for g, s in found.items() if isinstance(s, int) and g in open_now}
        if group not in slots:
            slots[group] = next(n for n in itertools.count(1) if n not in slots.values())
        if slots != found:
            self._save(slots, self.slots)
        return slots[group]

    def open(self, name, command, extra=False):
        """Open a window. Only an `extra` one is marked for the scaler to close; any other drops an old mark."""
        if not SAFE.fullmatch(command) or not SAFE.fullmatch(name):
            raise ValueError("window commands may hold only plain words and paths")
        with self.hold():
            color = colors.pick(self.realm.color, self.slot(group_of(name)), role_of(name))
            window = int(self.run(OPEN, window_title(self.realm, name), "exec " + command, *color))
            self._save({**self.all(), name: window})
            self.changed = 1
            self._mark(add=[name] if extra else (), drop=() if extra else [name])
        return window

    def focus(self, name):
        if name in self.all():
            self.run(FOCUS, self.all()[name])

    def close(self, name):
        with self.hold():
            windows = self.all()
            if name not in windows:
                raise KeyError(f"{name} is not a window this fleet opened")
            try:
                self.run(CLOSE, windows[name])
            except OSError:
                pass  # already closed by hand
            self._mark(drop=[name])  # a name used again never inherits an old mark
            del windows[name]
            self._save(windows)
            self.changed = 1
