"""Runs in one iTerm window: takes a job, gives it a fresh sandboxed Claude, reports, repeats."""
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import broker, handover, sandbox
from .handover import clean, quiet_git

ROLES = Path(__file__).resolve().parents[2] / "roles"
JOB_LIMIT = 30 * 60


def token_for(realm) -> str:
    """This realm's Claude login, from the Keychain. Never printed, logged, or put in an argument."""
    found = subprocess.run(["security", "find-generic-password", "-s", realm.keychain_service, "-a", realm.name, "-w"],
                           capture_output=True, text=True)
    if found.returncode:
        raise sandbox.SandboxError(f"no Claude login for {realm.name}; run: fleet login {realm.name}")
    return found.stdout.strip()


def box_of(realm, job) -> Path:
    return realm.state / "jobs" / f"{job['id']}.{job['attempt']}"


def fill(realm, job, box, ask):
    """Put the starting files in the box: a clone of the repo, or the work to be checked."""
    work = box / "work"
    if job["kind"] == "check":
        work.rmdir()
        handover.restore(handover.archive_of(box_of(realm, ask("job", job_id=job["parent"]))), "work", work)
        return
    if job["repo"]:
        quiet_git(box, "clone", "-q", "--no-hardlinks", realm.repos[job["repo"]], "work")
        quiet_git(work, "remote", "remove", "origin")
        quiet_git(work, "switch", "-qc", f"fleet/job-{job['id']}")
    else:
        quiet_git(work, "init", "-q", "-b", "main")
    with open(work / ".git/info/exclude", "a", encoding="utf-8") as skip:
        skip.write(".needs/\n")
    needs = json.loads(job["needs"])
    if needs:
        (work / ".needs").mkdir()  # fails if the repo has its own, which could be a link to somewhere else
    for need in needs:
        done = box_of(realm, ask("job", job_id=need))
        handover.restore(handover.archive_of(done), "work", work / f".needs/{need}", skip=(".git", ".needs"))


def prompt_for(job, ask) -> str:
    parts = [job["prompt"]]
    if job["kind"] == "check":
        parts = ["The job was:", job["prompt"], "The worker's report:", ask("job", job_id=job["parent"])["result"]]
    if job["needs"] != "[]":
        parts.append("Finished work this job builds on is in .needs/, one folder per job.")
    if job["feedback"]:
        parts.append("An earlier attempt did not pass. What was wrong:\n" + job["feedback"])
    return "\n\n".join(parts)


def show(line: str, out=print) -> dict:
    """Print progress a person can follow. Returns the final result event, if this is it."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return {}
    if event.get("type") == "assistant":
        for part in event.get("message", {}).get("content", []):
            if part.get("type") == "text":
                out(clean(part["text"]))
            elif part.get("type") == "tool_use":
                out(f"  > {part['name']}: {clean(json.dumps(part.get('input', {})))[:140]}")
    return event if event.get("type") == "result" else {}


def run_claude(realm, job, box, ask, token):
    """Returns (ok, result, cost, session)."""
    role = broker.KINDS[job["kind"]]
    argv = sandbox.claude_argv(job["model"], realm.job_budget_usd, (ROLES / f"{role}.md").read_text())
    with open(box.with_suffix(box.suffix + ".err"), "w", encoding="utf-8") as errors:
        proc = sandbox.popen(realm, box, argv, token, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                             text=True, start_new_session=True)
        stopped = threading.Event()

        def stop():
            stopped.set()
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        def keep_alive():
            while proc.poll() is None and not stopped.wait(20):
                try:
                    ask("beat", job_id=job["id"], lease=job["lease"])
                except broker.Refused:
                    stop()
                except OSError:
                    pass  # the broker is restarting; the lease survives that

        timer = threading.Timer(JOB_LIMIT, stop)
        timer.start()
        threading.Thread(target=keep_alive, daemon=True).start()
        try:
            proc.stdin.write(prompt_for(job, ask))
            proc.stdin.close()
            final = {}
            for line in proc.stdout:
                final = show(line) or final
            proc.wait()
        finally:
            timer.cancel()
            stop()
    cost, session = final.get("total_cost_usd", 0.0), final.get("session_id", "")
    if not final or final.get("is_error") or proc.returncode:
        why = final.get("result") or f"Claude stopped early (exit {proc.returncode})"
        return False, str(why)[:2000], cost, session
    return True, str(final.get("result", "")), cost, session


def step(realm, name, role, ask, token, wait=30, run=run_claude, save=handover.save):
    """Take and finish one job. Returns the job, or None when there was nothing to do."""
    job = ask("claim", worker=name, role=role, wait=wait)
    if not job:
        return None
    print(f"\n=== #{job['id']} {clean(job['title'])}  ({job['model']}, attempt {job['attempt']})", flush=True)
    try:
        box = sandbox.prepare(realm, job["id"], job["attempt"])
        fill(realm, job, box, ask)
        ok, result, cost, session = run(realm, job, box, ask, token)
    except (OSError, ValueError, subprocess.SubprocessError, sandbox.SandboxError, KeyError) as exc:
        ok, result, cost, session = False, f"could not run: {exc}", 0.0, ""
    try:
        if ok and job["kind"] == "work":
            save(realm, box)
    except (OSError, ValueError, sandbox.SandboxError) as exc:
        ok, result = False, f"could not keep the work: {exc}"
    try:
        state = ask("finish", job_id=job["id"], lease=job["lease"], ok=ok, result=result, cost=cost, session=session)
        print(f"=== #{job['id']} {state}  ${cost:.2f}", flush=True)
    except broker.Refused as exc:
        print(f"=== #{job['id']} dropped: {clean(str(exc))}", flush=True)
    return job


def loop(realm, name, role):
    def ask(op, **args):
        return broker.call(realm.socket, op, **args)

    token = token_for(realm)
    ask("hello", name=name, role=role, pid=os.getpid())
    print(f"{realm.name} {name}: waiting for {role} jobs")
    try:
        while True:
            try:
                step(realm, name, role, ask, token)
            except OSError:
                time.sleep(2)  # broker restarting
    except KeyboardInterrupt:
        pass
    finally:
        try:
            ask("goodbye", name=name)
        except OSError:
            pass
