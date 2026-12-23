"""Compare two Discord server snapshots — backups, live servers, or mixed.

Four modes:
  A. Diff two backup folders          (offline, no token needed)
  B. Verify a restore                 (backup vs. live target server)
  C. Backup vs. live server           (drift detection)
  D. Compare two live servers         (side-by-side structure)

The engine normalizes both sides into :class:`ServerSnapshot` — a flat,
ID-keyed representation — then diffs each category (roles, channels, threads,
members, emojis, stickers, messages) and produces a :class:`CompareReport`.

Reports render as plain text (CLI), JSON (programmatic), or HTML (browser).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .backupdir import BackupDir, BackupReadError
from .util import get_logger, now_iso

# Fields compared for each entity type. Fields not listed are ignored.
ROLE_COMPARE_FIELDS = ("name", "color", "hoist", "mentionable", "position", "permissions")
CHANNEL_COMPARE_FIELDS = ("name", "type", "topic", "nsfw", "slowmode_delay", "bitrate", "user_limit", "category_id", "position")
THREAD_COMPARE_FIELDS = ("name", "archived", "locked", "slowmode_delay", "parent_channel_id")
MEMBER_COMPARE_FIELDS = ("username", "nickname", "display_name", "bot", "role_ids")
EMOJI_COMPARE_FIELDS = ("name", "animated", "available")
STICKER_COMPARE_FIELDS = ("name", "format", "tags")

log = get_logger("compare")

MODE_DESCRIPTIONS = {
    "A": "Diff two backups — what changed between two points in time",
    "B": "Verify a restore — backup vs. live target server",
    "C": "Backup vs. live — how far the server has drifted",
    "D": "Two live servers — side-by-side structure comparison",
}


# --------------------------------------------------------------------------- #
# snapshot — normalized view of one server, from backup or live
# --------------------------------------------------------------------------- #
@dataclass
class ServerSnapshot:
    """Normalized, ID-keyed view of one Discord server at a point in time."""

    label: str = ""           # human-readable source label (e.g. backup folder name)
    guild_id: str = ""
    guild_name: str = ""
    source_type: str = ""     # "backup" | "live"
    source_detail: str = ""   # path or "live"
    captured_at: str = ""

    roles: Dict[str, dict] = field(default_factory=dict)       # id -> record
    channels: Dict[str, dict] = field(default_factory=dict)    # id -> record
    threads: Dict[str, dict] = field(default_factory=dict)     # id -> record
    members: Dict[str, dict] = field(default_factory=dict)     # id -> record
    emojis: Dict[str, dict] = field(default_factory=dict)      # id -> record
    stickers: Dict[str, dict] = field(default_factory=dict)    # id -> record
    messages: Dict[str, List[dict]] = field(default_factory=dict)  # channel_id -> [msg]

    # -- derived ---------------------------------------------------------- #
    @property
    def message_count(self) -> int:
        return sum(len(msgs) for msgs in self.messages.values())

    @property
    def channel_message_counts(self) -> Dict[str, int]:
        return {cid: len(msgs) for cid, msgs in self.messages.items()}

    def channel_name(self, channel_id: str) -> str:
        ch = self.channels.get(channel_id)
        if ch:
            return f"#{ch.get('name', channel_id)}"
        th = self.threads.get(channel_id)
        if th:
            parent = th.get("parent_channel_name") or ""
            name = th.get("name") or channel_id
            return f"#{parent}/{name}" if parent else f"#{name}"
        return channel_id


# --------------------------------------------------------------------------- #
# loading — from backup folder
# --------------------------------------------------------------------------- #
def snapshot_from_backup(path: Path) -> ServerSnapshot:
    """Load a backup folder into a ServerSnapshot. No discord import needed."""
    path = Path(path).expanduser()
    backup = BackupDir(path)

    snap = ServerSnapshot(
        label=path.name,
        guild_id=backup.guild_id or "",
        guild_name=backup.guild_name,
        source_type="backup",
        source_detail=str(path),
        captured_at=str(backup.manifest.get("created_at") or ""),
    )

    for role in backup.roles:
        rid = str(role.get("id", ""))
        if rid:
            snap.roles[rid] = role

    for channel in backup.channels:
        cid = str(channel.get("id", ""))
        if cid:
            snap.channels[cid] = channel

    for thread in backup.threads:
        tid = str(thread.get("id", ""))
        if tid:
            snap.threads[tid] = thread

    for member in backup.members:
        mid = str(member.get("id", ""))
        if mid:
            snap.members[mid] = member

    for emoji in backup.emojis:
        eid = str(emoji.get("id", ""))
        if eid:
            snap.emojis[eid] = emoji

    for sticker in backup.stickers:
        sid = str(sticker.get("id", ""))
        if sid:
            snap.stickers[sid] = sticker

    for channel_id in backup.channel_ids_with_messages():
        snap.messages[channel_id] = backup.messages(channel_id)

    log.info("loaded backup snapshot: %s (%d roles, %d channels, %d members, %d messages)",
             snap.label, len(snap.roles), len(snap.channels), len(snap.members), snap.message_count)
    return snap


# --------------------------------------------------------------------------- #
# loading — from live server (requires discord.py + token)
# --------------------------------------------------------------------------- #
async def snapshot_from_live(client: Any, guild_id: int, *, include_messages: bool = False,
                              message_limit: int = 0) -> ServerSnapshot:
    """Fetch a live server's state into a ServerSnapshot via discord.py.

    ``include_messages`` scrapes message history (slow on large servers).
    ``message_limit`` caps per-channel messages (0 = everything).
    """
    import discord
    from . import serialize

    guild = client.get_guild(guild_id)
    if guild is None:
        try:
            guild = await client.fetch_guild(guild_id)
        except Exception as exc:
            raise CompareError(f"cannot access guild {guild_id}: {exc}") from exc

    snap = ServerSnapshot(
        label=f"{guild.name} (live)",
        guild_id=str(guild.id),
        guild_name=guild.name,
        source_type="live",
        source_detail="live",
        captured_at=now_iso(),
    )

    # Roles
    for role in guild.roles:
        snap.roles[str(role.id)] = serialize.role_to_dict(role)

    # Channels (categories + text/voice/forum/stage)
    for channel in guild.channels:
        snap.channels[str(channel.id)] = serialize.channel_to_dict(channel, guild)

    # Threads (active + archived)
    for thread in guild.threads:
        snap.threads[str(thread.id)] = serialize.thread_to_dict(thread)

    # Members
    async for member in guild.fetch_members(limit=None):
        snap.members[str(member.id)] = serialize.member_to_dict(member)

    # Emojis + stickers
    for emoji in guild.emojis:
        snap.emojis[str(emoji.id)] = serialize.emoji_to_dict(emoji)
    for sticker in guild.stickers:
        snap.stickers[str(sticker.id)] = serialize.sticker_to_dict(sticker)

    # Messages (optional — slow on large servers)
    if include_messages:
        text_channels = [
            ch for ch in guild.text_channels
            if isinstance(ch, (discord.TextChannel, discord.ForumChannel))
        ]
        for channel in text_channels:
            try:
                msgs = []
                async for msg in channel.history(limit=message_limit or None, oldest_first=True):
                    msgs.append(serialize.message_to_dict(msg))
                if msgs:
                    snap.messages[str(channel.id)] = msgs
            except discord.Forbidden:
                log.warning("no access to #%s — skipping messages", channel.name)
            except Exception as exc:
                log.warning("failed to read #%s: %s", channel.name, exc)

    log.info("loaded live snapshot: %s (%d roles, %d channels, %d members, %d messages)",
             snap.guild_name, len(snap.roles), len(snap.channels), len(snap.members), snap.message_count)
    return snap


# --------------------------------------------------------------------------- #
# diff engine
# --------------------------------------------------------------------------- #
class CompareError(RuntimeError):
    """Fatal problem during comparison."""


@dataclass
class EntityDiff:
    """Diff result for one category (roles, channels, etc.)."""

    category: str
    added: List[dict] = field(default_factory=list)     # in B, not in A
    removed: List[dict] = field(default_factory=list)   # in A, not in B
    changed: List[dict] = field(default_factory=list)   # in both, fields differ
    unchanged_count: int = 0

    @property
    def total_changes(self) -> int:
        return len(self.added) + len(self.removed) + len(self.changed)


@dataclass
class MessageDiff:
    """Diff result for messages in one channel."""

    channel_id: str
    channel_name: str
    added_count: int = 0       # messages in B not in A
    removed_count: int = 0     # messages in A not in B
    added_samples: List[dict] = field(default_factory=list)
    removed_samples: List[dict] = field(default_factory=list)


@dataclass
class CompareReport:
    """Full comparison result between two snapshots."""

    mode: str = ""             # "A" | "B" | "C" | "D"
    mode_description: str = ""
    side_a: ServerSnapshot = field(default_factory=ServerSnapshot)
    side_b: ServerSnapshot = field(default_factory=ServerSnapshot)
    compared_at: str = ""

    roles: EntityDiff = field(default_factory=lambda: EntityDiff("roles"))
    channels: EntityDiff = field(default_factory=lambda: EntityDiff("channels"))
    threads: EntityDiff = field(default_factory=lambda: EntityDiff("threads"))
    members: EntityDiff = field(default_factory=lambda: EntityDiff("members"))
    emojis: EntityDiff = field(default_factory=lambda: EntityDiff("emojis"))
    stickers: EntityDiff = field(default_factory=lambda: EntityDiff("stickers"))
    messages: List[MessageDiff] = field(default_factory=list)

    guild_name_changed: bool = False
    guild_name_a: str = ""
    guild_name_b: str = ""

    @property
    def has_changes(self) -> bool:
        return any([
            self.roles.total_changes,
            self.channels.total_changes,
            self.threads.total_changes,
            self.members.total_changes,
            self.emojis.total_changes,
            self.stickers.total_changes,
            any(m.added_count or m.removed_count for m in self.messages),
            self.guild_name_changed,
        ])

    @property
    def total_entity_changes(self) -> int:
        return sum([
            self.roles.total_changes,
            self.channels.total_changes,
            self.threads.total_changes,
            self.members.total_changes,
            self.emojis.total_changes,
            self.stickers.total_changes,
        ])

    @property
    def total_message_changes(self) -> int:
        return sum(m.added_count + m.removed_count for m in self.messages)


def _diff_entities(
    category: str,
    a: Dict[str, dict],
    b: Dict[str, dict],
    compare_fields: Tuple[str, ...],
    *,
    name_key: str = "name",
) -> EntityDiff:
    """Diff two ID-keyed dicts field by field."""
    result = EntityDiff(category=category)
    ids_a = set(a.keys())
    ids_b = set(b.keys())

    # Added (in B, not in A)
    for rid in sorted(ids_b - ids_a):
        record = dict(b[rid])
        record["_diff_status"] = "added"
        result.added.append(record)

    # Removed (in A, not in B)
    for rid in sorted(ids_a - ids_b):
        record = dict(a[rid])
        record["_diff_status"] = "removed"
        result.removed.append(record)

    # Changed (in both, fields differ)
    for rid in sorted(ids_a & ids_b):
        rec_a = a[rid]
        rec_b = b[rid]
        changes = {}
        for fname in compare_fields:
            val_a = rec_a.get(fname)
            val_b = rec_b.get(fname)
            # Normalize lists for comparison (e.g. role_ids)
            if isinstance(val_a, list) and isinstance(val_b, list):
                if sorted(str(v) for v in val_a) != sorted(str(v) for v in val_b):
                    changes[fname] = {"a": val_a, "b": val_b}
            elif val_a != val_b:
                changes[fname] = {"a": val_a, "b": val_b}
        if changes:
            entry = {
                "id": rid,
                "name": rec_b.get(name_key) or rec_a.get(name_key) or rid,
                "changes": changes,
                "_diff_status": "changed",
            }
            result.changed.append(entry)
        else:
            result.unchanged_count += 1

    return result


def _diff_messages(
    a: Dict[str, List[dict]],
    b: Dict[str, List[dict]],
    snap_a: ServerSnapshot,
    snap_b: ServerSnapshot,
    *,
    sample_limit: int = 5,
) -> List[MessageDiff]:
    """Diff messages per channel. Matches by message ID."""
    results: List[MessageDiff] = []
    all_channel_ids = set(a.keys()) | set(b.keys())

    for cid in sorted(all_channel_ids, key=lambda x: int(x) if x.isdigit() else 0):
        msgs_a = {str(m.get("id")): m for m in a.get(cid, []) if m.get("id")}
        msgs_b = {str(m.get("id")): m for m in b.get(cid, []) if m.get("id")}

        ids_a = set(msgs_a.keys())
        ids_b = set(msgs_b.keys())

        added_ids = ids_b - ids_a
        removed_ids = ids_a - ids_b

        if not added_ids and not removed_ids:
            continue

        # Channel name: prefer B's name, fall back to A's
        channel_name = snap_b.channel_name(cid) if cid in snap_b.channels or cid in snap_b.threads else snap_a.channel_name(cid)

        diff = MessageDiff(
            channel_id=cid,
            channel_name=channel_name,
            added_count=len(added_ids),
            removed_count=len(removed_ids),
        )

        # Sample added messages (newest first)
        for mid in sorted(added_ids, key=lambda x: int(x) if x.isdigit() else 0, reverse=True)[:sample_limit]:
            m = msgs_b[mid]
            diff.added_samples.append({
                "id": mid,
                "author": (m.get("author") or {}).get("display_name") or (m.get("author") or {}).get("username") or "?",
                "content": (m.get("content") or "")[:120],
                "timestamp": m.get("timestamp") or "",
            })

        # Sample removed messages (newest first)
        for mid in sorted(removed_ids, key=lambda x: int(x) if x.isdigit() else 0, reverse=True)[:sample_limit]:
            m = msgs_a[mid]
            diff.removed_samples.append({
                "id": mid,
                "author": (m.get("author") or {}).get("display_name") or (m.get("author") or {}).get("username") or "?",
                "content": (m.get("content") or "")[:120],
                "timestamp": m.get("timestamp") or "",
            })

        results.append(diff)

    return results


def diff_snapshots(
    a: ServerSnapshot,
    b: ServerSnapshot,
    *,
    mode: str = "A",
    mode_description: str = "",
    include_messages: bool = True,
    message_sample_limit: int = 5,
) -> CompareReport:
    """Compare two snapshots and produce a full report.

    Side A is the "baseline" (e.g. older backup), side B is the "target"
    (e.g. newer backup or live server). "Added" means present in B but not A.
    """
    report = CompareReport(
        mode=mode,
        mode_description=mode_description,
        side_a=a,
        side_b=b,
        compared_at=now_iso(),
        guild_name_a=a.guild_name,
        guild_name_b=b.guild_name,
        guild_name_changed=a.guild_name != b.guild_name,
    )

    report.roles = _diff_entities("roles", a.roles, b.roles, ROLE_COMPARE_FIELDS)
    report.channels = _diff_entities("channels", a.channels, b.channels, CHANNEL_COMPARE_FIELDS)
    report.threads = _diff_entities("threads", a.threads, b.threads, THREAD_COMPARE_FIELDS)
    report.members = _diff_entities("members", a.members, b.members, MEMBER_COMPARE_FIELDS)
    report.emojis = _diff_entities("emojis", a.emojis, b.emojis, EMOJI_COMPARE_FIELDS)
    report.stickers = _diff_entities("stickers", a.stickers, b.stickers, STICKER_COMPARE_FIELDS)

    if include_messages:
        report.messages = _diff_messages(a.messages, b.messages, a, b, sample_limit=message_sample_limit)

    log.info("diff complete: %d entity changes, %d message changes",
             report.total_entity_changes, report.total_message_changes)
    return report


# --------------------------------------------------------------------------- #
# report rendering — text
# --------------------------------------------------------------------------- #
def render_text(report: CompareReport, *, verbose: bool = False) -> str:
    """Render a CompareReport as plain text for the CLI or log pane."""
    lines: List[str] = []
    sep = "-" * 72

    lines.append(sep)
    lines.append(f"  COMPARE REPORT — Mode {report.mode}: {report.mode_description}")
    lines.append(sep)
    lines.append(f"  Side A (baseline): {report.side_a.label}")
    lines.append(f"    {report.side_a.guild_name}  ({report.side_a.source_type}: {report.side_a.source_detail})")
    lines.append(f"    captured: {report.side_a.captured_at or 'unknown'}")
    lines.append(f"  Side B (target):   {report.side_b.label}")
    lines.append(f"    {report.side_b.guild_name}  ({report.side_b.source_type}: {report.side_b.source_detail})")
    lines.append(f"    captured: {report.side_b.captured_at or 'unknown'}")
    lines.append(f"  Compared at: {report.compared_at}")
    lines.append(sep)

    if report.guild_name_changed:
        lines.append(f"  Server name: {report.guild_name_a!r} -> {report.guild_name_b!r}")
        lines.append("")

    # Summary counts
    lines.append("  SUMMARY")
    lines.append(f"    {'Category':<12} {'Added':>6} {'Removed':>8} {'Changed':>8} {'Same':>6}")
    lines.append(f"    {'-'*12} {'-'*6} {'-'*8} {'-'*8} {'-'*6}")
    for diff in (report.roles, report.channels, report.threads,
                  report.members, report.emojis, report.stickers):
        lines.append(
            f"    {diff.category:<12} {len(diff.added):>6} {len(diff.removed):>8} "
            f"{len(diff.changed):>8} {diff.unchanged_count:>6}"
        )
    msg_added = sum(m.added_count for m in report.messages)
    msg_removed = sum(m.removed_count for m in report.messages)
    lines.append(f"    {'messages':<12} {msg_added:>6} {msg_removed:>8} {'—':>8} {'—':>6}")
    lines.append("")

    if not report.has_changes:
        lines.append("  No differences found — both sides are identical.")
        lines.append(sep)
        return "\n".join(lines)

    # Detail per category
    for diff in (report.roles, report.channels, report.threads,
                  report.members, report.emojis, report.stickers):
        if diff.total_changes == 0:
            continue
        lines.append(f"  {diff.category.upper()}")
        lines.append("")

        for record in diff.added:
            name = record.get("name") or record.get("username") or record.get("id", "?")
            lines.append(f"    + {name}")
            if verbose:
                _render_record_detail(lines, record, indent="      ")

        for record in diff.removed:
            name = record.get("name") or record.get("username") or record.get("id", "?")
            lines.append(f"    - {name}")
            if verbose:
                _render_record_detail(lines, record, indent="      ")

        for entry in diff.changed:
            name = entry.get("name", entry.get("id", "?"))
            lines.append(f"    ~ {name}")
            for fname, vals in entry.get("changes", {}).items():
                val_a = _short_repr(vals.get("a"))
                val_b = _short_repr(vals.get("b"))
                lines.append(f"        {fname}: {val_a} -> {val_b}")
        lines.append("")

    # Message diffs
    if report.messages:
        lines.append("  MESSAGES")
        lines.append("")
        for md in report.messages:
            parts = []
            if md.added_count:
                parts.append(f"+{md.added_count}")
            if md.removed_count:
                parts.append(f"-{md.removed_count}")
            lines.append(f"    {md.channel_name}  ({', '.join(parts)})")
            for sample in md.added_samples:
                content = sample.get("content", "")[:80]
                author = sample.get("author", "?")
                lines.append(f"      + {author}: {content}")
            for sample in md.removed_samples:
                content = sample.get("content", "")[:80]
                author = sample.get("author", "?")
                lines.append(f"      - {author}: {content}")
        lines.append("")

    lines.append(sep)
    return "\n".join(lines)


def _render_record_detail(lines: List[str], record: dict, *, indent: str) -> None:
    """Render extra fields for a single added/removed record in verbose mode."""
    skip = {"_diff_status", "id", "name", "username", "overwrites", "permissions_list",
            "avatar_url", "icon_url", "source_url", "local_path", "assets"}
    for key, value in record.items():
        if key in skip or value is None:
            continue
        lines.append(f"{indent}{key}: {_short_repr(value)}")


def _short_repr(value: Any, max_len: int = 80) -> str:
    """Compact string representation of a value for diff output."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        if not value:
            return "[]"
        items = [str(v) for v in value]
        text = ", ".join(items)
        if len(text) > max_len:
            text = text[:max_len] + "…"
        return f"[{text}]"
    if isinstance(value, dict):
        return f"<{len(value)} keys>"
    text = str(value)
    if len(text) > max_len:
        text = text[:max_len] + "…"
    return text


