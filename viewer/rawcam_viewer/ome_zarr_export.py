"""Streaming TCP export of independent NGFF 0.4 time series."""

from .ports import RECORDING_PORTS

import csv
import hashlib
import io
import json
import re
import shutil
import tempfile
import zipfile
import zlib
from contextlib import closing
from itertools import islice
from pathlib import Path

import numpy as np
import zarr
from numcodecs import Blosc
from zarr.storage import ZipStore

from .czi_metadata import camera_label, show_metadata_after_open
from .record_io import _ordered_planes, conversion_workers, decompress, source_names


def check(cancel):
    if cancel.is_set():
        raise InterruptedError("已暂停，选择同一目录可续传")


def blocks(link, session, name, cancel, offset=0, size=None):
    op = "get" if name.endswith(".rhc") else "zget"
    while size is None or offset < size:
        check(cancel)
        header, data = link.command(f"record {op} {session} {name} {offset}")
        if size is None:
            size = header["size"]
        if op == "zget" and data:
            data = decompress(header, data)
        if not data or header["size"] != size or offset + len(data) > size:
            raise ValueError(f"{name} 下载长度异常")
        offset += len(data)
        yield data


def index_arrays(group, raw, n, rhc, frame_bytes, size):
    """Keep integers exact, encode missing optional readbacks as NaN."""
    reader = csv.DictReader(io.TextIOWrapper(io.BytesIO(raw), encoding="utf8"))
    fields = reader.fieldnames or []
    if not {"frame", "timestamp_ns", "sequence"} <= set(fields):
        raise ValueError("录像索引缺少必要字段")
    if any(not re.fullmatch("[a-z][a-z0-9_]*", k) for k in fields):
        raise ValueError("索引字段名异常")
    idx = group.require_group("frames")
    arrays = {}
    integers = {
        "frame",
        "sequence",
        "timestamp_ns",
        "change_ns",
        "observed_ns",
        "readback_ns",
        "crc32",
        "offset",
        "payload_bits",
    }
    chunk = min(n, 8192)
    for key in fields:
        arrays[key] = idx.require_array(
            key, shape=(n,), chunks=(chunk,), dtype="i8" if key in integers else "f8"
        )
    stable_fields = {}
    for key in ("exposure_us", "gain_db"):
        if {"transition", "readback_valid", "readback_" + key} <= set(fields):
            stable_fields[key] = idx.require_array(
                key, shape=(n,), chunks=(chunk,), dtype="f8"
            )
    terminal = []
    pos = offset = 0
    while batch := list(islice(reader, chunk)):
        rows = []
        for row in batch:
            if row.get("terminal") == "1":
                terminal.append(row)
                continue
            if int(row["frame"]) != pos or pos >= n:
                raise ValueError("录像帧编号异常")
            if rhc:
                bits = int(row["payload_bits"])
                if int(row["offset"]) != offset or not 0 < bits <= frame_bytes * 8:
                    raise ValueError("RHC 帧偏移异常")
                offset += ((bits + 32767) // 32768) * 4096
            pos += 1
            rows.append(row)
        for key, array in arrays.items():
            if rows:
                array[pos - len(rows) : pos] = np.asarray(
                    [row[key] if row[key] else np.nan for row in rows],
                    dtype=array.dtype,
                )
        for key, array in stable_fields.items():
            if rows:
                array[pos - len(rows) : pos] = np.array(
                    [
                        row["readback_" + key] or np.nan
                        if row["transition"] == "0" and row["readback_valid"] == "1"
                        else np.nan
                        for row in rows
                    ],
                    dtype="f8",
                )
    if pos != n or (offset if rhc else n * frame_bytes) != size:
        raise ValueError("索引与录像长度不符")
    idx.attrs["terminal_events"] = terminal


def stream(link, session, name, cancel, raw, start, frame_bytes, size):
    rhc = name.endswith(".rhc")
    rows = csv.DictReader(io.TextIOWrapper(io.BytesIO(raw), encoding="utf8"))
    data = bytearray()
    chunks = None
    for row in rows:
        if row.get("terminal") == "1" or int(row["frame"]) < start:
            continue
        if chunks is None:
            off = int(row["offset"]) if rhc else start * frame_bytes
            chunks = blocks(link, session, name, cancel, off, size)
        bits = int(row["payload_bits"]) if rhc else frame_bytes * 8
        length = (bits + 7) // 8
        padded = length + (-length % 4096 if rhc else 0)
        while len(data) < padded:
            block = next(chunks, None)
            if not block:
                raise EOFError("帧数据不完整")
            data.extend(block)
        payload = bytes(memoryview(data)[:length])
        del data[:padded]
        if rhc and zlib.crc32(payload) != int(row["crc32"]):
            raise ValueError(f"{name} 帧 {row['frame']} 校验失败")
        yield payload, bits


def write_camera(group, link, session, track, name, size, progress, cancel):
    cam = track["camera"]
    w, h, b, n = (track[k] for k in ("width", "height", "bits", "written"))
    length = w * h * b // 8
    if (
        b not in (10, 12)
        or not 0 < length <= 32 * 1024**2
        or length != track["frame_bytes"]
    ):
        raise ValueError("无效录像尺寸")
    rhc = name.endswith(".rhc")
    raw = b"".join(blocks(link, session, cam + ".csv", cancel))
    digest = hashlib.sha256(raw).hexdigest()
    if group.attrs.get("index_sha256", digest) != digest:
        raise ValueError("本地续传索引与录像不符")
    group.attrs["index_sha256"] = digest
    index_arrays(group, raw, n, rhc, length, size)
    label = camera_label(track)
    group.attrs.update(
        {
            "rawcam_track": track,
            "multiscales": [
                {
                    "version": "0.4",
                    "name": label,
                    "axes": [
                        {"name": "t", "type": "time"},
                        {"name": "y", "type": "space"},
                        {"name": "x", "type": "space"},
                    ],
                    "datasets": [
                        {
                            "path": "0",
                            "coordinateTransformations": [
                                {"type": "scale", "scale": [1, 1, 1]}
                            ],
                        }
                    ],
                }
            ],
        }
    )
    image = group.require_array(
        "0",
        shape=(n, h, w),
        chunks=(1, h, w),
        dtype="<u2",
        chunk_key_encoding={"name": "v2", "separator": "/"},
        compressors=[Blosc(cname="zstd", clevel=2, shuffle=Blosc.BITSHUFFLE)],
    )
    start = group.attrs.get("written", 0)
    if not 0 <= start <= n:
        raise ValueError("续传位置异常")
    workers = min(
        8,
        conversion_workers(),
        max(1, 192 * 1024**2 // (4 * w * h + 2 * length)),
        n - start,
    )
    if not workers:
        return
    source = stream(link, session, name, cancel, raw, start, length, size)
    frames = _ordered_planes(
        source, (w, h, b), rhc, workers, n, cam, progress, cancel, "OME-Zarr", start
    )
    done = start
    try:
        with closing(frames):
            for frame in frames:
                check(cancel)
                image[done] = frame
                done += 1
                if done % 32 == 0:
                    group.attrs["written"] = done
    finally:
        group.attrs["written"] = done
    if done != n:
        raise EOFError("录像帧数不符")
    progress(f"{label}  OME-Zarr  {done}/{n}")


def package_export(part, target, progress, cancel):
    progress("正在打包 OME-Zarr ZIP…")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".rawcam-zip-") as tmp:
        archive = Path(tmp) / target.name
        # Zarr chunks already use lossless compression.
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_STORED) as package:
            for path in part.rglob("*"):
                check(cancel)
                if path.is_file():
                    package.write(path, path.relative_to(part).as_posix())
        check(cancel)
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"保存目标已存在：{target}")
        archive.rename(target)
    shutil.rmtree(part)


