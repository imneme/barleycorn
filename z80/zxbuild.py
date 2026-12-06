#!/usr/bin/env python3
"""Build a Barley program into a Spectrum tape: a BASIC loader, the input, the
code. Code lives high.

The loader starts at line 20: CLEAR (one below the input: 32767 when it's at
8000h, lower when it has moved down): LOAD "" CODE: LOAD "" CODE: GO TO 10.
Line 10 puts the colours back as a 48K starts them (POKEs of ATTR_P 56,
MASK_P 0 and P_FLAG 0, read from a fresh 48K, and BORDER 7: INK and the like
would print their codes, which the transcript would see), then CLS, which
takes the loader's own words away, so a program starts on a clear screen as
it does in the interpreter and in C; then RANDOMIZE USR start: GO TO the
year. So RUN runs the program again without loading it (RUN's CLEAR keeps
RAMTOP), and from the same start: not the colours the last run left. The
last line, numbered with the year the tape was made, has as many statements
as the month's number (colons, which are empty statements, or a REM in
January), so a program that ends well leaves BASIC saying 0 OK, 2026:10; a
failure stops at line 10 (both Melissa's ideas). SOURCE_DATE_EPOCH, if it's
set, says when the tape was made, for a build that comes out the same. The
first CODE block is the input at 8000h (a length word, then the text, so a
missing input is just a zero), the second is the program, assembled twice so
it sits flush under the UDGs at FF58h, with its slots just beneath it.

With several inputs, the tape runs the program on each in turn, as Melissa's
robots tape loaded each floor after the last was solved. The further inputs
follow the program on the tape, and line 10 goes on to line 30 instead of the
year: IF PEEK n THEN POKE n,PEEK n-1: LOAD "" CODE: GO TO 10, where n is a
byte in the program (bly_inputs_left) that line 20 sets to how many follow.
RUN keeps it, so RUN runs the program again on the input it has, and the tape
carries on from there. Every input goes to the same place, room made for the
largest. A tape with one input is as it always was.
"""
import argparse
import datetime
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..'))
import z80gen                                          # noqa: E402
import paths                                           # noqa: E402

SJASM = paths.SJASMPLUS
TOP = 0xFF58                                           # the UDGs start here, and stay
WINDOW = 0xC000                                        # a program with banked arrays ends here: above is a 128's
                                                       # window onto its banks (bank.asm)
FRAMES_TOP = 0xFDFD                                    # with a frame: its vector's jump, then its table to FF00h
INPUT = 0x8000
STACKROOM = 1024
ARENA_MIN = 512                                        # the least arena worth running with
LOWEST = 0x6000                                        # BASIC's loader and stack live below this


def assemble(src):
    with tempfile.TemporaryDirectory() as d:
        a, b, s = (os.path.join(d, n) for n in ('p.asm', 'p.bin', 'p.sym'))
        open(a, 'w').write(src)
        p = subprocess.run([paths.need(SJASM, 'sjasmplus', 'set SJASMPLUS (paths.py)'), '--nologo', f'--raw={b}', f'--sym={s}', a], capture_output=True, text=True)
        if p.returncode:
            raise SystemExit('sjasmplus: ' + '\n'.join(l for l in (p.stdout + p.stderr).splitlines() if 'rror' in l))
        sym = {}
        for line in open(s):
            m = re.match(r'(\S+):\s+EQU\s+0x([0-9A-Fa-f]+)', line)
            if m:
                sym[m.group(1)] = int(m.group(2), 16)
        return open(b, 'rb').read(), sym


def block(flag, data):
    body = bytes([flag]) + data
    x = 0
    for c in body:
        x ^= c
    body += bytes([x])
    return len(body).to_bytes(2, 'little') + body


def header(kind, name, length, p1, p2):
    return block(0, bytes([kind]) + name.ljust(10)[:10].encode() + length.to_bytes(2, 'little') +
                 p1.to_bytes(2, 'little') + p2.to_bytes(2, 'little'))


def number(n):
    """a BASIC number: its digits, then 0Eh and the five-byte small-integer form"""
    return str(n).encode() + bytes([0x0E, 0, 0, n & 0xFF, n >> 8, 0])


def made():
    """the year and month the tape is made: SOURCE_DATE_EPOCH's (UTC) if it's set, or today's"""
    t = os.environ.get('SOURCE_DATE_EPOCH')
    d = datetime.datetime.fromtimestamp(int(t), datetime.timezone.utc) if t else datetime.datetime.now()
    return d.year, d.month


