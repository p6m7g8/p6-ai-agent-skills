# Inputs

`inputs` in the realm config lists the services the `inbox` helper polls for new items. The default is none: nothing is
polled unless the realm lists it. `fleet up` starts the helper when the list is not empty. It runs once for each
realm and polls every 5 minutes. Fetching on request is a different thing: see `lookups` in `design.md`.

| Input | Reads | Needs in the config | Token or login |
| :- | :- | :- | :- |
| `gcal` | Events other people made or changed in the last 7 days | `gws_config` | The realm's Google login |
| `slack` | Messages and thread replies of the last 7 days in `slack_channels` | `slack_channels` | `slack-read` |

`slack` does not need `gws_config`. The config refuses an input whose setting is missing and names it. Two realms may
not share a Google login or a Slack channel, even if they only poll them.

## Slack

Every poller only reads. Slack is read with `conversations.history` and `conversations.replies` only. Each pass reads
the listed channels' history and the threads in it. Every message and reply is offered, except channel housekeeping
(joins, leaves, topic, purpose, name and archive notices, pins). The id is the channel and the message time, so it is
stable and unique over channels. The title is the channel and the start of the text. As with the lookup, a reply to a
thread whose first message is over 7 days old is not found. Each call times out after 30 seconds and a channel is read
for at most 50 pages; more than that is noted as trouble, never a short answer.

## What happens to an item

Text from Slack comes from strangers. It goes only through `intake.to_job`, inside an untrusted block. Each new item
becomes a `held` job and no model sees it until a person runs `fleet accept REALM ID "what to do"` or `fleet cancel`.
At most 20 items wait at once; the sources take turns, so a busy one cannot keep the others out. The rest come in
later.

Trouble with one source (a missing login, a network error) is noted once and does not stop the others. A note holds the
source and the kind of error, never a token or the text of a message.