# --------------------------------------------------------------------------- #
# report rendering — JSON
# --------------------------------------------------------------------------- #
def report_to_json(report: CompareReport) -> dict:
    """Serialize a CompareReport to a JSON-safe dict."""
    def entity_diff_to_dict(diff: EntityDiff) -> dict:
        return {
            "category": diff.category,
            "added": diff.added,
            "removed": diff.removed,
            "changed": diff.changed,
            "unchanged_count": diff.unchanged_count,
            "total_changes": diff.total_changes,
        }

    return {
        "mode": report.mode,
        "mode_description": report.mode_description,
        "compared_at": report.compared_at,
        "side_a": {
            "label": report.side_a.label,
            "guild_id": report.side_a.guild_id,
            "guild_name": report.side_a.guild_name,
            "source_type": report.side_a.source_type,
            "source_detail": report.side_a.source_detail,
            "captured_at": report.side_a.captured_at,
            "counts": {
                "roles": len(report.side_a.roles),
                "channels": len(report.side_a.channels),
                "threads": len(report.side_a.threads),
                "members": len(report.side_a.members),
                "emojis": len(report.side_a.emojis),
                "stickers": len(report.side_a.stickers),
                "messages": report.side_a.message_count,
            },
        },
        "side_b": {
            "label": report.side_b.label,
            "guild_id": report.side_b.guild_id,
            "guild_name": report.side_b.guild_name,
            "source_type": report.side_b.source_type,
            "source_detail": report.side_b.source_detail,
            "captured_at": report.side_b.captured_at,
            "counts": {
                "roles": len(report.side_b.roles),
                "channels": len(report.side_b.channels),
                "threads": len(report.side_b.threads),
                "members": len(report.side_b.members),
                "emojis": len(report.side_b.emojis),
                "stickers": len(report.side_b.stickers),
                "messages": report.side_b.message_count,
            },
        },
        "guild_name_changed": report.guild_name_changed,
        "summary": {
            "roles": entity_diff_to_dict(report.roles),
            "channels": entity_diff_to_dict(report.channels),
            "threads": entity_diff_to_dict(report.threads),
            "members": entity_diff_to_dict(report.members),
            "emojis": entity_diff_to_dict(report.emojis),
            "stickers": entity_diff_to_dict(report.stickers),
            "messages": {
                "added": sum(m.added_count for m in report.messages),
                "removed": sum(m.removed_count for m in report.messages),
                "channels_with_changes": len(report.messages),
                "detail": [
                    {
                        "channel_id": m.channel_id,
                        "channel_name": m.channel_name,
                        "added_count": m.added_count,
                        "removed_count": m.removed_count,
                        "added_samples": m.added_samples,
                        "removed_samples": m.removed_samples,
                    }
                    for m in report.messages
                ],
            },
        },
        "has_changes": report.has_changes,
        "total_entity_changes": report.total_entity_changes,
        "total_message_changes": report.total_message_changes,
    }


