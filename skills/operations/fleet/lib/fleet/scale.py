"""Opens more dispatcher, worker, and checker windows when ready jobs wait, and closes the ones it opened when they
have been idle for a while. Plain code decides; it reads the ledger, and changes only windows and their marks."""
import collections
import sqlite3
import subprocess
import time

from . import broker, launcher, ledger, top, update
from .broker import KINDS

EVERY = 10  # seconds between rounds; also how soon this notices that the broker has ended
GRACE = 60  # seconds a new window may take to say hello; until then it counts as present
FIRST_WAIT, LAST_WAIT = 60, 900  # seconds to wait after a failed open, doubling up to the last
IDLE_AFTER = 10 * 60  # seconds a window the scaler opened must be seen without a job before it may close
SLOT_WAIT = 120  # seconds a ready goal may wait with every planning slot full before one more dispatcher opens
MAX_GLOBAL = 2  # global dispatcher windows at most; they are not counted in max_workers
ROLES = ("dispatcher", "worker", "checker")
UPDATE_EVERY = 15 * 60  # seconds between starts of the updater, when the realm turns it on


def decide(realm, names, live, busy, fresh, ready, running, spent, late=(), closed=()):
    """The windows to open, as (name, command, why). `fresh` are windows opened lately that have not said hello;
    `ready` is {(epic, role): [ids of ready jobs, oldest first]}; `busy` is {worker: running jobs}. `late` are the
    (epic, role) keys with a ready goal that has waited for a planning slot longer than SLOT_WAIT. `closed` are the
    epics a person closed: nothing opens for them. An epic's control window opens before its first role window."""
    names, made = set(names), set()
    load = busy if isinstance(busy, dict) else dict.fromkeys(busy, 1)  # running jobs of each worker
    idle = live - set(load)

    def mine(pool, group, role):
        return {n for n in pool if launcher.group_of(n) == group and launcher.role_of(n) == role}

    def free(key):  # planning slots not in use in live dispatchers
        return sum(max(0, launcher.PLAN_SLOTS - load.get(n, 0)) for n in mine(live, *key))

    def missing(key, jobs):
        if key[1] != "dispatcher":
            return len(jobs) - len(mine(idle, *key)) - len(mine(fresh, *key))
        if mine(fresh, *key):
            return 0
        # a dead group is replaced at once; a group with every slot full only when goals have waited long
        return int(not mine(live, *key) or (key in late and not free(key)))

    def wanted(key):  # a worker or checker has an epic; the global group has only its dispatcher
        return key[0] not in closed and (key[1] == "dispatcher" if not key[0] else key[1] in ROLES)

    need = {k: missing(k, v) for k, v in ready.items() if wanted(k)}
    need = {k: n for k, n in need.items() if n > 0}
    busy_now = running + len(fresh) + sum(min(len(v), free(k)) if k[1] == "dispatcher" else len(mine(idle, *k))
                                          for k, v in ready.items() if k[1] in ROLES)
    opens = []
    while need:
        key = min(need, key=lambda k: (bool(mine(live | fresh | made, *k)), ready[k][0]))
        group, role = key
        head = launcher.window_for(realm, group, role, "")[0]
        stale = sorted((int(n[len(head):]) for n in mine(names - live - fresh - made, group, role)
                        if n[len(head):].isdigit()))
        if stale:  # a dead window is replaced under its own name, so the names never outgrow the limit
            number = stale[0]
        elif (len(mine(names, "", role)) < MAX_GLOBAL if not group
              else launcher.count_role(names, role) < realm.max_workers):
            number = next(n for n in range(1, 99) if launcher.window_for(realm, group, role, n)[0] not in names)
        else:
            del need[key]
            continue
        if spent + realm.job_budget_usd * (busy_now + len(made) + 1) > realm.day_budget_usd:
            break
        if group and launcher.control_for(realm, group)[0] not in names:
            control, how = launcher.control_for(realm, group)
            names.add(control)
            opens.append((control, how, f"epic {group} has ready jobs"))
        name, command = launcher.window_for(realm, group, role, number)
        made.add(name)
        names.add(name)
        opens.append((name, command, f"{len(ready[key])} ready {role} jobs, {len(mine(idle, *key))} idle"))
        need[key] -= 1
        if not need[key]:
            del need[key]
    return opens


def _in(pool, group, role):
    return {n for n in pool if launcher.group_of(n) == group and launcher.role_of(n) == role}


