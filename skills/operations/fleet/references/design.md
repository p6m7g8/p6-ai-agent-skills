# Fleet design

## Shape

```text
iTerm windows                             no window
+------------------------------+          +----------------------+
| runner -> sandbox -> Claude  |  socket  | broker -> ledger     |
| (dispatcher, worker, checker)|<-------->| queue, leases, spend |
+------------------------------+          +----------------------+
```

The levels, each talking only to its neighbours:

```text
main <-> control <-> global dispatcher <-> epic control <-> epic dispatcher <-> epic workers, checkers
         (top,        (routes a goal       (EPIC.top)        (splits it into     (do and check
          broker,      to epics)                               jobs)               the jobs)
          scaler)
```

- **Broker:** plain code that owns the queue. It is the only writer of the SQLite ledger.
- **Runner:** waits on the broker, then starts a new Claude for each job. Nothing carries over between jobs.
- **Checker:** always a different model from the worker. Work counts as done only after a check passes.

## Job states

`queued`, `running`, `checking`, then `done`, `failed`, `cancelled`, or `review`. `review` means a person must look:
the check never finished, or the job may have written something and must not simply run again. `fleet retry` of a
`work` job in `review` whose newest check ended `failed` (and that wrote nothing) queues only that check and puts the
work back to `checking`; the check gets `MAX_ATTEMPTS` more attempts, and the work is not redone.

These are the stored states. `fleet top` and `fleet status` split a stored `queued` in three, for display only:
`queued` is work that could run now but has no free worker, `underway` is a goal whose planned jobs are still open,
and `waiting` is any other job that cannot start yet (it needs an earlier job, is blocked by one that ended badly, or
the day budget is spent). The broker, the scheduler, and the ledger still see `queued`.

A job whose needed job fails stays `queued` and says what blocks it. `fleet retry` on the failed job frees both.
Cancelling a job also cancels the queued jobs that need it.
`fleet top` shows why each queued job waits, using the same rule the broker uses to hand out work. It has one row for
each window (also an idle one) and one for each helper (broker, scaler, github-writer, slack, inbox, reader), for the
helpers this realm's config calls for. A window whose worker died, or that holds a job and is dead, is red as `lost`;
one opened in the last minute that has not said hello is `starting`. A worker closed by `fleet down` has no row.
Each row has a MODEL (`model/effort` as in the window title; the ledger's model for a job that ran, else the role's
configured one; empty for `top`, helpers and lookups) and an EPIC (`central` for none). They come before NOW, TRY and
ETA, which give way first. With under 30 cells left for JOB, both move to the start of the JOB text. The reader has one
row, the helper row, which also shows its lookup; a live reader with no helper row (no lookups configured) keeps its
window row. A job in `checking` is built and its worker is free: its row says `built; checker1 is reviewing it` (or
`built; waits for a checker`) and names no worker, and the checker's row says `reviewing #N: title`. Display only.
A running job is shown on its window's row only. Jobs with no window (queued, checking, held, review, a stalled one
with no row, a failed one) have a row of their own, with the reason they wait. A failed job leaves the screen 10
seconds after it failed, decided when the screen is drawn, and the groups it leaves empty go with it; `review` and
`held` stay. `fleet status` (and the Slack `status`) prints the old flat view: REQUESTS, the table of windows and
helpers, JOBS with every failed job, then the finished jobs. It is the only one main reads, so it does not change.
Live content fills the window and the help bar is on its last line. Long window and job titles wrap, never cut; a
nested `|_` row is one line, cut to fit the JOB column. When the window is too short for it all, a line says how many
lines are out of sight above and/or below (blank padding is not counted). The header and the column head stay on the
screen. Every window and helper row can be selected with up/down, and a row's selection covers its nested rows. Group
lines cannot be selected. Enter goes to the window of a row that has one and does nothing on a helper without one. A
selected row taller than the room shows its start.

The live view is one tree in place of the separate REQUESTS, window table and JOBS. From the outside in:

1. **level**: where the work runs. `central` (no epic) first, then each epic by name. The level's line has the count
   of rows under it.
2. **job**: the goal the work belongs to. Climbing `parent` from a job reaches its root, a `plan` or a job with no
   parent; a check is under the goal of the job it checks. A goal's line is what REQUESTS used to say: its queue number
   (oldest first; blank for an item that is not a request, such as one from outside that is still `held`), `#id`, its
   age, its state (`planning now`, `waits for its N jobs, K ended`, `queued` or why it waits, `needs you: review`) and
   its title. Windows and helpers that hold no job are the last group of their level, `no job`.
3. **queue**: the state shown, with a count: running, checking, queued, waiting, held, review, stalled, failed; for
   rows with no job, idle, lost, starting, up (shown as `running`), dead, `not started`.
4. **type**: the job's kind (plan, work, check, research, lookup), or for a window or helper with no job its role
   (`worker`, `checker`, `dispatcher`, `top`, `helper`).

The leaves are the rows, with the same cells as before. A queue with a single type is joined with it on one line
(`running > work (1)`); a queue with several has one line for each type. A goal that is itself a row (a plan running
on a dispatcher, a goal in review or stalled, a direct job) keeps that row and can be selected. Its title is printed
once: on the goal's line if the goal has other rows under it (its own row then says `(the goal above)`), else on its
own row, and the goal's line leaves it out. Each goal, live job, window and helper has exactly one row, except that
a dispatcher running several plans has one for each. A goal can have a line in more than one level, once for each
level that has rows of it.