# --------------------------------------------------------------------------- #
# report rendering — HTML
# --------------------------------------------------------------------------- #
_HTML_HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>dbk Compare Report</title>
<style>
:root {
  --bg: #1a1b26; --fg: #c0caf5; --dim: #565f89; --border: #2f3549;
  --added: #9ece6a; --removed: #f7768e; --changed: #e0af68; --accent: #7aa2f7;
  --card: #1f2335; --hover: #24283b;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--fg); font: 14px/1.6 'Segoe UI', system-ui, sans-serif; padding: 24px; max-width: 1100px; margin: 0 auto; }
h1 { font-size: 22px; margin-bottom: 4px; }
h2 { font-size: 16px; margin: 24px 0 8px; color: var(--accent); border-bottom: 1px solid var(--border); padding-bottom: 4px; }
.sub { color: var(--dim); font-size: 13px; margin-bottom: 20px; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; margin-bottom: 16px; }
.sides { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }
.side { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }
.side h3 { font-size: 13px; color: var(--dim); text-transform: uppercase; letter-spacing: 1px; margin-bottom: 8px; }
.side .name { font-size: 16px; font-weight: 600; }
.side .meta { color: var(--dim); font-size: 12px; margin-top: 4px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; padding: 6px 10px; color: var(--dim); font-weight: 600; border-bottom: 1px solid var(--border); font-size: 12px; text-transform: uppercase; letter-spacing: .5px; }
td { padding: 6px 10px; border-bottom: 1px solid var(--border); }
tr:hover td { background: var(--hover); }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.added { color: var(--added); }
.removed { color: var(--removed); }
.changed { color: var(--changed); }
.tag { display: inline-block; padding: 1px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }
.tag.added { background: rgba(158,206,106,.15); color: var(--added); }
.tag.removed { background: rgba(247,118,142,.15); color: var(--removed); }
.tag.changed { background: rgba(224,175,104,.15); color: var(--changed); }
.field-change { font-size: 12px; color: var(--dim); padding-left: 16px; }
.field-change .old { color: var(--removed); text-decoration: line-through; }
.field-change .new { color: var(--added); }
.msg-sample { font-size: 12px; padding: 4px 0 4px 16px; color: var(--dim); border-left: 2px solid var(--border); margin: 4px 0 4px 8px; }
.msg-sample .author { color: var(--fg); font-weight: 600; }
.empty { color: var(--dim); font-style: italic; padding: 12px; text-align: center; }
.summary-banner { padding: 12px 16px; border-radius: 8px; margin-bottom: 16px; font-weight: 600; }
.summary-banner.clean { background: rgba(158,206,106,.1); color: var(--added); border: 1px solid rgba(158,206,106,.3); }
.summary-banner.dirty { background: rgba(224,175,104,.1); color: var(--changed); border: 1px solid rgba(224,175,104,.3); }
details summary { cursor: pointer; padding: 4px 0; color: var(--dim); font-size: 13px; }
details summary:hover { color: var(--fg); }
</style>
</head>
<body>
"""


def render_html(report: CompareReport) -> str:
    """Render a CompareReport as a self-contained HTML page."""
    from html import escape

    parts: List[str] = [_HTML_HEAD]
    parts.append(f"<h1>Compare Report</h1>")
    parts.append(f"<div class='sub'>Mode {escape(report.mode)} — {escape(report.mode_description)} · compared {escape(report.compared_at)}</div>")

    # Side-by-side header
    parts.append("<div class='sides'>")
    for label, snap in (("Side A — Baseline", report.side_a), ("Side B — Target", report.side_b)):
        parts.append(f"""<div class='side'>
<h3>{escape(label)}</h3>
<div class='name'>{escape(snap.guild_name)}</div>
<div class='meta'>{escape(snap.source_type)}: {escape(snap.source_detail)}</div>
<div class='meta'>captured: {escape(snap.captured_at or 'unknown')}</div>
<div class='meta'>{len(snap.roles)} roles · {len(snap.channels)} channels · {len(snap.members)} members · {snap.message_count:,} messages</div>
</div>""")
    parts.append("</div>")

    # Summary banner
    if report.has_changes:
        parts.append(f"<div class='summary-banner dirty'>{report.total_entity_changes} entity changes · {report.total_message_changes:,} message changes</div>")
    else:
        parts.append("<div class='summary-banner clean'>No differences — both sides are identical.</div>")

    # Summary table
    parts.append("<h2>Summary</h2>")
    parts.append("<div class='card'><table>")
    parts.append("<tr><th>Category</th><th class='num'>Added</th><th class='num'>Removed</th><th class='num'>Changed</th><th class='num'>Unchanged</th></tr>")
    for diff in (report.roles, report.channels, report.threads,
                  report.members, report.emojis, report.stickers):
        parts.append(
            f"<tr><td>{escape(diff.category)}</td>"
            f"<td class='num added'>{len(diff.added)}</td>"
            f"<td class='num removed'>{len(diff.removed)}</td>"
            f"<td class='num changed'>{len(diff.changed)}</td>"
            f"<td class='num'>{diff.unchanged_count}</td></tr>"
        )
    msg_added = sum(m.added_count for m in report.messages)
    msg_removed = sum(m.removed_count for m in report.messages)
    parts.append(
        f"<tr><td>messages</td>"
        f"<td class='num added'>{msg_added:,}</td>"
        f"<td class='num removed'>{msg_removed:,}</td>"
        f"<td class='num'>—</td><td class='num'>—</td></tr>"
    )
    parts.append("</table></div>")

    if report.guild_name_changed:
        parts.append(f"<div class='card'>Server name: <span class='removed'>{escape(report.guild_name_a)}</span> → <span class='added'>{escape(report.guild_name_b)}</span></div>")

    # Detail sections
    for diff in (report.roles, report.channels, report.threads,
                  report.members, report.emojis, report.stickers):
        if diff.total_changes == 0:
            continue
        parts.append(f"<h2>{escape(diff.category.capitalize())}</h2>")
        parts.append("<div class='card'><table>")

        for record in diff.added:
            name = escape(str(record.get("name") or record.get("username") or record.get("id", "?")))
            parts.append(f"<tr><td><span class='tag added'>+</span> {name}</td></tr>")

        for record in diff.removed:
            name = escape(str(record.get("name") or record.get("username") or record.get("id", "?")))
            parts.append(f"<tr><td><span class='tag removed'>−</span> {name}</td></tr>")

        for entry in diff.changed:
            name = escape(str(entry.get("name", entry.get("id", "?"))))
            parts.append(f"<tr><td><span class='tag changed'>~</span> {name}")
            parts.append("<div class='field-change'>")
            for fname, vals in entry.get("changes", {}).items():
                va = escape(_short_repr(vals.get("a"), 60))
                vb = escape(_short_repr(vals.get("b"), 60))
                parts.append(f"<div>{escape(fname)}: <span class='old'>{va}</span> → <span class='new'>{vb}</span></div>")
            parts.append("</div></td></tr>")

        parts.append("</table></div>")

    # Message diffs
    if report.messages:
        parts.append("<h2>Messages</h2>")
        parts.append("<div class='card'>")
        for md in report.messages:
            parts.append(f"<details><summary>{escape(md.channel_name)} "
                         f"<span class='added'>+{md.added_count}</span> "
                         f"<span class='removed'>−{md.removed_count}</span></summary>")
            for sample in md.added_samples:
                author = escape(str(sample.get("author", "?")))
                content = escape(str(sample.get("content", ""))[:200])
                parts.append(f"<div class='msg-sample'><span class='author added'>+ {author}</span>: {content}</div>")
            for sample in md.removed_samples:
                author = escape(str(sample.get("author", "?")))
                content = escape(str(sample.get("content", ""))[:200])
                parts.append(f"<div class='msg-sample'><span class='author removed'>− {author}</span>: {content}</div>")
            parts.append("</details>")
        parts.append("</div>")

    parts.append("</body></html>")
    return "\n".join(parts)


def write_html_report(report: CompareReport, path: Path) -> Path:
    """Write an HTML report to disk and return the path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(report), encoding="utf-8")
    return path
