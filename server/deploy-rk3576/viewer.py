#!/usr/bin/python3
"""One authenticated SSH session. Only one outstanding request, no network listener."""
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import zlib
import time
from pathlib import Path

CONTROL = Path(f"/run/user/{os.getuid()}/rawcam/control")
VALID = re.compile(r"(?:record (?:status|stop|(?:start|burst|lossless|probe) [1-7] [0-9]{1,5} [0-9]{1,3})|status all|(?:raw|restart) csi[013]|view csi[013] [0-9]{1,4}-[0-9]{1,4}|"
                   r"(?:gain|exposure) csi[013] [0-9]+(?:\.[0-9]+)?|"
                   r"display [A-Za-z0-9_-]{1,47} (?:csi[013]|split|pair|off|status))")


def display_outputs():
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    monitors = subprocess.run(
        ["xrandr", "--listactivemonitors"], env=env, text=True,
        capture_output=True, timeout=3, check=True,
    )
    return [line.split()[-1] for line in monitors.stdout.splitlines()[1:]
            if len(line.split()) >= 4]


def request(cmd):
    if cmd == "display outputs":
        return {"ok": True, "outputs": display_outputs()}, b""

    if re.fullmatch(r"(?:sensor|set585 [a-z_]+ [0-9]+|(?:shot|timing) [0-9.]+ [0-9.]+)(?: csi[013])?",cmd):
        words = cmd.split()
        if words[0] == "shot" and len(words) == 4:
            cam = words[-1]
            rows = local_request("status all")[0]["cameras"]
            if any(r.get("model") == "IMX462M" and r["camera"] == cam for r in rows):
                us, gain = int(words[1]), round(float(words[2])*10)
                meta, body = local_request(f"still {cam} {us},{gain}")
                if not meta.get("ok"):
                    return meta, body
                while True:
                    time.sleep(.1)
                    meta, body = local_request(f"collect {cam}")
                    if not meta.get("pending"):
                        return meta, body
        import imx585
        return imx585.execute(cmd, request, local_request)
    if not VALID.fullmatch(cmd):
        raise ValueError("invalid viewer request")
    return local_request(cmd)


def local_request(cmd):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(7)
        sock.connect(str(CONTROL))
        sock.sendall((cmd+"\n").encode("ascii"))
        with sock.makefile("rb") as f:
            rows = json.loads(f.readline(16384))
            if cmd == "status all":
                return {"ok": True, "cameras": rows}, b""
            meta = rows[0]
            size = meta.get("bytes", 0)
            if not 0 <= size <= 3840*2160*2:
                raise ValueError("bad size")
            body = f.read(size)
            if len(body) != size:
                raise EOFError("short frame")
            return meta, body


class Encoder:
    def __init__(self, codec, width, height, fps, bps):
        self.config = codec, width, height, fps, bps
        self.fps = fps
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        Gst.init(None)
        self.gst = Gst
        self.pipe = Gst.parse_launch(
            "appsrc name=input is-live=true format=time ! "
            f"video/x-raw,format=NV12,width={width},height={height},framerate={fps}/1 ! "
            f"mpp{codec}enc bps={bps} rc-mode=cbr gop={fps} zero-copy-pkt=false ! "
            "appsink name=output sync=false max-buffers=1")
        self.src = self.pipe.get_by_name("input")
        self.sink = self.pipe.get_by_name("output")
        self.size = width*height
        self.nv12 = bytearray(self.size) + b"\x80"*(self.size//2)
        if codec == "h265" and height > 540:
            self.convert = ctypes.CDLL(str(Path(__file__).with_name("luma.so").resolve())).rawcam_luma
            self.convert.argtypes = [ctypes.c_char_p,ctypes.c_void_p]+[ctypes.c_uint]*4
            self.convert.restype = None
        self.index = 0
        self.pipe.set_state(Gst.State.PLAYING)

    def encode(self, y, raw=None):
        Gst = self.gst
        if raw:
            w, h, bits = raw["width"], raw["height"], raw["bits"]
            factor = h//self.config[2]
            if factor not in (1,2) or w*h != self.size*factor*factor or len(y)!=2*w*h or bits not in (10,12):
                raise ValueError("Unexpected RAW format")
            self.convert(y,ctypes.addressof(ctypes.c_char.from_buffer(self.nv12)),w,h,bits,factor)
        elif len(y)==self.size:
            self.nv12[:self.size] = y
        else:
            raise ValueError("bad luma")
        buf = Gst.Buffer.new_wrapped(bytes(self.nv12))
        buf.pts = self.index*Gst.SECOND//self.fps
        buf.duration = Gst.SECOND//self.fps
        self.index += 1
        if self.src.emit("push-buffer", buf) != Gst.FlowReturn.OK:
            raise RuntimeError("MPP input error")
        sample = self.sink.emit("try-pull-sample", 3*Gst.SECOND)
        if not sample:
            msg = self.pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
            raise RuntimeError(str(msg.parse_error()) if msg else "MPP timeout")
        out = sample.get_buffer()
        return out.extract_dup(0, out.get_size())

    def close(self):
        self.src.emit("end-of-stream")
        self.pipe.get_bus().timed_pop_filtered(200*self.gst.MSECOND,
            self.gst.MessageType.EOS | self.gst.MessageType.ERROR)
        self.pipe.set_state(self.gst.State.NULL)


def main():
    # Some MPP builds print to stdout. Keep the framed binary channel private.
    wire = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    encoder = None
    generation = 0
    try:
        while line := sys.stdin.buffer.readline(160):
            try:
                cmd = line.decode("ascii").rstrip("\n")
                match = re.fullmatch(r"hevc (csi[013]) (540|1080|2160) ([0-9]{3,5})",cmd)
                if match or cmd.startswith("view "):
                    if match:
                        cam, height, kbps = match.groups()
                        height, kbps = int(height), int(kbps)
                        rows = request("status all")[0]["cameras"]
                        sony = any(r["camera"] == cam and r.get("model") == "IMX585M" for r in rows)
                        if not 500 <= kbps <= 50000 or (height==2160 and not sony):
                            raise ValueError("Invalid preview profile")
                        config = ("h265",height*16//9,height,30,kbps*1000)
                        cmd = f"raw {cam}" if height>540 else f"view {cam} 0-{4095 if sony else 1023}"
                    else:
                        config = ("h264",960,540,15,1400000)
                    if encoder is None or encoder.config != config:
                        if encoder:
                            encoder.close()
                            encoder = None
                        encoder = Encoder(*config)
                        generation += 1
                    meta, payload = request(cmd)
                    if meta["ok"]:
                        if cmd.startswith("view "):
                            n = 2*(meta["width"]+meta["height"])
                            means = b"" if match else zlib.compress(payload[:n], 1)
                            payload = means+encoder.encode(payload[n:])
                            meta["profiles"] = len(means)
                        else:
                            payload = encoder.encode(payload,meta)
                        meta.update(codec=config[0], generation=generation,
                                    video_width=config[1],video_height=config[2])
                else:
                    meta, payload = request(cmd)
                    if cmd.startswith("raw ") and meta["ok"]:
                        meta.update(codec="u16le")
            except Exception as exc:
                if encoder:
                    encoder.close()
                    encoder = None
                meta, payload = {"ok": False, "error": str(exc)}, b""
            meta["bytes"] = len(payload)
            wire.write(json.dumps(meta, separators=(",", ":")).encode()+b"\n")
            wire.write(payload)
            wire.flush()
    finally:
        if encoder:
            encoder.close()
        wire.close()


if __name__ == "__main__":
    main()
