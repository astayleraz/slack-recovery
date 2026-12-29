# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "ccl_chromium_reader @ git+https://github.com/cclgroupltd/ccl_chromium_reader.git@ba41fda2cb9332bf4d94fd96294b3e4b34f2d9ec",
# ]
# [tool.uv]
# override-dependencies = [
#   "ccl_simplesnappy @ git+https://github.com/cclgroupltd/ccl_simplesnappy.git@3d085230baa8c46cf2090ebba29bf6e8eab31087",
# ]
# ///
"""slack-recovery: recover cached Slack messages and people from a drive or backup.

The Slack desktop app (Electron) persists its Redux state - recently loaded
messages, channels, the member directory, files metadata - into Chromium
IndexedDB on disk. That blob survives in Time Machine backups and old disks.
This tool finds those caches, decodes them, merges every snapshot it finds into
one archive, and renders a self-contained offline HTML viewer.

Usage:
  slack-recovery run     PATH [PATH ...] [--out-dir DIR] [--no-open]
  slack-recovery scan    PATH [PATH ...]
  slack-recovery extract PATH [PATH ...] -o archive.json
  slack-recovery view    archive.json [-o slack-snapshot.html] [--no-open]

PATH can be a Slack data folder, a home folder, a disk root, a Time Machine
backup volume, or a mounted Time Machine snapshot. Everything stays local.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import hashlib
import io
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = Path.home() / "SlackSnapshot"

SLACK_REL = [
    "Library/Application Support/Slack",  # macOS direct download build
    "Library/Containers/com.tinyspeck.slackmacgap/Data/Library/Application Support/Slack",  # macOS App Store build
    "AppData/Roaming/Slack",  # Windows
    ".config/Slack",  # Linux
]
# Where home folders live relative to a scanned root (disk root, snapshot, backup).
HOME_PATTERNS = [
    "",
    "Users/*",
    "Data/Users/*",
    "*/Data/Users/*",
    "*/*/Data/Users/*",
    "*/Users/*",
    "*/*/Users/*",
    "Backups.backupdb/*/*/*/Users/*",  # legacy HFS+ Time Machine
    "home/*",
]
SNAP_RE = re.compile(r"(\d{4}-\d{2}-\d{2}-\d{6})")
HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _record_warning(msg: str, warnings: list[str] | None) -> None:
    if warnings is not None:
        if msg in warnings:
            return
        warnings.append(msg)
    print(f"! warning: {msg}", file=sys.stderr)


# ---------------------------------------------------------------- discovery
def _dir_exists_raising(p: Path) -> bool:
    """Return True if p is an accessible directory; raise PermissionError/OSError instead of swallowing (unlike Python 3.13 Path.is_dir)."""
    try:
        st = p.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISDIR(st.st_mode)


def is_slack_dir(p: Path) -> bool:
    idb = p / "IndexedDB"
    if not _dir_exists_raising(idb):
        return False
    with os.scandir(idb) as it:
        return any("slack.com" in e.name and ".indexeddb." in e.name for e in it)


def _safe_is_slack_dir(p: Path, warnings: list[str] | None = None) -> bool:
    try:
        return is_slack_dir(p)
    except PermissionError as exc:
        _record_warning(f"permission denied: {p} ({exc}; grant Full Disk Access to your terminal)", warnings)
        return False
    except OSError as exc:
        _record_warning(f"unreadable path {p}: {exc}", warnings)
        return False


def _timemachine_mount_info(vol_root: Path, mount_output: str | None = None) -> tuple[str | None, str | None, dict[str, Path]]:
    if mount_output is None:
        if sys.platform != "darwin":
            return None, None, {}
        try:
            res = subprocess.run(["mount"], capture_output=True, text=True, check=False)
        except OSError:
            return None, None, {}
        mount_output = res.stdout

    target = str(vol_root.resolve())
    entries: list[tuple[str, str, str]] = []
    dev: str | None = None
    fs_type: str | None = None
    for line in mount_output.splitlines():
        if " on " not in line or " (" not in line:
            continue
        spec, rest = line.split(" on ", 1)
        mp, flags_part = rest.rsplit(" (", 1)
        fstype = flags_part.rstrip(")").split(",", 1)[0].strip().lower()
        entries.append((spec, mp, fstype))
        if mp == target:
            dev = spec
            fs_type = fstype
    if not dev:
        return None, None, {}
    suffix = f"@{dev}"
    mounted: dict[str, Path] = {}
    for spec, mp, _fstype in entries:
        if spec.endswith(suffix):
            snap_name = spec[: -len(suffix)]
            mounted[snap_name] = Path(mp)
    return dev, fs_type, mounted


def _timemachine_mounted_map(vol_root: Path, mount_output: str | None = None) -> tuple[str | None, dict[str, Path]]:
    dev, _fs_type, mounted = _timemachine_mount_info(vol_root, mount_output=mount_output)
    return dev, mounted


def _is_timemachine_volume(root: Path, mount_output: str | None = None) -> bool:
    has_markers = "Backups of " in root.name
    if not has_markers:
        with contextlib.suppress(OSError):
            has_markers = (
                (root / "backup_manifest.plist").exists()
                or (root / "Backups.backupdb").exists()
                or any(e.name.endswith(".previous") for e in os.scandir(root))
            )
    if str(root).startswith("/Volumes/") and has_markers:
        return True
    with contextlib.suppress(OSError):
        dev, fs_type, mounted = _timemachine_mount_info(root, mount_output=mount_output)
        if mounted:
            return True
        if dev and "@" not in dev and fs_type == "apfs" and str(root.resolve()).startswith("/Volumes/"):
            return True
    return False


def _list_apfs_timemachine_snapshots(
    vol_root: Path,
    *,
    is_hfs_backupdb: bool = False,
    warnings: list[str] | None = None,
) -> list[str]:
    if sys.platform != "darwin" or is_hfs_backupdb:
        return []
    try:
        res = subprocess.run(
            ["diskutil", "apfs", "listSnapshots", "-plist", str(vol_root)],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        _record_warning(f"failed to list APFS snapshots on {vol_root}: {exc}", warnings)
        return []
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or b"").decode("utf-8", errors="replace").strip() or f"exit {res.returncode}"
        _record_warning(f"failed to list APFS snapshots on {vol_root}: {detail}", warnings)
        return []
    if not res.stdout:
        _record_warning(f"empty APFS snapshot listing from diskutil for {vol_root}", warnings)
        return []
    try:
        pl = plistlib.loads(res.stdout)
    except Exception as exc:  # noqa: BLE001
        _record_warning(f"invalid APFS snapshot plist for {vol_root}: {exc}", warnings)
        return []
    if not isinstance(pl, dict):
        _record_warning(f"unexpected APFS snapshot plist structure for {vol_root}", warnings)
        return []
    names: list[str] = []
    for item in pl.get("Snapshots") or []:
        if isinstance(item, dict):
            name = item.get("SnapshotName")
            if isinstance(name, str) and name.startswith("com.apple.TimeMachine."):
                names.append(name)
    return names


@contextlib.contextmanager
def _open_timemachine_snapshots(vol_root: Path, warnings: list[str] | None = None):
    """Yield (extra_roots, temp_root_prefix) including temporarily read-only-mounted APFS snapshots."""
    _dev, mounted = _timemachine_mounted_map(vol_root)
    resolved_vol = vol_root.resolve()
    extra_roots: list[Path] = [mp for mp in mounted.values() if mp != resolved_vol]
    is_hfs = False
    with contextlib.suppress(OSError):
        is_hfs = (vol_root / "Backups.backupdb").is_dir()
    all_snaps = _list_apfs_timemachine_snapshots(vol_root, is_hfs_backupdb=is_hfs, warnings=warnings)
    unmounted = [s for s in all_snaps if s not in mounted]
    if not unmounted:
        yield extra_roots, None
        return

    tmp_parent = Path(tempfile.mkdtemp(prefix="slack-tm-"))
    temp_mounts: list[Path] = []
    try:
        for snap in sorted(unmounted):
            mnt = tmp_parent / snap
            mnt.mkdir(mode=0o700, exist_ok=True)
            try:
                res = subprocess.run(
                    ["mount_apfs", "-o", "rdonly,nobrowse", "-s", snap, str(vol_root), str(mnt)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except OSError as exc:
                res = None
                err = str(exc)
            else:
                err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            if res is not None and res.returncode == 0:
                temp_mounts.append(mnt)
                extra_roots.append(mnt)
            else:
                with contextlib.suppress(OSError):
                    mnt.rmdir()
                _record_warning(f"unmounted snapshot {snap} on {vol_root} could not be mounted ({err})", warnings)
        yield extra_roots, tmp_parent
    finally:
        for mnt in reversed(temp_mounts):
            um = subprocess.run(["umount", str(mnt)], capture_output=True, text=True, check=False)
            if um.returncode != 0:
                uf = subprocess.run(["diskutil", "unmount", "force", str(mnt)], capture_output=True, text=True, check=False)
                if uf.returncode != 0:
                    detail = (uf.stderr or uf.stdout or um.stderr or f"exit {uf.returncode}").strip()
                    _record_warning(f"temporary snapshot mount {mnt} could not be unmounted ({detail})", warnings)
                    continue
            with contextlib.suppress(OSError):
                mnt.rmdir()
        with contextlib.suppress(OSError):
            tmp_parent.rmdir()


def _expand_home_pattern(base: Path, pattern: str, warnings: list[str] | None) -> list[Path]:
    """Expand a HOME_PATTERNS entry using os.scandir so traversal errors are reported instead of swallowed."""
    if not pattern:
        return [base]
    current = [base]
    for part in pattern.split("/"):
        nxt: list[Path] = []
        for d in current:
            if part == "*":
                try:
                    with os.scandir(d) as it:
                        entries = sorted(it, key=lambda e: e.name)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    _record_warning(f"unreadable directory {d}: {exc}", warnings)
                    continue
                for entry in entries:
                    try:
                        if entry.is_dir():
                            nxt.append(Path(entry.path))
                    except OSError as exc:
                        _record_warning(f"unreadable path {entry.path}: {exc}", warnings)
            else:
                cand = d / part
                try:
                    st = cand.stat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError as exc:
                    _record_warning(f"unreadable path {cand}: {exc}", warnings)
                    continue
                if stat.S_ISDIR(st.st_mode):
                    nxt.append(cand)
        current = nxt
    return current


def _iter_homes(base: Path, warnings: list[str] | None = None) -> list[Path]:
    """Expand HOME_PATTERNS relative to base literally while reporting directory-scanning errors."""
    homes: list[Path] = []
    seen: set[Path] = set()
    for hp in HOME_PATTERNS:
        for h in _expand_home_pattern(base, hp, warnings):
            if h not in seen:
                seen.add(h)
                homes.append(h)
    return homes


def _collect_slack_dirs(scan_roots: list[Path], direct: list[Path], warnings: list[str] | None = None) -> list[Path]:
    found: list[Path] = []
    candidates = list(direct)
    for base in scan_roots:
        for home in _iter_homes(base, warnings=warnings):
            for rel in SLACK_REL:
                candidates.append(home / rel)

    seen = set()
    for c in candidates:
        try:
            if _dir_exists_raising(c) and is_slack_dir(c):
                key = c.resolve()
                if key not in seen:
                    seen.add(key)
                    found.append(c)
        except PermissionError as exc:
            _record_warning(f"permission denied: {c} ({exc}; grant Full Disk Access to your terminal)", warnings)
        except OSError as exc:
            _record_warning(f"unreadable path {c}: {exc}", warnings)
    return found


@contextlib.contextmanager
def open_slack_dirs(root: Path, warnings: list[str] | None = None):
    """Yield (slack_dirs, display_path_fn), temporarily mounting unmounted APFS Time Machine snapshots on macOS."""
    root = root.expanduser()
    direct = [root] if _safe_is_slack_dir(root, warnings=warnings) else []
    if _is_timemachine_volume(root):
        with _open_timemachine_snapshots(root, warnings=warnings) as (extra, tmp_parent):
            dirs = _collect_slack_dirs([root, *extra], direct, warnings=warnings)
            tmp_prefix = (str(tmp_parent) + os.sep) if tmp_parent else None
            tmp_res_prefix = (str(tmp_parent.resolve()) + os.sep) if tmp_parent else None

            def _display(p: Path) -> str:
                s = str(p)
                if tmp_prefix and s.startswith(tmp_prefix):
                    return f"{root}{os.sep}{s[len(tmp_prefix):]}"
                if tmp_res_prefix and s.startswith(tmp_res_prefix):
                    return f"{root}{os.sep}{s[len(tmp_res_prefix):]}"
                return s

            yield dirs, _display
    else:
        yield _collect_slack_dirs([root], direct, warnings=warnings), str


def snapshot_label(path: Path, blob: Path) -> str:
    """Extract timestamp only from actual snapshot path components so dated ancestor folders never mislabel live caches."""
    for part in reversed(path.parts):
        if (
            SNAP_RE.fullmatch(part)
            or part.startswith("com.apple.TimeMachine.")
            or part.endswith((".backup", ".previous", ".local", ".inProgress", ".inprogress"))
        ):
            m = SNAP_RE.search(part)
            if m:
                return m.group(1)
    return dt.datetime.fromtimestamp(blob.stat().st_mtime).strftime("%Y-%m-%d-%H%M%S") + " (live)"


def _blob_number(blob: Path) -> int:
    """Parse Chromium's hex IndexedDB blob number so 'f' (15) sorts before '10' (16)."""
    return int(blob.name, 16) if HEX_RE.match(blob.name) else -1


