#!/usr/bin/env python3
"""Unit tests for slack_recovery."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from slack_recovery import cli  # noqa: E402


def _v8_str(s: str) -> bytes:
    b = s.encode("latin1")
    return b'"' + bytes([len(b)]) + b


def _build_snappy_blink_v8_blob(email: str = "alice@example.com", text: str = "hi", *, small: bool = False) -> bytes:
    """Build a Snappy-wrapped Blink+V8 wire-format Redux persistence blob (either ~200B or >1KB)."""
    v8_payload = (
        b"\xff\x14"
        + b"o"
        + _v8_str("messages")
        + b"o"
        + _v8_str("C1")
        + b"o"
        + _v8_str("1700000000.000100")
        + b"o"
        + _v8_str("ts")
        + _v8_str("1700000000.000100")
        + _v8_str("user")
        + _v8_str("U1")
        + _v8_str("text")
        + _v8_str(text)
        + b"{\x03{\x01{\x01"
        + _v8_str("members")
        + b"o"
        + _v8_str("U1")
        + b"o"
        + _v8_str("id")
        + _v8_str("U1")
        + _v8_str("name")
        + _v8_str("alice")
        + _v8_str("profile")
        + b"o"
        + _v8_str("email")
        + _v8_str(email)
        + _v8_str("real_name")
        + _v8_str("Alice")
        + b"{\x02{\x03{\x01{\x02"
    )
    tail = b"" if small else (bytes(range(256)) * 5)
    blink_uncompressed = b"\xff\x15\xfe" + (b"\x00" * 12) + v8_payload + tail
    n = len(blink_uncompressed)
    varint_n = bytes([n]) if n < 128 else bytes([(n & 0x7F) | 0x80, n >> 7])
    snappy_stream = varint_n + bytes([61 << 2]) + (n - 1).to_bytes(2, "little") + blink_uncompressed
    return b"\xff\x11\x02" + snappy_stream


@contextlib.contextmanager
def _ensure_decoder_modules():
    """Use real ccl_chromium_reader when installed; otherwise provide a minimal wire-compatible reader."""
    try:
        import ccl_chromium_reader.serialization_formats.ccl_blink_value_deserializer  # noqa: F401
        import ccl_simplesnappy  # noqa: F401

        yield
        return
    except ImportError:
        pass

    snappy_mod = types.ModuleType("ccl_simplesnappy")

    def _decompress(buf):
        raw = buf.read()
        i = 0
        shift = 0
        expected = 0
        while True:
            b = raw[i]
            i += 1
            expected |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        tag = raw[i]
        i += 1
        assert tag == (61 << 2), f"unexpected snappy tag {tag}"
        lit_len = int.from_bytes(raw[i : i + 2], "little") + 1
        i += 2
        out = raw[i : i + lit_len]
        assert len(out) == expected
        return out

    snappy_mod.decompress = _decompress  # type: ignore[attr-defined]

    v8_mod = types.ModuleType("ccl_chromium_reader.serialization_formats.ccl_v8_value_deserializer")

    class _MiniV8Deserializer:
        def __init__(self, stream, host_object_delegate=None):
            self.buf = stream.read()
            assert self.buf[:2] == b"\xff\x14", f"expected V8 header, got {self.buf[:4]!r}"
            self.pos = 2

        def _read_val(self):
            tag = self.buf[self.pos : self.pos + 1]
            self.pos += 1
            if tag == b'"':
                ln = self.buf[self.pos]
                self.pos += 1
                s = self.buf[self.pos : self.pos + ln].decode("latin1")
                self.pos += ln
                return s
            if tag == b"o":
                obj = {}
                while self.buf[self.pos : self.pos + 1] != b"{":
                    k = self._read_val()
                    obj[k] = self._read_val()
                self.pos += 1
                cnt = self.buf[self.pos]
                self.pos += 1
                assert cnt == len(obj)
                return obj
            raise ValueError(f"unsupported mini-v8 tag {tag!r}")

        def read(self):
            return self._read_val()

    v8_mod.Deserializer = _MiniV8Deserializer  # type: ignore[attr-defined]

    blink_mod = types.ModuleType("ccl_chromium_reader.serialization_formats.ccl_blink_value_deserializer")

    class _MiniBlink:
        def read(self, *args, **kwargs):
            return None

    blink_mod.BlinkV8Deserializer = _MiniBlink  # type: ignore[attr-defined]

    pkg_root = types.ModuleType("ccl_chromium_reader")
    pkg_sf = types.ModuleType("ccl_chromium_reader.serialization_formats")
    pkg_sf.ccl_blink_value_deserializer = blink_mod  # type: ignore[attr-defined]
    pkg_sf.ccl_v8_value_deserializer = v8_mod  # type: ignore[attr-defined]
    pkg_root.serialization_formats = pkg_sf  # type: ignore[attr-defined]

    injected = {
        "ccl_simplesnappy": snappy_mod,
        "ccl_chromium_reader": pkg_root,
        "ccl_chromium_reader.serialization_formats": pkg_sf,
        "ccl_chromium_reader.serialization_formats.ccl_blink_value_deserializer": blink_mod,
        "ccl_chromium_reader.serialization_formats.ccl_v8_value_deserializer": v8_mod,
    }
    with mock.patch.dict(sys.modules, injected):
        yield


def _sample_state(
    msg_ts: str = "1700000000.000100",
    msg_text: str = "Hello <@U1>!",
    email: str = "alice@example.com",
) -> dict:
    return {
        "teams": {
            "T1": {
                "id": "T1",
                "name": "ExampleOrg",
                "domain": "example",
                "profile": {"fields": [{"id": "Xf1", "label": "GitHub"}]},
            }
        },
        "members": {
            "U1": {
                "id": "U1",
                "name": "alice",
                "real_name": "Alice Smith",
                "tz_label": "Mountain Standard Time",
                "deleted": False,
                "is_bot": False,
                "profile": {
                    "real_name": "Alice Smith",
                    "display_name": "alice",
                    "title": '<a href="x" onmouseover="alert(1)">Staff Engineer</a>',
                    "email": email,
                    "phone": "+1-555-0100",
                    "fields": {"Xf1": {"value": "https://github.com/alice", "alt": "alice"}},
                },
            },
            "U2": {
                "id": "U2",
                "name": "mallory",
                "real_name": "Mallory",
                "deleted": False,
                "is_bot": False,
                "profile": {
                    "real_name": "Mallory",
                    "display_name": '=HYPERLINK("https://evil.invalid",A1)',
                    "email": "mallory@example.com",
                },
            },
            "UEMPTY": {
                "id": "UEMPTY",
                "is_bot": False,
                "profile": {},
            },
            "UBOT": {
                "id": "UBOT",
                "name": "buildbot",
                "is_bot": True,
                "profile": {"real_name": "Build Bot"},
            },
        },
        "channels": {
            "C1": {
                "id": "C1",
                "name": "general",
                "is_channel": True,
                "is_private": False,
                "is_im": False,
                "is_mpim": False,
                "topic": {"value": "Team updates"},
            },
            "D1": {
                "id": "D1",
                "name": "alice",
                "user": "U1",
                "is_im": True,
            },
        },
        "files": {
            "F1": {"id": "F1", "name": "notes.txt", "title": "Notes", "pretty_type": "Plain Text", "size": 42}
        },
        "messages": {
            "C1": {
                msg_ts: {
                    "ts": msg_ts,
                    "user": "U1",
                    "text": msg_text,
                    "files": ["F1"],
                    "attachments": [
                        {"title": "BadLink", "title_link": "javascript:alert(1)", "text": "att body"},
                        {"title": "GoodLink", "title_link": "https://example.com/ok", "text": "safe"},
                    ],
                }
            },
            "D1": {
                "1700000010.000100": {
                    "ts": "1700000010.000100",
                    "user": "U1",
                    "text": "DM ping",
                }
            },
        },
    }


class SlackRecoveryTests(unittest.TestCase):
    def test_merge_csv_escaping_and_viewer_dom_rendering(self):
        archive = {
            "generated_at": "2026-12-28T00:00:00",
            "sources": [],
            "teams": {},
            "users": {},
            "channels": {},
            "messages": {},
        }
        cli.merge_state(
            archive,
            _sample_state("1700000000.000100", "R&amp;D roadmap: a -&gt; b <img src=x onerror=alert(1) ", "old@example.com"),
            "2026-12-01-000000",
            "/snap1",
        )
        cli.merge_state(
            archive,
            _sample_state("1700000050.000200", "Second </script> <!--<script <svg onload=alert(1)//", "new@example.com"),
            "2026-12-15-000000",
            "/snap2",
        )
        for cid in archive["messages"]:
            archive["messages"][cid] = sorted(archive["messages"][cid].values(), key=lambda m: float(m["ts"]))

        self.assertEqual(len(archive["messages"]["C1"]), 2)
        self.assertEqual(archive["users"]["U1"]["email"], "new@example.com")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            html_path = cli.render_html(archive, out_dir / "viewer.html")
            csv_path = cli.write_people_csv(archive, out_dir / "people.csv")

            html = html_path.read_text(encoding="utf-8")
            self.assertNotIn("/*__ARCHIVE__*/null", html)
            self.assertNotIn("<!--<script", html)
            self.assertIn("\\u003c/script\\u003e", html)

            with csv_path.open(encoding="utf-8") as fh:
                rows = {r["username"]: r for r in csv.DictReader(fh)}
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows["alice"]["email"], "new@example.com")
            self.assertEqual(rows["alice"]["phone"], "'+1-555-0100")
            self.assertEqual(rows["mallory"]["display_name"], '\'=HYPERLINK("https://evil.invalid",A1)')
            self.assertIn("GitHub: https://github.com/alice", rows["alice"]["extra_fields"])

            if shutil.which("node"):
                scripts = re.findall(r"<script([^>]*)>([\s\S]*?)</script>", html)
                self.assertEqual(len(scripts), 2, "HTML comment/script breakout broke script element count")
                data_json_raw = scripts[0][1]
                app_js = scripts[1][1]
                harness = """
