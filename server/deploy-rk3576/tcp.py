"""RK3576 trusted LAN endpoints. One subscription per video connection."""
import json
from pathlib import Path
import re
import socketserver
import struct
import subprocess
import threading

from viewer import request
import port_names

BASE = Path(__file__).resolve().parent
ALLOWED = {"127.0.0.1"}
if (BASE / "tcp.allow").exists():
    ALLOWED.update((BASE / "tcp.allow").read_text().split())


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

    def verify_request(self, sock, address):
        return address[0] in ALLOWED


def push(sock, cmd):
    match = re.fullmatch(r"(raw|raw8|view|hevc) (csi[013])(?: (\d{3,4}) (\d{3,5})| (\d{1,4})-(\d{1,4}))?", cmd)
    if not match:
        return
    mode, camera, height, rate, low, high = match.groups()
    if (mode == "hevc") != bool(height) or (mode == "view") != bool(low):
        return
    args = [camera, mode, height or ("540" if low else "0"),
            rate or "1400", low or "0", high or "0"]
    sock.settimeout(None)
    fd = sock.fileno()
    subprocess.run([BASE / "bin/rawcam-stream", str(fd), *args],
                   pass_fds=(fd,), stdout=subprocess.DEVNULL, check=True)


class Handler(socketserver.StreamRequestHandler):
    timeout = 30
    disable_nagle_algorithm = True

    def handle(self):
        from recordings import Archive
        self.archive = Archive()
        port = self.server.server_address[1]
        try:
            while line := self.rfile.readline(2048 if port == 5600 else 256):
                if not line.endswith(b"\n"):
                    return
                cmd = json.loads(line)["cmd"]
                if not isinstance(cmd, str):
                    return
                if port == 5601:
                    push(self.connection, cmd)
                    return
                legacy = cmd == "snap"
                if legacy:
                    from imx585 import resolve_camera
                    try:
                        cmd = "raw " + resolve_camera(request)["camera"]
                    except RuntimeError:
                        self.wfile.write(b"ERR snapshot failed\n")
                        return
                if cmd.startswith(("raw ", "shot ")) != (port == 5602) or cmd.startswith("view "):
                    return
                try:
                    if cmd == "record list" or cmd.startswith(("record get ", "record zget ", "record delete ")):
                        meta, data = self.archive.request(cmd)
                    elif cmd == "port names":
                        meta, data = {"ok": True, "port_names": port_names.names()}, b""
                    elif cmd.startswith("port names "):
                        changes = json.loads(cmd.removeprefix("port names "))
                        meta, data = {"ok": True, "port_names": port_names.save(changes)}, b""
                    else:
                        meta, data = request(cmd)
                        if cmd == "status all" and meta.get("ok"):
                            meta["port_names"] = port_names.names()
                    if data and not cmd.startswith("record "):
                        meta["codec"] = "u16le"
                except Exception as exc:
                    meta, data = {"ok": False, "error": str(exc)}, b""
                if legacy:
                    if not data:
                        self.wfile.write(b"ERR snapshot failed\n")
                        return
                    self.wfile.write(struct.pack("<4sHHIIIIIIQQIIHHHH", b"RAWC", 1, 4, 1,
                        3840, 2160, 7680, len(data), 0, meta["sequence"], meta["timestamp_ns"],
                        0, 0, 12, 0, 0, 0))
                else:
                    meta["bytes"] = len(data)
                    self.wfile.write(json.dumps(meta).encode()+b"\n")
                if data:
                    self.wfile.write(data)
                if port == 5602:
                    return
        except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError):
            return


    def finish(self):
        if hasattr(self, "archive"):
            self.archive.close()
        super().finish()


if __name__ == "__main__":
    port_names.migrate()
    servers = [Server(("", port), Handler) for port in (5600, 5601, 5602)]
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    servers[0].serve_forever()
