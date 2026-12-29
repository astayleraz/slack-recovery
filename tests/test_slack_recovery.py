#!/usr/bin/env python3
"""Unit tests for slack_recovery."""
from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from slack_recovery import cli  # noqa: E402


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
                    "title": "Staff Engineer",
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

            with csv_path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            # Both bot and empty-identity stub user are excluded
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

    def test_find_slack_dirs_and_sha256_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob_dir_1 = (
                root
                / "snap1"
                / "Users"
                / "alice"
                / "Library"
                / "Application Support"
                / "Slack"
                / "IndexedDB"
                / "https_app.slack.com_0.indexeddb.blob"
                / "2"
            )
            blob_dir_2 = (
                root
                / "snap2"
                / "Users"
                / "alice"
                / "Library"
                / "Containers"
                / "com.tinyspeck.slackmacgap"
                / "Data"
                / "Library"
                / "Application Support"
                / "Slack"
                / "IndexedDB"
                / "https_app.slack.com_0.indexeddb.blob"
                / "2"
            )
            blob_dir_1.mkdir(parents=True)
            blob_dir_2.mkdir(parents=True)
            identical_payload = b"x" * 2048
            (blob_dir_1 / "blob1").write_bytes(identical_payload)
            (blob_dir_2 / "blob2").write_bytes(identical_payload)

            found = cli.find_slack_dirs(root)
            self.assertEqual(len(found), 2)

            with mock.patch.object(cli, "decode_blob", return_value=_sample_state()):
                archive = cli.build_archive([root])
            # Identical SHA-256 blobs across two paths are deduplicated to 1 source
            self.assertEqual(len(archive["sources"]), 1)

    def test_cli_view_command(self):
        archive = {
            "generated_at": "2026-12-28T00:00:00",
            "sources": [{"snapshot": "2026-12-15-000000", "path": "/snap", "new_messages": 1}],
            "teams": {},
            "users": {},
            "channels": {},
            "messages": {},
        }
        cli.merge_state(archive, _sample_state(), "2026-12-15-000000", "/snap")
        archive["messages"]["C1"] = list(archive["messages"]["C1"].values())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive_json = tmp_path / "slack-archive.json"
            viewer_html = tmp_path / "out.html"
            archive_json.write_text(json.dumps(archive), encoding="utf-8")
            rc = cli.main(["view", str(archive_json), "-o", str(viewer_html), "--no-open"])
            self.assertEqual(rc, 0)
            self.assertTrue(viewer_html.is_file())


if __name__ == "__main__":
    unittest.main()
