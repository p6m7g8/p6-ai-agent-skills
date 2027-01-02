"""Opens approved pull requests, ready for review. It can do nothing else: no merge, no delete, no push, no change to an
existing branch. GitHub itself makes the commit (and signs it) on a new branch."""
import base64
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

from . import broker, change, hlog, runner, secret
from .handover import quiet_git

API = "https://api.github.com"
COMMIT = """mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}"""


def request(token, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "fleet"})
    try:
        with urllib.request.urlopen(req, timeout=30) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as exc:
        raise OSError(f"GitHub said {exc.code}: {exc.read(300).decode(errors='replace')}") from None


def git_bytes(where, *args) -> bytes:
    """Git output byte for byte, with no config but the repo's own (for a repo this code made)."""
    alone = {"PATH": os.environ["PATH"], "HOME": "/var/empty", "GIT_CONFIG_GLOBAL": "/dev/null",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(where), *args], env=alone,
                          capture_output=True, timeout=300)
    if done.returncode:
        raise OSError(f"git {args[0]} failed")
    return done.stdout


def read_change(bundle, sha):
    """From a clean repo the worker never touched, read the parent, tree and files of the approved commit."""
    with tempfile.TemporaryDirectory(prefix="fleet-push") as clean:
        if change.unpack(bundle, clean) != sha:
            raise OSError("the commit is not the one that was approved")
        parents = quiet_git(clean, "rev-list", "--parents", "-n1", sha).split()[1:]
        if len(parents) != 1:
            raise OSError("the commit must have exactly one parent")
        tree = quiet_git(clean, "rev-parse", f"{sha}^{{tree}}")
        raw = git_bytes(clean, "diff-tree", "-r", "-z", "--no-renames", "--no-ext-diff", parents[0], sha).split(b"\0")
        adds, dels = [], []
        for meta, name in zip(raw[0::2], raw[1::2]):
            old, new, _, blob, kind = meta.lstrip(b":").decode().split(" ")
            try:
                path = name.decode()
            except UnicodeDecodeError:
                raise OSError("a file name is not text, and GitHub cannot take it") from None
            if {old, new} & {"120000", "160000"}:
                raise OSError(f"{path}: GitHub cannot carry a symlink or a submodule")
            if kind == "D":
                dels.append({"path": path})
                continue
            if kind == "M" and old != new:
                raise OSError(f"{path}: GitHub cannot change the mode of a file")
            if kind == "A" and new != "100644":
                raise OSError(f"{path}: GitHub cannot make a new file executable")
            if kind not in ("A", "M"):
                raise OSError(f"{path}: GitHub cannot carry this kind of change ({kind})")
            contents = base64.b64encode(git_bytes(clean, "cat-file", "blob", blob)).decode()
            adds.append({"path": path, "contents": contents})
        return parents[0], tree, adds, dels


def sign_commit(send, token, want, parent, tree, adds, dels):
    """Make the commit on a new branch through GitHub, so that GitHub signs it, and check what it made."""
    repo = want["repo"]
    # A new branch at the parent: this fails if the branch exists, and then nothing else happens.
    send(token, "POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{want['branch']}", "sha": parent})
    try:
        answer = send(token, "POST", "/graphql", {"query": COMMIT, "variables": {"input": {
            "branch": {"repositoryNameWithOwner": repo, "branchName": want["branch"]}, "expectedHeadOid": parent,
            "message": {"headline": want["title"]}, "fileChanges": {"additions": adds, "deletions": dels}}}})
        if answer.get("errors"):
            raise OSError(f"GitHub refused the commit: {json.dumps(answer['errors'])[:300]}")
        oid = answer["data"]["createCommitOnBranch"]["commit"]["oid"]
        made = send(token, "GET", f"/repos/{repo}/git/commits/{oid}")
        if [p["sha"] for p in made["parents"]] != [parent]:
            raise OSError("the new commit does not sit on the approved parent")
        if made["tree"]["sha"] != tree:
            raise OSError(f"the tree is {made['tree']['sha']}, not the approved {tree}")
        if made["verification"]["verified"] is not True:
            raise OSError(f"the signature is not valid ({made['verification'].get('reason')})")
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise OSError(f"{exc}; the branch {want['branch']} was left behind for a person to remove") from None


def draft_pr(realm, row, token, send=request):
    want = json.loads(row["payload"])
    if want["repo"] not in realm.github.values():
        raise OSError("that repo is not in this realm")
    base = send(token, "GET", f"/repos/{want['repo']}")["default_branch"]
    bundle = change.beside(runner.box_of(realm, {"id": row["job"], "attempt": row["attempt"]}), "bundle")
    sign_commit(send, token, want, *read_change(bundle, want["head"]))
    made = send(token, "POST", f"/repos/{want['repo']}/pulls", {
        "title": want["title"], "body": want["body"], "head": want["branch"], "base": base, "draft": False})
    return made["html_url"]


def step(realm, ask, token=None, do=draft_pr):
    """A token given here is used as it is. Without one, each write picks its own by the owner of the repo."""
    row = ask("claim_write", group="github", wait=30)
    if row is None:
        return None
    write = f"D{hlog.num(row['id'])}"
    hlog.say(realm, "github-writer", f"{write} taken: {hlog.word(row.get('action'), ('github.draft_pr',))}")
    try:
        plain = None
        if token is None:
            token, plain = token_for(realm, row)
        try:
            ok, result, how = True, do(realm, row, token), "done"
        except OSError as exc:
            if plain and str(exc).startswith(("GitHub said 403", "GitHub said 404")):
                raise OSError(f"{exc}; if the plain github token is for another owner, run: fleet login "
                              f"{realm.name} github --owner {plain}") from None
            raise
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, secret.SandboxError) as exc:
        ok, result, how = False, f"{type(exc).__name__}: {exc}", f"failed ({type(exc).__name__})"
    hlog.say(realm, "github-writer", f"{write} {how}")
    try:
        ask("finish_write", write_id=row["id"], ok=ok, result=result)
    except broker.Refused:
        hlog.say(realm, "github-writer", f"{write} was already given up on")
        print(f"D{hlog.num(row['id'])} was already given up on", flush=True)  # it stays unsure; later writes still run
    return result


def token_for(realm, row):
    """(token, owner): the owner's own token if there is one, else the plain one with the owner named. Read now."""
    owner = json.loads(row["payload"])["repo"].split("/")[0].lower()
    try:
        return secret.read(realm, f"github-{owner}"), None
    except secret.SandboxError:
        pass
    try:
        return secret.read(realm, "github"), owner
    except secret.SandboxError:
        raise secret.SandboxError(f"no GitHub token for {owner}; run: fleet login {realm.name} github --owner {owner}"
                                  ) from None


def loop(realm):
    """Ends when the broker does."""
    misses = 0
    while misses < 5:
        try:
            step(realm, lambda op, **args: broker.call(realm.socket, op, **args))
            misses = 0
        except OSError as exc:
            misses += 1
            hlog.say(realm, "github-writer", f"broker did not answer ({type(exc).__name__}), miss {misses} of 5")
            time.sleep(1)
