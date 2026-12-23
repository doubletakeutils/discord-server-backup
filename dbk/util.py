"""Shared helpers: logging, JSON I/O, filename hygiene, pacing and retry.

Nothing in here talks to the network; see :mod:`dbk.cdn` for the downloader and
:func:`retry_async` for wrapping discord.py / aiohttp calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, List, Optional, Sequence, TypeVar

try:  # keeps the read-side tooling usable without the dependency installed
    import discord
except Exception:  # pragma: no cover
    discord = None  # type: ignore[assignment]

LOG_ROOT = "dbk"
T = TypeVar("T")

_INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_REPEATED_UNDERSCORE = re.compile(r"_{2,}")


# --------------------------------------------------------------------------- #
# logging
# --------------------------------------------------------------------------- #
def setup_logging(*, verbose: bool = False, log_file: Optional[Path] = None) -> logging.Logger:
    """Configure the ``dbk`` logger (console always, file when asked)."""
    root = logging.getLogger(LOG_ROOT)
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.propagate = False

    console = next((h for h in root.handlers if getattr(h, "_dbk_console", False)), None)
    if console is None:
        console = logging.StreamHandler(stream=sys.stdout)
        console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"))
        setattr(console, "_dbk_console", True)
        root.addHandler(console)

    if log_file is not None:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        existing = next((h for h in root.handlers if getattr(h, "_dbk_file", None) == str(log_file)), None)
        if existing is None:
            handler = logging.FileHandler(log_file, encoding="utf-8")
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            setattr(handler, "_dbk_file", str(log_file))
            root.addHandler(handler)

    return root


def get_logger(suffix: str = "") -> logging.Logger:
    return logging.getLogger(f"{LOG_ROOT}.{suffix}" if suffix else LOG_ROOT)


# --------------------------------------------------------------------------- #
# time
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def folder_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def parse_dt(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 string or datetime into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def utc_stamp(value: Any) -> str:
    """``2025-04-12 14:30 UTC`` for message prefixes."""
    parsed = parse_dt(value)
    if parsed is None:
        return "unknown time"
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------- #
# JSON I/O
# --------------------------------------------------------------------------- #
def _json_default(value: Any) -> Any:
    if isinstance(value, set):
        return sorted(value, key=str)
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    return str(value)


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2) -> None:
    """Write JSON via a temp file + ``os.replace`` so a crash never truncates."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=indent, default=_json_default)
        fh.write("\n")
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    path = Path(path)
    if not path.is_file():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        get_logger("io").warning("could not read %s: %s", path, exc)
        return default


def append_jsonl(path: Path, rows: Sequence[Any]) -> None:
    """Append records to a crash-safe journal (one JSON object per line)."""
    if not rows:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=_json_default))
            fh.write("\n")
        fh.flush()


def read_jsonl(path: Path) -> List[Any]:
    path = Path(path)
    if not path.is_file():
        return []
    rows: List[Any] = []
    bad = 0
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1
    if bad:
        get_logger("io").warning("%s: skipped %d corrupt journal line(s)", path.name, bad)
    return rows


# --------------------------------------------------------------------------- #
# names / sizes
# --------------------------------------------------------------------------- #
def safe_filename(name: str, *, fallback: str = "file", max_length: int = 90) -> str:
    """Strip characters Windows rejects and keep the extension intact."""
    cleaned = _INVALID_FILENAME.sub("_", str(name or ""))
    cleaned = _REPEATED_UNDERSCORE.sub("_", cleaned).strip(" .")
    if not cleaned:
        return fallback
    stem, dot, ext = cleaned.rpartition(".")
    if dot and stem and 0 < len(ext) <= 8:
        keep = max(1, max_length - len(ext) - 1)
        cleaned = f"{stem[:keep]}.{ext}"
    else:
        cleaned = cleaned[:max_length]
    return cleaned.strip(" .") or fallback


