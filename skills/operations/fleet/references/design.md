# Fleet design

## Shape

```text
iTerm windows                             no window
+------------------------------+          +----------------------+
| runner -> sandbox -> Claude  |  socket  | broker -> ledger     |
| (dispatcher, worker, checker)|<-------->| queue, leases, spend |
+------------------------------+          +----------------------+
```

- **Broker:** plain code that owns the queue. It is the only writer of the SQLite ledger.
- **Runner:** waits on the broker, then starts a new Claude for each job. Nothing carries over between jobs.
- **Checker:** always a different model from the worker. Work counts as done only after a check passes.

## Job states

`queued`, `running`, `checking`, then `done`, `failed`, `cancelled`, or `review`. `review` means a person must look:
the check never finished, or the job may have written something and must not simply run again.

A runner that is silent for 120 seconds loses its job. Its late answer is refused.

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
worker's links.

`tests/test_escape.py` tries to get through each one. If a new runtime version changes its profile, the fleet refuses
to start until the added denials are checked again.

## Known limits

- Both realms run as one macOS user. Code outside the sandbox could reach either realm's Keychain items.
- macOS has no rule that blocks System V shared memory and message queues. Two workers that are both already hostile,
  one in each realm, can pass notes that way. Neither can read the other realm's files.
- Programs in a job cannot use POSIX shared memory.
- Each Claude can read its own login token from its environment.
- Anything a job can read is sent to the Claude API.
