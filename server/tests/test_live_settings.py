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
