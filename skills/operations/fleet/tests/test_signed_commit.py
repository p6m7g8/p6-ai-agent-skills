"""The signed commit flow, with real git and a fake GitHub. Nothing here reaches the real API."""
import base64
import json
import os
import subprocess
from unittest import mock

from .helpers import RealmCase

from fleet import github_writer

REPO = "octocat/demo"


def git(where, *args, data=None):
    done = subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                           "commit.gpgsign=false", *args], capture_output=True, input=data, check=True)
    return done.stdout.decode().strip()


class FakeGitHub:
    """Answers like GitHub: a new branch, a commit with the files it was sent, and a signature."""

    def __init__(self, tree, parent, branch_exists=False, errors=None, tree_is=None, verified=True):
        self.calls, self.files = [], {}
        self.tree, self.parent = tree, parent
        self.branch_exists, self.errors, self.tree_is, self.verified = branch_exists, errors, tree_is, verified

    def __call__(self, token, method, path, body=None):
        self.calls.append((method, path, body))
        if path == f"/repos/{REPO}":
            return {"default_branch": "main"}
        if path.endswith("/git/refs"):
            if self.branch_exists:
                raise OSError("GitHub said 422: Reference already exists")
            return {}
        if path == "/graphql":
            if self.errors:
                return {"data": None, "errors": self.errors}
            fc = body["variables"]["input"]["fileChanges"]
            self.files = {a["path"]: base64.b64decode(a["contents"]) for a in fc["additions"]}
            return {"data": {"createCommitOnBranch": {"commit": {"oid": "c" * 40}}}}
        if path.endswith(f"/git/commits/{'c' * 40}"):
            return {"parents": [{"sha": self.parent}], "tree": {"sha": self.tree_is or self.tree},
                    "verification": {"verified": self.verified, "reason": "valid" if self.verified else "unsigned"}}
        if path.endswith("/pulls"):
            return {"html_url": "https://example/pull/1"}
        raise AssertionError(path)

    def paths(self):
        return [c[1] for c in self.calls]


class SignedCommitTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for name, text in (("old.txt", b"old\n"), ("edit.txt", b"one\n"), ("keep.txt", b"keep\n")):
            (self.repo / name).write_bytes(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.parent = git(self.repo, "rev-parse", "HEAD")

    def seal(self, edit, title="Add things"):
        """Commit what edit does to the repo and pack it like change.seal does."""
        if edit(self.repo) is not True:  # an edit that returns True has staged its own change
            git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "work")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        box = self.tmp / "jobs/1.1"
        box.parent.mkdir(exist_ok=True)
        git(self.repo, "bundle", "create", "-q", str(self.tmp / "jobs/1.1.bundle"), "HEAD")
        self.row = {"job": 1, "attempt": 1, "payload": json.dumps({
            "repo": REPO, "branch": "fleet/job-1", "title": title, "body": "why", "head": self.head})}
        return box

    def run_pr(self, edit, **fake):
        box = self.seal(edit)
        self.fake = FakeGitHub(self.tree, self.parent, **fake)
        with mock.patch.object(github_writer.runner, "box_of", return_value=box):
            return github_writer.draft_pr(self.realm, self.row, "tok", self.fake)

    def refused(self, edit, text, **fake):
        with self.assertRaises(OSError) as ctx:
            self.run_pr(edit, **fake)
        self.assertIn(text, str(ctx.exception))
        return ctx.exception

    def test_addition_edit_and_deletion(self):
        def edit(r):
            (r / "new.txt").write_text("new\n")
            (r / "edit.txt").write_text("two\n")
            (r / "old.txt").unlink()
        self.assertEqual(self.run_pr(edit), "https://example/pull/1")
        self.assertEqual(self.fake.files, {"new.txt": b"new\n", "edit.txt": b"two\n"})
        ref, mutation = self.fake.calls[1], self.fake.calls[2]
        want = {"ref": "refs/heads/fleet/job-1", "sha": self.parent}
        self.assertEqual(ref, ("POST", f"/repos/{REPO}/git/refs", want))
        self.assertEqual(mutation[1], "/graphql")
        self.assertEqual(mutation[2]["query"], github_writer.COMMIT)
        got = mutation[2]["variables"]["input"]
        self.assertEqual(got["expectedHeadOid"], self.parent)
        self.assertEqual(got["message"], {"headline": "Add things"})
        self.assertEqual(got["branch"], {"repositoryNameWithOwner": REPO, "branchName": "fleet/job-1"})
        self.assertEqual(got["fileChanges"]["deletions"], [{"path": "old.txt"}])
        method, path, body = self.fake.calls[-1]
        self.assertEqual((method, path, body["draft"], body["base"]), ("POST", f"/repos/{REPO}/pulls", False, "main"))

    def test_odd_names_and_binary_content(self):
        blob = bytes(range(256)) + b"\r\n\0 \n\n"

        def edit(r):
            (r / "né file ü 日本.txt").write_text("hi\n")
            (r / 'q"uote\nline.bin').write_bytes(blob)
        self.run_pr(edit)
        self.assertEqual(self.fake.files, {"né file ü 日本.txt": b"hi\n", 'q"uote\nline.bin': blob})

    def test_existing_branch_stops_everything(self):
        self.refused(lambda r: (r / "n.txt").write_text("n"), "already exists", branch_exists=True)
        self.assertNotIn("/graphql", self.fake.paths())
        self.assertFalse(any(p.endswith("/pulls") for p in self.fake.paths()))

    def test_graphql_error_in_a_200_reply(self):
        err = self.refused(lambda r: (r / "n.txt").write_text("n"), "left behind for a person",
                           errors=[{"message": "boom"}])
        self.assertIn("boom", str(err))
        self.assertFalse(any(p.endswith("/pulls") for p in self.fake.paths()))

    def test_wrong_tree(self):
        err = self.refused(lambda r: (r / "n.txt").write_text("n"), "not the approved", tree_is="f" * 40)
        self.assertIn("left behind", str(err))
        self.assertFalse(any(p.endswith("/pulls") for p in self.fake.paths()))

    def test_invalid_signature(self):
        self.refused(lambda r: (r / "n.txt").write_text("n"), "signature is not valid", verified=False)
        self.assertFalse(any(p.endswith("/pulls") for p in self.fake.paths()))

    def test_new_executable_file(self):
        def edit(r):
            (r / "run.sh").write_text("#!/bin/sh\n")
            os.chmod(r / "run.sh", 0o755)
        self.refused(edit, "executable")

    def test_mode_change(self):
        def edit(r):
            os.chmod(r / "keep.txt", 0o755)
        self.refused(edit, "mode")

    def test_symlink(self):
        self.refused(lambda r: (r / "link").symlink_to("keep.txt"), "symlink")

    def test_removing_a_symlink(self):
        (self.repo / "link").symlink_to("keep.txt")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "link")
        self.parent = git(self.repo, "rev-parse", "HEAD")
        self.refused(lambda r: (r / "link").unlink(), "symlink")

    def test_submodule(self):
        def edit(r):
            git(r, "update-index", "--add", "--cacheinfo", f"160000,{self.parent},sub")
            return True
        self.refused(edit, "submodule")

    def test_commit_that_is_not_the_approved_one(self):
        box = self.seal(lambda r: (r / "n.txt").write_text("n"))
        self.row["payload"] = json.dumps({**json.loads(self.row["payload"]), "head": self.parent})
        fake = FakeGitHub(self.tree, self.parent)
        with mock.patch.object(github_writer.runner, "box_of", return_value=box):
            with self.assertRaises(OSError):
                github_writer.draft_pr(self.realm, self.row, "tok", fake)
        self.assertNotIn("/graphql", fake.paths())

    def test_the_query_is_only_the_mutation(self):
        self.assertEqual(github_writer.COMMIT.count("mutation"), 1)
        self.assertNotIn("query", github_writer.COMMIT.replace("createCommitOnBranch", ""))
