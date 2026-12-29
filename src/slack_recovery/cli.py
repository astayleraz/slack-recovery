# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "ccl_chromium_reader @ git+https://github.com/cclgroupltd/ccl_chromium_reader.git",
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
import csv
import datetime as dt
import hashlib
import io
import json
import os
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


# ---------------------------------------------------------------- discovery
def is_slack_dir(p: Path) -> bool:
    return (p / "IndexedDB").is_dir() and any((p / "IndexedDB").glob("*slack.com*.indexeddb.*"))


def _timemachine_snapshot_mounts(vol_root: Path, mount_output: str | None = None) -> list[Path]:
    """Return mounted /Volumes/.timemachine snapshot roots belonging specifically to vol_root."""
    if mount_output is None:
        if sys.platform != "darwin":
            return []
        try:
            res = subprocess.run(["mount"], capture_output=True, text=True, check=False)
        except OSError:
            return []
        mount_output = res.stdout

    target = str(vol_root.resolve())
    entries: list[tuple[str, str]] = []
    dev: str | None = None
    for line in mount_output.splitlines():
        if " on " not in line or " (" not in line:
            continue
        spec, rest = line.split(" on ", 1)
        mp = rest.rsplit(" (", 1)[0]
        entries.append((spec, mp))
        if mp == target:
            dev = spec
    if not dev:
        return []
    suffix = f"@{dev}"
    return [Path(mp) for spec, mp in entries if spec.endswith(suffix) and mp.startswith("/Volumes/.timemachine/")]


def _iter_homes(base: Path) -> list[Path]:
    """Expand HOME_PATTERNS relative to base while treating base itself literally (no glob metachar expansion)."""
    homes: list[Path] = []
    for hp in HOME_PATTERNS:
        if not hp:
            homes.append(base)
        else:
            try:
                homes.extend(base.glob(hp))
            except PermissionError as exc:
                print(f"! permission denied: {base} ({exc})", file=sys.stderr)
    return homes


def find_slack_dirs(root: Path) -> list[Path]:
    root = root.expanduser()
    found: list[Path] = []
    candidates = [root] if is_slack_dir(root) else []
    scan_roots = [root]
    is_tm_vol = (
        str(root).startswith("/Volumes/")
        and (
            "Backups of " in root.name
            or (root / "backup_manifest.plist").exists()
            or any(root.glob("*.previous"))
        )
    )
    if is_tm_vol:
        scan_roots.extend(_timemachine_snapshot_mounts(root))

    for base in scan_roots:
        for home in _iter_homes(base):
            for rel in SLACK_REL:
                candidates.append(home / rel)

    seen = set()
    for c in candidates:
        try:
            if c.is_dir() and is_slack_dir(c):
                key = c.resolve()
                if key not in seen:
                    seen.add(key)
                    found.append(c)
        except PermissionError:
            print(f"! permission denied: {c} (grant Full Disk Access to your terminal)", file=sys.stderr)
    return found


def snapshot_label(path: Path, blob: Path) -> str:
    m = SNAP_RE.search(str(path))
    if m:
        return m.group(1)
    return dt.datetime.fromtimestamp(blob.stat().st_mtime).strftime("%Y-%m-%d-%H%M%S") + " (live)"


def _blob_number(blob: Path) -> int:
    """Parse Chromium's hex IndexedDB blob number so 'f' (15) sorts before '10' (16)."""
    return int(blob.name, 16) if HEX_RE.match(blob.name) else -1


def iter_blob_candidates(slack_dir: Path):
    """Yield lightweight (mtime_ns, blob_num, blob_path) tuples for candidate Blink blobs."""
    for blob_dir in (slack_dir / "IndexedDB").glob("*slack.com*.indexeddb.blob"):
        for f in blob_dir.rglob("*"):
            try:
                st = f.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size < 4:
                continue
            yield st.st_mtime_ns, _blob_number(f), f


# ---------------------------------------------------------------- decoding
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
        import ccl_simplesnappy

        data = ccl_simplesnappy.decompress(io.BytesIO(data[3:]))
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
            f = files_by_id.get(f, {"id": f})
        if isinstance(f, dict):
            files.append({k: f.get(k) for k in ("id", "name", "title", "pretty_type", "permalink", "size")})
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
    p = u.get("profile") or {}
    fields = []
    for fid, fv in (p.get("fields") or {}).items():
        if isinstance(fv, dict) and _s(fv.get("value")):
            fields.append({"label": labels.get(fid, fid), "value": fv["value"], "alt": _s(fv.get("alt"))})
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


