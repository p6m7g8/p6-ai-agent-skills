"""`fleet top`: an htop-style view of one realm. Reads the ledger only, so it costs no tokens."""
import curses
import os
import time

from . import launcher, ledger, look
from .broker import KINDS

STALL = 60
ORDER = {"held": 0, "review": 0, "stalled": 1, "running": 2, "checking": 3, "queued": 4, "failed": 5, "done": 6,
         "cancelled": 7}
HELP = "r refresh   s sort   a all recent   up/down select   Enter go to window   q quit"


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


def rank(jobs, by="need"):
    """Jobs that need a person come first. Finished jobs are not listed here; they go under RECENT."""
    shown = [j for j in jobs if j["state"] not in ("done", "cancelled")]
    keys = {"need": lambda j: (ORDER[j["state"]], j["id"]), "cost": lambda j: -j["cost"], "new": lambda j: -j["id"]}
    return sorted(shown, key=keys[by])


def render(realm, snap, width, by="need", everything=False, fancy=False, tick=0, height=None):
    """Returns (style, text) lines, the jobs shown in order, and the line the first job is on.

    Plain by default: ASCII and no animation. The screen asks for fancy. Finished jobs are listed under RECENT,
    all of them if everything is set, else as many as fit."""
    sym = look.FANCY if fancy else look.PLAIN
    now, clean, fit = snap["now"], look.clean, look.fit

    def mark(state):
        return look.SPIN[tick % len(look.SPIN)] if fancy and state == "running" else sym[state]

    count = {}
    for job in snap["jobs"]:
        count[job["state"]] = count.get(job["state"], 0) + 1
    stamp = time.strftime("%a %b %-d %-I:%M:%S %p %Z", time.localtime(now))
    done, budget = snap["done"], realm.day_budget_usd
    each = f"${snap['spent'] / done:.2f} per job finished today" if done else "nothing finished today"
    bar, pct, level = look.meter(snap["spent"], budget, 16, fancy)
    chips = "  ".join(f"[{w['name']} {w['state']}]" for w in snap["workers"]) or "none"
    lines = [
        ("title", f" {'◆ ' if fancy else ''}fleet top   {realm.name.upper()}   {stamp}   sort: {by}"),
        ("counts", " Jobs     " + "  ".join(f"{mark(s)} {s} {count[s]}" for s in ORDER if s in count)),
        (level, f" Spend    {bar} {pct}  ${snap['spent']:.2f} of ${budget:.2f} today   {each}"),
        ("chips", " Workers  " + chips),
    ]
    if snap["writes"]:
        lines.append(("bad", look.rule("NEEDS YOUR DECISION", width, fancy)))
    for write in snap["writes"]:
        need = "needs your yes" if write["state"] == "asked" else "check by hand: may have happened"
        lines.append(("bad", f" {'▶' if fancy else '>'} D{write['id']} {write['action']} for #{write['job']} {need}"
                             f"   fleet decide {realm.name} {write['id']}"))
    if fancy:
        lines.append(("rule", look.rule("JOBS", width, fancy)))
    wide = width >= 80
    role, tries, worker = (f"{'ROLE':<10} ", f" {'TRY':>3}", f"{'WORKER':<12} ") if wide else ("", "", "")
    lines.append(("head" if fancy else "title",
                  f" S {'ID':>4} {role}{'STATE':<9} {'FOR':>7}{tries} {'COST':>6}  {worker}JOB"))
    first = len(lines)
    jobs = rank(snap["jobs"], by)
    for job in jobs:
        since = job["started"] if job["state"] in ("running", "stalled") else job["finished"] or job["created"]
        style = look.STYLE[job["state"]]
        why = f"[{clean(job['why'])}] " if job.get("why") else ""
        epic = f"{clean(job['epic'])}: " if job["epic"] else ""
        style = "bad" if why.startswith(("[blocked", "[day", "[no")) else style
        cols = (f"{KINDS[job['kind']]:<10} ", f" {job['attempt']:>3}", f"{fit(clean(job['worker']), 12)} ")
        role, tries, worker = cols if wide else ("", "", "")
        lines.append((style, f" {mark(job['state'])} {job['id']:>4} {role}{job['state']:<9} {span(now - since):>7}"
                             f"{tries} {job['cost']:>6.2f}  {worker}{why}{epic}{clean(job['title'])}"))
    finished = sorted((j for j in snap["jobs"] if j["state"] in ("done", "cancelled")),
                      key=lambda j: -(j["finished"] or j["created"]))
    room = 5 if height is None else max(3, min(10, height // 4))
    shown = finished if everything else finished[:room]
    more = f"{len(shown)} of {len(finished)}" if len(shown) < len(finished) else f"{len(finished)}"
    lines.append(("rule" if fancy else "title", look.rule(f"RECENT  {more} finished" if finished else "RECENT", width,
                                                           fancy)))
    for job in shown:
        lines.append(("dim", f" {sym[job['state']]} {job['id']:>4} {job['state']:<9} "
                             f"{look.ago(now - (job['finished'] or job['created'])):>8} ${job['cost']:>6.2f}  "
                             f"{clean(job['title'])}"))
    for event in snap["events"]:
        when = time.strftime("%-I:%M:%S %p", time.localtime(event["ts"]))
        lines.append(("info" if fancy else "", f" {'⋯' if fancy else ':'}{when:>11}  #{event['job'] or '-'} "
                                               f"{clean(event['text'])}"))
    lines.append(("title", " " + HELP))
    return [(style, fit(clean(text), width - 1).rstrip()) for style, text in lines], jobs, first


def scroll(lines, first, at, height):
    """Drop jobs from the top of the list until the selected one fits. Returns the lines and the selected row."""
    if at < 0:
        return lines, -1
    over = min(at, max(0, first + at + 1 - height))
    return lines[:first] + lines[first + over:], first + at - over


def run(realm, windows, every=5):
    launcher.announce(realm, "top")  # before curses takes the screen
    curses.wrapper(_screen, realm, windows, every)


def _put(screen, y, text, style, attr, size):
    """Draw one line in pieces, each with its own color. A line never reaches the bottom-right cell."""
    x = 0
    for piece, part in look.spans(style, text):
        try:
            screen.addstr(y, x, part[: max(0, size - x)], attr[piece] | attr["line"])
        except curses.error:
            return
        x += look.width(part)


def _screen(screen, realm, windows, every):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    attrs, fancy = look.styles(curses), look.can_unicode()
    sorts, by, everything, at, snap, taken, tick = ["need", "cost", "new"], "need", False, 0, None, 0, 0
    screen.timeout(250)
    while True:
        height, width = screen.getmaxyx()
        if snap is None or time.time() - taken >= every:
            snap, taken = snapshot(realm), time.time()
        lines, jobs, first = render(realm, dict(snap, now=time.time()), width, by, everything, fancy, tick, height)
        at = max(0, min(at, len(jobs) - 1)) if jobs else -1
        lines, row = scroll(lines, first, at, height)
        screen.erase()
        for y, (style, text) in enumerate(lines[:height]):
            if width < 2:
                break
            if style == "title" or y == row:
                text = look.fit(text, width - 1)
            _put(screen, y, text, style, {**attrs, "line": curses.A_REVERSE if y == row else 0}, width - 1)
        screen.refresh()
        key = screen.getch()
        tick += 1
        if key == ord("q"):
            return
        if key == ord("r"):
            taken = 0
        elif key == ord("s"):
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