def iter_blob_candidates(slack_dir: Path, warnings: list[str] | None = None):
    """Yield lightweight (mtime_ns, blob_num, rel_blob, blob_path) tuples for candidate Blink blobs."""
    idb = slack_dir / "IndexedDB"
    try:
        with os.scandir(idb) as it:
            blob_dirs = sorted(
                (Path(e.path) for e in it if "slack.com" in e.name and e.name.endswith(".indexeddb.blob") and e.is_dir()),
                key=lambda p: p.name,
            )
    except OSError as exc:
        _record_warning(f"unreadable IndexedDB directory {idb}: {exc}", warnings)
        return
    for blob_dir in blob_dirs:
        def _on_walk_err(err: OSError) -> None:
            _record_warning(f"unreadable path {err.filename or blob_dir}: {err}", warnings)

        for dirpath, _dirnames, filenames in os.walk(blob_dir, onerror=_on_walk_err):
            dp = Path(dirpath)
            for fn in filenames:
                f = dp / fn
                try:
                    st = f.stat()
                except OSError as exc:
                    _record_warning(f"unreadable blob {f}: {exc}", warnings)
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size < 4:
                    continue
                rel = f.relative_to(idb).as_posix()
                yield st.st_mtime_ns, _blob_number(f), rel, f


# ---------------------------------------------------------------- decoding
def _snappy_decompress(src: bytes) -> bytes:
    """Pure-Python raw Snappy block decompressor (used by Blink's ff 11 02 envelope)."""
    n = len(src)
    pos = 0
    expected = 0
    shift = 0
    while True:
        if pos >= n or shift >= 35:
            raise ValueError("truncated or invalid Snappy length varint")
        b = src[pos]
        pos += 1
        expected |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7

    out = bytearray()
    while pos < n:
        tag = src[pos]
        pos += 1
        elem_type = tag & 0x03
        if elem_type == 0:  # Literal
            len_code = tag >> 2
            if len_code < 60:
                lit_len = len_code + 1
            else:
                extra = len_code - 59
                if pos + extra > n:
                    raise ValueError("truncated Snappy literal length")
                lit_len = int.from_bytes(src[pos : pos + extra], "little") + 1
                pos += extra
            if pos + lit_len > n:
                raise ValueError("truncated Snappy literal payload")
            out.extend(src[pos : pos + lit_len])
            pos += lit_len
        else:
            if elem_type == 1:
                if pos + 1 > n:
                    raise ValueError("truncated Snappy copy-1")
                copy_len = ((tag >> 2) & 0x07) + 4
                offset = ((tag & 0xE0) << 3) | src[pos]
                pos += 1
            elif elem_type == 2:
                if pos + 2 > n:
                    raise ValueError("truncated Snappy copy-2")
                copy_len = (tag >> 2) + 1
                offset = int.from_bytes(src[pos : pos + 2], "little")
                pos += 2
            else:
                if pos + 4 > n:
                    raise ValueError("truncated Snappy copy-4")
                copy_len = (tag >> 2) + 1
                offset = int.from_bytes(src[pos : pos + 4], "little")
                pos += 4
            if offset <= 0 or offset > len(out):
                raise ValueError("invalid Snappy copy offset")
            if offset >= copy_len:
                start = len(out) - offset
                out.extend(out[start : start + copy_len])
            else:
                for _ in range(copy_len):
                    out.append(out[-offset])
    if len(out) != expected:
        raise ValueError(f"Snappy length mismatch: got {len(out)}, expected {expected}")
    return bytes(out)


