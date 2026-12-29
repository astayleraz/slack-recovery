#!/usr/bin/env python3
"""Unit tests for slack_recovery."""
from __future__ import annotations

import contextlib
import csv
import os
import stat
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
                }
            }
        },
    }


class SlackRecoveryTests(unittest.TestCase):
    def test_merge_html_and_people_csv(self):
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
            _sample_state("1700000000.000100", "First", "old@example.com"),
            "2026-12-01-000000",
            "/snap1",
        )
        cli.merge_state(
            archive,
            _sample_state("1700000050.000200", "Second </script>", "new@example.com"),
            "2026-12-15-000000",
            "/snap2",
        )
        for cid in archive["messages"]:
            archive["messages"][cid] = sorted(archive["messages"][cid].values(), key=lambda m: float(m["ts"]))

        self.assertEqual(len(archive["messages"]["C1"]), 2)
        self.assertEqual(archive["users"]["U1"]["email"], "new@example.com")
        self.assertEqual(archive["users"]["U1"]["fields"][0]["label"], "GitHub")
        self.assertEqual(archive["messages"]["C1"][0]["files"][0]["name"], "notes.txt")
        self.assertEqual(archive["channels"]["D1"]["kind"], "dm")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            html_path = cli.render_html(archive, out_dir / "viewer.html")
            csv_path = cli.write_people_csv(archive, out_dir / "people.csv")

            html = html_path.read_text(encoding="utf-8")
            self.assertNotIn("/*__ARCHIVE__*/null", html)
            self.assertNotIn('</script>" ,', html)
            self.assertIn("<\\/script>", html)
            self.assertNotIn("Math.max(...M[cid]", html)
            self.assertNotIn('startsWith("<a ")', html)
            self.assertIn("else if (searching)", html)

            with csv_path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["email"], "new@example.com")
            self.assertIn("GitHub: https://github.com/alice", rows[0]["extra_fields"])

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

    def test_small_blob_permissions_symlinks_and_relative_uris(self):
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

    def test_chronological_revert_hex_blob_order_and_tm_mount_matching(self):
        with _ensure_decoder_modules(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob_a = _build_snappy_blink_v8_blob("reverted@example.com", "msg-a", small=True)
            blob_b = _build_snappy_blink_v8_blob("middle@example.com", "msg-b", small=True)
            blob_newer_hex = _build_snappy_blink_v8_blob("hex10@example.com", "msg-10", small=True)

            def make_snap(name: str, files: list[tuple[str, bytes]]):
                d = (
                    root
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
                d.mkdir(parents=True)
                fixed_ns = 1_700_000_000_000_000_000
                for fname, payload in files:
                    p = d / fname
                    p.write_bytes(payload)
                    os.utime(p, ns=(fixed_ns, fixed_ns))

            make_snap("2026-12-01-000000.backup", [("f", blob_b), ("10", blob_newer_hex)])
            make_snap("2026-12-02-000000.backup", [("10", blob_newer_hex)])
            make_snap("2026-12-08-000000.backup", [("11", blob_b)])
            make_snap("2026-12-15-000000.backup", [("12", blob_a)])

            archive = cli.build_archive([root])
            self.assertEqual(
                [s["snapshot"] for s in archive["sources"]],
                [
                    "2026-12-01-000000",
                    "2026-12-01-000000",
                    "2026-12-08-000000",
                    "2026-12-15-000000",
                ],
            )
            self.assertEqual(archive["users"]["U1"]["email"], "reverted@example.com")

            vol_a = root / "Backups of MacA"
            vol_a.mkdir()
            sample_mount = "\n".join([
                f"/dev/disk5s1 on {vol_a.resolve()} (apfs, local)",
                "com.apple.TimeMachine.2026-12-01-000000.backup@/dev/disk5s1 on /Volumes/.timemachine/UUID-A/2026-12-01-000000.backup (apfs, read-only)",
                "com.apple.TimeMachine.2026-12-01-000000.backup@/dev/disk9s2 on /Volumes/.timemachine/UUID-OTHER/2026-12-01-000000.backup (apfs, read-only)",
            ])
            matched = cli._timemachine_snapshot_mounts(vol_a, mount_output=sample_mount)
            self.assertEqual(matched, [Path("/Volumes/.timemachine/UUID-A/2026-12-01-000000.backup")])


if __name__ == "__main__":
    unittest.main()
