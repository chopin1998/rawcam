"""Finalized recordings on the trusted LAN service, TCP 5600."""

import ctypes
import fcntl
import json
import os
import re
import stat
import zlib
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "captures" / "recordings"
ID = r"[0-9]{10}-[a-zA-Z0-9]{6}"
FILE = r"(?:meta\.json|(?:j[678]|csi[013])\.(?:csv|raw|rhc))"
CHUNK = 2 * 1024**2


def artifacts(session):
    if not re.fullmatch(ID, session) or ROOT.is_symlink():
        raise ValueError("Invalid session")
    path = ROOT / session
    if path.is_symlink() or not path.is_dir():
        raise ValueError("No recording")
    return path


def metadata(session):
    meta = artifacts(session) / "meta.json"
    if meta.is_symlink() or not meta.is_file() or meta.stat().st_size > 16384:
        raise ValueError("Not finalized")
    item = json.loads(meta.read_bytes())
    if item["id"] != session or item["state"] not in ("ready", "error"):
        raise ValueError("Invalid recording")
    return item


@lru_cache(maxsize=1)
def zstd():
    lib = ctypes.CDLL("libzstd.so.1")
    lib.ZSTD_compress.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_int,
    ]
    lib.ZSTD_compress.restype = ctypes.c_size_t
    return lib


def compress(data):
    # A block that cannot shrink is sent verbatim. No scratch files on SSD.
    out = ctypes.create_string_buffer(len(data))
    size = zstd().ZSTD_compress(out, len(data), data, len(data), 1)
    return out.raw[:size] if size < len(data) else data


def lock_session(session, exclusive=False):
    path = artifacts(session)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, op | fcntl.LOCK_NB)
        metadata(session)
        return fd
    except BaseException:
        os.close(fd)
        raise


def delete_session(session):
    try:
        fd = lock_session(session, True)
    except BlockingIOError as exc:
        raise ValueError("录像正在下载或删除") from exc
    try:
        path = artifacts(session)
        item = metadata(session)
        expected = {"meta.json"}
        for t in item["tracks"]:
            expected.update(t["camera"] + ext for ext in (".csv", ".rhc" if item.get("storage") == "rhc1" else ".raw"))
        entries = set(os.listdir(fd))
        if entries != expected or any(
            not re.fullmatch(FILE, name)
            or not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
            for name in entries
        ):
            raise ValueError("目录内容异常，取消删除")
        # Unpublish atomically. Never recurse into directories or follow links.
        hidden = ROOT / (".deleting-" + session)
        if hidden.exists():
            raise ValueError("存在未完成的删除任务")
        path.rename(hidden)
        for name in entries:
            os.unlink(name, dir_fd=fd)
        hidden.rmdir()
    finally:
        os.close(fd)


class Archive:
    """Hold a shared lock across all file chunks until the client disconnects."""

    def __init__(self):
        self.session = self.fd = None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = self.session = None

    def request(self, cmd):
        if cmd == "record list":
            names = (
                sorted(
                    (p.name for p in ROOT.iterdir() if re.fullmatch(ID, p.name)),
                    reverse=True,
                )
                if ROOT.is_dir()
                else []
            )
            sessions = []
            for name in names:
                try:
                    sessions.append(metadata(name))
                except (OSError, KeyError, ValueError):
                    continue
            return {"ok": True}, json.dumps(sessions).encode()
        delete = re.fullmatch(rf"record delete ({ID})", cmd)
        if delete:
            delete_session(delete[1])
            return {"ok": True, "deleted": delete[1]}, b""
        match = re.fullmatch(rf"record (z?get) ({ID}) ({FILE}) ([0-9]{{1,16}})", cmd)
        if not match:
            raise ValueError("Invalid recording request")
        op, session, name, offset = match.groups()
        if session != self.session:
            self.close()
            self.fd = lock_session(session)
            self.session = session
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=self.fd), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or int(offset) > info.st_size:
                raise ValueError("Bad file or offset")
            f.seek(int(offset))
            data = f.read(CHUNK)
        header = {"ok": True, "size": info.st_size}
        if op == "zget" and data:
            packed = compress(data)
            header.update(
                encoding="zstd" if len(packed) < len(data) else "raw",
                plain=len(data),
                crc32=zlib.crc32(data),
            )
            data = packed
        return header, data
