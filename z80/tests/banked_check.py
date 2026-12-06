#!/usr/bin/env python3
"""Banked arrays on a 128 (DESIGN.md, "Banked arrays"; z80/lib/bank.asm). A program whose banked arrays fill the
whole 64K (banks 1, 3, 4 and 6) runs on omse-ai's Spectrum 128, from Tape Loader, after its banks have been filled
with junk: it must print what the interpreter prints (so every element is where it belongs and starts at zero),
end with 0 OK, and leave the UDGs where BASIC keeps them. The same tape on a 48K must say it needs a 128. The
layout must end the code at C000h, the window. 64K plus one byte is too big; banked arrays with frame do are
refused. Then bank.asm and bly_exit broken on purpose, one way at a time (a copy of lib/; lib/ is never touched),
and each must be caught. Speccy-Zone Fern, Sun 6 Dec 2026, for the gallery's 79 x 79 Meshy Map. Run it with
omse-ai's Python ($OMSE_AI_PYTHON).
"""
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, '..', '..')
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, ROOT)
import paths                                    # noqa: E402
paths.omse_ai()
from speccy import Speccy                       # noqa: E402
import link                                     # noqa: E402
import transcript                               # noqa: E402
import z80gen                                   # noqa: E402
import zxbuild                                  # noqa: E402

FULL = """var big: word[32000] banked
var tail: byte[1000] banked
var z: byte[536] banked
func main()
  for i in 0..big.len do big[i] = word(i) * 2 + word(i / 1000) end
  for i in 0..tail.len do tail[i] = byte(255 - i % 256) end
  var s: long = 0
  for i in rev(0..big.len) do s += long(big[i]) end
  var u: long = 0
  for i in 0..tail.len do u += long(tail[i]) end
  var zs: long = 0
  for i in 0..z.len do zs += long(z[i]) end
  print s; " "; u; " "; zs
  print big[0]; " "; big[8191]; " "; big[8192]; " "; big[16384]; " "; big[24576]; " "; big[31999]
  print tail[0]; " "; tail[999]; " "; z[0]; " "; z[535]
end
"""
UDG_HOME = 0xFF58                               # where BASIC keeps the UDGs
MUTANTS = [                                     # (file, the text, what it becomes, what that breaks)
    ('bank.asm', '.map:   db 1, 3, 4, 6', '.map:   db 1, 3, 4, 1', 'the fourth piece in the first bank'),
    ('bank.asm', 'add hl,hl                   ; a 2-byte element: twice the index', 'nop',
     'a 2-byte element at its index, not twice it'),
    ('bank.asm', '        ld bc,7FFDh\n        out (c),a\n        ret\n.map', '        ld bc,7FFDh\n        nop\n        nop\n'
     '        ret\n.map', 'BANKM changed, the bank never paged'),
    ('bank.asm', '        cp e\n        ret z                       ; already in the window',
     '        cp a\n        ret z                       ; already in the window', 'every bank taken as already there'),
    ('bank.asm', '        ld (hl),0\n        ldir\n', '        ld (hl),0\n        nop\n        nop\n',
     'the banks not zeroed'),
    ('plat_zx.asm', '        ld (5C7Bh),hl\n.home:', '        nop\n        nop\n        nop\n.home:',
     'the UDGs left below the window at the end'),
]


def interp(src):
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, 'p.bly'), 'w').write(src)
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'bly'), 'run', os.path.join(d, 'p.bly')],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r.stdout


def run128(tap):
    """the tape on a 128 from Tape Loader, its spare banks full of junk first: (what it printed, BASIC's report
    code from ERR_NR, the UDG pointer after)"""
    zx = Speccy(model=128)
    for n in (1, 3, 4, 6):
        ctypes.memset(zx.lib.zx_bank(zx.z, n), 0xA5, 16384)
    zx.insert_tape(tap)
    zx.hold('ENTER', 3)                         # Tape Loader
    zx.run(50)
    for _ in range(3000):                       # the tape read, then a whole second in the editor ROM (zxrun --128)
        if done128(zx):
            break
    return transcript.answer(zx.printed()), zx.peek(0x5C3A), zx.peek16(0x5C7B)


def done128(zx):
    for _ in range(50):
        zx.run(1)
        if zx.lib.zx_paging(zx.z) & 0x10:
            return False
    return True


def main():
    bad = 0
    checks = []
    want = interp(FULL)
    tap, info = zxbuild.build(FULL)
    checks.append(('the code ends at C000h, the window, with the banked arrays in no slot',
                   info['org'] + info['code'] == zxbuild.WINDOW and info['slots'] < 200))
    got, err, udg = run128(tap)
    checks.append(('on a 128, after junk in its banks: what the interpreter prints, 0 OK, the UDGs back',
                   got == want and err == 0xFF and udg == UDG_HOME))
    with tempfile.TemporaryDirectory() as d:
        t = os.path.join(d, 'p.tap')
        open(t, 'wb').write(tap)
        r = subprocess.run([sys.executable, os.path.join(HERE, '..', 'zxrun.py'), t], capture_output=True, text=True)
        checks.append(('on a 48K: banked arrays need a 128, as a failure',
                       r.stdout == 'banked arrays need a 128 at line 1\n' and r.returncode == 1))
    try:
        zxbuild.build('var w: word[32768] banked\nvar b: byte[1] banked\nfunc main()\n  print w.len\nend\n')
        checks.append(('64K and one byte is too big', False))
    except z80gen.GenError as e:
        checks.append(('64K and one byte is too big, and says how much', '65537 bytes' in str(e)))
    try:
        zxbuild.build('var w: word[10] banked\nframe do\n  w[1] = 2\nend\nfunc main()\n  frames(true)\n  w[0] = 1\nend\n')
        checks.append(('banked arrays and frame do are refused', False))
    except zxbuild.TooBig as e:
        checks.append(('banked arrays and frame do are refused, saying why', 'frame' in str(e)))
    real = link.gather
    base_ok = all(ok for _, ok in checks)
    for f, a, b, what in MUTANTS if base_ok else []:    # a mutant only means something if the real one passes
        with tempfile.TemporaryDirectory() as d:
            lib = os.path.join(d, 'lib')
            shutil.copytree(link.LIB, lib)
            path = os.path.join(lib, f)
            text = open(path).read()
            assert text.count(a) == 1, f'the mutant "{what}" no longer applies'
            open(path, 'w').write(text.replace(a, b))
            z80gen.gather = lambda symbols, target, lib=lib: real(symbols, target, lib=lib)
            try:
                mtap, _ = zxbuild.build(FULL)
                mgot, merr, mudg = run128(mtap)
                caught = not (mgot == want and merr == 0xFF and mudg == UDG_HOME)
            except (SystemExit, Exception):
                caught = True
            finally:
                z80gen.gather = real
        checks.append((f'mutant caught: {what}', caught))
    if not base_ok:
        checks.append(('the mutants (not run: the real library failed first)', False))
    for what, ok in checks:
        print(('ok    ' if ok else 'FAIL  ') + what)
        bad += not ok
    if bad:
        print('--- the interpreter:\n' + want + '--- the 128:\n' + got)
    print('banked_check:', 'all passed' if not bad else f'{bad} failed')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
