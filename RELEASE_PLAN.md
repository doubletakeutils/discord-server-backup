# Open Source Release Plan

## Phase 1: Legal & Safety (critical)

- [x] Add MIT LICENSE file
- [x] Add DISCLAIMER.md — Discord ToS warnings, consent requirements
- [x] Add consent verification gate to CLI (`--i-have-consent` flag)
- [x] Add consent notice to GUI backup tab
- [x] Add CODE_OF_CONDUCT.md (Contributor Covenant v2.1)
- [x] Add SECURITY.md — vulnerability reporting policy
- [x] Add CONTRIBUTING.md — how to contribute

## Phase 2: White-Label Rebranding

- [x] Remove «dijib» from `dbk/__init__.py` (`__author__`)
- [x] Remove «dijib» from `dbk/cdn.py` (USER_AGENT GitHub URL)
- [x] Remove «dijib» from `build-gui.ps1` (CompanyName, copyright)
- [x] Remove «dijib» from `README.md` (title, references)
- [x] Update `dbk/appdata.py` (APP_AUTHOR, APP_BYLINE)
- [x] Generic User-Agent string (no GitHub username)

## Phase 3: Repo Hygiene

- [x] Update `.gitignore` — add `compare-report-*.html`
- [x] Delete stale `DiscordServerBackupTool.spec` (auto-generated)
- [x] Create clean, committed `dbk.spec` for reproducible builds
- [x] Clean `dist/` and `build/` directories
- [x] Document build output location in CONTRIBUTING.md

## Phase 4: Documentation

- [x] Update README.md — white-label, disclaimers, compare docs
- [x] Add CHANGELOG.md
- [ ] Add GitHub issue templates (bug report, feature request)
- [ ] Add pull request template
- [ ] Set up GitHub Actions CI (lint, test)

## Phase 5: Pre-Release Checklist

- [ ] All syntax checks pass
- [ ] CLI `--help` works for all entry points
- [ ] GUI launches without errors
- [ ] Build script produces working exe
- [ ] No secrets in any file
- [ ] No personal info in any file
- [ ] License header in all source files (optional)

## Feature Restrictions (ToS Compliance)

The following safeguards are implemented:

1. **Consent gate (CLI):** `--i-have-consent` flag required for full backups
   that include messages and member data. Without it, only structure
   (roles, channels) is backed up.

2. **Consent notice (GUI):** Prominent warning on the backup tab that
   users must have permission from server members before downloading
   their messages and data.

3. **DISCLAIMER.md:** Comprehensive legal warning about Discord ToS,
   user privacy, and consent requirements.

4. **Rate limiting:** Built-in pacing between requests to avoid
   triggering Discord's anti-abuse systems.

## Build Output Location

Build artifacts (`dist/`, `build/`) stay in the project directory but are
gitignored. They are local-only and never committed. The build script
(`build-gui.ps1`) regenerates them on demand.

For CI/CD releases, artifacts should be uploaded to GitHub Releases,
not committed to the repository.