const fs = require("fs");
const vm = require("vm");
const dataRaw = fs.readFileSync(process.argv[2], "utf8");
const appJs = fs.readFileSync(process.argv[3], "utf8");

function makeEl(id) {
  const classes = new Set(id === "tConv" ? ["on"] : []);
  return {
    id,
    innerHTML: "",
    textContent: "",
    value: "",
    placeholder: "Search messages…",
    checked: false,
    hidden: false,
    scrollTop: 0,
    scrollHeight: 100,
    onclick: null,
    onchange: null,
    classList: {
      add: c => classes.add(c),
      remove: c => classes.delete(c),
      toggle: (c, force) => {
        if (force === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); }
        else if (force) classes.add(c); else classes.delete(c);
      },
      contains: c => classes.has(c),
    },
    addEventListener: () => {},
    showModal: function() { this.open = true; },
    close: function() { this.open = false; },
    scrollIntoView: () => {},
  };
}
const els = {};
for (const id of ["data", "ws", "wsSub", "tConv", "tPeople", "q", "nav", "hdr", "body", "dlg", "dlgIn"]) {
  els[id] = makeEl(id);
}
els.data.textContent = dataRaw;
const ctx = {
  document: {
    getElementById: id => els[id] || null,
    querySelector: sel => {
      if (sel.startsWith("#")) return els[sel.slice(1)] || null;
      return null;
    },
    addEventListener: () => {},
  },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  setTimeout,
  clearTimeout,
};
vm.runInNewContext(appJs, ctx);
ctx.openConv("C1");
const convBody = els.body.innerHTML;

