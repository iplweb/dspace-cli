"""Profiles (config.toml) and stored tokens.

Everything lives in one directory, by default ``~/.config/dspace-cli``
(``$XDG_CONFIG_HOME/dspace-cli``; ``$DSPACE_CLI_CONFIG_DIR`` overrides both):

- ``config.toml``: profiles (repository URL, REST URL, e-mail, password
  command) and the default profile. No secrets.
- ``tokens/<profile>.json``: the DSpace JWT of a profile and its expiry, mode
  600. Passwords are never written anywhere.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from .errors import ConfigError

PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DEFAULT_PROFILE = "default"


def config_dir() -> Path:
    env = os.environ.get("DSPACE_CLI_CONFIG_DIR")
    if env:
        return Path(env)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "dspace-cli"


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_private(path: Path, text: str) -> None:
    """Write a file readable only by its owner (created with mode 600)."""
    _private_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def check_profile_name(name: str) -> str:
    if not PROFILE_RE.match(name):
        raise ConfigError(
            f"invalid profile name {name!r}: use letters, digits, '.', '_' or '-'"
        )
    return name


@dataclass
class Profile:
    name: str
    url: str
    rest: str
    email: str | None = None
    password_command: str | None = None

    def to_toml(self) -> dict[str, Any]:
        out = {k: v for k, v in asdict(self).items() if v is not None}
        out.pop("name")
        return out


@dataclass
class Config:
    profiles: dict[str, Profile] = field(default_factory=dict)
    default: str | None = None
    path: Path = field(default_factory=lambda: config_dir() / "config.toml")

    @classmethod
    def load(cls) -> Config:
        path = config_dir() / "config.toml"
        if not path.exists():
            return cls(path=path)
        try:
            data = tomllib.loads(path.read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        profiles = {}
        for name, raw in (data.get("profiles") or {}).items():
            if not isinstance(raw, dict) or not raw.get("url") or not raw.get("rest"):
                raise ConfigError(f"{path}: profile {name!r} needs 'url' and 'rest'")
            profiles[name] = Profile(
                name=name,
                url=raw["url"],
                rest=raw["rest"],
                email=raw.get("email"),
                password_command=raw.get("password_command"),
            )
        default = data.get("default")
        return cls(profiles=profiles, default=default, path=path)

    def save(self) -> None:
        data: dict[str, Any] = {}
        if self.default:
            data["default"] = self.default
        data["profiles"] = {n: p.to_toml() for n, p in sorted(self.profiles.items())}
        write_private(self.path, tomli_w.dumps(data))

    def selected_name(self, name: str | None) -> str:
        """The profile to use: the one asked for, else the default one."""
        if name:
            return check_profile_name(name)
        if self.default:
            return self.default
        if len(self.profiles) == 1:
            return next(iter(self.profiles))
        return DEFAULT_PROFILE

    def get(self, name: str | None) -> Profile:
        selected = self.selected_name(name)
        profile = self.profiles.get(selected)
        if profile is None:
            if not self.profiles:
                raise ConfigError(
                    "no repository configured",
                    hint="dspace-cli config repo https://repository.example.org",
                )
            raise ConfigError(
                f"no profile {selected!r}; "
                f"profiles: {', '.join(sorted(self.profiles))}",
                hint=f"dspace-cli config repo URL --profile {selected}",
            )
        return profile


# --- Tokens -----------------------------------------------------------------


@dataclass
class StoredToken:
    token: str
    expires: float | None
    email: str | None
    rest: str

    @classmethod
    def path_for(cls, profile: str) -> Path:
        return config_dir() / "tokens" / f"{check_profile_name(profile)}.json"

    @classmethod
    def load(cls, profile: str) -> StoredToken | None:
        path = cls.path_for(profile)
        try:
            data = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise ConfigError(
                f"cannot read the token file {path}: {exc}",
                hint=f"dspace-cli auth login --profile {profile}",
            ) from exc
        if not isinstance(data, dict) or not data.get("token"):
            return None
        return cls(
            token=data["token"],
            expires=data.get("expires"),
            email=data.get("email"),
            rest=data.get("rest") or "",
        )

    def save(self, profile: str) -> None:
        write_private(self.path_for(profile), json.dumps(asdict(self), indent=2))

    @classmethod
    def delete(cls, profile: str) -> bool:
        try:
            cls.path_for(profile).unlink()
        except FileNotFoundError:
            return False  # nothing stored: already logged out
        return True
