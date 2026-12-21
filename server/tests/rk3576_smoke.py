"""Run from server/tests on the #8 board. Requires all three cameras, no other users."""
import json
from pathlib import Path
import subprocess
import tempfile
import time

launcher = Path(__file__).resolve().parents[1] / "rk3576.sh"
cameras = ["j6", "j7", "j8"]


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
            run(proc, "stop j7", ["j7"])
            time.sleep(1)
            middle = run(proc, "status all", cameras)
            assert middle["j7"]["state"] == "stopped"
            for name in ["j6", "j8"]:
                assert middle[name]["frames"] > first[name]["frames"]
            run(proc, "restart j7", ["j7"])
            time.sleep(2)
            snaps = run(proc, "snap all", cameras)
            for name, row in snaps.items():
                size = 3840 * 2160 if name == "j7" else 1920 * 1080
                assert (Path(path) / row["file"]).stat().st_size == 2 * size
            time.sleep(2)
            final = run(proc, "status all", cameras)
            for name, row in final.items():
                assert row["sequence"] > snaps[name]["sequence"], row
                assert row["fps"] > 0 and row["invalid"] == row["gaps"] == 0, row
                if name in ("j6", "j8"):
                    assert row["target_fps"] == 120 and 115 < row["fps"] < 125, row
                print(name, row["frames"], row["fps"], "fps")
        finally:
            proc.stdin.close()
            proc.wait(timeout=15)
        assert proc.returncode == 0


if __name__ == "__main__":
    main()
