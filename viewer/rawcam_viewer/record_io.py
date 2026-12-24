"""RK3576 recording control and bounded, resumable transfers over TCP."""

from collections import deque
from contextlib import closing
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, TimeoutError
from multiprocessing import get_context

from .ports import RECORDING_PORTS

import csv
import json
import os
import re
import socket
import tempfile
import time
import zlib
from pathlib import Path

import numpy as np
import tifffile
import zstandard
from .czi_metadata import (
    INDEX_KEY,
    SCENES_KEY,
    encode_index,
    has_frame_index,
    gray_display_settings,
    output_path,
)
from .czi_metadata import attributes as czi_attributes
from .czi_metadata import camera_label, write_scene_names
from .rhc import decode_symbols, payloads, restore
from .rhc import frames as rhc_frames


CZI_CACHE = ".czi-download"


def source_names(meta):
    suffix = ".rhc" if meta.get("storage") == "rhc1" else ".raw"
    for track in meta["tracks"]:
        cam = track["camera"]
        if cam not in RECORDING_PORTS:
            raise ValueError("无效通道")
        size = (
            track["stored_bytes"]
            if suffix == ".rhc"
            else track["written"] * track["frame_bytes"]
        )
        yield cam, cam + suffix, size


class Recorder:
    def __init__(self, host):
        self.host = host
        self.sock = None

    def close(self):
        if self.sock:
            self.reader.close()
            self.sock.close()
            self.sock = None

    def command(self, cmd):
        if not self.sock:
            self.sock = socket.create_connection((self.host, 5600), timeout=10)
            self.reader = self.sock.makefile("rb")
        try:
            self.sock.sendall(json.dumps({"cmd": cmd}).encode() + b"\n")
            line = self.reader.readline(65536)
            if not line:
                raise ConnectionError("控制连接已断开")
            meta = json.loads(line)
            if not meta.get("ok"):
                raise RuntimeError(meta.get("error", "录制请求失败"))
            n = meta.get("bytes", 0)
            if not 0 <= n <= 16 * 1024**2:
                raise ValueError("响应过大")
            data = self.reader.read(n)
            if len(data) != n:
                raise EOFError("下载中断")
            return meta, data
        except Exception:
            self.close()
            raise

    def download(
        self,
        session,
        parent,
        export,
        speed,
        progress,
        cancel,
        *,
        compressed=False,
        czi=False,
    ):
        try:
            root = self._fetch(session, parent, speed, progress, cancel, compressed)
        finally:
            self.close()  # release board lock before local conversion
        convert(root, export, czi, progress, cancel)
        return root

    def download_as(self, session, parent, progress, cancel, *, czi):
        try:
            root = self._fetch(session, parent, 0, progress, cancel, True, czi=czi)
        finally:
            self.close()
        convert(root, False, czi, progress, cancel, native=True)
        cache = root / CZI_CACHE
        if czi and cache.is_dir() and not cache.is_symlink():
            meta = json.loads((root / "meta.json").read_bytes())
            for _, name, _ in source_names(meta):
                (cache / name).unlink(missing_ok=True)
            if not any(cache.iterdir()):
                cache.rmdir()
        return root

    def save_zarr(
        self, session, parent, progress, cancel, *, target=None, packaged=False
    ):
        from .ome_zarr_export import save_session

        try:
            return save_session(
                self,
                session,
                Path(parent),
                progress,
                cancel,
                target=target,
                packaged=packaged,
            )
        finally:
            self.close()

    def save_czi(self, session, target, progress, cancel):
        target = Path(target)
        if target.suffix.lower() != ".czi":
            target = target.with_name(target.name + ".czi")
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"文件已存在，请另选文件名：{target}")

        # Staging is separate from the final file and allows resuming a transfer.
        staging = target.parent / ".rawcam-czi"
        staging.mkdir(exist_ok=True)
        if staging.is_symlink():
            raise ValueError("缓存目录路径异常")
        try:
            root = self._fetch(
                session,
                staging,
                0,
                progress,
                cancel,
                True,
                czi=True,
                reuse_exports=False,
            )
        finally:
            self.close()
        meta = json.loads((root / "meta.json").read_bytes())
        tracks = [
            dict(t, storage=meta.get("storage", "raw"))
            for t in meta["tracks"]
            if t["written"]
        ]
        if not tracks:
            raise ValueError("这组录像没有保存的画面")
        attrs = czi_attributes(meta)
        attrs[SCENES_KEY] = json.dumps([t["camera"].upper() for t in tracks])
        for track in tracks:
            cam = track["camera"]
            index = root / (cam + ".csv")
            with index.open(newline="") as stream:
                if (
                    sum(row.get("terminal") != "1" for row in csv.DictReader(stream))
                    != track["written"]
                ):
                    raise ValueError(f"{cam.upper()} 时间戳数量与帧数不符")
            attrs[INDEX_KEY + cam.upper()] = encode_index(index)

        from pylibCZIrw import czi

        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".czi-") as tmp:
            part = Path(tmp) / target.name
            with czi.create_czi(
                str(part), compression_options="zstd1:ExplicitLevel=2"
            ) as writer:
                for scene, track in enumerate(tracks):
                    with closing(
                        parallel_planes(root, track, progress, cancel)
                    ) as frames:
                        for t, frame in enumerate(frames):
                            if not writer.write(
                                frame[..., None], plane={"T": t, "C": 0}, scene=scene
                            ):
                                raise OSError("CZI 写入失败")
                writer.write_metadata(
                    document_name=target.stem,
                    channel_names={
                        0: camera_label(tracks[0]) if len(tracks) == 1 else "Gray"
                    },
                    custom_attributes=attrs,
                    display_settings=gray_display_settings(
                        max(t["bits"] for t in tracks)
                    ),
                )
            write_scene_names(part, tracks)
            if cancel.is_set():
                raise InterruptedError("已暂停，重新下载可续传")
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"文件已存在，请另选文件名：{target}")
            part.rename(target)

        for cam, name, _ in source_names(meta):
            (root / CZI_CACHE / name).unlink(missing_ok=True)
            (root / (cam + ".csv")).unlink(missing_ok=True)
        (root / "meta.json").unlink(missing_ok=True)
        for directory in (root / CZI_CACHE, root, staging):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        return target

    def _fetch(
        self,
        session,
        parent,
        speed,
        progress,
        cancel,
        compressed,
        *,
        czi=False,
        reuse_exports=True,
    ):
        if not re.fullmatch(r"[0-9]{10}-[a-zA-Z0-9]{6}", session):
            raise ValueError("无效的录像编号")
        root = Path(parent) / session
        root.mkdir(exist_ok=True)
        if root.is_symlink():
            raise ValueError("请选择普通目录")
        meta = json.loads(self.command(f"record get {session} meta.json 0")[1])
        if meta["id"] != session or meta["packing"] != "RKCIF-LSB":
            raise ValueError("不支持的录像格式")
        files = [(root / "meta.json", None)]
        for cam, name, size in source_names(meta):
            files.append((root / (cam + ".csv"), None))
            if czi and (
                size == 0 or (reuse_exports and output_path(root, cam).is_file())
            ):
                continue
            dest = root / name
            if czi and not dest.exists():
                cache = root / CZI_CACHE
                if cache.is_symlink():
                    raise ValueError("缓存目录路径异常")
                cache.mkdir(exist_ok=True)
                dest = cache / name
            files.append((dest, size))
        total = sum(n or 0 for _, n in files)
        done = 0
        wire = 0

        for dest, expected in files:
            name = dest.name
            op = "zget" if compressed and not name.endswith(".rhc") else "get"
            part = dest.with_name(name + ".part")
            if dest.is_symlink() or part.is_symlink():
                raise ValueError("文件路径异常")
            if dest.exists():
                if expected is not None and dest.stat().st_size != expected:
                    raise ValueError(f"{dest} 文件长度不符")
                if name == "meta.json" and json.loads(dest.read_bytes()) != meta:
                    raise ValueError("本地已有不同录像")
                done += expected or 0
                continue
            with part.open("ab") as f:
                done += f.tell() if expected else 0
                while True:
                    if cancel.is_set():
                        raise InterruptedError("已暂停，重新下载可续传")
                    start = time.monotonic()
                    header, data = self.command(
                        f"record {op} {session} {name} {f.tell()}"
                    )
                    received = len(data)
                    wire += received
                    if op == "zget" and data:
                        data = decompress(header, data)
                    size = header["size"]
                    if expected is not None and size != expected:
                        raise ValueError("RAW 长度与帧数不符")
                    f.write(data)
                    if expected:
                        done += len(data)
                        progress(
                            f"{name}   {done / 1e6:.1f} / {total / 1e6:.1f} MB   ·   网络 {wire / 1e6:.1f} MB"
                        )
                    if f.tell() == size:
                        break
                    if not data or f.tell() > size:
                        raise EOFError("文件长度异常")
                    if speed:
                        cancel.wait(
                            max(
                                0,
                                received / (speed * 1e6) - (time.monotonic() - start),
                            )
                        )
                f.flush()
                os.fsync(f.fileno())
            part.rename(dest)
        return root


