#!/usr/bin/env python3
"""Compare two Discord server snapshots — backups, live servers, or mixed.

    python compare.py --backup-a ./backups/123_20250101 --backup-b ./backups/123_20250114
    python compare.py --backup ./backups/123_20250101 --live-guild 123456789
    python compare.py --live-a 123456789 --live-b 987654321
    python compare.py --backup ./backups/123_20250101 --verify-live 987654321

Mode A (default): diff two backup folders — offline, no token needed.
Mode B:           verify a restore — backup vs. live target server.
Mode C:           backup vs. live server — drift detection.
Mode D:           compare two live servers — side-by-side structure.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from dbk import __author__, __title__, __version__
from dbk.client import ClientStartupError, run_with_client
from dbk.compare import (
    MODE_DESCRIPTIONS,
    CompareError,
    CompareReport,
    diff_snapshots,
    render_text,
    report_to_json,
    snapshot_from_backup,
    snapshot_from_live,
    write_html_report,
)
from dbk.config import ConfigError, load_env, resolve_guild_id, resolve_token
from dbk.util import atomic_write_json, folder_stamp, setup_logging

EPILOG = """modes:
  A  diff two backups       --backup-a OLD --backup-b NEW          (offline)
  B  verify a restore       --backup BACKUP --verify-live GUILD    (needs token)
  C  backup vs live         --backup BACKUP --live-guild GUILD     (needs token)
  D  two live servers       --live-a GUILD_A --live-b GUILD_B      (needs token)

examples:
  python compare.py --backup-a ./backups/123_20250101 --backup-b ./backups/123_20250114
  python compare.py --backup ./backups/123_20250101 --live-guild 123456789 --html report.html
  python compare.py --live-a 111 --live-b 222 --json report.json
  python compare.py --backup ./backups/123_20250101 --verify-live 456 --no-messages
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="compare.py",
        description="Compare two Discord server snapshots — backups, live servers, or mixed.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Mode A: two backups
    parser.add_argument("--backup-a", help="baseline backup folder (older)")
    parser.add_argument("--backup-b", help="target backup folder (newer)")

    # Mode B/C: one backup + one live server
    parser.add_argument("--backup", help="backup folder to compare against a live server")
    parser.add_argument("--live-guild", help="live server ID to compare against the backup (mode C)")
    parser.add_argument("--verify-live", help="live target server ID to verify against the backup (mode B)")

    # Mode D: two live servers
    parser.add_argument("--live-a", help="first live server ID (mode D)")
    parser.add_argument("--live-b", help="second live server ID (mode D)")

    # Shared options
    parser.add_argument("--token", help="bot token (default: DISCORD_BOT_TOKEN from .env)")
    parser.add_argument("--no-messages", dest="messages", action="store_false",
                        help="skip message comparison (structure only, much faster)")
    parser.add_argument("--message-limit", type=int, default=0,
                        help="cap messages fetched per channel from live servers (0 = everything)")
    parser.add_argument("--sample-limit", type=int, default=5,
                        help="message samples shown per channel in the report (default: 5)")
    parser.add_argument("--json", help="write the full report as JSON to this path")
    parser.add_argument("--html", help="write an HTML report to this path")
    parser.add_argument("--verbose", "-v", action="store_true", help="show full record details")
    parser.add_argument("--env-file", help="explicit path to a .env file")
    parser.add_argument("--version", action="version", version=f"{__title__} {__version__} - by {__author__}")
    parser.set_defaults(messages=True)
    return parser


def _detect_mode(args: argparse.Namespace) -> str:
    """Figure out which comparison mode the arguments describe."""
    if args.backup_a and args.backup_b:
        return "A"
    if args.backup and args.verify_live:
        return "B"
    if args.backup and args.live_guild:
        return "C"
    if args.live_a and args.live_b:
        return "D"
    raise ConfigError(
        "could not determine comparison mode. Use one of:\n"
        "  A: --backup-a OLD --backup-b NEW\n"
        "  B: --backup BACKUP --verify-live GUILD\n"
        "  C: --backup BACKUP --live-guild GUILD\n"
        "  D: --live-a GUILD_A --live-b GUILD_B"
    )