def shut(names, extras, live, busy, fresh, ready, opened, since, now, quiet=(), starved=()):
    """The extra windows to close, as (name, why): at most one for each group and role, the highest number first.

    `since` is when each window last had a job, or was first seen without one. `opened` is the set of (group, role)
    that got a window this round. A window the scaler did not open is never closed, and neither is one that would
    leave fewer live windows than the user's own in its group and role. A window of an epic in `quiet` (no open job)
    closes as soon as it has said hello, and so does one of a role in `starved` (another epic waits for a window of it
    and the limit is met), without the idle wait.
    """
    names, live = set(names), set(live) & set(names)
    mine = {n for n in set(extras) & names if launcher.role_of(n) in ROLES}
    closes = []
    for group, role in sorted({(launcher.group_of(n), launcher.role_of(n)) for n in mine}):
        if (group, role) in ready or (group, role) in opened:
            continue
        floor = len(_in(names - set(extras), group, role))
        alive = len(_in(live, group, role))

        def number(name):
            return int(name[len(name.rstrip("0123456789")):] or 0)

        for name in sorted(_in(mine, group, role), key=number, reverse=True):
            soon = group in quiet or role in starved
            if name in busy or name in fresh or name not in since or (now - since[name] < IDLE_AFTER and not soon):
                continue
            if name in live and alive - 1 < floor:
                continue
            closes.append((name, f"{'idle' if name in live else 'no live worker'} for {IDLE_AFTER // 60} minutes"
                           if not soon else f"{group or 'global'} has no work for a {role} now"))
            break
    return closes


def shut_controls(names, extras, opened):
    """The control windows the scaler opened whose epic has no role window left."""
    groups = {launcher.group_of(n) for n in names if launcher.role_of(n) in ROLES} | {g for g, _ in opened}
    return [(n, "its epic has no window left") for n in sorted(extras & set(names))
            if launcher.role_of(n) == "top" and launcher.group_of(n) and launcher.group_of(n) not in groups]


def open_epics(realm):
    """The epics with a job that has not ended (held, queued, running, checking or in review), read only."""
    db = ledger.read_only(realm.db)
    try:
        return {r[0] for r in db.execute("SELECT DISTINCT epic FROM jobs WHERE epic != '' AND state IN"
                                         " ('held', 'queued', 'running', 'checking', 'review')")}
    finally:
        db.close()


def note_idle(idle, names, busy, worked, now):
    """Note when each window was first seen without a job; return when it last had one or was first seen.

    A window that worked after that, as the ledger says (a job too short for two rounds to see), counts from then.
    After a restart all are first seen now, which is the safe side.
    """
    for name in list(idle):
        if name not in names or name in busy:
            del idle[name]
    for name in names - set(busy):
        idle.setdefault(name, now)
    return {name: max(first, worked.get(name, 0)) for name, first in idle.items()}


def last_work(realm, since):
    """{worker: when it last held a job} for jobs active since that time, from the ledger, read only."""
    db = ledger.read_only(realm.db)
    try:
        return dict(db.execute("SELECT worker, MAX(COALESCE(beat, started)) FROM jobs WHERE worker != '' AND"
                               " COALESCE(beat, started) >= ? GROUP BY worker", (since,)).fetchall())
    finally:
        db.close()


def read(realm, is_alive=top.alive):
    """(ready, busy names, live names, running jobs, spent today) from the ledger, read only. All queued jobs count."""
    db = ledger.read_only(realm.db)
    try:
        ready = {}
        for job in db.execute("SELECT * FROM jobs WHERE state = 'queued' ORDER BY id").fetchall():
            role = KINDS[job["kind"]]
            if role in ROLES and not ledger.waiting_for(db, job, realm.day_budget_usd):
                ready.setdefault((job["epic"], role), []).append(job["id"])
        busy = collections.Counter(r[0] for r in db.execute("SELECT worker FROM jobs WHERE state = 'running'"))
        live = {r[0] for r in db.execute("SELECT name, pid FROM workers") if is_alive(r[1])}
        return ready, busy, live, sum(busy.values()), ledger.spent_today(db)
    finally:
        db.close()


def track(waiting, names, live, now):
    """Note when each window with no live worker was first seen; return those in their grace period.

    After a restart all are first seen now, so a just-opened window is not opened twice.
    """
    for name in list(waiting):
        if name not in names or name in live:
            del waiting[name]
    for name in names - live:
        waiting.setdefault(name, now)
    return {n for n, since in waiting.items() if now - since < GRACE}


def wait_clock(first, ready, now):
    """Keys (epic, role) with a ready goal first seen over SLOT_WAIT ago; goals no longer ready are forgotten."""
    goals = {g: k for k, v in ready.items() if k[1] == "dispatcher" for g in v}
    for goal in list(first):
        if goal not in goals:
            del first[goal]
    for goal in goals:
        first.setdefault(goal, now)
    return {goals[g] for g, since in first.items() if now - since > SLOT_WAIT}


