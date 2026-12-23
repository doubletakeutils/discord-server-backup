"""Convert live discord.py objects into the plain JSON records we archive.

Keep every function here pure: no I/O, no awaiting. Media paths are filled in
afterwards by :mod:`dbk.backup_core` once the files are actually on disk.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import discord

from .util import iso

def _channel_type_names() -> Dict[Any, str]:
    """Map ChannelType members to stable labels (``stage_voice`` is renamed across versions)."""
    mapping: Dict[Any, str] = {}
    for attribute, label in (
        ("text", "text"),
        ("news", "news"),
        ("voice", "voice"),
        ("category", "category"),
        ("stage_voice", "stage"),
        ("stage", "stage"),
        ("forum", "forum"),
        ("news_thread", "news_thread"),
        ("public_thread", "public_thread"),
        ("private_thread", "private_thread"),
        ("media", "media"),
        ("directory", "directory"),
    ):
        member = getattr(discord.ChannelType, attribute, None)
        if member is not None:
            mapping[member] = label
    return mapping


CHANNEL_TYPE_NAMES: Dict[Any, str] = _channel_type_names()

MESSAGE_TYPE_REPLAYABLE = {"default", "reply"}


def enum_name(value: Any) -> Optional[str]:
    if value is None:
        return None
    return getattr(value, "name", None) or str(value)


def channel_type_name(value: Any) -> str:
    try:
        return CHANNEL_TYPE_NAMES.get(value, enum_name(value) or "unknown")
    except Exception:  # pragma: no cover - defensive
        return "unknown"


def _asset_url(asset: Any) -> Optional[str]:
    if asset is None:
        return None
    url = getattr(asset, "url", None)
    if url:
        return str(url)
    return str(asset) or None


def _permission_names(permissions: discord.Permissions) -> List[str]:
    try:
        return sorted(name for name, enabled in permissions if enabled)
    except Exception:  # pragma: no cover
        return []


# --------------------------------------------------------------------------- #
# guild / roles
# --------------------------------------------------------------------------- #
def guild_to_dict(guild: discord.Guild) -> dict:
    return {
        "id": str(guild.id),
        "name": guild.name,
        "description": getattr(guild, "description", None),
        "owner_id": str(guild.owner_id) if getattr(guild, "owner_id", None) else None,
        "created_at": iso(getattr(guild, "created_at", None)),
        "verification_level": enum_name(getattr(guild, "verification_level", None)),
        "default_notifications": enum_name(getattr(guild, "default_notifications", None)),
        "explicit_content_filter": enum_name(getattr(guild, "explicit_content_filter", None)),
        "mfa_level": enum_name(getattr(guild, "mfa_level", None)),
        "preferred_locale": str(getattr(guild, "preferred_locale", "") or "") or None,
        "afk_channel_id": str(guild.afk_channel_id) if getattr(guild, "afk_channel_id", None) else None,
        "afk_timeout": getattr(guild, "afk_timeout", None),
        "system_channel_id": str(guild.system_channel_id) if getattr(guild, "system_channel_id", None) else None,
        "system_channel_flags": getattr(getattr(guild, "system_channel_flags", None), "value", None),
        "rules_channel_id": str(guild.rules_channel_id) if getattr(guild, "rules_channel_id", None) else None,
        "public_updates_channel_id": (
            str(guild.public_updates_channel_id) if getattr(guild, "public_updates_channel_id", None) else None
        ),
        "features": sorted(getattr(guild, "features", []) or []),
        "premium_tier": getattr(guild, "premium_tier", None),
        "premium_subscription_count": getattr(guild, "premium_subscription_count", None),
        "emoji_limit": getattr(guild, "emoji_limit", None),
        "sticker_limit": getattr(guild, "sticker_limit", None),
        "bitrate_limit": getattr(guild, "bitrate_limit", None),
        "filesize_limit": getattr(guild, "filesize_limit", None),
        "member_count": getattr(guild, "member_count", None),
        "vanity_url_code": getattr(guild, "vanity_url_code", None),
        "assets": {
            "icon": {"url": _asset_url(getattr(guild, "icon", None)), "local_path": None},
            "banner": {"url": _asset_url(getattr(guild, "banner", None)), "local_path": None},
            "splash": {"url": _asset_url(getattr(guild, "splash", None)), "local_path": None},
            "discovery_splash": {"url": _asset_url(getattr(guild, "discovery_splash", None)), "local_path": None},
        },
    }


def role_to_dict(role: discord.Role) -> dict:
    try:
        is_default = role.is_default()
    except Exception:  # pragma: no cover
        is_default = role.name == "@everyone"
    return {
        "id": str(role.id),
        "name": role.name,
        "color": role.colour.value,
        "color_hex": f"#{role.colour.value:06x}",
        "position": role.position,
        "hoist": role.hoist,
        "mentionable": role.mentionable,
        "managed": role.managed,
        "is_default": is_default,
        "permissions": role.permissions.value,
        "permissions_list": _permission_names(role.permissions),
        "unicode_emoji": getattr(role, "unicode_emoji", None),
        "icon_url": _asset_url(getattr(role, "icon", None)),
        "created_at": iso(getattr(role, "created_at", None)),
    }


# --------------------------------------------------------------------------- #
# emojis / stickers
# --------------------------------------------------------------------------- #
def emoji_to_dict(emoji: discord.Emoji) -> dict:
    extension = "gif" if emoji.animated else "png"
    return {
        "id": str(emoji.id),
        "name": emoji.name,
        "animated": bool(emoji.animated),
        "managed": bool(getattr(emoji, "managed", False)),
        "available": bool(getattr(emoji, "available", True)),
        "source_url": f"https://cdn.discordapp.com/emojis/{emoji.id}.{extension}",
        "filename": f"{emoji.id}.{extension}",
        "local_path": None,
    }


def sticker_to_dict(sticker: discord.Sticker) -> dict:
    fmt = enum_name(getattr(sticker, "format", None)) or "png"
    extension = {"lottie": "json", "gif": "gif", "apng": "png", "png": "png"}.get(fmt, "png")
    url = _asset_url(getattr(sticker, "url", None))
    if not url:
        url = f"https://media.discordapp.net/stickers/{sticker.id}.{extension}"
    return {
        "id": str(sticker.id),
        "name": sticker.name,
        "description": getattr(sticker, "description", None),
        "format": fmt,
        "tags": getattr(sticker, "tags", None) or "",
        "pack_id": str(sticker.pack_id) if getattr(sticker, "pack_id", None) else None,
        "source_url": url,
        "filename": f"{sticker.id}.{extension}",
        "local_path": None,
    }


# --------------------------------------------------------------------------- #
# channels / threads
# --------------------------------------------------------------------------- #
def overwrites_to_list(channel: Any) -> List[dict]:
    records: List[dict] = []
    for target, overwrite in getattr(channel, "overwrites", {}).items():
        allow, deny = overwrite.pair()
        if isinstance(target, discord.Role):
            target_type = "everyone" if target.is_default() else "role"
            target_id = str(target.id)
            name = target.name
        else:
            target_type = "member"
            target_id = str(getattr(target, "id", target))
            name = getattr(target, "display_name", None) or getattr(target, "name", None)
        records.append(
            {
                "target_id": target_id,
                "target_type": target_type,
                "target_name": name,
                "allow": int(allow.value),
                "deny": int(deny.value),
            }
        )
    records.sort(key=lambda r: (r["target_type"], r["target_id"]))
    return records


def channel_to_dict(channel: Any, guild: discord.Guild) -> dict:
    record = {
        "id": str(channel.id),
        "guild_id": str(guild.id),
        "name": getattr(channel, "name", None),
        "type": channel_type_name(getattr(channel, "type", None)),
        "position": getattr(channel, "position", None),
        "category_id": str(channel.category_id) if getattr(channel, "category_id", None) else None,
        "topic": getattr(channel, "topic", None),
        "nsfw": bool(getattr(channel, "nsfw", False)),
        "slowmode_delay": getattr(channel, "slowmode_delay", None),
        "bitrate": getattr(channel, "bitrate", None),
        "user_limit": getattr(channel, "user_limit", None),
        "rtc_region": str(channel.rtc_region) if getattr(channel, "rtc_region", None) else None,
        "video_quality_mode": enum_name(getattr(channel, "video_quality_mode", None)),
        "default_auto_archive_duration": getattr(channel, "default_auto_archive_duration", None),
        "default_thread_slowmode_delay": getattr(channel, "default_thread_slowmode_delay", None),
        "default_sort_order": enum_name(getattr(channel, "default_sort_order", None)),
        "default_layout": enum_name(getattr(channel, "default_layout", None)),
        "last_message_id": (
            str(channel.last_message_id) if getattr(channel, "last_message_id", None) else None
        ),
        "created_at": iso(getattr(channel, "created_at", None)),
        "overwrites": overwrites_to_list(channel),
        "available_tags": [
            {
                "name": tag.name,
                "moderated": bool(getattr(tag, "moderated", False)),
                "emoji_id": str(tag.emoji_id) if getattr(tag, "emoji_id", None) else None,
                "emoji_name": getattr(tag, "emoji_name", None),
            }
            for tag in (getattr(channel, "available_tags", None) or [])
        ],
        "message_count": None,
        "thread_count": None,
    }
    return record


def thread_to_dict(thread: discord.Thread) -> dict:
    parent = thread.parent
    return {
        "id": str(thread.id),
        "name": thread.name,
        "type": channel_type_name(getattr(thread, "type", None)),
        "parent_channel_id": str(thread.parent_id) if thread.parent_id else None,
        "parent_channel_name": getattr(parent, "name", None),
        "parent_channel_type": channel_type_name(getattr(parent, "type", None)) if parent else None,
        "guild_id": str(thread.guild.id) if thread.guild else None,
        "owner_id": str(thread.owner_id) if getattr(thread, "owner_id", None) else None,
        "archived": bool(getattr(thread, "archived", False)),
        "locked": bool(getattr(thread, "locked", False)),
        "invitable": bool(getattr(thread, "invitable", False)),
        "auto_archive_duration": getattr(thread, "auto_archive_duration", None),
        "slowmode_delay": getattr(thread, "slowmode_delay", None),
        "message_count": getattr(thread, "message_count", None),
        "member_count": getattr(thread, "member_count", None),
        "archive_timestamp": iso(getattr(thread, "archive_timestamp", None)),
        "created_at": iso(getattr(thread, "created_at", None)),
        "applied_tags": [
            {"name": tag.name, "emoji_name": getattr(tag, "emoji_name", None)}
            for tag in (getattr(thread, "applied_tags", None) or [])
        ],
    }


# --------------------------------------------------------------------------- #
# members / users
# --------------------------------------------------------------------------- #
def member_to_dict(member: discord.Member) -> dict:
    user = member
    return {
        "id": str(user.id),
        "username": user.name,
        "global_name": getattr(user, "global_name", None),
        "display_name": getattr(member, "display_name", None) or getattr(user, "global_name", None) or user.name,
        "nickname": getattr(member, "nick", None),
        "discriminator": getattr(user, "discriminator", "0"),
        "bot": bool(getattr(user, "bot", False)),
        "system": bool(getattr(user, "system", False)),
        "avatar_url": _asset_url(getattr(user, "display_avatar", None) or getattr(user, "avatar", None)),
        "joined_at": iso(getattr(member, "joined_at", None)),
        "created_at": iso(getattr(user, "created_at", None)),
        "premium_since": iso(getattr(member, "premium_since", None)),
        "role_ids": sorted(str(role.id) for role in getattr(member, "roles", [])),
    }


def author_to_dict(user: Any) -> dict:
    avatar = getattr(user, "display_avatar", None) or getattr(user, "avatar", None)
    return {
        "id": str(user.id),
        "username": getattr(user, "name", None),
        "global_name": getattr(user, "global_name", None),
        "display_name": getattr(user, "display_name", None) or getattr(user, "global_name", None) or getattr(user, "name", None),
        "discriminator": getattr(user, "discriminator", "0"),
        "bot": bool(getattr(user, "bot", False)),
        "avatar_url": _asset_url(avatar),
    }


# --------------------------------------------------------------------------- #
# messages
# --------------------------------------------------------------------------- #
def _reaction_to_dict(reaction: Any, users: Optional[List[dict]] = None) -> dict:
    emoji = reaction.emoji
    if isinstance(emoji, (discord.Emoji, discord.PartialEmoji)):
        record = {
            "id": str(emoji.id) if getattr(emoji, "id", None) else None,
            "name": getattr(emoji, "name", None),
            "animated": bool(getattr(emoji, "animated", False)),
        }
    else:
        record = {"id": None, "name": str(emoji), "animated": False}
    return {
        "emoji": record,
        "count": reaction.count,
        "me": bool(getattr(reaction, "me", False)),
        "users": users or [],
    }


def _reference_to_dict(reference: Any) -> Optional[dict]:
    if reference is None:
        return None
    return {
        "message_id": str(reference.message_id) if reference.message_id else None,
        "channel_id": str(reference.channel_id) if getattr(reference, "channel_id", None) else None,
        "guild_id": str(reference.guild_id) if getattr(reference, "guild_id", None) else None,
        "type": enum_name(getattr(reference, "type", None)),
    }


def message_to_dict(
    message: discord.Message,
    *,
    reaction_users: Optional[Dict[str, List[dict]]] = None,
) -> dict:
    """Flatten one message. Attachments keep ``url`` until media is mirrored."""
    components: List[dict] = []
    for row in getattr(message, "components", None) or []:
        try:
            components.append(row.to_dict())
        except Exception:  # pragma: no cover - unknown component shape
            continue

    return {
        "id": str(message.id),
        "channel_id": str(message.channel.id),
        "guild_id": str(message.guild.id) if message.guild else None,
        "type": enum_name(message.type),
        "type_value": int(getattr(message.type, "value", 0) or 0),
        "author": author_to_dict(message.author),
        "timestamp": iso(message.created_at),
        "edited_timestamp": iso(getattr(message, "edited_at", None)),
        "content": message.content or "",
        "clean_content": getattr(message, "clean_content", None),
        "pinned": bool(message.pinned),
        "tts": bool(getattr(message, "tts", False)),
        "webhook_id": str(message.webhook_id) if getattr(message, "webhook_id", None) else None,
        "flags": int(getattr(getattr(message, "flags", None), "value", 0) or 0),
        "embeds": [embed.to_dict() for embed in message.embeds],
        "attachments": [
            {
                "id": str(attachment.id),
                "filename": attachment.filename,
                "size": attachment.size,
                "url": attachment.url,
                "proxy_url": getattr(attachment, "proxy_url", None),
                "content_type": getattr(attachment, "content_type", None),
                "width": getattr(attachment, "width", None),
                "height": getattr(attachment, "height", None),
                "description": getattr(attachment, "description", None),
                "spoiler": bool(attachment.is_spoiler()) if hasattr(attachment, "is_spoiler") else False,
                "local_path": None,
                "downloaded": False,
            }
            for attachment in message.attachments
        ],
        "stickers": [
            {
                "id": str(sticker.id),
                "name": sticker.name,
                "format": enum_name(getattr(sticker, "format", None)),
            }
            for sticker in getattr(message, "stickers", None) or []
        ],
        "reactions": [
            _reaction_to_dict(reaction, (reaction_users or {}).get(str(reaction.emoji)))
            for reaction in getattr(message, "reactions", None) or []
        ],
        "reference": _reference_to_dict(getattr(message, "reference", None)),
        "components": components,
        "mention_ids": sorted(str(user.id) for user in getattr(message, "mentions", None) or []),
        "role_mention_ids": sorted(str(role.id) for role in getattr(message, "role_mentions", None) or []),
        "channel_mention_ids": sorted(str(ch) for ch in getattr(message, "raw_channel_mentions", None) or []),
        "is_replayable": (enum_name(message.type) or "") in MESSAGE_TYPE_REPLAYABLE,
    }