def _plain(o):
    """Convert deserialized V8 values into JSON-safe Python values."""
    if isinstance(o, dict):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set, frozenset)):
        return [_plain(v) for v in o]
    if o is None or isinstance(o, (str, bool, int, float)):
        return o
    if isinstance(o, (bytes, bytearray)):
        return None
    if isinstance(o, dt.datetime):
        return o.isoformat()
    name = type(o).__name__
    if "Undefined" in name or repr(o) == "<Undefined>":
        return None
    return str(o)


def decode_blob(data: bytes):
    from ccl_chromium_reader.serialization_formats import ccl_blink_value_deserializer as blink
    from ccl_chromium_reader.serialization_formats import ccl_v8_value_deserializer as v8

    if data[:3] == b"\xff\x11\x02":  # Blink "requires processing" pseudo-version: snappy-compressed
        data = _snappy_decompress(data[3:])
    if data[:1] != b"\xff":
        raise ValueError("not a Blink-serialized value")
    i = 2
    if len(data) > 2 and data[i] == 0xFE:  # Blink trailer offset tag + 8-byte offset + 4-byte size
        i += 13
    d = v8.Deserializer(io.BytesIO(data[i:]), host_object_delegate=blink.BlinkV8Deserializer().read)
    return _plain(d.read())


