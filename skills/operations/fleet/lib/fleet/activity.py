"""What a running Claude is doing now, for `fleet top` only.

The runner feeds each line of Claude's stream-json output to a Tracker. It keeps the current tool (or the latest
words), and the subagents and background tasks that are still running, in a small file `jobs/ID.ATTEMPT.now` beside
the job's box. The text comes from a model or from outside: it is cleaned and cut when written and again when read,
and it goes nowhere else (not to an alert, the ledger, a log, `fleet status`, or any model). Nothing here may raise
into the runner or slow it."""
import json
import os
import threading
import time

MAX_TASKS = 8
NOW_LEN, TASK_LEN, HINT_LEN = 100, 60, 50
EVERY = 1.0  # seconds between writes
MAX_FILE = 20_000
BACKGROUND = ("Bash", "Agent", "Task")
SUBAGENT = ("Agent", "Task")
HINTS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")
ENDS = {"completed", "complete", "failed", "killed", "cancelled", "canceled", "stopped", "error", "done"}
ACTIVE = {"running", "pending", "started", "in_progress", "active"}


def tidy(text, cap) -> str:
    """One short line of plain characters. Anything that is not text gives an empty line."""
    if not isinstance(text, str):
        return ""
    text = "".join(c if c.isprintable() else " " for c in text[: cap * 4])  # controls, escapes, bidi, newlines
    return " ".join(text.split())[:cap]


def hint(params) -> str:
    if isinstance(params, dict):
        for key in HINTS:
            if isinstance(params.get(key), str):
                return tidy(params[key], HINT_LEN)
    return ""


def label(name, params) -> str:
    return tidy(f"{tidy(name, 30)} {hint(params)}", NOW_LEN)


