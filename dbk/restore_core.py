"""Rebuild a guild from a backup folder, in dependency order.

Roles -> emojis/stickers -> categories -> channels -> threads -> messages.
Every phase keeps going after individual failures and records them in the
report; a phase only aborts the run when its *prerequisite* is broken.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import discord

from .backupdir import BackupDir
from .config import SCHEMA_VERSION
from .replay import Replayer
from .util import RateLimiter, describe_exception, get_logger, now_iso, retry_async, safe_filename

TYPE_RANK = {"text": 1, "news": 1, "voice": 2, "forum": 3, "stage": 4}
VALID_ARCHIVE_DURATIONS = {60, 1440, 4320, 10080}
MAX_FORUM_TAGS = 20
REASON = "dbk restore"


class RestoreError(RuntimeError):
    """The restore cannot proceed (wrong guild, missing permissions, ...)."""


class RestoreAborted(RestoreError):
    """The operator did not confirm."""


class RestoreRunner:
    def __init__(self, client: discord.Client, args: Any, backup: BackupDir) -> None:
        self.client = client
        self.args = args
        self.backup = backup
        self.log = get_logger("restore")
        self.target_id = int(args.target_guild_id)
        self.mode = "full" if (getattr(args, "full", False) or getattr(args, "mode", "") == "full") else "structure-only"
        self.skip = set(getattr(args, "skip", None) or [])

        self.role_map: Dict[int, int] = {}
        self.channel_map: Dict[int, Any] = {}
        self.emoji_map: Dict[str, str] = {}
        self.pacer = RateLimiter(getattr(args, "page_delay", 0.0))
        self.on_event = getattr(args, "on_event", None)
        # Optional async (guild_name, need_wipe) -> bool, supplied by the GUI.
        self.confirm_fn: Optional[Callable[[str, bool], Awaitable[bool]]] = None

        self.report: Dict[str, Any] = {
            "tool": "dbk",
            "schema_version": SCHEMA_VERSION,
            "started_at": now_iso(),
            "mode": self.mode,
            "wipe": bool(getattr(args, "wipe", False)),
            "dry_run": bool(getattr(args, "dry_run", False)),
            "backup": backup.summary(),
            "phases": {},
            "counters": {"overwrites_skipped": 0, "channels_failed": 0, "threads_failed": 0},
            "errors": [],
        }

    # ------------------------------------------------------------------ #
    # orchestration
    # ------------------------------------------------------------------ #
    async def run(self) -> Dict[str, Any]:
        guild = await self._target_guild()
        self._check_preconditions(guild)
        self._print_plan()

        if getattr(self.args, "dry_run", False):
            self.report["finished_at"] = now_iso()
            self.report["result"] = "dry-run"
            return self.report

        if self.confirm_fn is not None:
            if not await self.confirm_fn(guild.name, bool(getattr(self.args, "wipe", False))):
                raise RestoreAborted("the restore was not confirmed - nothing was changed")
        else:
            await self._confirm(guild)

        if getattr(self.args, "wipe", False):
            await self._phase("wipe", lambda: self._wipe(guild))

        if getattr(self.args, "apply_everyone_permissions", False) and "roles" not in self.skip:
            await self._phase("everyone", lambda: self._restore_everyone(guild))

        if "roles" not in self.skip:
            await self._phase("roles", lambda: self._restore_roles(guild))
            if getattr(self.args, "exact_hierarchy", False):
                await self._phase("role_order", lambda: self._reorder_roles(guild))

        if "emojis" not in self.skip:
            await self._phase("emojis", lambda: self._restore_emojis(guild))
        if "stickers" not in self.skip:
            await self._phase("stickers", lambda: self._restore_stickers(guild))
        if "categories" not in self.skip:
            await self._phase("categories", lambda: self._restore_categories(guild))
        if "channels" not in self.skip:
            await self._phase("channels", lambda: self._restore_channels(guild))
        if "threads" not in self.skip:
            await self._phase("threads", lambda: self._restore_threads(guild))

        if self.mode == "full" and "messages" not in self.skip:
            await self._phase("messages", lambda: self._replay_messages())
        if "threads" not in self.skip:
            await self._phase("thread_state", lambda: self._apply_thread_state())

        self.report["finished_at"] = now_iso()
        self.report["result"] = "restored"
        return self.report

    def _emit(self, kind: str, **fields: Any) -> None:
        """Report progress to an attached UI; never raises."""
        callback = self.on_event
        if callback is None:
            return
        try:
            callback({"kind": kind, **fields})
        except Exception:  # pragma: no cover - UI is out of our control
            pass

    async def _phase(self, name: str, operation: Callable[[], Awaitable[Any]]) -> Any:
        self.log.info("== %s ==", name.upper())
        self._emit("phase", phase=name, label=name.replace("_", " ").title())
        started = time.time()
        try:
            result = await operation()
        except RestoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
            self.report["errors"].append({"phase": name, "error": describe_exception(exc)})
            self.log.error("%s failed: %s", name, describe_exception(exc))
            raise
        if isinstance(result, dict):
            self.report["phases"][name] = {"seconds": round(time.time() - started, 1), **result}
        else:
            self.report["phases"][name] = {"seconds": round(time.time() - started, 1)}
        return result

    # ------------------------------------------------------------------ #
    # preconditions / confirmation
    # ------------------------------------------------------------------ #
    async def _target_guild(self) -> discord.Guild:
        guild = self.client.get_guild(self.target_id)
        if guild is None:
            try:
                await self.client.fetch_guild(self.target_id)
            except discord.NotFound as exc:
                raise RestoreError(f"the bot is not a member of guild {self.target_id}") from exc
            except discord.HTTPException as exc:
                raise RestoreError(f"cannot read guild {self.target_id}: {describe_exception(exc)}") from exc
            guild = self.client.get_guild(self.target_id)
        if guild is None:
            raise RestoreError(f"guild {self.target_id} is not visible to this bot")
        return guild

    def _check_preconditions(self, guild: discord.Guild) -> None:
        self.report["target_guild"] = {"id": str(guild.id), "name": guild.name}
        self.log.info("target guild: %s (id=%s)", guild.name, guild.id)

        if self.backup.guild_id and str(guild.id) == str(self.backup.guild_id):
            raise RestoreError(
                "the target guild is the one the backup came from - refusing to restore into itself. "
                "Create an empty server and point TARGET_GUILD_ID at it."
            )

        me = guild.me
        if me is None:
            raise RestoreError("could not resolve the bot's member object in the target guild")
        perms = me.guild_permissions
        if not perms.administrator:
            needed = {
                "manage_roles": perms.manage_roles,
                "manage_channels": perms.manage_channels,
                "manage_webhooks": perms.manage_webhooks,
                "manage_expressions": (
                    getattr(perms, "manage_expressions", None)
                    or getattr(perms, "manage_emojis_and_stickers", False)
                ),
            }
            missing = [name for name, granted in needed.items() if not granted]
            if missing:
                raise RestoreError(
                    "the bot needs the Administrator permission in the target guild (missing: "
                    + ", ".join(missing)
                    + ")"
                )
        if not self.backup.complete:
            self.log.warning("this backup is marked %r - it may be incomplete", self.backup.manifest.get("state"))

    def _print_plan(self) -> None:
        counts = self.backup.summary().get("counts", {})
        plan = [
            f"backup      : {self.backup.path}",
            f"source      : {self.backup.guild_name} ({self.backup.guild_id})",
            f"mode        : {self.mode}",
            f"roles       : {counts.get('roles', 0)}",
            f"emojis      : {counts.get('emojis', 0)}",
            f"stickers    : {counts.get('stickers', 0)}",
            f"channels    : {counts.get('channels', 0)}",
            f"threads     : {counts.get('threads', 0)}",
            f"members     : {counts.get('members', 0)} (informational)",
            f"messages    : {counts.get('messages', 0)}" + (" (will be replayed)" if self.mode == "full" else " (not replayed)"),
        ]
        if getattr(self.args, "wipe", False):
            plan.append("wipe        : YES - existing channels and roles will be deleted")
        for line in plan:
            self.log.info(line)

    async def _confirm(self, guild: discord.Guild) -> None:
        """Explicit operator acknowledgement before anything is modified."""
        expected = guild.name
        token = (getattr(self.args, "confirm_wipe", None) or "").strip()

        if token:
            if token.upper() == "WIPE" or token.casefold() == expected.casefold():
                self.log.info("confirmation accepted via --confirm-wipe")
                return
            raise RestoreAborted(
                f"--confirm-wipe {token!r} does not match the target server name {expected!r} (or the literal WIPE)"
            )

        if not getattr(self.args, "interactive", True):
            raise RestoreAborted("refusing to modify a server without --confirm-wipe")

        banner = (
            "\n"
            "----------------------------------------\n"
            f" About to restore into: {expected}\n"
            f" Mode: {self.mode}" + ("   *** WIPE ENABLED ***" if getattr(self.args, "wipe", False) else "") + "\n"
            "----------------------------------------\n"
        )
        print(banner)
        try:
            typed = await asyncio.to_thread(input, f"Type the target server name ({expected}) to continue: ")
        except (EOFError, KeyboardInterrupt) as exc:
            raise RestoreAborted("no confirmation input available") from exc
        if typed.strip().casefold() != expected.casefold():
            raise RestoreAborted("server name did not match - aborted, nothing was changed")

        if getattr(self.args, "wipe", False):
            try:
                typed = await asyncio.to_thread(input, 'This deletes existing channels and roles. Type "WIPE" to confirm: ')
            except (EOFError, KeyboardInterrupt) as exc:
                raise RestoreAborted("no confirmation input available") from exc
            if typed.strip().upper() != "WIPE":
                raise RestoreAborted("wipe not confirmed - aborted, nothing was changed")

    # ------------------------------------------------------------------ #
    # step 0: wipe (opt-in)
    # ------------------------------------------------------------------ #
    async def _wipe(self, guild: discord.Guild) -> Dict[str, Any]:
        deleted = {"channels": 0, "categories": 0, "roles": 0, "failed": 0}
        channels = list(guild.channels)

        for channel in [c for c in channels if not isinstance(c, discord.CategoryChannel)]:
            if await self._delete(channel):
                deleted["channels"] += 1
            else:
                deleted["failed"] += 1
        for channel in [c for c in channels if isinstance(c, discord.CategoryChannel)]:
            if await self._delete(channel):
                deleted["categories"] += 1
            else:
                deleted["failed"] += 1

        me = guild.me
        removable = [
            role
            for role in guild.roles
            if not role.is_default() and not role.managed and me is not None and role < me.top_role
        ]
        for role in sorted(removable, key=lambda r: -r.position):
            try:
                await retry_async(lambda r=role: r.delete(reason=REASON), label=f"delete role {role.name}", logger=self.log)
                deleted["roles"] += 1
            except discord.HTTPException as exc:
                deleted["failed"] += 1
                self._error("wipe", f"role {role.name}", exc)

        self.log.info(
            "wipe: %d channel(s), %d category(ies), %d role(s) removed (%d failure(s))",
            deleted["channels"],
            deleted["categories"],
            deleted["roles"],
            deleted["failed"],
        )
        return deleted

    async def _delete(self, channel: Any) -> bool:
        try:
            await retry_async(
                lambda: channel.delete(reason=REASON),
                label=f"delete {getattr(channel, 'name', channel.id)}",
                logger=self.log,
            )
            return True
        except discord.HTTPException as exc:
            self._error("wipe", f"channel {getattr(channel, 'name', channel.id)}", exc)
            return False

    # ------------------------------------------------------------------ #
    # step 1: roles
    # ------------------------------------------------------------------ #
    async def _restore_everyone(self, guild: discord.Guild) -> Dict[str, Any]:
        record = next((role for role in self.backup.roles if role.get("is_default")), None)
        if not record:
            return {"skipped": "no @everyone record"}
        self.log.warning("rewriting @everyone permissions - make sure the bot keeps Administrator")
        await retry_async(
            lambda: guild.default_role.edit(
                permissions=discord.Permissions(int(record.get("permissions") or 0)), reason=REASON
            ),
            label="@everyone edit",
            logger=self.log,
        )
        return {"updated": 1}

    async def _restore_roles(self, guild: discord.Guild) -> Dict[str, Any]:
        records = [
            role for role in self.backup.roles if not role.get("is_default") and not role.get("managed")
        ]
        records.sort(key=lambda role: int(role.get("position") or 0))

        created = failed = 0
        for position, record in enumerate(records, start=1):
            name = (record.get("name") or "role")[:100]
            self._emit("item", phase="roles", done=position, total=len(records), name=name)
            try:
                role = await retry_async(
                    lambda record=record, name=name: guild.create_role(
                        name=name,
                        permissions=discord.Permissions(int(record.get("permissions") or 0)),
                        colour=discord.Colour(int(record.get("color") or 0)),
                        hoist=bool(record.get("hoist")),
                        mentionable=bool(record.get("mentionable")),
                        reason=REASON,
                    ),
                    label=f"create role {name}",
                    logger=self.log,
                )
            except discord.HTTPException as exc:
                failed += 1
                self._error("roles", name, exc)
                continue

            self.role_map[int(record["id"])] = role.id
            created += 1
            await self.pacer.wait()

        self.log.info("roles: %d created, %d failed (of %d)", created, failed, len(records))
        return {"created": created, "failed": failed, "total": len(records)}

    async def _reorder_roles(self, guild: discord.Guild) -> Dict[str, Any]:
        positions: Dict[discord.Role, int] = {}
        for record in self.backup.roles:
            if record.get("is_default") or record.get("managed"):
                continue
            new_id = self.role_map.get(int(record["id"]))
            role = guild.get_role(new_id) if new_id else None
            if role is not None:
                positions[role] = int(record.get("position") or 0)
        if not positions:
            return {"reordered": 0}
        try:
            await guild.edit_role_positions(positions=positions, reason=REASON)
        except discord.HTTPException as exc:
            self.log.warning(
                "could not apply the exact role order (the bot's role must sit above them): %s",
                describe_exception(exc),
            )
            return {"reordered": 0, "error": describe_exception(exc)}
        return {"reordered": len(positions)}

    # ------------------------------------------------------------------ #
    # step 2: emojis / stickers
    # ------------------------------------------------------------------ #
    async def _restore_emojis(self, guild: discord.Guild) -> Dict[str, Any]:
        limit = int(getattr(guild, "emoji_limit", 0) or 50)
        used = len(guild.emojis)
        created = skipped = failed = 0

        for index, record in enumerate(self.backup.emojis):
            self._emit("item", phase="emojis", done=index + 1, total=len(self.backup.emojis), name=record.get("name"))
            if used >= limit:
                remaining = len(self.backup.emojis) - index
                skipped += remaining
                self.log.warning(
                    "emoji slots full (%d/%d): %d emoji(s) skipped - more boosts raise the limit",
                    used,
                    limit,
                    remaining,
                )
                break
            path = self.backup.media_path(record.get("local_path"))
            if path is None:
                skipped += 1
                continue
            try:
                payload = path.read_bytes()
            except OSError as exc:
                failed += 1
                self._error("emojis", record.get("name", "?"), exc)
                continue
            try:
                emoji = await retry_async(
                    lambda record=record, payload=payload: guild.create_custom_emoji(
                        name=(record.get("name") or "emoji")[:32], image=payload, reason=REASON
                    ),
                    label=f"create emoji {record.get('name')}",
                    logger=self.log,
                )
            except discord.HTTPException as exc:
                if getattr(exc, "code", None) == 30008:  # maximum number of emojis reached
                    skipped += len(self.backup.emojis) - index
                    self.log.warning(
                        "emoji slots full (%d/%d): %d emoji(s) skipped - more boosts raise the limit",
                        used,
                        limit,
                        skipped,
                    )
                    break
                failed += 1
                self._error("emojis", record.get("name", "?"), exc)
                continue
            self.emoji_map[str(record["id"])] = str(emoji.id)
            created += 1
            used += 1

        self.log.info("emojis: %d created, %d skipped, %d failed", created, skipped, failed)
        return {"created": created, "skipped": skipped, "failed": failed}

    async def _restore_stickers(self, guild: discord.Guild) -> Dict[str, Any]:
        limit = int(getattr(guild, "sticker_limit", 0) or 5)
        used = len(guild.stickers)
        created = skipped = failed = 0

        for index, record in enumerate(self.backup.stickers):
            self._emit("item", phase="stickers", done=index + 1, total=len(self.backup.stickers), name=record.get("name"))
            if used >= limit:
                remaining = len(self.backup.stickers) - index
                skipped += remaining
                self.log.warning(
                    "sticker slots full (%d/%d): %d sticker(s) skipped", used, limit, remaining
                )
                break
            path = self.backup.media_path(record.get("local_path"))
            if path is None:
                skipped += 1
                continue

            tags = str(record.get("tags") or "").split(",")
            emoji = next((tag.strip() for tag in tags if tag.strip()), "\N{SLIGHTLY SMILING FACE}")
            try:
                await retry_async(
                    lambda record=record, path=path, emoji=emoji: guild.create_sticker(
                        name=(record.get("name") or "sticker")[:30],
                        description=(record.get("description") or record.get("name") or "restored sticker")[:100],
                        emoji=emoji,
                        file=discord.File(str(path), filename=safe_filename(record.get("filename") or path.name)),
                        reason=REASON,
                    ),
                    label=f"create sticker {record.get('name')}",
                    logger=self.log,
                )
            except (discord.HTTPException, discord.InvalidArgument) as exc:
                if isinstance(exc, discord.HTTPException) and getattr(exc, "code", None) == 30039:
                    skipped += len(self.backup.stickers) - index
                    self.log.warning("sticker slots full (%d/%d): %d sticker(s) skipped", used, limit, skipped)
                    break
                failed += 1
                self._error("stickers", record.get("name", "?"), exc)
                continue
            created += 1
            used += 1

        self.log.info("stickers: %d created, %d skipped, %d failed", created, skipped, failed)
        return {"created": created, "skipped": skipped, "failed": failed}

    # ------------------------------------------------------------------ #
    # step 3: categories + channels
    # ------------------------------------------------------------------ #
    async def _restore_categories(self, guild: discord.Guild) -> Dict[str, Any]:
        created = failed = 0
        records = sorted(self.backup.categories, key=lambda r: int(r.get("position") or 0))
        for position, record in enumerate(records, start=1):
            overwrites = self._translate_overwrites(guild, record.get("overwrites"))
            self._emit("item", phase="categories", done=position, total=len(records), name=record.get("name"))
            name = (record.get("name") or "category")[:100]
            try:
                category = await self._create_with_fallback(
                    lambda kwargs: guild.create_category(**kwargs),
                    {
                        "name": name,
                        "overwrites": overwrites or None,
                        "position": int(record.get("position") or 0),
                        "reason": REASON,
                    },
                    label=f"create category {name}",
                )
            except discord.HTTPException as exc:
                failed += 1
                self._error("categories", name, exc)
                continue
            self.channel_map[int(record["id"])] = category
            created += 1
            await self.pacer.wait()
        self.log.info("categories: %d created, %d failed", created, failed)
        return {"created": created, "failed": failed}

    async def _restore_channels(self, guild: discord.Guild) -> Dict[str, Any]:
        created = failed = skipped = 0
        records = sorted(
            self.backup.non_categories,
            key=lambda r: (TYPE_RANK.get(str(r.get("type")), 9), int(r.get("position") or 0)),
        )
        for position, record in enumerate(records, start=1):
            kind = str(record.get("type"))
            self._emit("item", phase="channels", done=position, total=len(records), name=record.get("name"))
            if kind not in ("text", "news", "voice", "stage", "forum"):
                skipped += 1
                self.log.warning("skipping unsupported channel type %r (%s)", kind, record.get("name"))
                continue

            category = None
            if record.get("category_id"):
                category = self.channel_map.get(int(record["category_id"]))
            try:
                channel = await self._create_channel(guild, record, category, kind)
            except discord.HTTPException as exc:
                failed += 1
                self.report["counters"]["channels_failed"] += 1
                self._error("channels", record.get("name", "?"), exc)
                continue
            if channel is None:
                skipped += 1
                continue

            self.channel_map[int(record["id"])] = channel
            created += 1
            await self.pacer.wait()

        self.log.info("channels: %d created, %d failed, %d skipped", created, failed, skipped)
        return {"created": created, "failed": failed, "skipped": skipped}

    async def _create_channel(
        self, guild: discord.Guild, record: dict, category: Optional[Any], kind: str
    ) -> Optional[Any]:
        name = (record.get("name") or "channel")[:100]
        kwargs: Dict[str, Any] = {"name": name, "reason": REASON}
        overwrites = self._translate_overwrites(guild, record.get("overwrites"))
        if overwrites:
            kwargs["overwrites"] = overwrites
        if category is not None:
            kwargs["category"] = category
        if record.get("position") is not None:
            kwargs["position"] = int(record["position"])

        if kind in ("text", "news"):
            if record.get("topic"):
                kwargs["topic"] = str(record["topic"])[:1024]
            if record.get("nsfw"):
                kwargs["nsfw"] = True
            if record.get("slowmode_delay"):
                kwargs["slowmode_delay"] = int(record["slowmode_delay"])
            if record.get("default_auto_archive_duration"):
                kwargs["default_auto_archive_duration"] = int(record["default_auto_archive_duration"])
            channel = await self._create_with_fallback(
                lambda kw: guild.create_text_channel(**kw), kwargs, label=f"create channel #{name}"
            )
            if kind == "news":
                try:
                    channel = await channel.edit(type=discord.ChannelType.news, reason=REASON)
                except discord.HTTPException as exc:
                    self.log.warning(
                        "#%s kept as a text channel (announcement channels need Community enabled): %s",
                        name,
                        describe_exception(exc),
                    )
            return channel

        if kind in ("voice", "stage"):
            if record.get("topic") and kind == "stage":
                kwargs["topic"] = str(record["topic"])[:1024]
            bitrate = record.get("bitrate")
            if bitrate:
                kwargs["bitrate"] = min(int(bitrate), int(getattr(guild, "bitrate_limit", bitrate) or bitrate))
            if record.get("user_limit"):
                kwargs["user_limit"] = int(record["user_limit"])
            if record.get("rtc_region"):
                kwargs["rtc_region"] = str(record["rtc_region"])
            mode = str(record.get("video_quality_mode") or "").lower()
            video_mode = getattr(discord.VideoQualityMode, mode, None) if mode else None
            if video_mode is not None:
                kwargs["video_quality_mode"] = video_mode
            factory = guild.create_stage_channel if kind == "stage" else guild.create_voice_channel
            return await self._create_with_fallback(
                lambda kw: factory(**kw), kwargs, label=f"create {kind} channel {name}"
            )

        # forum
        if record.get("topic"):
            kwargs["topic"] = str(record["topic"])[:1024]
        if record.get("nsfw"):
            kwargs["nsfw"] = True
        if record.get("slowmode_delay"):
            kwargs["slowmode_delay"] = int(record["slowmode_delay"])
        if record.get("default_thread_slowmode_delay"):
            kwargs["default_thread_slowmode_delay"] = int(record["default_thread_slowmode_delay"])
        if record.get("default_auto_archive_duration"):
            kwargs["default_auto_archive_duration"] = int(record["default_auto_archive_duration"])
        tags = self._build_forum_tags(record.get("available_tags") or [])
        if tags:
            kwargs["available_tags"] = tags
        order_name = str(record.get("default_sort_order") or "").lower()
        order = getattr(discord.ForumOrderType, order_name, None) if order_name else None
        if order is not None:
            kwargs["default_sort_order"] = order
        return await self._create_with_fallback(
            lambda kw: guild.create_forum(**kw), kwargs, label=f"create forum {name}"
        )

    async def _create_with_fallback(
        self, operation: Callable[[Dict[str, Any]], Awaitable[Any]], kwargs: Dict[str, Any], *, label: str
    ) -> Any:
        """Create with ``position`` first; drop it if Discord rejects the ordering."""
        cleaned = {key: value for key, value in kwargs.items() if value is not None}
        try:
            return await retry_async(lambda: operation(cleaned), label=label, logger=self.log)
        except discord.HTTPException as exc:
            if exc.status == 400 and "position" in cleaned:
                self.log.debug("%s: retrying without an explicit position (%s)", label, describe_exception(exc))
                retry_kwargs = {key: value for key, value in cleaned.items() if key != "position"}
                return await retry_async(lambda: operation(retry_kwargs), label=f"{label} (no position)", logger=self.log)
            raise

    def _build_forum_tags(self, records: List[dict]) -> List[Any]:
        tags: List[Any] = []
        for record in records[:MAX_FORUM_TAGS]:
            name = (record.get("name") or "").strip()[:20]
            if not name:
                continue
            emoji = record.get("emoji_name")
            try:
                tags.append(
                    discord.ForumTag(
                        name=name, moderated=bool(record.get("moderated")), emoji=emoji or None
                    )
                )
            except Exception as exc:  # noqa: BLE001 - bad emoji payload
                self.log.debug("dropping forum tag %r: %s", name, exc)
        return tags

    def _translate_overwrites(self, guild: discord.Guild, records: Optional[List[dict]]) -> Dict[Any, Any]:
        """Map saved overwrites onto the new roles/members of the target guild."""
        translated: Dict[Any, Any] = {}
        for item in records or []:
            kind = str(item.get("target_type"))
            target: Any = None
            if kind == "everyone":
                target = guild.default_role
            elif kind == "role":
                new_id = self.role_map.get(int(item.get("target_id") or 0))
                target = guild.get_role(new_id) if new_id else None
            else:
                target = guild.get_member(int(item.get("target_id") or 0))
            if target is None:
                self.report["counters"]["overwrites_skipped"] += 1
                continue
            translated[target] = discord.PermissionOverwrite.from_pair(
                discord.Permissions(int(item.get("allow") or 0)),
                discord.Permissions(int(item.get("deny") or 0)),
            )
        return translated

    # ------------------------------------------------------------------ #
    # step 4: threads
    # ------------------------------------------------------------------ #
    async def _restore_threads(self, guild: discord.Guild) -> Dict[str, Any]:
        created = failed = skipped = 0
        records = sorted(self.backup.threads, key=lambda t: str(t.get("created_at") or ""))
        for position, record in enumerate(records, start=1):
            parent_id = int(record.get("parent_channel_id") or 0)
            self._emit("item", phase="threads", done=position, total=len(records), name=record.get("name"))
            parent = self.channel_map.get(parent_id)
            if parent is None:
                skipped += 1
                continue
            try:
                thread = await self._create_thread(parent, record)
            except discord.HTTPException as exc:
                failed += 1
                self.report["counters"]["threads_failed"] += 1
                self._error("threads", record.get("name", "?"), exc)
                continue
            if thread is None:
                skipped += 1
                continue
            self.channel_map[int(record["id"])] = thread
            created += 1
            await self.pacer.wait()

        self.log.info("threads: %d created, %d failed, %d skipped", created, failed, skipped)
        return {"created": created, "failed": failed, "skipped": skipped}

    async def _create_thread(self, parent: Any, record: dict) -> Optional[Any]:
        name = (record.get("name") or "thread")[:100]
        duration = int(record.get("auto_archive_duration") or 1440)
        if duration not in VALID_ARCHIVE_DURATIONS:
            duration = 1440

        if isinstance(parent, discord.ForumChannel):
            wanted = {tag.get("name") for tag in (record.get("applied_tags") or [])}
            tags = [tag for tag in parent.available_tags if tag.name in wanted]
            kwargs: Dict[str, Any] = {
                "name": name,
                "content": "[dbk restore] thread recreated from backup",
                "auto_archive_duration": duration,
                "reason": REASON,
            }
            if tags:
                kwargs["applied_tags"] = tags
            return await retry_async(
                lambda: parent.create_thread(**kwargs), label=f"thread {name}", logger=self.log
            )

        thread_type = (
            discord.ChannelType.private_thread
            if str(record.get("type")) == "private_thread"
            else discord.ChannelType.public_thread
        )
        kwargs = {"name": name, "auto_archive_duration": duration, "reason": REASON}
        if thread_type is discord.ChannelType.private_thread:
            kwargs["type"] = discord.ChannelType.private_thread
            kwargs["invitable"] = bool(record.get("invitable"))
        if record.get("slowmode_delay"):
            kwargs["slowmode_delay"] = int(record["slowmode_delay"])
        return await retry_async(
            lambda: parent.create_thread(**kwargs), label=f"thread {name}", logger=self.log
        )

    async def _apply_thread_state(self) -> Dict[str, Any]:
        applied = 0
        for record in self.backup.threads:
            thread = self.channel_map.get(int(record["id"]))
            if not isinstance(thread, discord.Thread):
                continue
            if not (record.get("archived") or record.get("locked")):
                continue
            try:
                await thread.edit(
                    archived=bool(record.get("archived")), locked=bool(record.get("locked")), reason=REASON
                )
                applied += 1
            except discord.HTTPException:
                continue
        self.log.info("thread state: %d thread(s) re-archived", applied)
        return {"archived": applied}

    # ------------------------------------------------------------------ #
    # step 5: messages
    # ------------------------------------------------------------------ #
    async def _replay_messages(self) -> Dict[str, Any]:
        replayer = Replayer(
            self.client, self.backup, self.args, role_map=self.role_map, emoji_map=self.emoji_map
        )
        stats = await replayer.run(self.channel_map)
        self.log.info(
            "messages: %d sent, %d skipped, %d failed, %d file(s) re-uploaded",
            stats["sent"],
            stats["skipped"],
            stats["failed"],
            stats["files"],
        )
        return stats

    # ------------------------------------------------------------------ #
    def _error(self, phase: str, scope: str, exc: BaseException) -> None:
        entry = {"phase": phase, "scope": scope, "error": describe_exception(exc)}
        if len(self.report["errors"]) < 500:
            self.report["errors"].append(entry)
        self.log.debug("%s/%s: %s", phase, scope, describe_exception(exc))
