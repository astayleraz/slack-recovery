# slack-recovery

[![CI](https://github.com/astayleraz/slack-recovery/actions/workflows/ci.yml/badge.svg)](https://github.com/astayleraz/slack-recovery/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Recover cached Slack messages, channels, DMs, and member contact directories from a local drive, old disk, or macOS Time Machine backup — and browse them in a self-contained offline HTML app.

Everything runs **100% locally**:
- **No Slack login or workspace access required** (works even after an account is deactivated or a machine is wiped and restored from backup).
- **Zero network requests** — the generated `slack-snapshot.html` embeds your archive directly and enforces `Content-Security-Policy: default-src 'none'`.
- **Owner-only output** — newly created output directories use `0700` (pre-existing directories keep their permissions) and all generated files (`slack-archive.json`, `people.csv`, `slack-snapshot.html`) are written with `0600` permissions.

---

## Quick Start

### Run with [`uv`](https://docs.astral.sh/uv/) (recommended, fully commit-locked via `uv.lock`)

```bash
git clone https://github.com/astayleraz/slack-recovery.git
cd slack-recovery

# Scan a Time Machine backup or drive to see what Slack caches exist
uv run --locked slack-recovery scan "/Volumes/Backups of MyMac"

# Extract, merge every snapshot found, export people.csv + offline viewer, and open it
uv run --locked slack-recovery run "/Volumes/Backups of MyMac" --out-dir ~/SlackSnapshot
```

### Or install into a virtual environment with `pip` (pinned via `requirements.lock`)

> `ccl_chromium_reader` declares an unpinned Git URL for its transitive `ccl_simplesnappy` dependency in upstream package metadata. Installing via `requirements.lock` with `--no-deps` (or running via `uv run --locked`) ensures every direct and transitive dependency is pinned to an audited commit:

```bash
git clone https://github.com/astayleraz/slack-recovery.git
cd slack-recovery
python3 -m venv .venv && source .venv/bin/activate
python -m pip install --no-deps -r requirements.lock
python -m pip install --no-deps .

slack-recovery scan "/Volumes/Backups of MyMac"
slack-recovery run "/Volumes/Backups of MyMac" --out-dir ~/SlackSnapshot
```

You can also split extraction and rendering into separate steps:

```bash
uv run --locked slack-recovery extract "/Volumes/Backups of MyMac" -o archive.json
uv run --locked slack-recovery view archive.json -o slack-snapshot.html
```

---

## What It Recovers (and What It Can't)

The Slack desktop app (Electron/Chromium) persists its Redux store (`reduxPersistence`) into an IndexedDB blob (`https_app.slack.com_0.indexeddb.blob`) using Chromium Blink + V8 structured-clone serialization (often wrapped in a Snappy-compressed `ff 11 02` envelope).

Even when Chromium's LevelDB index points to an older garbage-collected blob ID, the live Redux blob file commonly remains intact inside `*.indexeddb.blob/`. `slack-recovery` scans and decodes those blobs directly, deduplicating identical snapshots by SHA-256 and merging multiple backups in chronological order:

### Typically recoverable
- **People / Contact Directory**: full names, display names, job titles, email addresses, phone numbers (when listed in profiles), pronouns, time zones, and custom workspace profile fields (e.g. GitHub handle, department, team, location).
- **Recently viewed conversations**: public channels, private channels, 1:1 DMs, and group DMs that were loaded in the desktop client, including cached thread replies, attachments, and shared file metadata.
- **Multi-snapshot history**: when pointed at a Time Machine backup with multiple snapshots, messages across all snapshots are unioned by `(channel_id, ts)` while keeping the newest profile metadata.

### Limitations
- **Not a full server export**: Slack Desktop only caches conversations and thread replies that the client loaded recently. Unopened channels, collapsed threads whose replies were never fetched, and older scrollback not in local cache won't be on disk.
- **Downloaded file binaries & Canvases**: file metadata (names, types, sizes, permalinks) is recovered, while raw file binaries live on Slack's servers unless downloaded separately. Slack Canvas IndexedDB stores (`canvas-*`) are AES-encrypted at rest and are skipped.

---

## Supported Input Paths

Pass one or more paths of any of the following kinds:

- **macOS Time Machine volume**: `/Volumes/Backups of ...` (automatically discovers already-mounted APFS snapshots under `/Volumes/.timemachine/.../*.backup`, temporarily mounts any unmounted APFS snapshots read-only via `mount_apfs`, and supports legacy HFS+ `Backups.backupdb`)
- **Mounted external drive or cloned OS volume**: `/Volumes/OldMacintoshHD`, `D:\`, `/mnt/old-disk`
- **User home directory**: `~`, `/Users/alice`, `C:\Users\alice`, `/home/alice`
- **Slack data directory directly**:
  - macOS (direct download): `~/Library/Application Support/Slack`
  - macOS (App Store): `~/Library/Containers/com.tinyspeck.slackmacgap/Data/Library/Application Support/Slack`
  - Windows: `%APPDATA%\Slack`
  - Linux: `~/.config/Slack`

### macOS Full Disk Access Tip

macOS blocks terminal apps from reading Time Machine snapshots (`/Volumes/.timemachine` / `/Volumes/Backups of ...`) and `~/Library/Containers/...` by default (`Operation not permitted`).

Grant **Full Disk Access** to your terminal or IDE under **System Settings → Privacy & Security → Full Disk Access**, restart the terminal, and re-run `slack-recovery`.

---

## Output Files

`slack-recovery run` writes three `0600` (owner-only) files into `--out-dir` (default `~/SlackSnapshot`, created with mode `0700` if new):

| File | Description |
|------|-------------|
| `slack-snapshot.html` | Self-contained single-file offline web app (dark/light mode, Channels / Direct Messages / Group Messages sidebar, thread reply expansion, full-text message search with jump-to-context, and a searchable **People** directory with one-click email copy and "Open DM"). |
| `people.csv` | Spreadsheet-ready contact list of non-bot workspace members (name, handle, title, email, phone, time zone, custom profile fields). |
| `slack-archive.json` | Normalized JSON archive of teams, users, channels, and messages. |

---

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## How This Compares to Other Slack Tools

| Tool | Input Source | Works Offline / Post-Lockout? | Time Machine Multi-Snapshot Merge? | Browsable Offline HTML Viewer + `people.csv`? |
|------|--------------|-------------------------------|------------------------------------|-----------------------------------------------|
| **`slack-recovery`** | Local Slack Desktop `IndexedDB` cache, old drives, Time Machine backups | **Yes** (zero credentials, never launches Slack) | **Yes** | **Yes** |
| [`rusq/slackdump`](https://github.com/rusq/slackdump) | Live Slack API | No (requires active auth token/cookie) | No | Viewer requires dump archive |
| [`hfaran/slack-export-viewer`](https://github.com/hfaran/slack-export-viewer) | Official workspace `.zip` export | Yes (if you have an admin export) | No | Local Flask server (no desktop cache parser) |
| [`openclaw/slacrawl`](https://github.com/openclaw/slacrawl) | Live API, export `.zip`, or single Desktop cache dir | Single desktop path → SQLite | No | Terminal TUI / SQL CLI only |

## License

Released under the permissive **[MIT License](LICENSE)** (`SPDX-License-Identifier: MIT`).

All direct and transitive runtime dependencies are permissively licensed: [`cclgroupltd/ccl_chromium_reader`](https://github.com/cclgroupltd/ccl_chromium_reader) (MIT), [`cclgroupltd/ccl_simplesnappy`](https://github.com/cclgroupltd/ccl_simplesnappy) (MIT), [`Brotli`](https://pypi.org/project/Brotli/) (MIT), and [`zstd`](https://pypi.org/project/zstd/) (BSD-2-Clause).
