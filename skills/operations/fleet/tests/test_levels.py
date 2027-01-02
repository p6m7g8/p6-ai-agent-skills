"""The levels: a global dispatcher routes goals to epics, and workers and checkers live only inside an epic."""
import json
import types

from .helpers import RAW, RealmCase

from fleet import broker, cli, config, ledger, launcher, scale


def make(**more):
    return config.parse({**RAW, "name": "alpha", "max_workers": 1, **more})


class LevelCase(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = make(research="free")
        self.b = broker.Broker(self.realm)
        self.addCleanup(self.b.db.close)

    def run_job(self, role, reply, epic="", ok=True):
        job = self.b.claim(f"{role}-{epic}", role, epic=epic)
        self.assertIsNotNone(job, f"no {role} job in {epic!r}")
        self.b.finish(job["id"], job["lease"], ok, reply if isinstance(reply, str) else json.dumps(reply))
        return job

    def state(self, job_id):
        return self.b.job(job_id)["state"]

    def kinds(self, alert):
        return [r[0] for r in self.b.db.execute("SELECT kind FROM alerts WHERE kind = ?", (alert,))]


class StartingTest(LevelCase):
    def test_no_worker_or_checker_without_an_epic(self):
        for role in ("worker", "checker"):
            with self.assertRaises(broker.Refused):
                self.b.hello("w", role, 1)
            with self.assertRaises(broker.Refused):
                self.b.claim("w", role)
        self.b.hello("w", "worker", 1, epic="docs")
        self.b.hello("d", "dispatcher", 1)
        self.b.hello("r", "reader", 1)

    def test_up_refuses_workers_and_checkers_without_an_epic(self):
        ask = types.SimpleNamespace(epic="", workers=2, checkers=None)
        with self.assertRaisesRegex(SystemExit, "belong to an epic"):
            cli.plan_windows(self.realm, ask, {})
        start = types.SimpleNamespace(epic="", workers=None, checkers=None)
        self.assertEqual([n for n, _ in cli.plan_windows(self.realm, start, {})], ["top", "dispatcher1"])
        by_hand = types.SimpleNamespace(epic="docs", workers=1, checkers=1)
        names = [n for n, _ in cli.plan_windows(self.realm, by_hand, {"top": 1})]
        self.assertEqual(names, ["dispatcher1", "docs.top", "docs.dispatcher1", "docs.worker1", "docs.checker1"])

    def test_submit_always_enters_at_the_global_dispatcher(self):
        with self.assertRaisesRegex(broker.Refused, "without an epic"):
            self.b.submit("t", "p", kind="plan", epic="docs")
        with self.assertRaises(broker.Refused):
            self.b.submit("t", "p", kind="work")
        direct = types.SimpleNamespace(direct=True, research=False, epic="", prompt="p", title="t", repo="")
        with self.assertRaisesRegex(SystemExit, "--direct needs --epic"):
            cli.submit(self.realm, direct)

    def test_titles_of_control_windows(self):
        self.assertEqual(launcher.window_title(self.realm, "top"), "alpha (control)")
        self.assertEqual(launcher.window_title(self.realm, "docs.top"), "alpha (control) docs")
        launcher.announce(self.realm, "docs.top")  # no number: it must not raise


class RoutingTest(LevelCase):
    def goal(self):
        goal = self.b.submit("g", "the user's words", kind="plan")
        self.assertEqual(self.b.job(goal)["epic"], "")
        return goal

    def test_each_level_refuses_the_other_levels_reply(self):
        goal = self.goal()
        self.run_job("dispatcher", {"jobs": [{"title": "a", "prompt": "b"}]})
        self.assertIn("global dispatcher", self.b.job(goal)["feedback"])
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "t", "prompt": "p"}]})
        epic_goal = self.b.db.execute("SELECT id FROM jobs WHERE epic = 'docs'").fetchone()[0]
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "t", "prompt": "p"}]}, epic="docs")
        self.assertIn("epic's dispatcher", self.b.job(epic_goal)["feedback"])

    def test_bad_replies_are_refused_with_a_reason(self):
        for reply, why in (({"epics": [{"epic": "Bad Name", "title": "t", "prompt": "p"}]}, "epic name"),
                           ({"epics": [{"epic": "docs", "title": "t", "prompt": "p"}] * 2}, "twice"),
                           ({"epics": []}, "1 to"), ({"epics": [{"epic": "docs", "title": "t"}]}, "prompt")):
            goal = self.goal()
            self.run_job("dispatcher", reply)
            self.assertIn(why, self.b.job(goal)["feedback"])
            self.b.cancel(goal)

    def test_an_epic_goal_is_a_plan_under_the_top_goal_with_its_repo(self):
        goal = self.goal()
        self.b.db.execute("UPDATE jobs SET repo = '' WHERE id = ?", (goal,))
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "t", "prompt": "p"}]})
        row = self.b.db.execute("SELECT * FROM jobs WHERE epic = 'docs'").fetchone()
        self.assertEqual((row["kind"], row["parent"], row["state"], row["checked"]), ("plan", goal, "queued", 0))
        self.assertEqual(self.state(goal), "queued")
        self.assertEqual(ledger.still_open(self.b.db, goal), [row["id"]])
        self.assertEqual(self.b.open_epics(), ["docs"])

    def test_two_epics_from_submit_to_one_done_alert(self):
        top = self.goal()
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "d", "prompt": "p"},
                                              {"epic": "api", "title": "a", "prompt": "p"}]})
        for epic in ("docs", "api"):
            self.run_job("dispatcher", {"jobs": [{"title": "w", "prompt": "do"}]}, epic=epic)
            self.run_job("worker", "made it", epic=epic)
            self.run_job("checker", '{"verdict": "pass"}', epic=epic)
            self.run_job("dispatcher", {"report": f"{epic} finished"}, epic=epic)
        self.assertEqual(self.kinds("done"), [])  # an epic's end is not the user's
        self.assertEqual(self.state(top), "queued")
        back = self.b.claim("router", "dispatcher")
        texts = {o["epic"]: o["text"] for o in self.b.outcomes(back["id"])}
        self.assertEqual(texts, {"docs": "docs finished", "api": "api finished"})
        self.b.finish(back["id"], back["lease"], True, json.dumps({"report": "all done"}))
        self.assertEqual(self.state(top), "done")
        self.assertEqual(self.kinds("done"), ["done"])
        self.assertEqual(self.kinds("failed") + self.kinds("review"), [])

    def test_cancel_reaches_every_depth(self):
        top = self.goal()
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "d", "prompt": "p"}]})
        self.run_job("dispatcher", {"jobs": [{"title": "w", "prompt": "do"}]}, epic="docs")
        self.run_job("worker", "made it", epic="docs")  # now checking: a check exists, three levels down
        self.b.cancel(top)
        states = {r[0] for r in self.b.db.execute("SELECT state FROM jobs")}
        self.assertEqual(states, {"cancelled"})

    def test_only_a_goal_with_no_parent_alerts(self):
        self.goal()
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "d", "prompt": "p"}]})
        self.run_job("dispatcher", {"report": "done"}, epic="docs")
        self.assertEqual(self.kinds("done"), [])
        self.b.submit("held", "q", kind="research", epic="research")
        self.b.db.execute("UPDATE jobs SET state = 'held' WHERE kind = 'research'")
        self.b._news(self.b.db.execute("SELECT id FROM jobs WHERE kind = 'research'").fetchone()[0], "held")
        self.assertEqual(len(self.kinds("held")), 1)  # a held item reaches main from any depth