# ---------------------------------------------------------------- normalizing
def _s(v):
    return v if isinstance(v, str) and v else None


def blocks_text(blocks) -> str:
    out: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            t = o.get("type")
            if t == "text" and isinstance(o.get("text"), str):
                out.append(o["text"])
            elif t == "link":
                out.append(f"<{o.get('url')}|{o.get('text') or o.get('url')}>")
            elif t == "user":
                out.append(f"<@{o.get('user_id')}>")
            elif t == "channel":
                out.append(f"<#{o.get('channel_id')}>")
            elif t == "emoji":
                out.append(f":{o.get('name')}:")
            elif isinstance(o.get("text"), dict):
                walk(o["text"])
            elif isinstance(o.get("text"), str) and t in ("mrkdwn", "plain_text"):
                out.append(o["text"])
            for k in ("elements", "fields", "blocks"):
                if isinstance(o.get(k), list):
                    for e in o[k]:
                        walk(e)
                    if t in ("rich_text_section", "rich_text_list", "section"):
                        out.append("\n")
        elif isinstance(o, list):
            for e in o:
                walk(e)

    walk(blocks)
    return "".join(out).strip()


_FILE_KEYS = ("id", "name", "title", "pretty_type", "permalink", "size")


def _file_updated_ts(raw_f: dict) -> int:
    tv = raw_f.get("updated")
    return tv if isinstance(tv, int) and not isinstance(tv, bool) and tv > 0 else 0


def _merge_file_meta(prev_f: dict | None, raw_f: dict) -> dict:
    out = dict(prev_f) if prev_f else {k: None for k in _FILE_KEYS}
    for k in _FILE_KEYS:
        v = raw_f.get(k)
        if k == "size":
            if isinstance(v, int) and not isinstance(v, bool):
                out[k] = v
        elif _s(v):
            out[k] = v
    return out


def norm_message(m: dict, files_by_id: dict) -> dict | None:
    ts = _s(m.get("ts"))
    if not ts:
        return None
    text = m.get("text") if isinstance(m.get("text"), str) else ""
    if not text and m.get("blocks"):
        text = blocks_text(m["blocks"])
    files = []
    for f in m.get("files") or []:
        if isinstance(f, str):
            files.append(dict(files_by_id.get(f) or _merge_file_meta(None, {"id": f})))
        elif isinstance(f, dict):
            fid = _s(f.get("id"))
            base_f = files_by_id.get(fid) if fid else None
            files.append(dict(base_f) if base_f else _merge_file_meta(None, f))
    atts = []
    for a in m.get("attachments") or []:
        if isinstance(a, dict):
            atts.append({k: _s(a.get(k)) for k in ("title", "title_link", "text", "fallback", "author_name", "service_name")})
    return {
        "ts": ts,
        "user": _s(m.get("user")) or _s(m.get("bot_id")),
        "username": _s(m.get("username")) or _s((m.get("bot_profile") or {}).get("name") if isinstance(m.get("bot_profile"), dict) else None),
        "subtype": _s(m.get("subtype")),
        "text": text,
        "thread_ts": _s(m.get("thread_ts")),
        "reply_count": m.get("reply_count") if isinstance(m.get("reply_count"), int) else 0,
        "files": files,
        "attachments": [a for a in atts if any(a.values())],
        "edited": bool(m.get("edited")),
    }


def norm_user(u: dict, labels: dict) -> dict:
    p = u.get("profile") if isinstance(u.get("profile"), dict) else {}
    fields = []
    for fid, fv in (p.get("fields") or {}).items():
        if isinstance(fv, dict) and _s(fv.get("value")):
            fields.append({"id": fid, "label": labels.get(fid, fid), "value": fv["value"], "alt": _s(fv.get("alt"))})
    return {
        "id": u.get("id"),
        "name": _s(u.get("name")),
        "real_name": _s(p.get("real_name")) or _s(u.get("real_name")),
        "display_name": _s(p.get("display_name")),
        "title": _s(p.get("title")),
        "email": _s(p.get("email")),
        "phone": _s(p.get("phone")),
        "skype": _s(p.get("skype")),
        "pronouns": _s(p.get("pronouns")),
        "tz": _s(u.get("tz_label")) or _s(u.get("tz")),
        "deleted": bool(u.get("deleted")),
        "is_bot": bool(u.get("is_bot")),
        "is_external": bool(u.get("isExternal")) or bool(u.get("is_stranger")),
        "image": _s(p.get("image_72")),
        "fields": fields,
    }


