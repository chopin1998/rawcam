"""RHC1 frame records. CSV offsets include 4 KiB alignment padding."""

from .ports import RECORDING_PORTS

import csv
import os
import zlib
import tempfile
import numpy as np
from bitarray import bitarray
from bitarray.util import canonical_decode


def decode(data, bits, payload_bits, pixels):
    v = decode_symbols(data, bits, payload_bits, pixels)
    if v is None:
        return data
    if bits == 10:
        a, b, c, d = v.reshape(-1, 4).T
        out = np.empty((len(a), 5), np.uint8)
        out[:, 0] = a
        out[:, 1] = (a >> 8) | (b << 2)
        out[:, 2] = (b >> 6) | (c << 4)
        out[:, 3] = (c >> 4) | (d << 6)
        out[:, 4] = d >> 2
    else:
        a, b = v.reshape(-1, 2).T
        out = np.empty((len(a), 3), np.uint8)
        out[:, 0] = a
        out[:, 1] = (a >> 8) | (b << 4)
        out[:, 2] = b >> 4
    return out.tobytes()


def decode_symbols(data, bits, payload_bits, pixels):
    if bits not in (10, 12) or len(data) != (payload_bits + 7) // 8:
        raise ValueError("RHC 帧长度错误")
    if payload_bits == pixels * bits:
        return None
    symbols = 1 << bits
    if not symbols * 8 < payload_bits < pixels * bits:
        raise ValueError("RHC 位数异常")
    lengths = np.frombuffer(data, np.uint8, count=symbols)
    if lengths.min() == 0 or lengths.max() > 23:
        raise ValueError("无效码长")
    counts = np.bincount(lengths).tolist()
    if sum(n << (23 - i) for i, n in enumerate(counts)) != 1 << 23:
        raise ValueError("无效码表")
    stream = bitarray(endian="little")
    stream.frombytes(data[symbols:])
    del stream[payload_bits - symbols * 8 :]
    values = canonical_decode(
        stream, counts, np.argsort(lengths, kind="stable").tolist()
    )
    v = np.fromiter(values, np.uint16, count=pixels)
    if next(values, None) is not None:
        raise ValueError("多余像素")
    return v


def frames(source, index, track, cancel):
    pixels = track["width"] * track["height"]
    for data, bits in payloads(source, index, track, cancel):
        yield decode(data, track["bits"], bits, pixels)


def payloads(source, index, track, cancel):
    cam = track["camera"]
    w, h, b = (track[k] for k in ("width", "height", "bits"))
    with source.open("rb") as f, index.open() as csvfile:
        n = 0
        for row in csv.DictReader(csvfile):
            if row.get("terminal") == "1":
                continue
            if cancel.is_set():
                raise InterruptedError("已暂停解压，压缩录像保留")
            bits = int(row["payload_bits"])
            if (
                not 0 < bits <= w * h * b
                or int(row["frame"]) != n
                or int(row["offset"]) != f.tell()
            ):
                raise ValueError(f"{cam} 帧 {n} 索引异常")
            size = (bits + 7) // 8
            data = f.read(size)
            if len(data) != size or zlib.crc32(data) != int(row["crc32"]):
                raise ValueError(f"{cam} 帧 {n} 校验失败")
            if n >= track["written"]:
                raise ValueError(f"{cam} 帧 {n} 索引异常")
            f.seek(-size % 4096, 1)
            n += 1
            yield data, bits
        if (
            n != track["written"]
            or f.tell() != track["stored_bytes"]
            or f.tell() != os.fstat(f.fileno()).st_size
        ):
            raise ValueError("RHC 数据不完整")


def restore(root, t, progress, cancel):
    cam = t["camera"]
    w, h, b = (t[k] for k in ("width", "height", "bits"))
    if cam not in RECORDING_PORTS or (w, h, b) not in (
        (1920, 1080, 10),
        (3840, 2160, 12),
    ):
        raise ValueError("未知通道或分辨率")
    path = root / (cam + ".raw")
    if path.is_symlink():
        raise ValueError("RAW 文件路径异常")
    if path.exists():
        if path.stat().st_size != t["written"] * w * h * b // 8:
            raise ValueError("本地 RAW 长度异常")
        return
    with tempfile.TemporaryDirectory(dir=root, prefix=".unpack-") as tmp:
        part = os.path.join(tmp, path.name)
        with open(part, "xb") as out:
            for n, data in enumerate(
                frames(root / (cam + ".rhc"), root / (cam + ".csv"), t, cancel)
            ):
                out.write(data)
                if n % 10 == 0:
                    progress(f"{cam.upper()} 无损解压 {n + 1}/{t['written']}")
            out.flush()
            os.fsync(out.fileno())
        os.link(part, path)
