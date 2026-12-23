"""Backup verification — SHA-256 checksums for backup integrity.

Generates a checksums.json manifest during backup, and provides a verify
command to detect corruption or tampering.

Usage:
  From Python:  from dbk.verify import generate_checksums, verify_backup
  CLI:          python verify.py --backup ./backups/123_20250101
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import get_logger, now_iso

log = get_logger("verify")

CHECKSUM_FILE = "checksums.json"

# Files/dirs to skip when generating checksums
SKIP_PATTERNS = {"checksums.json", "logs", "raw", "__pycache__"}


def _hash_file(path: Path) -> str:
    """SHA-256 hash of a file, read in chunks."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def generate_checksums(backup_path: Path) -> Dict[str, Any]:
    """Walk a backup folder and generate a checksums manifest."""
    backup_path = Path(backup_path)
    checksums: Dict[str, str] = {}
    total_files = 0
    total_bytes = 0

    for item in sorted(backup_path.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(backup_path).as_posix()
        # Skip transient/excluded files
        parts = set(rel.split("/"))
        if parts & SKIP_PATTERNS:
            continue
        if item.name in SKIP_PATTERNS:
            continue
        try:
            checksums[rel] = _hash_file(item)
            total_files += 1
            total_bytes += item.stat().st_size
        except OSError as exc:
            log.warning("could not hash %s: %s", rel, exc)

    manifest = {
        "generated_at": now_iso(),
        "backup_path": str(backup_path),
        "algorithm": "sha256",
        "file_count": total_files,
        "total_bytes": total_bytes,
        "checksums": checksums,
    }

    out = backup_path / CHECKSUM_FILE
    with out.open("w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")

    log.info("checksums written: %d files, %d bytes → %s", total_files, total_bytes, out)
    return manifest


def verify_backup(backup_path: Path) -> Dict[str, Any]:
    """Verify a backup against its checksums manifest.

    Returns a dict with:
      ok: bool          — True if all checksums match
      checked: int      — files checked
      missing: List[str] — files in manifest but not on disk
      corrupted: List[str] — files whose hash doesn't match
      extra: List[str]  — files on disk but not in manifest
      error: Optional[str] — fatal error message
    """
    backup_path = Path(backup_path)
    manifest_path = backup_path / CHECKSUM_FILE

    result: Dict[str, Any] = {
        "ok": False,
        "checked": 0,
        "missing": [],
        "corrupted": [],
        "extra": [],
        "error": None,
    }

    if not manifest_path.is_file():
        result["error"] = f"no {CHECKSUM_FILE} found in {backup_path}"
        return result

    try:
        with manifest_path.open("r", encoding="utf-8") as f:
            manifest = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        result["error"] = f"cannot read checksums: {exc}"
        return result

    expected = manifest.get("checksums", {})
    if not expected:
        result["error"] = "checksums manifest is empty"
        return result

    # Check each expected file
    for rel, expected_hash in expected.items():
        file_path = backup_path / rel
        if not file_path.is_file():
            result["missing"].append(rel)
            continue
        try:
            actual_hash = _hash_file(file_path)
            result["checked"] += 1
            if actual_hash != expected_hash:
                result["corrupted"].append(rel)
        except OSError:
            result["missing"].append(rel)

    # Find extra files not in the manifest
    for item in backup_path.rglob("*"):
        if not item.is_file():
            continue
        rel = item.relative_to(backup_path).as_posix()
        parts = set(rel.split("/"))
        if parts & SKIP_PATTERNS or item.name in SKIP_PATTERNS:
            continue
        if rel not in expected:
            result["extra"].append(rel)

    result["ok"] = not result["missing"] and not result["corrupted"]
    log.info(
        "verify %s: ok=%s checked=%d missing=%d corrupted=%d extra=%d",
        backup_path.name, result["ok"], result["checked"],
        len(result["missing"]), len(result["corrupted"]), len(result["extra"]),
    )
    return result


def format_verify_result(result: Dict[str, Any], backup_name: str = "") -> str:
    """Human-readable verification report."""
    lines = [f"Verification: {backup_name}", ""]
    if result.get("error"):
        lines.append(f"  ERROR: {result['error']}")
        return "\n".join(lines)

    status = "PASS" if result["ok"] else "FAIL"
    lines.append(f"  Status: {status}")
    lines.append(f"  Files checked: {result['checked']}")

    if result["missing"]:
        lines.append(f"  Missing files: {len(result['missing'])}")
        for f in result["missing"][:10]:
            lines.append(f"    - {f}")
        if len(result["missing"]) > 10:
            lines.append(f"    ... and {len(result['missing']) - 10} more")

    if result["corrupted"]:
        lines.append(f"  Corrupted files: {len(result['corrupted'])}")
        for f in result["corrupted"][:10]:
            lines.append(f"    ! {f}")
        if len(result["corrupted"]) > 10:
            lines.append(f"    ... and {len(result['corrupted']) - 10} more")

    if result["extra"]:
        lines.append(f"  Extra files (not in manifest): {len(result['extra'])}")

    return "\n".join(lines)
