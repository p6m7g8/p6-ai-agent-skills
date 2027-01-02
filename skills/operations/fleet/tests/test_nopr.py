"""A job is told up front when its repo has no GitHub entry, so no pull request can be sent."""
from .helpers import RealmCase

from fleet import runner


class NoPullRequestTest(RealmCase):
    def assertNoWarning(self, prompt):
        self.assertNotIn(runner.NO_PR_PLAN, prompt)
        self.assertNotIn(runner.NO_PR_WORK, prompt)

    def prompt(self, kind, repo, **more):
        job = {"id": 1, "kind": kind, "prompt": "do it", "needs": "[]", "parent": 0, "repo": repo, "round": 0,
               "epic": "docs", **more}

        def ask(op, **args):
            return {"job": {"result": "r"}}.get(op, [])

        return runner.prompt_for(self.realm, job, ask)

    def test_plan_and_work_are_told_when_there_is_no_entry_or_no_repo(self):
        self.assertNotIn("other", self.realm.github)
        for repo in ("other", None):
            self.assertIn(runner.NO_PR_PLAN, self.prompt("plan", repo))
            self.assertIn(runner.NO_PR_WORK, self.prompt("work", repo))
            self.assertNotIn(runner.NO_PR_WORK, self.prompt("plan", repo))
            self.assertNotIn(runner.NO_PR_PLAN, self.prompt("work", repo))

    def test_nothing_is_added_when_the_repo_has_an_entry(self):
        self.assertIn("demo", self.realm.github)
        for kind in ("plan", "work"):
            self.assertNoWarning(self.prompt(kind, "demo"))

    def test_research_and_check_get_no_warning(self):
        for kind in ("research", "check"):
            for repo in ("other", None, "demo"):
                self.assertNoWarning(self.prompt(kind, repo))

    def test_a_resumed_job_is_not_told_to_write_a_request_it_cannot_send(self):
        again = "../requests is empty: write your request again if the job calls for one."
        resumed = {"resumed": 1, "resumed_job": 1}
        for kind in ("plan", "work"):
            self.assertNotIn("write your request again", self.prompt(kind, "other", **resumed).lower())
            self.assertIn("../requests is empty.", self.prompt(kind, None, **resumed))
            self.assertIn(again, self.prompt(kind, "demo", **resumed))
        for kind in ("research", "check"):
            self.assertIn(again, self.prompt(kind, "other", **resumed))
