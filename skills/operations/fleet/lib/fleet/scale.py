"""Opens more worker and checker windows when ready jobs wait. Plain code decides; it reads the ledger read only."""
import sqlite3
import subprocess
import time

from . import broker, launcher, ledger, top
from .broker import KINDS

EVERY = 10  # seconds between rounds; also how soon this notices that the broker has ended
GRACE = 60  # seconds a new window may take to say hello; until then it counts as present
FIRST_WAIT, LAST_WAIT = 60, 900  # seconds to wait after a failed open, doubling up to the last
ROLES = ("worker", "checker")


def decide(realm, names, live, busy, fresh, ready, running, spent):
    """The windows to open, as (name, command, why). `fresh` are windows opened lately that have not said hello;
    `ready` is {(epic, role): [ids of ready jobs, oldest first]}."""
    names, made, idle = set(names), set(), live - busy
    groups = {launcher.group_of(n) for n in names if launcher.role_of(n) in (*ROLES, "dispatcher")}

    def mine(pool, group, role):
        return {n for n in pool if launcher.group_of(n) == group and launcher.role_of(n) == role}

    need = {k: len(v) - len(mine(idle, *k)) - len(mine(fresh, *k)) for k, v in ready.items()
            if k[0] in groups and k[1] in ROLES}
    need = {k: n for k, n in need.items() if n > 0}
    busy_now = running + len(fresh) + sum(len(mine(idle, *k)) for k in ready if k[1] in ROLES)
    opens = []
    while need:
        key = min(need, key=lambda k: (bool(mine(live | fresh | made, *k)), ready[k][0]))
        group, role = key
        head = launcher.window_for(realm, group, role, "")[0]
        stale = sorted((int(n[len(head):]) for n in mine(names - live - fresh - made, group, role)
                        if n[len(head):].isdigit()))
        if stale:  # a dead window is replaced under its own name, so the names never outgrow the limit
            number = stale[0]
        elif launcher.count_role(names, role) < realm.max_workers:
            number = next(n for n in range(1, 99) if launcher.window_for(realm, group, role, n)[0] not in names)
        else:
            del need[key]
            continue
        if spent + realm.job_budget_usd * (busy_now + len(made) + 1) > realm.day_budget_usd:
            break
        name, command = launcher.window_for(realm, group, role, number)
        made.add(name)
        names.add(name)
        opens.append((name, command, f"{len(ready[key])} ready {role} jobs, {len(mine(idle, *key))} idle"))
        need[key] -= 1
        if not need[key]:
            del need[key]
    return opens


def read(realm, is_alive=top.alive):
    """(ready, busy names, live names, running jobs, spent today) from the ledger, read only. All queued jobs count."""
    db = ledger.read_only(realm.db)
    try:
        ready = {}
        for job in db.execute("SELECT * FROM jobs WHERE state = 'queued' ORDER BY id").fetchall():
            role = KINDS[job["kind"]]
            if role in ROLES and not ledger.waiting_for(db, job, realm.day_budget_usd):
                ready.setdefault((job["epic"], role), []).append(job["id"])
        busy = [r[0] for r in db.execute("SELECT worker FROM jobs WHERE state = 'running'")]
        live = {r[0] for r in db.execute("SELECT name, pid FROM workers") if is_alive(r[1])}
        return ready, set(busy), live, len(busy), ledger.spent_today(db)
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


def step(realm, windows, mem, say, now=None, look=read):
    """One round. Holds windows.json from the first read to the last open, so `up` and `down` cannot interleave."""
    now = now or time.time()
    if now < mem["until"]:
        return
    with windows.hold():
        names = windows.all()
        ready, busy, live, running, spent = look(realm)
        tracked = {n for n in names if launcher.role_of(n) in ROLES}
        fresh = track(mem["waiting"], tracked, live, now)
        for name, command, why in decide(realm, names, live, busy, fresh, ready, running, spent):
            try:
                windows.open(name, command)
            except (OSError, subprocess.TimeoutExpired) as exc:
                mem["until"], mem["wait"] = now + mem["wait"], min(mem["wait"] * 2, LAST_WAIT)
                if not mem["failed"]:
                    say(f"scaler could not open {name} ({type(exc).__name__}); it will wait before it tries again")
                mem["failed"] = True
                return
            mem["waiting"][name], mem["failed"], mem["wait"] = now, False, FIRST_WAIT
            say(f"scaler opened {name}: {why}")


def loop(realm):
    """Ends when the broker does."""
    windows, mem = launcher.Windows(realm), {"waiting": {}, "until": 0, "wait": FIRST_WAIT, "failed": False}
    while True:
        try:
            step(realm, windows, mem, lambda text: broker.call(realm.socket, "note", text=text))
            broker.call(realm.socket, "untold")
        except (sqlite3.Error, ledger.VersionError, ValueError):
            pass  # the ledger or windows.json is not readable yet; try again next round
        except OSError:
            return
        time.sleep(EVERY)
