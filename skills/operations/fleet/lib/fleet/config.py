"""Realm config. A realm is one fully separate fleet: own state, login, and credentials."""
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

NAME = re.compile(r"^[a-z][a-z0-9]{1,15}$")
MODEL = re.compile(r"^claude-[a-z0-9-]{3,40}$")
SLUG = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
GROUP = re.compile(r"[A-Za-z0-9-]+/\*")  # owner/*, a folder of checkouts that all belong to one owner
CHANNEL = re.compile(r"[CG][A-Z0-9]{8,20}")
CLOUD = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
CAN_ALLOW = {"github.draft_pr"}
ROLES = ("dispatcher", "worker", "checker")
KEYS = {"name", "color", "max_workers", "models", "job_budget_usd", "day_budget_usd", "repos", "domains",
        "github", "allow", "slack_user", "inputs", "gws_config", "research", "lookups", "atlassian", "efforts",
        "slack_channels", "update"}
INPUTS = ("gcal", "slack")
# Each polled source, and what its realm must set: gws_config is this realm's own Google login folder.
_GOOGLE = [("gws_config", lambda raw: raw.get("gws_config"))]
INPUT_NEEDS = {"gcal": _GOOGLE, "slack": [("slack_channels", lambda raw: raw.get("slack_channels"))]}
# Each source, and the setting it needs besides its token.
LOOKUPS = {"gmail": "gws_config", "gcal": "gws_config", "gdrive": "gws_config", "jira": "atlassian",
           "confluence": "atlassian", "hubspot": "", "rocketlane": "", "intercom": "",
           "slack": "slack_channels"}
RESEARCH = ("off", "ask", "free")
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # the values of claude --effort


class ConfigError(ValueError):
    """The realm config is missing, malformed, or unsafe."""


@dataclass(frozen=True)
class Realm:
    name: str
    color: tuple
    models: dict
    max_workers: int = 3
    job_budget_usd: float = 2.0
    day_budget_usd: float = 20.0
    repos: dict = field(default_factory=dict)
    domains: tuple = ()
    github: dict = field(default_factory=dict)
    allow: tuple = ()
    slack_user: str = ""
    inputs: tuple = ()
    gws_config: str = ""
    research: str = "off"
    lookups: tuple = ()
    atlassian: dict = field(default_factory=dict)
    efforts: dict = field(default_factory=dict)
    slack_channels: tuple = ()
    owners: tuple = ()  # GitHub owners of repo groups, lower case
    update: bool = False  # move the fleet's own code to the published main; see references/update.md

    @property
    def state(self) -> Path:
        root = os.environ.get("FLEET_STATE") or Path.home() / ".local/state/fleet"
        return Path(root).resolve() / self.name

    @property
    def socket(self) -> Path:
        return self.state / "admin.sock"

    @property
    def db(self) -> Path:
        return self.state / "ledger.db"

    def keychain_service(self, what: str) -> str:
        return f"fleet-{self.name}-{what}"


def config_path(name: str) -> Path:
    if not NAME.match(name):
        raise ConfigError(f"bad realm name: {name!r}")
    root = os.environ.get("FLEET_CONFIG") or Path.home() / ".config/fleet"
    return Path(root) / f"{name}.json"


def expand_groups(repos: dict, github: dict):
    """Turn each owner/* into one repo for every direct subfolder that is its own git checkout. Reads folders only."""
    repos, plain, owners = dict(repos), {}, []
    for group, slug in github.items():
        if not GROUP.fullmatch(slug):
            plain[group] = slug
            continue
        owner, folder = slug.split("/")[0], Path(repos[group])
        if not folder.is_dir():
            raise ConfigError(f"repo group {group}: no folder at {folder}")
        subs = [d for d in sorted(folder.iterdir()) if SLUG.fullmatch(f"{owner}/{d.name}") and d.is_dir()
                and not d.is_symlink() and (d / ".git").is_dir() and not (d / ".git").is_symlink()]
        if not subs:
            raise ConfigError(f"repo group {group}: no git checkouts directly inside {folder}")
        for sub in subs:
            name = f"{group}/{sub.name}"
            if name in repos or name in github:
                raise ConfigError(f"repo {name} is both configured and found in group {group}")
            repos[name], plain[name] = str(sub), f"{owner}/{sub.name}"
        owners.append(owner.lower())
    return repos, plain, tuple(owners)


