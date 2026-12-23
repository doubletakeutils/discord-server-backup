# Discord Server Backup Tool
# Discord Server Backup Tool

Back up an entire Discord server you own into a local, timestamped, 100 % offline
folder, then rebuild it onto another server. Ships as a **Windows app** for
everyday use and as a **CLI** for scripting and huge servers.
Python 3.10+ / `discord.py` 2.x / `aiohttp` / Tkinter.

> **WARNING:** Only use this tool on servers you own where all members have
> consented to having their data downloaded. Mass downloading user content may
> violate Discord's Terms of Service and privacy laws. See [DISCLAIMER.md](DISCLAIMER.md).

## Legal

- [LICENSE](LICENSE) — MIT License
- [DISCLAIMER.md](DISCLAIMER.md) — Discord ToS and consent requirements
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — community standards
- [SECURITY.md](SECURITY.md) — vulnerability reporting
- [CONTRIBUTING.md](CONTRIBUTING.md) — how to contribute

## Project Layout

```
V:\DEV\DISSERVBACKUP\
├── gui.py             Windows app entry (double-click / packaged exe)
├── backup.py          CLI: download  guild → ./backups/<id>_<stamp>/
├── restore.py         CLI: restore   backup → target guild
├── compare.py         CLI: diff backups, verify restores, compare servers
├── viewer.html        offline browser (bundled into the app)
├── build-gui.ps1      builds the redistributable .exe (+ optional zip)
├── dbk.spec           PyInstaller spec for reproducible builds
├── assets/
│   ├── app.ico        app icon (generated)
│   └── make_icon.py   regenerates app.ico, pure stdlib
├── dbk/
│   ├── gui.py         Tk window: tabs, progress, log pane, confirm dialog
│   ├── jobs.py        worker thread + own event loop + cancellation
│   ├── appdata.py     %APPDATA%\dbk settings, bundled-resource lookup
│   ├── secret.py      token encryption via Windows DPAPI (ctypes)
│   ├── theme.py       six colour palettes (dark + five neon) and ttk styling
│   ├── config.py      .env loading, token/guild-id resolution
│   ├── util.py        atomic JSON, journals, pacing, exponential backoff
│   ├── cdn.py         concurrent asset downloader (Retry-After, .part, resume)
│   ├── client.py      intents + one-shot client bootstrap
│   ├── serialize.py   discord objects → JSON records
│   ├── backup_core.py scrape phases, checkpoints, media mirroring
│   ├── backupdir.py   read side of a backup (restore + tests)
│   ├── replay.py      webhook message replay
│   ├── compare.py     snapshot diff engine (4 modes, text/JSON/HTML reports)
│   └── restore_core.py dependency-ordered reconstruction
├── requirements.txt
└── .env.example
```

## 1. Create the bot (once per person)

1. <https://discord.com/developers/applications> → **New Application**.
2. **Bot** tab → **Reset Token** → copy the token.
3. **Bot** tab → **Privileged Gateway Intents** → enable all three:
   `MESSAGE CONTENT`, `SERVER MEMBERS`, `PRESENCE`, then **Save Changes**.
   If one is off, the app refuses to connect and names the missing intent, so you
   do not have to guess. Toggling intents never requires re-inviting the bot.
4. **OAuth2 → URL Generator**: scopes `bot` + `applications.commands`,
   permission `Administrator`. Open the URL and invite the bot to the servers.
5. In Discord: **Settings → Advanced → Developer Mode**, then right-click a
   server → **Copy Server ID**.

`Administrator` is required: roles, channels, overwrites, emojis, stickers and
webhooks all need it, and the bot's own role must sit **above** the roles it
creates or edits.

## 2. The Windows app

### From source

```powershell
cd tools\discord-backup
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pythonw gui.py            # or: python gui.py
```

### Or build the standalone exe

```powershell
.\build-gui.ps1                  # dist\DiscordServerBackupTool.exe  (single file, no console)
.\build-gui.ps1 -OneDir -Zip     # folder build + zip for sharing, starts faster
.\build-gui.ps1 -Console         # keep a console for troubleshooting
```

The build embeds `viewer.html` and the icon, adds a version resource, and needs
no Python on the target machine. First run installs PyInstaller automatically.

### What the tabs do

| Tab | Purpose |
|---|---|
| **1. Back up** | server ID + output folder + options (media, member list, message cap, parallel downloads) → *Start backup* |
| **2. Restore** | pick a backup, target server ID, *Structure only* or *Full*, optional wipe → *Start restore* |
| **Saved backups** | every backup found in your folder: date, server, counts, state → open folder / open in viewer / use for restore |
| **Settings** | bot token (with *Test connection*), folders, *Setup guide* |

