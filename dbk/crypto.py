"""AES-256-GCM encryption for backup folders at rest.

Uses the ``cryptography`` library (Fernet-style authenticated encryption).
Each backup folder can be encrypted with a passphrase; the key is derived
with PBKDF2-HMAC-SHA256 (600k iterations). Encrypted files get a ``.enc``
extension and a ``.encrypted`` marker file is placed in the folder root.

Usage:
  From Python:  from dbk.crypto import encrypt_folder, decrypt_folder
  CLI:          python encrypt.py --backup ./backups/123 --encrypt
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .util import get_logger, now_iso

log = get_logger("crypto")

MARKER_FILE = ".encrypted"
ENC_EXT = ".enc"
CHUNK_SIZE = 65536  # 64 KiB chunks for streaming encryption
PBKDF2_ITERATIONS = 600_000
SALT_SIZE = 16
NONCE_SIZE = 12  # GCM standard nonce size
TAG_SIZE = 16   # GCM authentication tag


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    """Derive a 256-bit key from a passphrase using PBKDF2-HMAC-SHA256."""
    return hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=32,
    )


def _get_cipher():
    """Import cryptography lazily so the rest of the app works without it."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM
    except ImportError as exc:
        raise RuntimeError(
            "Encryption requires the 'cryptography' package. "
            "Install it with: pip install cryptography"
        ) from exc


def is_encrypted(backup_path: Path) -> bool:
    """True if the backup folder has been encrypted."""
    return (Path(backup_path) / MARKER_FILE).is_file()


def _read_marker(backup_path: Path) -> Optional[Dict[str, Any]]:
    marker = Path(backup_path) / MARKER_FILE
    if not marker.is_file():
        return None
    try:
        with marker.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _write_marker(backup_path: Path, salt_b64: str) -> None:
    marker = {
        "version": 1,
        "algorithm": "AES-256-GCM",
        "kdf": "PBKDF2-HMAC-SHA256",
        "iterations": PBKDF2_ITERATIONS,
        "salt": salt_b64,
        "encrypted_at": now_iso(),
    }
    path = Path(backup_path) / MARKER_FILE
    with path.open("w", encoding="utf-8") as f:
        json.dump(marker, f, indent=2)
        f.write("\n")


def _encrypt_file(src: Path, dst: Path, key: bytes) -> None:
    """Encrypt a single file with AES-256-GCM, streaming in chunks."""
    AESGCM = _get_cipher()
    aes = AESGCM(key)
    nonce = secrets.token_bytes(NONCE_SIZE)

    with src.open("rb") as fin, dst.open("wb") as fout:
        fout.write(nonce)
        while True:
            chunk = fin.read(CHUNK_SIZE)
            if not chunk:
                break
            ct = aes.encrypt(nonce, chunk, None)
            fout.write(len(ct).to_bytes(4, "big"))
            fout.write(ct)
            # Rotate nonce for next chunk (increment last 4 bytes)
            nonce = nonce[:-4] + (int.from_bytes(nonce[-4:], "big") + 1).to_bytes(4, "big")


def _decrypt_file(src: Path, dst: Path, key: bytes) -> None:
    """Decrypt a single .enc file back to its original form."""
    AESGCM = _get_cipher()
    aes = AESGCM(key)

    with src.open("rb") as fin, dst.open("wb") as fout:
        nonce = fin.read(NONCE_SIZE)
        if len(nonce) < NONCE_SIZE:
            raise ValueError(f"{src.name}: truncated encrypted file")
        while True:
            len_bytes = fin.read(4)
            if not len_bytes:
                break
            ct_len = int.from_bytes(len_bytes, "big")
            ct = fin.read(ct_len)
            if len(ct) < ct_len:
                raise ValueError(f"{src.name}: truncated ciphertext")
            pt = aes.decrypt(nonce, ct, None)
            fout.write(pt)
            nonce = nonce[:-4] + (int.from_bytes(nonce[-4:], "big") + 1).to_bytes(4, "big")


def _iter_files(backup_path: Path, *, include_marker: bool = False) -> List[Path]:
    """All files in a backup folder, skipping transient dirs."""
    skip_dirs = {"__pycache__", "logs", ".git"}
    files: List[Path] = []
    for item in sorted(backup_path.rglob("*")):
        if not item.is_file():
            continue
        rel_parts = set(item.relative_to(backup_path).parts)
        if rel_parts & skip_dirs:
            continue
        if item.name == MARKER_FILE and not include_marker:
            continue
        files.append(item)
    return files