def _merge_user(prev: dict | None, raw_u: dict, labels: dict) -> dict:
    """Merge a newer member record without discarding earlier profile fields omitted from stub records."""
    inc = norm_user(raw_u, labels)
    if not prev:
        return inc
    out = dict(prev)
    out["id"] = inc["id"] or prev.get("id")
    if "name" in raw_u:
        out["name"] = inc["name"]
    if "tz_label" in raw_u or "tz" in raw_u:
        out["tz"] = inc["tz"]
    if "deleted" in raw_u:
        out["deleted"] = inc["deleted"]
    if "is_bot" in raw_u:
        out["is_bot"] = inc["is_bot"]
    if "isExternal" in raw_u or "is_stranger" in raw_u:
        out["is_external"] = inc["is_external"]

    prof = raw_u.get("profile") if isinstance(raw_u.get("profile"), dict) else None
    if prof is not None:
        if "real_name" in prof or "real_name" in raw_u:
            out["real_name"] = inc["real_name"]
        for key, pkey in (
            ("display_name", "display_name"),
            ("title", "title"),
            ("email", "email"),
            ("phone", "phone"),
            ("skype", "skype"),
            ("pronouns", "pronouns"),
            ("image", "image_72"),
        ):
            if pkey in prof:
                out[key] = inc[key]
        if "fields" in prof:
            raw_fields = prof["fields"]
            if isinstance(raw_fields, dict) and raw_fields:
                merged_fields: dict[str, dict] = {}
                for f in (prev.get("fields") or []):
                    fk = f.get("id") or f["label"]
                    entry = dict(f)
                    if entry.get("id") and entry["id"] in labels:
                        entry["label"] = labels[entry["id"]]
                    merged_fields[fk] = entry
                for fid, fv in raw_fields.items():
                    lbl = labels.get(fid, fid)
                    if isinstance(fv, dict) and _s(fv.get("value")):
                        merged_fields[fid] = {"id": fid, "label": lbl, "value": fv["value"], "alt": _s(fv.get("alt"))}
                    else:
                        merged_fields.pop(fid, None)
                out["fields"] = list(merged_fields.values())
    elif "real_name" in raw_u:
        out["real_name"] = inc["real_name"]
    return out


def norm_channel(c: dict) -> dict:
    kind = "dm" if c.get("is_im") else "group_dm" if c.get("is_mpim") else "private" if c.get("is_private") else "channel"
    topic = c.get("topic") if isinstance(c.get("topic"), dict) else {}
    purpose = c.get("purpose") if isinstance(c.get("purpose"), dict) else {}
    return {
        "id": c.get("id"),
        "name": _s(c.get("name")) or c.get("id"),
        "kind": kind,
        "dm_user": _s(c.get("user")),
        "topic": _s(topic.get("value")),
        "purpose": _s(purpose.get("value")),
        "archived": bool(c.get("is_archived")),
        "members": [x for x in (c.get("members") or []) if isinstance(x, str)],
    }


def _reconcile_files(archive: dict, state: dict) -> dict[str, dict]:
    """Update archive['files'] chronologically using file.updated watermarks and per-source provenance."""
    files_by_id: dict[str, dict] = archive.setdefault("files", {})
    ref_seen: dict[str, object] = archive.setdefault("_file_refs", {})
    max_fts_map: dict[str, int] = archive.setdefault("_file_max_fts", {})
    superseded_map: dict[str, list[object]] = archive.setdefault("_file_superseded", {})
    top_at_max_map: dict[str, bool] = archive.setdefault("_file_top_at_max", {})
    pending_top_map: dict[str, object] = archive.setdefault("_file_pending_top", {})

    raw_top: dict[tuple[str, str], tuple[int, object]] = {}
    for fid, raw_f in (state.get("files") or {}).items():
        if not isinstance(raw_f, dict):
            continue
        key = _s(raw_f.get("id")) or _s(fid)
        if not key:
            continue
        files_by_id.setdefault(key, _merge_file_meta(None, {"id": key}))
        raw_with_id = {"id": key, **raw_f}
        fts = _file_updated_ts(raw_f)
        for k in _FILE_KEYS:
            v = raw_with_id.get(k)
            valid = (isinstance(v, int) and not isinstance(v, bool)) if k == "size" else bool(_s(v))
            if valid:
                prev_top = raw_top.get((key, k))
                if prev_top is None or fts >= prev_top[0]:
                    raw_top[(key, k)] = (fts, v)

    cands_by_fk: dict[tuple[str, str], list[tuple[bool, int, object, object]]] = {}
    for (fid, k), (fts, v) in raw_top.items():
        rkey = f"__top__\t\t{fid}\t{k}"
        prev_ref = ref_seen.get(rkey)
        ref_seen[rkey] = v
        cands_by_fk.setdefault((fid, k), []).append((True, fts, v, prev_ref))

    inline_raw: list[tuple[float, str, str, dict]] = []
    for cid, msgs in (state.get("messages") or {}).items():
        if not isinstance(msgs, dict):
            continue
        for m in msgs.values():
            if not isinstance(m, dict):
                continue
            mts_str = _s(m.get("ts")) or ""
            try:
                mts = float(mts_str or 0)
            except (TypeError, ValueError):
                mts = 0.0
            for f in (m.get("files") or []):
                if isinstance(f, dict) and _s(f.get("id")):
                    inline_raw.append((mts, cid, mts_str, f))

    for _mts, cid, mts_str, f in sorted(inline_raw, key=lambda x: x[:3]):
        fid = f["id"]
        fts = _file_updated_ts(f)
        files_by_id.setdefault(fid, _merge_file_meta(None, {"id": fid}))
        for k in _FILE_KEYS:
            v = f.get(k)
            valid = (isinstance(v, int) and not isinstance(v, bool)) if k == "size" else bool(_s(v))
            if not valid:
                continue
            rkey = f"{cid}\t{mts_str}\t{fid}\t{k}"
            prev_ref = ref_seen.get(rkey)
            ref_seen[rkey] = v
            cands_by_fk.setdefault((fid, k), []).append((False, fts, v, prev_ref))

    for (fid, k), raw_cands in cands_by_fk.items():
        fkey = f"{fid}\t{k}"
        cur_val = files_by_id[fid].get(k)
        prior_max = max_fts_map.get(fkey, 0)
        sup = superseded_map.setdefault(fkey, [])
        snap_max = max([prior_max, *(c[1] for c in raw_cands if c[1] > 0)])
        cands = [c for c in raw_cands if not (0 < c[1] < snap_max)]
        if not cands:
            continue

        chosen_cand: tuple[bool, int, object, object] | None = None
        if snap_max > prior_max:
            at_max = [c for c in cands if c[1] == snap_max]
            top_at_max = [c for c in at_max if c[0]]
            mut_at_max = [c for c in at_max if c[3] is not None and c[2] != c[3] and c[2] != cur_val]
            chosen_cand = (top_at_max or mut_at_max or at_max)[0]
        else:
            mutated = [c for c in cands if c[3] is not None and c[2] != c[3] and c[2] != cur_val]
            if mutated:
                ts_mut = [c for c in mutated if snap_max > 0 and c[1] == snap_max]
                top_mut = [c for c in mutated if c[0]]
                chosen_cand = (ts_mut or top_mut or mutated)[0]
            else:
                if any(c[0] and c[2] == cur_val for c in cands):
                    pending_top_map.pop(fkey, None)
                pend_v = pending_top_map.get(fkey)
                new_top = [
                    c for c in cands if c[0] and c[2] != cur_val and (c[3] is None or (pend_v is not None and c[2] == pend_v))
                ]
                if new_top:
                    tv = new_top[0][2]
                    any_ts_corroboration = snap_max > 0 and any(
                        not c[0] and c[1] == snap_max and c[2] == cur_val for c in cands
                    )
                    first_seen_ts_corroboration = snap_max > 0 and any(
                        not c[0] and c[3] is None and c[1] == snap_max and c[2] == cur_val for c in cands
                    )
                    is_pending = pend_v is not None and tv == pend_v
                    blocked = any_ts_corroboration if (tv in sup or is_pending) else first_seen_ts_corroboration
                    if blocked:
                        pending_top_map[fkey] = tv
                    else:
                        chosen_cand = new_top[0]
                        pending_top_map.pop(fkey, None)
                if chosen_cand is None:
                    has_corroboration = cur_val is not None and any(c[2] == cur_val for c in cands)
                    if not has_corroboration:
                        cur_top_at_max = top_at_max_map.get(fkey, False)
                        first_seen = [
                            c
                            for c in cands
                            if not c[0]
                            and c[3] is None
                            and c[2] != cur_val
                            and c[2] not in sup
                            and (cur_val is None or c[1] == 0 or not cur_top_at_max)
                        ]
                        if first_seen:
                            ts_fs = [c for c in first_seen if snap_max > 0 and c[1] == snap_max]
                            chosen_cand = (ts_fs or first_seen)[0]

        if chosen_cand is not None:
            chosen_val = chosen_cand[2]
            if chosen_val != cur_val or chosen_cand[0]:
                pending_top_map.pop(fkey, None)
            else:
                pend_cur = pending_top_map.get(fkey)
                top_other = [
                    c[2]
                    for c in cands
                    if c[0] and c[2] != cur_val and (c[3] is None or c[3] != c[2] or (pend_cur is not None and c[2] == pend_cur))
                ]
                if top_other:
                    pending_top_map[fkey] = top_other[0]
                elif any(c[0] for c in cands):
                    pending_top_map.pop(fkey, None)
            if cur_val is not None and cur_val != chosen_val and cur_val not in sup:
                sup.append(cur_val)
            if chosen_val in sup:
                sup.remove(chosen_val)
            files_by_id[fid][k] = chosen_val
            top_at_max_map[fkey] = bool(chosen_cand[0] and snap_max > 0 and chosen_cand[1] == snap_max)
        elif any(c[0] and snap_max > 0 and c[1] == snap_max and c[2] == cur_val for c in cands):
            top_at_max_map[fkey] = True
        if snap_max > prior_max:
            max_fts_map[fkey] = snap_max

    return files_by_id


