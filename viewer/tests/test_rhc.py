import ctypes
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
import numpy as np
from rawcam_viewer.rhc import decode, restore
from rawcam_viewer.record_io import integrity


class CodecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        so = Path(temp.name) / "codec.so"
        src = Path(__file__).resolve().parents[2] / "server/src/rk3576/lossless.c"
        subprocess.run(
            ["cc", "-O3", "-shared", "-fPIC", str(src), "-o", str(so), "-lz"],
            check=True,
        )
        cls.lib = ctypes.CDLL(str(so))

    def test_round_trip(self):
        for bits, pixels in [(10, 1920 * 1080), (12, 3840 * 2160)]:
            rng = np.random.default_rng(77)
            for raw in [
                bytes(pixels * bits // 8),
                rng.bytes(pixels * bits // 8),
                rng.bytes(pixels * bits // 16) + bytes(pixels * bits // 16),
            ]:
                dst = ctypes.create_string_buffer(len(raw) + 4096)
                n = self.lib.rhc_encode(raw, dst, bits)
                data = dst.raw[: (n + 7) // 8]
                self.assertEqual(raw, decode(data, bits, n, pixels))
                self.assertLessEqual(n, len(raw) * 8)

    def test_crc(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "j6.csv").write_text("frame,offset,payload_bits,crc32\n0,0,32,0\n")
            (root / "j6.rhc").write_bytes(b"test")
            with self.assertRaisesRegex(ValueError, "校验"):
                restore(
                    root,
                    dict(camera="j6", width=1920, height=1080, bits=10),
                    print,
                    threading.Event(),
                )
            self.assertFalse((root / "j6.raw").exists())

    def test_sampling(self):
        t = {"camera": "j6", "sampled": 30}
        self.assertFalse(integrity(t))
        self.assertIn("Missing=5", integrity(dict(t, gaps=2, missed=3)))

    def test_real_codec_to_zarr(self):
        import json
        import zlib
        import zarr
        from rawcam_viewer.record_io import Recorder, unpack

        sid = "1700000000-a0xQ9a"
        for bits, w, h in [(10, 1920, 1080), (12, 3840, 2160)]:
            raw = bytes(w * h * bits // 16) + b"\xff" * (w * h * bits // 16)
            dst = ctypes.create_string_buffer(len(raw) + 4096)
            n = self.lib.rhc_encode(raw, dst, bits)
            self.assertLess(n, len(raw) * 8)
            payload = dst.raw[: (n + 7) // 8]
            data = payload + bytes(-len(payload) % 4096)
            track = dict(
                camera="j6",
                width=w,
                height=h,
                bits=bits,
                model="IMX",
                frame_bytes=len(raw),
                written=1,
                stored_bytes=len(data),
            )
            files = {
                "meta.json": json.dumps(
                    dict(id=sid, packing="RKCIF-LSB", tracks=[track], storage="rhc1")
                ).encode(),
                "j6.csv": f"frame,sequence,timestamp_ns,offset,payload_bits,crc32\n0,9,10,0,{n},{zlib.crc32(payload)}\n".encode(),
                "j6.rhc": data,
            }

            class Link(Recorder):
                def command(self, cmd):
                    _, _, _, name, off = cmd.split()
                    block = files[name][int(off) : int(off) + 2**20]
                    return dict(
                        size=len(files[name]),
                        encoding="raw",
                        plain=len(block),
                        crc32=zlib.crc32(block),
                    ), block

            with tempfile.TemporaryDirectory() as d:
                path = Link("localhost").save_zarr(
                    sid, d, lambda _: None, threading.Event()
                )
                np.testing.assert_array_equal(
                    zarr.open_group(path, mode="r")["0"][0],
                    unpack(raw, bits).reshape(h, w),
                )
