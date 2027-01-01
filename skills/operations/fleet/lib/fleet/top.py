"""`fleet top`: an htop-style view of one realm. Reads the ledger and windows.json only, so it costs no tokens."""
import curses
import os
import time

from . import launcher, ledger, look
from .broker import KINDS
from .launcher import Windows

STALL = 60
DAY = 86400
ORDER = {"held": 0, "review": 0, "stalled": 1, "running": 2, "checking": 3, "queued": 4, "underway": 5, "waiting": 6,
         "failed": 7, "done": 8, "cancelled": 9}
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


def windows_of(realm) -> set:
    """Names of the windows this fleet opened and has not closed. Missing or unreadable means none."""
    try:
        return set(Windows(realm).all())
    except (OSError, ValueError, TypeError):
        return set()


def is_recent(db, job, now) -> bool:
    """A failed job is done with once the top job above it (a check's parent is a work job, whose parent is the goal)
    has ended. One with no parent stays a day after it finished, so a person sees it."""
    seen, row = {job["id"]}, job
    while row["parent"] is not None and row["parent"] not in seen:
        seen.add(row["parent"])
        up = db.execute("SELECT id, parent, state FROM jobs WHERE id = ?", (row["parent"],)).fetchone()
        if up is None:
            break
        row = up
    if row is job:
        return now - (job["finished"] or job["created"]) > DAY
    return row["state"] in ledger.ENDED


