import unittest
import zlib

import numpy as np

from rawcam_viewer.rk_link import band_stats, detrend, unpack


class RKViewerTest(unittest.TestCase):
    def test_ports(self):
        from rawcam_viewer.rk_link import SENSORS
        self.assertEqual(list(SENSORS.items()), [
            ("csi0",(1920,1080,10)), ("csi1",(1920,1080,10)), ("csi3",(3840,2160,12))])

    def test_discover(self):
        from rawcam_viewer.rk_link import SENSORS, update_sensors, sony
        self.addCleanup(SENSORS.update, SENSORS.copy())
        update_sensors([dict(camera=c,model=m,ok=True) for c,m in
                        zip(SENSORS, ("IMX462M","IMX585M","IMX462M"))])
        self.assertTrue(sony("csi1"))
        self.assertFalse(sony("csi3"))
        self.assertEqual(SENSORS["csi3"], (1920,1080,10))

    def test_signal(self):
        y = np.arange(2160)
        row = 225 + 0.02*y + .6*np.sin(2*np.pi*y/11.75)
        source = row.copy()
        sigma, period, peak = band_stats(row)
        self.assertAlmostEqual(period, 11.75, delta=.06)
        self.assertTrue(.35 < sigma < .52 and .42 < peak < .70)
        np.testing.assert_array_equal(source, row)
        np.testing.assert_allclose(detrend(np.full(1080, 225)), 0, atol=1e-9)

    def test_packed_profiles(self):
        m = dict(camera="csi0", bits=10, width=1920, height=1080, codec="h264")
        a = np.arange(3000, dtype="<u2")
        class Frame:
            width, height = 960, 540
            def to_ndarray(self, format):
                return np.zeros((540,960),np.uint8)
        class Decoder:
            def decode(self, packet):
                return [Frame()]
        compressed = zlib.compress(a.tobytes())
        m["profiles"] = len(compressed)
        _, r, c = unpack(m, compressed+b"fake", Decoder())
        np.testing.assert_array_equal(16*r, a[:1080])
        np.testing.assert_array_equal(16*c, a[1080:])
        with self.assertRaises(ValueError):
            unpack(m, compressed[:-2], Decoder())

    def test_raw(self):
        meta = dict(camera="csi3", bits=12, width=3840, height=2160, codec="u16le")
        a = np.full((2160,3840), 180, "<u2")
        a[-1,-1] = 4095
        pixels, y, x = unpack(meta, a.tobytes(), None)
        np.testing.assert_array_equal(a, pixels)
        self.assertEqual(y[-1], a[-1].mean())
        self.assertEqual(x[-1], a[:,-1].mean())
        a[0,0] = 4096
        with self.assertRaises(ValueError):
            unpack(meta, a.tobytes(), None)

    def test_tcp_single_subscription(self):
        import socket
        from unittest.mock import patch
        from rawcam_viewer.rk_link import Video
        from rawcam_viewer.protocol import HEADER_STRUCT

        local, peer = socket.socketpair()
        with peer, patch("socket.create_connection", return_value=local):
            video = Video("localhost", "raw csi0")
            video.start()
            peer.settimeout(3)
            self.assertEqual(peer.recv(128), b'{"cmd": "raw csi0"}\n', video.error)
            payload = bytes(1920*1080*2)
            for seq in (17, 19):
                header = HEADER_STRUCT.pack(b"RAWC", 1, 3, 1, 1920, 1080, 3840,
                                            len(payload), 0, seq, 100, 0, 0, 10, 0, 0, 0)
                peer.sendall(header[:3])
                peer.sendall(header[3:] + payload)
            peer.shutdown(socket.SHUT_WR)
            video.join(3)
            self.assertFalse(video.is_alive())
            self.assertEqual(video.latest[0]["sequence"], 19)
            self.assertEqual(peer.recv(128), b"")

    def test_sparse_hevc_profiles(self):
        class Decoder:
            def decode(self, packet):
                self.payload = bytes(packet)
                class Frame:
                    width, height = 960, 540
                    def to_ndarray(self, format):
                        return np.zeros((540,960),np.uint8)
                return [Frame()]
        d = Decoder()
        meta = dict(camera="csi3", width=3840, height=2160, bits=12, codec="h265",
                    video_width=960, video_height=540, profiles=12000)
        data = np.arange(6000,dtype="<u2")
        _, rows, cols = unpack(meta, data.tobytes()+b"video", d)
        self.assertEqual(d.payload,b"video")
        np.testing.assert_array_equal(16*rows,data[:2160])
        np.testing.assert_array_equal(16*cols,data[2160:])
        with self.assertRaises(ValueError):
            unpack(meta, b"bad", d)
        meta["profiles"] = 0
        self.assertEqual(unpack(meta, b"video", d)[1:], (None,None))
