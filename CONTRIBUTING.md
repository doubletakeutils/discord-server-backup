# Contributing to Discord Server Backup Tool

Thank you for your interest in contributing! Here's how to get started.

## Development Setup

```powershell
# Clone the repo
git clone <repo-url>
cd DISSERVBACKUP

# Create virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install dependencies
pip install -r requirements.txt

# Run from source
python gui.py          # GUI
python backup.py       # CLI backup
python compare.py      # CLI compare
```

## Project Structure

```
dbk/                   Core package
├── backup_core.py     Backup engine (scraping, checkpoints, media)
├── restore_core.py    Restore engine (reconstruction, replay)
├── compare.py         Comparison engine (4 modes, diff, reports)
├── gui.py             Tkinter GUI (tabs, progress, themes)
├── jobs.py            Worker thread orchestration
├── client.py          Discord client bootstrap
├── serialize.py       Discord objects → JSON records
├── cdn.py             Concurrent media downloader
├── config.py          .env loading, token resolution
├── secret.py          DPAPI token encryption
├── appdata.py         Settings persistence
├── backupdir.py       Backup folder reader
├── replay.py          Webhook message replay
├── theme.py           UI color palettes
└── util.py            Shared helpers

backup.py              CLI: backup entry point
restore.py             CLI: restore entry point
compare.py             CLI: compare entry point
gui.py                 GUI entry point
build-gui.ps1          PyInstaller build script
viewer.html            Offline backup browser
```

## Building the Executable

```powershell
.\build-gui.ps1                  # Single-file exe → dist/
.\build-gui.ps1 -OneDir -Zip     # Folder build + zip
.\build-gui.ps1 -Console         # With console for debugging
```

Build artifacts (`dist/`, `build/`) are gitignored and stay local.
For releases, upload artifacts to GitHub Releases.

## Code Style

- Python 3.10+ with type hints
- Follow existing patterns in the codebase
- Keep functions focused and documented
- No hardcoded secrets, paths, or personal info

## Pull Request Process

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Ensure all files pass syntax checks
5. Commit with a clear message
6. Push and open a Pull Request

## Reporting Bugs

Open a GitHub issue with:
- Steps to reproduce
- Expected vs. actual behavior
- Python version, OS version
- Relevant log output (`%APPDATA%\dbk\logs\ui.log`)

## Legal

By contributing, you agree that your contributions will be licensed under the
MIT License. You also confirm that your contributions do not violate any
third-party rights or Discord's Terms of Service.
