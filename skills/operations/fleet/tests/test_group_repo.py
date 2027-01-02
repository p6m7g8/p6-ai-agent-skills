"""A goal on a group of repos sends each job to one repo of the group."""
import dataclasses
import json
import os
import subprocess

from .helpers import EpicBroker, RealmCase
from .test_flow import pack

from fleet import broker, handover, runner

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def make_repo(path, name, text, publish=True, later=None):
    """A git repo with one commit; published means refs/remotes/origin/HEAD points at it. `later` is a local commit."""
    path.mkdir(parents=True)
    run = lambda *args: subprocess.run([*GIT, "-C", str(path), *args], check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    (path / name).write_text(text)
    run("add", ".")
    run("commit", "-qm", "a")
    if publish:
        run("update-ref", "refs/remotes/origin/main", "HEAD")
        run("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    if later:
        (path / later).write_text("unpublished\n")
        run("add", ".")
        run("commit", "-qm", "b")


class GroupCase(RealmCase):
    def setUp(self):
        super().setUp()
        group = self.tmp / "dotfiles"
        make_repo(group / "alpha", "a.txt", "alpha\n", later="local.txt")
        make_repo(group / "beta", "b.txt", "beta\n")
        make_repo(group / "gamma", "c.txt", "gamma\n", publish=False)
        (group / "alpha/.git/hooks/post-checkout").write_text("#!/bin/sh\ntouch /tmp/fleet-hook-ran\n")
        make_repo(self.tmp / "solo", "s.txt", "solo\n")
        repos = {"dotfiles": str(group), "dotfiles/alpha": str(group / "alpha"), "dotfiles/beta": str(group / "beta"),
                 "dotfiles/gamma": str(group / "gamma"), "solo": str(self.tmp / "solo"),
                 "other": str(self.tmp / "solo")}
        self.realm = dataclasses.replace(self.realm, repos=repos, github={k: "o/x" for k in repos if "/" in k})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.group = group

    def plan(self, steps, repo="dotfiles"):
        goal = self.b.submit("g", "p", kind="plan", repo=repo)
        mine = self.b.claim("t", "dispatcher")
        reply = json.dumps({"jobs": [{"title": "t", "prompt": "p", **step} for step in steps]})
        self.b.finish(mine["id"], mine["lease"], True, reply, 0.1)
        return goal

    def refused(self, steps, *words, repo="dotfiles"):
        goal = self.plan(steps, repo)
        self.assertEqual(self.b.job(goal)["state"], "queued")
        self.assertEqual(self.b.outcomes(goal), [])
        for word in words:
            self.assertIn(word, self.b.job(goal)["feedback"])
        self.b.cancel(goal)  # so the next claim is not this goal again

    def repos(self, goal):
        return [self.b.job(j["id"])["repo"] for j in self.b.outcomes(goal)]


class ChooseTest(GroupCase):
    def test_each_job_gets_the_repo_it_names(self):
        goal = self.plan([{"repo": "dotfiles/alpha"}, {"repo": "dotfiles/beta"}, {"repo": "dotfiles"}, {}])
        self.assertEqual(self.repos(goal), ["dotfiles/alpha", "dotfiles/beta", "dotfiles", "dotfiles"])

    def test_no_field_means_the_goals_repo(self):
        self.assertEqual(self.repos(self.plan([{}], repo="solo")), ["solo"])

    def test_other_repos_are_refused(self):
        for bad in ("solo", "other", "dotfiles/nope", "dotfiles/", "dotfiles/alpha/x", "dotfilesx/alpha", ""):
            with self.subTest(bad):
                self.refused([{"repo": bad}], "repo must be")
        self.refused([{"repo": "dotfiles/alpha"}], "repo must be", repo="solo")

    def test_only_text_is_accepted(self):
        for bad in (None, 7, ["dotfiles/alpha"], {"a": 1}, True):
            with self.subTest(bad):
                self.refused([{"repo": bad}], "must be text")

    def test_research_and_lookup_jobs_get_no_repo(self):
        self.refused([{"kind": "research", "repo": "dotfiles/alpha"}], "only a work job")
        self.refused([{"kind": "lookup", "source": "s", "repo": "dotfiles/alpha"}], "only a work job")

    def test_a_goal_with_no_repo_cannot_choose(self):
        self.refused([{"repo": "dotfiles/alpha"}], "has no repo", repo="")
        self.refused([{"repo": ""}], "has no repo", repo="")


class ContinueTest(GroupCase):
    def failed(self, repo):
        """A goal on the group with one failed work job in `repo`, and the goal being planned again."""
        goal = self.b.submit("g", "p", kind="plan", repo="dotfiles")
        mine = self.b.claim("t", "dispatcher")
        old = self.b._add("work", "t", "p", parent=goal, state="failed", repo=repo)
        return mine, old

    def again(self, old_repo, **step):
        mine, old = self.failed(old_repo)
        reply = json.dumps({"jobs": [{"title": "t", "prompt": "p", "continues": f"#{old}", **step}]})
        self.b.finish(mine["id"], mine["lease"], True, reply, 0.1)
        return mine["id"]

    def test_a_continuation_takes_the_old_repo(self):
        goal = self.again("dotfiles/alpha")
        self.assertEqual(self.repos(goal)[-1], "dotfiles/alpha")

    def test_the_same_repo_is_accepted(self):
        goal = self.again("dotfiles/alpha", repo="dotfiles/alpha")
        self.assertEqual(self.repos(goal)[-1], "dotfiles/alpha")

    def test_a_different_repo_is_refused(self):
        goal = self.again("dotfiles/alpha", repo="dotfiles/beta")
        self.assertIn("its repo must be 'dotfiles/alpha'", self.b.job(goal)["feedback"])
        self.assertEqual(len(self.repos(goal)), 1)  # only the old job
        self.b.cancel(goal)
        goal = self.again("dotfiles/alpha", repo="dotfiles")
        self.assertIn("its repo must be", self.b.job(goal)["feedback"])

    def test_a_check_takes_the_repo_of_its_job(self):
        goal = self.plan([{"repo": "dotfiles/beta"}])
        work = self.b.claim("w", "worker")
        self.assertEqual(work["repo"], "dotfiles/beta")
        self.b.finish(work["id"], work["lease"], True, "done", 0.1)
        check = self.b.claim("c", "checker")
        self.assertEqual((check["kind"], check["repo"]), ("check", "dotfiles/beta"))
        self.assertEqual(self.b.job(goal)["repo"], "dotfiles")


class LookTest(GroupCase):
    def run_job(self, repo, kind="plan"):
        goal = self.b.submit("g", "p", kind="plan", repo=repo) if kind == "plan" else None
        if kind == "plan":
            job = self.b.claim("t", "dispatcher")
        else:
            self.b.submit("w", "p", repo=repo)
            job = self.b.claim("t", "worker")
        self.assertTrue(goal or job)
        return job

    def fill(self, job):
        box = runner.sandbox.prepare(self.realm, job["id"], job["attempt"])
        runner.fill(self.realm, job, box, self.ask, pack)
        return box

    def ask(self, op, **args):
        return getattr(self.b, op)(**args)

    def test_a_plan_sees_the_published_files_of_each_member(self):
        job = self.run_job("dotfiles")
        box = self.fill(job)
        work = box / "work"
        self.assertEqual((work / "alpha/a.txt").read_text(), "alpha\n")
        self.assertEqual((work / "beta/b.txt").read_text(), "beta\n")
        self.assertFalse((work / "alpha/local.txt").exists())  # never unpublished work
        self.assertFalse((work / "alpha/.git").exists())
        self.assertFalse((work / "gamma").exists())
        self.assertTrue((work / ".git").is_dir())  # a fresh repo of its own
        self.assertFalse(os.path.exists("/tmp/fleet-hook-ran"))
        self.assertEqual(job["unpublished"], ["dotfiles/gamma"])
        self.assertEqual(subprocess.run(["git", "-C", str(self.group / "alpha"), "status", "--porcelain"],
                                        capture_output=True, text=True).stdout, "")

    def test_the_prompt_names_the_repos_and_the_ones_left_out(self):
        job = self.run_job("dotfiles")
        self.fill(job)
        prompt = runner.prompt_for(self.realm, job, self.ask)
        self.assertIn("dotfiles/alpha, dotfiles/beta, dotfiles/gamma", prompt)
        self.assertIn("dotfiles/gamma", prompt.split("no published branch")[1])
        self.assertIn("git remote set-head origin --auto", prompt)

    def test_other_goals_hear_nothing_new(self):
        job = self.run_job("solo")
        self.fill(job)
        prompt = runner.prompt_for(self.realm, job, self.ask)
        self.assertNotIn("group", prompt)
        self.assertNotIn("set-head", prompt)

    def test_a_group_that_is_a_git_repo_keeps_the_old_way(self):
        make_repo(self.tmp / "made", "m.txt", "made\n")
        repos = {**self.realm.repos, "made": str(self.tmp / "made"), "made/x": str(self.tmp / "solo")}
        self.realm = dataclasses.replace(self.realm, repos=repos)
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        box = self.fill(self.run_job("made"))
        self.assertEqual((box / "work/m.txt").read_text(), "made\n")
        self.assertFalse((box / "work/x").exists())

    def test_a_work_job_on_a_plain_group_must_choose(self):
        job = self.run_job("dotfiles", kind="work")
        with self.assertRaises(handover.HandoverError) as raised:
            self.fill(job)
        self.assertIn("choose one of dotfiles/alpha", str(raised.exception))

    def test_a_work_job_on_a_member_gets_that_repo(self):
        box = self.fill(self.run_job("dotfiles/beta", kind="work"))
        self.assertEqual({p.name for p in (box / "work").iterdir()} - {".git"}, {"b.txt"})

    def test_an_earlier_attempt_is_resumed(self):
        job = self.run_job("dotfiles")
        box = self.fill(job)
        (box / "requests/notes.md").write_text("n\n")
        pack(self.realm, box)
        again = dict(job, attempt=job["attempt"] + 1)
        box = self.fill(again)
        self.assertEqual(again["resumed"], job["attempt"])
        self.assertEqual((box / "work/beta/b.txt").read_text(), "beta\n")
        self.assertEqual(again["unpublished"], ["dotfiles/gamma"])
        self.assertIn("git remote set-head origin --auto", runner.prompt_for(self.realm, again, self.ask))