def merge_state(archive: dict, state: dict, label: str, source: str) -> dict:
    labels: dict[str, str] = {}
    for t in archive["teams"].values():
        if isinstance(t, dict) and isinstance(t.get("field_labels"), dict):
            labels.update(t["field_labels"])
    for t in (state.get("teams") or {}).values():
        if not isinstance(t, dict) or not t.get("id"):
            continue
        tid = t["id"]
        prev_t = archive["teams"].get(tid) if isinstance(archive["teams"].get(tid), dict) else {}
        t_labels = dict(prev_t.get("field_labels") or {})
        for f in ((t.get("profile") or {}).get("fields") or []):
            if isinstance(f, dict) and _s(f.get("id")):
                fid = f["id"]
                lbl = _s(f.get("label")) or t_labels.get(fid) or fid
                t_labels[fid] = lbl
                labels[fid] = lbl
        archive["teams"][tid] = {
            "id": tid,
            "name": _s(t.get("name")) or prev_t.get("name"),
            "domain": _s(t.get("domain")) or prev_t.get("domain"),
            "field_labels": t_labels,
        }
    for uid, u in (state.get("members") or {}).items():
        if isinstance(u, dict) and u.get("id"):
            archive["users"][uid] = _merge_user(archive["users"].get(uid), u, labels)
    if labels:
        for u in archive["users"].values():
            for f in (u.get("fields") or []):
                fid = f.get("id")
                if fid and fid in labels:
                    f["label"] = labels[fid]
    for bid, b in (state.get("bots") or {}).items():
        if isinstance(b, dict) and bid not in archive["users"]:
            archive["users"][bid] = {"id": bid, "name": _s(b.get("name")), "real_name": _s(b.get("name")), "is_bot": True, "fields": []}
    for cid, c in (state.get("channels") or {}).items():
        if isinstance(c, dict) and c.get("id"):
            archive["channels"][cid] = norm_channel(c)
    files_by_id = _reconcile_files(archive, state)
    ref_seen: dict[str, object] = archive.setdefault("_file_refs", {})
    added = 0
    for cid, msgs in (state.get("messages") or {}).items():
        if not isinstance(msgs, dict):
            continue
        bucket = archive["messages"].setdefault(cid, {})
        for m in msgs.values():
            if isinstance(m, dict):
                nm = norm_message(m, files_by_id)
                for raw_mf in (m.get("files") or []):
                    if isinstance(raw_mf, str) and raw_mf in files_by_id and nm:
                        for k in _FILE_KEYS:
                            fv = files_by_id[raw_mf].get(k)
                            if fv is not None:
                                ref_seen[f"{cid}\t{nm['ts']}\t{raw_mf}\t{k}"] = fv
                if nm:
                    added += nm["ts"] not in bucket
                    bucket[nm["ts"]] = nm
        archive["channels"].setdefault(cid, {"id": cid, "name": cid, "kind": "channel", "members": []})
    for msgs_bucket in archive["messages"].values():
        iter_msgs = msgs_bucket.values() if isinstance(msgs_bucket, dict) else msgs_bucket
        for em in iter_msgs:
            em["files"] = [
                dict(files_by_id[ef["id"]]) if isinstance(ef, dict) and _s(ef.get("id")) and ef["id"] in files_by_id else ef
                for ef in (em.get("files") or [])
            ]
    archive["sources"].append({"snapshot": label, "path": source, "new_messages": added})
    return archive


