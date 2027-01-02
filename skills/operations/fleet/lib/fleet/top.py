"""`fleet top`: an htop-style view of one realm. Reads the ledger, windows.json and lock files only, so it costs no
tokens."""
import curses
import os
import time

from . import activity, launcher, ledger, look
from .broker import KINDS
from .launcher import Windows

STALL = 60
FAIL_SHOW = 10  # seconds a failed job stays on the screen
GRACE = 60  # seconds a window may take to say hello; the same as the scaler's
ORDER = {"held": 0, "review": 0, "stalled": 1, "running": 2, "checking": 3, "queued": 4, "underway": 5, "waiting": 6,
         "failed": 7, "done": 8, "cancelled": 9}
HELP = "r refresh   s sort   up/down select   Enter go to window   q quit"
HELPERS = launcher.HELPERS
LIVE = ("held", "queued", "running", "checking", "review")
KIND_ORDER = {"top": 0, "dispatcher": 1, "worker": 2, "checker": 3}
SHOWN = {"never": "not started", "up": "running", "child": ""}  # a state word the screen says another way
TROUBLE = ("lost", "dead", "stalled")
NOTES = {"dead": "ended without a clean stop; see its log", "unknown": "started before this version; restart it"}
STATE_W = 11
ETA_RUNS, ETA_MIN, ETA_CACHE, ETA_MAX = 20, 3, 60, 6 * 3600
NAME_W = 13
MODEL_W, EPIC_W, JOB_MIN = 26, 20, 30  # most cells a MODEL and an EPIC column take; least cells JOB keeps
CENTRAL = "central"
CLIMB = 30  # most rounds of reading parents that are not loaded
NEEDY = ("lost", "dead", "stalled", "held", "review")  # a group with one of these comes first under sort `need`
WINDOW_ORDER = {"lost": 0, "dead": 0, "unknown": 1, "starting": 3, "up": 5, "idle": 6, "never": 7, "stopped": 7}


def built_note(job, checks) -> str:
    """What a job in `checking` says: it is built, and who reviews it. Display only."""
    check = checks.get(job["id"])
    if check and check["state"] in ("running", "stalled") and check["worker"]:
        return f"built; {check['worker'].rpartition('.')[2]} is reviewing it"
    return "built; waits for a checker"


def checks_of(jobs) -> dict:
    """The check job that has not ended for each job, by the id of the job it checks."""
    return {j["parent"]: j for j in jobs if j["kind"] == "check" and j["state"] not in ledger.ENDED}


def shown_title(job) -> str:
    """A check's stored title is `check #N: title`; once a checker has it, the screen says what it does."""
    title, at = job["title"], job["kind"] == "check" and job["state"] in ("running", "stalled")
    return "reviewing " + title[6:] if at and title.startswith("check #") else title


def alive(pid) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OverflowError, ValueError, TypeError):
        return False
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


def wanted(realm) -> list:
    """The helpers this realm's config calls for: the same conditions as `up`, without asking for any login."""
    on = {"github-writer": bool(realm.github), "slack": bool(realm.slack_user), "inbox": bool(realm.inputs),
          "reader": bool(realm.lookups)}
    return [name for name in HELPERS if on.get(name, True)]


def helper_state(realm, name, is_alive=alive) -> str:
    """never, up, dead, stopped or unknown, from the pid the helper wrote in its lock file.

    Taking the lock here to test it could make a helper that starts at that moment think another copy runs."""
    try:
        with open(realm.state / f"{name}.lock", encoding="utf-8", errors="replace") as lock:
            text = lock.read(64).strip()
    except OSError:
        return "never"
    if text == "stopped":
        return "stopped"
    if text.isascii() and text.isdigit() and int(text) > 0:
        return "up" if is_alive(int(text)) else "dead"
    return "unknown"  # an empty file: a helper from before this was written


