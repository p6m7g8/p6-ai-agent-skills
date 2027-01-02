"""Decides which writes happen. A yes covers one exact payload, once, for a short time."""
import hashlib
import json
import re
import secrets
import time

from .handover import clean

ASK_FOR = 30 * 60
# The whole list of writes that exist. Anything else is refused, whoever asks or approves.
ACTIONS = {"github.draft_pr": {"title": 200, "body": 20_000}}
# The end states of a write that main is told about. A `denied` write is the user's own answer, so it needs no alert.
WRITE_NEWS = {"written": "done", "unsure": "may have happened; tell the user to check by hand",
              "expired": "not done; tell the user it ran out of time"}
SHA = re.compile(r"^[0-9a-f]{40}$")
# Fixed words, added to a job's log and result when its pull request is skipped. True both before and after the check.
NO_PR = ("Pull request skipped: this job's repo has no GitHub entry in the realm config. "
         "The work itself was kept and is checked as usual.")


class Refused(Exception):
    """The request is not allowed or no longer applies."""


def canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(action: str, payload: str) -> str:
    return hashlib.sha256(f"{action}\n{payload}".encode()).hexdigest()


def noted(result) -> str:
    """The result with the skip note at its end, once."""
    result = str(result)
    return result if NO_PR in result else f"{result}\n\n{NO_PR}"


def check_requests(realm, job, writes):
    """Refuse anything that is not exactly a known write with known, plain text fields.

    Without a GitHub destination the request is only skipped, so the fields of a known action are not judged."""
    if not isinstance(writes, (list, tuple)) or len(writes) > 1:
        raise Refused("at most one write for each job")
    for write in writes:
        fields = ACTIONS.get(write.get("action")) if isinstance(write, dict) else None
        if fields is None:
            raise Refused("unknown write; known: " + ", ".join(ACTIONS))
        if job["repo"] not in realm.github:
            continue
        if set(write) - {"head", "changes"} != {"action", *fields}:
            raise Refused(f"{write['action']} takes exactly: {', '.join(fields)}")
        for name, limit in fields.items():
            if not isinstance(write[name], str) or not write[name].strip() or len(write[name]) > limit:
                raise Refused(f"{name} must be text of at most {limit} characters")
            if clean(write[name]) != write[name] or (name == "title" and "\n" in write[name]):
                raise Refused(f"{name} holds control or hidden characters, which a person could not see")
        if not SHA.match(str(write.get("head", ""))):
            raise Refused("the work must be committed first")
        if not str(write.get("changes", "")).strip():
            raise Refused("the commit changes nothing")


def shown(payload: str) -> str:
    """A payload as a person should read it. Each value is marked off, so text in one cannot pass for another."""
    return "\n\n".join(f"{key}:\n" + "\n".join(f"  | {line}" for line in clean(value).split("\n"))
                       for key, value in json.loads(payload).items())


