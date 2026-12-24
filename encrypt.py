#!/usr/bin/env python3
"""Encrypt or decrypt backup folders with AES-256-GCM.

    python encrypt.py --backup ./backups/123_20250101 --encrypt
    python encrypt.py --backup ./backups/123_20250101 --decrypt
    python encrypt.py --backup ./backups/123_20250101 --change-passphrase

The passphrase is prompted interactively (never stored on disk).
Encrypted files get a .enc extension; a .encrypted marker file is created.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from dbk import __title__, __version__
from dbk.crypto import decrypt_folder, encrypt_folder, format_result, is_encrypted
from dbk.util import setup_logging


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="encrypt.py",
        description="Encrypt or decrypt backup folders with AES-256-GCM.",
    )
    parser.add_argument("--backup", "-b", required=True, help="backup folder to encrypt/decrypt")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--encrypt", "-e", action="store_true", help="encrypt the backup folder")
    group.add_argument("--decrypt", "-d", action="store_true", help="decrypt the backup folder")
    group.add_argument("--change-passphrase", "-c", action="store_true", help="change the encryption passphrase")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--version", action="version", version=f"{__title__} {__version__}")
    return parser


def _prompt_passphrase(confirm: bool = True) -> str:
    """Prompt for a passphrase (with optional confirmation)."""
    while True:
        pw = getpass.getpass("Passphrase (min 8 chars): ")
        if len(pw) < 8:
            print("Passphrase must be at least 8 characters.", file=sys.stderr)
            continue
        if confirm:
            pw2 = getpass.getpass("Confirm passphrase: ")
            if pw != pw2:
                print("Passphrases do not match.", file=sys.stderr)
                continue
        return pw


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    backup_path = Path(args.backup)
    if not backup_path.is_dir():
        log.error("not a directory: %s", backup_path)
        return 2

    try:
        if args.encrypt:
            if is_encrypted(backup_path):
                log.error("already encrypted: %s", backup_path)
                return 2
            passphrase = _prompt_passphrase(confirm=True)
            result = encrypt_folder(backup_path, passphrase)
            print()
            print(format_result(result, "encryption"))
            return 0 if result["ok"] else 1

        elif args.decrypt:
            if not is_encrypted(backup_path):
                log.error("not encrypted: %s", backup_path)
                return 2
            passphrase = getpass.getpass("Passphrase: ")
            result = decrypt_folder(backup_path, passphrase)
            print()
            print(format_result(result, "decryption"))
            return 0 if result["ok"] else 1

        else:  # change-passphrase
            if not is_encrypted(backup_path):
                log.error("not encrypted: %s", backup_path)
                return 2
            old_pw = getpass.getpass("Current passphrase: ")
            new_pw = _prompt_passphrase(confirm=True)
            from dbk.crypto import change_passphrase
            result = change_passphrase(backup_path, old_pw, new_pw)
            print()
            if result["ok"]:
                print("Passphrase changed successfully.")
                return 0
            print(f"Failed at {result.get('stage', '?')} stage:")
            for e in result.get("errors", []):
                print(f"  {e}")
            return 1

    except ValueError as exc:
        log.error("%s", exc)
        return 2
    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