def unpack(data, bits):
    src = np.frombuffer(data, np.uint8).astype(np.uint16)
    if bits == 10:
        a, b, c, d, e = src.reshape(-1, 5).T
        out = np.empty((len(a), 4), np.uint16)
        out[:, 0] = a | ((b & 3) << 8)
        out[:, 1] = (b >> 2) | ((c & 15) << 6)
        out[:, 2] = (c >> 4) | ((d & 63) << 4)
        out[:, 3] = (d >> 6) | (e << 2)
    elif bits == 12:
        a, b, c = src.reshape(-1, 3).T
        out = np.empty((len(a), 2), np.uint16)
        out[:, 0] = a | ((b & 15) << 8)
        out[:, 1] = (b >> 4) | (c << 4)
    else:
        raise ValueError("Unsupported bit depth")
    return out


def decompress(header, data):
    size = header["plain"]
    if not 0 < size <= 2 * 1024**2:
        raise ValueError("无效压缩块")
    if header["encoding"] == "zstd":
        if zstandard.frame_content_size(data) != size:
            raise ValueError("压缩长度异常")
        data = zstandard.ZstdDecompressor(max_window_size=8192).decompress(
            data, max_output_size=size
        )
    elif header["encoding"] != "raw":
        raise ValueError("未知压缩算法")
    if len(data) != size or zlib.crc32(data) != header["crc32"]:
        raise ValueError("下载校验失败，重新下载可续传")
    return data


