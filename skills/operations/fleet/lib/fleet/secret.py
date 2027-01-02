"""Each realm's tokens, in the macOS Keychain. Never printed, logged, or put in an argument."""
import subprocess

from .sandbox import SandboxError

HELP = {
    "claude": "In another window run `claude setup-token`, then paste the token here. It is not shown.",
    "github": "Paste a fine-grained GitHub token limited to this realm's repos, with Contents and Pull requests"
              " set to read and write and nothing else. It is not shown.",
    "atlassian": "Paste an Atlassian API token with scopes, and give it only read:jira-work and search:confluence."
                 " It is not shown.",
    "hubspot": "Paste a HubSpot private app token that can only read companies and deals. It is not shown.",
    "rocketlane": "Paste a Rocketlane API key. It is not shown.",
    "intercom": "Paste an Intercom access token that can only read articles. It is not shown.",
    "slack-read": "Paste the token of a Slack app that only has channels:history, and groups:history for private"
                  " channels. It is not shown.",
    "slack-bot": "Paste the Slack bot token. See references/slack.md. It is not shown.",
    "slack-app": "Paste the Slack app-level token. See references/slack.md. It is not shown.",
}


def store(realm, what):
    """The Keychain tool asks for the value itself, so it never passes through this program."""
    subprocess.run(["security", "add-generic-password", "-U", "-s", realm.keychain_service(what), "-a", realm.name,
                    "-w"], check=True)


def read(realm, what) -> str:
    found = subprocess.run(["security", "find-generic-password", "-s", realm.keychain_service(what), "-a", realm.name,
                            "-w"], capture_output=True, text=True)
    if found.returncode or not found.stdout.strip():
        raise SandboxError(f"no {what} login for {realm.name}; run: fleet login {realm.name} {what}")
    return found.stdout.strip()


def have(realm, what) -> bool:
    try:
        return bool(read(realm, what))
    except SandboxError:
        return False


def owner_help(owner) -> str:
    return (f"Paste a fine-grained GitHub token whose resource owner is {owner}, with Contents and Pull requests set"
            " to read and write and nothing else (GitHub adds Metadata read by itself). It is not shown.")


def owners(realm) -> list:
    """The lower case owners the realm's github entries name (`owner/name` or `owner/*`)."""
    return sorted({slug.split("/")[0].lower() for slug in realm.github.values()})


def have_github(realm) -> bool:
    """A plain GitHub token, or one for any owner the realm names."""
    return any(have(realm, what) for what in ["github"] + [f"github-{owner}" for owner in owners(realm)])
