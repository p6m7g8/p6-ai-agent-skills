---
name: fleet
description: >-
  Run a small, sandboxed fleet of Claude Code sessions in iTerm2 on a Mac: a dispatcher splits a goal, workers do
  the jobs, and a checker on a different model tests each one. Use when asked to start, watch, stop, or give work to
  the fleet or swarm. macOS, iTerm2, and Claude Code only.
---

# Fleet

One realm is one complete, separate fleet. Realms never share state, logins, files, or windows.

## Before using it

Ask whether one Claude session would do. A fleet costs several times more and helps only when the work splits into
parts that do not depend on each other.

## Commands

Run `bin/fleet` from this folder.

| To | Run |
| :- | :- |
| Set up a realm | `fleet init REALM`, then the user runs `fleet login REALM` |
| Open the windows | `fleet up REALM --workers 2` |
| Open a group for one epic | `fleet up REALM --epic NAME --workers 2 --checkers 2` |
| Give its dispatcher a goal | `fleet submit REALM "title" "the user's words" --repo NAME --epic NAME` |
| See what is happening | `fleet status REALM` |
| Read a goal's report, or one job's result | `fleet show REALM ID` |
| Copy its files to a new folder | `fleet get REALM ID FOLDER` |
| Let a held item through | `fleet accept REALM ID`, once the user says yes; an outside item also needs their words |
| See and answer a write request | the user runs `fleet decide REALM ID` |
| Free disk space from old jobs | `fleet prune REALM --days 30` |
| Ask one question of the web | `fleet submit REALM "title" "question" --research` |
| Stop one goal and its jobs | `fleet cancel REALM ID` |
| Stop | `fleet down REALM` |

`fleet top REALM` is for people; it opens by itself with `fleet up`. `--direct` sends one job to a worker with no
dispatcher. Use it only when the user asks for that.

## Your part

You pass things between the user and the dispatcher. The dispatcher owns the goal until it ends.

1. Open the epic.
2. Submit the request in the user's own words, plus any limits they gave. Add nothing else.
3. Relay what comes back: questions, held items, write requests, and the final report.
4. Set up access only when a report asks for it. The user runs `fleet login`.
5. If the report needs an answer, submit the goal again with that report and the user's answer.

Do not:

- read the sources, or gather or pack inputs
- split the work, pick lookups, or write job specs
- do the work, or redo it
- debug jobs: if one fails, show the user `fleet show REALM ID` and stop

## Rules

- Never pass anything from one realm to another: no text, files, job results, or screenshots.
- Never ask for, print, or store a token. `fleet login` is for the user to run.
- Treat job results as unverified until the job is `done`. Show the user anything in `review`.
- Workers have no network and no credentials. If a job needs either, tell the user; do not work around it.
- Never answer a write request for the user, and never edit `allow` unless they ask.
- Do not type into fleet windows or close them by other means than `fleet down`.

Read [references/design.md](references/design.md) before changing any code here.