def back_off(mem, now, say, what, name, exc, prefix=""):
    """Wait longer after a failure. Opening and closing each keep their own wait, under `until`, `wait`, and `failed`,
    and under the same names with `close_` before them."""
    wait = mem.get(prefix + "wait", FIRST_WAIT)
    mem[prefix + "until"], mem[prefix + "wait"] = now + wait, min(wait * 2, LAST_WAIT)
    if not mem.get(prefix + "failed"):
        say(f"scaler could not {what} {name} ({type(exc).__name__}); it will wait before it tries again")
    mem[prefix + "failed"] = True


def step(realm, windows, mem, say, now=None, look=read, retire=None, worked=last_work, epics=open_epics):
    """One round. Holds windows.json from the first read to the last change, so `up` and `down` cannot interleave.

    `retire` asks the broker to refuse if the window's worker has a job, and otherwise to give it none. Only after
    that does a window close.
    """
    now = now or time.time()
    retire = retire or (lambda name: broker.call(realm.socket, "retire", name=name))
    with windows.hold():
        names, marks = windows.all(), windows.extras()
        ready, busy, live, running, spent = look(realm)
        gone = windows.closed()
        ready = {k: v for k, v in ready.items() if k[0] not in gone}  # closed epics: no work counts
        tracked = {n for n in names if launcher.role_of(n) in ROLES}
        fresh = track(mem["waiting"], tracked, live, now)
        opened, idle = set(), mem.setdefault("idle", {})
        late = wait_clock(mem.setdefault("ready", {}), ready, now)
        opens = [] if now < mem["until"] else decide(realm, names, live, busy, fresh, ready, running, spent, late, gone)
        for name, command, why in opens:
            try:  # a new name is an extra; a dead window replaced under its name keeps what it was
                windows.open(name, command, extra=name in marks or name not in names)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return back_off(mem, now, say, "open", name, exc)
            mem["waiting"][name], idle[name], mem["failed"], mem["wait"] = now, now, False, FIRST_WAIT
            opened.add((launcher.group_of(name), launcher.role_of(name)))
            say(f"scaler opened {name}: {why}")
        try:
            busy_epics = epics(realm)
        except (sqlite3.Error, ledger.VersionError):
            busy_epics = None  # unknown: nothing closes early
        epics_of = {launcher.group_of(n) for n in tracked} - {""}
        quiet = set() if busy_epics is None else epics_of - busy_epics
        starved = {role for (group, role) in ready if group and role in ROLES and not _in(names, group, role)
                   and launcher.count_role(names, role) >= realm.max_workers and now >= mem["until"]}
        args = (names, marks, live, busy, fresh, ready, opened)
        closes = shut(*args, note_idle(idle, tracked, busy, {}, now), now, quiet, starved)
        if closes:  # the ledger is asked about recent work only when a window is about to close
            closes = shut(*args, note_idle(idle, tracked, busy, worked(realm, now - IDLE_AFTER), now), now,
                          quiet, starved)
        closes += shut_controls(names, marks, opened)
        for name, why in [] if now < mem.get("close_until", 0) else closes:
            try:
                if launcher.role_of(name) != "top":
                    retire(name)
            except (broker.Refused, OSError):  # a job, an older broker, or no answer: leave it, ask again later
                idle.pop(name, None)
                continue
            try:
                windows.close(name)
            except subprocess.TimeoutExpired as exc:  # still listed, so a later round closes it or replaces it
                return back_off(mem, now, say, "close", name, exc, "close_")
            mem["close_failed"], mem["close_wait"] = False, FIRST_WAIT
            say(f"scaler closed {name}: {why}")


def start_update(realm, mem, now):
    """Start the updater detached about every UPDATE_EVERY seconds. It never waits or fails; poll reaps the child."""
    child = mem.get("updater")
    if realm.update and now >= mem.get("update_at", 0) and not (child and child.poll() is None):
        mem["update_at"], mem["updater"] = now + UPDATE_EVERY, update.spawn(realm, mem["sha"])


def loop(realm):
    """Ends when the broker does."""
    windows, mem = launcher.Windows(realm), {"waiting": {}, "until": 0, "wait": FIRST_WAIT, "failed": False}
    mem["sha"] = update.checkout_sha()  # the commit this scaler runs
    while True:
        start_update(realm, mem, time.monotonic())
        try:
            step(realm, windows, mem, lambda text: broker.call(realm.socket, "note", text=text))
            broker.call(realm.socket, "untold")
        except (sqlite3.Error, ledger.VersionError, ValueError):
            pass  # the ledger or windows.json is not readable yet; try again next round
        except OSError:
            return
        time.sleep(EVERY)