Branches are ASCII (`+-`, `|`, `` `- ``) in plain mode and box-drawing characters when fancy. A row's branch is drawn at
the start of its JOB text, so that every column stays under its heading at every depth. On a narrow window the indent
shrinks, a step at a time to nothing, before the JOB text gives up room; the columns give way as before. Group
lines are not affected by the columns.

Sort `s` orders the groups below a level, and the rows in them, using the best member of each group. `need`: a group
with a lost, dead, stalled, held or review row comes first, then by state, then oldest. `cost`: the biggest spender
first. `new`: the newest first. Ties end on the row's name, so nothing moves between refreshes unless something
changed. The levels keep their order and `no job` stays last.

`snapshot` loads only the live jobs and the last 200 ids, so a goal may not be loaded. It reads the missing parents
with a read-only query, one batch for each level up and at most 30 rounds, and keeps them in `ancestors` for the
goal's line; `roots` maps each job to its root. A missing parent makes the highest known ancestor the root. In a
parent cycle the lowest id in it is the root, so every job in it agrees. An ended goal with live jobs under it has its
line with its title, and no row.

A running job shows an ETA: the median of the run times
of the last 20 done jobs of the same kind and model, at least 3 of them, else nothing. A run is timed from its last
`started by` event to the next event of that job, so the wait for a claim and for a checker is not in it, and failed or
lost runs (which are followed by a later start) are not. It shows as `~4m` left, and `late` when the run has passed the
usual time, never zero or a negative. The median is read at most once a minute.

A helper writes its pid into its own `NAME.lock` after it holds the lock, and `stopped` on a clean end (the broker does
the same in `serve`). A copy that loses the lock does not touch the file. Top reads the file and asks whether the pid
lives; it never takes the lock, as a helper that starts at that moment would see it held and exit. Empty file: a helper
from before this change, shown as `unknown` until it is restarted. No file: `not started` (a login may be missing).
A pid and no `stopped`, and the process gone: `dead`, in red. Not covered: a helper ended by SIGTERM (or any kill) is
shown `dead`, as it cannot write `stopped`; a pid reused by another program shows as running; the window's
"opened a moment ago" grace uses the time windows.json last changed.

A NOW column sits left of JOB, right after the EPIC column: the tool a running Claude is using (name and a short hint
of its input), else its latest words, cut to one line. JOB is the last column and runs to the right edge of the window,
so its text and its wrapped lines use every cell after NOW; a row with no NOW text keeps the cells blank. NOW is as
wide as its longest text (the header word is cut to fit), but at most 12 cells or 2/5 of the cells right of EPIC,
whichever is more, and it leaves JOB its least; it is dropped before JOB when the window is narrow. Subagents and
background tasks that the Claude started and that still run appear right under its row as `|_` rows (the same ASCII
in both modes) and go when they end, and all go when the run ends. `activity.py` makes this: the runner feeds it each
line of Claude's stream-json output, and it writes `jobs/ID.ATTEMPT.now` (mode 0600, replaced atomically, at most once
a second, with a timer so the last state is not lost, removed when the run ends; `prune` would also remove it). It
never raises into the runner. The text comes from a model or from outside, so it is cleaned (controls, escapes,
newlines, bidirectional marks), cut to a bound when written, and cleaned again when top reads it; a file of the wrong
shape, too large, half written, or of another attempt shows nothing. It is shown by `fleet top` only: never in
`fleet status`, the Slack `status`, an alert, an event, the ledger, a log, or any model's context.

A run that never reports its cost counts as its full job budget, so lost runs cannot slip past the day budget.

A runner that is silent for 120 seconds loses its job. Its late answer is refused.

A stall is looked into by the dispatcher of the job's group, never by main. The group is the job's epic (a lookup has
none, so its goal's epic); with no epic it is the global dispatcher. When `reap` takes back jobs it retries each as
before, at once, and also queues one job of kind `stall` (role `dispatcher`) for each group that had a stall in that
call, covering all of that group's jobs.

- The evidence is gathered by plain code at the moment of the stall, because the retry changes the row: the job's
  id, kind, title, attempt, worker, last heartbeat and silence, its kept reasons, its last 6 events, how many jobs
  stalled in the same sweep (many points to a sleeping Mac or a stopped broker), whether a process with the worker's
  pid exists, and the end of that attempt's `.err` file (opened with `O_NOFOLLOW | O_NONBLOCK`, a regular file only; a
  failure gives "none" and never raises into `reap`). Everything goes through `clean`, and the prompt says it is data.
- The look runs `roles/stall.md` (`run_claude` picks it by kind) and answers `{"cause": "..."}`. It is kept cleaned
  and cut to 600 characters as the look's `result`; the `stalls` table (look, job, attempt) ties it to each stalled
  job, and `fleet show` prints it for that job. A reply the broker cannot read ends the look quietly as `failed`.
- A look has no parent, so it is no part of a goal. It takes a dispatcher slot, obeys the day budget, and counts as a
  ready dispatcher job for the scaler, but not for the budget alert. It gets one attempt: a look that stalls, fails, or
  hits its budget ends and never causes another. It cannot be submitted or retried. Main gets no alert for a look.

## Goals

A goal belongs to a dispatcher from start to end. It stays one job in the ledger, and each round is a fresh Claude:

1. The dispatcher reads the goal and plans jobs. The goal is then `queued` again and says which jobs it waits for.
2. When none of them can go on without a person's retry, the goal goes back to its dispatcher with what each job said.
   A failed, cancelled, or `review` job counts as ended. Queued jobs stuck behind one are cancelled at that moment, so a
   later retry cannot start the old plan beside the new one.
3. The dispatcher plans more, or finishes with a report. The goal is then `done`, and `fleet show` prints the report.

A dispatcher plans each job as one small pull request (about 400 lines with tests) that stands alone, and splits a
larger change into parts that each work alone. The worker and checker prompts say the same.

Main never asks the user a question of its own and never does prompt work. It submits the request as it was given. The
dispatcher decides what it can, says which reading it chose, and asks the person only for access, approval, or a
decision that is theirs. Main passes that on as the report gave it, which is the fleet speaking, not a question of
main's. `fleet top` only reads the ledger and windows.json: it runs no model and asks nothing.

A planned `work` job may carry `"continues": "#ID"` (ledger column `continues`). `_plan` accepts it only for a `failed`
`work` job this goal planned earlier that no other job continues yet; `cancelled` and `review` jobs are refused. The new
job starts like a retry, but from the chain: its own earlier attempts first, then the attempts of the job it continues,
newest first, then the one that job continued (ids only fall, so the chain ends). Every rule for one archive holds for
each. The prompt names the job and attempt the folder came from and lists the kept reasons of the whole chain, oldest
first (`broker.history`). It gets only the `needs` it lists, its own attempts and check. `prune` keeps the files of an
open goal's jobs and of every job an open job continues. The returning dispatcher is told which failed jobs can be
continued.

A planned `work` job may carry `"brings": "#ID"` (ledger column `brings`): the files of a `done`, checked `work` job of
any goal of the realm, also an earlier round of this goal. `_plan` accepts it only if that job was planned by a goal,
has the same non-empty repo as this goal, and its archive still exists. Research and lookup jobs cannot bring, and any
other value is refused with a reason. A step's effective `brings` is its own, or else the one it takes over through
`continues`, down the whole chain, and one rule set covers both. The step may not also list that job in `needs`, and
`needs` may not name a job twice (`runner.fill` would fail on the folder). Two steps of a plan may not have the same
effective `brings`. No other job may bring it that is open, or done with a pull request asked for, waiting, or
written; failed and cancelled ones do not count. It may go with other `needs`, and with `continues`: a job that
continues a failed one and names no `brings` keeps the one the failed job had, so a retry loses no brought work
(`prune` keeps it too). The new job still
starts from the published default branch. Its runner restores the brought archive into `.needs/ID` with its `.git`
(only its own `.needs` is left out) at each start and retry, and fails the job with a reason if the archive is gone.
Only the worker runs git on it, inside its own sandbox; the prompt tells it to find the starting commit in the reflog of
the branch, carry over only that job's own changes, and finish without a write if all of it is already there.
A `plan` job's prompt lists what it can bring (`bringable`, read only): done, checked work of other goals with the same
repo, no pull request under way or opened (no `writes` row except `denied` or `expired`), and not brought by an open or
done job, newest first, at most 40. Each line has the job id, its goal's id, and the goal's title, cleaned to one
line and cut short. It never shows the job's own title, prompt or result: a model wrote those, and this prompt can
come in a goal's first round, when web questions may have gone out unheld. The prompt also says whether the repo has a
GitHub destination.

How a job continues after a failure (each kind of failure, for every kind of job):

| Job | Budget stop, time limit, or dead runner | Reply refused by the broker |
| :- | :- | :- |
| `work` | Its files are packed (salvaged if the runner died) and restored; reasons are listed | Same |
| `check` | Starts again, with the notes of the newest earlier attempt that has some | Also shows that reply and why |
| `plan` | Same, counting only attempts of this round (above `base`) | Same |
| `research`, `lookup` | Starts again: it has no files and writes no notes | Starts again |
| `stall` | Ends as `failed`, quietly: one attempt, no alert, no new look | Same |

A checker and a dispatcher add to `../requests/notes.md` as they go. The next attempt's runner packs only `requests` of
the newest earlier attempt that has a marker, the same lazy way, reads `requests/notes.md` from that archive only
(`handover.read`, 20,000 bytes; a link, a large file, or a broken archive means none), and passes it through `clean`.
An attempt with empty notes does not hide an older one's. The reply comes from the ledger row: it is shown only when
the newest kept reason is not the runner's, equals the row's `feedback`, and is of the attempt just before this one
(above `base` for a plan, whose row is cleared when a round ends), so a run that failed without a reply or went
silent later never shows an old text. Both go in the prompt as data from an unfinished run; a checker is also told they
are leads to confirm and never make a pass easier. Nothing but the reply itself is ever read as a verdict.

One goal gets at most 3 plans of at most 12 jobs. After the third, only a report is accepted. Each round has its own
3 attempts, and a dispatcher that uses them up leaves the goal `failed`. The day budget covers every round.

Cancelling a goal also cancels all its open jobs and their checks. A cancelled goal never comes back.

A dispatcher never sees a lookup answer that a person did not accept. After its first round it has read results, which
may be private or written by strangers, so its web questions are then `held` even when `research` is `free`.

Goals nest: top goal, epic goal, work, check. The global dispatcher answers a top goal (epic `""`) with
`{"epics": [{"epic", "title", "prompt"}]}` or `{"report"}`; the broker refuses `jobs` from it and `epics` from an epic's
dispatcher. Each entry becomes a `plan` job with `parent` = the top goal. Names pass `check_epic`, none repeats in one
reply, and epics of one reply have no `needs` between them: work that depends on other work belongs in one epic. When
all its epic goals have ended, the top goal returns to the global dispatcher with their reports, in the same rounds and
limits as above. An epic's report goes up to it, not to the user, and keeps any access or decision the person must give
word for word. `roles/router.md` is the global role file and `roles/dispatcher.md` the epic one; the ledger and config
role name is `dispatcher` for both. `cancel` of a top goal stops everything below it at any depth. Alerts `done`,
`failed` and `review` go to main only for goals with no parent.

Worker and checker windows print Claude's full stream-json output as it comes, with only control and hidden characters
removed, so they can show file contents and tool results.

The dispatcher's window shows job control, not the model's transcript (`lib/fleet/board.py`). It prints a header for
each goal (round, and the jobs that came back), then only a quiet `thinking` line with the time and step count, never
the reply or tool inputs. One window runs up to 4 planning rounds at once (`launcher.PLAN_SLOTS`), each with its own
claim, lease, heartbeat, box, and Claude, all under the window's one name, so `retire` refuses while any has a job. It
has one `hello`, one `goodbye` (after every slot ended), one title, and one watch. Every line of a round is marked with
its goal number (`#12`) and each block is printed whole. If the broker retires the window, all slots end. If a slot
fails unexpectedly, all stop claiming, running plans finish, and the window ends with that error. Ctrl-C stops every
Claude. Other roles run one job at a time. When the round ends it reads what the broker accepted from the ledger: the
new jobs with their
real ids, states, and needs, or the report, or why the plan was refused. While its goals' jobs run, a thread reads the
ledger read only and prints one line for each state change, with the exact `fleet accept`, `cancel`, `show`, or
`decide` command, for a person watching the window (main does not relay it). The watch follows the open goals of its
group,
so two dispatcher windows of one group print the same state changes; the header and the `thinking` line are the goal
each claimed. Held content is never printed. A display error is dropped, never raised.

## Epics

An epic is one larger goal with its own control window, dispatcher, workers, and checkers. They take only that epic's
jobs, and nobody else does. All of a realm's epics share its broker, day budget, and approvals. The global dispatcher
names the epics; the scaler opens their windows. A person may also open or enlarge one by hand:

```sh
fleet up p6 --epic search --workers 2
fleet submit p6 "Search" "Build ..."
```

`fleet up REALM` opens only `top` (global control: plain code, not a model) and `dispatcher1`, plus the helpers. It
refuses `--workers` and `--checkers` without `--epic`, and the broker refuses `hello` and `claim` from a worker or
checker with no epic. The lookup reader is a helper and stays global. `--epic` opens the global control and dispatcher
too if they are missing. `max_workers` is a realm-wide ceiling for each role over all epics; the global dispatcher
does not count toward it, and at most 2 global dispatcher windows open.

`fleet submit` gives the goal to the global dispatcher, which routes it. `--epic` with a goal is refused. `--direct`
(a person's tool) skips the dispatcher for one plain job and needs `--epic`. `--research` without `--epic` goes to
the epic `research`. A goal has one planning round at a time,
and any dispatcher of its group may take the next.

Each window is titled `REALM (role) N [model/effort]`, for example `p6 (worker) 1 [sonnet-5-5/high]`. A window in an
epic group adds the epic name at the end. The control windows are `p6 (control)` and `p6 (control) search`, with no
number. The model is the one in `models` for that role, without `claude-`. The effort is the realm's `efforts` entry
for the role, or `default` when there is none. The AppleScript sets the session name, but the iTerm profile shows the
job name, so each window's own process also writes the title to its terminal (`launcher.announce`, only on a terminal)
at start and before every job round, and `top` does so before curses starts. Only the title changes: the window names
(`search.worker1`) stay the keys for focus, close, `down --epic`, and the ledger.

`efforts` in the realm config is optional. It maps any of `dispatcher`, `worker`, and `checker` to `low`, `medium`,
`high`, `xhigh`, or `max`, and a job run by that role passes it to Claude as `--effort`. A role without an entry passes
no flag, so Claude uses its own default.

### Window colors

Each group (the main group or an epic) has a slot, and the slot gives the group its color family. Slot 0 is the main
group, and its family starts from the realm's `color`. Each epic takes the lowest free slot from 1, kept in
`slots.json` in the realm's state folder and changed only under `Windows.hold()`. A group keeps its slot while any of
its windows is open, so a window the scaler adds gets the group's color. Each later slot turns the hue by the golden
angle (137.5 degrees) and has at least 70% color and brightness 0.3, so a black or gray base still gives every epic a
hue. Each role is a shade of the family: `colors.SHADES` (top, dispatcher, worker, checker) is the one table to
extend. A role not in it gets a stable shade from a hash of its name. The worker shade is the base color, and the
others are 0.45, 0.7, and 1.4 times its brightness.

Every background is kept dark enough for white text, a contrast of at least 7:1 (`colors.LUMINANCE`). A configured
`color` that is brighter than this (for example white) is darkened, and one darker than brightness 0.15 (black) is
lifted, so its roles can differ. `fleet top` keeps its own palette. The colors were not seen in a real iTerm window.
Placing each group on its own desktop is not part of this.

## Scaling

`fleet up REALM` starts only the global control and dispatcher. With `--epic NAME` it also opens that epic's control,
dispatcher, and `--workers` workers and `--checkers` checkers (1 each by default); without `--epic` it refuses both
flags. The scaler, which `up` starts, checks every 10 seconds and opens more dispatchers, workers, and checkers inside
epics when ready jobs wait. Plain code decides; no model is involved.

- It works per group (epic, or none) and role. It opens an epic's control window, dispatcher, workers, and checkers by
  itself when the epic has ready jobs. It never reopens a group closed by `fleet down --epic`.
- A dispatcher plans up to 4 goals at once. Plans usually take 30 to 90 seconds, so 4 slots clear a burst, and 120
  seconds (`SLOT_WAIT`) is longer than one plan, so the slots are really full. Contention in a group means: every live
  dispatcher has all 4 slots in use, none is in its grace period, and a ready goal has waited over 120 seconds. Only
  then it opens ONE more dispatcher for the group in that round. A goal that waits for its own jobs is not ready, is no
  load, and never counts as waiting. The wait is measured from when the scaler first saw the goal ready, kept in memory,
  forgotten when the goal is not ready, and started again by a restart (the safe side). A group whose dispatchers are
  all dead, with a ready goal, gets its window back at once under its own name. Two dispatchers in one group are safe:
  the broker gives each goal to one of them at a time through its lease, and each window is titled by its own number
  (`board.py` is read-only and keeps no shared state).
- `max_workers` for each role (epic dispatchers included, the global one not, over all groups) and the day budget are
  the ceiling. It opens a
  window only if spent today plus
  `job_budget_usd` for each running job, each idle window with work, and each new window fits.
  For dispatchers it counts each running plan, not each window, and the ready goals that free slots of live
  dispatchers are about to take (at most the free slots).
- A window with no live worker is replaced under its own name. A new window has 60 seconds to say hello.
- If opening fails, it waits longer before it opens again, and notes it once. `windows.hold` keeps `up`, `down`, and
  it apart.

### Closing

- A helper window (`fleet follow REALM NAME`, named as the helper, titled `REALM (helper)`) is never an extra and not
  a worker role, so the scaler neither counts nor closes it. `up` opens the missing ones; `fleet down` closes them
  like any window, and `down --epic` leaves them.
- It closes only a window it opened as an extra. The names are kept in `extras.json`, beside `windows.json`, so a
  restart of the scaler keeps them. A window with no mark is never closed. `up` asking for an extra's name, `down`,
  and any close remove the mark. A dead window the scaler replaces under its name stays what it was.
- An extra of an epic with no open job (nothing held, queued, running, checking or in review) closes at once after its
  grace period, because it uses up the realm-wide limit. In an open epic an extra closes after 10 minutes
  (`IDLE_AFTER`) in which the scaler saw it without a job. An idle extra also closes early when another epic waits for
  a window of that role and `max_workers` is met, so more epics than `max_workers` finish one after another. A job
  resets the time, and so does recent work in the ledger, for a job too short for two rounds to see. After a restart
  the time starts again.
- Everything the scaler opens is an extra, including an epic's control window `EPIC.top` (`fleet top REALM --epic
  EPIC`). It closes when no role window of its epic is left.
- `fleet down --epic NAME` is remembered in `closed.json`. The scaler does not reopen that epic until `fleet up REALM
  --epic NAME`. `fleet top`, `fleet status` and the epic's waiting jobs say it is closed and how to open it. A plain
  `down` then `up` loses nothing: epics with ready jobs open again by themselves.
- Ready work of a closed epic counts for nothing: it reserves no window and starves no role, so it never makes the
  windows of an open epic close early, and the scaler opens and closes nothing for it.
- An extra with no live worker closes after the same 10 idle minutes (`IDLE_AFTER`), as it takes up a place under
  `max_workers`. An extra dispatcher that keeps getting goals is not idle, so it stays until it has had none for the
  idle time. It never closes while a plan runs in it, as `retire` refuses. The early close for a starved role only
  applies when opening is not waiting after a failure, so the freed place can be used at once.
- It never closes below what the user started: the windows with no mark, for each group and role, and a dead one of
  them does not count as live. It does not close in a group and role that has ready jobs, in a window's grace period,
  or in a round that opened a window for that group and role. It closes at most one for each group and role in a round,
  the highest number first. So it does not open and close in a loop.
- It first asks the broker to `retire` the worker. The broker refuses if that worker has a running job. Otherwise it
  gives that name no more jobs, even to a claim that is already waiting, until the next `hello` for the name. The
  window closes only after that. A retired worker ends cleanly. If the broker refuses, or is an older one that does not
  know `retire`, or does not answer, the window stays open and the scaler asks again after another idle time. It
  notes each close once: `scaler closed worker2: idle for 10 minutes`.
- If osascript times out, the window stays listed. Closing waits as opening does after a failure, doubling from 60 to
  900 seconds, and notes it once. Opening is not delayed by it, and a failed open does not delay closing.
  An osascript error is taken as the window being gone already.

## Walls

Claude runs with permission prompts off, so the sandbox is the boundary. It wraps the whole Claude process using
`@anthropic-ai/sandbox-runtime`, pinned, plus the denials added by `srt/sandbox.mjs`.

| Blocked | Why |
| :- | :- |
| Reading outside the job's own folder, including shared temp folders | Keeps realms and jobs apart |
| Every host except Claude's own and those in the realm config | Limits where data can go |
| Apple Events and app launches | They would run code outside the sandbox |
| Other processes' arguments and environment | The stock profile allows this, and it exposes secrets |
| The Keychain | Holds every realm's tokens |
| Terminal devices | Reading one takes what the person types there |
| Shared memory, notifications, and the system log | Two realms could pass notes through them |
| Other Claude sessions' sockets, and the tools that use them | They reach across realms |
| Git hooks, config, and `commondir` | Git outside the sandbox would run them |

When a job ends, everything left in its sandbox is killed. A finished job's work is packed once, from inside its
sandbox. The checker, later jobs, and `fleet get` read only that archive, and nothing outside a sandbox follows a
worker's links. It is written under a temporary name (`ID.N.part`) and renamed once whole, so a retry never reads
half of one. A `work` attempt whose run ended in failure (the job budget, the 45 minute limit, a kill, or any other
error) is packed too, best effort, so its progress is kept; a failed pack never changes the reason. An attempt that
failed with `could not run` is not packed, because its box may be half filled.

A retry of a `work` job starts from the newest earlier attempt that left an archive, restored with `.git` and never
touched by git outside a sandbox (a resumed start writes nothing through its paths). An attempt with no archive, or a
broken one, is passed over; with none usable the start is fresh. A GitHub repo's `base` file is copied from that box.
If the runner or the Mac died mid run, no archive exists, so it is made lazily when the next attempt starts. Once
Claude is started, a marker `ID.N.run` with its process id is written beside the box; its presence means the box was
completely filled. A box with no marker is never salvaged. For one with a marker and no archive, the retry signals
the recorded process group (SIGTERM, then SIGKILL) only if that pid's command line still holds exactly `ID.N.json`,
then packs the box with `handover.save`, inside its own sandbox. A failed pack passes that attempt over. The prompt
then says the run was cut off, so the worker checks `git status` and `git fsck` first. A result that cannot reach a
restarting broker is sent again for about the lease timeout, and a second send that is refused counts as dropped.
A job that `brings` another's work gets that archive in `.needs/ID` with its `.git`, restored the same way and never
touched by git outside a sandbox; `needs` still get no `.git`.
The prompt then says the folder holds earlier work, which may be unfinished, so a small fix stays small. Each retry
keeps the reasons of earlier attempts in the ledger's `reasons` column (each up to 4000 characters, no repeats, at most
6; over that, the oldest runner reason goes first, and the oldest checker reason only when no runner one is left).
The prompt lists them oldest first, and `fleet show` and `outcomes` add them to a failed job's report.

A checker goes through the whole job and replies `{"verdict": "fail", "reasons": [...]}`, most serious first (the old
`reason` string still works; a fail with neither is `no reason given`). `broker.said` makes one numbered text, and a
list too long for 4000 characters is shortened item by item, the longest first, so each defect stays named (only a
list too long for 4 characters each loses its last items). When checker reasons exist for the job or the jobs it
continues, the check prompt lists them (never a runner's) as data, and says to confirm them, study what changed, then
judge everything afresh. The version the newest one was about (read with `every`, so a repeated text still names its
newest job) goes to `box/before` without `.git` and `.needs`: from its sealed bundle if it has one (`check_out`), else
through `handover.restore`. If that fails there is no `before`, and the prompt does not mention it.

`tests/test_escape.py` tries to get through each one. If a new runtime version changes its profile, the fleet refuses
to start until the added denials are checked again.

These tests need a Mac, and CI runs on Linux, so CI skips them. Run them on a Mac before merging any change to
`runner.py`, `sandbox.py`, `github_writer.py`, or `srt/`:

```sh
python3 -B -m unittest discover -s . -t .
```

## Writes

A worker cannot write to any service. It leaves a request in a file, and then:

1. Its final files become one new commit on top of what GitHub already has. Earlier versions of its files, and local
   commits nobody published, are left behind. That commit, and the request, must pass the check. The fleet never
   pushes it: the writer reads its parent, tree and files from the sealed bundle in a clean repo, creates the branch at
   the parent with `POST git/refs` (which fails if the branch exists; it is never forced, moved or reused), and has
   GitHub make the commit with the GraphQL mutation `createCommitOnBranch` (one fixed document, all values as
   variables, `expectedHeadOid` the parent, the approved title as headline). GitHub signs that commit with the same
   token; there is no signing key and no setting. A GraphQL `errors` reply is a failure even with HTTP 200. The writer
   then reads the commit back and opens the pull request (ready for review) only if its parent and tree are the approved
   ones and GitHub calls the signature valid. Otherwise it fails and says the branch was left behind for a person to
   remove; the writer has no delete.
2. The gate accepts only the writes listed in `lib/fleet/gate.py`. Nothing there can send mail, merge, or delete.
3. A person sees the exact payload, with every changed file listed, and says yes, unless the realm's
   `allow` list covers it.
4. One writer for each service runs it once. Only that writer reads that service's token.

A request can only be sent if the job's repo has an entry in the realm config's `github` map. When it has none, or the
job has no repo, the fleet says so up front: the prompt of a `plan` or `work` job gets one fixed paragraph. The
dispatcher is told not to plan pull requests and to report that the config needs an entry. The worker is told not to
write `../requests/writes.json`, to commit as usual, and to say in its report why no pull request was requested.
`research` and `check` jobs, and jobs whose repo has an entry, get nothing new.

A `github` value `owner/*` maps a group folder to one owner: `config.parse` gives each git checkout directly inside it
the repo `GROUP/NAME` and the destination `owner/NAME` ([repo groups](repo-groups.md)). Every other reader sees only
the expanded entries.

The yes can come three ways, and the ledger records which (`decider`): Slack buttons (`slack`), the user's own terminal
with `fleet decide` (`terminal`), or the user's reply in main (`main`). In main, `fleet request REALM ID` prints the
request read-only: the whole payload, its full sha, and a line saying it is text from a worker. Main shows it to the
user, who replies `yes D3` or `no D3`. Main then runs `fleet answer REALM ID yes|no --sha SHA`, which calls the same
`decide` op with `by="main"`. The gate's checks do not change: state, expiry, and the exact sha. No option lets a caller
pick the source, and `fleet decide` stays denied to main. What makes main's `answer` the user's own is the guard below.

If the job's repo has no entry in the realm config's `github` map, or the job has no repo, no pull request can be sent.
The request is then skipped, not failed. The runner does not seal a commit, and the broker, which decides for itself
from its own config, drops the request: the job's stored `writes` is empty and no write is made. The work is kept,
checked and finished as usual. Fixed words (`NO_PR` in `gate.py`) say so in the job's log and at the end of its result,
which the checker, the dispatcher and `fleet show` read. The checker's prompt gets one line from the fleet saying that a
missing pull request is not a defect. Unknown actions, more than one request, a malformed `writes.json`, and unchecked
jobs asking for writes are refused as before. Only the fields of a known request are not judged, since it is skipped.

A yes lasts 30 minutes and fits one payload. If a writer dies halfway, the write becomes `unsure` and never reruns.

A fine-grained GitHub token covers one owner, so a realm whose `github` repos have several owners logs in once for each:
`fleet login REALM github --owner OWNER` (Keychain service `fleet-REALM-github-OWNER`, owner in lower case). For each
write the github-writer reads the token of the owner in the payload's `repo`, else the plain `github` token, when the
write is done, so a new login needs no restart. A token is never tried against a second owner. With no token the write
fails with the login command to run, and the writer goes on. `up` starts the writer if any GitHub token exists.

## Lookups

A goal can need facts from a service such as a calendar. The dispatcher adds a `lookup` job with a source and search
words. A script, not a model, runs that one search with the realm's own login and returns text. The jobs that need it
get it as untrusted text in `.needs/ID/answer.md`, and no model ever holds the login. A lookup can only read.

Strangers can write what a lookup finds, in an invite for example. So every answer is `held` until a person reads it
with `fleet show` and runs `fleet accept`. Until then no model sees it. `fleet cancel` drops it and the jobs that need it.

`lookups` in the realm config lists the sources allowed. The default is none.

| Source | What it finds |
| :- | :- |
| `gmail` | The 10 newest matches, as plain text |
| `gcal`, `gdrive` | Events; file names and links, not contents |
| `jira`, `confluence` | Issues; pages |
| `hubspot` | Companies and deals, never contacts |
| `rocketlane` | Projects |
| `intercom` | Published help articles, never conversations, contacts, or companies |
| `slack` | Matching messages and thread replies in the listed channels, 7 days back, the newest 100 |

`slack_channels` in the realm config lists the channel ids to read, and the search words never pick one. Slack lists
only top level messages by date, so new replies in a thread whose first message is over 7 days old are not found.

Airbase is left out because its API reference is not public.

Before each mail search, every draft is saved as a raw `.eml` file in a new folder under `~/.gmail-snapshots/`, and each
matching message is saved there before it is read. If one save fails, the lookup fails. The fleet never deletes these
folders, and `lib/fleet/mail.py` can only list and get: it has no way to send, draft, label, or delete.

## Web research

Workers cannot reach the web, because one that reads private files could leak them even in a search. A `research` job
can search, but it starts in an empty folder with only its question: no repo and no earlier work. The jobs that need it
get its answer as untrusted text in `.needs/ID/answer.md`. Search is its only tool, so a hostile page finds no shell to
use, and it can reach no host but Claude's own.

`research` in the realm config is `off` (the default), `ask`, or `free`. The dispatcher has read the repo, so a question
it writes could carry something out. With `ask`, and after a goal's first round also with `free`, each such question is
`held` until a person reads it with `fleet show` and runs `fleet accept`. Questions a person submits with `--research`
go straight in. A job has a `tainted` flag, set when it is made. An epic goal made by a top goal in a later round, or
descended from an accepted outside item, has read the same kind of text through its prompt, so it is tainted at round
0, and its web questions are held too.

## Items from outside

`inputs` in the realm config names the services to read. Each new item becomes a `held` job and no model sees it until a
person runs `fleet accept REALM ID "what to do"`, or `fleet cancel`. Its text stays inside an untrusted block. At most 20
items wait at once; the rest come in later. An accepted item becomes a top goal (`plan`) with the person's words first,
outside the untrusted block, and a title made from those words, never from the item. It is tainted.

Two realms may not share a folder, a GitHub project, an Atlassian site, a Slack channel, or a Google login, and no
folder may sit inside another realm's. The fleet refuses to start if they do.

## Alerts

Main hears from the fleet only when something needs it. The broker writes each alert to the `alerts` table in the same
atomic change as the event behind it, so none is lost if nobody listens or the broker restarts. `fleet wait REALM` asks
the `alerts` op, which blocks up to 60 seconds and is then asked again. It prints each waiting alert as one line,
flushes,
only then marks them delivered, and exits. Main runs it in the background, so its exit wakes main.

| Alert | When |
| :- | :- |
| `done`, `failed`, `review` | A job nobody planned (a goal, `--direct`, `--research`) reaches that state. |
| `jobbudget` | Any job, planned or not, stops at the job budget. |
| `held` | A lookup answer, a web question, or an outside item is held for a person. |
| `write` | A write asks for a yes, and later is `written`, `unsure`, or `expired`. |
| `budget` | The day budget is spent while queued work could run but for it; once a day. The `serve` loop notices this |

For the `done`, `failed`, `review` row: A retry that ends again alerts again. A cancel does not.
For the `jobbudget` row: Only ids, the attempt, whether it is queued again or has ended, and the `fleet show` command
go in. Main tells the user; only the user raises a budget.
For the `held` row: Main tells the user to read it with `fleet show`, then runs `accept` or `cancel` as the user says;
an outside item's `accept` carries the user's words.
For the `write` row: The user's own yes or no does not. The user answers with `fleet decide`.

- An alert holds only ids, states, the source name from the known list, a goal's title typed by a person (cleaned, one
  line, 40 characters), and the next command. Never a result, a failure text, a held text, a write payload, or an
  outside item's title: all of those can come from strangers or workers, and an alert lands in a model's context.
- A new write's alert gives main only the steps: show it with `fleet request REALM ID`, and the user may answer in Slack
  or by replying `yes D3`. Main does read the payload, through `fleet request` and nowhere else. That is acceptable
  because the user must see all of it anyway, it is shown marked as text from a worker, it reaches main only when it
  is asked for, and no text in it can make main answer: `fleet answer` passes the guard only if the user's own
  last message said the answer.
- The `alerts` and `delivered` ops are apart from Slack's `untold` and `told`: neither channel uses up the other's news.
- If a waiter is killed between printing and marking, the alert comes again. It is never lost, and may come twice.
- One waiter for each realm, held with `waiter.hold`. That file is not named `*.lock`, so `fleet down` does not wait for
  a waiter; the waiter ends when the broker stops.
- Upgrading a ledger creates the table empty and counts today's spent budget as already announced, so no old event is
  announced as news.
- A planned job's own failure or progress is its dispatcher's to handle and is not alerted, except a stop at the job
  budget, which the user should hear of.
- A write denied because its stored payload changed after approval is not alerted; only `written`, `unsure`, `expired`.

## Guard

`hooks/guard.py` is a PreToolUse hook, declared in the `hooks` of `SKILL.md`, so it is active once the skill is used.
It covers the Bash, Monitor, and AskUserQuestion tools. `hooks/shell.py`, beside it, reads the command: quotes,
heredocs (the substitutions in a body, not the body as a script), `$(...)`, backticks, `bash -c`, `eval`, wrappers such
as `env` and `nohup`, and chains. The guard then decides for each fleet command it finds. It prints `deny` or
nothing, never `ask` or `allow`: an `ask` is a question put to the user through main, and it is not documented
whether it still prompts in `bypassPermissions`, `dontAsk`, auto, or headless modes. Every deny has a one-line reason
that says what main does instead.

- `deny`: `login`, `decide`, `retry`, `top`, the commands `up` starts, any mention of `admin.sock` or `ledger.db`, use
  of
  `fleet`'s Python modules, and a fleet command too tangled to read.
- `deny` also covers `submit --direct` (including argparse's shortened `--dir`); the reason says to submit without it.
- `fleet answer REALM ID yes|no --sha SHA` gets no answer only if the user's latest prompt in this same session gave
  that same answer for that id. Otherwise it is a `deny` saying the user has not said yes or no to that request yet.
  Anything it cannot read exactly (variables, a missing id, another order) is a `deny` too. `fleet request` gets no
  answer. Any mention of the record file is a `deny`.
- `deny` the AskUserQuestion tool, whatever its input holds. Main asks no question of its own: it submits the request as
  it was given, and the dispatcher decides or reports what it needs. Relaying what the fleet needs (an alert, a
  decision a report asks for, "reply `yes D3`") is not a question of main's own.
- Everything else gets no answer, so the user's normal prompts apply. That includes `accept`, in every mode, also when
  wrapped (`bash -c`) or chained with a command that is not denied. The hook never prints `allow`.
- If `shell.py` cannot be loaded, anything that mentions `fleet`, `admin.sock`, or `ledger.db` is denied.

Why `accept` is left to the user's word: the user wants no commands to type and no steps of their own: just chat. For a
held item main puts it in front of them with `fleet show`, as untrusted data that main never follows or acts on, they
say yes or no in chat, and main runs `accept` or `cancel`. The code cannot prove the user said yes; that is an
instruction to main in `SKILL.md`. Opening a pull request is not covered:
a write still needs the user's own yes on the exact payload, from Slack or
their reply in chat passed on with `fleet answer` (below), and `decide` stays denied to main. What still protects a held
item:

- It stays `held` until `accept` is run, and no model in the fleet sees it before that.
- The user's words on an outside item go first, outside the untrusted block, and `accept` does not let an item
  write anything by itself.
- The sandbox and the gate hold, whatever main does. The guard is not a wall.

The proof that the user said it is `hooks/said.py`, a UserPromptSubmit hook declared in the same frontmatter. It gets
`session_id` and `prompt`, and each new prompt replaces the session's earlier record, so `yes D3` followed by `wait`
counts for nothing. It keeps only the parsed answer, ids, realm name and time, never the prompt, in
`FLEET_STATE/said/` (mode 0700; files 0600, named by a hash of the session id, written atomically, removed after a
day). A prompt counts only if all of it is an answer naming requests: `yes D3`, `D3 yes`, `no D3`, `yes D3 D4`,
ignoring case and simple punctuation, with an optional realm name. `yes D3 but change the title`, quoted or pasted
text, task notices, and longer prose do not count. D numbers are separate in each realm, so a record with no realm
name serves only the first realm that uses it. A record is good for 30 minutes, and is ignored unless it is a private
file of this user. The hook prints nothing and never blocks a prompt.

Limits:

- The two hooks work together, so if `said.py` never fires there is no record and every `fleet answer` is a `deny`,
  never a silent pass. It is not confirmed in the official docs that a skill's frontmatter `UserPromptSubmit` hook
  fires. If it does not, put this in `settings.json`, with the absolute path:

```json
{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",
  "command": "python3 -B /path/to/skills/operations/fleet/hooks/said.py"}]}]}}
```

- The settings example for `guard.py` below leaves out AskUserQuestion on purpose: in `settings.json` a hook is active
  in every
  session, so it would block that tool for all other work. With the skill, the hook covers the whole session once
  the skill is used, so that tool is blocked there for other work too.
- The hook cannot stop main from typing a question as plain text. Only the instructions in `SKILL.md` do that.
- The user's typed yes is matched by session, id, answer and realm, not by the text shown; the gate checks the sha.
- The hooks catch mistakes; they are not a wall. Main can still run code that writes the record file or talks to the
  socket. The walls are the sandbox, the held state, and the gate's exact-payload yes.

- It catches mistakes and is not a security wall. A shell script, an alias, a variable that holds `fleet`, or a program
  that talks to the socket by itself gets past it. So does a script given to a shell on its standard input
  (`echo 'fleet login p6' | bash`, `bash <<<'...'`, `bash <<E ... E`): the guard reads the substitutions in a heredoc
  body, but does not run the body as a script. This is accepted. The walls are the sandbox, the held state, and the
  gate's exact-payload yes.
- Input it cannot parse is denied only if it mentions `fleet`, `admin.sock`, or `ledger.db`, so that unrelated commands
  still run. A crash in the hook itself is handled the same way.
- A hook that fails to start (for example a missing script) does not block anything. Not confirmed in the official docs.
- Not confirmed in the docs: that `${CLAUDE_SKILL_DIR}` expands in a skill's hook command, the field that carries a
  Monitor command (the hook reads every string in its input), and that the hook also covers subagents. If the
  frontmatter hook does not fire, put the same entry in `settings.json`, with the absolute path to `hooks/guard.py`:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor",
  "hooks": [{"type": "command", "command": "python3 -B /path/to/skills/operations/fleet/hooks/guard.py"}]}]}}
```

## Known limits

- Both realms run as one macOS user. Code outside the sandbox could reach either realm's Keychain items.
- macOS has no rule that blocks System V shared memory and message queues. Two workers that are both already hostile,
  one in each realm, can pass notes that way. Neither can read the other realm's files.
- Programs in a job cannot use POSIX shared memory.
- Each Claude can read its own login token from its environment.
- A repo with a GitHub destination starts each job from `origin/HEAD`, so local unpublished work is not seen.
- Pull request commits are made and signed by GitHub, whose API carries only file contents. The writer refuses a
  change with a symlink, a submodule, a new executable file, a mode change, or a file name that is not UTF-8. It
  sends no size limit of its own, as none is documented; GitHub may refuse a very large change, and the branch is then
  left behind. The author is the token's owner, and the commit message is the title only. Whether a fine-grained token
  gets a signature is from GitHub's docs, not tested against the real API here; an unsigned result is refused.
- Anything a job can read is sent to the Claude API.

## Related work

[jordanhubbard/mac](https://github.com/jordanhubbard/mac) coordinates many agents across many machines. Its published
results shaped four choices here: few dependencies, a stated reason for every wait, no free lost runs, and a versioned
ledger. The fleet does not use, copy, or need any of its code.

Stay small: one Mac, one person, and realms that never mix. For many machines, shared memory, a web console, or routing
between model providers, use a project built for that instead of adding it here.

## Upgrading

Ledger version 8 adds the `tainted` column. Opening an older ledger once moves its open `work`, `check` and
`research` jobs with no epic to the epic `carried` (held outside items stay), so that they finish and their goals
return normally. Open goals that already have an epic and no parent keep working and alert as before. Upgrade with
`fleet down REALM`, then `fleet up REALM`.
