#!/usr/bin/env python3
"""Verify backup integrity using SHA-256 checksums.

    python verify.py --backup ./backups/123_20250101
    python verify.py --backups ./backups          # verify all backups
    python verify.py --backup ./backups/123 --generate  # generate checksums
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dbk import __title__, __version__
from dbk.util import setup_logging
from dbk.verify import format_verify_result, generate_checksums, verify_backup


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify.py",
        description="Verify backup integrity using SHA-256 checksums.",
    )
    parser.add_argument("--backup", "-b", help="backup folder to verify")
    parser.add_argument("--backups", help="verify all backups under this root")
    parser.add_argument("--generate", "-g", action="store_true", help="generate checksums instead of verifying")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--version", action="version", version=f"{__title__} {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    if args.generate:
        if args.backup:
            targets = [Path(args.backup)]
        elif args.backups:
            root = Path(args.backups)
            targets = [p for p in root.iterdir() if p.is_dir() and (p / "manifest.json").is_file()]
        else:
            log.error("specify --backup or --backups")
            return 2

        for target in targets:
            log.info("generating checksums for %s", target)
            generate_checksums(target)
        return 0

    # Verify mode
    if args.backup:
        targets = [Path(args.backup)]
    elif args.backups:
        root = Path(args.backups)
        targets = [p for p in root.iterdir() if p.is_dir() and (p / "manifest.json").is_file()]
    else:
        log.error("specify --backup or --backups")
        return 2

    if not targets:
        log.error("no backups found")
        return 2

    all_ok = True
    for target in targets:
        result = verify_backup(target)
        print(format_verify_result(result, target.name))
        print()
        if not result["ok"]:
            all_ok = False

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