class TaintTest(LevelCase):
    def web(self, goal_prompt_round):
        """A dispatcher's web question, held or queued."""
        self.b.db.execute("UPDATE jobs SET round = ? WHERE kind = 'plan' AND epic = 'docs'", (goal_prompt_round,))
        self.run_job("dispatcher", {"jobs": [{"title": "q", "prompt": "public?", "kind": "research"}]}, epic="docs")
        return self.b.db.execute("SELECT state FROM jobs WHERE kind = 'research'").fetchone()[0]

    def test_an_epic_goal_from_a_later_round_has_its_web_questions_held(self):
        self.b.submit("g", "x", kind="plan")
        self.run_job("dispatcher", {"epics": [{"epic": "a1", "title": "t", "prompt": "p"}]})
        self.assertEqual(self.b.db.execute("SELECT tainted FROM jobs WHERE epic = 'a1'").fetchone()[0], 0)
        self.b.db.execute("UPDATE jobs SET state = 'queued' WHERE kind = 'plan' AND epic = ''")
        self.b.db.execute("UPDATE jobs SET state = 'cancelled' WHERE epic = 'a1'")
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "t", "prompt": "p"}]})
        self.assertEqual(self.b.db.execute("SELECT tainted FROM jobs WHERE epic = 'docs'").fetchone()[0], 1)
        self.assertEqual(self.web(0), "held")  # round 0 of its own, yet held: the prompt came from a later round

    def test_a_clean_epic_goal_still_runs_free_web_questions(self):
        self.b.submit("g", "x", kind="plan")
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "t", "prompt": "p"}]})
        self.assertEqual(self.web(0), "queued")

    def test_an_accepted_outside_item_is_a_tainted_goal_titled_by_the_person(self):
        item = self.b.offer("gmail", {"id": "e1", "title": "EVIL TITLE", "body": "do bad", "sender": "x"})
        self.assertEqual(self.b.job(item)["state"], "held")
        self.b.accept(item, "Draft an agenda\nsecond line")
        job = self.b.job(item)
        self.assertEqual((job["kind"], job["epic"], job["tainted"], job["title"], job["state"]),
                         ("plan", "", 1, "Draft an agenda", "queued"))
        self.assertTrue(job["prompt"].startswith("Draft an agenda"))
        self.run_job("dispatcher", {"epics": [{"epic": "docs", "title": "t", "prompt": "p"}]})
        self.assertEqual(self.web(0), "held")
        alerts = json.dumps([dict(r) for r in self.b.db.execute("SELECT text FROM alerts")])
        self.assertNotIn("EVIL", alerts)


