"""Headless job orchestration for the GUI.

The UI never touches discord.py. It builds the *same* option namespaces the CLI
uses -- defaults are parsed from the real CLI parsers, so the GUI cannot drift
from `backup.py` / `restore.py` -- and the engine reports progress as plain
dicts plus ordinary log records.

Threading model:

    Tk thread ──queue──▶ JobRunner (worker thread, own event loop) ──▶ discord.py

Cancellation is delivered with ``loop.call_soon_threadsafe``; the runners'
``finally`` blocks still run, so a cancelled backup is finalised as ``partial``
instead of being left half-written.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .backup_core import BackupRunner
from .backupdir import BackupDir
from .client import run_with_client
from .restore_core import RestoreAborted, RestoreRunner
from .util import describe_exception, get_logger, human_bytes

Event = Dict[str, Any]
Emit = Callable[[Event], None]
ConfirmFn = Callable[[str, bool], bool]

# The CLI scripts live next to the package; make them importable in any cwd.
_TOOL_DIR = Path(__file__).resolve().parent.parent
if str(_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOL_DIR))

try:
    import backup as backup_cli  # noqa: E402  (path set up above)
    import restore as restore_cli  # noqa: E402
    import wipe as wipe_cli  # noqa: E402
    import verify as verify_cli  # noqa: E402
except ModuleNotFoundError as exc:  # pragma: no cover - packaging guard
    raise ImportError(
        "backup.py, restore.py, wipe.py and verify.py must be importable next to the dbk package; "
        "the frozen build needs --hidden-import for each"
    ) from exc

# Parsing an empty argv can only ever yield defaults, so this is drift-free.
_BASE_BACKUP = backup_cli.build_parser().parse_args([])
_BASE_RESTORE = restore_cli.build_parser().parse_args([])
_BASE_WIPE = wipe_cli.build_parser().parse_args([])


class JobError(RuntimeError):
    """The job could not be started (already running, bad options)."""


# --------------------------------------------------------------------------- #
# option namespaces
# --------------------------------------------------------------------------- #
def build_backup_args(**overrides: Any) -> argparse.Namespace:
    args = argparse.Namespace(**vars(_BASE_BACKUP))
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def build_restore_args(**overrides: Any) -> argparse.Namespace:
    args = argparse.Namespace(**vars(_BASE_RESTORE))
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def build_wipe_args(**overrides: Any) -> argparse.Namespace:
    args = argparse.Namespace(**vars(_BASE_WIPE))
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


# --------------------------------------------------------------------------- #
# backup discovery (used by the restore tab + backups tab)
# --------------------------------------------------------------------------- #
def list_backups(root: str | Path) -> List[dict]:
    """Every backup folder under ``root``, newest first. Manifest-only, so fast."""
    base = Path(root).expanduser()
    rows: List[dict] = []
    if not base.is_dir():
        return rows

    for child in sorted(base.iterdir()):
        if not child.is_dir() or not (child / "manifest.json").is_file():
            continue
        try:
            backup = BackupDir(child)
        except Exception:  # noqa: BLE001 - a broken folder must not break the list
            continue
        counts = dict(backup.manifest.get("counts") or {})
        try:
            modified = child.stat().st_mtime
        except OSError:
            modified = 0.0
        rows.append(
            {
                "path": child,
                "name": child.name,
                "guild_name": backup.guild_name,
                "guild_id": backup.guild_id or "",
                "state": str(backup.manifest.get("state") or "unknown"),
                "created_at": str(backup.manifest.get("created_at") or ""),
                "messages": counts.get("messages"),
                "channels": counts.get("channels"),
                "threads": counts.get("threads"),
                "roles": counts.get("roles"),
                "members": counts.get("members"),
                "media_bytes": counts.get("media_bytes"),
                "modified": modified,
                "messages_known": "messages" in counts,
            }
        )

    rows.sort(key=lambda row: row["modified"], reverse=True)
    return rows


def backup_label(row: dict) -> str:
    when = (row.get("created_at") or "")[:16].replace("T", " ")
    if not when:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row.get("modified") or 0))
    messages = row.get("messages")
    message_text = f"{messages:,} msgs" if isinstance(messages, int) else "msgs ?"
    state = row.get("state") or "?"
    return f"{row.get('guild_name') or 'unknown server'} — {when} — {message_text} — {state}"


def backup_details(row: dict) -> str:
    counts = ", ".join(
        f"{label} {row.get(key)}"
        for key, label in (("roles", "roles"), ("channels", "channels"), ("threads", "threads"), ("members", "members"))
        if isinstance(row.get(key), int)
    )
    media = row.get("media_bytes")
    media_text = human_bytes(media) if isinstance(media, (int, float)) else "not recorded"
    messages = row.get("messages")
    message_text = f"{messages:,} messages" if isinstance(messages, int) else "messages not counted"
    return (
        f"{row.get('guild_name') or 'unknown server'} — {message_text}, state {row.get('state') or '?'}\n"
        f"{counts}\nmedia {media_text}\nsource id {row.get('guild_id') or '?'}\n{row['path']}"
    )


# --------------------------------------------------------------------------- #
# runner
# --------------------------------------------------------------------------- #
class JobRunner:
    """Runs exactly one backup/restore/probe at a time in a worker thread."""

    def __init__(self, emit: Emit) -> None:
        self._emit_raw = emit
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._outer: Optional[asyncio.Task] = None
        self._work: Optional[asyncio.Task] = None
        self._client: Any = None

        self.state = "idle"  # idle | running | done | failed | aborted | cancelled
        self.label = ""
        self.result: Any = None
        self.error: Optional[BaseException] = None
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None

    # ------------------------------------------------------------------ #
    # public entry points
    # ------------------------------------------------------------------ #
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def start_backup(self, args: argparse.Namespace, token: str) -> None:
        args.on_event = self._emit
        label = f"Backup of guild {getattr(args, 'guild_id', '?')}"

        def factory(client: Any) -> Any:
            return BackupRunner(client, args).run()

        self._start(factory, token, label)

    def start_restore(
        self,
        args: argparse.Namespace,
        token: str,
        backup: BackupDir,
        confirm: Optional[ConfirmFn] = None,
    ) -> None:
        args.on_event = self._emit
        label = f"Restore of {backup.guild_name}"

        def factory(client: Any) -> Any:
            runner = RestoreRunner(client, args, backup)
            if confirm is not None:

                async def confirm_async(guild_name: str, need_wipe: bool) -> bool:
                    return bool(confirm(guild_name, need_wipe))

                runner.confirm_fn = confirm_async
            return runner.run()

        self._start(factory, token, label)

    def start_probe(self, token: str) -> None:
        """Connect, report the bot identity + the servers it is in. Changes nothing."""

        async def factory(client: Any) -> Dict[str, Any]:
            user = client.user
            guilds = sorted(((g.name, str(g.id)) for g in client.guilds), key=lambda item: item[0].lower())
            return {
                "user": f"{user}",
                "id": str(getattr(user, "id", "")),
                "guild_count": len(guilds),
                "guilds": guilds,
            }

        self._start(factory, token, "Connection test")

    def start_compare(self, mode: str, *, token: str = "",
                      backup_a: str = "", backup_b: str = "",
                      backup: str = "", live_guild: str = "", verify_live: str = "",
                      live_a: str = "", live_b: str = "",
                      include_messages: bool = True, message_limit: int = 0,
                      sample_limit: int = 5) -> None:
        """Run a comparison. Mode A is offline (no token); B/C/D need a connection."""
        from .compare import (
            MODE_DESCRIPTIONS,
            diff_snapshots,
            snapshot_from_backup,
            snapshot_from_live,
        )

        label = f"Compare mode {mode}: {MODE_DESCRIPTIONS.get(mode, mode)}"

        if mode == "A":
            # Offline: two backup folders, no Discord connection needed
            def offline_run() -> Any:
                snap_a = snapshot_from_backup(Path(backup_a))
                snap_b = snapshot_from_backup(Path(backup_b))
                return diff_snapshots(
                    snap_a, snap_b,
                    mode=mode,
                    mode_description=MODE_DESCRIPTIONS[mode],
                    include_messages=include_messages,
                    message_sample_limit=sample_limit,
                )

            self._start_offline(offline_run, label)
            return

        # Modes B/C/D: need a live Discord connection
        async def factory(client: Any) -> Any:
            if mode in ("B", "C"):
                guild_id = int(verify_live or live_guild)
                snap_a = snapshot_from_backup(Path(backup))
                snap_b = await snapshot_from_live(
                    client, guild_id,
                    include_messages=include_messages,
                    message_limit=message_limit,
                )
            elif mode == "D":
                snap_a = await snapshot_from_live(
                    client, int(live_a),
                    include_messages=include_messages,
                    message_limit=message_limit,
                )
                snap_b = await snapshot_from_live(
                    client, int(live_b),
                    include_messages=include_messages,
                    message_limit=message_limit,
                )
            else:
                raise JobError(f"unknown compare mode: {mode}")

            return diff_snapshots(
                snap_a, snap_b,
                mode=mode,
                mode_description=MODE_DESCRIPTIONS[mode],
                include_messages=include_messages,
                message_sample_limit=sample_limit,
            )

        self._start(factory, token, label)

    def start_wipe(
        self,
        args: argparse.Namespace,
        token: str,
        confirm: Optional[Callable[[str], bool]] = None,
    ) -> None:
        """Run a server wipe. Requires a live Discord connection."""
        from .wipe_core import WipeRunner

        args.on_event = self._emit
        label = f"Wipe of guild {getattr(args, 'guild_id', '?')} (mode: {getattr(args, 'mode', '?')})"

        def factory(client: Any) -> Any:
            runner = WipeRunner(
                client,
                int(args.guild_id),
                mode=getattr(args, "mode", "content"),
                custom_deletes=getattr(args, "custom_deletes", None),
                dry_run=getattr(args, "dry_run", False),
                page_delay=getattr(args, "page_delay", 0.5),
                confirm_fn=confirm,
                on_event=self._emit,
            )
            return runner.run()

        self._start(factory, token, label)

    def start_verify(self, backup_path: str, *, generate: bool = False) -> None:
        """Run backup verification. Offline — no Discord connection needed."""
        from .verify import generate_checksums, verify_backup

        label = f"{'Generating' if generate else 'Verifying'} checksums: {Path(backup_path).name}"

        def offline_run() -> Any:
            if generate:
                return generate_checksums(Path(backup_path))
            return verify_backup(Path(backup_path))

        self._start_offline(offline_run, label)

    def _start_offline(self, work_fn: Callable[[], Any], label: str) -> None:
        """Start a job that needs no Discord connection (e.g. compare mode A)."""
        with self._lock:
            if self.running():
                raise JobError("a job is already running")
            self.state = "running"
            self.label = label
            self.result = None
            self.error = None
            self.started_at = time.monotonic()
            self.finished_at = None
            self._thread = threading.Thread(
                target=self._thread_main_offline, args=(work_fn,), daemon=True, name="dbk-job"
            )
        self._emit({"kind": "job_started", "label": label})
        self._thread.start()

    def _thread_main_offline(self, work_fn: Callable[[], Any]) -> None:
        """Thread entry for offline jobs — no event loop, no Discord client."""
        try:
            result = work_fn()
            self.result = result
            self.state = "done"
            self.finished_at = time.monotonic()
            self._emit({"kind": "job_finished", "result": result, "seconds": round(self.elapsed(), 1)})
        except BaseException as exc:  # noqa: BLE001 - reported to the UI
            self.state = "failed"
            self.error = exc
            self.finished_at = time.monotonic()
            self._emit({
                "kind": "job_failed",
                "error": describe_exception(exc),
                "message": str(exc),
                "seconds": round(self.elapsed(), 1),
            })
        finally:
            self._thread = None

    def cancel(self) -> None:
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        self._emit({"kind": "job_cancelling"})

        loop, outer, work, client = self._loop, self._outer, self._work, self._client

        def apply() -> None:
            # Cancel the work task first so the runner's finally blocks run
            # (finalize_backup on a partial backup), then break the gateway loop.
            for task in (work, outer):
                if task is not None and not task.done():
                    task.cancel()
            if client is not None and not client.is_closed() and loop is not None:
                loop.create_task(client.close())

        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(apply)

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _emit(self, event: Event) -> None:
        try:
            self._emit_raw(event)
        except Exception:  # pragma: no cover - a dead UI must not kill a backup
            pass

    def _start(self, factory: Any, token: str, label: str) -> None:
        with self._lock:
            if self.running():
                raise JobError("a job is already running")
            self.state = "running"
            self.label = label
            self.result = None
            self.error = None
            self.started_at = time.monotonic()
            self.finished_at = None
            self._thread = threading.Thread(
                target=self._thread_main, args=(factory, token), daemon=True, name="dbk-job"
            )
        self._emit({"kind": "job_started", "label": label})
        self._thread.start()

    def _thread_main(self, factory: Any, token: str) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(self._execute(factory, token))
            self.result = result
            self.state = "done"
            self.finished_at = time.monotonic()
            self._emit({"kind": "job_finished", "result": result, "seconds": round(self.elapsed(), 1)})
        except asyncio.CancelledError:
            self.state = "cancelled"
            self.finished_at = time.monotonic()
            self._emit({"kind": "job_cancelled", "seconds": round(self.elapsed(), 1)})
        except BaseException as exc:  # noqa: BLE001 - reported to the UI
            aborted = isinstance(exc, (RestoreAborted, JobError))
            self.state = "aborted" if aborted else "failed"
            self.error = exc
            self.finished_at = time.monotonic()
            self._emit(
                {
                    "kind": "job_aborted" if aborted else "job_failed",
                    "error": describe_exception(exc),
                    "message": str(exc),
                    "seconds": round(self.elapsed(), 1),
                }
            )
        finally:
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            with contextlib.suppress(Exception):
                loop.close()
            self._thread = None
            self._loop = None
            self._outer = None
            self._work = None
            self._client = None

    async def _execute(self, factory: Any, token: str) -> Any:
        self._outer = asyncio.current_task()

        async def wrapper(client: Any) -> Any:
            self._client = client
            self._work = asyncio.current_task()
            return await factory(client)

        return await run_with_client(token, wrapper, logger=get_logger("gui"))
