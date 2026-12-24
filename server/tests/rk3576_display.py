"""Exercise one active, non-mirrored LXQt output. Requires xwd, #8 and all sensors."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

launcher = Path(__file__).resolve().parents[1] / 'rk3576.sh'


def sample():
    # Inspect only our preview window, never the desktop. XWD header is big-endian.
    data = subprocess.check_output(['xwd', '-silent', '-name', 'rawcam-display'], timeout=5)
    head = struct.unpack_from('>25I', data)
    start = head[0] + 12 * head[19]
    width, height = head[4:6]
    assert head[7] == 0 and head[11] == 32 and head[14:17] == (0xff0000, 0xff00, 0xff)
    def pixel(x, y):
        at = start + int(y*height)*head[12] + int(x*width)*4
        return tuple(data[at:at+3])
    return width, height, pixel


def main(output):
    with tempfile.TemporaryDirectory() as tmp, subprocess.Popen(
        [launcher], cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as proc:
        def command(line):
            print(line, file=proc.stdin, flush=True)
            row = json.loads(proc.stdout.readline())
            assert row['ok'], row
            return row

        def display(mode):
            return command(f'display {output} {mode}')

        try:
            assert json.loads(proc.stdout.readline())['ready']
            time.sleep(2)
            print('display invalid-output split', file=proc.stdin, flush=True)
            assert not json.loads(proc.stdout.readline())['ok']
            for mode, expected in [('csi0', [0]), ('csi1', [1]), ('csi3', [2]),
                                   ('pair', [0,1]), ('split', [0,1,2])]:
                assert display(mode)['layout'] == mode
                time.sleep(.35)
                before = display('status')
                time.sleep(2)
                after = display('status')
                rates = [(a-b)/2 for a,b in zip(after['uploads'], before['uploads'])]
                assert all(rates[i] > 10 if i in expected else rates[i] == 0 for i in range(3)), rates
                w,h,pixel = sample()
                centers = [(.5,.5)]
                if mode == 'pair':
                    centers = [(.25,.5),(.75,.5)] if w>=h else [(.5,.25),(.5,.75)]
                if mode == 'split':
                    dy = min(.25, 3*w/(32*h))
                    centers = [(5/6,.5-dy),(1/3,.5),(5/6,.5+dy)] if w>=h else [(.5,(i+.5)/3) for i in range(3)]
                levels = [pixel(*point) for point in centers]
                print(mode,w,h,rates,levels,flush=True)
                assert all(max(c)-min(c)<=1 for c in levels), levels
            for name in ('csi0','csi1','csi3'):
                row = command(f'status {name}')
                print(name, row['frames'],row['fps'],row['gaps'],row['invalid'])
                assert not row['gaps'] and not row['invalid']
            command('stop csi1')
            time.sleep(1)
            before = display('status')
            time.sleep(.5)
            after = display('status')
            assert after['uploads'][1] == before['uploads'][1]
            assert all(after['uploads'][i] > before['uploads'][i] for i in [0,2])
            command('restart csi1')
            time.sleep(1)
            assert display('status')['uploads'][1] > after['uploads'][1]
            assert display('off')['layout'] == 'off'
            assert display('status')['layout'] == 'off'
            assert display('split')['layout'] == 'split'
            time.sleep(1)
            assert min(display('status')['uploads']) > 0
        finally:
            proc.stdin.close()
            proc.wait(timeout=15)
        assert proc.returncode == 0


if __name__ == '__main__':
    main(sys.argv[1])
