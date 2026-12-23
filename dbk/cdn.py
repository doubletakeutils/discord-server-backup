"""CDN asset downloader.

Discord's CDN is separate from the API rate-limit buckets, so it needs its own
care: bounded concurrency, ``Retry-After`` respect, exponential backoff with
jitter, ``.part`` staging so a crash never leaves a half-written file, and
"already on disk" short-circuiting so a resumed backup skips finished media.
"""

from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import aiohttp

from .util import get_logger

USER_AGENT = "DiscordBackupBot (dbk, 1.1)"
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
PERMANENT_STATUS = frozenset({400, 401, 403, 404, 405, 410, 415, 450, 451})


@dataclass
class DownloadStats:
    downloaded: int = 0
    cached: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    failures: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "downloaded": self.downloaded,
            "cached": self.cached,
            "skipped": self.skipped,
            "failed": self.failed,
            "bytes": self.bytes,
            "failures": self.failures[:200],
        }


class _Permanent(Exception):
    """A failure retrying cannot fix (404, 403, oversized)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Retry(Exception):
    """A transient HTTP status; carries the server's Retry-After when given."""

    def __init__(self, reason: str, retry_after: Optional[float] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class CDNDownloader:
    """Concurrent, resumable downloader rooted in one backup folder."""

    def __init__(
        self,
        *,
        concurrency: int = 5,
        max_retries: int = 5,
        timeout: float = 120.0,
        total_timeout: float = 1800.0,
    ) -> None:
        self.stats = DownloadStats()
        self.max_retries = max(1, max_retries)
        self._timeout = aiohttp.ClientTimeout(total=total_timeout, sock_read=timeout)
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._session: Optional[aiohttp.ClientSession] = None
        self._log = get_logger("cdn")

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def __aenter__(self) -> "CDNDownloader":
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def open(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                headers={"User-Agent": USER_AGENT},
            )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # ------------------------------------------------------------------ #
    # public API
    # ------------------------------------------------------------------ #
    async def fetch(self, url: Optional[str], dest: Path, *, max_bytes: Optional[int] = None) -> tuple[bool, str]:
        """Download ``url`` to ``dest``. Returns ``(ok, reason)``.

        An existing non-empty ``dest`` short-circuits, which is what makes a
        resumed backup cheap: the scrape re-runs, the media does not.
        """
        dest = Path(dest)
        if not url:
            self.stats.skipped += 1
            return False, "no_url"

        if dest.is_file() and dest.stat().st_size > 0:
            self.stats.cached += 1
            return True, "cached"

        async with self._semaphore:
            if self._session is None or self._session.closed:
                await self.open()
            return await self._fetch_with_retries(url, dest, max_bytes)

    async def fetch_many(self, work: list[tuple[Optional[str], Path]]) -> list[tuple[bool, str]]:
        """``fetch`` every ``(url, dest)`` pair, bounded by the semaphore."""
        return list(await asyncio.gather(*(self.fetch(url, dest) for url, dest in work)))

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    async def _fetch_with_retries(self, url: str, dest: Path, max_bytes: Optional[int]) -> tuple[bool, str]:
        delay = 1.0
        last_reason = "unknown_error"

        for attempt in range(1, self.max_retries + 1):
            try:
                return await self._fetch_once(url, dest, max_bytes)
            except asyncio.CancelledError:
                raise
            except _Permanent as exc:
                self.stats.failed += 1
                self._record_failure(url, exc.reason)
                return False, exc.reason
            except (_Retry, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", None) or f"{type(exc).__name__}: {exc}"
                last_reason = str(reason)[:200]
                if attempt >= self.max_retries:
                    break
                hint = getattr(exc, "retry_after", None)
                wait = hint if hint is not None else delay + random.uniform(0, delay * 0.4)
                wait = min(max(wait, 0.5), 120.0)
                self._log.debug(
                    "download retry %d/%d in %.1fs (%s)", attempt, self.max_retries - 1, wait, last_reason
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, 60.0)

        self.stats.failed += 1
        self._record_failure(url, last_reason)
        return False, last_reason

    async def _fetch_once(self, url: str, dest: Path, max_bytes: Optional[int]) -> tuple[bool, str]:
        # Caller holds the semaphore and has opened the session.
        assert self._session is not None
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.part")

        async with self._session.get(url) as response:
            status = response.status
            if status == 429:
                raise _Retry("http_429", _retry_after(response))
            if status in RETRYABLE_STATUS or status >= 500:
                raise _Retry(f"http_{status}", _retry_after(response))
            if status != 200:
                raise _Permanent(f"http_{status}")

            declared = response.content_length
            if max_bytes and declared and declared > max_bytes:
                raise _Permanent(f"too_large:{declared}")

            written = 0
            with tmp.open("wb") as handle:
                async for chunk in response.content.iter_chunked(1 << 16):
                    written += len(chunk)
                    if max_bytes and written > max_bytes:
                        handle.close()
                        tmp.unlink(missing_ok=True)
                        raise _Permanent(f"too_large:{written}")
                    handle.write(chunk)

        if written == 0 and declared:
            tmp.unlink(missing_ok=True)
            raise _Retry("empty_body", None)

        os.replace(tmp, dest)
        self.stats.downloaded += 1
        self.stats.bytes += written
        return True, "downloaded"

    def _record_failure(self, url: str, reason: str) -> None:
        self._log.debug("download failed (%s): %s", reason, url[:180])
        if len(self.stats.failures) < 200:
            self.stats.failures.append({"url": url[:300], "reason": reason})


def _retry_after(response: aiohttp.ClientResponse) -> Optional[float]:
    raw = response.headers.get("Retry-After") or response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None
