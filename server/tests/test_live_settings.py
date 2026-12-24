"""The IMX585 lock covers grouped writes and keeps single shots exclusive."""
import fcntl
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy-rk3576"))
import imx585


class LiveSettings(unittest.TestCase):
    def test_recording_brackets_and_single_shot(self):
        calls = []

        def control(cmd):
            calls.append(cmd)
            return {"ok": True}, b""

        with tempfile.TemporaryDirectory() as tmp:
            lock = str(Path(tmp) / "csi3.lock")
            with open(lock, "a") as guard:
                fcntl.flock(guard, fcntl.LOCK_SH)
                with self.assertRaises(BlockingIOError):
                    with imx585.editing(lock, "shot", "csi3", control):
                        self.fail("exclusive shot accepted")
                with self.assertRaises(ValueError):
                    with imx585.editing(lock, "timing", "csi3", control):
                        raise ValueError("partial write")
                self.assertEqual(calls, ["record begin585 2", "record end585 2"])
                with imx585.editing(lock, "set585", "csi3", control):
                    self.assertEqual(calls[-1], "record begin585 2")
                self.assertEqual(calls[-1], "record end585 2")
            calls.clear()
            with imx585.editing(lock, "timing", "csi3", control):
                pass
            self.assertFalse(calls)


class VeyeStill(unittest.TestCase):
    def test_shot_uses_selected_port_and_waits_for_raw(self):
        from unittest.mock import patch, call
        import viewer

        status = {"cameras": [{"model": "IMX462M", "camera": "csi1"}]}
        frame = ({"ok": True, "shot_us": 7600000, "bits": 10}, b"pixels")
        replies = [(status, b""), ({"ok": True}, b""),
                   ({"ok": True, "pending": True}, b""), frame]
        with patch.object(viewer, "local_request", side_effect=replies) as request:
            self.assertEqual(viewer.request("shot 7600000 10.0 csi1"), frame)
            self.assertEqual(request.call_args_list, [
                call("status all"), call("still csi1 7600000,100"),
                call("collect csi1"), call("collect csi1")])


class StillDisplay(unittest.TestCase):
    def test_clear_585_progress_after_failed_readout(self):
        from contextlib import nullcontext
        from unittest.mock import Mock, patch, call

        local = Mock()
        row = {"camera": "csi3", "subdev": "mock"}
        state = {"vblank": {"value": 0}, "line_us": 500}
        with patch.object(imx585, "resolve_camera", return_value=row), \
             patch.object(imx585, "editing", return_value=nullcontext()), \
             patch.object(imx585, "read", return_value=state), \
             patch.object(imx585, "put"), patch.object(imx585, "timing"), \
             patch.object(imx585, "restore"), patch.object(imx585.time, "sleep"):
            with self.assertRaises(TimeoutError):
                imx585.execute("shot 1000000 10 csi3", Mock(side_effect=TimeoutError), local)
        self.assertEqual(local.call_args_list, [
            call("shot-display csi3 1000000"), call("shot-display csi3 0")])