def integrity(t):
    lost = sum(t.get(k, 0) for k in ("gaps", "missed", "unwritten"))
    resets = t.get("resets", 0)
    return (
        f"Missing={lost} Resets={resets} Index={t['camera']}.csv"
        if lost or resets
        else ""
    )


def convert(root, ome, czi, progress, cancel, *, native=False):
    meta = json.loads((root / "meta.json").read_bytes())
    if meta["packing"] != "RKCIF-LSB":
        raise ValueError("不支持的录像格式")
    for track in meta["tracks"]:
        cam = track["camera"]
        n, w, h, b = (track[k] for k in ("written", "width", "height", "bits"))
        if cam not in RECORDING_PORTS or (w, h, b) not in (
            (1920, 1080, 10),
            (3840, 2160, 12),
        ):
            raise ValueError("无效通道或分辨率")
        if not n:
            continue
        track = dict(track, storage=meta.get("storage", "raw"))
        if not native:
            if track["storage"] == "rhc1":
                restore(root, track, progress, cancel)
            track["storage"] = "raw"
        with (root / (cam + ".csv")).open() as index:
            times = []
            events = []
            for row in csv.DictReader(index):
                if row.get("terminal") == "1" or any(
                    int(row.get(k, 0))
                    for k in (
                        "source_gap_before",
                        "overflow_before",
                        "sequence_reset_before",
                    )
                ):
                    events.append(row)
                if row.get("terminal") != "1":
                    times.append(int(row["timestamp_ns"]))
        if events:
            with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as f:
                writer = csv.DictWriter(f, fieldnames=list(events[0]))
                writer.writeheader()
                writer.writerows(events)
            os.replace(f.name, root / (cam + ".gaps.csv"))
        track["integrity"] = integrity(track)
        if len(times) != n:
            raise ValueError("时间戳数量与帧数不符")
        if czi:
            export_czi(root, track, times, meta, progress, cancel)
        if ome:
            export_ome(root, track, times, progress, cancel)