def typical(db, kind, model):
    """The median run time in seconds of the last ETA_RUNS done jobs of this kind and model, or None if fewer than
    ETA_MIN runs are known. A run is timed from the last `started by` event to the job's next event, so the wait for
    a claim, and for a checker, is not in it; a job that failed or was lost has a later start and is not done."""
    ids = [r[0] for r in db.execute("SELECT id FROM jobs WHERE state = 'done' AND kind = ? AND model = ?"
                                    " ORDER BY id DESC LIMIT ?", (kind, model, ETA_RUNS))]
    if len(ids) < ETA_MIN:
        return None
    seen = {}
    for job, ts, text in db.execute(f"SELECT job, ts, text FROM events WHERE job IN ({','.join('?' * len(ids))})"
                                    " ORDER BY job, ts, rowid", ids):
        seen.setdefault(job, []).append((ts, str(text)))
    runs = []
    for events in seen.values():
        at = max((i for i, (_, text) in enumerate(events) if text.startswith("started by ")), default=None)
        if at is not None and at + 1 < len(events) and 0 < events[at + 1][0] - events[at][0] < ETA_MAX:
            runs.append(events[at + 1][0] - events[at][0])
    runs.sort()
    return None if len(runs) < ETA_MIN else (runs[len(runs) // 2] + runs[(len(runs) - 1) // 2]) / 2


def eta_of(job, now) -> str:
    """`~4m` left, or `late` when the run has gone past the usual time, or nothing if there is no basis."""
    usual = job.get("usual")
    if not usual or job["state"] != "running" or not job["started"]:
        return ""
    left = usual - (now - job["started"])
    if left <= 0:
        return "late"
    return f"~{max(1, round(left / 60))}m" if left < 5400 else f"~{left / 3600:.1f}h"


def requests_of(jobs, kids, now, epic="") -> list:
    """The goals the user gave that have not ended, oldest first: a job with no parent (a goal, or a job given
    directly). Epic goals have a parent and show under their epic. An item from outside that is still held is not one
    of them. Review stays, as it waits for a person. `mine` keeps all goals of one epic, for an epic's own view."""
    out, checks = [], checks_of(jobs)
    for job in sorted(jobs, key=lambda j: j["id"]):
        goal = job["parent"] is None and job["kind"] in ("plan", "work", "research")
        goal = goal or bool(epic) and job["kind"] == "plan"
        if not goal or job["state"] in ("done", "failed", "cancelled", "held"):
            continue
        total, ended = kids.get(job["id"], (0, 0))
        if job["state"] == "running":
            how = "planning now" if job["kind"] == "plan" else "running now"
        elif job["state"] == "underway" and total:
            how = f"waits for its {total} jobs, {ended} ended"
        else:
            how = {"review": "needs you: review", "checking": built_note(job, checks),
                   "stalled": "stalled"}.get(job["state"], job["why"] or job["state"])
        out.append({"n": len(out) + 1, "id": job["id"], "created": job["created"], "how": how, "title": job["title"],
                    "state": job["state"]})
    return out


def roots_of(jobs, db=None) -> tuple:
    """The root goal of each loaded job, by id, and the rows of the ancestors that were not loaded.

    A job's root is found by climbing `parent`: a `plan`, or a job with no parent. A check has the job it checks as its
    parent, so it is under the same goal. Ancestors that are not in `jobs` are read in batches, one round for each
    level up and at most CLIMB rounds, with a read-only `db`; with none, only the loaded rows are used. A parent that
    is missing, or a chain that ends before the top, makes the highest known ancestor the root. In a cycle the lowest
    id in it is the root, so that every job in it agrees."""
    known = {j["id"]: j for j in jobs}
    extra, absent = {}, set()
    for _ in range(CLIMB if db is not None else 0):
        want = sorted({j["parent"] for j in known.values()} - {None} - known.keys() - absent)
        if not want:
            break
        for at in range(0, len(want), 400):
            part = want[at:at + 400]
            for row in db.execute("SELECT id, parent, kind, state, title, created, epic FROM jobs WHERE id IN "
                                  f"({','.join('?' * len(part))})", part):
                extra[row["id"]] = known[row["id"]] = dict(row)
        absent |= set(want) - known.keys()
    roots = {}
    for job in jobs:
        path, at = [], job
        while True:
            path.append(at["id"])
            up = at["parent"]
            if up is None or up not in known:
                roots[job["id"]] = at["id"]
                break
            if up in path:
                roots[job["id"]] = min(path[path.index(up):])
                break
            at = known[up]
    return roots, extra


def snapshot(realm, now=None, is_alive=alive, cache=None, epic="") -> dict:
    """The ledger as the view needs it, with one row for each window and each helper. A dead worker stays listed, as
    `lost`, only if its window is still open or it holds a job."""
    now = now or time.time()
    db = ledger.read_only(realm.db)
    try:
        marks = ",".join("?" * len(LIVE))
        jobs = [dict(r) for r in db.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) OR id > (SELECT COALESCE(MAX(id), 0) - 200 FROM jobs)"
            " ORDER BY id DESC", LIVE)]
        open_writes = "SELECT * FROM writes WHERE state IN ('asked', 'unsure') ORDER BY id"
        writes = [dict(r) for r in db.execute(open_writes)]
        workers = [dict(r) for r in db.execute("SELECT * FROM workers ORDER BY name")]
        holders = {r[0] for r in db.execute("SELECT worker FROM jobs WHERE state = 'running'")}
        spent, done = ledger.spent_today(db), ledger.done_today(db)
        for job in jobs:
            job["why"] = ledger.waiting_for(db, job, realm.day_budget_usd) if job["state"] == "queued" else ""
            job["state"] = ledger.shown_state(db, job, job["why"])
        roots, ancestors = roots_of(jobs, db)
        goals = [j["id"] for j in jobs if j["kind"] == "plan"]
        kids = {r[0]: (r[1], r[2] or 0) for r in db.execute(
            f"SELECT parent, COUNT(*), SUM(state IN ('done', 'failed', 'cancelled', 'review')) FROM jobs"
            f" WHERE parent IN ({','.join('?' * len(goals))}) GROUP BY parent", goals)}
        cache = {} if cache is None else cache
        for job in jobs:
            if job["state"] == "running":  # cached, as the query reads a lot of the events table
                key = (str(realm.db), job["kind"], job["model"])
                if key not in cache or now - cache[key][0] > ETA_CACHE:
                    cache[key] = (now, typical(db, job["kind"], job["model"]))
                job["usual"] = cache[key][1]
    finally:
        db.close()
    up = {w["name"]: is_alive(w["pid"]) for w in workers}
    for job in jobs:
        dead = job["worker"] in up and not up[job["worker"]]
        silent = now - (job["beat"] or now) > STALL
        if job["state"] == "running" and (dead or silent):
            job["state"] = "stalled"
    busy = {}
    for job in sorted(jobs, key=lambda j: j["id"]):  # a dispatcher may run several plans
        if job["state"] in ("running", "stalled"):
            busy.setdefault(job["worker"], []).append(job)
    opened = windows_of(realm)
    for worker in workers:
        name = worker["name"]
        held = " ".join(f"#{j['id']}" for j in busy.get(name, ()))
        worker["state"] = "lost" if not up[name] else held or "idle"
    roles = {(w["epic"], w["role"]) for w in workers if w["state"] != "lost"}
    workers = [w for w in workers if w["state"] != "lost" or w["name"] in opened or w["name"] in holders]
    closed = sorted(Windows(realm).closed())
    for job in jobs:
        if job["state"] == "queued" and not job["why"] and job["epic"] in closed:
            job["why"] = f"epic {job['epic']} is closed; open it with fleet up {realm.name} --epic {job['epic']}"
        elif job["state"] == "queued" and not job["why"] and (job["epic"], KINDS[job["kind"]]) not in roles:
            job["why"] = f"no {KINDS[job['kind']]} running"
    for job in jobs:
        if job["state"] == "running":  # what it does now; never for a run that stalled or ended
            path = realm.state / "jobs" / f"{job['id']}.{job['attempt']}.now"
            job.update(activity.read(path, now, job["attempt"]) or {"now": "", "tasks": []})
    for job in jobs:  # the model that ran it, else the one that will; a lookup runs no model
        role = KINDS[job["kind"]]
        job["label"] = "" if job["kind"] == "lookup" else launcher.model_label(realm, role, job["model"])
    helpers = [{"name": n, "state": helper_state(realm, n, is_alive), "job": busy.get(n, [None])[0], "label": "",
                "epic": "", "worker": n if n in opened else ""} for n in wanted(realm)]  # worker: its window, if any
    for helper in helpers:  # a helper's own job (the reader's lookup) is shown on its row
        helper["title"], helper["id"] = (helper["job"]["title"], helper["job"]["id"]) if helper["job"] else ("", None)
    # A helper has its one row, even if it says hello as a worker. A window for a helper this config does not call
    # for has no row of its own, unless that helper's worker is there: then that is its one row.
    skip = {h["name"] for h in helpers} | {n for n in HELPERS if n in opened and n not in {w["name"] for w in workers}}
    rows = window_rows(realm, opened, workers, busy, now, skip)
    if epic:  # an epic's own view: its windows, goals, and jobs, and no helpers
        jobs = [j for j in jobs if j["epic"] == epic]
        ids = {j["id"] for j in jobs}
        rows, helpers, closed = [r for r in rows if r["epic"] == epic], [], [c for c in closed if c == epic]
        writes = [w for w in writes if w["job"] in ids]
    return {"now": now, "jobs": jobs, "workers": workers, "spent": spent, "done": done, "writes": writes,
            "rows": rows, "helpers": helpers, "closed": closed, "epic": epic,
            "requests": requests_of(jobs, kids, now, epic), "roots": roots, "ancestors": ancestors}


