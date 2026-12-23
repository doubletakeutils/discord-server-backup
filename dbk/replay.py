"""Message replay through channel webhooks.

Bots cannot spoof authorship or timestamps, and Discord's message-create
endpoint only accepts "now", so the original UTC timestamp is prefixed into the
body and the original display name/avatar are attached to the webhook identity.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import discord

from .backupdir import BackupDir
from .util import RateLimiter, describe_exception, get_logger, retry_async, safe_filename, utc_stamp

MAX_FILES = 10
MAX_EMBEDS = 10
MAX_REACTIONS = 5

CUSTOM_EMOJI_RE = re.compile(r"<(a?):([A-Za-z0-9_~]{2,32}):(\d{1,25})>")
ROLE_MENTION_RE = re.compile(r"<@&(\d{1,25})>")
RESERVED_WEBHOOK_NAMES = {"discord", "clyde", "everyone", "here"}


class Replayer:
    def __init__(
        self,
        client: discord.Client,
        backup: BackupDir,
        args: Any,
        *,
        role_map: Optional[Dict[int, int]] = None,
        emoji_map: Optional[Dict[str, str]] = None,
    ) -> None:
        self.client = client
        self.backup = backup
        self.args = args
        self.log = get_logger("replay")
        self.role_map = role_map or {}
        self.emoji_map = emoji_map or {}
        self.delay = RateLimiter(getattr(args, "msg_delay", 0.0))
        self.on_event = getattr(args, "on_event", None)
        self._total = 0
        self._current_label = ""
        self.stats: Dict[str, Any] = {
            "channels": 0,
            "sent": 0,
            "skipped": 0,
            "failed": 0,
            "files": 0,
            "errors": [],
        }

    # ------------------------------------------------------------------ #
    def _emit(self, kind: str, **fields: Any) -> None:
        callback = self.on_event
        if callback is None:
            return
        try:
            callback({"kind": kind, **fields})
        except Exception:  # pragma: no cover - UI is out of our control
            pass

    async def run(self, channel_map: Dict[int, Any]) -> Dict[str, Any]:
        channel_ids = [int(cid) for cid in self.backup.channel_ids_with_messages() if str(cid).isdigit()]
        total = 0
        for old_id in channel_ids:
            if old_id in channel_map:
                total += len(self.backup.messages(old_id))

        self.log.info("replaying up to %d message(s) across %d channel(s)", total, len(channel_ids))
        self._total = total
        done = 0

        for old_id in channel_ids:
            target = channel_map.get(old_id)
            if target is None:
                continue
            self._current_label = self.backup.channel_label(old_id)
            messages = self.backup.messages(old_id)
            if not messages:
                continue
            try:
                await self._replay_channel(old_id, target, messages)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - never abort the whole restore
                self.log.error("replay failed for %s: %s", self.backup.channel_label(old_id), describe_exception(exc))
                self._error(self.backup.channel_label(old_id), exc)
            done += len(messages)
            self.log.info(
                "  %s: %d sent, %d skipped, %d failed (%d/%d messages processed)",
                self.backup.channel_label(old_id),
                self.stats["sent"],
                self.stats["skipped"],
                self.stats["failed"],
                done,
                total,
            )
        return self.stats

    # ------------------------------------------------------------------ #
    async def _replay_channel(self, old_id: int, target: Any, messages: List[dict]) -> None:
        if isinstance(target, discord.Thread) and target.type is discord.ChannelType.private_thread:
            self.log.warning(
                "skipping %s: private threads do not accept webhooks", self.backup.channel_label(old_id)
            )
            self.stats["skipped"] += len(messages)
            return

        webhooks, thread_kwargs = await self._create_webhooks(target)
        if not webhooks:
            self.log.warning("no webhook available in %s - skipping", self.backup.channel_label(old_id))
            self.stats["skipped"] += len(messages)
            return

        self.stats["channels"] += 1
        try:
            cursor = 0
            for message in messages:
                if not self._should_replay(message):
                    self.stats["skipped"] += 1
                    continue
                webhook = webhooks[cursor % len(webhooks)]
                cursor += 1
                await self._send(webhook, thread_kwargs, message)
                await self.delay.wait()
        finally:
            if not getattr(self.args, "keep_webhooks", False):
                await self._drop_webhooks(webhooks)

    # ------------------------------------------------------------------ #
    async def _create_webhooks(self, target: Any) -> Tuple[List[discord.Webhook], Dict[str, Any]]:
        """Webhooks live on the parent channel; ``thread=`` routes into threads."""
        thread_kwargs: Dict[str, Any] = {}
        host = target
        if isinstance(target, discord.Thread):
            host = target.parent or target.guild.get_channel(target.parent_id)
            thread_kwargs["thread"] = target
        if host is None:  # pragma: no cover - orphaned thread
            return [], thread_kwargs

        wanted = max(1, int(getattr(self.args, "webhooks_per_channel", 1)))
        webhooks: List[discord.Webhook] = []
        for index in range(wanted):
            name = f"dbk-replay-{index + 1}"
            try:
                webhook = await retry_async(
                    lambda name=name: host.create_webhook(name=name, reason="dbk restore: message replay"),
                    label=f"create webhook in {getattr(host, 'name', host.id)}",
                    logger=self.log,
                    attempts=4,
                )
                webhooks.append(webhook)
            except discord.HTTPException as exc:
                self.log.warning("could not create a webhook in #%s: %s", getattr(host, "name", host.id), describe_exception(exc))
                break
        return webhooks, thread_kwargs

    async def _drop_webhooks(self, webhooks: Iterable[discord.Webhook]) -> None:
        for webhook in webhooks:
            try:
                await webhook.delete(reason="dbk restore finished")
            except discord.HTTPException:
                continue

    # ------------------------------------------------------------------ #
    def _should_replay(self, message: dict) -> bool:
        if getattr(self.args, "replay_system", False):
            return True
        if message.get("is_replayable"):
            return True
        return bool(message.get("content") or message.get("attachments") or message.get("embeds"))

    async def _send(self, webhook: discord.Webhook, thread_kwargs: Dict[str, Any], message: dict) -> None:
        file_specs, omissions, overflow = self._files(message)
        embeds = self._embeds(message)
        author = message.get("author") or {}
        body = self._content(message, omissions, overflow)

        if not body and not file_specs and not embeds:
            self.stats["skipped"] += 1
            return

        payload: Dict[str, Any] = {
            "content": body or None,
            "username": self._username(author),
            "avatar_url": author.get("avatar_url") or None,
            "allowed_mentions": discord.AllowedMentions.none(),
            "wait": bool(getattr(self.args, "replay_reactions", False)),
        }
        if embeds:
            payload["embeds"] = embeds
        payload.update(thread_kwargs)

        label = f"replay message {message.get('id')}"
        try:
            sent = await retry_async(
                lambda: self._dispatch(webhook, payload, file_specs, label),
                label=label,
                logger=self.log,
                attempts=4,
            )
        except discord.HTTPException as exc:
            if file_specs and self._looks_like_too_large(exc):
                self.log.debug("%s: attachment too large for Discord, retrying without files", label)
                payload["content"] = (body + "\n[attachment(s) omitted: exceeds Discord upload limit]").strip()
                try:
                    sent = await retry_async(
                        lambda: self._dispatch(webhook, payload, [], label),
                        label=f"{label} (no files)",
                        logger=self.log,
                        attempts=3,
                    )
                except discord.HTTPException as retry_exc:
                    self.stats["failed"] += 1
                    self._error(label, retry_exc)
                    return
            else:
                self.stats["failed"] += 1
                self._error(label, exc)
                return

        self.stats["sent"] += 1
        self.stats["files"] += len(file_specs)
        if self.stats["sent"] <= 3 or self.stats["sent"] % 10 == 0:
            self._emit(
                "item",
                phase="messages",
                done=self.stats["sent"],
                total=self._total,
                name=self._current_label,
            )
        if getattr(self.args, "replay_reactions", False) and sent is not None:
            await self._apply_reactions(sent, message)

    async def _dispatch(
        self,
        webhook: discord.Webhook,
        payload: Dict[str, Any],
        file_specs: List[Tuple[Path, str, bool]],
        label: str,
    ) -> Any:
        """Build fresh ``discord.File`` handles per attempt so retries stay valid."""
        files: List[discord.File] = []
        for path, filename, spoiler in file_specs:
            try:
                files.append(discord.File(str(path), filename=filename, spoiler=spoiler))
            except OSError as exc:  # pragma: no cover - file vanished mid-replay
                self.log.debug("%s: cannot reopen %s (%s)", label, path, exc)
        return await webhook.send(**payload, **({"files": files} if files else {}))

    async def _apply_reactions(self, sent: discord.WebhookMessage, message: dict) -> None:
        for reaction in (message.get("reactions") or [])[:MAX_REACTIONS]:
            emoji = reaction.get("emoji") or {}
            value: Any = None
            if emoji.get("id"):
                mapped = self.emoji_map.get(str(emoji["id"]))
                if mapped:
                    value = discord.PartialEmoji(
                        name=emoji.get("name") or "emoji",
                        id=int(mapped),
                        animated=bool(emoji.get("animated")),
                    )
            elif emoji.get("name"):
                value = emoji["name"]
            if value is None:
                continue
            try:
                await sent.add_reaction(value)
            except discord.HTTPException:
                continue

    # ------------------------------------------------------------------ #
    # content assembly
    # ------------------------------------------------------------------ #
    def _files(self, message: dict) -> Tuple[List[Tuple[Path, str, bool]], List[str], int]:
        available: List[Tuple[dict, Path]] = []
        omissions: List[str] = []
        for attachment in message.get("attachments") or []:
            path = self.backup.media_path(attachment.get("local_path"))
            if path is None:
                omissions.append(attachment.get("filename") or "attachment")
                continue
            available.append((attachment, path))

        specs: List[Tuple[Path, str, bool]] = [
            (
                path,
                safe_filename(attachment.get("filename") or path.name),
                bool(attachment.get("spoiler")),
            )
            for attachment, path in available[:MAX_FILES]
        ]
        return specs, omissions, max(0, len(available) - MAX_FILES)

    def _embeds(self, message: dict) -> List[discord.Embed]:
        embeds: List[discord.Embed] = []
        for raw in (message.get("embeds") or [])[:MAX_EMBEDS]:
            try:
                embeds.append(discord.Embed.from_dict(raw))
            except Exception as exc:  # noqa: BLE001 - malformed embed payloads happen
                self.log.debug("dropping unparsable embed: %s", exc)
        return embeds

    def _content(self, message: dict, omissions: List[str], overflow: int) -> str:
        parts: List[str] = []
        if not getattr(self.args, "no_timestamps", False):
            parts.append(f"[{utc_stamp(message.get('timestamp'))}]")
        body = self._rewrite_mentions(message.get("content") or "")
        if not body and (message.get("attachments") or message.get("embeds")):
            body = "[attachment]" if message.get("attachments") else "[embed]"
        if body:
            parts.append(body)
        text = " ".join(parts).strip()
        if omissions:
            listed = ", ".join(omissions[:5])
            text = f"{text}\n[not restored: {listed}]".strip()
        if overflow:
            text = f"{text}\n[+{overflow} more attachment(s) not restored]".strip()
        return text

    def _rewrite_mentions(self, text: str) -> str:
        if not text:
            return text

        def emoji_sub(match: re.Match) -> str:
            animated, name, emoji_id = match.group(1), match.group(2), match.group(3)
            mapped = self.emoji_map.get(emoji_id)
            if mapped:
                return f"<{animated}:{name}:{mapped}>"
            return f":{name}:"

        def role_sub(match: re.Match) -> str:
            role_id = match.group(1)
            mapped = self.role_map.get(int(role_id))
            if mapped:
                return f"<@&{mapped}>"
            name = self.backup.role_name(role_id) or "role"
            return f"@{name}"

        text = CUSTOM_EMOJI_RE.sub(emoji_sub, text)
        text = ROLE_MENTION_RE.sub(role_sub, text)
        return text

    def _username(self, author: dict) -> str:
        for key in ("display_name", "global_name", "username"):
            value = (author.get(key) or "").strip()
            if value:
                break
        else:
            value = "unknown-user"
        value = value[:80]
        if value.lower() in RESERVED_WEBHOOK_NAMES:
            value = f"{value}-user"
        return value

    # ------------------------------------------------------------------ #
    @staticmethod
    def _looks_like_too_large(exc: discord.HTTPException) -> bool:
        return exc.status in (400, 413) or getattr(exc, "code", None) in (40005, 40006)

    def _error(self, label: str, exc: BaseException) -> None:
        entry = {"scope": label, "error": describe_exception(exc)}
        if len(self.stats["errors"]) < 200:
            self.stats["errors"].append(entry)