def parse(raw: dict) -> Realm:
    unknown = set(raw) - KEYS
    if unknown:
        raise ConfigError(f"unknown keys: {sorted(unknown)}")
    name, models = raw.get("name", ""), raw.get("models", {})
    if not NAME.match(name):
        raise ConfigError(f"bad realm name: {name!r}")
    if set(models) != set(ROLES) or not all(MODEL.match(str(m)) for m in models.values()):
        raise ConfigError(f"models must name one Claude model for each of {ROLES}")
    if models["worker"] == models["checker"]:
        raise ConfigError("checker must run a different model from worker")
    color = tuple(raw.get("color", (0, 0, 0)))
    if len(color) != 3 or not all(isinstance(c, int) and 0 <= c <= 65535 for c in color):
        raise ConfigError("color must be three integers from 0 to 65535")
    workers = raw.get("max_workers", 3)
    if not isinstance(workers, int) or not 1 <= workers <= 16:
        raise ConfigError("max_workers must be 1 to 16")
    budgets = [raw.get("job_budget_usd", 2.0), raw.get("day_budget_usd", 20.0)]
    if not all(isinstance(b, (int, float)) and b > 0 for b in budgets):
        raise ConfigError("budgets must be positive numbers")
    domains = tuple(raw.get("domains", ()))
    if any("*" in d or "/" in d for d in domains):
        raise ConfigError("domains must be exact host names")
    repos = {k: str(Path(v).expanduser()) for k, v in raw.get("repos", {}).items()}
    github, allow, user = raw.get("github", {}), tuple(raw.get("allow", ())), raw.get("slack_user", "")
    if not set(github) <= set(repos) or not all(isinstance(s, str) and (SLUG.match(s) or GROUP.fullmatch(s))
                                                for s in github.values()):
        raise ConfigError("github must map repo names to owner/name, or a group folder to owner/*")
    repos, github, owners = expand_groups(repos, github)
    if not set(allow) <= CAN_ALLOW:
        raise ConfigError(f"only these writes can skip approval: {sorted(CAN_ALLOW)}")
    if user and not re.match(r"^[UW][A-Z0-9]{6,}$", user):
        raise ConfigError("slack_user must be a Slack member id")
    research = raw.get("research", "off")
    if research not in RESEARCH:
        raise ConfigError(f"research must be one of {RESEARCH}")
    lookups = tuple(raw.get("lookups", ()))
    if not set(lookups) <= set(LOOKUPS):
        raise ConfigError(f"lookups may only be {sorted(LOOKUPS)}")
    for source in lookups:
        if LOOKUPS[source] and not raw.get(LOOKUPS[source]):
            raise ConfigError(f"{source} lookups need {LOOKUPS[source]} in this realm's config")
    atlassian = raw.get("atlassian", {})
    if atlassian and not (isinstance(atlassian, dict) and set(atlassian) == {"cloud_id", "user"}
                          and CLOUD.match(str(atlassian["cloud_id"])) and "@" in str(atlassian["user"])):
        raise ConfigError("atlassian takes exactly cloud_id, a UUID, and user, an email address")
    efforts = raw.get("efforts", {})
    if not isinstance(efforts, dict) or not all(r in ROLES for r in efforts) \
            or not all(isinstance(e, str) and e in EFFORTS for e in efforts.values()):
        raise ConfigError(f"efforts must map some of {ROLES} to one of {EFFORTS}")
    channels = raw.get("slack_channels", [])
    if not isinstance(channels, list) or not all(isinstance(c, str) and CHANNEL.fullmatch(c) for c in channels):
        raise ConfigError("slack_channels must be a list of channel ids, such as C01234ABCDE")
    if len(set(channels)) != len(channels):
        raise ConfigError("slack_channels lists a channel twice")
    inputs, gws = raw.get("inputs", []), raw.get("gws_config", "")
    if not isinstance(inputs, list) or not all(isinstance(i, str) for i in inputs) or len(set(inputs)) != len(inputs):
        raise ConfigError("inputs must be a list of names, each once")
    if not set(inputs) <= set(INPUTS):
        raise ConfigError(f"inputs may only be {INPUTS}")
    for source in inputs:
        for need, have in INPUT_NEEDS[source]:
            if not have(raw):
                raise ConfigError(f"{source} inputs need {need} in this realm's config")
    inputs = tuple(inputs)
    if not isinstance(raw.get("update", False), bool):
        raise ConfigError("update must be true or false")
    return Realm(name, color, dict(models), workers, float(budgets[0]), float(budgets[1]), repos, domains,
                 dict(github), allow, user, inputs, str(Path(gws).expanduser()) if gws else "",
                 research, lookups, dict(atlassian), dict(efforts), tuple(channels), owners, raw.get("update", False))


def load(name: str) -> Realm:
    path = config_path(name)
    try:
        realm = parse(json.loads(path.read_text()))
    except FileNotFoundError:
        raise ConfigError(f"no realm config at {path}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    if realm.name != name:
        raise ConfigError(f"{path} describes realm {realm.name!r}, not {name!r}")
    for other in sorted(path.parent.glob("*.json")):
        if other != path:
            refuse_overlap(realm, other)
    return realm


def within(path: str, folder: str) -> bool:
    """Whether path is folder or inside it, however either is spelled. Mac disks ignore case, and links rename."""
    here = Path(os.path.realpath(path))
    there = os.path.realpath(folder)
    for step in (here, *here.parents):
        if str(step).casefold() == there.casefold():
            return True
        if os.path.exists(step) and os.path.exists(there) and os.path.samefile(step, there):
            return True
    return False


def refuse_overlap(realm, other):
    """Two realms may not share a folder, nest one in another, or share a GitHub, Atlassian or Slack resource."""
    try:
        raw = json.loads(other.read_text())
        theirs = [str(Path(p).expanduser()) for p in [*raw.get("repos", {}).values(), raw.get("gws_config")] if p]
        slugs = [slug.lower() for slug in raw.get("github", {}).values()]
        theirs_owners = {slug.split("/")[0] for slug in slugs}
        groups = {slug.split("/")[0] for slug in slugs if slug.endswith("/*")}
        projects = set(slugs)
        projects.add(raw.get("atlassian", {}).get("cloud_id"))
        channels = raw.get("slack_channels", [])
        if not isinstance(channels, list):
            raise TypeError("slack_channels is not a list")
        projects.update(channels)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ConfigError(f"cannot check {other} for overlap: {exc}") from None
    ours = [p for p in [*realm.repos.values(), realm.gws_config] if p]
    shared = [a for a in ours for b in theirs if within(a, b) or within(b, a)]
    shared += [slug for slug in realm.github.values() if slug.lower() in projects]
    shared += [slug for slug in realm.github.values() if slug.split("/")[0].lower() in groups]  # their owner/*
    shared += [f"{owner}/*" for owner in realm.owners if owner in theirs_owners]  # our owner/*
    shared += [site for site in [realm.atlassian.get("cloud_id")] if site and site in projects]
    shared += [c for c in realm.slack_channels if c in projects]
    if shared:
        raise ConfigError(f"{realm.name} shares {sorted(shared)} with {other.stem}; realms must not overlap")
