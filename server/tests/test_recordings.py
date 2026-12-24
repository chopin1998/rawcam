"""Exercise the board archive protocol with isolated synthetic recordings."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy-rk3576"))
import recordings


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.object(recordings, "ROOT", root))
        self.session = "1800000000-test01"
        self.folder = root / self.session
        self.folder.mkdir()
        self.meta = self.folder / "meta.json"
        self.meta.write_text(
            json.dumps(
                {"state": "ready", "id": self.session, "tracks": [{"camera": "csi0"}]}
            )
        )
        (self.folder / "csi0.raw").write_bytes(b"x" * 10000)
        (self.folder / "csi0.csv").write_text("test")
        self.client = recordings.Archive()
        self.addCleanup(self.client.close)

    def test_lock_and_delete(self):
        h, data = self.client.request(f"record zget {self.session} csi0.raw 32")
        self.assertEqual(h["encoding"], "zstd")
        self.assertEqual(h["plain"], 9968)
        self.assertLess(len(data), 9968)
        with self.assertRaises(ValueError):
            recordings.delete_session(self.session)
        self.client.close()
        self.client.request("record delete " + self.session)
        self.assertFalse(self.folder.exists())

    def test_guards(self):
        for cmd in ("record delete ../bad", f"record get {self.session} ../csi0.raw 0"):
            with self.assertRaises(ValueError):
                self.client.request(cmd)
        extra = self.folder / "note.txt"
        extra.write_text("keep")
        with self.assertRaises(ValueError):
            recordings.delete_session(self.session)
        self.assertTrue(extra.exists())
        extra.unlink()
        raw = self.folder / "csi0.raw"
        raw.unlink()
        raw.symlink_to(self.meta)
        with self.assertRaises(ValueError):
            recordings.delete_session(self.session)
        self.assertTrue(self.meta.exists())

    def test_not_published(self):
        self.meta.unlink()
        with self.assertRaises(ValueError):
            recordings.delete_session(self.session)
        self.assertTrue(self.folder.exists())

    def test_rhc_archive(self):
        info = json.loads(self.meta.read_bytes())
        info["storage"] = "rhc1"
        self.meta.write_text(json.dumps(info))
        (self.folder / "csi0.raw").rename(self.folder / "csi0.rhc")
        _, data = self.client.request(f"record get {self.session} csi0.rhc 9998")
        self.assertEqual(data, b"xx")
        self.client.close()
        self.client.request("record delete " + self.session)
        self.assertFalse(self.folder.exists())


class PortMigrationTests(unittest.TestCase):
    def test_names_migrate_once(self):
        import port_names

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "port-names.tsv"
            with patch.object(port_names, "PATH", path):
                path.write_text("j6\t蓝\nj7\t绿\nj8\t旧\ncsi3\t新\n")
                port_names.migrate()
                port_names.migrate()
                self.assertEqual(port_names.names(), {
                    "csi0": "蓝", "csi1": "绿", "csi3": "新",
                })