els.cp = null; els.odm = makeEl("odm"); els.cl = makeEl("cl");
ctx.showUser("U1");
const dlgHTML = els.dlgIn.innerHTML;

els.pAll = makeEl("pAll");
els.tPeople.onclick();
const peoplePlaceholder = els.q.placeholder;
const peopleOnBefore = els.tPeople.classList.contains("on");
ctx.showUser("U1");
els.odm.onclick();
const convOnAfterOdm = els.tConv.classList.contains("on") && !els.tPeople.classList.contains("on");
const convPlaceholderAfterOdm = els.q.placeholder;

els.q.value = "R&D";
ctx.renderNav();
const searchRdBody = els.body.innerHTML;

els.q.value = "a -> b";
ctx.renderNav();
const searchArrowBody = els.body.innerHTML;

els.q.value = "amp";
ctx.renderNav();
const searchAmpBody = els.body.innerHTML;

els.q.value = "";
ctx.renderNav();
const restoredHdr = els.hdr.innerHTML;

console.log(JSON.stringify({
  convBody,
  dlgHTML,
  peoplePlaceholder,
  peopleOnBefore,
  convOnAfterOdm,
  convPlaceholderAfterOdm,
  searchRdBody,
  searchArrowBody,
  searchAmpBody,
  restoredHdr,
}));
"""
                data_f = out_dir / "data.txt"
                js_f = out_dir / "app.js"
                h_f = out_dir / "harness.js"
                data_f.write_text(data_json_raw, encoding="utf-8")
                js_f.write_text(app_js, encoding="utf-8")
                h_f.write_text(harness, encoding="utf-8")
                proc = subprocess.run(
                    ["node", str(h_f), str(data_f), str(js_f)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                res = json.loads(proc.stdout)
                self.assertIn("&lt;img src=x onerror=alert(1)", res["convBody"])
                self.assertIn("&lt;svg onload=alert(1)//", res["convBody"])
                self.assertNotIn("<img", res["convBody"])
                self.assertNotIn("<svg", res["convBody"])
                self.assertNotIn("javascript:alert", res["convBody"])
                self.assertIn('href="https://example.com/ok"', res["convBody"])
                self.assertIn("&lt;a href=&quot;x&quot; onmouseover=&quot;alert(1)&quot;&gt;Staff Engineer&lt;/a&gt;", res["dlgHTML"])
                self.assertNotIn('<a href="x"', res["dlgHTML"])
                self.assertTrue(res["peopleOnBefore"])
                self.assertIn("Search people", res["peoplePlaceholder"])
                self.assertTrue(res["convOnAfterOdm"])
                self.assertEqual(res["convPlaceholderAfterOdm"], "Search messages…")
                self.assertIn("<mark>R&amp;D</mark>", res["searchRdBody"])
                self.assertIn("<mark>a -&gt; b</mark>", res["searchArrowBody"])
                self.assertIn("No matches.", res["searchAmpBody"])
                self.assertIn("alice", res["restoredHdr"])

    def test_blocks_fallback_and_plain(self):
        class FakeUndefined:
            def __repr__(self):
                return "<Undefined>"

        cleaned = cli._plain({"a": FakeUndefined(), "b": ("x", b"raw")})
        self.assertEqual(cleaned, {"a": None, "b": ["x", None]})

        blocks = [
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "text", "text": "Contact: "},
                            {"type": "link", "url": "mailto:a@b.co", "text": "a@b.co"},
                        ],
                    }
                ],
            }
        ]
        msg = cli.norm_message({"ts": "1700000099.000001", "user": "U1", "text": "", "blocks": blocks}, {})
        self.assertIsNotNone(msg)
        self.assertIn("<mailto:a@b.co|a@b.co>", msg["text"])

    def test_small_blob_permissions_symlinked_dirs_and_relative_uris(self):
        with _ensure_decoder_modules(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan_root = root / "Backup [2025]"
            blob_dir = (
                scan_root
                / "2026-12-15-080000.backup"
                / "Users"
                / "alice"
                / "Library"
                / "Application Support"
                / "Slack"
                / "IndexedDB"
                / "https_app.slack.com_0.indexeddb.blob"
                / "2"
            )
            blob_dir.mkdir(parents=True)
            small_blob = _build_snappy_blink_v8_blob("alice@example.com", "recovered", small=True)
            self.assertLess(len(small_blob), 512)
            (blob_dir / "22f8").write_bytes(small_blob)

            work_dir = root / "shared"
            work_dir.mkdir()
            os.chmod(work_dir, 0o755)

            real_target_dir = root / "real-out"
            real_target_dir.mkdir()
            os.chmod(real_target_dir, 0o755)
            sym_dir = root / "sym-out"
            sym_dir.symlink_to(real_target_dir)
            rc_sym_dir = cli.main(["extract", str(scan_root), "-o", str(sym_dir / "via-sym.json")])
            self.assertEqual(rc_sym_dir, 0)
            self.assertEqual(stat.S_IMODE(real_target_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((real_target_dir / "via-sym.json").stat().st_mode), 0o600)

            dangling_dir = root / "dangling-out"
            dangling_dir.symlink_to(root / "does-not-exist")
            with self.assertRaises(PermissionError):
                cli.main(["extract", str(scan_root), "-o", str(dangling_dir / "out.json")])

            prev_cwd = Path.cwd()
            try:
                os.chdir(work_dir)
                rc = cli.main(["extract", str(scan_root), "-o", "archive.json"])
                self.assertEqual(rc, 0)
                self.assertEqual(stat.S_IMODE(work_dir.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((work_dir / "archive.json").stat().st_mode), 0o600)

                victim = work_dir / "victim.txt"
                victim.write_text("keep-me", encoding="utf-8")
                os.chmod(victim, 0o644)
                sym = work_dir / "symlink.html"
                sym.symlink_to(victim)
                with self.assertRaises(PermissionError):
                    cli.main(["view", "archive.json", "-o", str(sym), "--no-open"])
                self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
                self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o644)

                rel_html = Path("slack-snapshot.html")
                rel_html.write_text("old", encoding="utf-8")
                os.chmod(rel_html, 0o644)
                with mock.patch.object(cli.webbrowser, "open") as mock_open:
                    rc_view = cli.main(["view", "archive.json", "-o", str(rel_html)])
                self.assertEqual(rc_view, 0)
                self.assertEqual(stat.S_IMODE(rel_html.stat().st_mode), 0o600)
                mock_open.assert_called_once()
                self.assertTrue(mock_open.call_args[0][0].startswith("file:///"))

                with mock.patch.object(cli.webbrowser, "open") as mock_open_run:
                    rc_run = cli.main(["run", str(scan_root), "--out-dir", "new-out"])
                self.assertEqual(rc_run, 0)
                mock_open_run.assert_called_once()
                new_out = work_dir / "new-out"
                self.assertEqual(stat.S_IMODE(new_out.stat().st_mode), 0o700)
                for fn in ("slack-archive.json", "people.csv", "slack-snapshot.html"):
                    self.assertEqual(stat.S_IMODE((new_out / fn).stat().st_mode), 0o600)
            finally:
                os.chdir(prev_cwd)

    def test_intra_and_inter_snapshot_revert_unreadable_blobs_and_apfs_mounting(self):
        with _ensure_decoder_modules(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob_a = _build_snappy_blink_v8_blob("reverted@example.com", "msg-a", small=True)
            blob_b = _build_snappy_blink_v8_blob("middle@example.com", "msg-b", small=True)
            blob_c = _build_snappy_blink_v8_blob("later@example.com", "msg-c", small=True)

            def make_snap(base_dir: Path, name: str, files: list[tuple[str, bytes]]) -> Path:
                d = (
                    base_dir
                    / name
                    / "Users"
                    / "alice"
                    / "Library"
                    / "Application Support"
                    / "Slack"
                    / "IndexedDB"
                    / "https_app.slack.com_0.indexeddb.blob"
                    / "2"
                )
                d.mkdir(parents=True, exist_ok=True)
                fixed_ns = 1_700_000_000_000_000_000
                for fname, payload in files:
                    p = d / fname
                    p.write_bytes(payload)
                    os.utime(p, ns=(fixed_ns, fixed_ns))
                return d

            snap1 = make_snap(root, "2026-12-01-000000.backup", [("e", blob_a), ("f", blob_b), ("10", blob_a)])
            dual_root = root / "dual"
            make_snap(dual_root, "2026-12-01-000000.backup", [("e", blob_a), ("f", blob_b), ("10", blob_a)])

            archive_intra = cli.build_archive([root, dual_root])
            self.assertEqual([s["snapshot"] for s in archive_intra["sources"]], ["2026-12-01-000000"] * 3)
            self.assertEqual(archive_intra["users"]["U1"]["email"], "reverted@example.com")

            unreadable_blob = snap1 / "11"
            unreadable_blob.write_bytes(blob_c)
            make_snap(root, "2026-12-08-000000.backup", [("12", blob_b)])
            make_snap(root, "2026-12-15-000000.backup", [("13", blob_a)])

            orig_read_bytes = Path.read_bytes

            def _guarded_read_bytes(p: Path) -> bytes:
                if p == unreadable_blob:
                    raise PermissionError("simulated TCC denial")
                return orig_read_bytes(p)

            stderr_buf = io.StringIO()
            with mock.patch.object(Path, "read_bytes", _guarded_read_bytes), contextlib.redirect_stderr(stderr_buf):
                archive = cli.build_archive([root])
            self.assertEqual(archive["users"]["U1"]["email"], "reverted@example.com")
            self.assertTrue(any("unreadable blob" in w for w in archive["warnings"]))
            self.assertIn("unreadable blob", stderr_buf.getvalue())
            self.assertIn("warning(s)", cli.summarize(archive))

            vol_a = root / "Backups of MacA"
            vol_a.mkdir()
            sample_mount = "\n".join([
                f"/dev/disk5s1 on {vol_a.resolve()} (apfs, local)",
                "com.apple.TimeMachine.2026-12-01-000000.backup@/dev/disk5s1 on /Volumes/.timemachine/UUID-A/2026-12-01-000000.backup (apfs, read-only)",
                "com.apple.TimeMachine.2026-12-01-000000.backup@/dev/disk9s2 on /Volumes/.timemachine/UUID-OTHER/2026-12-01-000000.backup (apfs, read-only)",
            ])
            matched = cli._timemachine_snapshot_mounts(vol_a, mount_output=sample_mount)
            self.assertEqual(matched, [Path("/Volumes/.timemachine/UUID-A/2026-12-01-000000.backup")])

            plist_bytes = plistlib.dumps({
                "Snapshots": [
                    {"SnapshotName": "com.apple.TimeMachine.2026-12-01-000000.backup"},
                    {"SnapshotName": "com.apple.TimeMachine.2026-12-05-120000.backup"},
                ]
            })
            unmounted_calls: list[str] = []

            def _fake_run(cmd, *args, **kwargs):
                if cmd == ["mount"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=sample_mount, stderr="")
                if cmd[:3] == ["diskutil", "apfs", "listSnapshots"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=plist_bytes, stderr=b"")
                if cmd[0] == "mount_apfs":
                    mnt_target = Path(cmd[-1])
                    make_snap(mnt_target, "2026-12-05-120000.backup", [("1", blob_c)])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[0] == "umount":
                    unmounted_calls.append(cmd[1])
                    shutil.rmtree(cmd[1], ignore_errors=True)
                    Path(cmd[1]).mkdir(exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

            tm_warnings: list[str] = []
            with mock.patch.object(cli.sys, "platform", "darwin"), mock.patch.object(
                cli.subprocess, "run", side_effect=_fake_run
            ):
                with cli._open_timemachine_snapshots(vol_a, warnings=tm_warnings) as (extra_roots, tmp_parent):
                    self.assertEqual(len(extra_roots), 2)
                    self.assertIsNotNone(tmp_parent)
            self.assertEqual(len(unmounted_calls), 1)
            self.assertEqual(tm_warnings, [])


if __name__ == "__main__":
    unittest.main()
