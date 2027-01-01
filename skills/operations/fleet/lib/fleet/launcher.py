"""Opens, focuses, and closes the fleet's own iTerm windows. Nothing else here uses osascript."""
import json
import re
import subprocess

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


def osascript(script, *args):
    done = subprocess.run(["osascript", "-e", script, *map(str, args)], capture_output=True, text=True, timeout=30)
    if done.returncode:
        raise OSError(done.stderr.strip()[:200] or "osascript failed")
    return done.stdout.strip()


def window_title(realm, name):
    """The title shown on a window: `REALM (role) N [model/effort]`, then the epic for a group. Display only."""
    if name == "top":
        return f"{realm.name} (top)"
    epic, _, short = name.rpartition(".")  # an epic name holds no dot
    role, number = re.fullmatch(r"([a-z]+)(\d+)", short).groups()
    model = realm.models[role].removeprefix("claude-")
    title = f"{realm.name} ({role}) {number} [{model}/{realm.efforts.get(role, 'default')}]"
    return f"{title} {epic}" if epic else title


class Windows:
    """Remembers the windows this fleet opened, so it never touches any other."""

    def __init__(self, realm, run=osascript):
        self.realm, self.run, self.path = realm, run, realm.state / "windows.json"

    def all(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def _save(self, windows):
        self.path.write_text(json.dumps(windows))
        self.path.chmod(0o600)

    def open(self, name, command):
        if not SAFE.fullmatch(command) or not SAFE.fullmatch(name):
            raise ValueError("window commands may hold only plain words and paths")
        window = int(self.run(OPEN, window_title(self.realm, name), "exec " + command, *self.realm.color))
        self._save({**self.all(), name: window})
        return window

    def focus(self, name):
        if name in self.all():
            self.run(FOCUS, self.all()[name])

    def close(self, name):
        windows = self.all()
        if name not in windows:
            raise KeyError(f"{name} is not a window this fleet opened")
        try:
            self.run(CLOSE, windows[name])
        except OSError:
            pass  # already closed by hand
        del windows[name]
        self._save(windows)
