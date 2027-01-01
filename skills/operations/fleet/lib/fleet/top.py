"""`fleet top`: an htop-style view of one realm. Reads the ledger only, so it costs no tokens."""
import curses
import os
import time

from . import ledger
from .broker import KINDS

STALL = 60
ORDER = {"held": 0, "review": 0, "stalled": 1, "running": 2, "checking": 3, "queued": 4, "failed": 5, "done": 6,
         "cancelled": 7}
HELP = "r refresh   s sort   a all/open   up/down select   Enter go to window   q quit"


def alive(pid) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def span(seconds) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"
    return f"{seconds // 60}:{seconds % 60:02d}"


def snapshot(realm, now=None, is_alive=alive) -> dict:
    now = now or time.time()
    db = ledger.read_only(realm.db)
    try:
        jobs = [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 200")]
        events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY ts DESC LIMIT 5")]
        open_writes = "SELECT * FROM writes WHERE state IN ('asked', 'unsure') ORDER BY id"
        writes = [dict(r) for r in db.execute(open_writes)]
        workers = [dict(r) for r in db.execute("SELECT * FROM workers ORDER BY name")]
        spent, done = ledger.spent_today(db), ledger.done_today(db)
        for job in jobs:
            job["why"] = ledger.waiting_for(db, job, realm.day_budget_usd) if job["state"] == "queued" else ""
    finally:
        db.close()
    pids = {w["name"]: w["pid"] for w in workers}
    for job in jobs:
        dead = job["worker"] in pids and not is_alive(pids[job["worker"]])
        silent = now - (job["beat"] or now) > STALL
        if job["state"] == "running" and (dead or silent):
            job["state"] = "stalled"
    busy = {j["worker"]: j["id"] for j in jobs if j["state"] == "running"}
    for worker in workers:
        up = is_alive(worker["pid"])
        worker["state"] = "gone" if not up else f"#{busy[worker['name']]}" if worker["name"] in busy else "idle"
    roles = {(w["epic"], w["role"]) for w in workers if w["state"] != "gone"}
    for job in jobs:
        if job["state"] == "queued" and not job["why"] and (job["epic"], KINDS[job["kind"]]) not in roles:
            job["why"] = f"no {KINDS[job['kind']]} running"
    return {"now": now, "jobs": jobs, "events": events, "workers": workers, "spent": spent, "done": done,
            "writes": writes}


def rank(jobs, by="need", everything=False):
    """Jobs that need a person come first."""
    shown = [j for j in jobs if everything or j["state"] not in ("done", "cancelled")]
    keys = {"need": lambda j: (ORDER[j["state"]], j["id"]), "cost": lambda j: -j["cost"], "new": lambda j: -j["id"]}
    return sorted(shown, key=keys[by])


def render(realm, snap, width, by="need", everything=False):
    """Returns (style, text) lines, the jobs shown in order, and the line the first job is on."""
    count = {}
    for job in snap["jobs"]:
        count[job["state"]] = count.get(job["state"], 0) + 1
    stamp = time.strftime("%a %b %-d %-I:%M:%S %p %Z", time.localtime(snap["now"]))
    done = snap["done"]
    each = f"${snap['spent'] / done:.2f} per job finished today" if done else "nothing finished today"
    lines = [
        ("title", f" fleet top   {realm.name.upper()}   {stamp}   sort: {by}"),
        ("", " Jobs     " + "  ".join(f"{s} {count[s]}" for s in ORDER if s in count)),
        ("", f" Spend    ${snap['spent']:.2f} of ${realm.day_budget_usd:.2f} today   {each}"),
        ("", " Workers  " + ("  ".join(f"{w['name']}:{w['state']}" for w in snap["workers"]) or "none")),
        ("title", f" {'ID':>4} {'ROLE':<10} {'STATE':<9} {'FOR':>7} {'TRY':>3} {'COST':>6}  {'WORKER':<12} JOB"),
    ]
    for write in snap["writes"]:
        need = "needs your yes" if write["state"] == "asked" else "check by hand: may have happened"
        lines.insert(-1, ("bad", f" D{write['id']} {write['action']} for #{write['job']} {need}"
                                 f"   fleet decide {realm.name} {write['id']}"))
    first = len(lines)
    jobs = rank(snap["jobs"], by, everything)
    for job in jobs:
        since = job["started"] if job["state"] in ("running", "stalled") else job["finished"] or job["created"]
        style = {
            "held": "bad", "review": "bad", "stalled": "bad", "failed": "bad", "running": "good",
        }.get(job["state"], "")
        why = f"[{job['why']}] " if job.get("why") else ""
        epic = f"{job['epic']}: " if job["epic"] else ""
        style = "bad" if why.startswith(("[blocked", "[day", "[no")) else style
        lines.append((style, f" {job['id']:>4} {KINDS[job['kind']]:<10} {job['state']:<9} "
                             f"{span(snap['now'] - since):>7} {job['attempt']:>3} {job['cost']:>6.2f}  "
                             f"{job['worker']:<12} {why}{epic}{job['title']}"))
    lines.append(("title", " RECENT"))
    for event in snap["events"]:
        when = time.strftime("%-I:%M:%S %p", time.localtime(event["ts"]))
        lines.append(("", f" {when:>11}  #{event['job'] or '-'} {event['text']}"))
    lines.append(("title", " " + HELP))
    shown = [(style, "".join(c if c.isprintable() else " " for c in text)[: width - 1]) for style, text in lines]
    return shown, jobs, first


def scroll(lines, first, at, height):
    """Drop jobs from the top of the list until the selected one fits. Returns the lines and the selected row."""
    over = max(0, first + at + 1 - height)
    return lines[:first] + lines[first + over:], first + at - over


def run(realm, windows, every=5):
    curses.wrapper(_screen, realm, windows, every)


def _screen(screen, realm, windows, every):
    curses.curs_set(0)
    curses.use_default_colors()
    for pair, color in ((1, curses.COLOR_RED), (2, curses.COLOR_GREEN)):
        curses.init_pair(pair, color, -1)
    styles = {"title": curses.A_REVERSE, "bad": curses.color_pair(1) | curses.A_BOLD, "good": curses.color_pair(2)}
    sorts, by, everything, at = ["need", "cost", "new"], "need", False, 0
    screen.timeout(every * 1000)
    while True:
        height, width = screen.getmaxyx()
        lines, jobs, first = render(realm, snapshot(realm), width, by, everything)
        at = max(0, min(at, len(jobs) - 1))
        lines, row = scroll(lines, first, at, height)
        screen.erase()
        for y, (style, text) in enumerate(lines[:height]):
            look = styles.get(style, 0) | (curses.A_UNDERLINE if jobs and y == row else 0)
            screen.addnstr(y, 0, text.ljust(width - 1) if style == "title" else text, width - 1, look)
        screen.refresh()
        key = screen.getch()
        if key == ord("q"):
            return
        if key == ord("s"):
            by = sorts[(sorts.index(by) + 1) % len(sorts)]
        elif key == ord("a"):
            everything = not everything
        elif key == curses.KEY_DOWN:
            at += 1
        elif key == curses.KEY_UP:
            at -= 1
        elif key in (10, 13, curses.KEY_ENTER) and jobs:
            try:
                windows.focus(jobs[at]["worker"])
            except OSError:
                pass  # the window was closed by hand
