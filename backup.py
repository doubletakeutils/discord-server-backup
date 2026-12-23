#!/usr/bin/env python3
"""Download a complete, offline-readable backup of one Discord server.

    python backup.py --guild-id 123456789012345678 --i-have-consent

Everything lands in ``./backups/<guild_id>_<stamp>/``. Re-running the same
command resumes from the per-channel checkpoints; ``--finalize`` compacts any
leftover journals into ``messages/*.json`` after an interruption.

.. warning::
    Downloading messages and member data may violate Discord's Terms of
    Service and privacy laws. Only use this tool on servers you own where
    ALL members have consented. See DISCLAIMER.md.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dbk import __author__, __title__, __version__
from dbk.backup_core import (
    DEFAULT_INCLUDE,
    BackupError,
    BackupRunner,
    finalize_backup,
    newest_backup,
)
from dbk.client import ClientStartupError, run_with_client
from dbk.config import ConfigError, load_env, resolve_guild_id, resolve_token
from dbk.util import human_bytes, setup_logging

EPILOG = """examples:
  python backup.py                       # uses SOURCE_GUILD_ID from .env
  python backup.py -g 1234567890 --no-media --i-have-consent
  python backup.py -o D:/backups --media-concurrency 8 --i-have-consent
  python backup.py --finalize            # compact an interrupted backup
  python backup.py --structure-only      # roles/channels only, no consent needed

The bot must be invited with Administrator and the three privileged intents
(Message Content, Server Members, Presence) enabled.

CONSENT REQUIRED: Downloading messages and member data requires the
--i-have-consent flag. By passing it, you confirm that you own this server
and all members have consented to having their data downloaded.
See DISCLAIMER.md for details.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup.py",
        description="Archive a Discord server (metadata, roles, emojis, channels, threads, messages, media).",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--guild-id", "-g", help="source guild id (default: SOURCE_GUILD_ID from .env)")
    parser.add_argument("--token", help="bot token (default: DISCORD_BOT_TOKEN from .env)")
    parser.add_argument("--output", "-o", default="./backups", help="backup root directory (default: ./backups)")
    parser.add_argument("--backup-dir", help="resume this exact backup folder instead of the newest one")
    parser.add_argument(
        "--include",
        help="comma list of sections: " + ", ".join(DEFAULT_INCLUDE) + " (default: all)",
    )
    parser.add_argument("--channel-ids", help="comma list of channel ids to scrape messages from")
    parser.add_argument("--max-messages", type=int, default=0, help="per-channel message cap (0 = everything)")
    parser.add_argument(
        "--with-reaction-users",
        action="store_true",
        help="also fetch who reacted (slower: one request per reaction)",
    )
    parser.add_argument("--no-media", dest="media", action="store_false", help="metadata only, download no files")
    parser.add_argument("--media-concurrency", type=int, default=5, help="parallel CDN downloads (default: 5)")
    parser.add_argument(
        "--max-attachment-mb", type=int, default=0, help="skip attachments bigger than N MB (0 = no cap)"
    )
    parser.add_argument(
        "--page-delay", type=float, default=0.25, help="seconds slept every 50 messages (default: 0.25)"
    )
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="start a fresh folder, ignore checkpoints")
    parser.add_argument("--finalize", action="store_true", help="only compact journals + recount, do not connect")
    parser.add_argument("--env-file", help="explicit path to a .env file")
    parser.add_argument("--verbose", "-v", action="store_true", help="debug logging")

    # Consent & safety
    parser.add_argument(
        "--i-have-consent",
        action="store_true",
        help="confirm you own this server and all members have consented to data download (required for messages/members)",
    )
    parser.add_argument(
        "--structure-only",
        action="store_true",
        help="backup roles, channels, emojis only — no messages or member data (no consent flag needed)",
    )

    parser.add_argument("--version", action="version", version=f"{__title__} {__version__} - by {__author__}")
    parser.set_defaults(media=True, resume=True)
    return parser