def save_session(
    link, session, parent, progress, cancel, *, target=None, packaged=False
):
    if not re.fullmatch(r"[0-9]{10}-[a-zA-Z0-9]{6}", session):
        raise ValueError("无效录像编号")
    target = Path(target) if target is not None else parent / session
    if packaged and target.suffix.lower() == ".zip":
        target = target.with_suffix("")
    if not target.name.lower().endswith(".ome.zarr"):
        target = target.with_name(target.name + ".ome.zarr")
    if packaged:
        target = target.with_name(target.name + ".zip")
    part = target.with_name("." + target.name + ".part")
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"保存目标已存在：{target}")
    meta = json.loads(b"".join(blocks(link, session, "meta.json", cancel)))
    if meta["id"] != session or meta["packing"] != "RKCIF-LSB":
        raise ValueError("不支持的录像格式")
    tracks = [
        (t, name, size)
        for t, (_, name, size) in zip(meta["tracks"], source_names(meta))
        if t["written"]
    ]
    if not tracks or len({t["camera"] for t, _, _ in tracks}) != len(tracks):
        raise ValueError("无有效画面或通道重复")
    if part.is_symlink():
        raise ValueError("缓存目录路径异常")
    if part.exists():
        root = zarr.open_group(part, mode="r+", zarr_format=2)
        if root.attrs.get("rawcam_recording") != meta:
            raise ValueError("本地续传目录与录像不符")
    else:
        root = zarr.open_group(part, mode="w-", zarr_format=2)
        root.attrs["rawcam_recording"] = meta
    for track, name, size in tracks:
        check(cancel)
        group = (
            root
            if len(tracks) == 1
            else root.require_group(track["camera"].upper() + ".ome.zarr")
        )
        write_camera(group, link, session, track, name, size, progress, cancel)
    check(cancel)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"保存目标已存在：{target}")
    # A distinct entry point avoids napari's generic Zarr reader picking only
    # the first camera or treating auxiliary arrays as image layers.
    (part / "open.rawcam").write_text(session, encoding="ascii")
    if packaged:
        link.close()
        package_export(part, target, progress, cancel)
    else:
        part.rename(target)
    return target