def human_bytes(count: Optional[float]) -> str:
    value = float(count or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TiB"


def dir_size(path: Path) -> int:
    total = 0
    for child in Path(path).rglob("*"):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


def chunked(sequence: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for start in range(0, len(sequence), max(1, size)):
        yield sequence[start : start + size]


def rel_posix(path: Path, root: Path) -> str:
    """Backup-relative POSIX path, which is what the viewer matches on."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


# --------------------------------------------------------------------------- #
# pacing / retry
# --------------------------------------------------------------------------- #
class RateLimiter:
    """Minimum interval between two operations, shared by every caller."""

    def __init__(self, interval: float) -> None:
        self.interval = max(0.0, float(interval or 0.0))
        self._next_at = 0.0

    async def wait(self) -> None:
        if self.interval <= 0:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if now < self._next_at:
            await asyncio.sleep(self._next_at - now)
            now = loop.time()
        self._next_at = now + self.interval


RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def _status_of(exc: BaseException) -> Optional[int]:
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    response = getattr(exc, "response", None)
    status = getattr(response, "status", None)
    return status if isinstance(status, int) else None


def is_retryable(exc: BaseException) -> bool:
    """429s, 5xx, timeouts, socket resets - but never a 403/404/400."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    status = _status_of(exc)
    if status is not None:
        return status in RETRYABLE_STATUS or status >= 500
    if getattr(exc, "code", None) in {"ECONNRESET", "ETIMEDOUT"}:  # pragma: no cover
        return True
    module = type(exc).__module__ or ""
    if module.startswith("aiohttp"):
        # ServerDisconnectedError / ClientConnectionError / ClientOSError
        return not module.endswith("client_exceptions") or "Connector" in type(exc).__name__
    return False


def retry_after_seconds(exc: BaseException) -> Optional[float]:
    """Honour ``Retry-After`` (aiohttp/discord) or discord's ``retry_after``."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        for key in ("Retry-After", "retry-after"):
            try:
                raw = headers.get(key)
            except Exception:  # pragma: no cover
                raw = None
            if raw:
                try:
                    return max(0.0, float(raw))
                except (TypeError, ValueError):
                    pass
    for attr in ("retry_after", "_retry_after"):
        value = getattr(exc, attr, None)
        if isinstance(value, (int, float)):
            return max(0.0, float(value))
    return None


async def retry_async(
    operation: Callable[[], Any],
    *,
    label: str,
    attempts: int = 5,
    base: float = 1.0,
    max_delay: float = 60.0,
    logger: Optional[logging.Logger] = None,
) -> Any:
    """Run ``operation`` with exponential backoff + jitter and Retry-After respect."""
    log = logger or get_logger()
    delay = max(0.1, base)
    last: Optional[BaseException] = None

    for attempt in range(1, max(1, attempts) + 1):
        try:
            return await operation()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised below when not retryable
            last = exc
            if attempt >= attempts or not is_retryable(exc):
                raise
            wait = retry_after_seconds(exc)
            if wait is None:
                wait = delay + random.uniform(0, delay * 0.35)
            wait = min(wait, max_delay)
            log.warning("%s failed (%s: %s) - retry %d/%d in %.1fs", label, type(exc).__name__, exc, attempt, attempts - 1, wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, max_delay)

    if last is not None:  # pragma: no cover - defensive
        raise last
    raise RuntimeError(f"{label}: retry loop produced no result")


async def gather_limited(coros: Iterable[Any], limit: int) -> List[Any]:
    """``asyncio.gather`` over an existing list, bounded by a semaphore."""
    semaphore = asyncio.Semaphore(max(1, limit))

    async def run(coro: Any) -> Any:
        async with semaphore:
            return await coro

    return await asyncio.gather(*(run(c) for c in coros), return_exceptions=True)


def describe_exception(exc: BaseException) -> str:
    status = _status_of(exc)
    code = getattr(exc, "code", None)
    parts = [type(exc).__name__]
    if status is not None:
        parts.append(f"HTTP {status}")
    if code not in (None, status):
        parts.append(f"code={code}")
    detail = str(exc).strip()
    if detail:
        parts.append(detail[:220])
    return " | ".join(parts)
