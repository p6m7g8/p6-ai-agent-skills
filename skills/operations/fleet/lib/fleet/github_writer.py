"""Opens approved draft pull requests. It can do nothing else: no merge, no delete, no push to an existing branch."""
import json
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

from . import broker, change, runner, secret
from .handover import quiet_git

API = "https://api.github.com"
HELPER = '!f() { echo username=x-access-token; echo "password=$FLEET_PUSH_AUTH"; }; f'


def request(token, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "fleet"})
    try:
        with urllib.request.urlopen(req, timeout=30) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as exc:
        raise OSError(f"GitHub said {exc.code}: {exc.read(300).decode(errors='replace')}") from None


def push(token, bundle, sha, branch, url):
    """Push one commit to a branch that must not exist yet, from a clean repo the worker never touched."""
    with tempfile.TemporaryDirectory(prefix="fleet-push") as clean:
        if change.unpack(bundle, clean) != sha:
            raise OSError("the commit is not the one that was approved")
        quiet_git(clean, "-c", "credential.helper=", "-c", f"credential.helper={HELPER}", "push", "-q",
                  f"--force-with-lease=refs/heads/{branch}:", url, f"{sha}:refs/heads/{branch}", FLEET_PUSH_AUTH=token)


def draft_pr(realm, row, token, send=request, url=None):
    want = json.loads(row["payload"])
    if want["repo"] not in realm.github.values():
        raise OSError("that repo is not in this realm")
    base = send(token, "GET", f"/repos/{want['repo']}")["default_branch"]
    bundle = change.beside(runner.box_of(realm, {"id": row["job"], "attempt": row["attempt"]}), "bundle")
    push(token, bundle, want["head"], want["branch"], url or f"https://github.com/{want['repo']}.git")
    made = send(token, "POST", f"/repos/{want['repo']}/pulls", {
        "title": want["title"], "body": want["body"], "head": want["branch"], "base": base, "draft": True})
    return made["html_url"]


def step(realm, ask, token=None, do=draft_pr):
    """A token given here is used as it is. Without one, each write picks its own by the owner of the repo."""
    row = ask("claim_write", group="github", wait=30)
    if row is None:
        return None
    try:
        plain = None
        if token is None:
            token, plain = token_for(realm, row)
        try:
            ok, result = True, do(realm, row, token)
        except OSError as exc:
            if plain and str(exc).startswith(("GitHub said 403", "GitHub said 404")):
                raise OSError(f"{exc}; if the plain github token is for another owner, run: fleet login "
                              f"{realm.name} github --owner {plain}") from None
            raise
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, secret.SandboxError) as exc:
        ok, result = False, f"{type(exc).__name__}: {exc}"
    try:
        ask("finish_write", write_id=row["id"], ok=ok, result=result)
    except broker.Refused as exc:
        print(f"D{row['id']} was already given up on: {exc}", flush=True)  # it stays unsure; later writes still run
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
        except OSError:
            misses += 1
            time.sleep(1)