def napari_get_reader(path):
    if not isinstance(path, str):
        return None
    entry = Path(path)
    if entry.name == "open.rawcam":
        return napari_read
    try:
        if entry.name.lower().endswith(".ome.zarr.zip") and entry.is_file():
            with zipfile.ZipFile(entry) as package:
                with package.open(".zattrs") as info:
                    attrs = json.load(info)
        elif entry.name.lower().endswith(".ome.zarr") and entry.is_dir():
            attrs = json.loads((entry / ".zattrs").read_bytes())
        else:
            return None
    except (KeyError, OSError, ValueError, zipfile.BadZipFile):
        return None
    if isinstance(attrs, dict) and "rawcam_recording" in attrs:
        return napari_read
    return None


def napari_read(path):
    import dask.array as da

    entry = Path(path)
    marker = entry.name == "open.rawcam"
    store = entry.parent if marker else entry
    if entry.name.lower().endswith(".ome.zarr.zip"):
        store = ZipStore(entry, mode="r")
    root = zarr.open_group(store, mode="r")
    recording = root.attrs["rawcam_recording"]
    if marker and entry.read_text(encoding="ascii") != recording["id"]:
        raise ValueError("录像编号不匹配")
    layers = []
    x = 0
    for track in recording["tracks"]:
        if not track["written"]:
            continue
        cam = track["camera"].upper()
        if cam.lower() not in RECORDING_PORTS:
            raise ValueError("无效通道")
        group = root if "multiscales" in root.attrs else root[cam + ".ome.zarr"]
        frames = group["frames"]
        metadata = {
            "recording": recording,
            "camera_port": cam,
            "frames": frames,
            "timestamp_ns": frames["timestamp_ns"],
            "terminal_events": frames.attrs["terminal_events"],
        }
        layers.append(
            (
                da.from_zarr(group["0"]),
                dict(
                    name=camera_label(track),
                    metadata=metadata,
                    translate=(0, 0, x),
                    contrast_limits=(0, (1 << track["bits"]) - 1),
                ),
                "image",
            )
        )
        x += track["width"] + 32
    show_metadata_after_open(layers)
    return layers
