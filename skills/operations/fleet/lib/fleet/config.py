"""Realm config. A realm is one fully separate fleet: own state, login, and credentials."""
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

NAME = re.compile(r"^[a-z][a-z0-9]{1,15}$")
MODEL = re.compile(r"^claude-[a-z0-9-]{3,40}$")
SLUG = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
CAN_ALLOW = {"github.draft_pr"}
ROLES = ("dispatcher", "worker", "checker")
KEYS = {"name", "color", "max_workers", "models", "job_budget_usd", "day_budget_usd", "repos", "domains",
        "github", "allow", "slack_user"}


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

    @property
    def keychain_service(self) -> str:
        return f"fleet-{self.name}-claude"


def config_path(name: str) -> Path:
    if not NAME.match(name):
        raise ConfigError(f"bad realm name: {name!r}")
    root = os.environ.get("FLEET_CONFIG") or Path.home() / ".config/fleet"
    return Path(root) / f"{name}.json"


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
    if not isinstance(workers, int) or not 1 <= workers <= 8:
        raise ConfigError("max_workers must be 1 to 8")
    budgets = [raw.get("job_budget_usd", 2.0), raw.get("day_budget_usd", 20.0)]
    if not all(isinstance(b, (int, float)) and b > 0 for b in budgets):
        raise ConfigError("budgets must be positive numbers")
    domains = tuple(raw.get("domains", ()))
    if any("*" in d or "/" in d for d in domains):
        raise ConfigError("domains must be exact host names")
    repos = {k: str(Path(v).expanduser()) for k, v in raw.get("repos", {}).items()}
    github, allow, user = raw.get("github", {}), tuple(raw.get("allow", ())), raw.get("slack_user", "")
    if not set(github) <= set(repos) or not all(SLUG.match(s) for s in github.values()):
        raise ConfigError("github must map repo names to owner/name")
    if not set(allow) <= CAN_ALLOW:
        raise ConfigError(f"only these writes can skip approval: {sorted(CAN_ALLOW)}")
    if user and not re.match(r"^[UW][A-Z0-9]{6,}$", user):
        raise ConfigError("slack_user must be a Slack member id")
    return Realm(name, color, dict(models), workers, float(budgets[0]), float(budgets[1]), repos, domains,
                 dict(github), allow, user)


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
    return realm