def build_archive(roots: list[Path]) -> dict:
    warnings: list[str] = []
    archive = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "sources": [],
        "warnings": warnings,
        "teams": {},
        "users": {},
        "channels": {},
        "files": {},
        "messages": {},
    }
    with contextlib.ExitStack() as stack:
        candidates: list[tuple[str, int, int, str, str, str, Path]] = []
        for root in roots:
            dirs, display_path = stack.enter_context(open_slack_dirs(root, warnings=warnings))
            if not dirs:
                print(f"- no Slack data found under {root}", file=sys.stderr)
            for d in dirs:
                disp = display_path(d)
                for mtime_ns, blob_num, rel_blob, blob in iter_blob_candidates(d, warnings=warnings):
                    label = snapshot_label(Path(disp), blob)
                    candidates.append((label, mtime_ns, blob_num, rel_blob, str(blob), disp, blob))

        # Stream in chronological order (oldest snapshot first; within a snapshot by blob mtime then
        # Chromium's hex blob counter) without retaining multiple decoded Redux states in memory.
        invalid_digests: set[str] = set()
        seen_mount_blobs: set[tuple[str, str, str]] = set()
        prev_digest: str | None = None
        for label, _mtime_ns, _blob_num, rel_blob, _blob_str, src, blob in sorted(candidates, key=lambda x: x[:5]):
            try:
                raw = blob.read_bytes()
            except OSError as exc:
                _record_warning(f"unreadable blob {blob}: {exc}", warnings)
                continue
            if len(raw) < 4 or raw[0] != 0xFF:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            mount_key = (label, rel_blob, digest)
            if digest in invalid_digests or mount_key in seen_mount_blobs:
                continue
            seen_mount_blobs.add(mount_key)
            if digest == prev_digest:
                continue
            try:
                state = decode_blob(raw)
            except Exception as e:  # noqa: BLE001 - non-Redux IndexedDB blobs are skipped
                print(f"  skip {blob.name}: {e.__class__.__name__}", file=sys.stderr)
                invalid_digests.add(digest)
                continue
            finally:
                del raw
            if not (isinstance(state, dict) and "messages" in state and "members" in state):
                invalid_digests.add(digest)
                continue
            prev_digest = digest
            merge_state(archive, state, label, src)
            print(f"+ {label}: {src}", file=sys.stderr)
            del state

    archive.pop("_file_refs", None)
    archive.pop("_file_max_fts", None)
    archive.pop("_file_superseded", None)
    archive.pop("_file_top_at_max", None)
    archive.pop("_file_pending_top", None)
    for cid in list(archive["messages"]):
        archive["messages"][cid] = sorted(archive["messages"][cid].values(), key=lambda m: float(m["ts"]))
        if not archive["messages"][cid]:
            del archive["messages"][cid]
    return archive


def summarize(a: dict) -> str:
    n = sum(len(v) for v in a["messages"].values())
    tss = [float(m["ts"]) for v in a["messages"].values() for m in v]
    rng = ""
    if tss:
        f = lambda t: dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d")  # noqa: E731
        rng = f", {f(min(tss))} -> {f(max(tss))}"
    emails = sum(1 for u in a["users"].values() if u.get("email"))
    warn = f"; {len(a['warnings'])} warning(s)" if a.get("warnings") else ""
    return (f"{len(a['sources'])} snapshot(s), {n} messages in {len(a['messages'])} conversations{rng}; "
            f"{len(a['users'])} people ({emails} with email), {len(a['channels'])} channels known{warn}")


# ---------------------------------------------------------------- private I/O
_WIN_SID: str | None = None


def _restrict_windows_acl(path: Path, *, is_dir: bool) -> None:
    """Restrict NTFS ACL to the current user SID on Windows; fail closed if ACL cannot be set."""
    global _WIN_SID
    if _WIN_SID is None:
        who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=False)
        if who.returncode != 0:
            raise PermissionError(f"Unable to determine current Windows user SID for {path}")
        rows = list(csv.reader(io.StringIO(who.stdout.strip())))
        if not rows or len(rows[0]) < 2 or not rows[0][1].startswith("S-1-"):
            raise PermissionError(f"Unexpected Windows SID output when securing {path}")
        _WIN_SID = rows[0][1]
    perm = f"*{_WIN_SID}:(OI)(CI)(F)" if is_dir else f"*{_WIN_SID}:(F)"
    res = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", perm], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise PermissionError(f"Failed to set owner-only Windows ACL on {path}: {res.stderr.strip()}")