def window_rows(realm, opened, workers, busy, now, skip=()) -> list:
    """One row for each window, and for each live worker that has none. `job` is the one it is running; a
    window that runs several has one row for each, all with its name, so sorting cannot part a job from its window."""
    try:
        young = now - (realm.state / "windows.json").stat().st_mtime < GRACE
    except OSError:
        young = False
    have = {w["name"]: w for w in workers}
    rows = []
    for name in sorted({*opened, *have} - set(skip), key=lambda n: (KIND_ORDER.get(launcher.role_of(n), 9), n)):
        worker = have.get(name)
        if launcher.role_of(name) == "top":
            state = "up"
        elif worker is None:
            state = "starting" if young else "lost"  # a window with no worker has not said hello, or has died
        elif worker["state"] == "lost":
            state = "lost"
        else:
            state = "idle"
        role = launcher.role_of(name)
        for job in busy.get(name, [None]):
            label = launcher.model_label(realm, role, job["model"] if job else "") if role != "reader" else ""
            shown = job["state"] if job and state == "idle" else state
            rows.append({"name": name, "worker": name, "state": shown, "job": job, "label": label,
                         "title": job["title"] if job else "", "id": job["id"] if job else None,
                         "epic": worker["epic"] if worker else launcher.group_of(name)})
    return rows


