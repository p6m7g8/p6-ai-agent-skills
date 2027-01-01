"""What a dispatcher's window shows: job control, not the model's transcript. It reads the ledger only."""
import json
import threading
import time

from . import broker, ledger
from .handover import clean

LOCK = threading.Lock()


def say(text):
    with LOCK:  # the watcher thread and the runner both print here, one whole block at a time
        print(text, flush=True)


def short(text, size=70) -> str:
    """Model or stranger text on one line."""
    one = " ".join(clean(str(text)).split())
    return one[:size - 1] + "…" if len(one) > size else one


def stamp(now=None) -> str:
    return time.strftime("%-I:%M:%S %p", time.localtime(now))


def span(seconds) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def safely(work, *args):
    """The display must never break the work, whatever goes wrong in it."""
    try:
        return work(*args)
    except Exception:  # noqa: BLE001
        return None


def command(realm, job_id, state) -> str:
    """What a person can do about a job, or an empty string."""
    name = realm.name
    if state == "held":
        return f"fleet accept {name} {job_id}  or  fleet cancel {name} {job_id}"
    if state in ("failed", "review"):
        return f"fleet show {name} {job_id}"
    return ""


def job_line(row, note="", indent="    ") -> str:
    text = f"{indent}#{row['id']} {row['kind']:<8} {row['state']:<9} {short(row['title'])}"
    return f"{text}   {note}" if note else text


def children(db, goal_id) -> list:
    return db.execute("SELECT * FROM jobs WHERE parent = ? ORDER BY id", (goal_id,)).fetchall()


def header(job, found) -> list:
    turn, tries = job["round"] + 1, job["attempt"] - job["base"]
    end = "   report only" if turn > broker.MAX_ROUNDS else ""
    again = f"   try {tries}" if tries > 1 else ""
    lines = [f"\n=== goal #{job['id']}  {short(job['title'], 60)}   round {min(turn, broker.MAX_ROUNDS)}"
             f" of {broker.MAX_ROUNDS}{end}{again}"]
    return lines + [job_line(row, indent="  came back: ") for row in found]


def opened(realm, job) -> set:
    """Print the header of a goal that was just taken. Returns the ids of the jobs it already had."""
    db = ledger.read_only(realm.db)
    try:
        found = children(db, job["id"])
    finally:
        db.close()
    say("\n".join(header(job, found)))
    return {row["id"] for row in found}


def outcome(db, realm, goal_id, before, cost) -> list:
    """What the broker really did with the round's reply, read from the ledger."""
    goal = db.execute("SELECT state, result, feedback FROM jobs WHERE id = ?", (goal_id,)).fetchone()
    new = [row for row in children(db, goal_id) if row["id"] not in before]
    paid = f"   ${cost:.2f}"
    if goal["state"] == "done":
        return [f"  report{paid}", *("    " + line for line in clean(goal["result"])[:4000].splitlines())]
    if new:
        lines = [f"  planned {len(new)} job{'s' * (len(new) != 1)}{paid}"]
        for row in new:
            why = ledger.waiting_for(db, row, realm.day_budget_usd) if row["state"] == "queued" else ""
            lines.append(job_line(row, command(realm, row["id"], row["state"]) or why))
        return lines
    why = short(goal["feedback"] or goal["result"] or "no reason was given", 300)
    if goal["state"] == "queued":
        return [f"  not accepted: {why}{paid}", "  it will try again"]
    return [f"  goal {goal['state']}: {why}{paid}", "  " + command(realm, goal_id, goal["state"])]


def closed(realm, job, before, cost):
    db = ledger.read_only(realm.db)
    try:
        lines = outcome(db, realm, job["id"], before, cost)
    finally:
        db.close()
    say("\n".join(line for line in lines if line.strip()))


class Thinking:
    """Stands in for the raw transcript: counts the steps and now and then says it is still working."""

    def __init__(self, every=30, clock=time.monotonic):
        self.every, self.clock, self.steps = every, clock, 0
        self.began = self.last = clock()

    def __call__(self, line) -> dict:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return {}
        if not isinstance(event, dict):
            return {}
        if event.get("type") == "assistant":
            parts = event.get("message", {}).get("content", [])
            self.steps += sum(1 for p in parts if isinstance(p, dict) and p.get("type") == "tool_use")
            if self.clock() - self.last >= self.every:
                self.last = self.clock()
                say(self.summary())
        return event if event.get("type") == "result" else {}

    def summary(self) -> str:
        return f"  thinking  {span(self.clock() - self.began)}, {self.steps} steps"
