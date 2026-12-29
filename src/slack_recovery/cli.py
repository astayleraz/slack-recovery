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
import glob
import hashlib
import io
import json
import os
import re
import sys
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


# ---------------------------------------------------------------- discovery
def is_slack_dir(p: Path) -> bool:
    return (p / "IndexedDB").is_dir() and any((p / "IndexedDB").glob("*slack.com*.indexeddb.*"))


def find_slack_dirs(root: Path) -> list[Path]:
    root = root.expanduser()
    found: list[Path] = []
    candidates = [root] if is_slack_dir(root) else []
    for hp in HOME_PATTERNS:
        for home in glob.glob(str(root / hp)) if hp else [str(root)]:
            for rel in SLACK_REL:
                candidates.append(Path(home) / rel)
    # APFS Time Machine volumes expose older snapshots under /Volumes/.timemachine
    is_tm_vol = (
        str(root).startswith("/Volumes/")
        and Path("/Volumes/.timemachine").is_dir()
        and (
            "Backups of " in root.name
            or (root / "backup_manifest.plist").exists()
            or any(root.glob("*.previous"))
        )
    )
    if is_tm_vol:
        for home in glob.glob("/Volumes/.timemachine/*/*.backup/*.backup/Data/Users/*"):
            for rel in SLACK_REL:
                candidates.append(Path(home) / rel)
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
    if data[i] == 0xFE:  # Blink trailer offset tag + 8-byte offset + 4-byte size
        i += 13
    d = v8.Deserializer(io.BytesIO(data[i:]), host_object_delegate=blink.BlinkV8Deserializer().read)
    return _plain(d.read())


def load_states(slack_dir: Path, decoded_cache: dict[str, dict | None] | None = None):
    """Yield (blob_path, sha256_hex, redux_state) for decodable Redux blobs in a Slack dir."""
    cache = decoded_cache if decoded_cache is not None else {}
    for blob_dir in (slack_dir / "IndexedDB").glob("*slack.com*.indexeddb.blob"):
        for f in sorted(blob_dir.rglob("*")):
            if not f.is_file() or f.stat().st_size < 1024:
                continue
            raw = f.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if digest in cache:
                state = cache[digest]
            else:
                try:
                    state = decode_blob(raw)
                except Exception as e:  # noqa: BLE001 - non-Redux IndexedDB blobs are skipped
                    print(f"  skip {f.name}: {e.__class__.__name__}", file=sys.stderr)
                    cache[digest] = None
                    continue
                if not (isinstance(state, dict) and "messages" in state and "members" in state):
                    cache[digest] = None
                    continue
                cache[digest] = state
            if state is not None:
                yield f, digest, state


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
    loaded = []
    decoded_cache: dict[str, dict | None] = {}
    seen_label_digest: set[tuple[str, str]] = set()
    for root in roots:
        dirs = find_slack_dirs(root)
        if not dirs:
            print(f"- no Slack data found under {root}", file=sys.stderr)
        for d in dirs:
            for blob, digest, state in load_states(d, decoded_cache):
                label = snapshot_label(d, blob)
                if (label, digest) in seen_label_digest:
                    continue
                seen_label_digest.add((label, digest))
                loaded.append((label, str(d), digest, state))
    # Merge oldest first so newer snapshots win; skip only consecutive unchanged blobs
    # so an A -> B -> A revert at a later timestamp still applies A as the latest state.
    prev_digest: str | None = None
    for label, src, digest, state in sorted(loaded, key=lambda x: x[0]):
        if digest == prev_digest:
            continue
        prev_digest = digest
        merge_state(archive, state, label, src)
        print(f"+ {label}: {src}", file=sys.stderr)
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


def _ensure_private_dir(path: Path) -> None:
    """Create missing directories without altering permissions on pre-existing ones."""
    missing: list[Path] = []
    cur = path.resolve()
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass


def _open_private_text(path: Path):
    """Open path for writing with owner-only (0600) permissions, even on overwrite."""
    _ensure_private_dir(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return os.fdopen(fd, "w", encoding="utf-8", newline="")


def _write_private_text(path: Path, content: str) -> None:
    with _open_private_text(path) as fh:
        fh.write(content)


def _has_person_identity(u: dict) -> bool:
    return bool(u and not u.get("is_bot") and any(u.get(k) for k in ("real_name", "display_name", "name", "email", "phone")))


def write_people_csv(archive: dict, out: Path) -> Path:
    rows = [u for u in archive["users"].values() if _has_person_identity(u)]
    rows.sort(key=lambda u: (u.get("real_name") or u.get("name") or "").lower())
    with _open_private_text(out) as fh:
        w = csv.writer(fh)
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
