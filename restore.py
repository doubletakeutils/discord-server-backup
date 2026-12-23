#!/usr/bin/env python3
"""Rebuild a Discord server from a dbk backup folder.

Nothing is modified until you either type the target server's name at the
prompt or pass ``--confirm-wipe <server name>``. Use ``--dry-run`` to see the
plan without touching anything.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from dbk import __author__, __title__, __version__
from dbk.backupdir import BackupDir, BackupReadError
from dbk.client import ClientStartupError, run_with_client
from dbk.config import ConfigError, load_env, resolve_guild_id, resolve_token
from dbk.restore_core import RestoreAborted, RestoreError, RestoreRunner
from dbk.util import atomic_write_json, folder_stamp, setup_logging

RESTORE_SECTIONS = ("roles", "emojis", "stickers", "categories", "channels", "threads", "messages")

EPILOG = """examples:
  python restore.py --dry-run                       # plan only, touches nothing
  python restore.py --structure-only                # roles, channels, permissions
  python restore.py --full                          # + replayed message history
  python restore.py --full --wipe --confirm-wipe "My New Server"

Restores always require confirmation: the target server's exact name, or the
literal token WIPE. Message replay uses channel webhooks, so original authors
appear as webhook identities and the UTC timestamp is prefixed into each body.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="restore.py",
        description="Recreate a Discord server from a dbk backup folder.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--backup", "-b", help="backup folder to restore (default: newest under --backups)")
    parser.add_argument("--backups", default="./backups", help="backup root used when --backup is omitted")
    parser.add_argument("--target-guild-id", "-t", help="target guild id (default: TARGET_GUILD_ID from .env)")
    parser.add_argument("--token", help="bot token (default: DISCORD_BOT_TOKEN from .env)")

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--mode",
        choices=("structure-only", "full"),
        default="structure-only",
        help="structure-only (default) or full (also replays messages)",
    )
    mode.add_argument("--structure-only", dest="mode", action="store_const", const="structure-only", help=argparse.SUPPRESS)
    mode.add_argument("--full", dest="mode", action="store_const", const="full", help="restore roles, channels AND messages")

    parser.add_argument(
        "--skip",
        help="comma list of phases to skip: " + ", ".join(RESTORE_SECTIONS),
    )
    parser.add_argument(
        "--only-channels",
        help="comma list of channel names to restore (default: all)",
    )
    parser.add_argument(
        "--only-roles",
        help="comma list of role names to restore (default: all)",
    )
    parser.add_argument("--wipe", action="store_true", help="delete existing channels and roles first")
    parser.add_argument(
        "--confirm-wipe",
        metavar="TEXT",
        help='non-interactive confirmation: the target server name, or "WIPE"',
    )
    parser.add_argument("--dry-run", action="store_true", help="print the plan and exit without modifying anything")
    parser.add_argument("--no-interactive", dest="interactive", action="store_false", help="never prompt; require --confirm-wipe")

    parser.add_argument("--webhooks-per-channel", type=int, default=1, help="parallel webhooks per channel (default: 1)")
    parser.add_argument("--msg-delay", type=float, default=0.0, help="seconds slept between replayed messages")
    parser.add_argument("--no-timestamps", action="store_true", help="do not prefix [YYYY-MM-DD HH:MM UTC]")
    parser.add_argument("--replay-reactions", action="store_true", help="re-add reactions as the bot (slower)")
    parser.add_argument("--replay-system", action="store_true", help="also replay join/boost/system messages")
    parser.add_argument("--exact-hierarchy", action="store_true", help="force the saved role order after creation")
    parser.add_argument(
        "--apply-everyone-permissions",
        action="store_true",
        help="overwrite @everyone permissions (can strip the bot's own access - off by default)",
    )
    parser.add_argument("--keep-webhooks", action="store_true", help="leave the dbk-replay webhooks in place")
    parser.add_argument("--report", help="path for the JSON report (default: ./restore-report-<target>-<stamp>.json)")
    parser.add_argument("--page-delay", type=float, default=0.0, help="seconds slept between created objects")
    parser.add_argument("--env-file", help="explicit path to a .env file")
    parser.add_argument("--verbose", "-v", action="store_true", help="debug logging")
    parser.add_argument("--version", action="version", version=f"{__title__} {__version__} - by {__author__}")
    parser.set_defaults(interactive=True)
    return parser


def parse_skip(raw: str | None) -> list[str]:
    if not raw:
        return []
    values = [value.strip().lower() for value in raw.split(",") if value.strip()]
    unknown = [value for value in values if value not in RESTORE_SECTIONS]
    if unknown:
        raise ConfigError(f"unknown --skip value(s): {', '.join(unknown)}")
    return values


def _parse_name_list(raw: str | None) -> list[str] | None:
    """Parse a comma-separated list of names for selective restore."""
    if not raw:
        return None
    return [v.strip() for v in raw.split(",") if v.strip()]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    try:
        load_env(args.env_file)
        token = resolve_token(args.token)
        args.target_guild_id = resolve_guild_id(args.target_guild_id, "TARGET_GUILD_ID")
        args.skip = parse_skip(args.skip)
        args.only_channels = _parse_name_list(args.only_channels)
        args.only_roles = _parse_name_list(args.only_roles)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    try:
        backup = BackupDir(Path(args.backup)) if args.backup else BackupDir.newest(Path(args.backups))
    except (BackupReadError, OSError) as exc:
        log.error("%s", exc)
        return 2

    log.info("%s %s - restoring %s onto guild %s", __title__, __version__, backup.path, args.target_guild_id)

    try:
        report = asyncio.run(
            run_with_client(
                token,
                lambda client: RestoreRunner(client, args, backup).run(),
                logger=log,
            )
        )
    except RestoreAborted as exc:
        log.error("aborted: %s", exc)
        return 2
    except (RestoreError, BackupReadError, ClientStartupError) as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.warning("interrupted - the target server is in a partial state; re-run when ready")
        return 130

    report_path = Path(
        args.report
        or Path.cwd() / f"restore-report-{args.target_guild_id}-{folder_stamp()}.json"
    )
    atomic_write_json(report_path, report)
    _print_report(report, report_path, log)

    failures = sum(
        int(phase.get("failed") or 0)
        for phase in (report.get("phases") or {}).values()
        if isinstance(phase, dict)
    )
    return 3 if (failures or report.get("errors")) else 0


def _print_report(report: dict, report_path: Path, log) -> None:
    log.info("-" * 62)
    log.info("restore %s: %s", report.get("result"), report.get("target_guild", {}).get("name"))
    for name, phase in (report.get("phases") or {}).items():
        if not isinstance(phase, dict):
            continue
        details = ", ".join(
            f"{key}={value}" for key, value in phase.items() if key != "seconds" and not isinstance(value, (list, dict))
        )
        log.info("  %-14s %s", name + ":", details or "ok")
    counters = report.get("counters") or {}
    if counters.get("overwrites_skipped"):
        log.info("  overwrites skipped: %s (roles/members missing in target)", counters["overwrites_skipped"])
    errors = report.get("errors") or []
    if errors:
        log.warning("  %d error(s) recorded - first: %s", len(errors), errors[0].get("error"))
    log.info("report written to %s", report_path)
    log.info("-" * 62)


if __name__ == "__main__":
    sys.exit(main())
