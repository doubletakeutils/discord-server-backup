# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.3.0] - 2026-XX-XX

### Added
- **Backup encryption** (`encrypt.py` + `dbk/crypto.py`): AES-256-GCM encryption at rest
  - PBKDF2-HMAC-SHA256 key derivation (600k iterations)
  - `encrypt.py --backup <folder> --encrypt` to encrypt
  - `encrypt.py --backup <folder> --decrypt` to decrypt
  - `encrypt.py --backup <folder> --change-passphrase` to re-key
  - Encrypted files get `.enc` extension; `.encrypted` marker file created
  - Streaming chunked encryption for large files
- **Scheduled backups** (`schedule.py` + `dbk/scheduler.py`): Windows Task Scheduler integration
  - `schedule.py --create --guild-id 123 --daily --time 03:00`
  - Schedules: MINUTE, HOURLY, DAILY, WEEKLY, MONTHLY, ONCE
  - `schedule.py --list` to show all scheduled backups
  - `schedule.py --run-now --guild-id 123` to trigger immediately
  - `schedule.py --delete --guild-id 123` to remove
  - Tasks run only when logged in (no password stored)
- **Wipe tab in GUI**: full graphical interface for server wipe
  - Mode selector (content/channels/full/custom)
  - Custom mode checkboxes for granular control
  - Dry-run toggle, configurable delay
  - Typed server name confirmation dialog
  - Progress bar with per-phase updates
- **Verify tab in GUI**: graphical backup integrity checking
  - Browse for backup folder
  - One-click verify or generate checksums
  - Result dialog with pass/fail summary

### Changed
- Version bumped to 1.3.0
- GUI now has 7 tabs: Back up, Restore, Saved backups, Compare, Wipe, Verify, Settings
- `jobs.py` gained `start_wipe()` and `start_verify()` job runners
- `requirements.txt` added `cryptography>=42.0.0`

## [1.2.0] - 2026-XX-XX

### Added
- **Server wipe** (`wipe.py` + Wipe tab): selectively delete server content
  - Modes: content (messages only), channels (+ channels), full (everything), custom
  - Dry-run mode shows plan before deleting
  - Safety: never deletes @everyone, bot role, managed roles, roles above bot
  - Typed server name confirmation required
  - Consent gate (same as backup)
- **Backup verification** (`verify.py`): SHA-256 checksums for backup integrity
  - `verify.py --backup <folder>` to check
  - `verify.py --generate` to create checksums manifest
  - Detects missing, corrupted, and extra files

### Changed
- Version bumped to 1.2.0

## [1.1.0] - 2026-XX-XX

### Added
- Compare feature with 4 modes:
  - Mode A: Diff two backup folders (offline)
  - Mode B: Verify a restore against live target server
  - Mode C: Backup vs. live server (drift detection)
  - Mode D: Compare two live servers side-by-side
- Compare tab in GUI with mode selector and source pickers
- HTML, JSON, and text report formats for comparisons
- Consent verification gate (`--i-have-consent` CLI flag)
- DISCLAIMER.md with Discord ToS warnings
- MIT LICENSE file
- CODE_OF_CONDUCT.md (Contributor Covenant v2.1)
- CONTRIBUTING.md with development setup
- SECURITY.md with vulnerability reporting policy
- RELEASE_PLAN.md with open source readiness roadmap

### Changed
- White-label rebranding: removed personal attribution from all files
- Version bumped to 1.1.0
- Updated .gitignore for compare report artifacts
- Fixed hardcoded build path in spec file

### Security
- Added consent gate for full backups containing user data
- Added prominent ToS disclaimer
- Generic User-Agent string (no personal GitHub reference)

## [1.0.0] - 2025-12-15

### Added
- Initial release
- Backup: download entire Discord server (roles, channels, messages, members, media)
- Restore: rebuild server from backup (structure-only or full with message replay)
- GUI: Windows Tkinter app with 4 tabs (Backup, Restore, Saved backups, Settings)
- CLI: backup.py and restore.py for scripting
- Offline viewer: viewer.html for browsing backups
- Resume support: checkpoints every 50 messages
- DPAPI token encryption for Windows
- Six color themes (dark + 5 neon)
- PyInstaller build script for standalone exe