AUTOSTART = 20                                          # the tape's: line 20 loads the code; RUN starts at 10


def loader(start, input_at=INPUT, when=None, more=0, left=0):
    """line 10 runs the program, line 20 loads it first, and line YEAR's last statement is the month's, for BASIC's
    0 OK report. more: how many inputs follow the program on the tape; line 30 loads each in turn (left: the byte
    that counts them)"""
    CLEAR, LOAD, CODE, CLS, RANDOMIZE, USR, REM, GOTO = 0xFD, 0xEF, 0xAF, 0xFB, 0xF9, 0xC0, 0xEA, 0xEC
    POKE, BORDER, IF, THEN, PEEK = 0xF4, 0xE7, 0xFA, 0xCB, 0xBE
    year, month = when or made()

    def line(n, body):
        return n.to_bytes(2, 'big') + len(body + b'\r').to_bytes(2, 'little') + body + b'\r'
    fresh = b':'.join([bytes([POKE]) + number(a) + b',' + number(v) for a, v in ((23693, 56), (23694, 0), (23697, 0))] +
                      [bytes([BORDER]) + number(7)])                # ATTR_P, MASK_P, P_FLAG: a fresh 48K's
    run = (fresh + b':' + bytes([CLS]) + b':' +                  # as a 48K starts, the loader's words away: the
           bytes([RANDOMIZE, USR]) + number(start) + b':' + bytes([GOTO]) + number(30 if more else year))
    load = (bytes([CLEAR]) + number(input_at - 1) + b':' + bytes([LOAD]) + b'""' + bytes([CODE]) + b':' +
            bytes([LOAD]) + b'""' + bytes([CODE]) + b':' +
            (bytes([POKE]) + number(left) + b',' + number(more) + b':' if more else b'') + bytes([GOTO]) + number(10))
    date = b':' * (month - 1) if month > 1 else bytes([REM])                      # a line can't be empty: January's REM
    nxt = (bytes([IF, PEEK]) + number(left) + bytes([THEN, POKE]) + number(left) + b',' + bytes([PEEK]) + number(left)
           + b'-' + number(1) + b':' + bytes([LOAD]) + b'""' + bytes([CODE]) + b':' + bytes([GOTO]) + number(10))
    return line(10, run) + line(AUTOSTART, load) + (line(30, nxt) if more else b'') + line(year, date)


class TooBig(SystemExit):
    """a program, its slots and its input don't fit under the UDGs (a SystemExit, as it always was, for bly)"""


def build(src, text=b'', markers=True, unchecked=False, more=(), inline=True, terse=False, arena=0):
    """the tape, and what's where. more: further inputs, each run in turn after the first. arena: the bytes the
    program needs in its arena while it runs, which the build can't know (0: ARENA_MIN); the input moves down into
    contended RAM to leave them. A program that doesn't fit with its one-return functions worked out in place is
    built again with them called (info['inline'] says which); only if it doesn't fit either way is it too big"""
    if inline:
        try:
            return build_one(src, text, markers, unchecked, more, True, terse, arena)
        except TooBig:
            pass
    return build_one(src, text, markers, unchecked, more, False, terse, arena)


