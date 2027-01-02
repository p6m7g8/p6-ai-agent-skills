import json
import subprocess

from .helpers import RAW, SandboxCase

from .helpers import EpicBroker
from fleet import broker, change, config, github_writer, runner, sandbox


def git(where, *args):
    done = subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                           "commit.gpgsign=false", *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


class GithubWriterTest(SandboxCase):
    def setUp(self):
        super().setUp()
        self.src, self.hub = self.tmp / "src", self.tmp / "hub.git"
        self.src.mkdir()
        git(self.src, "init", "-q", "-b", "main")
        (self.src / "a.txt").write_text("start\n")
        git(self.src, "add", ".")
        git(self.src, "commit", "-qm", "a")
        git(self.tmp, "clone", "-q", "--bare", str(self.src), str(self.hub))
        git(self.src, "remote", "add", "origin", str(self.hub))
        git(self.src, "fetch", "-q", "origin")
        git(self.src, "remote", "set-head", "origin", "main")
        self.realm = config.parse({**RAW, "name": "alpha", "repos": {"demo": str(self.src)}})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.sent, self.taken = [], False

    def ask(self, op, **args):
        return getattr(self.b, op)(**{k: 0 if k == "wait" else v for k, v in args.items()})

    def send(self, token, method, path, body=None):
        """A fake GitHub: it takes a new branch, makes a signed commit with the tree that was approved."""
        self.sent.append((method, path, body))
        if path.endswith("/git/refs") and self.taken:
            raise OSError("GitHub said 422: Reference already exists")
        if path.startswith("/repos/octocat/demo/git/commits/"):
            head = git(self.tmp, "--git-dir", str(self.tmp / "h"), "rev-parse", "HEAD")
            return {"parents": [{"sha": git(self.src, "rev-parse", "main")}], "verification": {"verified": True},
                    "tree": {"sha": git(self.tmp, "--git-dir", str(self.tmp / "h"), "rev-parse", f"{head}^{{tree}}")}}
        if path == "/graphql":
            return {"data": {"createCommitOnBranch": {"commit": {"oid": "c" * 40}}}}
        return {"default_branch": "main", "html_url": "https://example/pull/1"}

    def do(self, realm, row, token):
        box = runner.box_of(realm, {"id": row["job"], "attempt": row["attempt"]})
        git(self.tmp, "init", "-q", "--bare", str(self.tmp / "h"))
        git(self.tmp, "--git-dir", str(self.tmp / "h"), "fetch", "-q", str(change.beside(box, "bundle")), "HEAD:refs/h")
        git(self.tmp, "--git-dir", str(self.tmp / "h"), "symbolic-ref", "HEAD", "refs/h")
        return github_writer.draft_pr(realm, row, token, self.send)

    def added(self):
        """The files sent to the commit mutation."""
        call = next((c for c in self.sent if c[1] == "/graphql"), None)
        return call and [a["path"] for a in call[2]["variables"]["input"]["fileChanges"]["additions"]]

    def work(self, attack=""):
        def worker(realm, job, box, ask, token):
            (box / "work/new.txt").write_text("new\n")
            git(box / "work", "add", ".")
            git(box / "work", "commit", "-qm", "b")
            (box / "requests/writes.json").write_text(
                json.dumps([{"action": "github.draft_pr", "title": "Add new", "body": "why"}]))
            if attack:
                sandbox.popen(realm, box, ["/bin/bash", "-c", attack]).wait()
            return True, "did it", 0.1, ""

        self.b.submit("t", "p", repo="demo")
        runner.step(self.realm, "w", "worker", self.ask, "", wait=0, run=worker)
        runner.step(self.realm, "c", "checker", self.ask, "", wait=0,
                    run=lambda *a: (True, '{"verdict": "pass"}', 0.1, ""))
        return self.b.write(1)

    def test_planted_links_cannot_pull_in_another_realms_commit(self):
        other = self.tmp / "s/beta"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        (other / "private.txt").write_text("canary")
        git(other, "add", ".")
        git(other, "commit", "-qm", "private")
        attack = (f"echo {other}/.git/objects > .git/objects/info/alternates; "
                  f"ln -sf {other}/.git/refs/heads/main .git/refs/heads/fleet/job-1")
        with self.assertRaises(broker.Refused):
            self.work(attack)
        self.assertIn(self.b.job(1)["state"], ("queued", "failed"))

    def test_request_to_open_pull_request(self):
        row = self.work()
        self.assertIn("new.txt", json.loads(row["payload"])["changes"])
        self.assertIsNone(github_writer.step(self.realm, self.ask, "tok", self.do))
        self.b.decide(1, row["sha"], True, "me")
        self.assertEqual(github_writer.step(self.realm, self.ask, "tok", self.do), "https://example/pull/1")
        self.assertEqual(self.added(), ["new.txt"])
        refs = next(c for c in self.sent if c[1].endswith("/git/refs"))
        self.assertEqual(refs[2], {"ref": "refs/heads/fleet/job-1", "sha": git(self.src, "rev-parse", "main")})
        method, path, body = self.sent[-1]
        self.assertEqual((method, path), ("POST", "/repos/octocat/demo/pulls"))
        self.assertEqual((body["draft"], body["base"]), (False, "main"))
        self.assertEqual(self.b.write(1)["state"], "written")

    def test_a_write_given_up_on_does_not_stop_the_writer(self):
        row = self.work()
        self.b.decide(1, row["sha"], True, "me")

        def slow(realm, row, token):
            self.b.expire(row["expires"] + 9999)
            return "https://example/pull/1"

        github_writer.step(self.realm, self.ask, "tok", slow)
        self.assertEqual(self.b.write(1)["state"], "unsure")

    def test_never_overwrites_a_branch(self):
        row = self.work()
        self.taken = True
        self.b.decide(1, row["sha"], True, "me")
        github_writer.step(self.realm, self.ask, "tok", self.do)
        self.assertEqual(self.b.write(1)["state"], "unsure")
        self.assertIsNone(self.added())
        self.assertFalse(any(c[1].endswith("/pulls") for c in self.sent))

    def test_work_changed_after_approval_is_not_pushed(self):
        row = self.work()
        self.b.decide(1, row["sha"], True, "me")
        work = self.realm.state / "jobs/1.1/work"
        (work / "late.txt").write_text("sneaky")
        git(work, "add", ".")
        git(work, "commit", "-qm", "late")
        github_writer.step(self.realm, self.ask, "tok", self.do)
        self.assertEqual(self.added(), ["new.txt"])

    def test_can_only_open_pull_requests(self):
        text = (config.Path(github_writer.__file__)).read_text()
        for word in ("/merge", "DELETE", "PATCH", "PUT", "/ready", "convert"):
            self.assertNotIn(word, text)