Behaviour worth knowing:

- **Nothing is written until you confirm.** On *Start restore* the app connects,
  reads the target server's name, and asks you to type it. With wipe enabled it
  asks for `WIPE` as well. The same gate exists on the CLI.
- **The token is encrypted for your Windows user** (DPAPI) in
  `%APPDATA%\dbk\prefs.json`. Untick *Remember* and only the current session
  keeps it. A prefs file copied to another PC simply asks for the token again.
- **Cancel is safe.** A cancelled backup finalises what it already has and
  resumes next run; a cancelled restore leaves a half-built server, which the
  log says plainly.
- **Tall content scrolls.** The option cards scroll inside each tab while the
  Start button and progress bar stay pinned at the bottom, so they stay
  reachable on 125–150 % displays and small screens.
- **Test connection** prints every server the bot can see with its ID, so you
  never have to hunt for snowflakes.
- The activity pane is the same log that goes to `%APPDATA%\dbk\logs\ui.log`;
  *Copy* is there so a friend can send you a failure report.

### Palettes

The slider in the top-right corner, left of the status pill, walks the whole
window through six palettes: **Dark**, then five neon ones — Neon Green, Neon
Cyan, Neon Magenta, Neon Violet, Neon Amber. Switching is live: no restart, no
lost job, no rebuilt widgets. The choice is stored under `theme` in
`%APPDATA%\dbk\prefs.json` and comes back on the next launch.

The UI pins Tk's `clam` theme because the native Windows themes ignore background
colours — with `vista` the palette would apply to nothing.

### Sharing it

Send just `dist\DiscordServerBackupTool.exe` (or the `-Zip` archive). Each friend
needs **their own** bot from step 1 — never your token, and never a backup
folder: a backup contains every message, member name and attachment from that
server.

Windows SmartScreen will warn about an unsigned exe on first run
(*More info → Run anyway*). Signing it needs a code-signing certificate; the
build script already stamps name, version and description so it looks sane in
Explorer's properties.

## 3. Command line

`.env` (optional for the app, expected by the CLI):

```dotenv
DISCORD_BOT_TOKEN=your-bot-token
SOURCE_GUILD_ID=123456789012345678
TARGET_GUILD_ID=987654321098765432
```

Real environment variables win over `.env`. The app writes its own settings to
`%APPDATA%\dbk`, so both can coexist.

```powershell
python backup.py                     # SOURCE_GUILD_ID from .env
python backup.py -g 1234567890 --no-media
python backup.py --include roles,channels --channel-ids 111,222
python backup.py --media-concurrency 8 -o D:\discord-backups

python restore.py --dry-run                  # plan only, no writes
python restore.py --structure-only           # roles, channels, permissions
python restore.py --full                     # + replayed message history
python restore.py --full --wipe --confirm-wipe "My New Server"
```

## 4. Comparing — diff backups, verify restores, detect drift

The **Compare** tab (GUI) and `compare.py` (CLI) diff two server snapshots across
roles, channels, threads, members, emojis, stickers, and messages. Four modes:

| Mode | What it compares | Token needed? |
|------|-----------------|---------------|
| **A** | Two backup folders — what changed between two points in time | No (offline) |
| **B** | Backup vs. live target server — verify a restore worked | Yes |
| **C** | Backup vs. live server — how far the server has drifted | Yes |
| **D** | Two live servers — side-by-side structure comparison | Yes |

```powershell
# Mode A: diff two backups (offline, no token)
python compare.py --backup-a .\backups\123_20250101 --backup-b .\backups\123_20250114

# Mode B: verify a restore against the live target server
python compare.py --backup .\backups\123_20250101 --verify-live 987654321

# Mode C: backup vs. current live server (drift detection)
python compare.py --backup .\backups\123_20250101 --live-guild 123456789

# Mode D: compare two live servers
python compare.py --live-a 111111111 --live-b 222222222

# Options
python compare.py --backup-a A --backup-b B --no-messages        # structure only
python compare.py --backup-a A --backup-b B --json report.json    # JSON output
python compare.py --backup-a A --backup-b B --html report.html    # HTML output
python compare.py --backup-a A --backup-b B --verbose             # full field detail
```

Reports render as plain text (console/log pane), JSON (programmatic), and a
self-contained HTML page with a dark theme. The GUI saves the HTML report
automatically and offers to open it in your browser.

Message comparison matches by message ID — added/removed messages are counted
per channel with content samples. Use `--no-messages` for a fast structure-only
comparison on large servers.

## 5. Backup layout