class Gate:
    """Mixed into the broker, so every step here is part of one atomic change."""

    def _ask_writes(self, job):
        now = time.time()
        if job["repo"] not in self.realm.github:  # the entry was there at finish, and is gone now
            if json.loads(job["writes"]):
                self._skip_writes(job["id"], job["result"])
            return
        for write in json.loads(job["writes"]):
            action = write.pop("action")
            payload = canonical({**write, "repo": self.realm.github[job["repo"]], "branch": f"fleet/job-{job['id']}"})
            free = action in self.realm.allow
            cur = self.db.execute(
                "INSERT INTO writes (job, action, payload, sha, state, asked, expires, decider)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job["id"], action, payload, digest(action, payload), "approved" if free else "asked", now,
                 now + ASK_FOR, "allow list" if free else ""))
            self.log(job["id"], f"write D{cur.lastrowid} {action}: " + ("on the allow list" if free else "needs a yes"))
            if not free:
                self._alert("write", job["id"], f"D{cur.lastrowid} needs the user's yes (job #{job['id']}): show it "
                            f"with fleet request {self.realm.name} {cur.lastrowid}; the user can answer in Slack, or "
                            f"by replying yes D{cur.lastrowid} here")

    def _skip_writes(self, job_id, result):
        """Drop the job's request and say so in fixed words. Without a destination nothing can be written."""
        self.db.execute("UPDATE jobs SET writes = '[]', result = ? WHERE id = ?", (noted(result), job_id))
        self.log(job_id, NO_PR)

    def write(self, write_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM writes WHERE id = ?", (write_id,)).fetchone()
        if row is None:
            raise Refused(f"no write D{write_id}")
        return dict(row)

    def _move(self, write_id, state, note, **more):
        sets = ", ".join(f"{k} = ?" for k in ("state", *more))
        self.db.execute(f"UPDATE writes SET {sets} WHERE id = ?", (state, *more.values(), write_id))
        job = self.write(write_id)["job"]
        self.log(job, f"write D{write_id}: {note}")
        if state in WRITE_NEWS:
            self._alert("write", job, f"D{write_id} {state} (job #{job}): {WRITE_NEWS[state]}")

    def _alert(self, kind, job, text):
        """Record news for main, in the change that causes it. The text has only ids, states, and fixed words."""
        self.db.execute("INSERT INTO alerts (ts, kind, job, text) VALUES (?, ?, ?, ?)", (time.time(), kind, job, text))

    def alerts(self, wait=0.0):
        """Alerts not yet handed to main. Slack's `untold` is a separate mark, so neither uses up the other's news."""
        return self._until(self._alerts, wait)

    def _alerts(self):
        rows = self.db.execute("SELECT id, kind, job, text FROM alerts WHERE delivered = 0 ORDER BY id LIMIT 50")
        return [dict(r) for r in rows]

    def delivered(self, ids):
        with self.change():
            for one in ids:
                self.db.execute("UPDATE alerts SET delivered = 1 WHERE id = ?", (int(one),))

    def decide(self, write_id, sha, yes, by):
        """Record a person's answer about the exact payload they were shown."""
        with self.change():
            row = self.write(write_id)
            if row["state"] != "asked":
                raise Refused(f"D{write_id} is already {row['state']}")
            if row["expires"] < time.time():
                raise Refused(f"D{write_id} expired")
            if not secrets.compare_digest(row["sha"], str(sha)):
                raise Refused(f"D{write_id} is not the payload you were shown")
            self._move(write_id, "approved" if yes is True else "denied", f"{'yes' if yes is True else 'no'} from {by}",
                       decided=time.time(), decider=str(by), expires=time.time() + ASK_FOR)
            return self.write(write_id)["state"]

    def claim_write(self, group, wait=0.0):
        """Hand an approved write to its writer. This happens once, even if the writer then dies."""
        return self._until(lambda: self._claim_write(group), wait)

    def _until(self, look, wait):
        """Look now, then again after each change, for up to `wait` seconds."""
        deadline = time.monotonic() + min(float(wait), 60)
        with self.ready:
            while True:
                found, left = look(), deadline - time.monotonic()
                if found or left <= 0:
                    return found
                self.ready.wait(left)

    def _claim_write(self, group):
        ready = "SELECT * FROM writes WHERE state = 'approved' AND action LIKE ? ORDER BY id"
        if not self.db.execute(ready, (group + ".%",)).fetchone():
            return None
        with self.change():
            for row in self.db.execute(ready, (group + ".%",)).fetchall():
                if digest(row["action"], row["payload"]) != row["sha"]:
                    self._move(row["id"], "denied", "the stored payload no longer matches its approval")
                elif row["expires"] < time.time():
                    self._move(row["id"], "expired", "approved, but too old to run")
                else:
                    self._move(row["id"], "running", "writing")
                    return {**dict(row), "attempt": self.job(row["job"])["attempt"]}
        return None

    def finish_write(self, write_id, ok, result):
        with self.change():
            if self.write(write_id)["state"] != "running":
                raise Refused(f"D{write_id} is not running")
            self._move(write_id, "written" if ok else "unsure", result, result=str(result)[:2000])

    def expire(self, now=None):
        now = now or time.time()
        with self.change():
            for row in self.db.execute("SELECT * FROM writes WHERE state = 'asked' AND expires < ?", (now,)).fetchall():
                self._move(row["id"], "expired", "no answer in time")
            for row in self.db.execute("SELECT * FROM writes WHERE state = 'running' AND expires < ?",
                                       (now - 600,)).fetchall():
                self._move(row["id"], "unsure", "the writer went silent; check by hand, it will not run again")

    def untold(self, wait=0.0):
        """Writes whose latest state the person has not been told about."""
        return self._until(self._untold, wait)

    def _untold(self):
        with self.lock:
            codes = {"asked": 1, "approved": 2, "running": 2}
            rows = self.db.execute("SELECT * FROM writes ORDER BY id DESC LIMIT 50").fetchall()
            return [dict(r) for r in reversed(rows) if r["told"] < codes.get(r["state"], 3) != 2]

    def told(self, write_id, state):
        with self.change():
            self.db.execute("UPDATE writes SET told = ? WHERE id = ?", (1 if state == "asked" else 3, write_id))
