"""User-assigned names for the physical RK3576 camera ports."""

import json
import os
import tempfile
from pathlib import Path
from threading import Lock


PATH = Path(__file__).resolve().with_name("port-names.tsv")
PORTS = ("csi0", "csi1", "csi3")
LOCK = Lock()


def names():
    try:
        with PATH.open(encoding="utf-8") as stream:
            return dict(line.rstrip("\n").split("\t", 1) for line in stream)
    except FileNotFoundError:
        try:
            return json.loads(PATH.with_suffix(".json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}


def write(values):
    fd, temporary = tempfile.mkstemp(dir=PATH.parent, prefix=".port-names-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            for port, name in values.items():
                stream.write(f"{port}\t{name}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, PATH)
    finally:
        Path(temporary).unlink(missing_ok=True)


def migrate():
    with LOCK:
        values = names()
        changed = not PATH.exists() and PATH.with_suffix(".json").exists()
        for old, port in zip(("j6", "j7", "j8"), PORTS):
            if old in values:
                values.setdefault(port, values.pop(old))
                changed = True
        if changed:
            write(values)


def save(changes):
    if not isinstance(changes, dict) or not changes or not changes.keys() <= set(PORTS):
        raise ValueError("请选择有效的相机通道")
    normalized = {}
    for port, name in changes.items():
        if (
            not isinstance(name, str)
            or len(name) > 32
            or (name and not name.isprintable())
        ):
            raise ValueError("昵称最多 32 个字符，不能包含控制字符")
        normalized[port] = name.strip()
    with LOCK:
        values = names()
        for port, name in normalized.items():
            if name:
                values[port] = name
            else:
                values.pop(port, None)
        write(values)
    return values