def _ensure_private_dir(path: Path) -> Path:
    """Create missing directories 0700 while allowing existing directories reached via symlinks (e.g. macOS /tmp)."""
    cur = path.absolute()
    if cur.exists():
        if not cur.is_dir():
            raise NotADirectoryError(f"Output directory path is not a directory: {path}")
        return cur.resolve()

    missing_names: list[str] = []
    while not cur.exists():
        if cur.is_symlink():
            raise PermissionError(f"Refusing to create directory through dangling symlink: {cur}")
        parent = cur.parent
        if parent == cur:
            break
        missing_names.append(cur.name)
        cur = parent

    if not cur.is_dir():
        raise NotADirectoryError(f"Output ancestor is not a directory: {cur}")
    base = cur.resolve()
    for name in reversed(missing_names):
        base = base / name
        if base.is_symlink():
            raise PermissionError(f"Refusing to traverse symlink while creating directory: {base}")
        base.mkdir(mode=0o700, exist_ok=False)
        if os.name == "nt":
            _restrict_windows_acl(base, is_dir=True)
        else:
            os.chmod(base, 0o700)
            st = base.lstat()
            if not stat.S_ISDIR(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                raise PermissionError(f"Unable to enforce 0700 permissions on {base}")
    return base


def _write_private_text(path: Path, content: str) -> None:
    """Atomically write content to path with verified owner-only permissions, refusing symlinked target files."""
    if path.is_symlink():
        raise PermissionError(f"Refusing to overwrite symlink: {path}")
    real_parent = _ensure_private_dir(path.absolute().parent)
    target = real_parent / path.name
    if target.is_symlink():
        raise PermissionError(f"Refusing to overwrite symlink: {path}")
    fd, tmp_str = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=real_parent)
    tmp_path = Path(tmp_str)
    try:
        if os.name == "nt":
            os.close(fd)
            fd = -1
            _restrict_windows_acl(tmp_path, is_dir=False)
            tmp_path.write_text(content, encoding="utf-8", newline="")
        else:
            os.fchmod(fd, 0o600)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                raise PermissionError(f"Unable to enforce 0600 permissions on temporary file for {path}")
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fd = -1
                fh.write(content)
        if path.is_symlink() or target.is_symlink():
            raise PermissionError(f"Refusing to overwrite symlink: {path}")
        os.replace(tmp_path, target)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _has_person_identity(u: dict) -> bool:
    return bool(u and not u.get("is_bot") and any(u.get(k) for k in ("real_name", "display_name", "name", "email", "phone")))


def _csv_safe(value: str) -> str:
    """Neutralize spreadsheet formula interpretation (=, +, -, @, tab, CR) so values and +phones display safely."""
    if not value:
        return ""
    if value[0] in ("=", "+", "-", "@", "\t", "\r") or value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_people_csv(archive: dict, out: Path) -> Path:
    rows = [u for u in archive["users"].values() if _has_person_identity(u)]
    rows.sort(key=lambda u: (u.get("real_name") or u.get("name") or "").lower())
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["real_name", "display_name", "username", "title", "email", "phone", "tz", "deleted", "extra_fields"])
    for u in rows:
        extra = "; ".join(f"{f['label']}: {f['value']}" for f in (u.get("fields") or []))
        w.writerow([
            _csv_safe(u.get("real_name") or ""),
            _csv_safe(u.get("display_name") or ""),
            _csv_safe(u.get("name") or ""),
            _csv_safe(u.get("title") or ""),
            _csv_safe(u.get("email") or ""),
            _csv_safe(u.get("phone") or ""),
            _csv_safe(u.get("tz") or ""),
            "yes" if u.get("deleted") else "no",
            _csv_safe(extra),
        ])
    _write_private_text(out, buf.getvalue())
    return out


# ---------------------------------------------------------------- viewer
def render_html(archive: dict, out: Path) -> Path:
    tpl = (HERE / "viewer.html").read_text(encoding="utf-8")
    blob = (
        json.dumps(archive, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    _write_private_text(out, tpl.replace("/*__ARCHIVE__*/null", blob))
    return out


# ---------------------------------------------------------------- cli
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="list Slack caches found under PATH(s)")
    s.add_argument("paths", nargs="+", type=Path)
    e = sub.add_parser("extract", help="decode and merge caches into an archive JSON")
    e.add_argument("paths", nargs="+", type=Path)
    e.add_argument("-o", "--output", type=Path, default=DEFAULT_OUT / "slack-archive.json")
    v = sub.add_parser("view", help="render an archive JSON as an offline HTML viewer")
    v.add_argument("archive", type=Path)
    v.add_argument("-o", "--output", type=Path)
    v.add_argument("--no-open", action="store_true")
    r = sub.add_parser("run", help="extract + view in one step")
    r.add_argument("paths", nargs="+", type=Path)
    r.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    r.add_argument("--no-open", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "scan":
        for p in a.paths:
            with open_slack_dirs(p) as (dirs, display_path):
                for d in dirs:
                    blobs = [b for _m, _n, _rel, b in iter_blob_candidates(d)]
                    print(f"{display_path(d)}\t{len(blobs)} blob(s)")
        return 0

    if a.cmd in ("extract", "run"):
        archive = build_archive(a.paths)
        if not archive["sources"]:
            print("No decodable Slack caches found.", file=sys.stderr)
            return 1
        if a.cmd == "run":
            _ensure_private_dir(a.out_dir)
            jpath = a.out_dir / "slack-archive.json"
        else:
            jpath = a.output
        _write_private_text(jpath, json.dumps(archive))
        print(summarize(archive))
        print(f"archive: {jpath}")
        if a.cmd == "extract":
            return 0
        csv_path = write_people_csv(archive, a.out_dir / "people.csv")
        html = render_html(archive, a.out_dir / "slack-snapshot.html")
        print(f"people:  {csv_path}")
        print(f"viewer:  {html}")
        if not a.no_open:
            webbrowser.open(html.resolve().as_uri())
        return 0

    if a.cmd == "view":
        archive = json.loads(a.archive.read_text(encoding="utf-8"))
        html = render_html(archive, a.output or a.archive.with_name("slack-snapshot.html"))
        print(f"viewer: {html}")
        if not a.no_open:
            webbrowser.open(html.resolve().as_uri())
        return 0


if __name__ == "__main__":
    sys.exit(main())