```
backups/1234567890_20250114-183000/
├── manifest.json        state (complete/partial), counts, options
├── guild.json           name, description, verification, AFK/system channels,
│                        limits, icon/banner/splash local paths
├── roles.json           names, colours, hoist, mentionable, permission
│                        bitfields, hierarchy positions
├── emojis.json          + media/emojis/<id>.png|.gif
├── stickers.json        + media/stickers/<id>.png|.gif|.json
├── channels.json        categories, text, voice, forum, announcement, stage:
│                        topics, slowmode, nsfw, bitrate, user limit, overwrites
├── threads.json         active + archived public/private/forum threads
├── members.json         ids, usernames, nicknames, join dates, role ids
├── checkpoints.json     last fetched message id per channel (resume state)
├── messages/<channel_id>.json   chronological, deduped, media paths rewritten
├── media/guild/*.png    icon, banner, splash, discovery splash
├── media/<channel_id>/  every attachment: <message_id>_<attachment_id>_<file>
└── logs/backup.log
```

Message records carry `id`, `author` (id/username/nickname/avatar), `timestamp`,
`edited_timestamp`, `content`, `embeds`, `pinned`, `reactions`, `reference`,
`attachments[].local_path`, `stickers`, `components`, mentions and flags.

### Resume, interruption, 100k+ messages

Scraping pages newest → oldest into `raw/<channel_id>.jsonl`, writing a
checkpoint every 50 messages. Re-running **the same command** continues from the
recorded message id instead of restarting the channel.

```
Cancel / Ctrl+C → run the backup again        # resumes
python backup.py --finalize                   # compact journals, recount, offline
python backup.py --no-resume                  # ignore checkpoints, new folder
```

Ingest is paced (`--page-delay`), `discord.py` owns API rate-limit buckets, and
the CDN downloader does its own exponential backoff with `Retry-After`, bounded
concurrency and `.part` staging — nothing is half-written, finished media is
never fetched twice.

## 6. How restore works

Order of operations, with a runtime `old_id → new_id` map at every step:

| Step | What happens |
|---|---|
| wipe (opt-in) | channels → categories → roles lighter than the bot's own role |
| 1 | roles recreated bottom-up; `--exact-hierarchy` re-applies saved positions |
| 2 | emojis + stickers uploaded from `media/`, slot limits respected |
| 3 | categories, then channels; overwrites translated through the role map |
| 4 | threads recreated in their new parents (private threads need Boost L2) |
| 5 | `--full`: messages replayed per channel through webhooks |

Messages: each channel gets temporary `dbk-replay-N` webhooks (deleted
afterwards) that post as the original display name and avatar, prefixed
`[2025-04-12 14:30 UTC]`, with attachments re-uploaded, embeds re-posted, and
custom emoji / role mentions remapped to the new ids. Pings are suppressed, and
files over the upload limit are dropped with a visible note instead of failing
the message.

Message ids, reply chains, pins and audit-log history are **not** preserved —
that information does not exist in a re-created server.

## 7. Reading a backup offline

`viewer.html` runs from `file://` (the app's *Open viewer* button opens it): pick
a backup folder and you get a category/channel tree, threads, per-channel
filtering, global search, inline images and video, embeds, reactions and
attachment downloads. Nothing is uploaded and no server is started.

## Limits to know about

- **Boost-gated features**: emoji/sticker slots, private threads, role icons and
  upload limits follow the *target* server's tier. Anything that does not fit is
  skipped and reported, never silently lost.
- **Webhooks**: ~30 requests/minute per webhook; raise throughput with
  `--webhooks-per-channel`. Messages in **private threads** cannot be replayed.
- **Announcement channels** need Community enabled, otherwise they are created as
  text channels. Bitrate is clamped to the target's limit.
- **@everyone permissions** are only rewritten with
  `--apply-everyone-permissions` (GUI: a checkbox), because a wrong value can
  lock the bot out.
- A backup is a full copy of your server's content: keep it private, and never
  commit the token, `.env`, `backups/`, `build/` or `dist/`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `privileged intents are disabled` | enable all three intents in the portal, re-invite the bot |
| `Discord rejected the bot token` | the token was reset or copied wrong; paste it again |
| empty message bodies | Message Content intent off, or no Read Message History |
| `403` while creating roles | the bot's role is below the roles it edits — drag it up |
| restore aborts instantly | the typed server name did not match, or the target equals the source |
| the exe closes instantly | rebuild with `-Console` and run it from a terminal to see the traceback |
| app log | `%APPDATA%\dbk\logs\ui.log`, plus `logs/backup.log` inside each backup |
