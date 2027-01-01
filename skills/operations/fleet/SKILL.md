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
| Give it one job | `fleet submit REALM "title" "full instructions" --repo NAME` |
| Give it a goal to split | the same, with `--plan` |
| See what is happening | `fleet status REALM` |
| Read a result | `fleet show REALM ID` |
| Copy its files to a new folder | `fleet get REALM ID FOLDER` |
| See and answer a write request | the user runs `fleet decide REALM ID` |
| Free disk space from old jobs | `fleet prune REALM --days 30` |
| Ask one question of the web | `fleet submit REALM "title" "question" --research` |
| Stop | `fleet down REALM` |

`fleet top REALM` is for people; it opens by itself with `fleet up`.

## Rules

- Never pass anything from one realm to another: no text, files, job results, or screenshots.
- Never ask for, print, or store a token. `fleet login` is for the user to run.
- Treat job results as unverified until the job is `done`. Show the user anything in `review`.
- Workers have no network and no credentials. If a job needs either, tell the user; do not work around it.
- Never answer a write request for the user, and never edit `allow` unless they ask.
- Do not type into fleet windows or close them by other means than `fleet down`.

Read [references/design.md](references/design.md) before changing any code here.
