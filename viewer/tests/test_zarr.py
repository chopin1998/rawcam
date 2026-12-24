import json
from pathlib import Path
import tempfile
import threading
import unittest
import zlib
import numpy as np
import zarr
from rawcam_viewer.record_io import Recorder

SID = "1700000000-a0xQ9a"


class Fake(Recorder):
    def __init__(self, rhc=False, dual=True):
        super().__init__("localhost")
        self.offsets = []
        self.files = {}
        tracks = []
        for cam, w, b, n in [("csi0", 4, 10, 3), ("csi1", 8, 12, 2)][: 2 if dual else 1]:
            length = w * 2 * b // 8
            video = bytearray()
            index = "frame,sequence,timestamp_ns,offset,payload_bits,crc32,transition,readback_valid,readback_exposure_us,readback_gain_db,source_gap_before,terminal,hcg\n"
            for i in range(n):
                payload = bytes([255 if i % 2 else 0]) * length
                index += f"{i},{i+5},{2**54+i},{len(video)},{length*8},{zlib.crc32(payload)},{i%2},1,1000,1.5,{i},0,\n"
                video.extend(payload)
                if rhc:
                    video.extend(bytes(-length % 4096))
            index += "3,0,0,0,0,0,0,0,,,1,1,\n"
            self.files[cam + ".csv"] = index.encode()
            self.files[cam + (".rhc" if rhc else ".raw")] = bytes(video)
            tracks.append(
                dict(
                    camera=cam,
                    width=w,
                    height=2,
                    bits=b,
                    written=n,
                    frame_bytes=length,
                    stored_bytes=len(video),
                    nickname="蓝",
                    model="IMX",
                )
            )
        self.files["meta.json"] = json.dumps(
            dict(
                id=SID,
                packing="RKCIF-LSB",
                storage="rhc1" if rhc else "raw",
                tracks=tracks,
            )
        ).encode()

    def command(self, cmd):
        _, op, sid, name, off = cmd.split()
        assert sid == SID
        self.offsets.append((name, int(off)))
        data = self.files[name][int(off) : int(off) + 3071]
        return dict(
            size=len(self.files[name]),
            encoding="raw",
            plain=len(data),
            crc32=zlib.crc32(data),
        ), data


class ZarrTests(unittest.TestCase):
    def test_dual(self):
        for rhc in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                link = Fake(rhc)
                path = link.save_zarr(SID, tmp, lambda _: None, threading.Event())
                self.assertEqual(list(Path(tmp).iterdir()), [path])
                root = zarr.open_group(path, mode="r")
                for port, b, n in [("CSI0", 10, 3), ("CSI1", 12, 2)]:
                    group = root[port + ".ome.zarr"]
                    self.assertEqual(group["0"].shape[0], n)
                    self.assertEqual(group["0"].chunks[0], 1)
                    self.assertTrue((group["0"][1] == 2**b - 1).all())
                    self.assertEqual(group["frames/timestamp_ns"][1], 2**54 + 1)
                    self.assertEqual(group["frames/transition"][1], 1)
                    self.assertTrue(np.isnan(group["frames/hcg"][0]))
                    self.assertEqual(len(group["frames"].attrs["terminal_events"]), 1)
                with self.assertRaises(FileExistsError):
                    link.save_zarr(SID, tmp, print, threading.Event())

    def test_resume(self):
        from unittest.mock import patch

        self.enterContext(
            patch("rawcam_viewer.ome_zarr_export.conversion_workers", return_value=1)
        )
        with tempfile.TemporaryDirectory() as tmp:
            link = Fake(True, False)
            link.files["csi0.rhc"] = bytes(4096) + b"x" + link.files["csi0.rhc"][4097:]
            with self.assertRaisesRegex(ValueError, "校验"):
                link.save_zarr(SID, tmp, print, threading.Event())
            link = Fake(True, False)
            path = link.save_zarr(SID, tmp, print, threading.Event())
            self.assertIn(("csi0.rhc", 4096), link.offsets)
            self.assertTrue((zarr.open_group(path, mode="r")["0"][1] == 1023).all())

    def test_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = threading.Event()
            link = Fake()
            with self.assertRaises(InterruptedError):
                link.save_zarr(
                    SID, tmp, lambda msg: event.set() if "3/3" in msg else None, event
                )
            self.assertFalse((Path(tmp) / (SID + ".ome.zarr")).exists())
            event.clear()
            link.offsets.clear()
            path = link.save_zarr(SID, tmp, lambda _: None, event)
            self.assertNotIn(("csi0.raw", 0), link.offsets)
            group = zarr.open_group(path, mode="r")["CSI1.ome.zarr"]
            self.assertEqual(group["frames/exposure_us"][0], 1000)
            self.assertTrue(np.isnan(group["frames/gain_db"][1]))

    def test_custom_destination_resumes_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            name = parent / "暗场 01"
            target = parent / "暗场 01.ome.zarr"
            cancel = threading.Event()
            link = Fake()
            with self.assertRaises(InterruptedError):
                link.save_zarr(
                    SID,
                    parent,
                    lambda msg: cancel.set() if "3/3" in msg else None,
                    cancel,
                    target=name,
                )
            self.assertFalse(target.exists())
            cancel.clear()
            link.offsets.clear()
            saved = link.save_zarr(SID, parent, lambda _: None, cancel, target=target)
            self.assertEqual(saved, target)
            self.assertNotIn(("csi0.raw", 0), link.offsets)
            self.assertEqual(list(parent.iterdir()), [target])
            with self.assertRaises(FileExistsError):
                link.save_zarr(SID, parent, lambda _: None, cancel, target=name)

    def test_packaged_export_resumes_and_reads_both_cameras(self):
        from zarr.storage import ZipStore

        from rawcam_viewer.ome_zarr_export import napari_get_reader

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            cancel = threading.Event()
            target = parent / "暗场.ome.zarr.zip"
            link = Fake()
            with self.assertRaises(InterruptedError):
                link.save_zarr(
                    SID,
                    parent,
                    lambda msg: cancel.set() if "打包" in msg else None,
                    cancel,
                    target=target,
                    packaged=True,
                )
            self.assertFalse(target.exists())
            cancel.clear()
            link.offsets.clear()
            path = link.save_zarr(
                SID, parent, lambda _: None, cancel, target=target, packaged=True
            )
            self.assertEqual(list(parent.iterdir()), [target])
            self.assertNotIn(("csi0.raw", 0), link.offsets)
            self.assertIsNotNone(napari_get_reader(str(path)))
            with ZipStore(path, mode="r") as store:
                root = zarr.open_group(store, mode="r")
                self.assertTrue((root["CSI0.ome.zarr/0"][1] == 1023).all())
                self.assertTrue((root["CSI1.ome.zarr/0"][1] == 4095).all())
                self.assertEqual(root["CSI1.ome.zarr/frames/timestamp_ns"][1], 2**54 + 1)
