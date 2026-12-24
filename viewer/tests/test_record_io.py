import json
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import numpy as np
import tifffile
import zstandard
from pylibCZIrw import czi

from rawcam_viewer.czi_metadata import napari_get_reader, read_metadata
from rawcam_viewer.record_io import Recorder, convert, decompress, unpack


class RecordingTests(unittest.TestCase):
    def test_packed(self):
        for bits in (10, 12):
            values = np.arange(1 << bits, dtype=np.uint16)
            bits_le = np.unpackbits(
                values.view(np.uint8).reshape(-1, 2), axis=1, bitorder="little"
            )[:, :bits]
            raw = np.packbits(bits_le, bitorder="little").tobytes()
            np.testing.assert_array_equal(unpack(raw, bits).ravel(), values)

    def test_download_resume_and_export(self):
        session = "1700000000-a0xQ9a"
        track = {
            "camera": "j6",
            "model": "IMX462M",
            "width": 1920,
            "height": 1080,
            "bits": 10,
            "frame_bytes": 2592000,
            "written": 2,
            "exposure_us": 1000,
            "gain_db": 5.0,
        }
        metadata = {"id": session, "packing": "RKCIF-LSB", "tracks": [track]}
        files = {
            "meta.json": json.dumps(metadata).encode(),
            "j6.csv": b"frame,sequence,timestamp_ns,timestamp_flags\n0,8,1000,0\n1,9,20001000,0\n",
            "j6.raw": bytes(2592000) + b"\xff" * 2592000,
        }
        offsets = []

        class Fake(Recorder):
            def command(self, cmd):
                _, op, sid, name, off = cmd.split()
                assert sid == session
                if name.endswith(".raw"):
                    offsets.append(int(off))
                data = files[name][int(off) : int(off) + 1048576]
                header = {"size": len(files[name])}
                if op == "zget" and data:
                    header.update(
                        encoding="raw", plain=len(data), crc32=zlib.crc32(data)
                    )
                return header, data

        link = Fake("localhost")
        cancel = threading.Event()
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(InterruptedError):
                link.download(session, d, True, 0, lambda _: cancel.set(), cancel)
            cancel.clear()
            folder = link.download(session, d, True, 0, lambda _: None, cancel)
            self.assertEqual(offsets[:2], [0, 1048576])
            self.assertEqual((folder / "j6.raw").read_bytes(), files["j6.raw"])
            with tifffile.TiffFile(folder / "j6.ome.tif") as t:
                self.assertEqual(t.series[0].axes, "TYX")
                self.assertIn('SignificantBits="10"', t.ome_metadata)
                self.assertIn('DeltaT="0.02"', t.ome_metadata)
                self.assertFalse(t.pages[0].asarray().any())
                self.assertTrue((t.pages[1].asarray() == 1023).all())

            convert(folder, False, True, lambda _: None, cancel)
            with czi.open_czi(str(folder / "j6.czi")) as reader:
                self.assertEqual(reader.total_bounding_box["T"], (0, 2))
                self.assertFalse(reader.read(plane={"T": 0, "C": 0}).any())
                self.assertTrue((reader.read(plane={"T": 1, "C": 0}) == 1023).all())

        with tempfile.TemporaryDirectory() as d:
            offsets.clear()
            with self.assertRaises(InterruptedError):
                link.download_as(session, d, lambda _: cancel.set(), cancel, czi=True)
            cancel.clear()
            folder = link.download_as(session, d, lambda _: None, cancel, czi=True)
            self.assertEqual(offsets[:2], [0, 1048576])
            self.assertEqual(
                {p.name for p in folder.iterdir()}, {"j6.czi", "j6.csv", "meta.json"}
            )
            link.download_as(session, d, lambda _: None, cancel, czi=False)
            self.assertEqual((folder / "j6.raw").read_bytes(), files["j6.raw"])

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "试拍"
            files_saved = [link.save_czi(session, path, lambda _: None, cancel)]
            self.assertEqual(files_saved, [path.with_suffix(".czi")])
            self.assertEqual(list(Path(d).iterdir()), files_saved)
            self.assertEqual(read_metadata(files_saved[0])["camera_port"], "J6")
            with self.assertRaises(FileExistsError):
                link.save_czi(session, path, lambda _: None, cancel)

    def test_one_czi_contains_independent_camera_scenes(self):
        session = "1700000000-b0xQ9a"
        common = dict(exposure_us=8000, gain_db=2)
        tracks = [
            dict(
                common,
                camera="j6",
                model="IMX462M",
                width=1920,
                height=1080,
                bits=10,
                frame_bytes=2592000,
                written=2,
            ),
            dict(
                common,
                camera="j8",
                model="IMX585M",
                width=3840,
                height=2160,
                bits=12,
                frame_bytes=12441600,
                written=1,
            ),
        ]
        files = {
            "meta.json": json.dumps(
                dict(id=session, packing="RKCIF-LSB", tracks=tracks)
            ).encode(),
            "j6.raw": b"\xff" * 5184000,
            "j8.raw": b"\x00" * 12441600,
            "j6.csv": b"frame,sequence,timestamp_ns\n0,8,1000\n1,9,2000\n",
            "j8.csv": b"frame,sequence,timestamp_ns\n0,20,1200\n",
        }

        class Fake(Recorder):
            def command(self, cmd):
                _, op, _, name, offset = cmd.split()
                off = int(offset)
                data = files[name][off : off + 1048576]
                header = {"size": len(files[name])}
                if op == "zget":
                    header.update(
                        encoding="raw", plain=len(data), crc32=zlib.crc32(data)
                    )
                return header, data

        with tempfile.TemporaryDirectory() as tmp:
            target = Fake("localhost").save_czi(
                session, Path(tmp) / "双路.czi", lambda _: None, threading.Event()
            )
            self.assertEqual(list(Path(tmp).iterdir()), [target])
            self.assertIsNotNone(napari_get_reader(str(target)))
            cameras = read_metadata(target)["cameras"]
            self.assertEqual(cameras["J6"]["timestamp_ns"], [1000, 2000])
            self.assertEqual(cameras["J8"]["timestamp_ns"], [1200])
            with czi.open_czi(str(target)) as reader:
                display = ET.fromstring(reader.raw_metadata).find(
                    ".//DisplaySetting/Channels/Channel"
                )
                self.assertEqual(display.findtext("Color"), "#FFFFFFFF")
                scenes = ET.fromstring(reader.raw_metadata).findall(
                    ".//Dimensions/S/Scenes/Scene"
                )
                self.assertEqual(
                    [x.get("Name") for x in scenes], ["J6 · IMX462M", "J8 · IMX585M"]
                )
                j6 = reader.read(plane={"T": 1, "C": 0}, scene=cameras["J6"]["scene"])
                j8 = reader.read(plane={"T": 0, "C": 0}, scene=cameras["J8"]["scene"])
                self.assertEqual(j6.shape, (1080, 1920, 1))
                self.assertEqual(j8.shape, (2160, 3840, 1))
                self.assertTrue((j6 == 1023).all())
                self.assertFalse(j8.any())

    def test_compressed_chunk(self):
        data = b"123" * 2000
        packed = zstandard.ZstdCompressor().compress(data)
        header = {"encoding": "zstd", "plain": len(data), "crc32": zlib.crc32(data)}
        self.assertEqual(decompress(header, packed), data)
        with self.assertRaises(ValueError):
            decompress({**header, "crc32": 0}, packed)
        self.assertEqual(decompress({**header, "encoding": "raw"}, data), data)

    def test_czi_contains_recording_and_frame_index_without_sidecars(self):
        track = dict(
            camera="j7",
            model="IMX462M",
            nickname="信号 · 右",
            width=1920,
            height=1080,
            bits=10,
            frame_bytes=2592000,
            written=2,
            exposure_us=8000,
            gain_db=4.5,
            gaps=2,
            missed=1,
        )
        recording = dict(
            id="1700000000-a0xQ9a", packing="RKCIF-LSB", hot=58.5, tracks=[track]
        )
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "meta.json").write_text(json.dumps(recording))
            (folder / "j7.csv").write_text(
                "frame,sequence,timestamp_ns,timestamp_flags,source_gap_before,"
                "overflow_before,first_missing_sequence,terminal\n"
                "0,25,1700000000000000001,8192,0,0,0,0\n"
                "1,28,1700000000010000002,8192,2,0,26,0\n"
                "2,29,0,0,0,1,29,1\n"
            )
            (folder / "j7.raw").write_bytes(bytes(2 * track["frame_bytes"]))
            convert(folder, False, True, lambda _: None, threading.Event())
            path = folder / "j7.czi"
            for sidecar in folder.iterdir():
                if sidecar != path:
                    sidecar.unlink()
            metadata = read_metadata(path)
            self.assertEqual(metadata["recording"], recording)
            self.assertEqual(metadata["capture_system"], "Rawcam R1")
            self.assertEqual(
                metadata["timestamp_ns"], [1700000000000000001, 1700000000010000002]
            )
            self.assertEqual([f["sequence"] for f in metadata["frames"]], [25, 28])
            gap, tail = metadata["events"]
            self.assertEqual(
                (gap["frame"], gap["first_missing_sequence"], gap["source_gap_before"]),
                (1, 26, 2),
            )
            self.assertEqual((tail["terminal"], tail["overflow_before"]), (1, 1))
            self.assertIsNotNone(napari_get_reader(str(path)))

    def test_dynamic_settings_czi(self):
        track = dict(
            camera="j6",
            model="IMX462M",
            width=1920,
            height=1080,
            bits=10,
            frame_bytes=2592000,
            written=3,
            exposure_us=8000,
            gain_db=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            meta = dict(packing="RKCIF-LSB", settings_version=2, tracks=[track])
            (folder / "meta.json").write_text(json.dumps(meta))
            (folder / "j6.csv").write_text(
                "frame,sequence,timestamp_ns,settings_revision,change_ns,readback_ns,"
                "transition,readback_valid,readback_exposure_us,readback_gain_db,"
                "restart_before,warmup_skipped_before,source_gap_before,terminal\n"
                "0,21,100,0,0,95,0,1,8000,1,0,0,0,0\n"
                "1,5,500,1,120,470,1,1,69997,12.5,1,5,0,0\n"
                "2,9,800,1,120,790,0,1,69997,12.5,0,0,3,0\n"
            )
            (folder / "j6.raw").write_bytes(bytes(3 * track["frame_bytes"]))
            convert(folder, False, True, lambda _: None, threading.Event())
            meta = read_metadata(folder / "j6.czi")
            a, b, c = meta["frames"]
            self.assertEqual(a["exposure_us"], 8000)
            self.assertIsNone(b["exposure_us"])
            self.assertIsNone(b["gain_db"])
            self.assertEqual(b["readback_gain_db"], 12.5)
            self.assertEqual((b["restart_before"], b["warmup_skipped_before"]), (1, 5))
            self.assertEqual((c["exposure_us"], c["gain_db"]), (69997, 12.5))
            self.assertEqual(meta["events"], [b, c])

    def test_invalid_session(self):
        with self.assertRaises(ValueError):
            Recorder("localhost").download("../x", Path("."), False, 0, None, None)