def gone(job, now) -> bool:
    """A failed job leaves the screen FAIL_SHOW seconds after it failed. Decided at draw time."""
    return job["state"] == "failed" and now - (job["finished"] or job["created"]) > FAIL_SHOW


def rank(jobs, by="need"):
    keys = {"need": lambda j: (ORDER[j["state"]], j["id"]), "cost": lambda j: -j["cost"], "new": lambda j: -j["id"]}
    return sorted(jobs, key=keys[by])


def order_rows(rows, by):
    """Windows keep their order (top, dispatchers, workers, checkers); sorting moves trouble or big spenders up."""
    if by == "cost":
        return sorted(rows, key=lambda r: -(r["job"] or {}).get("cost", 0))
    if by == "new":
        return sorted(rows, key=lambda r: -(r["id"] or 0))
    return sorted(rows, key=lambda r: r["state"] not in TROUBLE)


def leaf_key(leaf, by) -> tuple:
    """How a row sorts among its siblings. `need`: a row in trouble first, then by state, then oldest. `cost`: the
    biggest spender first. `new`: the newest first. The name last, so the order never changes between refreshes."""
    at, name = leaf["id"] or 0, leaf["name"]
    if by == "cost":
        return -leaf["cost"], at, name
    if by == "new":
        return -at, name
    state = leaf["state"]
    return state not in NEEDY, ORDER.get(state, WINDOW_ORDER.get(state, 5)), at, name


def plant(leaves, by) -> list:
    """The tree of leaf rows: level, then goal (job), then queue (state), then type (kind). A level is `central`
    first, then each epic by name. Below a level, each group sorts by its best member, so that trouble in a group puts
    the group first. Rows with no job are the last group of their level. A queue with one type is joined with it."""
    def best(group):
        return min(leaf_key(leaf, by) for leaf in group)

    def split(group, field):
        parts = {}
        for leaf in group:
            parts.setdefault(leaf[field], []).append(leaf)
        return [(key, parts[key]) for key in sorted(parts, key=lambda k: (best(parts[k]), str(k)))]

    def queue(state, group):
        kinds, word = split(group, "kind"), SHOWN.get(state) or state
        put = lambda part: [{"kind": "leaf", "leaf": leaf} for leaf in sorted(part, key=lambda l: leaf_key(l, by))]
        if len(kinds) == 1:
            return {"kind": "group", "state": state, "label": f"{word} > {kinds[0][0]} ({len(group)})",
                    "kids": put(group)}
        return {"kind": "group", "state": state, "label": f"{word} ({len(group)})", "kids": [
            {"kind": "group", "state": "", "label": f"{kind} ({len(part)})", "kids": put(part)}
            for kind, part in kinds]}

    out = []
    for level in sorted({leaf["level"] for leaf in leaves}, key=lambda e: (e != CENTRAL, e)):
        here = [leaf for leaf in leaves if leaf["level"] == level]
        goals = sorted(((r, g) for r, g in split(here, "root") if r is not None), key=lambda p: (best(p[1]), p[0]))
        kids = []
        for root, group in goals:
            solo = all(leaf["own"] for leaf in group)  # nothing but the goal's own row: that row has the title
            for leaf in group:
                leaf["above"] = leaf["own"] and not solo  # else the goal's line has it, and the row says so
            kids.append({"kind": "goal", "root": root, "solo": solo,
                         "kids": [queue(s, g) for s, g in split(group, "state")]})
        plain = [leaf for leaf in here if leaf["root"] is None]
        if plain:
            kids.append({"kind": "group", "state": "", "label": f"no job ({len(plain)})",
                         "kids": [queue(s, g) for s, g in split(plain, "state")]})
        out.append({"kind": "level", "label": f"{level} ({len(here)})", "kids": kids})
    return out


def depth(node, units=0) -> int:
    """The most branch units a row of this tree has: a level has none, each line below it one more than its parent."""
    if node["kind"] == "leaf":
        return units
    return max((depth(kid, units + 1) for kid in node["kids"]), default=units)