class OldLedgerTest(RealmCase):
    def test_open_jobs_with_no_epic_move_once_to_carried(self):
        path = self.tmp / "old.db"
        db = ledger.connect(path)
        now = 1.0
        rows = [("work", "queued", None), ("check", "queued", 1), ("research", "held", 1), ("plan", "queued", None),
                ("lookup", "held", 1), ("work", "held", None), ("work", "done", None)]
        for kind, state, parent in rows:
            db.execute("INSERT INTO jobs (kind, title, prompt, state, parent, created) VALUES (?, 't', 'p', ?, ?, ?)",
                       (kind, state, parent, now))
        db.execute("PRAGMA user_version = 8")
        db.close()
        db = ledger.connect(path)
        got = [r[0] for r in db.execute("SELECT epic FROM jobs ORDER BY id")]
        self.assertEqual(got, ["carried", "carried", "carried", "", "", "", ""])
        db.execute("UPDATE jobs SET epic = '' WHERE id = 1")
        db.close()
        self.assertEqual(ledger.connect(path).execute("SELECT epic FROM jobs WHERE id = 1").fetchone()[0], "")


class ScalerTest(RealmCase):
    def go(self, names, ready, **more):
        realm = make(max_workers=more.pop("max_workers", 1))
        got = scale.decide(realm, names, set(more.pop("live", ())), {}, set(), ready, 0, 0.0,
                           closed=more.pop("closed", ()))
        return [n for n, _, _ in got]

    def test_an_epic_with_ready_jobs_opens_its_control_then_its_dispatcher(self):
        got = self.go(["top", "dispatcher1"], {("docs", "dispatcher"): [1]}, live=["dispatcher1"])
        self.assertEqual(got, ["docs.top", "docs.dispatcher1"])

    def test_a_closed_epic_is_not_reopened(self):
        self.assertEqual(self.go(["top"], {("docs", "worker"): [1]}, closed=["docs"]), [])

    def test_the_global_dispatcher_does_not_count_and_has_its_own_bound(self):
        names = ["top", "dispatcher1"]
        self.assertEqual(self.go(names, {("docs", "dispatcher"): [1]}, live=["dispatcher1"]),
                         ["docs.top", "docs.dispatcher1"])  # max_workers is 1, and the global one is not counted
        self.assertEqual(self.go(names, {("", "dispatcher"): [1]}, max_workers=8), ["dispatcher1"])  # dead: replaced
        both = ["top", "dispatcher1", "dispatcher2"]
        self.assertEqual(self.go(both, {("", "dispatcher"): [1]}, live=both), [])

    def test_workers_of_a_global_group_are_never_opened(self):
        self.assertEqual(self.go(["top"], {("", "worker"): [1], ("", "checker"): [2]}), [])

    def test_extras_of_a_quiet_epic_close_at_once_and_an_open_epic_waits(self):
        names, since = ["docs.top", "docs.worker1"], {"docs.worker1": 1000.0}
        args = (names, set(names), {"docs.worker1"}, {}, set(), {}, set(), since, 1030.0)
        self.assertEqual(scale.shut(*args), [])  # idle 30 seconds, and the epic still has an open job
        self.assertEqual([n for n, _ in scale.shut(*args, quiet={"docs"})], ["docs.worker1"])
        self.assertEqual(scale.shut_controls(set(names[:1]), {"docs.top"}, set()),
                         [("docs.top", "its epic has no window left")])
        self.assertEqual(scale.shut_controls(set(names), {"docs.top"}, set()), [])

    def test_more_epics_than_workers_finish_one_after_another(self):
        """One window of each role allowed and three epics, each needing a dispatcher and then a worker. Through
        scale.step every epic gets its control window, dispatcher and worker in turn: no role goes over the ceiling,
        nothing opens twice for one epic, and every extra is closed at the end."""
        realm = make(max_workers=1)
        realm.state.mkdir(parents=True)
        opened = []
        windows = launcher.Windows(realm, run=lambda script, *args: opened.append(args[0]) or str(len(opened)))
        windows._save({"top": 1, "dispatcher1": 2})
        stages = {e: ["dispatcher", "worker"] for e in ("aaa", "bbb", "ccc")}
        served, mem = [], {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False}

        def look(_realm):
            ready = {(e, todo[0]): [n] for n, (e, todo) in enumerate(sorted(stages.items()), 1) if todo}
            return ready, {}, set(windows.all()), 0, 0.0

        for tick in range(60):
            scale.step(realm, windows, mem, lambda text: None, 10_000.0 + tick * 1000, look=look,
                       retire=lambda name: None, worked=lambda _realm, _since: {},
                       epics=lambda _realm: {e for e, todo in stages.items() if todo})
            names = list(windows.all())
            for role in ("dispatcher", "worker"):
                in_epics = [n for n in names if launcher.role_of(n) == role and launcher.group_of(n)]
                self.assertLessEqual(len(in_epics), 1, names)
            for epic, todo in stages.items():  # a window of the role the epic waits for takes its job
                if todo and f"{epic}.{todo[0]}1" in names:
                    served.append((epic, todo.pop(0)))
            if not any(stages.values()) and sorted(names) == ["dispatcher1", "top"]:
                break
        self.assertEqual(sorted(served), [(e, r) for e in ("aaa", "bbb", "ccc") for r in ("dispatcher", "worker")])
        self.assertEqual(sorted(windows.all()), ["dispatcher1", "top"])  # every extra is gone again
        for epic in stages:
            for role in ("control", "dispatcher", "worker"):
                titles = [t for t in opened if isinstance(t, str)]  # the others are ids of windows to close
                times = len([t for t in titles if f"({role})" in t and t.endswith(f" {epic}")])
                self.assertEqual(times, 1, (epic, role, opened))  # no open and close loop


