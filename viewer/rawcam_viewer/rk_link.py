"""RK3576 TCP control, continuous RAWC video and independent snapshots."""
from __future__ import annotations

import json
import re
import socket
import threading
import time
from queue import SimpleQueue

from .transport import _recv_exact
from .protocol import FrameHeader, PixelFormat
import zlib

import av
import numpy as np
from PySide6.QtCore import QObject, QTimer, Signal

BOARD = "myd-lr3576-debian.local"
SENSORS = {"j6": (1920, 1080, 10), "j7": (1920, 1080, 10), "j8": (3840, 2160, 12)}


FORMATS = {"IMX462M": (1920,1080,10), "IMX585M": (3840,2160,12)}


def update_sensors(rows):
    models = {row["camera"]: row.get("model") for row in rows}
    if set(models) != set(SENSORS) or any(
            r.get("ok") and r.get("state") != "stopped" and r.get("model") not in FORMATS
            for r in rows):
        raise ValueError("板端相机列表或型号不受支持")
    for cam, model in models.items():
        if model in FORMATS:
            SENSORS[cam] = FORMATS[model]


def sony(cam):
    return SENSORS[cam] == FORMATS["IMX585M"]


def detrend(values, window=65):
    """Subtract a reflected moving mean for the diagnostic graph only."""
    values = np.asarray(values, dtype=np.float64)
    baseline = np.convolve(np.pad(values, window//2, mode="reflect"),
                           np.full(window, 1/window), mode="valid")
    return values - baseline


def band_stats(values):
    """Hann-windowed spectrum of residuals. Never filter the displayed or saved RAW."""
    v = detrend(values)[32:-32]
    taper = np.hanning(len(v))
    spectrum = abs(np.fft.rfft(v*taper)) * (2/taper.sum())
    spectrum[-1] *= .5
    start = int(np.ceil(len(v)/64))
    index = start + np.argmax(spectrum[start:])
    return float(v.std()), len(v)/index, float(spectrum[index])


def unpack(meta, data, decoder):
    w, h, bits = SENSORS[meta["camera"]]
    if (meta["width"], meta["height"], meta["bits"]) != (w, h, bits):
        raise ValueError("相机格式不匹配")
    if meta["codec"] == "y8":
        pixels = np.frombuffer(data, np.uint8).reshape(h, w)
        return pixels, pixels.mean(1)*4, pixels.mean(0)*4
    if meta["codec"] == "u16le":
        pixels = np.frombuffer(data, "<u2").reshape(h, w)
        if pixels.max() >= (1 << bits):
            raise ValueError("RAW 超出传感器位深")
        return pixels, pixels.mean(1), pixels.mean(0)
    if meta["codec"] == "h265":
        size = meta["video_width"], meta["video_height"]
        if size not in ((960,540),(1920,1080),(3840,2160)) or size[0]>w:
            raise ValueError("Unexpected HEVC size")
        n = meta.get("profiles", 0)
        if n and (n != (w+h)*2 or n >= len(data)):
            raise ValueError("行列数据长度错误")
        means = np.frombuffer(data[:n], "<u2").astype(float)/16 if n else None
        frames = decoder.decode(av.Packet(data[n:]))
        if len(frames)!=1 or (frames[0].width,frames[0].height)!=size:
            raise ValueError("H.265 frame incomplete")
        gray = frames[0].to_ndarray(format="gray")
        return (gray, None, None) if means is None else (gray, means[:h], means[h:])
    if meta["codec"] != "h264":
        raise ValueError("编码格式未知")
    n = meta["profiles"]
    if not 0 < n < len(data):
        raise ValueError("均值数据长度错误")
    if meta.get("plain_profiles"):
        raw = data[:n]
        if n != (w+h)*2:
            raise ValueError("行列数据不完整")
    else:
        stream = zlib.decompressobj()
        raw = stream.decompress(data[:n], (w+h)*2+1)
        if len(raw) != (w+h)*2 or not stream.eof:
            raise ValueError("行列数据不完整")
    means = np.frombuffer(raw, "<u2").astype(float)/16
    frames = decoder.decode(av.Packet(data[n:]))
    if len(frames) != 1 or (frames[0].width, frames[0].height) != (960, 540):
        raise ValueError("H.264 预览帧不完整")
    return frames[0].to_ndarray(format="gray"), means[:h], means[h:]


def command_bytes(command):
    return json.dumps({"cmd": command}).encode("ascii") + b"\n"


class Video(threading.Thread):
    """Decode every reference frame but keep only the latest image for Qt."""

    def __init__(self, host, command):
        super().__init__(daemon=True)
        self.host, self.command = host, command
        self.sock = self.latest = self.error = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.overlay = False

    def stop(self):
        self.stopped.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def run(self):
        mode, camera, *args = self.command.split()
        w, h, bits = SENSORS[camera]
        codec, fmt = {"hevc": ("h265", PixelFormat.H265),
                      "view": ("h264", PixelFormat.H264),
                      "raw8": ("y8", PixelFormat.Y8_PREVIEW),
                      "raw": ("u16le", PixelFormat.Y12 if bits == 12 else PixelFormat.Y10)}[mode]
        try:
            decoder = None
            if mode not in ("raw", "raw8"):
                decoder = av.CodecContext.create("hevc" if mode == "hevc" else "h264", "r")
                decoder.thread_type = "SLICE"
            with socket.create_connection((self.host, 5601), 8) as sock:
                self.sock = sock
                if self.stopped.is_set():
                    return
                sock.settimeout(30 if mode in ("raw", "raw8") else 10)
                sock.sendall(command_bytes(self.command))
                enabled = False
                start = None
                count = total = 0
                fps = mb_s = 0.
                while not self.stopped.is_set():
                    if mode == "hevc" and enabled != self.overlay:
                        enabled = self.overlay
                        sock.sendall(b"1" if enabled else b"0")
                    hdr = FrameHeader.unpack(_recv_exact(sock, 64))
                    if hdr.version != 1 or hdr.pixel_format != fmt or not 0 < hdr.payload_size <= 2*w*h:
                        raise ValueError("无效 RAWC 视频帧")
                    data = _recv_exact(sock, hdr.payload_size)
                    now = time.monotonic()
                    if start is None:
                        start = now
                    else:
                        count += 1
                        total += len(data) + 64
                        elapsed = now - start
                        if elapsed >= .8:
                            fps, mb_s = count/elapsed, total/elapsed/1e6
                            start = now
                            count = total = 0
                    meta = dict(rx_fps=fps, mb_s=mb_s, ok=True, camera=camera, width=w, height=h, bits=bits,
                                video_width=hdr.width, video_height=hdr.height, codec=codec,
                                sequence=hdr.frame_seq, timestamp_ns=hdr.timestamp_ns,
                                bytes=len(data), profiles=hdr.reserved1, plain_profiles=True)
                    frame = unpack(meta, data, decoder)
                    with self.lock:
                        # Preserve a sparse profile sample across skipped display frames.
                        if self.latest and frame[1] is None and self.latest[1][1] is not None:
                            meta["profile_sequence"] = self.latest[0].get("profile_sequence", self.latest[0]["sequence"])
                            frame = (frame[0], *self.latest[1][1:])
                        self.latest = meta, frame
        except Exception as exc:
            self.error = str(exc) or "TCP 5601 已断开"


class Link(QObject):
    reply = Signal(str, dict, object)
    lost = Signal(str)
    result = Signal(object, str, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc = self.pending = self.video = None
        self.error = ""
        self.result.connect(self.receive)
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(lambda: self.fail("连接或传输超时"))

    def open(self, address):
        self.close()
        self.host = address.rsplit("@", 1)[-1]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:-]*", self.host):
            self.lost.emit("请使用主机名或 IP 地址")
            return
        self.error = ""
        self.proc = SimpleQueue()
        threading.Thread(target=self.control, args=(self.host, self.proc), daemon=True).start()
        self.ask("status all")

    def control(self, host, commands):
        try:
            with socket.create_connection((host, 5600), 8) as ctrl, ctrl.makefile("rb") as reader:
                while cmd := commands.get():
                    if cmd.startswith(("raw ", "shot ")):
                        with socket.create_connection((host, 5602), 8) as snap, snap.makefile("rb") as f:
                            snap.settimeout(55)
                            snap.sendall(command_bytes(cmd))
                            meta = json.loads(f.readline(16384))
                            frame = None
                            if meta["ok"]:
                                cam = cmd.split()[-1] if cmd.startswith("shot ") else cmd.split()[1]
                                w, h, _ = SENSORS[cam]
                                if meta["camera"] != cam or meta["bytes"] != w*h*2 or meta["codec"] != "u16le":
                                    raise ValueError("无效 RAW 抓拍")
                                frame = unpack(meta, f.read(w*h*2), None)
                    else:
                        ctrl.sendall(command_bytes(cmd))
                        meta = json.loads(reader.readline(16384))
                        frame = None
                    self.result.emit(commands, cmd, meta, frame)
        except Exception as exc:
            if self.proc is commands:
                self.result.emit(commands, "", str(exc), None)

    def receive(self, commands, cmd, meta, frame):
        if commands is not self.proc:
            return
        if not cmd:
            self.fail(meta)
            return
        self.pending = None
        self.timer.stop()
        if cmd == "status all" and meta.get("ok"):
            try:
                update_sensors(meta["cameras"])
            except (KeyError, ValueError) as exc:
                self.fail(str(exc))
                return
        self.reply.emit(cmd, meta, frame)

    def stream(self, command, overlay=False):
        if self.video and self.video.command != command:
            self.video.stop()
            self.video = None
        if not command:
            return
        if not self.video:
            self.video = Video(self.host, command)
            self.video.start()
        v = self.video
        v.overlay = overlay
        if v.error:
            self.fail("TCP 5601 · " + v.error)
            return
        with v.lock:
            item, v.latest = v.latest, None
        if item:
            self.reply.emit("stream " + command, *item)

    def close(self):
        self.timer.stop()
        self.stream(None)
        self.pending = None
        if self.proc:
            self.proc.put(None)
            self.proc = None

    def fail(self, message):
        self.error = message
        self.close()
        self.lost.emit(message)

    def ask(self, command):
        if self.proc is None or self.pending is not None:
            return False
        self.pending = command
        self.timer.start(60000 if command.startswith(("raw ", "shot ")) else 12000)
        self.proc.put(command)
        return True