def merge_state(archive: dict, state: dict, label: str, source: str) -> dict:
    labels = {}
    for t in (state.get("teams") or {}).values():
        if not isinstance(t, dict):
            continue
        archive["teams"][t.get("id")] = {"id": t.get("id"), "name": t.get("name"), "domain": t.get("domain")}
        for f in ((t.get("profile") or {}).get("fields") or []):
            if isinstance(f, dict) and f.get("id"):
                labels[f["id"]] = f.get("label") or f["id"]
    for uid, u in (state.get("members") or {}).items():
        if isinstance(u, dict) and u.get("id"):
            archive["users"][uid] = norm_user(u, labels)
    for bid, b in (state.get("bots") or {}).items():
        if isinstance(b, dict) and bid not in archive["users"]:
            archive["users"][bid] = {"id": bid, "name": _s(b.get("name")), "real_name": _s(b.get("name")), "is_bot": True, "fields": []}
    for cid, c in (state.get("channels") or {}).items():
        if isinstance(c, dict) and c.get("id"):
            archive["channels"][cid] = norm_channel(c)
    files_by_id = {k: v for k, v in (state.get("files") or {}).items() if isinstance(v, dict)}
    added = 0
    for cid, msgs in (state.get("messages") or {}).items():
        if not isinstance(msgs, dict):
            continue
        bucket = archive["messages"].setdefault(cid, {})
        for m in msgs.values():
            if isinstance(m, dict):
                nm = norm_message(m, files_by_id)
                if nm:
                    added += nm["ts"] not in bucket
                    bucket[nm["ts"]] = nm
        archive["channels"].setdefault(cid, {"id": cid, "name": cid, "kind": "channel", "members": []})
    archive["sources"].append({"snapshot": label, "path": source, "new_messages": added})
    return archive


def build_archive(roots: list[Path]) -> dict:
    archive = {"generated_at": dt.datetime.now().isoformat(timespec="seconds"), "sources": [], "teams": {}, "users": {}, "channels": {}, "messages": {}}
    candidates: list[tuple[str, int, int, str, str, Path]] = []
    for root in roots:
        dirs = find_slack_dirs(root)
        if not dirs:
            print(f"- no Slack data found under {root}", file=sys.stderr)
        for d in dirs:
            for mtime_ns, blob_num, blob in iter_blob_candidates(d):
                label = snapshot_label(d, blob)
                candidates.append((label, mtime_ns, blob_num, str(blob), str(d), blob))

    # Stream in chronological order (oldest snapshot first; within a snapshot by blob mtime then
    # Chromium's hex blob counter) without retaining multiple decoded Redux states in memory.
    invalid_digests: set[str] = set()
    seen_label_digest: set[tuple[str, str]] = set()
    prev_digest: str | None = None
    for label, _mtime_ns, _blob_num, _blob_str, src, blob in sorted(candidates, key=lambda x: x[:4]):
        try:
            raw = blob.read_bytes()
        except OSError:
            continue
        if len(raw) < 4 or raw[0] != 0xFF:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in invalid_digests or (label, digest) in seen_label_digest:
            continue
        if digest == prev_digest:
            seen_label_digest.add((label, digest))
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
        seen_label_digest.add((label, digest))
        prev_digest = digest
        merge_state(archive, state, label, src)
        print(f"+ {label}: {src}", file=sys.stderr)
        del state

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
    return (f"{len(a['sources'])} snapshot(s), {n} messages in {len(a['messages'])} conversations{rng}; "
            f"{len(a['users'])} people ({emails} with email), {len(a['channels'])} channels known")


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


def _ensure_private_dir(path: Path) -> None:
    """Create missing directories with owner-only permissions without modifying pre-existing ones."""
    if path.is_symlink():
        raise PermissionError(f"Refusing to use symlinked output directory: {path}")
    missing: list[Path] = []
    cur = path.absolute()
    while not cur.exists() and not cur.is_symlink():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=False)
        if os.name == "nt":
            _restrict_windows_acl(d, is_dir=True)
        else:
            os.chmod(d, 0o700)
            st = d.lstat()
            if not stat.S_ISDIR(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                raise PermissionError(f"Unable to enforce 0700 permissions on {d}")


def _write_private_text(path: Path, content: str) -> None:
    """Atomically write content to path with verified owner-only permissions, refusing symlinks."""
    if path.is_symlink():
        raise PermissionError(f"Refusing to overwrite symlink: {path}")
    parent = path.absolute().parent
    _ensure_private_dir(parent)
    fd, tmp_str = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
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
        if path.is_symlink():
            raise PermissionError(f"Refusing to overwrite symlink: {path}")
        os.replace(tmp_path, path)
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


def write_people_csv(archive: dict, out: Path) -> Path:
    rows = [u for u in archive["users"].values() if _has_person_identity(u)]
    rows.sort(key=lambda u: (u.get("real_name") or u.get("name") or "").lower())
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["real_name", "display_name", "username", "title", "email", "phone", "tz", "deleted", "extra_fields"])
    for u in rows:
        extra = "; ".join(f"{f['label']}: {f['value']}" for f in (u.get("fields") or []))
        w.writerow([
            u.get("real_name") or "",
            u.get("display_name") or "",
            u.get("name") or "",
            u.get("title") or "",
            u.get("email") or "",
            u.get("phone") or "",
            u.get("tz") or "",
            "yes" if u.get("deleted") else "no",
            extra,
        ])
    _write_private_text(out, buf.getvalue())
    return out


# ---------------------------------------------------------------- viewer
def render_html(archive: dict, out: Path) -> Path:
    tpl = (HERE / "viewer.html").read_text(encoding="utf-8")
    blob = json.dumps(archive, separators=(",", ":")).replace("</", "<\\/")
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
            for d in find_slack_dirs(p):
                blobs = [b for bd in (d / "IndexedDB").glob("*.indexeddb.blob") for b in bd.rglob("*") if b.is_file()]
                print(f"{d}\t{len(blobs)} blob(s)")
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