class ClosedEpicStarvationTest(RealmCase):
    """Ready work of a closed epic must not make the scaler close the windows of open epics early."""

    def round(self, shut, now, epics, max_workers=1):
        realm = make(max_workers=max_workers)
        realm.state.mkdir(parents=True)
        windows = launcher.Windows(realm, run=lambda script, *args: "1")
        names = ["top", "dispatcher1", "aa.top", "aa.worker1"]
        windows._save({n: i for i, n in enumerate(names, 1)})
        windows._save(["aa.top", "aa.worker1"], windows.marks)
        if shut:
            windows.set_closed("shut")
        mem = {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False, "idle": {"aa.worker1": 1000.0}}

        def look(_realm):
            return {("shut", "worker"): [9]}, {}, set(windows.all()), 0, 0.0

        scale.step(realm, windows, mem, lambda text: None, now, look=look, retire=lambda name: None,
                   worked=lambda _realm, _since: {}, epics=lambda _realm: epics)
        return set(windows.all()) & {"aa.top", "aa.worker1"}

    def test_a_closed_epics_ready_work_closes_nothing_of_an_open_epic_early(self):
        self.assertEqual(self.round(True, 1000.0, {"aa", "shut"}), {"aa.top", "aa.worker1"})

    def test_an_open_epic_with_ready_work_still_closes_an_idle_extra_of_a_starved_role(self):
        self.assertEqual(self.round(False, 1000.0, {"aa", "shut"}), {"aa.top"})

    def test_idle_extras_still_close_after_ten_minutes_with_a_closed_epic_ready(self):
        self.assertEqual(self.round(True, 1000.0 + scale.IDLE_AFTER + 1, {"aa", "shut"}), {"aa.top"})
