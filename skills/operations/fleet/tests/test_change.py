import subprocess
import unittest

from .helpers import SandboxCase

from fleet import change, handover, sandbox


def git(where, *args):
    done = subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                           "commit.gpgsign=false", *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def commit(where, name, text):
    (where / name).write_text(text)
    git(where, "add", ".")
    git(where, "commit", "-qm", name)


class ChangeTest(SandboxCase):
    def setUp(self):
        super().setUp()
        hub, self.src = self.tmp / "hub", self.tmp / "src"
        hub.mkdir()
        git(hub, "init", "-q", "-b", "main")
        commit(hub, "a.txt", "start\n")
        git(self.tmp, "clone", "-q", str(hub), str(self.src))
        commit(self.src, "private.txt", "not published\n")
        self.box = sandbox.prepare(self.realm, 1, 1)
        self.work = self.box / "work"
        change.start(str(self.src), self.box, "fleet/job-1")

    def seal(self):
        handover.save(self.realm, self.box)
        return change.seal(self.realm, str(self.src), self.box, "Add new")

    def objects(self):
        """Every path in the whole history of the sealed change."""
        where = self.tmp / "opened"
        where.mkdir()
        head = change.unpack(change.beside(self.box, "bundle"), where)
        return head, set(git(where, "log", "--format=", "--name-only", head).split())

    def test_unpublished_commits_never_reach_the_worker(self):
        self.assertFalse((self.work / "private.txt").exists())
        self.assertEqual(git(self.work, "log", "--format=%s"), "a.txt")

    def test_only_the_final_files_are_sealed(self):
        commit(self.work, "secret.txt", "oops")
        git(self.work, "rm", "-q", "secret.txt")
        commit(self.work, "new.txt", "new\n")
        head, changes = self.seal()
        self.assertIn("new.txt", changes)
        self.assertEqual(self.objects(), (head, {"a.txt", "new.txt"}))

    def test_links_and_program_bits_are_listed(self):
        (self.work / "ln").symlink_to("/etc/hosts")
        (self.work / "run").write_text("x")
        (self.work / "run").chmod(0o755)
        commit(self.work, "other", "x")
        changes = self.seal()[1]
        self.assertIn("create mode 120000 ln", changes)
        self.assertIn("create mode 100755 run", changes)

    def test_checker_gets_exactly_the_sealed_commit(self):
        commit(self.work, "new.txt", "new\n")
        (self.work / "left-out.txt").write_text("never committed")
        head, _ = self.seal()
        commit(self.work, "late.txt", "after the job")
        box = sandbox.prepare(self.realm, 2, 1)
        change.check_out(change.beside(self.box, "bundle"), box / "work", "fleet/job-1")
        self.assertEqual(git(box / "work", "rev-parse", "HEAD"), head)
        self.assertEqual({p.name for p in (box / "work").iterdir()}, {".git", "a.txt", "new.txt"})

    def test_refuses_nothing_and_too_much(self):
        with self.assertRaisesRegex(handover.HandoverError, "nothing was committed"):
            self.seal()
        for n in range(200):
            (self.work / f"a-rather-long-file-name-{n}").write_text("x")
        commit(self.work, "b", "x")
        with self.assertRaisesRegex(handover.HandoverError, "too long for a person"):
            self.seal()

    def test_a_planted_git_program_runs_only_in_a_sandbox(self):
        commit(self.work, "new.txt", "new\n")
        mark = self.tmp / "s/ran"
        hook = self.work / ".git/hooks"
        hook.mkdir(exist_ok=True)
        for name in ("reference-transaction", "post-checkout"):
            (hook / name).write_text(f"#!/bin/sh\ntouch {mark}\n")
            (hook / name).chmod(0o755)
        with open(self.work / ".git/config", "a", encoding="utf-8") as config:
            config.write(f"[core]\n\tfsmonitor = touch {mark}\n\tsshCommand = touch {mark}\n")
        self.seal()
        self.assertFalse(mark.exists())


if __name__ == "__main__":
    unittest.main()
