"""Archive one guild into a timestamped, resumable backup folder.

Layout of a backup::

    <guild_id>_<stamp>/
      manifest.json         state, counts, options
      guild.json            metadata + local asset paths
      roles.json            exact order, colours, permission bitfields
      emojis.json           + media/emojis/<id>.<png|gif>
      stickers.json         + media/stickers/<id>.<png|gif|json>
      channels.json         categories/channels + permission overwrites
      threads.json          active + archived public/private/forum threads
      members.json          id, name, nickname, join date, role ids
      checkpoints.json      last fetched message id per channel (resume state)
      messages/<channel_id>.json
      media/<channel_id>/<message_id>_<attachment>.<ext>
      media/guild/*.png     icon, banner, splash
      raw/<channel_id>.jsonl  transient append-only journal while scraping
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import discord

from . import __version__, serialize
from .cdn import CDNDownloader
from .config import SCHEMA_VERSION
from .util import (
    RateLimiter,
    append_jsonl,
    atomic_write_json,
    describe_exception,
    dir_size,
    folder_stamp,
    get_logger,
    human_bytes,
    now_iso,
    read_json,
    read_jsonl,
    rel_posix,
    safe_filename,
    setup_logging,
)

DEFAULT_INCLUDE = ("guild", "roles", "emojis", "stickers", "channels", "threads", "members", "messages")
FLUSH_EVERY = 50  # messages per journal batch + checkpoint write
TYPE_RANK = {"category": 0, "text": 1, "news": 1, "voice": 2, "forum": 3, "stage": 4}


class BackupError(RuntimeError):
    """Fatal problem that stops the backup (missing guild, missing permission)."""


# --------------------------------------------------------------------------- #
# paths
# --------------------------------------------------------------------------- #
class BackupPaths:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.media = self.root / "media"
        self.raw = self.root / "raw"
        self.messages = self.root / "messages"
        self.guild_assets = self.media / "guild"
        self.emoji_assets = self.media / "emojis"
        self.sticker_assets = self.media / "stickers"
        self.logs = self.root / "logs"

        self.manifest = self.root / "manifest.json"
        self.guild = self.root / "guild.json"
        self.roles = self.root / "roles.json"
        self.emojis = self.root / "emojis.json"
        self.stickers = self.root / "stickers.json"
        self.channels = self.root / "channels.json"
        self.threads = self.root / "threads.json"
        self.members = self.root / "members.json"
        self.checkpoints = self.root / "checkpoints.json"

    def ensure(self) -> None:
        for directory in (
            self.root,
            self.media,
            self.raw,
            self.messages,
            self.guild_assets,
            self.emoji_assets,
            self.sticker_assets,
            self.logs,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def channel_media(self, channel_id: Any) -> Path:
        directory = self.media / str(channel_id)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def messages_file(self, channel_id: Any) -> Path:
        return self.messages / f"{channel_id}.json"

    def journal(self, channel_id: Any) -> Path:
        return self.raw / f"{channel_id}.jsonl"


def newest_backup(output_root: Path, guild_id: int) -> Optional[Path]:
    """Newest existing backup folder for ``guild_id`` (used by ``--resume``)."""
    root = Path(output_root)
    if not root.is_dir():
        return None
    candidates = [p for p in root.glob(f"{guild_id}_*") if p.is_dir()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


# --------------------------------------------------------------------------- #
# journal compaction / finalisation (also used by ``backup.py --finalize``)
# --------------------------------------------------------------------------- #
def compact_journal(
    paths: BackupPaths,
    channel_id: str,
    *,
    name: Optional[str] = None,
    parent_id: Optional[str] = None,
    channel_type: Optional[str] = None,
    log: Optional[logging.Logger] = None,
) -> int:
    """Fold ``raw/<id>.jsonl`` into ``messages/<id>.json`` (deduped, chronological)."""
    log = log or get_logger("backup")
    journal = paths.journal(channel_id)
    target = paths.messages_file(channel_id)

    if not journal.is_file():
        existing = read_json(target, {}) or {}
        return int(existing.get("message_count") or 0)

    rows = read_jsonl(journal)
    unique: Dict[str, dict] = {}
    for row in rows:
        message_id = row.get("id")
        if message_id:
            unique[str(message_id)] = row

    messages = sorted(
        unique.values(), key=lambda r: int(r["id"]) if str(r.get("id", "")).isdigit() else 0
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "channel_id": str(channel_id),
        "channel_name": name,
        "channel_type": channel_type,
        "parent_channel_id": parent_id,
        "message_count": len(messages),
        "exported_at": now_iso(),
        "messages": messages,
    }
    atomic_write_json(target, payload, indent=None)  # compact: big files stay parseable
    journal.unlink(missing_ok=True)
    log.debug("compacted %s -> %d messages", channel_id, len(messages))
    return len(messages)


def finalize_backup(root: Path, *, state: str = "complete", log: Optional[logging.Logger] = None) -> dict:
    """Compact leftover journals, refresh counts, stamp the manifest."""
    log = log or get_logger("backup")
    paths = BackupPaths(root)
    channels_doc: dict = read_json(paths.channels, {}) or {}
    threads_doc: dict = read_json(paths.threads, {}) or {}

    names = {str(c.get("id")): c.get("name") for c in channels_doc.get("channels", [])}
    types = {str(c.get("id")): c.get("type") for c in channels_doc.get("channels", [])}
    parents: Dict[str, Optional[str]] = {}
    for thread in threads_doc.get("threads", []):
        names[str(thread.get("id"))] = thread.get("name")
        types[str(thread.get("id"))] = thread.get("type")
        parents[str(thread.get("id"))] = thread.get("parent_channel_id")

    if paths.raw.is_dir():
        for journal in sorted(paths.raw.glob("*.jsonl")):
            cid = journal.stem
            try:
                compact_journal(
                    paths,
                    cid,
                    name=names.get(cid),
                    parent_id=parents.get(cid),
                    channel_type=types.get(cid),
                    log=log,
                )
            except OSError as exc:  # pragma: no cover - disk full / locked file
                log.warning("could not compact %s: %s", cid, exc)

    counts_by_channel: Dict[str, int] = {}
    if paths.messages.is_dir():
        for file in paths.messages.glob("*.json"):
            doc = read_json(file, {}) or {}
            counts_by_channel[file.stem] = int(doc.get("message_count") or len(doc.get("messages") or []))

    if channels_doc.get("channels"):
        thread_counts: Dict[str, int] = {}
        for thread in threads_doc.get("threads", []):
            parent = thread.get("parent_channel_id")
            if parent:
                thread_counts[parent] = thread_counts.get(parent, 0) + 1
        for channel in channels_doc["channels"]:
            channel["message_count"] = counts_by_channel.get(str(channel.get("id"))) or None
            channel["thread_count"] = thread_counts.get(str(channel.get("id"))) or None
        channels_doc["exported_at"] = now_iso()
        atomic_write_json(paths.channels, channels_doc)

    manifest: dict = read_json(paths.manifest, {}) or {}
    manifest.update(
        {
            "schema_version": SCHEMA_VERSION,
            "tool": "dbk",
            "tool_version": __version__,
            "state": state,
            "updated_at": now_iso(),
            "counts": {
                "roles": len((read_json(paths.roles, {}) or {}).get("roles", [])),
                "emojis": len((read_json(paths.emojis, {}) or {}).get("emojis", [])),
                "stickers": len((read_json(paths.stickers, {}) or {}).get("stickers", [])),
                "channels": len(channels_doc.get("channels", [])),
                "threads": len(threads_doc.get("threads", [])),
                "members": len((read_json(paths.members, {}) or {}).get("members", [])),
                "messages": sum(counts_by_channel.values()),
                "channels_with_messages": len([c for c, n in counts_by_channel.items() if n]),
                "media_bytes": dir_size(paths.media) if paths.media.is_dir() else 0,
            },
        }
    )
    atomic_write_json(paths.manifest, manifest)
    return manifest


# --------------------------------------------------------------------------- #
# runner
# --------------------------------------------------------------------------- #
class BackupRunner:
    def __init__(self, client: discord.Client, args: Any) -> None:
        self.client = client
        self.args = args
        self.guild_id = int(args.guild_id)
        self.log = get_logger("backup")
        self.paths: Optional[BackupPaths] = None
        self.checkpoints: Dict[str, dict] = {}
        self.include = set(args.include or DEFAULT_INCLUDE)
        self.resume = bool(getattr(args, "resume", True))
        self.media_enabled = bool(getattr(args, "media", True))
        self.only_channels = set(int(x) for x in (getattr(args, "channel_ids", None) or []))
        self.pacer = RateLimiter(getattr(args, "page_delay", 0.25))
        self.on_event = getattr(args, "on_event", None)
        self.downloader: Optional[CDNDownloader] = None
        self.channel_records: List[dict] = []
        self.thread_records: List[dict] = []
        self.summary: Dict[str, Any] = {
            "guild_id": str(self.guild_id),
            "backup_dir": None,
            "errors": [],
            "media": {},
            "messages": 0,
        }

    # ------------------------------------------------------------------ #
    def wants(self, section: str) -> bool:
        return section in self.include

    def _emit(self, kind: str, **fields: Any) -> None:
        """Report progress to an attached UI. Never raises: display bugs must not
        be able to abort a 12-hour scrape."""
        callback = self.on_event
        if callback is None:
            return
        try:
            callback({"kind": kind, **fields})
        except Exception:  # pragma: no cover - UI is out of our control
            pass

    async def run(self) -> dict:
        guild = await self._resolve_guild()
        self._prepare(guild)

        if self.args.channel_ids:
            self.log.info("restricting message scrape to %d explicit channel id(s)", len(self.only_channels))

        ok = False
        try:
            if self.wants("guild"):
                await self._download_guild_assets(guild)
            await self._backup_roles(guild)
            await self._backup_emojis(guild)
            await self._backup_stickers(guild)
            channels = await self._backup_channels(guild)
            threads = await self._backup_threads(guild, channels)
            await self._backup_members(guild)
            await self._backup_messages(channels, threads)
            ok = True
        finally:
            if self.downloader is not None:
                await self.downloader.close()
            manifest = finalize_backup(
                self.paths.root, state="complete" if ok else "partial", log=self.log
            )
            self.summary["counts"] = manifest.get("counts", {})
            self.summary["backup_dir"] = str(self.paths.root)
            self._emit(
                "stats",
                counts=manifest.get("counts", {}),
                backup_dir=str(self.paths.root),
                state=manifest.get("state"),
            )

        return self.summary

    # ------------------------------------------------------------------ #
    # setup
    # ------------------------------------------------------------------ #
    async def _resolve_guild(self) -> discord.Guild:
        guild = self.client.get_guild(self.guild_id)
        if guild is None:
            try:
                guild = await self.client.fetch_guild(self.guild_id, with_counts=True)
            except discord.NotFound as exc:
                raise BackupError(
                    f"the bot is not in guild {self.guild_id} (or the id is wrong)"
                ) from exc
            except discord.Forbidden as exc:
                raise BackupError(f"no access to guild {self.guild_id}: {exc}") from exc
        if guild is None:
            raise BackupError(f"guild {self.guild_id} is not visible to this bot")
        return guild

    def _prepare(self, guild: discord.Guild) -> None:
        root: Optional[Path] = None
        if self.args.backup_dir:
            root = Path(self.args.backup_dir).expanduser()
            self.log.info("resuming existing backup directory %s", root)
        elif self.resume:
            root = newest_backup(Path(self.args.output).expanduser(), guild.id)
            if root is not None:
                self.log.info("resuming newest backup for this guild: %s", root)

        if root is None:
            root = Path(self.args.output).expanduser() / f"{guild.id}_{folder_stamp()}"

        self.paths = BackupPaths(root)
        self.paths.ensure()
        setup_logging(verbose=self.args.verbose, log_file=self.paths.logs / "backup.log")

        if self.resume:
            self.checkpoints = read_json(self.paths.checkpoints, {}) or {}
            if self.checkpoints:
                self.log.info("%d channel checkpoint(s) loaded", len(self.checkpoints))
        else:
            self.checkpoints = {}

        manifest = read_json(self.paths.manifest, {}) or {}
        manifest.update(
            {
                "schema_version": SCHEMA_VERSION,
                "tool": "dbk",
                "tool_version": __version__,
                "state": "in_progress",
                "guild_id": str(guild.id),
                "guild_name": guild.name,
                "created_at": manifest.get("created_at") or now_iso(),
                "updated_at": now_iso(),
                "options": {
                    "include": sorted(self.include),
                    "media": self.media_enabled,
                    "max_messages": getattr(self.args, "max_messages", 0) or None,
                    "channel_ids": sorted(self.only_channels) or None,
                    "media_concurrency": getattr(self.args, "media_concurrency", 5),
                },
            }
        )
        atomic_write_json(self.paths.manifest, manifest)
        self.log.info("backup directory: %s", self.paths.root)

        self.downloader = CDNDownloader(
            concurrency=getattr(self.args, "media_concurrency", 5),
            max_retries=5,
        )

    def _save_checkpoints(self) -> None:
        if self.paths is not None:
            atomic_write_json(self.paths.checkpoints, self.checkpoints)

    # ------------------------------------------------------------------ #
    # phase 1: guild metadata + assets
    # ------------------------------------------------------------------ #
    async def _download_guild_assets(self, guild: discord.Guild) -> None:
        assert self.paths is not None and self.downloader is not None
        record = serialize.guild_to_dict(guild)
        self.log.info("[1/8] guild metadata: %r", guild.name)
        self._emit("phase", phase="guild", label="Server metadata", index=1, total=8)

        for key, info in record["assets"].items():
            url = info.get("url")
            if not url:
                continue
            suffix = Path(str(url).split("?")[0]).suffix or ".png"
            dest = self.paths.guild_assets / f"{key}{suffix}"
            ok, reason = await self.downloader.fetch(url, dest)
            if ok:
                info["local_path"] = rel_posix(dest, self.paths.root)
            else:
                self.log.debug("asset %s not saved: %s", key, reason)

        atomic_write_json(self.paths.guild, record)
        self.summary["media"] = self.downloader.stats.as_dict()

    # ------------------------------------------------------------------ #
    # phase 2: roles
    # ------------------------------------------------------------------ #
    async def _backup_roles(self, guild: discord.Guild) -> None:
        assert self.paths is not None
        if not self.wants("roles"):
            return
        records = [serialize.role_to_dict(role) for role in sorted(guild.roles, key=lambda r: r.position)]
        atomic_write_json(
            self.paths.roles,
            {"guild_id": str(guild.id), "exported_at": now_iso(), "count": len(records), "roles": records},
        )
        self.log.info("[2/8] roles: %d saved", len(records))
        self._emit("phase", phase="roles", label="Roles", index=2, total=8)

    # ------------------------------------------------------------------ #
    # phase 3/4: emojis + stickers
    # ------------------------------------------------------------------ #
    async def _backup_emojis(self, guild: discord.Guild) -> None:
        assert self.paths is not None and self.downloader is not None
        if not self.wants("emojis"):
            return
        records = [serialize.emoji_to_dict(emoji) for emoji in sorted(guild.emojis, key=lambda e: e.name.lower())]
        jobs = []
        for record in records:
            dest = self.paths.emoji_assets / record["filename"]
            jobs.append((record, dest))
        if self.media_enabled and jobs:
            await asyncio.gather(*(self._save_emoji(record, dest) for record, dest in jobs))
        atomic_write_json(
            self.paths.emojis,
            {"guild_id": str(guild.id), "exported_at": now_iso(), "count": len(records), "emojis": records},
        )
        saved = len([r for r in records if r.get("local_path")])
        self.log.info("[3/8] emojis: %d records, %d downloaded", len(records), saved)
        self._emit("phase", phase="emojis", label="Emojis", index=3, total=8)

    async def _save_emoji(self, record: dict, dest: Path) -> None:
        assert self.paths is not None and self.downloader is not None
        ok, reason = await self.downloader.fetch(record["source_url"], dest)
        if ok:
            record["local_path"] = rel_posix(dest, self.paths.root)
        else:
            self.log.debug("emoji %s not saved: %s", record["name"], reason)

    async def _backup_stickers(self, guild: discord.Guild) -> None:
        assert self.paths is not None and self.downloader is not None
        if not self.wants("stickers"):
            return
        records = [
            serialize.sticker_to_dict(sticker) for sticker in sorted(guild.stickers, key=lambda s: s.name.lower())
        ]
        if self.media_enabled and records:
            await asyncio.gather(*(self._save_sticker(record) for record in records))
        atomic_write_json(
            self.paths.stickers,
            {"guild_id": str(guild.id), "exported_at": now_iso(), "count": len(records), "stickers": records},
        )
        saved = len([r for r in records if r.get("local_path")])
        self.log.info("[4/8] stickers: %d records, %d downloaded", len(records), saved)
        self._emit("phase", phase="stickers", label="Stickers", index=4, total=8)

    async def _save_sticker(self, record: dict) -> None:
        assert self.paths is not None and self.downloader is not None
        dest = self.paths.sticker_assets / record["filename"]
        ok, reason = await self.downloader.fetch(record["source_url"], dest)
        if ok:
            record["local_path"] = rel_posix(dest, self.paths.root)
        else:
            self.log.debug("sticker %s not saved: %s", record["name"], reason)

    # ------------------------------------------------------------------ #
    # phase 5: channels
    # ------------------------------------------------------------------ #
    async def _backup_channels(self, guild: discord.Guild) -> List[Any]:
        assert self.paths is not None
        channels = list(guild.channels)
        if not channels:
            try:
                channels = list(await guild.fetch_channels())
            except discord.HTTPException as exc:  # pragma: no cover
                raise BackupError(f"could not list channels: {exc}") from exc

        channels.sort(key=lambda c: (TYPE_RANK.get(serialize.channel_type_name(c.type), 9), c.position))
        self.channel_records = [serialize.channel_to_dict(channel, guild) for channel in channels]
        if self.wants("channels"):
            atomic_write_json(
                self.paths.channels,
                {
                    "guild_id": str(guild.id),
                    "exported_at": now_iso(),
                    "count": len(self.channel_records),
                    "channels": self.channel_records,
                },
            )
        by_type: Dict[str, int] = {}
        for record in self.channel_records:
            by_type[record["type"]] = by_type.get(record["type"], 0) + 1
        detail = ", ".join(f"{count} {name}" for name, count in sorted(by_type.items()))
        self.log.info("[5/8] channels: %d (%s)", len(self.channel_records), detail or "none")
        self._emit("phase", phase="channels", label="Channels", index=5, total=8)
        return channels

    # ------------------------------------------------------------------ #
    # phase 6: threads
    # ------------------------------------------------------------------ #
    async def _backup_threads(self, guild: discord.Guild, channels: Sequence[Any]) -> List[Any]:
        assert self.paths is not None
        found: Dict[int, Any] = {}

        for channel in channels:
            for thread in getattr(channel, "threads", None) or []:
                found[thread.id] = thread

        try:
            for thread in await guild.active_threads():
                found.setdefault(thread.id, thread)
        except discord.HTTPException as exc:  # pragma: no cover
            self.log.debug("active_threads() failed: %s", exc)

        archived = 0
        for channel in channels:
            if not hasattr(channel, "archived_threads"):
                continue
            for private in (False, True):
                try:
                    async for thread in channel.archived_threads(limit=None, private=private):
                        if thread.id not in found:
                            found[thread.id] = thread
                            archived += 1
                except discord.Forbidden:
                    if private:
                        self.log.debug("private archived threads in #%s not readable", channel.name)
                except discord.HTTPException as exc:
                    self.log.debug("archived_threads(%s) failed: %s", channel.name, exc)

        threads = sorted(
            found.values(),
            key=lambda t: (str(t.parent_id), str(getattr(t, "created_at", "") or "")),
        )
        self.thread_records = [serialize.thread_to_dict(thread) for thread in threads]
        if self.wants("threads"):
            atomic_write_json(
                self.paths.threads,
                {
                    "guild_id": str(guild.id),
                    "exported_at": now_iso(),
                    "count": len(self.thread_records),
                    "threads": self.thread_records,
                },
            )
        self.log.info("[6/8] threads: %d active/known + %d archived", len(threads) - archived, archived)
        self._emit("phase", phase="threads", label="Threads", index=6, total=8)
        return threads

    # ------------------------------------------------------------------ #
    # phase 7: members
    # ------------------------------------------------------------------ #
    async def _backup_members(self, guild: discord.Guild) -> None:
        assert self.paths is not None
        members: List[discord.Member] = []
        try:
            async for member in guild.fetch_members(limit=None):
                members.append(member)
        except (discord.Forbidden, discord.HTTPException, discord.ClientException) as exc:
            self.log.warning("member list incomplete (%s); falling back to cache", describe_exception(exc))
            members = list(guild.members)

        records = [serialize.member_to_dict(member) for member in members]
        if self.wants("members"):
            atomic_write_json(
                self.paths.members,
                {"guild_id": str(guild.id), "exported_at": now_iso(), "count": len(records), "members": records},
            )
        self.log.info("[7/8] members: %d saved", len(records))
        self._emit("phase", phase="members", label="Members", index=7, total=8)

    # ------------------------------------------------------------------ #
    # phase 8: messages + media
    # ------------------------------------------------------------------ #
    def _scrapable(self, channel: Any) -> bool:
        return isinstance(channel, (discord.TextChannel, discord.Thread))

    async def _backup_messages(self, channels: Sequence[Any], threads: Sequence[Any]) -> None:
        assert self.paths is not None
        if not self.wants("messages"):
            return

        targets = [c for c in channels if self._scrapable(c)] + [t for t in threads if self._scrapable(t)]
        if self.only_channels:
            targets = [c for c in targets if int(c.id) in self.only_channels]

        self.summary["channels_total"] = len(targets)
        self._emit("phase", phase="messages", label="Messages", index=8, total=8)
        if not targets:
            self.log.info("[8/8] messages: no scrapable channels")
            return

        self.log.info(
            "[8/8] messages: %d channel(s)/thread(s), media mirroring %s",
            len(targets),
            "on" if self.media_enabled else "off",
        )
        for index, channel in enumerate(targets, start=1):
            try:
                await self._scrape_channel(channel, index, len(targets))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad channel must not kill the run
                self.log.error("channel %r failed: %s", getattr(channel, "name", channel.id), describe_exception(exc))
                self.summary["errors"].append(
                    {
                        "channel_id": str(channel.id),
                        "channel_name": getattr(channel, "name", None),
                        "error": describe_exception(exc),
                    }
                )
            self._save_checkpoints()

        if self.downloader is not None:
            self.summary["media"] = self.downloader.stats.as_dict()
            stats = self.downloader.stats
            self.log.info(
                "media: %d downloaded (%s), %d cached, %d failed",
                stats.downloaded,
                human_bytes(stats.bytes),
                stats.cached,
                stats.failed,
            )

    async def _scrape_channel(self, channel: Any, index: int, total: int) -> None:
        assert self.paths is not None
        cid = str(channel.id)
        checkpoint = self.checkpoints.get(cid) or {}
        target_file = self.paths.messages_file(cid)
        self._emit(
            "progress",
            label=getattr(channel, "name", cid),
            done=max(0, index - 1),
            total=total,
            unit="channels",
        )

        if self.resume and checkpoint.get("complete") and target_file.is_file():
            self.log.debug("(%d/%d) #%s already complete", index, total, getattr(channel, "name", cid))
            return

        before: Optional[discord.Object] = None
        if self.resume and checkpoint.get("oldest_message_id"):
            before = discord.Object(id=int(checkpoint["oldest_message_id"]))
            self.log.info(
                "(%d/%d) resuming #%s before message %s (%d already journaled)",
                index,
                total,
                getattr(channel, "name", cid),
                checkpoint["oldest_message_id"],
                checkpoint.get("messages", 0),
            )
        else:
            self.log.info("(%d/%d) scraping #%s", index, total, getattr(channel, "name", cid))

        limit = getattr(self.args, "max_messages", 0) or None
        journal = self.paths.journal(cid)
        batch: List[dict] = []
        media_jobs: List[Any] = []
        scanned = 0
        previous = int(checkpoint.get("messages", 0) or 0)
        oldest = checkpoint.get("oldest_message_id")

        async for message in channel.history(limit=limit, before=before, oldest_first=False):
            entry = serialize.message_to_dict(message, reaction_users=await self._reaction_users(message))
            batch.append(entry)
            if self.media_enabled and message.attachments:
                media_jobs.extend(self._attachment_jobs(cid, message, entry))
            scanned += 1
            oldest = entry["id"]

            if len(batch) >= FLUSH_EVERY:
                await self._flush(channel, journal, batch, media_jobs)
                self.checkpoints[cid] = {
                    "name": getattr(channel, "name", cid),
                    "oldest_message_id": oldest,
                    "messages": previous + scanned,
                    "complete": False,
                    "updated_at": now_iso(),
                }
                self._save_checkpoints()
                self.log.debug("  #%s: %d messages, oldest %s", getattr(channel, "name", cid), previous + scanned, oldest)
                self._emit(
                    "tick",
                    channel=getattr(channel, "name", cid),
                    scanned=previous + scanned,
                    done=max(0, index - 1),
                    total=total,
                )
                await self.pacer.wait()

        await self._flush(channel, journal, batch, media_jobs)
        count = compact_journal(
            self.paths,
            cid,
            name=getattr(channel, "name", None),
            parent_id=str(getattr(channel, "parent_id", "") or "") or None,
            channel_type=serialize.channel_type_name(getattr(channel, "type", None)),
            log=self.log,
        )
        self.checkpoints[cid] = {
            "name": getattr(channel, "name", cid),
            "oldest_message_id": oldest,
            "messages": count,
            "complete": True,
            "updated_at": now_iso(),
        }
        self._save_checkpoints()
        self.summary["messages"] = int(self.summary.get("messages", 0)) + count
        self.log.info("  #%s done: %d messages archived", getattr(channel, "name", cid), count)
        self._emit(
            "channel_done",
            channel=getattr(channel, "name", cid),
            channel_id=cid,
            messages=count,
            done=index,
            total=total,
        )

    async def _flush(self, channel: Any, journal: Path, batch: List[dict], media_jobs: List[Any]) -> None:
        if media_jobs:
            results = await asyncio.gather(*media_jobs, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):  # pragma: no cover - per-file errors are swallowed
                    self.log.debug("attachment failed: %s", result)
            media_jobs.clear()
        if batch:
            append_jsonl(journal, batch)
            batch.clear()

    async def _reaction_users(self, message: discord.Message) -> Dict[str, List[dict]]:
        if not getattr(self.args, "with_reaction_users", False) or not message.reactions:
            return {}
        users: Dict[str, List[dict]] = {}
        for reaction in message.reactions:
            try:
                collected = [serialize.author_to_dict(user) async for user in reaction.users(limit=100)]
            except (discord.HTTPException, discord.Forbidden):
                collected = []
            users[str(reaction.emoji)] = collected
        return users

    def _attachment_jobs(self, channel_id: str, message: discord.Message, entry: dict) -> List[Any]:
        jobs: List[Any] = []
        max_bytes = int(getattr(self.args, "max_attachment_mb", 0) or 0) * 1024 * 1024
        for attachment, record in zip(message.attachments, entry["attachments"]):
            if max_bytes and attachment.size > max_bytes:
                record["skipped"] = f"larger_than_{getattr(self.args, 'max_attachment_mb', 0)}mb"
                continue
            name = safe_filename(f"{message.id}_{attachment.id}_{attachment.filename}")
            dest = self.paths.channel_media(channel_id) / name  # type: ignore[union-attr]
            jobs.append(self._mirror_attachment(record, attachment.url, dest))
        return jobs

    async def _mirror_attachment(self, record: dict, url: str, dest: Path) -> None:
        assert self.downloader is not None and self.paths is not None
        ok, reason = await self.downloader.fetch(url, dest)
        if ok:
            record["local_path"] = rel_posix(dest, self.paths.root)
            record["downloaded"] = True
        else:
            record["error"] = reason
