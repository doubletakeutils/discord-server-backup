"""Where the app keeps its settings, logs and bundled files.

Settings live in ``%APPDATA%\\dbk\\prefs.json`` (not next to the executable) so a
redistributed build can be replaced without losing them, and so an installer is
never needed. The token is DPAPI-encrypted, see :mod:`dbk.secret`.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from . import __author__, __title__, secret
from .util import atomic_write_json, get_logger, read_json

APP_NAME = __title__
APP_AUTHOR = __author__
APP_BYLINE = f"by {APP_AUTHOR}"
APP_TITLE = f"{APP_NAME} - {APP_BYLINE}"
APP_SLUG = "DiscordServerBackupTool"
FOLDER = "dbk"


# --------------------------------------------------------------------------- #
# paths
# --------------------------------------------------------------------------- #
def _base_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / FOLDER
    return Path.home() / f".{FOLDER}"


def config_dir() -> Path:
    directory = _base_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def log_dir() -> Path:
    directory = _base_dir() / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def default_backups_root() -> str:
    documents = Path.home() / "Documents"
    base = documents if documents.is_dir() else Path.home()
    return str(base / "DiscordBackups")


def resource_path(name: str) -> Path:
    """Locate a bundled file, whether running from source or a PyInstaller build."""
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle) / name
    return Path(__file__).resolve().parent.parent / name


def viewer_path() -> Optional[Path]:
    path = resource_path("viewer.html")
    return path if path.is_file() else None


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #
@dataclass
class Prefs:
    token_encrypted: str = ""
    token_plain: str = ""
    source_guild_id: str = ""
    target_guild_id: str = ""
    backups_root: str = ""
    remember_token: bool = True
    verbose: bool = False
    consent_acknowledged: bool = False
    options: Dict[str, Any] = field(default_factory=dict)

    # -- token --------------------------------------------------------- #
    def token(self) -> str:
        if self.token_encrypted:
            plain = secret.unprotect(self.token_encrypted)
            if plain:
                return plain
        return self.token_plain

    def set_token(self, value: str) -> None:
        value = (value or "").strip()
        if not value:
            self.token_encrypted = ""
            self.token_plain = ""
            return
        if secret.available():
            self.token_encrypted = secret.protect(value)
            self.token_plain = ""
        else:
            self.token_encrypted = ""
            self.token_plain = value

    @property
    def token_source(self) -> str:
        return secret.describe() if self.token() else "no token stored"


def prefs_path() -> Path:
    return config_dir() / "prefs.json"


def load_prefs() -> Prefs:
    data = read_json(prefs_path(), {}) or {}
    prefs = Prefs()
    if isinstance(data, dict):
        for key in ("token_encrypted", "token_plain", "source_guild_id", "target_guild_id", "backups_root"):
            value = data.get(key)
            if isinstance(value, str):
                setattr(prefs, key, value)
        for key in ("remember_token", "verbose", "consent_acknowledged"):
            if isinstance(data.get(key), bool):
                setattr(prefs, key, data[key])
        if isinstance(data.get("options"), dict):
            prefs.options = dict(data["options"])
    if not prefs.backups_root:
        prefs.backups_root = default_backups_root()
    if not prefs.remember_token:
        prefs.token_encrypted = ""
        prefs.token_plain = ""
    return prefs


def save_prefs(prefs: Prefs) -> Path:
    """Persist settings, honouring "don't remember my token"."""
    payload = asdict(prefs)
    if not prefs.remember_token:
        payload["token_encrypted"] = ""
        payload["token_plain"] = ""
    target = prefs_path()
    try:
        atomic_write_json(target, payload)
        try:  # best effort: prefs.json holds a per-user encrypted token
            os.chmod(target, 0o600)
        except OSError:
            pass
    except OSError as exc:
        get_logger("appdata").warning("could not save settings to %s: %s", target, exc)
    return target


def describe_storage() -> str:
    return f"settings: {prefs_path()}"