def encrypt_folder(backup_path: Path, passphrase: str) -> Dict[str, Any]:
    """Encrypt every file in a backup folder with AES-256-GCM.

    Returns a summary dict. Original files are replaced with .enc versions.
    """
    backup_path = Path(backup_path)
    if not backup_path.is_dir():
        raise ValueError(f"not a directory: {backup_path}")
    if is_encrypted(backup_path):
        raise ValueError(f"already encrypted: {backup_path}")
    if not passphrase or len(passphrase) < 8:
        raise ValueError("passphrase must be at least 8 characters")

    salt = secrets.token_bytes(SALT_SIZE)
    key = _derive_key(passphrase, salt)
    salt_b64 = base64.b64encode(salt).decode("ascii")

    files = _iter_files(backup_path)
    encrypted = 0
    total_bytes = 0
    errors: List[Dict[str, str]] = []

    for src in files:
        rel = src.relative_to(backup_path)
        dst = src.with_name(src.name + ENC_EXT)
        try:
            _encrypt_file(src, dst, key)
            total_bytes += src.stat().st_size
            src.unlink()
            encrypted += 1
        except Exception as exc:
            errors.append({"file": str(rel), "error": str(exc)})
            # Clean up partial output
            if dst.exists():
                try:
                    dst.unlink()
                except OSError:
                    pass

    _write_marker(backup_path, salt_b64)

    result = {
        "ok": len(errors) == 0,
        "encrypted": encrypted,
        "total_bytes": total_bytes,
        "errors": errors,
        "path": str(backup_path),
    }
    log.info("encrypted %s: %d files, %d bytes, %d errors", backup_path.name, encrypted, total_bytes, len(errors))
    return result


def decrypt_folder(backup_path: Path, passphrase: str) -> Dict[str, Any]:
    """Decrypt an encrypted backup folder back to plaintext.

    Returns a summary dict. .enc files are replaced with originals.
    """
    backup_path = Path(backup_path)
    marker = _read_marker(backup_path)
    if marker is None:
        raise ValueError(f"not an encrypted backup: {backup_path}")

    try:
        salt = base64.b64decode(marker["salt"])
    except (KeyError, ValueError) as exc:
        raise ValueError(f"corrupt marker file: {exc}") from exc

    key = _derive_key(passphrase, salt)

    enc_files = [f for f in _iter_files(backup_path) if f.name.endswith(ENC_EXT)]
    decrypted = 0
    errors: List[Dict[str, str]] = []

    for src in enc_files:
        # Remove .enc extension to get original name
        dst = src.with_name(src.name[:-len(ENC_EXT)])
        try:
            _decrypt_file(src, dst, key)
            src.unlink()
            decrypted += 1
        except Exception as exc:
            errors.append({"file": src.name, "error": str(exc)})
            if dst.exists():
                try:
                    dst.unlink()
                except OSError:
                    pass

    # Remove marker only if everything decrypted cleanly
    if not errors:
        marker_path = backup_path / MARKER_FILE
        try:
            marker_path.unlink()
        except OSError:
            pass

    result = {
        "ok": len(errors) == 0,
        "decrypted": decrypted,
        "errors": errors,
        "path": str(backup_path),
    }
    log.info("decrypted %s: %d files, %d errors", backup_path.name, decrypted, len(errors))
    return result


def change_passphrase(backup_path: Path, old_passphrase: str, new_passphrase: str) -> Dict[str, Any]:
    """Re-encrypt a backup folder with a new passphrase."""
    # Decrypt with old, then encrypt with new
    dec = decrypt_folder(backup_path, old_passphrase)
    if not dec["ok"]:
        return {"ok": False, "errors": dec["errors"], "stage": "decrypt"}
    enc = encrypt_folder(backup_path, new_passphrase)
    return {"ok": enc["ok"], "errors": enc.get("errors", []), "stage": "encrypt"}


def format_result(result: Dict[str, Any], action: str = "encrypt") -> str:
    """Human-readable summary of an encrypt/decrypt operation."""
    lines = [f"Backup {action}: {result.get('path', '?')}", ""]
    if action == "encrypt":
        lines.append(f"  Files encrypted: {result.get('encrypted', 0)}")
        lines.append(f"  Total size: {result.get('total_bytes', 0):,} bytes")
    else:
        lines.append(f"  Files decrypted: {result.get('decrypted', 0)}")
    errors = result.get("errors", [])
    if errors:
        lines.append(f"  Errors: {len(errors)}")
        for e in errors[:10]:
            lines.append(f"    {e.get('file', '?')}: {e.get('error', '?')}")
    status = "OK" if result.get("ok") else "FAILED"
    lines.append(f"\n  Status: {status}")
    return "\n".join(lines)