def build_one(src, text, markers, unchecked, more, inline, terse=False, arena=0):
    asm1 = z80gen.compile_program(src, 'zx48', org=0x8000, bss_at=0, markers=markers, unchecked=unchecked,
                                  inline=inline, terse=terse) + '\nbly_input_at equ 8000h\n'
    code1, sym1 = assemble(asm1)
    size = sym1['bly_code_end'] - 0x8000
    bss = sym1['bly_bss_end'] - sym1['bly_bss']
    if 'bly_bank_init' in sym1 and 'zxr_isr' in sym1:
        raise TooBig("banked arrays and frame do don't go together yet: frame's table is at the top of memory, "
                     "in the window the banks are paged into")
    org = (WINDOW if 'bly_bank_init' in sym1 else FRAMES_TOP if 'zxr_isr' in sym1 else TOP) - size
    bss_at = org - bss
    # the input goes at 8000h when it fits up there; otherwise lower, into contended RAM, which a text read once in
    # order minds least (DESIGN.md section 6). The arena keeps at least ARENA_MIN between it and the stack, or the
    # arena asked for (--arena), which moves the input down as far as LOWEST to leave it.
    input_at = INPUT
    room = lambda t: len(t) + 4 * (t.count(b'\n') + 1)    # the text and its line table: a str (4 bytes) a line
    big = max([text] + list(more), key=room)              # every input goes to the same place: room for the largest
    need = max(ARENA_MIN, arena) + 4 * (big.count(b'\n') + 1)
    if input_at + 2 + len(big) > bss_at - STACKROOM - need:
        input_at = bss_at - STACKROOM - need - 2 - len(big)
    if input_at < LOWEST:
        raise TooBig(f'too big for a 48K: code {size}, slots {bss}, input {len(text)}, stack {STACKROOM}' +
                     (f', arena {arena}' if arena > ARENA_MIN else ''))
    code, sym = assemble(z80gen.compile_program(src, 'zx48', org=org, bss_at=bss_at, markers=markers,
                                                unchecked=unchecked, inline=inline, terse=terse) +
                         f'\nbly_input_at equ {input_at}\n')
    size2 = sym['bly_code_end'] - org
    if size2 != size:                                  # a fragment whose size depends on where it lands (an align, say)
        raise SystemExit(f'the code is {size} bytes at 8000h but {size2} at {org:04X}h: the two passes must agree')
    code = code[:size]
    prog = loader(org, input_at, more=len(more), left=sym['bly_inputs_left'])
    tap = header(0, 'barley', len(prog), AUTOSTART, len(prog)) + block(0xFF, prog)
    inp = len(text).to_bytes(2, 'little') + text
    tap += header(3, 'input', len(inp), input_at, 32768) + block(0xFF, inp)
    tap += header(3, 'program', len(code), org, 32768) + block(0xFF, code)
    for k, t in enumerate(more, 2):                    # the rest, each loaded when the run before it has ended
        inp = len(t).to_bytes(2, 'little') + t
        tap += header(3, f'input {k}', len(inp), input_at, 32768) + block(0xFF, inp)
    return tap, {'org': org, 'code': size, 'slots': bss, 'arena': bss_at - STACKROOM - (input_at + 2 + len(big)),
                 'input_at': input_at, 'sym': sym, 'inline': inline, 'terse': terse}


def main(argv):
    ap = argparse.ArgumentParser(prog='zxbuild.py', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('program', metavar='PROGRAM.bly', help='the program')
    ap.add_argument('input', metavar='INPUT', nargs='*',
                    help='its input, as a block on the tape; several, and the tape runs it on each in turn')
    ap.add_argument('-o', dest='out', metavar='OUT.tap', help='the tape (default: PROGRAM.tap beside the program)')
    ap.add_argument('--plain', action='store_true',
                    help='without the transcript markers around text printed at a place: for a real Spectrum, '
                         'which needs no transcript (faster: about 1,900 T-states a piece)')
    ap.add_argument('--unchecked', action='store_true',
                    help='8- and 16-bit indexes go unchecked: only for a program already proven with them checked')
    ap.add_argument('--terse', action='store_true', help='every failure stops the program at once with no words (48K: C Nonsense in BASIC; CP/M: ?)')
    ap.add_argument('--arena', type=int, default=0, metavar='BYTES',
                    help='leave at least BYTES for the arena (lists, grids, maps...), moving the input down below '
                         '8000h, into contended RAM, as far as 6000h, to make room: for a program that says arena full')
    a = ap.parse_args(argv)
    try:
        src = open(a.program).read()
        texts = [open(f, 'rb').read() for f in a.input]
        z80gen.B.EMBED_DIR = os.path.dirname(os.path.abspath(a.program))     # embed's files are beside it
    except OSError as err:
        sys.exit(f'zxbuild.py: {err.filename}: {err.strerror}')
    try:
        tap, info = build(src, texts[0] if texts else b'', markers=not a.plain, unchecked=a.unchecked,
                          more=texts[1:], terse=a.terse, arena=a.arena)
    except z80gen.B.BarleyError as err:
        print(err)                                     # the checker's words, as the interpreter prints them
        sys.exit(1)
    except (z80gen.GenError, ValueError) as err:
        print(f'Z80: {err}')
        sys.exit(2)
    open(a.out or os.path.splitext(a.program)[0] + '.tap', 'wb').write(tap)
    print(f"code {info['code']} bytes at {info['org']:04X}h, slots {info['slots']} bytes, input at {info['input_at']:04X}h, "
          f"arena {info['arena']} bytes free" + ("" if info['inline'] else
                                                 " (one-return functions called rather than worked out in place, to fit)"))

if __name__ == '__main__':
    main(sys.argv[1:])
