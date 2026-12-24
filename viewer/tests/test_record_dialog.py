import os
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from rawcam_viewer.record_dialog import RecordDialog


class RecorderPollingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.owner = QWidget()
        self.owner.online_ports = ["csi0"]
        self.owner.record_btn = QPushButton(self.owner)
        self.dialog = RecordDialog(self.owner)
        self.addCleanup(self.owner.close)
        self.addCleanup(self.dialog.close)
        self.thread = self.enterContext(
            patch("rawcam_viewer.record_dialog.threading.Thread")
        )
        self.status = dict(
            state="idle",
            id="",
            hot=42,
            composite=40,
            free=100e9,
            tracks=[],
            error="",
            priority=True,
        )
        self.dialog.last = ""
        self.dialog.receive("record status", self.status)
        self.dialog.show()

    def test_poll_keeps_buttons_enabled_and_queues_start(self):
        dialog = self.dialog
        dialog.ports[0].setChecked(True)
        for _ in range(3):
            dialog.poll()
            self.assertTrue(dialog.start.isEnabled())
            self.assertTrue(dialog.probe.isEnabled())
            self.assertTrue(dialog.refresh.isEnabled())
            dialog.receive("record status", self.status)
        dialog.poll()
        dialog.refresh.click()
        dialog.start.click()
        self.assertEqual(dialog.pending, "record lossless 1 0 0")
        self.assertFalse(dialog.start.isEnabled())
        dialog.receive("record status", self.status)
        self.assertEqual(dialog.request, "record lossless 1 0 0")
        self.assertIsNone(dialog.pending)
        dialog.receive("record lossless 1 0 0", "Recording rejected")
        self.assertTrue(dialog.start.isEnabled())
        self.assertEqual(dialog.warning.text(), "Recording rejected")

    def test_poll_does_not_disable_stop_during_recording(self):
        dialog = self.dialog
        active = dict(
            self.status,
            state="recording",
            burst=False,
            seconds=10,
            tracks=[
                dict(
                    camera="csi0",
                    fps_limit=120,
                    written=0,
                    frames=0,
                    capacity=40,
                    gaps=0,
                    missed=0,
                )
            ],
        )
        dialog.receive("record status", active)
        dialog.poll()
        self.assertTrue(dialog.stop.isEnabled())
        self.assertFalse(dialog.start.isEnabled())
        dialog.stop.click()
        self.assertEqual(dialog.pending, "record stop")
        dialog.receive("record status", active)
        self.assertEqual(dialog.request, "record stop")
        dialog.receive("record stop", dict(active, state="saving"))
        self.assertFalse(dialog.stop.isEnabled())

    def test_zarr_selection(self):
        dialog = self.dialog
        self.assertFalse(dialog.get_zarr.isEnabled())
        dialog.populate_sessions(
            [
                dict(
                    id="1700000000-a0xQ9a",
                    tracks=[dict(camera="csi0", written=2, frame_bytes=10)],
                    burst=False,
                    elapsed=1,
                    state="ready",
                )
            ]
        )
        dialog.sessions.selectAll()
        self.assertTrue(dialog.get_zarr.isEnabled())
        with patch.object(dialog, "download") as download:
            dialog.get_zarr.click()
            download.assert_called_once_with(czi=False, zarr=True)
        dialog.downloading = True
        dialog.selected_changed()
        self.assertFalse(dialog.get_zarr.isEnabled())