def render(realm, snap, width, by="need", fancy=False, tick=0, height=None, status=False):
    """Returns (style, text) lines, the rows you can select and the line the first table row is on.

    A row is (row, first line, end line, can go to its window). Text is wrapped to the width, never cut, unless the
    window is very narrow. Plain by default: ASCII and no animation. The screen asks for fancy. With a height the
    help line is on the last line. `status` is for a printout that a model or a chat may read: it shows every failed
    job, lists finished jobs, and leaves out text that came from a running Claude."""
    sym = look.FANCY if fancy else look.PLAIN
    now, clean, fit, size = snap["now"], look.clean, look.fit, width - 1

    def mark(state):
        return look.SPIN[tick % len(look.SPIN)] if fancy and state == "running" else sym[state]

    lines = []

    def add(style, text, indent="    ", rest=None, limit=size):
        wrapped = look.wrap(text, limit, indent)
        lines.extend((style if n == 0 else rest or style, part) for n, part in enumerate(wrapped))

    rows = order_rows(snap["rows"], by)
    helpers = snap["helpers"]
    held = [r["job"] for r in rows + helpers if r.get("job")]  # on a window's row or a helper's, so not under JOBS
    on_window = {j["id"] for j in held}
    requests = {q["id"]: q for q in snap["requests"]}
    asked = set(requests) if status else set()  # listed under REQUESTS, so not again under JOBS
    jobs = [j for j in rank(snap["jobs"], by) if j["id"] not in on_window | asked and not (
        j["state"] in ("done", "cancelled") or not status and gone(j, now))]
    checks = checks_of(snap["jobs"])
    count = {}
    for job in {j["id"]: j for j in held + jobs + [
            j for j in snap["jobs"] if j["id"] in asked]}.values():
        count[job["state"]] = count.get(job["state"], 0) + 1
    stamp = time.strftime("%a %b %-d %-I:%M:%S %p %Z", time.localtime(now))
    done, budget = snap["done"], realm.day_budget_usd
    each = f"${snap['spent'] / done:.2f} per job finished today" if done else "nothing finished today"
    bar, pct, level = look.meter(snap["spent"], budget, 16, fancy)
    where = f"   epic {snap['epic']}" if snap.get("epic") else ""
    lines.append(("title", f" {'◆ ' if fancy else ''}fleet top   {realm.name.upper()}{where}   {stamp}   sort: {by}"))
    lines.extend(("counts", t) for t in look.pack(
        " Jobs     ", [f"{mark(s)} {s} {count[s]}" for s in ORDER if s in count] or ["none"], size))
    add(level, f" Spend    {bar} {pct}  ${snap['spent']:.2f} of ${budget:.2f} today   {each}", " " * 10)
    for name in snap.get("closed", ()):
        add("bad", f" Closed   epic {name}: its queued jobs wait; open it with fleet up {realm.name} --epic {name}",
            " " * 10)
    if snap["writes"]:
        lines.append(("bad", look.rule("NEEDS YOUR DECISION", width, fancy)))
    for write in snap["writes"]:
        need = "needs your yes" if write["state"] == "asked" else "check by hand: may have happened"
        add("bad", f" {'▶' if fancy else '>'} D{write['id']} {write['action']} for #{write['job']} {need}"
                   f"   fleet decide {realm.name} {write['id']}")
    if snap["requests"] and status:  # the live view has these as the goals of its tree
        lines.append(("rule" if fancy else "title", look.rule("REQUESTS  oldest first", width, fancy)))
    for ask in snap["requests"] if status else ():
        bad = "bad" if ask["state"] in ("review", "stalled") else ""
        add(bad, f" {ask['n']:>2}. #{ask['id']:<4} {look.ago(now - ask['created']):>8}  {clean(ask['how'])}: "
                 f"{clean(ask['title'])}", " " * 8)
    if fancy and status:
        lines.append(("rule", look.rule("WINDOWS", width, fancy)))
    shown = [*rows, *helpers, *jobs]  # MODEL and EPIC take what their longest value needs, up to a limit
    mw = min(max([5, *(len(x.get("label") or "") for x in shown)]), MODEL_W)
    ew = min(max([4, *(len(x.get("epic") or CENTRAL) for x in shown)]), EPIC_W)

    def before(wide, eta, cols=True):  # the cells before JOB
        return 8 + STATE_W + 1 + 7 + 4 * wide + 1 + 6 + 2 + 7 * eta + NAME_W + 1 + (mw + ew + 2) * cols

    # MODEL and EPIC come first: TRY, then ETA, give way for them. With no JOB_MIN left they go into the JOB text.
    wide, eta = width >= 100, width >= 80
    steps = ((wide, eta), (False, eta), (False, False))
    cols = next(((w, e) for w, e in steps if size - before(w, e) >= JOB_MIN), None)
    if cols:
        wide, eta = cols
    plen = before(wide, eta, bool(cols))
    tries = f" {'TRY':>3}" if wide else ""
    both = f"{'MODEL':<{mw}} {'EPIC':<{ew}} " if cols else ""
    head = f" S {'ID':>4} {'STATE':<{STATE_W}} {'FOR':>7}{tries} {'COST':>6}  " + f"{'ETA':<7}" * eta
    lines.append(("head" if fancy else "title", f"{head}{'WORKER':<{NAME_W}} {both}@@JOB"))
    first, items = len(lines), []
    said = [] if status else [j["now"] for j in snap["jobs"] if j["state"] == "running" and j.get("now")]
    said += [] if status else [t["now"] for j in snap["jobs"] if j["state"] == "running" for t in j.get("tasks", ())]
    leaves = []  # the live view's rows, each with the goal it is under; a row with no job has no goal
    if not status:
        roots = snap.get("roots") or roots_of(snap["jobs"])[0]
        for row in rows:
            job = row["job"]
            leaves.append({"src": "row", "item": row, "job": job, "state": row["state"], "name": row["name"],
                           "level": row.get("epic") or CENTRAL, "kind": job["kind"] if job else launcher.role_of(
                               row["name"]) or "window"})
        for helper in helpers:
            job = helper.get("job")
            state = helper["state"] if not job or helper["state"] != "up" else job["state"]
            leaves.append({"src": "helper", "item": helper, "job": job, "state": state, "name": helper["name"],
                           "level": CENTRAL, "kind": job["kind"] if job else "helper"})
        for job in jobs:
            leaves.append({"src": "job", "item": job, "job": job, "state": job["state"], "name": job["worker"],
                           "level": job["epic"] or CENTRAL, "kind": job["kind"]})
        for leaf in leaves:
            job = leaf["job"]
            leaf.update(id=job["id"] if job else None, cost=job["cost"] if job else 0,
                        root=roots.get(job["id"], job["id"]) if job else None)
            leaf["own"] = bool(job) and leaf["root"] == job["id"]
    nodes = plant(leaves, by)
    deep = max((depth(node) for node in nodes), default=0)
    room = size - plen - JOB_MIN - 1  # what NOW may take, so that JOB keeps its least
    nw = min(max(map(len, said)), room, max(12, (size - plen) * 2 // 5)) if said and room >= 12 else 0  # NOW column
    lines[-1] = (lines[-1][0], lines[-1][1].replace("@@", f"{'NOW'[:nw]:<{nw}} " if nw else ""))  # cut to NOW's cells

    def longest(leaf):  # the cells of JOB text a row would like, to keep the indent from wrapping a title
        job = leaf["job"] or {}
        text = clean(job["note"] if job.get("note") else shown_title(job)) if job else ""
        return len(text) + (len(clean(job["why"])) + 3 if job.get("why") else 0) + (0 if cols else mw + ew + 2)

    want = max(JOB_MIN, min(40, max(map(longest, leaves), default=0)) + 1)
    spare = size - plen - want - (nw + 1) * bool(nw)  # what the indent may take: it gives way before JOB does
    unit = next((u for u in (3, 2, 1) if u * deep <= spare), 0)

    def entry(state, name, job=None, note="", since=None, select=None, now_text="", left="", tag=None, goes=True,
              one=False, guide="", cont="", own=False):
        """One table row: its state word, its name, and what it holds. A job may also come without a window. `tag`
        is the (model, epic) of a row that has them: a cell of its own, or the start of the JOB text if narrow.
        `goes` is whether Enter can go to its window; `one` cuts the row to one line instead of wrapping it. `guide`
        is the tree branch at the start of the JOB text, `cont` what a wrapped line has in its place. `own` is the
        row of a goal: its title is on the goal's line above, so the row does not say it again."""
        job = job or {}
        why = f"[{clean(job['why'])}] " if job.get("why") else ""
        body = clean(job["note"] if job.get("note") else shown_title(job)) if job else note
        if own:
            body = clean(job["note"]) if job.get("note") else "(the goal above)"
        bad = "bad" if why.startswith(("[blocked", "[day", "[no")) else "dim"
        ident = f"{job['id']:>4}" if job else " " * 4
        cost = f"{job['cost']:>6.2f}" if job else " " * 6
        since = f"{span(now - since):>7}" if since else " " * 7
        attempt = f" {job['attempt']:>3}" if wide and job else " " * 4 * wide
        model, epic = map(clean, tag or ("", ""))
        cells = f"{fit(model, mw)} {fit(epic, ew)} " if cols and tag else " " * (mw + ew + 2) * bool(cols)
        epic = " ".join(x for x in ((model, epic) if not cols else ()) if x)
        epic += (": " if body else " ") * bool(epic)
        head = f" {mark(state)} {ident} "
        prefix = (f"{head}{SHOWN.get(state, state):<{STATE_W}} {since}{attempt} {cost}  "
                  + f"{left:<7}" * eta + f"{fit(clean(name).rpartition('.')[2], NAME_W)} {cells}")
        text = f"{why}{epic}{body}"
        cell = fit(clean(now_text), nw).rstrip() if nw else ""  # the NOW cell is left of JOB, which runs to the edge
        seen = f":{len(prefix)}:{len(prefix) + len(cell)}" if cell else ""
        prefix += fit(cell, nw) + " " * bool(nw)
        base, prefix = look.width(prefix), prefix + (guide if text.strip() else "")  # no branch to nothing
        style = f"job:{state}:{len(head)}:{len(prefix)}:{len(why)}:{len(epic)}:{bad}{seen}"
        start = len(lines)
        if one:
            lines.append((style, fit(clean(prefix + text), size)))
        else:
            add(style, prefix + text, " " * base + cont, "name", size)
        if select is not None:
            items.append((select, start, len(lines), goes))

    def put_row(row, guide="", cont="", own=False):
        job = row["job"]
        since = job["started"] if job and row["state"] in ("running", "stalled") else None
        entry(row["state"], row["name"], job, since=since, select=row, now_text=job.get("now", "") if job else "",
              left=eta_of(job, now) if job and not status else "",
              tag=(row.get("label", ""), row.get("epic") or CENTRAL), guide=guide, cont=cont, own=own)
        for task in (job or {}).get("tasks", ()) if not status and row["state"] == "running" else ():
            entry("child", "", note=f"  |_ {task['text']}", now_text=task["now"], one=True, guide=cont)
        if items and items[-1][0] is row:  # the selection covers its nested rows, so they scroll with it
            items[-1] = (*items[-1][:2], len(lines), items[-1][3])

    def put_helper(helper, guide="", cont="", own=False):  # a helper's own job (the reader's lookup) is on its row
        job = helper.get("job")
        state = helper["state"] if not job or helper["state"] != "up" else job["state"]
        since = job["started"] if job and state in ("running", "stalled") else job and job["created"]
        entry(state, helper["name"], job, note=NOTES.get(helper["state"], ""), since=since, tag=("", CENTRAL),
              now_text=job.get("now", "") if job else "", select=helper, goes=bool(helper["worker"]), guide=guide,
              cont=cont, own=own)

    def put_job(job, guide="", cont="", own=False):
        since = job["started"] if job["state"] in ("running", "stalled") else job["finished"] or job["created"]
        item, name = job, job["worker"]
        if job["state"] == "checking":  # its builder is free: say who reviews it, and Enter goes to that window
            check = checks.get(job["id"], {})
            item = dict(job, note=built_note(job, checks) + ("" if own else f": {clean(job['title'])}"),
                        worker=check.get("worker", "") if check.get("state") == "running" else "")
            name = ""
        entry(job["state"], name, item, since=since, select=item, now_text=job.get("now", ""),
              tag=(job.get("label", ""), job["epic"] or CENTRAL), guide=guide, cont=cont, own=own)

    def goal_line(root, solo):
        """The line of a goal: what REQUESTS says, for any job that has children in view, ended or not. With no
        children in view its own row has the title, so the line leaves it out."""
        job = by_id.get(root) or snap.get("ancestors", {}).get(root) or {}
        ask = requests.get(root)
        how = ask["how"] if ask else job.get("why") or job.get("state", "")
        num = f"{ask['n']:>2}." if ask else "   "
        when = look.ago(now - job["created"]) if job.get("created") else ""
        text = f"{num} #{root:<4} {when:>8}  {clean(how)}" + ("" if solo else f": {clean(job.get('title', ''))}")
        return text, "bad" if job.get("state") in ("review", "stalled") else ""

    def walk(group, stack):
        for at, node in enumerate(group):
            here = [*stack, at == len(group) - 1]
            if node["kind"] == "level":
                lines.append(("head", look.rule(node["label"], width, fancy)))
            elif node["kind"] == "leaf":
                leaf = node["leaf"]
                put = {"row": put_row, "helper": put_helper, "job": put_job}[leaf["src"]]
                put(leaf["item"], look.branch(here, unit, fancy), look.branch(here, unit, fancy, False),
                    leaf.get("above", False))
            else:
                lead = " " + look.branch(here, 2 if size < 60 else 3, fancy)
                if node["kind"] == "goal":
                    text, style = goal_line(node["root"], node["solo"])
                    add(style, lead + text, " " * (look.width(lead) + 8), limit=size)
                else:
                    add(look.STYLE.get(node["state"]) or "dim", lead + node["label"], " " * look.width(lead))
            if node["kind"] != "leaf":
                walk(node["kids"], [] if node["kind"] == "level" else here)

    by_id = {j["id"]: j for j in snap["jobs"]}
    if status:
        for row in rows:
            put_row(row)
        for helper in helpers:
            put_helper(helper)
        if jobs:
            lines.append(("rule" if fancy else "title", look.rule("JOBS", width, fancy)))
        for job in jobs:
            put_job(job)
    else:
        walk(nodes, [])
    if status:
        over = sorted((j for j in snap["jobs"] if j["state"] in ("done", "cancelled")),
                      key=lambda j: -(j["finished"] or j["created"]))
        lines.append(("rule" if fancy else "title", look.rule(f"FINISHED  {len(over)}" if over else "FINISHED", width,
                                                              fancy)))
        for job in over:
            text = (f" {sym[job['state']]} {job['id']:>4} {job['state']:<9} "
                    f"{look.ago(now - (job['finished'] or job['created'])):>8} ${job['cost']:>6.2f}  "
                    f"{clean(job['title'])}")
            lines.extend(("dim", t) for t in look.wrap(text, size, " " * 36))
    if height is not None:
        lines.extend([("", "")] * (height - len(lines) - 1))
    lines.append(("title", " " + HELP))
    return [(style, fit(clean(text), size).rstrip()) for style, text in lines], items, first


def more(above, below) -> tuple:
    """The line that says how many body lines are out of sight, above and/or below."""
    said = [f"{n} more line{'s' * (n != 1)} {word}" for n, word in ((above, "above"), (below, "below")) if n]
    return "dim", " ... " + " and ".join(said)


def scroll(lines, first, item, height):
    """Drop body lines until the selected row fits, keeping the header and the last (help) line, and say how many
    lines are out of sight: a line at the top and/or bottom of the body (one for both if there is room for one).
    Blank padding does not count as hidden. A row taller than the room shows its start.

    item is the (start, stop) lines of the selected row, or None. Returns the lines and the selected (start, stop)."""
    if height <= 0:
        return [], None
    if len(lines) <= height:
        return lines, item
    head = min(first, max(0, height - 2))
    avail = max(0, height - head - 1)
    body = lines[first:-1]
    while body and body[-1] == ("", ""):
        body.pop()
    start, stop = (item[0] - first, item[1] - first) if item else (0, 0)
    if len(body) <= avail:  # only padding is cut
        return lines[:head] + lines[first:first + avail] + lines[-1:], item and (start + head, stop + head)
    # the first choice of (a line above, a line below, lines used) that agrees with what it then hides
    for up, down, used in ((0, 0, 0), (1, 0, 1), (0, 1, 1), (1, 1, 2), (1, 1, 1)):
        room = avail - used
        over = min(start, max(0, stop - room), len(body) - room) if room > 0 else 0
        if room > 0 and (over > 0) == bool(up) and (over + room < len(body)) == bool(down):
            break
    else:
        up = down = used = 0
        room = avail
        over = min(start, max(0, stop - room), max(0, len(body) - room))
    below = len(body) - over - room
    merged = up and down and used == 1
    shown = lines[:head] + [more(over, below if merged else 0)] * bool(up)
    shown += lines[first + over:first + over + room] + [more(0, below)] * bool(down and not merged)
    row = item and (start - over + head + up, min(stop - over, room) + head + up)
    return shown + lines[-1:], row


def run(realm, windows, epic="", every=5):
    launcher.announce(realm, f"{epic}.top" if epic else "top")  # before curses takes the screen
    curses.wrapper(_screen, realm, windows, every, epic)


def _put(screen, y, text, style, attr, size):
    """Draw one line in pieces, each with its own color. A line never reaches the bottom-right cell."""
    x = 0
    for piece, part in look.spans(style, text):
        try:
            screen.addstr(y, x, part[: max(0, size - x)], attr[piece] | attr["line"])
        except curses.error:
            return
        x += look.width(part)


def _screen(screen, realm, windows, every, epic=""):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    attrs, fancy = look.styles(curses), look.can_unicode()
    sorts, by, at, snap, taken, tick, cache = ["need", "cost", "new"], "need", 0, None, 0, 0, {}
    shown = None
    screen.timeout(250)
    while True:
        height, width = screen.getmaxyx()
        if shown != (height, width):  # a terminal moves its text when resized, so draw every cell again
            shown = height, width
            screen.clear()
        if snap is None or time.time() - taken >= every:
            snap, taken = snapshot(realm, cache=cache, epic=epic), time.time()
        lines, items, first = render(realm, dict(snap, now=time.time()), width, by, fancy, tick, height)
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
            taken, shown = 0, None
        elif key == ord("s"):
            by = sorts[(sorts.index(by) + 1) % len(sorts)]
        elif key == curses.KEY_DOWN:
            at += 1
        elif key == curses.KEY_UP:
            at -= 1
        elif key in (10, 13, curses.KEY_ENTER) and items and items[at][3]:
            try:
                windows.focus(items[at][0]["worker"])
            except OSError:
                pass  # the window was closed by hand
