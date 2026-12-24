"""Windows Task Scheduler integration for scheduled backups.

Creates, lists, and removes scheduled tasks that run ``backup.py`` on a
recurring basis using the Windows ``schtasks`` command-line tool.

No extra dependencies — shells out to ``schtasks.exe`` which ships with Windows.

Usage:
  From Python:  from dbk.scheduler import create_task, list_tasks, delete_task
  CLI:          python schedule.py --create --guild-id 123 --daily --time 03:00
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import get_logger

log = get_logger("scheduler")

TASK_PREFIX = "dbk-backup"

# Schedule types supported by schtasks
SCHEDULE_TYPES = ("MINUTE", "HOURLY", "DAILY", "WEEKLY", "MONTHLY", "ONCE", "ONSTART", "ONLOGON", "ONIDLE")


class SchedulerError(RuntimeError):
    """Fatal problem talking to Task Scheduler."""


@dataclass
class ScheduledTask:
    """A scheduled backup task."""

    name: str
    guild_id: str
    schedule: str
    time: str
    backups_root: str
    enabled: bool = True
    last_run: str = ""
    next_run: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        status = "enabled" if self.enabled else "disabled"
        lines = [
            f"Task: {self.name}",
            f"  Guild ID:    {self.guild_id}",
            f"  Schedule:    {self.schedule} at {self.time}",
            f"  Backups to:  {self.backups_root}",
            f"  Status:      {status}",
        ]
        if self.last_run:
            lines.append(f"  Last run:    {self.last_run}")
        if self.next_run:
            lines.append(f"  Next run:    {self.next_run}")
        return "\n".join(lines)


def _find_python() -> str:
    """Locate the Python executable for the scheduled task."""
    # When frozen (PyInstaller), use the exe itself
    if getattr(sys, "frozen", False):
        return sys.executable
    return sys.executable


def _find_tool_root() -> Path:
    """Locate the directory containing backup.py."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _schtasks(args: List[str]) -> subprocess.CompletedProcess:
    """Run schtasks.exe with the given arguments."""
    cmd = ["schtasks"] + args
    log.debug("running: %s", " ".join(cmd))
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return result
    except FileNotFoundError as exc:
        raise SchedulerError("schtasks.exe not found — this feature requires Windows") from exc
    except subprocess.TimeoutExpired as exc:
        raise SchedulerError("schtasks timed out") from exc


def _task_name(guild_id: str) -> str:
    return f"{TASK_PREFIX}-{guild_id}"


def create_task(
    guild_id: str,
    *,
    schedule: str = "DAILY",
    time: str = "03:00",
    backups_root: str = "",
    token_env_file: str = "",
    extra_args: str = "",
    task_name: Optional[str] = None,
) -> ScheduledTask:
    """Create a scheduled backup task.

    Args:
        guild_id: Discord guild/server ID to back up.
        schedule: MINUTE, HOURLY, DAILY, WEEKLY, MONTHLY, ONCE.
        time: HH:MM in 24h format (for DAILY/WEEKLY/MONTHLY/ONCE).
        backups_root: Directory to store backups in.
        token_env_file: Path to .env file containing DISCORD_BOT_TOKEN.
        extra_args: Extra CLI args passed to backup.py.
        task_name: Override the auto-generated task name.
    """
    schedule = schedule.upper()
    if schedule not in SCHEDULE_TYPES:
        raise SchedulerError(f"invalid schedule: {schedule}. Valid: {', '.join(SCHEDULE_TYPES)}")

    name = task_name or _task_name(guild_id)
    tool_root = _find_tool_root()
    python_exe = _find_python()

    # Build the command line
    if getattr(sys, "frozen", False):
        # Running from exe — use the exe with a special --cli-backup flag
        script_path = f'"{sys.executable}"'
        args_parts = ["--cli-backup", "--guild-id", guild_id]
    else:
        script_path = f'"{python_exe}"'
        backup_py = tool_root / "backup.py"
        args_parts = [f'"{backup_py}"', "--guild-id", guild_id]

    if backups_root:
        args_parts.extend(["--output", f'"{backups_root}"'])
    if token_env_file:
        args_parts.extend(["--env-file", f'"{token_env_file}"'])
    if extra_args:
        args_parts.append(extra_args)

    tr_command = " ".join([script_path] + args_parts)

    # Build schtasks create command
    create_args = [
        "/Create",
        "/TN", name,
        "/TR", tr_command,
        "/SC", schedule,
        "/F",  # force overwrite
    ]

    if schedule in ("DAILY", "WEEKLY", "MONTHLY", "ONCE"):
        create_args.extend(["/ST", time])
    if schedule == "MINUTE":
        create_args.extend(["/MO", "30"])  # every 30 minutes
    elif schedule == "HOURLY":
        create_args.extend(["/MO", "1"])
    elif schedule == "WEEKLY":
        create_args.extend(["/D", "SUN"])

    # Run as the current user, only when logged on (no password stored)
    create_args.extend(["/IT"])  # interactive token — runs only when user is logged on

    result = _schtasks(create_args)
    if result.returncode != 0:
        raise SchedulerError(f"failed to create task: {result.stderr or result.stdout}")

    log.info("created scheduled task: %s (%s at %s)", name, schedule, time)
    return ScheduledTask(
        name=name,
        guild_id=guild_id,
        schedule=schedule,
        time=time,
        backups_root=backups_root,
        enabled=True,
    )