async def _run_live_comparison(args: argparse.Namespace, mode: str, log) -> CompareReport:
    """Handle modes B, C, D — anything that needs a live Discord connection."""
    token = resolve_token(args.token)

    if mode == "B":
        guild_id = resolve_guild_id(args.verify_live, "TARGET_GUILD_ID")
        backup_path = Path(args.backup).expanduser()

        def factory(client):
            return _compare_backup_vs_live(client, backup_path, guild_id, args, mode, log)

    elif mode == "C":
        guild_id = resolve_guild_id(args.live_guild, "SOURCE_GUILD_ID")
        backup_path = Path(args.backup).expanduser()

        def factory(client):
            return _compare_backup_vs_live(client, backup_path, guild_id, args, mode, log)

    elif mode == "D":
        guild_a = resolve_guild_id(args.live_a, "SOURCE_GUILD_ID")
        guild_b = resolve_guild_id(args.live_b, "TARGET_GUILD_ID")

        def factory(client):
            return _compare_two_live(client, guild_a, guild_b, args, mode, log)

    else:
        raise CompareError(f"unknown mode: {mode}")

    return await run_with_client(token, factory, logger=log)


async def _compare_backup_vs_live(client, backup_path: Path, guild_id: int,
                                   args: argparse.Namespace, mode: str, log) -> CompareReport:
    """Load backup from disk + live server, then diff."""
    log.info("loading backup snapshot from %s", backup_path)
    snap_a = snapshot_from_backup(backup_path)

    log.info("fetching live snapshot from guild %s (messages: %s)", guild_id, args.messages)
    snap_b = await snapshot_from_live(
        client, guild_id,
        include_messages=args.messages,
        message_limit=args.message_limit,
    )

    return diff_snapshots(
        snap_a, snap_b,
        mode=mode,
        mode_description=MODE_DESCRIPTIONS[mode],
        include_messages=args.messages,
        message_sample_limit=args.sample_limit,
    )


async def _compare_two_live(client, guild_a: int, guild_b: int,
                             args: argparse.Namespace, mode: str, log) -> CompareReport:
    """Fetch two live servers, then diff."""
    log.info("fetching live snapshot A from guild %s", guild_a)
    snap_a = await snapshot_from_live(
        client, guild_a,
        include_messages=args.messages,
        message_limit=args.message_limit,
    )

    log.info("fetching live snapshot B from guild %s", guild_b)
    snap_b = await snapshot_from_live(
        client, guild_b,
        include_messages=args.messages,
        message_limit=args.message_limit,
    )

    return diff_snapshots(
        snap_a, snap_b,
        mode=mode,
        mode_description=MODE_DESCRIPTIONS[mode],
        include_messages=args.messages,
        message_sample_limit=args.sample_limit,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    try:
        load_env(args.env_file)
        mode = _detect_mode(args)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    log.info("%s %s - compare mode %s: %s", __title__, __version__, mode, MODE_DESCRIPTIONS[mode])

    try:
        if mode == "A":
            # Offline: no token, no Discord connection needed
            log.info("loading backup A from %s", args.backup_a)
            snap_a = snapshot_from_backup(Path(args.backup_a))
            log.info("loading backup B from %s", args.backup_b)
            snap_b = snapshot_from_backup(Path(args.backup_b))
            report = diff_snapshots(
                snap_a, snap_b,
                mode=mode,
                mode_description=MODE_DESCRIPTIONS[mode],
                include_messages=args.messages,
                message_sample_limit=args.sample_limit,
            )
        else:
            report = asyncio.run(_run_live_comparison(args, mode, log))

    except (CompareError, ClientStartupError, ConfigError) as exc:
        log.error("%s", exc)
        return 1
    except FileNotFoundError as exc:
        log.error("backup folder not found: %s", exc)
        return 2
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130

    # Output: text to console
    text = render_text(report, verbose=args.verbose)
    print(text)

    # Optional file outputs
    stamp = folder_stamp()
    if args.json:
        json_path = Path(args.json)
        atomic_write_json(json_path, report_to_json(report))
        log.info("JSON report written to %s", json_path)

    if args.html:
        html_path = write_html_report(report, Path(args.html))
        log.info("HTML report written to %s", html_path)

    if not args.json and not args.html:
        # Auto-save HTML next to the backups for convenience
        default_html = Path.cwd() / f"compare-report-{mode}-{stamp}.html"
        write_html_report(report, default_html)
        log.info("HTML report written to %s (use --html to customize)", default_html)

    return 0 if not report.has_changes else 3


if __name__ == "__main__":
    sys.exit(main())
