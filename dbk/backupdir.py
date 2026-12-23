"""Read side of a backup folder.

Deliberately free of ``discord`` imports so the restore CLI, the offline viewer
and offline validation can all share one definition of the on-disk format.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import SCHEMA_VERSION
from .util import get_logger, read_json, read_jsonl


class BackupReadError(RuntimeError):
    """The folder is not a usable backup."""


class BackupDir:
    """Lazy-ish reader over ``<guild_id>_<stamp>/``."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()
        if not self.path.is_dir():
            raise BackupReadError(f"{self.path} is not a directory")
        self.log = get_logger("backupdir")

        self.manifest: dict = read_json(self.path / "manifest.json", {}) or {}
        if not self.manifest and not (self.path / "channels.json").is_file():
            raise BackupReadError(
                f"{self.path} does not look like a dbk backup (no manifest.json or channels.json)"
            )

        self.guild: dict = read_json(self.path / "guild.json", {}) or {}
        self.roles_doc: dict = read_json(self.path / "roles.json", {}) or {}
        self.emojis_doc: dict = read_json(self.path / "emojis.json", {}) or {}
        self.stickers_doc: dict = read_json(self.path / "stickers.json", {}) or {}
        self.channels_doc: dict = read_json(self.path / "channels.json", {}) or {}
        self.threads_doc: dict = read_json(self.path / "threads.json", {}) or {}
        self.members_doc: dict = read_json(self.path / "members.json", {}) or {}
        self.checkpoints_doc: dict = read_json(self.path / "checkpoints.json", {}) or {}

        self._role_names = {str(r.get("id")): r.get("name") for r in self.roles_doc.get("roles", [])}
        self._message_cache: Dict[str, List[dict]] = {}

    # ------------------------------------------------------------------ #
    # identity
    # ------------------------------------------------------------------ #
    @property
    def guild_id(self) -> Optional[str]:
        return str(self.manifest.get("guild_id") or self.guild.get("id") or self.channels_doc.get("guild_id") or "") or None

    @property
    def guild_name(self) -> str:
        return str(self.manifest.get("guild_name") or self.guild.get("name") or Path(self.path).name)

    @property
    def schema_version(self) -> int:
        return int(self.manifest.get("schema_version") or SCHEMA_VERSION)

    @property
    def complete(self) -> bool:
        return self.manifest.get("state") == "complete"

    # ------------------------------------------------------------------ #
    # sections
    # ------------------------------------------------------------------ #
    @property
    def roles(self) -> List[dict]:
        return list(self.roles_doc.get("roles", []))

    @property
    def emojis(self) -> List[dict]:
        return list(self.emojis_doc.get("emojis", []))

    @property
    def stickers(self) -> List[dict]:
        return list(self.stickers_doc.get("stickers", []))

    @property
    def channels(self) -> List[dict]:
        return list(self.channels_doc.get("channels", []))

    @property
    def threads(self) -> List[dict]:
        return list(self.threads_doc.get("threads", []))

    @property
    def members(self) -> List[dict]:
        return list(self.members_doc.get("members", []))

    @property
    def categories(self) -> List[dict]:
        return [c for c in self.channels if c.get("type") == "category"]

    @property
    def non_categories(self) -> List[dict]:
        return [c for c in self.channels if c.get("type") != "category"]

    def role_name(self, role_id: Any) -> Optional[str]:
        return self._role_names.get(str(role_id))

    def channel(self, channel_id: Any) -> Optional[dict]:
        for record in self.channels:
            if str(record.get("id")) == str(channel_id):
                return record
        return None

    # ------------------------------------------------------------------ #
    # messages
    # ------------------------------------------------------------------ #
    def channel_ids_with_messages(self) -> List[str]:
        ids = set()
        messages_dir = self.path / "messages"
        if messages_dir.is_dir():
            ids.update(file.stem for file in messages_dir.glob("*.json"))
        raw_dir = self.path / "raw"
        if raw_dir.is_dir():
            ids.update(file.stem for file in raw_dir.glob("*.jsonl"))
        return sorted(ids, key=lambda value: int(value) if value.isdigit() else 0)

    def messages(self, channel_id: Any) -> List[dict]:
        """Messages for one channel, chronological, deduped, with journal fallback."""
        key = str(channel_id)
        if key in self._message_cache:
            return self._message_cache[key]

        rows: List[dict] = []
        target = self.path / "messages" / f"{key}.json"
        if target.is_file():
            try:
                with target.open("r", encoding="utf-8") as handle:
                    doc = json.load(handle)
                rows = list(doc.get("messages") or [])
            except (json.JSONDecodeError, OSError) as exc:
                self.log.warning("%s is unreadable (%s); trying the journal", target.name, exc)

        if not rows:
            journal = self.path / "raw" / f"{key}.jsonl"
            if journal.is_file():
                seen: Dict[str, dict] = {}
                for row in read_jsonl(journal):
                    if row.get("id"):
                        seen[str(row["id"])] = row
                rows = list(seen.values())

        rows.sort(key=lambda r: int(r["id"]) if str(r.get("id", "")).isdigit() else 0)
        self._message_cache[key] = rows
        return rows

    def channel_label(self, channel_id: Any) -> str:
        key = str(channel_id)
        record = self.channel(key)
        if record:
            return f"#{record.get('name')}"
        for thread in self.threads:
            if str(thread.get("id")) == key:
                parent = thread.get("parent_channel_name") or ""
                name = thread.get("name") or key
                return f"#{parent}/{name}" if parent else f"#{name}"
        return key

    # ------------------------------------------------------------------ #
    # media
    # ------------------------------------------------------------------ #
    def media_path(self, relative: Optional[str]) -> Optional[Path]:
        if not relative:
            return None
        candidate = (self.path / str(relative).replace("\\", "/")).resolve()
        try:
            candidate.relative_to(self.path.resolve())
        except ValueError:
            self.log.warning("refusing media path outside the backup: %s", relative)
            return None
        return candidate if candidate.is_file() else None

    # ------------------------------------------------------------------ #
    # summary
    # ------------------------------------------------------------------ #
    def summary(self) -> dict:
        counts = dict(self.manifest.get("counts") or {})
        counts.setdefault("roles", len(self.roles))
        counts.setdefault("channels", len(self.channels))
        counts.setdefault("threads", len(self.threads))
        counts.setdefault("members", len(self.members))
        if "messages" not in counts:
            counts["messages"] = sum(
                len(self.messages(channel_id)) for channel_id in self.channel_ids_with_messages()
            )
        return {
            "path": str(self.path),
            "guild_id": self.guild_id,
            "guild_name": self.guild_name,
            "state": self.manifest.get("state"),
            "created_at": self.manifest.get("created_at"),
            "counts": counts,
        }

    @classmethod
    def newest(cls, root: Path, guild_id: Optional[int] = None) -> "BackupDir":
        root = Path(root)
        if not root.is_dir():
            raise BackupReadError(f"backup root {root} does not exist")
        pattern = f"{guild_id}_*" if guild_id else "*"
        candidates = [p for p in root.glob(pattern) if p.is_dir() and (p / "manifest.json").is_file()]
        if not candidates:
            raise BackupReadError(f"no backups found under {root}")
        return cls(max(candidates, key=lambda p: p.stat().st_mtime))
