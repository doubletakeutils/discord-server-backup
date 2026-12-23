#!/usr/bin/env python3
"""Selectively wipe content from a Discord server.

    python wipe.py --guild-id 123 --dry-run                  # preview only
    python wipe.py --guild-id 123 --mode content --confirm "My Server"
    python wipe.py --guild-id 123 --mode full --confirm "My Server"

Modes:
  content   — delete all messages, keep channels/roles/emojis/members
  channels  — delete messages + channels, keep roles/emojis
  full      — delete messages, channels, roles, emojis, stickers, webhooks
  custom    — use --delete to pick exactly what to remove

.. warning::
    This permanently deletes data. Always run with --dry-run first.
    See DISCLAIMER.md.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from dbk import __author__, __title__, __version__
from dbk.client import ClientStartupError, run_with_client
from dbk.config import ConfigError, load_env, resolve_guild_id, resolve_token
from dbk.util import setup_logging
from dbk.wipe_core import WIPE_MODES, WipeAborted, WipeError, WipeRunner

EPILOG = """modes:
  content   delete all messages, keep everything else
  channels  delete messages + channels/categories, keep roles/emojis
  full      delete messages, channels, roles, emojis, stickers, webhooks
  custom    pick exactly what to delete with --delete

examples:
  python wipe.py --guild-id 123 --dry-run
  python wipe.py --guild-id 123 --mode content --confirm "My Server"
  python wipe.py --guild-id 123 --mode custom --delete messages,emojis --confirm "My Server"

Never deletes: @everyone role, bot's own role, managed roles, roles above the bot.
Always run --dry-run first to see the plan.
"""

VALID_DELETE_TARGETS = ("messages", "channels", "categories", "roles", "emojis", "stickers", "webhooks")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wipe.py",
        description="Selectively wipe content from a Discord server.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--guild-id", "-g", help="target guild id (default: TARGET_GUILD_ID from .env)")
    parser.add_argument("--token", help="bot token (default: DISCORD_BOT_TOKEN from .env)")
    parser.add_argument("--mode", choices=WIPE_MODES, default="content", help="wipe mode (default: content)")
    parser.add_argument("--delete", help="comma list for custom mode: " + ", ".join(VALID_DELETE_TARGETS))
    parser.add_argument("--dry-run", action="store_true", help="show the plan without deleting anything")
    parser.add_argument("--confirm", metavar="SERVER_NAME", help="confirm by typing the exact server name")
    parser.add_argument("--page-delay", type=float, default=0.5, help="seconds between deletions (default: 0.5)")
    parser.add_argument("--yes", action="store_true", help="skip confirmation prompt (dangerous)")
    parser.add_argument("--env-file", help="explicit path to a .env file")
    parser.add_argument("--verbose", "-v", action="store_true", help="debug logging")
    parser.add_argument("--version", action="version", version=f"{__title__} {__version__}")
    return parser


def parse_delete_targets(raw: str | None) -> set[str]:
    if not raw:
        return set()
    targets = {t.strip().lower() for t in raw.split(",") if t.strip()}
    unknown = targets - set(VALID_DELETE_TARGETS)
    if unknown:
        raise ConfigError(f"unknown --delete value(s): {', '.join(unknown)}. Valid: {', '.join(VALID_DELETE_TARGETS)}")
    return targets


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    try:
        load_env(args.env_file)
        token = resolve_token(args.token)
        guild_id = resolve_guild_id(args.guild_id, "TARGET_GUILD_ID")
        custom_deletes = parse_delete_targets(args.delete) if args.mode == "custom" else None
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    if args.mode == "custom" and not custom_deletes:
        log.error("custom mode requires --delete (e.g. --delete messages,channels)")
        return 2

    # Consent gate — wiping is destructive
    consent_given = args.yes or (
        os.environ.get("CONSENT_ACKNOWLEDGED", "").lower() in ("true", "1", "yes")
    )
    if not args.dry_run and not consent_given:
        log.error(
            "Consent required for destructive operations.\n\n"
            "Either:\n"
            "  • Set CONSENT_ACKNOWLEDGED=true in your .env file\n"
            "  • Or pass --yes to confirm you understand the risks\n\n"
            "Always run --dry-run first. See DISCLAIMER.md."
        )
        return 2

    # Build confirmation function
    confirm_fn = None
    if not args.dry_run:
        if args.confirm:
            expected = args.confirm
            confirm_fn = lambda name: name.strip().casefold() == expected.strip().casefold()
        elif sys.stdin.isatty():
            def _prompt(name: str) -> bool:
                typed = input(f"\nType the server name '{name}' to confirm the wipe: ").strip()
                return typed.casefold() == name.strip().casefold()
            confirm_fn = _prompt
        else:
            log.error("non-interactive shell: pass --confirm 'Server Name' or --yes")
            return 2

    log.info("%s %s — wipe mode=%s guild=%d dry_run=%s", __title__, __version__, args.mode, guild_id, args.dry_run)

    async def factory(client):
        runner = WipeRunner(
            client, guild_id,
            mode=args.mode,
            custom_deletes=custom_deletes,
            dry_run=args.dry_run,
            page_delay=args.page_delay,
            confirm_fn=confirm_fn,
        )
        return await runner.run()

    try:
        result = asyncio.run(run_with_client(token, factory, logger=log))
    except WipeAborted as exc:
        log.error("aborted: %s", exc)
        return 2
    except (WipeError, ClientStartupError) as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.warning("interrupted — server may be in a partial state")
        return 130

    print()
    print(result.summary())
    return 3 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