def parse_include(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    values = [value.strip().lower() for value in raw.split(",") if value.strip()]
    unknown = [value for value in values if value not in DEFAULT_INCLUDE]
    if unknown:
        raise ConfigError(f"unknown --include value(s): {', '.join(unknown)}")
    return values


def parse_ids(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    ids = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if not chunk.isdigit():
            raise ConfigError(f"{chunk!r} is not a channel id")
        ids.append(int(chunk))
    return ids


def _print_summary(summary: dict, log) -> None:
    counts = summary.get("counts") or {}
    log.info("-" * 62)
    log.info("backup complete: %s", summary.get("backup_dir"))
    for key in ("roles", "emojis", "stickers", "channels", "threads", "members", "messages"):
        log.info("  %-9s %s", key + ":", counts.get(key, 0))
    log.info("  media:    %s", human_bytes(counts.get("media_bytes", 0)))
    errors = summary.get("errors") or []
    if errors:
        log.warning("  %d channel(s) failed - see logs/backup.log", len(errors))
    log.info("-" * 62)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    try:
        load_env(args.env_file)
    except OSError as exc:
        log.error("%s", exc)
        return 2

    output_root = Path(args.output).expanduser()

    if args.finalize:
        root = Path(args.backup_dir).expanduser() if args.backup_dir else None
        if root is None:
            try:
                guild_id = resolve_guild_id(args.guild_id, "SOURCE_GUILD_ID", required=False)
            except ConfigError:
                guild_id = None
            root = newest_backup(output_root, guild_id) if guild_id else _newest_any(output_root)
        if root is None:
            log.error("no backup folder found under %s", output_root)
            return 2
        manifest = finalize_backup(root, log=log)
        counts = manifest.get("counts", {})
        log.info("finalized %s (%s messages)", root, counts.get("messages", 0))
        return 0

    try:
        token = resolve_token(args.token)
        args.guild_id = resolve_guild_id(args.guild_id, "SOURCE_GUILD_ID")
        args.include = parse_include(args.include)
        args.channel_ids = parse_ids(args.channel_ids)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    # --- Consent gate ---------------------------------------------------
    # Structure-only backups (roles, channels, emojis) don't contain user
    # content and don't need the consent flag. Full backups that include
    # messages or member data do.
    #
    # Consent can be given two ways:
    #   1. Pass --i-have-consent on the command line (per-invocation)
    #   2. Set CONSENT_ACKNOWLEDGED=true in .env (persisted, one-time)
    if args.structure_only:
        args.include = ["guild", "roles", "emojis", "stickers", "channels"]
        args.media = False
        log.info("structure-only mode: roles, channels, emojis (no messages, no members)")
    else:
        downloads_user_data = (
            "messages" in (args.include or DEFAULT_INCLUDE)
            or "members" in (args.include or DEFAULT_INCLUDE)
        )
        consent_given = args.i_have_consent or (
            os.environ.get("CONSENT_ACKNOWLEDGED", "").lower() in ("true", "1", "yes")
        )
        if downloads_user_data and not consent_given:
            log.error(
                "Consent required. Downloading messages or member data needs "
                "consent acknowledgement.\n\n"
                "One-time setup — either:\n"
                "  • Set CONSENT_ACKNOWLEDGED=true in your .env file (persisted)\n"
                "  • Or pass --i-have-consent each time\n\n"
                "By acknowledging you confirm:\n"
                "  1. You own this server or have the owner's permission\n"
                "  2. All members have been informed and consented\n"
                "  3. Your use complies with Discord's Terms of Service\n\n"
                "Alternatively, use --structure-only to back up roles and\n"
                "channels without downloading user content.\n\n"
                "See DISCLAIMER.md for full details."
            )
            return 2

    args.output = str(output_root)
    args.backup_dir = str(Path(args.backup_dir).expanduser()) if args.backup_dir else None

    log.info("%s %s - starting backup of guild %s", __title__, __version__, args.guild_id)
    try:
        summary = asyncio.run(
            run_with_client(
                token, lambda client: BackupRunner(client, args).run(), logger=log
            )
        )
    except (BackupError, ClientStartupError) as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.warning("interrupted. Re-run the same command to resume, or run: python backup.py --finalize")
        return 130

    _print_summary(summary, log)
    return 3 if summary.get("errors") else 0


def _newest_any(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    candidates = [p for p in root.iterdir() if p.is_dir() and (p / "manifest.json").is_file()]
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


if __name__ == "__main__":
    sys.exit(main())
