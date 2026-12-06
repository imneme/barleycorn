#!/usr/bin/env python3
"""--arena: a program whose arena need the build can't know asks for it, and the input moves down below 8000h
(into contended RAM, as far as 6000h) to leave it. Checked on the 48K, through bly zx, with a big input of our own:
without --arena the program says arena full; with it, it runs; asking for more than a 48K has is too big; and asking
for nothing builds the same tape as before, byte for byte. Fern (main), Sun 6 Dec 2026, at Melissa's question: "Is
there an option to shift things lower. It likes to start everything at 0x8000 but that leaves memory on the table."
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, '..', '..')
sys.path.insert(0, os.path.join(HERE, '..'))
import zxbuild                                  # noqa: E402

PROG = """func main()
  var n = lines().next().len
  var xs = list[word](6000)
  for i in 0..6000 do xs.push(word(i)) end
  print "ok "; n; " "; xs[5999]
end
"""
TEXT = (b'abcdefghij' * 2000) + b'\n'             # one line of 20,000 bytes: ours, nobody's puzzle


def zx(d, *opts):
    r = subprocess.run([sys.executable, os.path.join(ROOT, 'bly'), 'zx', os.path.join(d, 'p.bly'),
                        os.path.join(d, 'in.txt')] + list(opts), capture_output=True, text=True)
    return r.stdout + r.stderr


def main():
    bad = 0
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, 'p.bly'), 'w').write(PROG)
        open(os.path.join(d, 'in.txt'), 'wb').write(TEXT)
        _, plain = zxbuild.build(PROG, TEXT)
        tap1, asked = zxbuild.build(PROG, TEXT, arena=13000)
        # an input big enough that the least arena alone pushes it below 8000h: there, asking for nothing (or
        # for less than ARENA_MIN) must still leave ARENA_MIN, so the tape must be the default's, byte for byte
        big = TEXT[:-1] + b'x' * (plain['arena'] - zxbuild.ARENA_MIN // 2) + b'\n'
        tapd, deflt = zxbuild.build(PROG, big)
        tapz, _ = zxbuild.build(PROG, big, arena=0)
        tapl, _ = zxbuild.build(PROG, big, arena=zxbuild.ARENA_MIN - 100)
        checks = [
            ('without --arena the input sits at 8000h and the arena is too small for 6,000 words',
             plain['input_at'] == 0x8000 and plain['arena'] < 12000),
            ('--arena 13000 moves the input below 8000h and leaves at least 13,000 bytes',
             asked['input_at'] < 0x8000 and asked['arena'] >= 13000 and asked['input_at'] >= zxbuild.LOWEST),
            ('with an input the least arena pushes below 8000h, --arena 0 and --arena below ARENA_MIN build the '
             'default tape, byte for byte', deflt['input_at'] < 0x8000 and tapz == tapd and tapl == tapd),
        ]
        try:
            zxbuild.build(PROG, TEXT, arena=40000)
            checks.append(('--arena 40000 is too big for a 48K', False))
        except zxbuild.TooBig as e:
            checks.append(('--arena 40000 is too big for a 48K, and says the arena asked for',
                           'arena 40000' in str(e)))
        out0 = zx(d)
        out1 = zx(d, '--arena', '13000')
        checks += [('on the 48K, without --arena: arena full', 'arena full' in out0 and 'ok ' not in out0),
                   ('on the 48K, with --arena 13000: it runs, the input whole', 'ok 20000 5999' in out1)]
        for what, ok in checks:
            print(('ok    ' if ok else 'FAIL  ') + what)
            bad += not ok
        if bad:
            print('--- without:\n' + out0 + '--- with:\n' + out1)
    print('arena_check:', 'all passed' if not bad else f'{bad} failed')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
