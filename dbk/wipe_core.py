"""Server wipe engine — selectively delete content from a Discord server.

Modes:
  content   — delete all messages, keep channels/roles/emojis/members
  channels  — delete all messages + channels/categories, keep roles/emojis
  full      — delete messages, channels, roles (except @everyone/bot), emojis,
              stickers, webhooks. Keeps server shell and members.
  custom    — caller specifies exactly what to delete

Safety guarantees:
  - Dry-run mode shows plan without touching anything
  - Never deletes @everyone role, bot's own role, or server owner
  - Rate-limit aware with configurable pacing
  - Every deletion is logged
  - Requires typed server name confirmation (enforced by caller)
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

import discord

from .util import RateLimiter, describe_exception, get_logger

log = get_logger("wipe")

WIPE_MODES = ("content", "channels", "full", "custom")

# What each mode deletes
MODE_DELETES: Dict[str, Set[str]] = {
    "content": {"messages"},
    "channels": {"messages", "channels", "categories"},
    "full": {"messages", "channels", "categories", "roles", "emojis", "stickers", "webhooks"},
    "custom": set(),  # caller fills this in
}

# Things we NEVER delete regardless of mode
PROTECTED = {"everyone_role", "bot_role", "owner", "guild"}


class WipeError(RuntimeError):
    """Fatal problem during wipe."""


class WipeAborted(RuntimeError):
    """User aborted the wipe."""


@dataclass
class WipePlan:
    """What will be deleted — produced by dry-run, executed by run()."""

    mode: str = "content"
    guild_name: str = ""
    guild_id: str = ""
    messages_channels: List[str] = field(default_factory=list)  # channel names
    channels: List[str] = field(default_factory=list)           # channel names
    categories: List[str] = field(default_factory=list)         # category names
    roles: List[str] = field(default_factory=list)              # role names
    emojis: List[str] = field(default_factory=list)             # emoji names
    stickers: List[str] = field(default_factory=list)           # sticker names
    webhooks: List[str] = field(default_factory=list)           # webhook names
    protected_roles: List[str] = field(default_factory=list)    # roles we won't touch

    @property
    def total_items(self) -> int:
        return (len(self.messages_channels) + len(self.channels) + len(self.categories)
                + len(self.roles) + len(self.emojis) + len(self.stickers) + len(self.webhooks))

    def summary(self) -> str:
        lines = [f"Wipe plan for '{self.guild_name}' (mode: {self.mode})", ""]
        if self.messages_channels:
            lines.append(f"  Messages in {len(self.messages_channels)} channel(s):")
            for name in self.messages_channels[:10]:
                lines.append(f"    #{name}")
            if len(self.messages_channels) > 10:
                lines.append(f"    ... and {len(self.messages_channels) - 10} more")
        if self.channels:
            lines.append(f"  Channels ({len(self.channels)}):")
            for name in self.channels[:10]:
                lines.append(f"    #{name}")
            if len(self.channels) > 10:
                lines.append(f"    ... and {len(self.channels) - 10} more")
        if self.categories:
            lines.append(f"  Categories ({len(self.categories)}): {', '.join(self.categories[:5])}")
        if self.roles:
            lines.append(f"  Roles ({len(self.roles)}): {', '.join(self.roles[:5])}")
        if self.emojis:
            lines.append(f"  Emojis ({len(self.emojis)})")
        if self.stickers:
            lines.append(f"  Stickers ({len(self.stickers)})")
        if self.webhooks:
            lines.append(f"  Webhooks ({len(self.webhooks)})")
        if self.protected_roles:
            lines.append(f"  Protected (won't delete): {', '.join(self.protected_roles)}")
        lines.append(f"\n  Total items to delete: {self.total_items}")
        return "\n".join(lines)


@dataclass
class WipeResult:
    """What actually happened during the wipe."""

    mode: str = ""
    guild_name: str = ""
    deleted_messages_channels: int = 0
    deleted_channels: int = 0
    deleted_categories: int = 0
    deleted_roles: int = 0
    deleted_emojis: int = 0
    deleted_stickers: int = 0
    deleted_webhooks: int = 0
    errors: List[Dict[str, str]] = field(default_factory=list)
    dry_run: bool = False

    @property
    def total_deleted(self) -> int:
        return (self.deleted_messages_channels + self.deleted_channels + self.deleted_categories
                + self.deleted_roles + self.deleted_emojis + self.deleted_stickers
                + self.deleted_webhooks)

    def summary(self) -> str:
        prefix = "[DRY RUN] " if self.dry_run else ""
        lines = [f"{prefix}Wipe {'plan' if self.dry_run else 'result'} for '{self.guild_name}'", ""]
        if self.deleted_messages_channels:
            lines.append(f"  Messages cleared in {self.deleted_messages_channels} channel(s)")
        if self.deleted_channels:
            lines.append(f"  Channels deleted: {self.deleted_channels}")
        if self.deleted_categories:
            lines.append(f"  Categories deleted: {self.deleted_categories}")
        if self.deleted_roles:
            lines.append(f"  Roles deleted: {self.deleted_roles}")
        if self.deleted_emojis:
            lines.append(f"  Emojis deleted: {self.deleted_emojis}")
        if self.deleted_stickers:
            lines.append(f"  Stickers deleted: {self.deleted_stickers}")
        if self.deleted_webhooks:
            lines.append(f"  Webhooks deleted: {self.deleted_webhooks}")
        if self.errors:
            lines.append(f"  Errors: {len(self.errors)}")
            for err in self.errors[:5]:
                lines.append(f"    {err.get('item', '?')}: {err.get('error', '?')}")
        lines.append(f"\n  Total: {self.total_deleted} items")
        return "\n".join(lines)


class WipeRunner:
    """Executes a server wipe with safety guards and rate-limit pacing."""

    def __init__(
        self,
        client: discord.Client,
        guild_id: int,
        *,
        mode: str = "content",
        custom_deletes: Optional[Set[str]] = None,
        dry_run: bool = False,
        page_delay: float = 0.5,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.client = client
        self.guild_id = guild_id
        self.mode = mode if mode in WIPE_MODES else "content"
        self.deletes = set(MODE_DELETES.get(self.mode, set()))
        if self.mode == "custom" and custom_deletes:
            self.deletes = custom_deletes
        self.dry_run = dry_run
        self.pacer = RateLimiter(page_delay)
        self.confirm_fn = confirm_fn
        self.on_event = on_event or (lambda e: None)
        self.result = WipeResult(mode=self.mode, dry_run=dry_run)

    def _emit(self, event: Dict[str, Any]) -> None:
        try:
            self.on_event(event)
        except Exception:
            pass

    async def run(self) -> WipeResult:
        """Execute the wipe. Returns a WipeResult."""
        guild = self.client.get_guild(self.guild_id)
        if guild is None:
            try:
                guild = await self.client.fetch_guild(self.guild_id)
            except Exception as exc:
                raise WipeError(f"cannot access guild {self.guild_id}: {exc}") from exc

        self.result.guild_name = guild.name
        log.info("wipe mode=%s guild=%s (%d) dry_run=%s", self.mode, guild.name, guild.id, self.dry_run)
        self._emit({"kind": "wipe_start", "guild": guild.name, "mode": self.mode, "dry_run": self.dry_run})

        # Build the plan first
        plan = await self._build_plan(guild)
        self._emit({"kind": "wipe_plan", "plan": plan.summary()})

        if self.dry_run:
            log.info("dry run — no changes made")
            self._emit({"kind": "wipe_done", "result": self.result})
            return self.result

        # Confirmation gate
        if self.confirm_fn is not None:
            confirmed = self.confirm_fn(guild.name)
            if not confirmed:
                raise WipeAborted("server name did not match — wipe cancelled")

        # Execute deletions in dependency order
        if "messages" in self.deletes:
            await self._wipe_messages(guild, plan)
        if "webhooks" in self.deletes:
            await self._wipe_webhooks(guild, plan)
        if "channels" in self.deletes:
            await self._wipe_channels(guild, plan)
        if "categories" in self.deletes:
            await self._wipe_categories(guild, plan)
        if "emojis" in self.deletes:
            await self._wipe_emojis(guild, plan)
        if "stickers" in self.deletes:
            await self._wipe_stickers(guild, plan)
        if "roles" in self.deletes:
            await self._wipe_roles(guild, plan)

        log.info("wipe complete: %d items deleted, %d errors", self.result.total_deleted, len(self.result.errors))
        self._emit({"kind": "wipe_done", "result": self.result})
        return self.result

    # ------------------------------------------------------------------ #
    # plan building
    # ------------------------------------------------------------------ #
    async def _build_plan(self, guild: discord.Guild) -> WipePlan:
        plan = WipePlan(mode=self.mode, guild_name=guild.name, guild_id=str(guild.id))
        bot_id = self.client.user.id if self.client.user else 0

        if "messages" in self.deletes:
            for ch in guild.text_channels:
                plan.messages_channels.append(ch.name)
            for thread in guild.threads:
                plan.messages_channels.append(f"{thread.name} (thread)")

        if "channels" in self.deletes:
            for ch in guild.channels:
                if isinstance(ch, discord.CategoryChannel):
                    continue
                plan.channels.append(ch.name)

        if "categories" in self.deletes:
            for cat in guild.categories:
                plan.categories.append(cat.name)

        if "roles" in self.deletes:
            for role in guild.roles:
                if role.is_default():
                    plan.protected_roles.append("@everyone")
                    continue
                if role.id == bot_id:
                    plan.protected_roles.append(f"{role.name} (bot)")
                    continue
                if role.managed:
                    plan.protected_roles.append(f"{role.name} (managed)")
                    continue
                if role >= guild.me.top_role:
                    plan.protected_roles.append(f"{role.name} (above bot)")
                    continue
                plan.roles.append(role.name)

        if "emojis" in self.deletes:
            for emoji in guild.emojis:
                plan.emojis.append(emoji.name)

        if "stickers" in self.deletes:
            for sticker in guild.stickers:
                plan.stickers.append(sticker.name)

        if "webhooks" in self.deletes:
            for ch in guild.text_channels:
                try:
                    hooks = await ch.webhooks()
                    for hook in hooks:
                        plan.webhooks.append(f"{hook.name} (#{ch.name})")
                except discord.Forbidden:
                    pass

        return plan

    # ------------------------------------------------------------------ #
    # deletion phases
    # ------------------------------------------------------------------ #
    async def _wipe_messages(self, guild: discord.Guild, plan: WipePlan) -> None:
        channels = list(guild.text_channels)
        total = len(channels)
        for i, ch in enumerate(channels):
            self._emit({"kind": "wipe_phase", "phase": "messages", "index": i + 1, "total": total, "label": ch.name})
            try:
                await self.pacer.wait()
                deleted = await ch.purge(limit=None, bulk=True)
                self.result.deleted_messages_channels += 1
                log.info("purged %d messages from #%s", len(deleted), ch.name)
            except discord.Forbidden:
                self.result.errors.append({"item": f"#{ch.name}", "error": "missing permissions"})
            except Exception as exc:
                self.result.errors.append({"item": f"#{ch.name}", "error": describe_exception(exc)})

    async def _wipe_webhooks(self, guild: discord.Guild, plan: WipePlan) -> None:
        for ch in guild.text_channels:
            try:
                await self.pacer.wait()
                hooks = await ch.webhooks()
                for hook in hooks:
                    try:
                        await hook.delete()
                        self.result.deleted_webhooks += 1
                        log.info("deleted webhook %s from #%s", hook.name, ch.name)
                    except Exception as exc:
                        self.result.errors.append({"item": f"webhook {hook.name}", "error": describe_exception(exc)})
            except discord.Forbidden:
                pass

    async def _wipe_channels(self, guild: discord.Guild, plan: WipePlan) -> None:
        channels = [ch for ch in guild.channels if not isinstance(ch, discord.CategoryChannel)]
        total = len(channels)
        for i, ch in enumerate(channels):
            self._emit({"kind": "wipe_phase", "phase": "channels", "index": i + 1, "total": total, "label": ch.name})
            try:
                await self.pacer.wait()
                await ch.delete()
                self.result.deleted_channels += 1
                log.info("deleted channel #%s", ch.name)
            except discord.Forbidden:
                self.result.errors.append({"item": f"#{ch.name}", "error": "missing permissions"})
            except Exception as exc:
                self.result.errors.append({"item": f"#{ch.name}", "error": describe_exception(exc)})

    async def _wipe_categories(self, guild: discord.Guild, plan: WipePlan) -> None:
        for cat in guild.categories:
            try:
                await self.pacer.wait()
                await cat.delete()
                self.result.deleted_categories += 1
                log.info("deleted category %s", cat.name)
            except Exception as exc:
                self.result.errors.append({"item": f"category {cat.name}", "error": describe_exception(exc)})

    async def _wipe_emojis(self, guild: discord.Guild, plan: WipePlan) -> None:
        for emoji in guild.emojis:
            try:
                await self.pacer.wait()
                await emoji.delete()
                self.result.deleted_emojis += 1
                log.info("deleted emoji :%s:", emoji.name)
            except Exception as exc:
                self.result.errors.append({"item": f"emoji {emoji.name}", "error": describe_exception(exc)})

    async def _wipe_stickers(self, guild: discord.Guild, plan: WipePlan) -> None:
        for sticker in guild.stickers:
            try:
                await self.pacer.wait()
                await sticker.delete()
                self.result.deleted_stickers += 1
                log.info("deleted sticker %s", sticker.name)
            except Exception as exc:
                self.result.errors.append({"item": f"sticker {sticker.name}", "error": describe_exception(exc)})

    async def _wipe_roles(self, guild: discord.Guild, plan: WipePlan) -> None:
        bot_top = guild.me.top_role
        # Delete bottom-up to avoid hierarchy issues
        roles = sorted(
            [r for r in guild.roles if not r.is_default() and not r.managed and r < bot_top],
            key=lambda r: r.position,
        )
        total = len(roles)
        for i, role in enumerate(roles):
            self._emit({"kind": "wipe_phase", "phase": "roles", "index": i + 1, "total": total, "label": role.name})
            try:
                await self.pacer.wait()
                await role.delete()
                self.result.deleted_roles += 1
                log.info("deleted role %s", role.name)
            except discord.Forbidden:
                self.result.errors.append({"item": f"role {role.name}", "error": "above bot or missing permissions"})
            except Exception as exc:
                self.result.errors.append({"item": f"role {role.name}", "error": describe_exception(exc)})
