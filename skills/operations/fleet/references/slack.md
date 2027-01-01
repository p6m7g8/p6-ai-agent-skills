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
