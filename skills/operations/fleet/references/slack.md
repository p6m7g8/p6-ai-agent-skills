# Slack setup for one realm

Use a workspace that belongs to the realm. Never use one realm's workspace for another.

1. At <https://api.slack.com/apps>, create an app from this manifest in the realm's own workspace:

   ```yaml
   display_information:
     name: Fleet
   features:
     app_home:
       messages_tab_enabled: true
       messages_tab_read_only_enabled: false
     bot_user:
       display_name: Fleet
   oauth_config:
     scopes:
       bot: [chat:write, im:history, im:write]
   settings:
     event_subscriptions:
       bot_events: [message.im]
     interactivity:
       is_enabled: true
     socket_mode_enabled: true
   ```

2. Install it, then run `fleet login REALM slack-bot` and paste the bot token.
3. Under Basic Information, make an app-level token with `connections:write`. Run `fleet login REALM slack-app`.
4. Put your own member id in the realm config as `slack_user`. Only that person can use the DM.

The next `fleet up` connects it.

## What a write request looks like

Each request is a DM with a header such as `D3: draft pull request`, then the title, repo, branch and commit (short and
full), the body, and the changed files in a fixed-width block, then Yes and No buttons. Every field is shown, and the
text is always literal: a mention, link or `*bold*` in it is shown as typed, never acted on.

A long request is split over several messages marked `part 2 of 3`. Only the last has the buttons, after everything
has been shown. If it would need more than 6 messages, or Slack refuses it, there are no buttons: the DM gives a short
summary, and says that main will show it in chat, where the user answers `yes D3` or `no D3`.

## Reading channels

The `slack` lookup reads channel history with its own token. Do not add scopes to the app above.

1. In the realm's own workspace, make a separate Slack app with only the bot scopes `channels:history` and
   `groups:history`. Install it, and invite it to each channel to be read.
2. Run `fleet login REALM slack-read` and paste the bot token.
3. In the realm config, list the channel ids in `slack_channels` and add `slack` to `lookups`. Realms may not share a
   channel.
