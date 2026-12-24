#!/usr/bin/env python3
"""Manage scheduled backups via Windows Task Scheduler.

    python schedule.py --list                                  # show all scheduled backups
    python schedule.py --create --guild-id 123 --daily --time 03:00
    python schedule.py --create --guild-id 123 --weekly --time 02:00 --root D:\\Backups
    python schedule.py --delete --guild-id 123
    python schedule.py --run-now --guild-id 123

Requires Windows. Tasks run only when you are logged in (no password stored).
The bot token is read from .env at backup time — never embedded in the task.
"""

from __future__ import annotations

import argparse
import sys

from dbk import __title__, __version__
from dbk.scheduler import (
    SCHEDULE_TYPES,
    SchedulerError,
    create_task,
    delete_task,
    format_task_list,
    list_tasks,
    run_task_now,
)
from dbk.util import setup_logging

EPILOG = """schedules:
  MINUTE   every 30 minutes
  HOURLY   every hour
  DAILY    every day at --time (default 03:00)
  WEEKLY   every Sunday at --time
  MONTHLY  first day of month at --time
  ONCE     one time at --time

examples:
  python schedule.py --create --guild-id 123 --daily --time 03:00
  python schedule.py --create --guild-id 123 --weekly --time 02:00 --root D:\\Backups
  python schedule.py --list
  python schedule.py --run-now --guild-id 123
  python schedule.py --delete --guild-id 123
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="schedule.py",
        description="Manage scheduled backups via Windows Task Scheduler.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", "-l", action="store_true", help="list all scheduled backup tasks")
    action.add_argument("--create", "-c", action="store_true", help="create a scheduled backup")
    action.add_argument("--delete", "-d", action="store_true", help="delete a scheduled backup")
    action.add_argument("--run-now", "-r", action="store_true", help="run a scheduled backup immediately")

    parser.add_argument("--guild-id", "-g", help="Discord guild/server ID")
    parser.add_argument("--schedule", "-s", choices=[s.lower() for s in SCHEDULE_TYPES],
                        default="daily", help="schedule frequency (default: daily)")
    parser.add_argument("--time", "-t", default="03:00", help="HH:MM 24h time (default: 03:00)")
    parser.add_argument("--root", help="backups root directory")
    parser.add_argument("--env-file", help="path to .env file with DISCORD_BOT_TOKEN")
    parser.add_argument("--extra-args", help="extra arguments passed to backup.py")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--version", action="version", version=f"{__title__} {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    try:
        if args.list:
            tasks = list_tasks()
            print(format_task_list(tasks))
            return 0

        if not args.guild_id:
            log.error("--guild-id is required for this action")
            return 2

        if args.create:
            task = create_task(
                args.guild_id,
                schedule=args.schedule.upper(),
                time=args.time,
                backups_root=args.root or "",
                token_env_file=args.env_file or "",
                extra_args=args.extra_args or "",
            )
            print()
            print("Scheduled backup created:")
            print(task.summary())
            print()
            print("The task runs only when you are logged in.")
            print("Make sure DISCORD_BOT_TOKEN is set in your .env file.")
            return 0

        elif args.delete:
            if delete_task(args.guild_id):
                print(f"Deleted scheduled backup for guild {args.guild_id}.")
                return 0
            print(f"No scheduled backup found for guild {args.guild_id}.")
            return 1

        else:  # run-now
            run_task_now(args.guild_id)
            print(f"Triggered backup for guild {args.guild_id}. Check Task Scheduler for progress.")
            return 0

    except SchedulerError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