class Tracker:
    """Call `feed(line)` for each output line and `close()` at the end. Neither raises."""

    def __init__(self, path, job=0, attempt=0, clock=time.time):
        self.path, self.job, self.attempt, self.clock = path, job, attempt, clock
        self.tools, self.words, self.tasks, self.alias = {}, "", {}, {}
        self.lock, self.dirty, self.last, self.timer, self.closed = threading.Lock(), False, 0.0, None, False

    def feed(self, line):
        try:
            event = json.loads(line)
            with self.lock:
                if isinstance(event, dict) and not self.closed:
                    self.dirty = self.see(event) or self.dirty
            self.flush()
        except Exception:  # bad input, a full disk: the run goes on
            pass

    def see(self, event) -> bool:
        kind, inside = event.get("type"), event.get("parent_tool_use_id")
        message = event.get("message")
        parts = message.get("content") if isinstance(message, dict) else None
        parts = [p for p in parts if isinstance(p, dict)] if isinstance(parts, list) else []
        if kind == "result":
            changed = bool(self.tasks or self.tools)
            self.tools, self.tasks, self.alias = {}, {}, {}
            return changed
        if kind == "system":
            return self.system(event)
        if kind == "assistant":
            return self.said(parts, inside)
        if kind == "user" and not inside:
            for part in parts:
                if part.get("type") == "tool_result" and isinstance(part.get("tool_use_id"), str):
                    self.tools.pop(part["tool_use_id"], None)
                    task = self.tasks.get(part["tool_use_id"])
                    if task and not task["bg"]:  # a foreground run ends at its result; a background one does not
                        del self.tasks[part["tool_use_id"]]
            return True
        return False

    def said(self, parts, inside) -> bool:
        changed = False
        for part in parts:
            kind = part.get("type")
            if kind in ("text", "thinking"):
                words = tidy(part.get("text") if kind == "text" else part.get("thinking"), NOW_LEN)
                if words and inside in self.tasks:
                    self.tasks[inside]["now"] = words
                elif words and not inside:
                    self.words = words
                changed = changed or bool(words)
            elif kind == "tool_use":
                name, params, ident = part.get("name"), part.get("input"), part.get("id")
                if inside:
                    if inside in self.tasks:
                        self.tasks[inside]["now"] = label(name, params)
                        changed = True
                    continue
                if isinstance(ident, str):
                    self.tools[ident] = label(name, params)
                    if name in BACKGROUND and isinstance(params, dict) and (
                            name in SUBAGENT or params.get("run_in_background") is True):
                        self.add(ident, params.get("description") or params.get("subagent_type") or hint(params),
                                 params.get("run_in_background") is True)
                    changed = True
        return changed

    def add(self, key, text, background):
        if key not in self.tasks and len(self.tasks) < MAX_TASKS:
            self.tasks[key] = {"text": tidy(text, TASK_LEN) or "task", "now": "", "bg": background}

    def system(self, event) -> bool:
        sub, task_id, use = event.get("subtype"), event.get("task_id"), event.get("tool_use_id")
        if not isinstance(task_id, str) or not sub or not str(sub).startswith("task_"):
            return False
        key = use if isinstance(use, str) and use in self.tasks else self.alias.get(task_id, task_id)
        if isinstance(use, str) and use in self.tasks:
            self.alias[task_id] = use  # one task known by both of its ids stays one row
        if sub == "task_started":
            if key not in self.tasks:
                self.add(key, event.get("description"), True)
            elif self.tasks[key]["bg"] is False and event.get("description"):
                self.tasks[key]["text"] = tidy(event.get("description"), TASK_LEN) or self.tasks[key]["text"]
        elif sub == "task_progress" and key in self.tasks:
            now = event.get("last_tool_name") or event.get("summary") or ""
            self.tasks[key]["now"] = tidy(now, NOW_LEN) or self.tasks[key]["now"]
            if event.get("description"):
                self.tasks[key]["text"] = tidy(event["description"], TASK_LEN) or self.tasks[key]["text"]
        elif sub == "task_notification" and key in self.tasks:
            if str(event.get("status", "")).lower() not in ACTIVE:
                del self.tasks[key]
        elif sub == "task_updated" and key in self.tasks:
            patch = event.get("patch")
            if isinstance(patch, dict) and str(patch.get("status", "")).lower() in ENDS:
                del self.tasks[key]
        else:
            return False
        return True

    def state(self) -> dict:
        now = next(reversed(self.tools.values()), "") if self.tools else self.words
        return {"v": 1, "job": self.job, "attempt": self.attempt, "ts": self.clock(), "now": now,
                "tasks": [{"text": t["text"], "now": t["now"]} for t in self.tasks.values()]}

    def flush(self, force=False):
        """Write at most once a second. What could not be written yet is written by a timer, so it is not lost."""
        with self.lock:
            if not self.dirty or self.closed:
                return
            wait = EVERY - (self.clock() - self.last)
            if wait > 0 and not force:
                if self.timer is None:
                    self.timer = threading.Timer(wait, self.later)
                    self.timer.daemon = True
                    self.timer.start()
                return
            self.dirty, self.last = False, self.clock()
            self.write(json.dumps(self.state()))  # under the lock, so that close() cannot be followed by a write

    def later(self):
        try:
            self.timer = None
            self.flush(force=True)
        except Exception:
            pass

    def write(self, data):
        temp = self.path.with_name(self.path.name + "tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(data)
        os.replace(temp, self.path)

    def close(self):
        """Remove the file: the run has ended."""
        try:
            with self.lock:
                self.closed = True
                timer, self.timer = self.timer, None
            if timer:
                timer.cancel()
            for path in (self.path, self.path.with_name(self.path.name + "tmp")):
                path.unlink(missing_ok=True)
        except Exception:
            pass


def read(path, now, attempt=None) -> dict:
    """The file's content, cleaned again, or {} if it is missing, odd, half written, old, or of another attempt."""
    try:
        with open(path, "rb") as source:
            raw = source.read(MAX_FILE + 1)
        data = json.loads(raw) if len(raw) <= MAX_FILE else None
        if not isinstance(data, dict) or attempt is not None and data.get("attempt") != attempt:
            return {}
        stamp = data.get("ts")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not -60 < now - stamp < 3600:
            return {}
        tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
        tasks = [{"text": tidy(t.get("text"), TASK_LEN), "now": tidy(t.get("now"), NOW_LEN)}
                 for t in tasks[:MAX_TASKS] if isinstance(t, dict)]
        return {"now": tidy(data.get("now"), NOW_LEN), "tasks": tasks}
    except Exception:  # not there, not JSON, a huge number: nothing to show
        return {}
