from port_names import PORTS
import json, os, signal, socket, subprocess, time
from pathlib import Path

stopping = False
def stop(*args):
    global stopping
    stopping = True

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
path = Path(os.environ["RUNTIME_DIRECTORY"]) / "control"
path.unlink(missing_ok=True)
server = socket.socket(socket.AF_UNIX)
server.bind(str(path))
server.listen(8)
server.settimeout(.4)
proc = subprocess.Popen([Path(__file__).with_name("rk3576.sh")],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
def ask(cmd):
    proc.stdin.write(cmd.encode("ascii")+b"\n")
    proc.stdin.flush()
    count = 3 if cmd in ("status all", "snap all") else 1
    return [json.loads(proc.stdout.readline()) for _ in range(count)]

rows = []
try:
    if not json.loads(proc.stdout.readline())["ready"]:
        raise RuntimeError("startup failed")
    for attempt in range(12):
        if stopping:
            break
        time.sleep(1)
        rows = ask("status all")
        if any(r.get("frames") for r in rows) and all(r.get("frames") or r.get("model") == "offline" for r in rows):
            break
        for row in rows:
            if not row["ok"]:
                ask("restart "+row["camera"])
    if not any(r.get("frames") for r in rows):
        raise RuntimeError("no active cameras")
    with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as notify:
        notify.sendto(b"READY=1",os.environ["NOTIFY_SOCKET"])
    while not stopping and proc.poll() is None:
        try:
            conn,_ = server.accept()
        except TimeoutError:
            continue
        with conn:
            conn.settimeout(2)
            try:
                data = conn.makefile("rb").readline(160)
                words = data.decode("ascii").split()
                cmd = " ".join(words)
                valid = (data.endswith(b"\n") and b"\0" not in data and len(words) in (2,3)
                         and words[0] in ("display","status","snap","restart","stop","exposure","gain")
                         and ((words[0] in ("status","snap")) == (len(words)==2) or words[0] in ("restart","stop")))
                binary = (len(words) in (2,3) and words[1] in PORTS
                          and (words[0],len(words)) in (("view",3),("raw",2),("collect",2))
                          and data.endswith(b"\n") and b"\0" not in data)
                body = b""
                if words[:1] == ["record"] and data.endswith(b"\n") and b"\0" not in data:
                    valid = True
                if valid or binary or (len(words)==3 and words[0] in ("still","shot-display") and words[1] in PORTS):
                    reply = ask(cmd)
                    if binary and reply[0].get("ok") and not reply[0].get("pending"):
                        size = reply[0]["bytes"]
                        if not 0 < size <= 3840*2160*2:
                            raise RuntimeError("invalid frame length")
                        body = proc.stdout.read(size)
                        if len(body) != size:
                            raise RuntimeError("short frame")
                else:
                    reply = [{"ok":False,"error":"invalid command"}]
                conn.sendall(json.dumps(reply).encode()+b"\n")
                if body:
                    conn.sendall(body)
            except (OSError,UnicodeDecodeError):
                if proc.poll() is not None:
                    break
finally:
    proc.stdin.close()
    proc.wait(timeout=50)
