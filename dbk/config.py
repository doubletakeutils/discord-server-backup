"""Configuration: ``.env`` loading plus token / guild-id resolution."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Optional

TOOL_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_VERSION = 1

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-\.]{20,}$")
_ID_RE = re.compile(r"^\d{5,25}$")


class ConfigError(RuntimeError):
    """Raised for missing or malformed configuration."""


def parse_env_file(path: Path) -> Dict[str, str]:
    """Minimal ``.env`` parser (comments, ``export``, single/double quotes)."""
    values: Dict[str, str] = {}
    path = Path(path)
    if not path.is_file():
        return values

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        if key:
            values[key] = value
    return values


def load_env(explicit: Optional[Path] = None) -> Optional[Path]:
    """Load ``.env`` without overriding variables already set in the shell."""
    candidates = [Path(explicit)] if explicit else [TOOL_ROOT / ".env", Path.cwd() / ".env"]
    loaded: Optional[Path] = None
    for candidate in candidates:
        for key, value in parse_env_file(candidate).items():
            if key not in os.environ:
                os.environ[key] = value
        if loaded is None and Path(candidate).is_file():
            loaded = Path(candidate)
    return loaded


def resolve_token(value: Optional[str]) -> str:
    token = (value or os.environ.get("DISCORD_BOT_TOKEN") or "").strip().strip('"').strip("'")
    if not token:
        raise ConfigError(
            "No bot token. Put DISCORD_BOT_TOKEN in tools/discord-backup/.env or pass --token."
        )
    if not _TOKEN_RE.match(token):
        raise ConfigError("DISCORD_BOT_TOKEN does not look like a Discord bot token.")
    return token


def resolve_guild_id(value: Optional[str], env_name: str, *, required: bool = True) -> Optional[int]:
    raw = (str(value) if value is not None else os.environ.get(env_name) or "").strip().strip('"')
    if not raw:
        if required:
            raise ConfigError(f"No guild id. Set {env_name} in .env or pass the CLI flag.")
        return None
    # Accept a pasted guild URL or "<@id>"-style mention too.
    digits = re.sub(r"\D", "", raw)
    if not _ID_RE.match(digits):
        raise ConfigError(f"{raw!r} is not a Discord guild id (expected 17-20 digits).")
    return int(digits)


def guild_url(guild_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}"