def recording_source(root, track):
    suffix = ".rhc" if track.get("storage") == "rhc1" else ".raw"
    filename = track["camera"] + suffix
    source = root / filename
    return source if source.exists() else root / CZI_CACHE / filename


def decode_plane(data, payload_bits, width, height, bits):
    values = decode_symbols(data, bits, payload_bits, width * height)
    return (unpack(data, bits) if values is None else values).reshape(height, width)


def conversion_workers():
    if hasattr(os, "process_cpu_count"):
        return os.process_cpu_count() or 1
    return os.cpu_count() or 1


def parallel_planes(root, track, progress, cancel):
    cam = track["camera"]
    n, w, h, b = (track[k] for k in ("written", "width", "height", "bits"))
    source = recording_source(root, track)
    rhc = source.suffix == ".rhc"
    size = w * h * b // 8
    stream = (
        payloads(source, root / (cam + ".csv"), track, cancel)
        if rhc
        else ((data, size * 8) for data in raw_frames(source, n, size))
    )
    # Bound queued frames by memory as well as core count. Processes bypass the
    # GIL in the Huffman iterator, while NumPy unpack can use threads for RAW.
    window = max(1, (192 * 1024**2) // (w * h * 4 + size * 2))
    workers = min(conversion_workers(), window, n, 8)
    with closing(stream):
        yield from _ordered_planes(
            stream, (w, h, b), rhc, workers, n, cam, progress, cancel
        )


def _ordered_planes(
    stream, dims, rhc, workers, count, cam, progress, cancel, label="CZI", start=0
):
    def report(i):
        if i % 10 == 0:
            progress(f"{cam.upper()}  {label}   {start + i + 1} / {count}")

    if workers <= 1:
        for i, (data, bits) in enumerate(stream):
            if cancel.is_set():
                raise InterruptedError("已停止转换，本地下载保留")
            report(i)
            yield decode_plane(data, bits, *dims)
        return

    pool = (
        ProcessPoolExecutor(workers, mp_context=get_context("spawn"))
        if rhc
        else ThreadPoolExecutor(workers)
    )
    pending = deque()
    index = 0
    try:
        exhausted = False
        while not exhausted or pending:
            if cancel.is_set():
                raise InterruptedError("已停止转换，本地下载保留")
            while not exhausted and len(pending) < workers:
                item = next(stream, None)
                if item is None:
                    exhausted = True
                else:
                    pending.append(pool.submit(decode_plane, *item, *dims))
            if pending:
                try:
                    frame = pending[0].result(timeout=0.1)
                except TimeoutError:
                    continue
                pending.popleft()
                report(index)
                index += 1
                yield frame
    finally:
        pool.shutdown(cancel_futures=True)


def planes(root, track, label, progress, cancel):
    cam = track["camera"]
    n, w, h, b = (track[k] for k in ("written", "width", "height", "bits"))
    source = recording_source(root, track)
    if source.suffix == ".rhc":
        data = rhc_frames(source, root / (cam + ".csv"), track, cancel)
    else:
        data = raw_frames(source, n, w * h * b // 8)
    for i, frame in enumerate(data):
        if cancel.is_set():
            raise InterruptedError("已停止转换，本地下载保留")
        if i % 10 == 0:
            progress(f"{cam.upper()}  {label}   {i + 1} / {n}")
        yield unpack(frame, b).reshape(h, w)


def raw_frames(source, count, size):
    with source.open("rb") as raw:
        if os.fstat(raw.fileno()).st_size != count * size:
            raise ValueError("RAW 数据不完整")
        for _ in range(count):
            data = raw.read(size)
            if len(data) != size:
                raise ValueError("RAW 数据不完整")
            yield data


def export_czi(root, track, times, meta, progress, cancel):
    from pylibCZIrw import czi

    cam = track["camera"]
    path = output_path(root, cam)
    if path.exists():
        if not has_frame_index(path):
            raise FileExistsError(f"{path} 已存在且没有嵌入帧索引")
        return
    port = cam.upper()
    nickname = track.get("nickname")
    label = f"{port} · {nickname}" if nickname else f"{port} {track['model']}"
    attributes = {
        "CameraPort": port,
        "CameraModel": track["model"],
        **({"CameraNickname": nickname} if nickname else {}),
        "SignificantBits": track["bits"],
        **(
            {
                "InitialGainDB": float(track["gain_db"]),
                "InitialExposureUs": float(track["exposure_us"]),
                "SettingsSource": "Per-frame readback; transition=1 means uncertain",
            }
            if meta.get("settings_version", 1) >= 2
            else {
                "GainDB": float(track["gain_db"]),
                "ExposureUs": float(track["exposure_us"]),
            }
        ),
        **czi_attributes(meta, root / (cam + ".csv")),
        **({"FrameDiscontinuities": track["integrity"]} if track["integrity"] else {}),
        "FirstTimestampNs": str(times[0]),
        "LastTimestampNs": str(times[-1]),
    }
    with tempfile.TemporaryDirectory(dir=root, prefix=".czi-") as tmp:
        part = Path(tmp) / path.name
        with czi.create_czi(
            str(part), compression_options="zstd1:ExplicitLevel=2"
        ) as writer:
            with closing(parallel_planes(root, track, progress, cancel)) as frames:
                for i, frame in enumerate(frames):
                    if not writer.write(frame[..., None], plane={"T": i, "C": 0}):
                        raise OSError("CZI 写入失败")
            writer.write_metadata(
                document_name=label,
                channel_names={0: label},
                custom_attributes=attributes,
                display_settings=gray_display_settings(track["bits"]),
            )
        part.rename(path)


def export_ome(root, track, times, progress, cancel):
    cam = track["camera"]
    n, w, h, b = (track[k] for k in ("written", "width", "height", "bits"))
    path = root / (cam + ".ome.tif")
    if path.exists():
        return
    part = path.with_suffix(".tif.part")
    with part.open("xb") as output:
        try:
            tifffile.imwrite(
                output,
                planes(root, track, "OME-TIFF", progress, cancel),
                shape=(n, h, w),
                dtype=np.uint16,
                ome=True,
                bigtiff=n * h * w * 2 >= 3800000000,
                photometric="minisblack",
                metadata={
                    "axes": "TYX",
                    **(
                        {"Description": track["integrity"]}
                        if track["integrity"]
                        else {}
                    ),
                    "Name": cam.upper() + " " + track["model"],
                    "SignificantBits": b,
                    "Plane": {
                        "DeltaT": [(t - times[0]) / 1e9 for t in times],
                        "DeltaTUnit": ["s"] * n,
                        "ExposureTime": [track["exposure_us"] / 1e6] * n,
                        "ExposureTimeUnit": ["s"] * n,
                    },
                },
            )
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    part.rename(path)