def snapshot(realm, now=None, is_alive=alive) -> dict:
    """The ledger as the view needs it. A failed job is `recent` once its goal has ended, or a day after it finished
    when it has no goal. A dead worker stays listed, as `lost`, only if its window is still open or it holds a job."""
    now = now or time.time()
    db = ledger.read_only(realm.db)
    try:
        jobs = [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 200")]
        events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY ts DESC LIMIT 5")]
        open_writes = "SELECT * FROM writes WHERE state IN ('asked', 'unsure') ORDER BY id"
        writes = [dict(r) for r in db.execute(open_writes)]
        workers = [dict(r) for r in db.execute("SELECT * FROM workers ORDER BY name")]
        holders = {r[0] for r in db.execute("SELECT worker FROM jobs WHERE state = 'running'")}
        spent, done = ledger.spent_today(db), ledger.done_today(db)
        for job in jobs:
            job["why"] = ledger.waiting_for(db, job, realm.day_budget_usd) if job["state"] == "queued" else ""
            job["state"] = ledger.shown_state(db, job, job["why"])
            if job["state"] == "failed":
                job["recent"] = is_recent(db, job, now)
    finally:
        db.close()
    up = {w["name"]: is_alive(w["pid"]) for w in workers}
    for job in jobs:
        dead = job["worker"] in up and not up[job["worker"]]
        silent = now - (job["beat"] or now) > STALL
        if job["state"] == "running" and (dead or silent):
            job["state"] = "stalled"
    busy = {j["worker"]: j["id"] for j in jobs if j["state"] == "running"}
    opened = windows_of(realm)
    for worker in workers:
        name = worker["name"]
        worker["state"] = "lost" if not up[name] else f"#{busy[name]}" if name in busy else "idle"
    roles = {(w["epic"], w["role"]) for w in workers if w["state"] != "lost"}
    workers = [w for w in workers if w["state"] != "lost" or w["name"] in opened or w["name"] in holders]
    for job in jobs:
        if job["state"] == "queued" and not job["why"] and (job["epic"], KINDS[job["kind"]]) not in roles:
            job["why"] = f"no {KINDS[job['kind']]} running"
    return {"now": now, "jobs": jobs, "events": events, "workers": workers, "spent": spent, "done": done,
            "writes": writes}


def finished(job) -> bool:
    return job["state"] in ("done", "cancelled") or bool(job.get("recent"))


def rank(jobs, by="need"):
    """Jobs that need a person come first. Finished jobs are not listed here; they go under RECENT."""
    shown = [j for j in jobs if not finished(j)]
    keys = {"need": lambda j: (ORDER[j["state"]], j["id"]), "cost": lambda j: -j["cost"], "new": lambda j: -j["id"]}
    return sorted(shown, key=keys[by])


def render(realm, snap, width, by="need", everything=False, fancy=False, tick=0, height=None):
    """Returns (style, text) lines, the rows you can select and the line the first table row is on.

    A row is (job, first line, end line, in the table). Text is wrapped to the width, never cut, unless the window is
    very narrow. Plain by default: ASCII and no animation. The screen asks for fancy. Finished jobs are listed under
    RECENT: all of them if everything is set, else 5, or as many as fill the height. With a height the help line is
    on the last line."""
    sym = look.FANCY if fancy else look.PLAIN
    now, clean, fit, size = snap["now"], look.clean, look.fit, width - 1

    def mark(state):
        return look.SPIN[tick % len(look.SPIN)] if fancy and state == "running" else sym[state]

    lines, jobs = [], rank(snap["jobs"], by)

    def add(style, text, indent="    ", rest=None):
        lines.extend((style if n == 0 else rest or style, part) for n, part in enumerate(look.wrap(text, size, indent)))

    count = {}
    for job in snap["jobs"]:
        if job in jobs or job["state"] in ("done", "cancelled"):
            count[job["state"]] = count.get(job["state"], 0) + 1
    stamp = time.strftime("%a %b %-d %-I:%M:%S %p %Z", time.localtime(now))
    done, budget = snap["done"], realm.day_budget_usd
    each = f"${snap['spent'] / done:.2f} per job finished today" if done else "nothing finished today"
    bar, pct, level = look.meter(snap["spent"], budget, 16, fancy)
    chips = [f"[{w['name']} {w['state']}]" for w in snap["workers"]] or ["none"]
    lines.append(("title", f" {'◆ ' if fancy else ''}fleet top   {realm.name.upper()}   {stamp}   sort: {by}"))
    lines.extend(("counts", t) for t in look.pack(
        " Jobs     ", [f"{mark(s)} {s} {count[s]}" for s in ORDER if s in count], size))
    add(level, f" Spend    {bar} {pct}  ${snap['spent']:.2f} of ${budget:.2f} today   {each}", " " * 10)
    lines.extend(("chips", t) for t in look.pack(" Workers  ", chips, size))
    if snap["writes"]:
        lines.append(("bad", look.rule("NEEDS YOUR DECISION", width, fancy)))
    for write in snap["writes"]:
        need = "needs your yes" if write["state"] == "asked" else "check by hand: may have happened"
        add("bad", f" {'▶' if fancy else '>'} D{write['id']} {write['action']} for #{write['job']} {need}"
                   f"   fleet decide {realm.name} {write['id']}")
    if fancy:
        lines.append(("rule", look.rule("JOBS", width, fancy)))
    wide = width >= 80
    role, tries, worker = (f"{'ROLE':<10} ", f" {'TRY':>3}", f"{'WORKER':<12} ") if wide else ("", "", "")
    lines.append(("head" if fancy else "title",
                  f" S {'ID':>4} {role}{'STATE':<9} {'FOR':>7}{tries} {'COST':>6}  {worker}JOB"))
    first, rows = len(lines), []
    for job in jobs:
        since = job["started"] if job["state"] in ("running", "stalled") else job["finished"] or job["created"]
        why = f"[{clean(job['why'])}] " if job.get("why") else ""
        epic = f"{clean(job['epic'])}: " if job["epic"] else ""
        bad = "bad" if why.startswith(("[blocked", "[day", "[no")) else "dim"
        cols = (f"{KINDS[job['kind']]:<10} ", f" {job['attempt']:>3}", f"{fit(clean(job['worker']), 12)} ")
        role, tries, worker = cols if wide else ("", "", "")
        head = f" {mark(job['state'])} {job['id']:>4} {role}"
        prefix = (f"{head}{job['state']:<9} {span(now - since):>7}{tries} {job['cost']:>6.2f}  {worker}")
        style = f"job:{job['state']}:{len(head)}:{len(prefix)}:{len(why)}:{len(epic)}:{bad}"
        start = len(lines)
        add(style, f"{prefix}{why}{epic}{clean(job['title'])}", " " * look.width(prefix), "name")
        rows.append((job, start, len(lines), True))
    done_rows = sorted((j for j in snap["jobs"] if finished(j)), key=lambda j: -(j["finished"] or j["created"]))
    events = []
    for event in snap["events"]:
        when = time.strftime("%-I:%M:%S %p", time.localtime(event["ts"]))
        text = f" {'⋯' if fancy else ':'}{when:>11}  #{event['job'] or '-'} {clean(event['text'])}"
        events.extend(("info" if fancy else "", t) for t in look.wrap(text, size, " " * 16))
    recent = []
    for job in done_rows:
        text = (f" {sym[job['state']]} {job['id']:>4} {job['state']:<9} "
                f"{look.ago(now - (job['finished'] or job['created'])):>8} ${job['cost']:>6.2f}  {clean(job['title'])}")
        recent.append([("dim", t) for t in look.wrap(text, size, " " * 36)])
    if everything:
        shown = len(recent)
    elif height is None:
        shown = 5
    else:
        room, shown = height - len(lines) - 1 - len(events) - 1, 0
        while shown < len(recent) and (shown < 3 or sum(map(len, recent[: shown + 1])) <= room):
            shown += 1
    shown = min(shown, len(recent))
    more = f"{shown} of {len(done_rows)}" if shown < len(done_rows) else f"{len(done_rows)}"
    lines.append(("rule" if fancy else "title", look.rule(f"RECENT  {more} finished" if done_rows else "RECENT", width,
                                                           fancy)))
    for job, text in zip(done_rows[:shown], recent):
        rows.append((job, len(lines), len(lines) + len(text), False))
        lines.extend(text)
    lines.extend(events)
    if height is not None:
        lines.extend([("", "")] * (height - len(lines) - 1))
    lines.append(("title", " " + HELP))
    return [(style, fit(clean(text), size).rstrip()) for style, text in lines], rows, first


def scroll(lines, first, item, height):
    """Drop body lines from the top until the selected row fits, keeping the header and the last (help) line.

    item is the (start, stop) lines of the selected row, or None. Returns the lines and the selected (start, stop)."""
    if len(lines) <= height:
        return lines, item
    head = min(first, max(0, height - 2))
    room = max(1, height - head - 1)
    start, stop = item or (first, first)
    over = min(start - first, max(0, stop - first - room))
    shown = lines[:head] + lines[first + over : min(first + over + room, len(lines) - 1)] + lines[-1:]
    return shown, (start - over - first + head, stop - over - first + head)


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
        lines, items, first = render(realm, dict(snap, now=time.time()), width, by, everything, fancy, tick, height)
        at = max(0, min(at, len(items) - 1)) if items else -1
        lines, rows = scroll(lines, first, items[at][1:3] if items else None, height)
        screen.erase()
        for y, (style, text) in enumerate(lines[:height]):
            if width < 2:
                break
            chosen = rows is not None and rows[0] <= y < rows[1]
            if style == "title" or chosen:
                text = look.fit(text, width - 1)
            _put(screen, y, text, style, {**attrs, "line": curses.A_REVERSE if chosen else 0}, width - 1)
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
        elif key in (10, 13, curses.KEY_ENTER) and items and items[at][3]:
            try:
                windows.focus(items[at][0]["worker"])
            except OSError:
                pass  # the window was closed by hand