def list_tasks() -> List[ScheduledTask]:
    """List all dbk scheduled backup tasks."""
    result = _schtasks(["/Query", "/FO", "CSV", "/NH"])
    if result.returncode != 0:
        # No tasks is not an error
        if "cannot find" in (result.stderr or "").lower() or result.returncode == 1:
            return []
        raise SchedulerError(f"failed to query tasks: {result.stderr}")

    tasks: List[ScheduledTask] = []
    for line in result.stdout.strip().splitlines():
        if not line.strip():
            continue
        # CSV format: "TaskName","Next Run Time","Status"
        parts = _parse_csv_line(line)
        if len(parts) < 3:
            continue
        name = parts[0]
        if not name.startswith(TASK_PREFIX):
            continue
        # Extract guild_id from task name: dbk-backup-<guild_id>
        guild_id = name[len(TASK_PREFIX) + 1:] if name.startswith(TASK_PREFIX + "-") else ""
        tasks.append(ScheduledTask(
            name=name,
            guild_id=guild_id,
            schedule="",
            time="",
            backups_root="",
            enabled="running" in parts[2].lower() or "ready" in parts[2].lower(),
            next_run=parts[1] if len(parts) > 1 else "",
            raw={"status": parts[2] if len(parts) > 2 else ""},
        ))

    # Get detailed info for each task
    for task in tasks:
        _enrich_task(task)

    return tasks


def _parse_csv_line(line: str) -> List[str]:
    """Parse a CSV line handling quoted fields."""
    parts: List[str] = []
    current = ""
    in_quotes = False
    for ch in line:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            parts.append(current)
            current = ""
        else:
            current += ch
    parts.append(current)
    return parts


def _enrich_task(task: ScheduledTask) -> None:
    """Query detailed info for a single task."""
    result = _schtasks(["/Query", "/TN", task.name, "/FO", "LIST", "/V"])
    if result.returncode != 0:
        return
    info: Dict[str, str] = {}
    for line in result.stdout.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            info[key.strip()] = value.strip()
    task.raw = info
    task.last_run = info.get("Last Run Time", "")
    task.next_run = info.get("Next Run Time", "")
    # Parse schedule from task info
    task.schedule = info.get("Schedule Type", "")
    # Extract guild_id and backups_root from TaskToRun
    task_to_run = info.get("Task To Run", "")
    if "--guild-id" in task_to_run:
        parts = task_to_run.split()
        for i, p in enumerate(parts):
            if p == "--guild-id" and i + 1 < len(parts):
                task.guild_id = parts[i + 1].strip('"')
            if p == "--output" and i + 1 < len(parts):
                task.backups_root = parts[i + 1].strip('"')


def delete_task(guild_id: str, *, task_name: Optional[str] = None) -> bool:
    """Delete a scheduled backup task."""
    name = task_name or _task_name(guild_id)
    result = _schtasks(["/Delete", "/TN", name, "/F"])
    if result.returncode != 0:
        if "cannot find" in (result.stderr or "").lower():
            return False
        raise SchedulerError(f"failed to delete task: {result.stderr}")
    log.info("deleted scheduled task: %s", name)
    return True


def run_task_now(guild_id: str, *, task_name: Optional[str] = None) -> bool:
    """Trigger a scheduled task to run immediately."""
    name = task_name or _task_name(guild_id)
    result = _schtasks(["/Run", "/TN", name])
    if result.returncode != 0:
        raise SchedulerError(f"failed to run task: {result.stderr}")
    log.info("triggered task: %s", name)
    return True


def format_task_list(tasks: List[ScheduledTask]) -> str:
    """Human-readable list of scheduled tasks."""
    if not tasks:
        return "No scheduled backup tasks found."
    lines = [f"Scheduled backup tasks ({len(tasks)}):", ""]
    for task in tasks:
        lines.append(task.summary())
        lines.append("")
    return "\n".join(lines)
