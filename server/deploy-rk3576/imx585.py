"""Timing and live V4L2 controls for the fixed 3856x2180 SDR pad on RK3576."""
from contextlib import contextmanager
from port_names import PORTS
import fcntl
import os
import re
import subprocess
import time

NAMES = dict(exposure_lines="exposure", gain_code="analogue_gain", hcg="high_conversion_gain",
             black_level="black_level_code", hflip="horizontal_flip", vflip="vertical_flip",
             digital_clamp="digital_clamp_mode", pattern_width="test_pattern_width_code",
             test_pattern="test_pattern", vblank="vertical_blanking", hblank="horizontal_blanking",
             readout_mode="sensor_readout_mode", data_lanes="csi_2_data_lanes",
             sync_mode="synchronization_mode", pixel_rate_hz="pixel_rate")
HEIGHT = 2180
MAX_PERIOD = 2_010_000  # leave margin below the capture worker's three-second watchdog


def ctl(device, *args):
    result = subprocess.run(["v4l2-ctl", "-d", device, *args], capture_output=True,
                            text=True, timeout=3, env=dict(os.environ, LC_ALL="C"))
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[:300])
    return result.stdout


def read(dev):
    fields = {}
    for line in ctl(dev, "-L").splitlines():
        m = re.match(r"\s*(\w+) 0x[0-9a-f]+ \((\w+)\)\s*: (.*)", line)
        if not m or m[1] not in NAMES.values():
            continue
        key = next(k for k,v in NAMES.items() if v == m[1])
        props = {k:int(v) for k,v in re.findall(r"(min|max|step|value)=(-?\d+)", m[3])}
        if m[2] == "bool":
            props.update(min=0,max=1)
        props.setdefault("step",1)
        props["writable"] = key not in ("readout_mode","pixel_rate_hz","sync_mode","data_lanes") and not any(
            flag in m[3] for flag in ("inactive","read-only","grabbed"))
        if key == "readout_mode":
            props["value"] = re.search(r"value=\d+ \((.*?)\)",m[3])[1]
        if key == "test_pattern":
            props["options"] = re.findall(r"^\s*\d+: (.+)$",ctl(dev,"-L").split("test_pattern 0x")[-1],re.M)
        fields[key] = props
    if fields["readout_mode"]["value"] != "SDR RAW12":
        raise RuntimeError("Expected IMX585 SDR RAW12")
    rate = fields["pixel_rate_hz"]["value"]
    line = (3856+fields["hblank"]["value"])*1e6/rate
    fields["line_us"] = line
    fields["vblank"]["max"] = 2*int(MAX_PERIOD/line/2)-HEIGHT
    fields["hblank"]["max"] = 8*int(MAX_PERIOD*rate/1e6/(HEIGHT+fields["vblank"]["value"])/8)-3856
    return fields


def put(dev, key, value):
    ctl(dev, "--set-ctrl", f"{NAMES[key]}={value}")


def timing(dev, state, us, fps):
    if not 0 < us <= 2_000_000 or not .5 <= fps <= 120:
        raise ValueError("Exposure or FPS outside supported range")
    line = state["line_us"]
    exposure = max(2,2*round(us/line/2))
    blank = max(2250, exposure+8, 2*round(500000/fps/line))-HEIGHT
    previous = state["vblank"]["value"]
    if blank > state["vblank"]["max"]:
        raise ValueError("Frame period exceeds watchdog margin")
    try:
        if blank > previous:
            put(dev,"vblank",blank)
        put(dev,"exposure_lines",exposure)
        if blank < previous:
            put(dev,"vblank",blank)
    except Exception:
        restore(dev,state)
        raise


def restore(dev,state):
    put(dev,"exposure_lines",2)
    put(dev,"vblank",state["vblank"]["value"])
    put(dev,"exposure_lines",state["exposure_lines"]["value"])
    put(dev,"gain_code",state["gain_code"]["value"])


def resolve_camera(request, camera=None):
    rows = request("status all")[0]["cameras"]
    matches = [r for r in rows if r.get("ok") and r.get("model") == "IMX585M"
               and r.get("subdev") and (camera is None or r["camera"] == camera)]
    if len(matches) != 1:
        raise RuntimeError("IMX585M offline or ambiguous camera selection")
    return matches[0]


@contextmanager
def editing(lock, op, camera, local_request):
    if op == "sensor":
        yield
        return
    # One setter at a time. Single shots still need an exclusive camera lock.
    with open(lock + ".edit", "a") as serial, open(lock, "a") as guard:
        fcntl.flock(serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if op == "shot":
                raise
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            index = PORTS.index(camera)
            reply, _ = local_request(f"record begin585 {index}")
            if not reply.get("ok"):
                raise RuntimeError(reply.get("error", "Cannot mark settings change"))
            try:
                yield
            finally:
                local_request(f"record end585 {index}")
        else:
            yield


def execute(cmd, request, local_request):
    words = cmd.split()
    camera = words.pop() if words[-1] in PORTS else None
    row = resolve_camera(request, camera)
    camera = row["camera"]
    lock = f"/run/user/{os.getuid()}/rawcam/{camera}.lock"
    with editing(lock, words[0], camera, local_request):
        dev = row["subdev"]
        state = read(dev)
        if words[0] == "set585":
            key,val = words[1],int(words[2])
            entry = state[key]
            if not entry["writable"] or not entry["min"]<=val<=entry["max"] or (val-entry["min"])%entry["step"]:
                raise ValueError("Read-only or invalid control value")
            if key=="vblank" and val+HEIGHT < state["exposure_lines"]["value"]+8:
                raise ValueError("Reduce exposure first")
            put(dev,key,val)
        elif words[0] == "timing":
            timing(dev,state,float(words[1]),float(words[2]))
        elif words[0] == "shot":
            try:
                put(dev,"gain_code",round(float(words[2])/.3))
                timing(dev,state,float(words[1]),44)
                actual = read(dev)
                period = (HEIGHT+actual["vblank"]["value"])*actual["line_us"]/1e6
                local_request(f"shot-display {camera} {int(float(words[1]))}")
                time.sleep(2*period+.05)
                meta, body = request(f"raw {camera}")
                meta.update(codec="u16le",shot_us=round(actual["exposure_lines"]["value"]*actual["line_us"]),
                            shot_gain=actual["gain_code"]["value"]*.3)
                return meta,body
            finally:
                try:
                    restore(dev,state)
                finally:
                    local_request(f"shot-display {camera} 0")
        elif words[0] == "sensor":
            return {"ok":True,"camera":camera,"sensor":state},b""
        return {"ok":True,"camera":camera,"sensor":read(dev)},b""
