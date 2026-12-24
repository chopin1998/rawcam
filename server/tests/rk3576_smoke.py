"""Run from server/tests on the #8 board. Requires all three cameras, no other users."""
import json
from pathlib import Path
import subprocess
import tempfile
import time

launcher = Path(__file__).resolve().parents[1] / "rk3576.sh"
cameras = ["csi0", "csi1", "csi3"]


def run(proc, command, ids):
    print(command, file=proc.stdin, flush=True)
    rows = {}
    for name in ids:
        row = json.loads(proc.stdout.readline())
        assert row["camera"] == name and row["ok"], row
        rows[name] = row
    return rows


def main():
    with tempfile.TemporaryDirectory() as path, subprocess.Popen(
        [launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=path
    ) as proc:
        try:
            assert json.loads(proc.stdout.readline())["ready"]
            time.sleep(2)
            first = run(proc, "status all", cameras)
            run(proc, "stop csi1", ["csi1"])
            time.sleep(1)
            middle = run(proc, "status all", cameras)
            assert middle["csi1"]["state"] == "stopped"
            for name in ["csi0", "csi3"]:
                assert middle[name]["frames"] > first[name]["frames"]
            run(proc, "restart csi1", ["csi1"])
            time.sleep(2)
            snaps = run(proc, "snap all", cameras)
            for name, row in snaps.items():
                size = 3840 * 2160 if name == "csi3" else 1920 * 1080
                assert (Path(path) / row["file"]).stat().st_size == 2 * size
            time.sleep(2)
            final = run(proc, "status all", cameras)
            for name, row in final.items():
                assert row["sequence"] > snaps[name]["sequence"], row
                assert row["fps"] > 0 and row["invalid"] == row["gaps"] == 0, row
                if name in ("csi0", "csi1"):
                    assert row["target_fps"] == 120 and 115 < row["fps"] < 125, row
                print(name, row["frames"], row["fps"], "fps")
        finally:
            proc.stdin.close()
            proc.wait(timeout=15)
        assert proc.returncode == 0


if __name__ == "__main__":
    main()
