#!/usr/bin/env python3
"""Barley, grown up: the reference interpreter, which is the language's
specification (see ../DESIGN.md).

It parses the whole program, types every expression (integer widths decide
where arithmetic wraps or traps), then walks the tree. Every check the
design promises for a checked build happens here, always: indices,
capacities, signed overflow, division by zero, missing keys. A failure
prints "what happened at line N", as a Spectrum would, and exits with
status 1.

The screen and sound draw with ../z80/zxgfx.py into a 64K memory that peek
and poke share (the ROM at 0000h, the screen at 4000h, the UDGs at FF58h).
What's typed at the keyboard comes on stdin: ask() reads its lines, and
key() and inkey() its keys, unless stdin is a terminal, where they find none.
Not here yet: mark/release.
"""

import os, sys, re, math
from collections import deque
import heapq


def article(t):
    """a type, with its article: a word, an int, an Item"""
    name = t if isinstance(t, str) else repr(t)
    return ('an ' if name[:1].lower() in 'aeiou' else 'a ') + name


# -- lines, and the files they're in ----------------------------------------------------------------------------
# A line is (file << 12) | the line in that file: file 0 is the program itself, so its lines read as they always
# have, and 1..15 are the files it includes, in the order they're first included. Every backend keeps a line in 16
# bits (the Z80's bly_line), so a file has at most 4,095 lines and a program includes at most 15 files.
LINE_BITS = 12
LINE_MASK = (1 << LINE_BITS) - 1
MAX_FILES = 15
FILES = [None]                                     # FILES[k]: (its path from the program's folder, its directory, its full path)


def ordered(t):
    """a type whose values can be compared and sorted: what a heap holds, what sort sorts, and what a record must be
    made of to be compared (containers and arrays aren't: the numbers me found a heap of lists crashing)"""
    return is_int(t) or t in (FLOAT, STR, POS, BOOL, BIT) or \
        isinstance(t, RecordT) and all(ordered(ft) for _, ft in t.fields)


def where(line):
    """a line, said as the messages say it: "line 12", or "line 12 of dice.bly" in an included file"""
    k, n = line >> LINE_BITS, line & LINE_MASK
    return f'line {n}' if k == 0 or k >= len(FILES) else f'line {n} of {FILES[k][0]}'


def file_dir(line):
    """the directory of the file a line is in, where its @embed and asm clauses look"""
    k = line >> LINE_BITS
    return FILES[k][1] if k else (EMBED_DIR or '.')


class BarleyError(Exception):
    def __init__(self, msg, line=None):
        super().__init__(msg)
        self.msg, self.line = msg, line

    def __str__(self):
        return f'{self.msg} at {where(self.line)}' if self.line else self.msg


# -- types -----------------------------------------------------------------------------------------------------

class Type:
    def __repr__(self):
        return self.name


class IntT(Type):
    def __init__(self, name, bits, signed):
        self.name, self.bits, self.signed = name, bits, signed
        self.lo = -(1 << (bits - 1)) if signed else 0
        self.hi = (1 << (bits - 1)) - 1 if signed else (1 << bits) - 1


BYTE, WORD, INT = IntT('byte', 8, False), IntT('word', 16, False), IntT('int', 16, True)
LONG, QUAD = IntT('long', 32, True), IntT('quad', 64, True)
DWORD = IntT('dword', 32, False)          # unsigned, as byte and word are: it wraps, for hashes and the like
INTS = {t.name: t for t in (BYTE, WORD, INT, LONG, QUAD, DWORD)}
WIDENS = {BYTE: (WORD, INT, LONG, DWORD, QUAD), WORD: (LONG, DWORD, QUAD), INT: (LONG, QUAD), LONG: (QUAD,),
          DWORD: (QUAD,)}


class Simple(Type):
    def __init__(self, name):
        self.name = name


BOOL, STR, VOID, LINES = Simple('bool'), Simple('str'), Simple('void'), Simple('lines')
FLOAT = Simple('float')                    # the machine's own: the ROM's 5-byte floats on a Spectrum
BIT = Simple('bit')                        # an element type only: reads as bool, packed 8 to a byte on the Z80
FLEX = Simple('integer constant')          # a literal (or s.int()) whose type comes from where it's used


class RecordT(Type):
    def __init__(self, name):
        self.name, self.fields, self.index = name, [], {}

    def set_fields(self, fields):
        self.fields = fields
        self.index = {f: i for i, (f, _) in enumerate(fields)}


POS = RecordT('pos')
POS.set_fields([('r', INT), ('c', INT)])


class Gen(Type):
    """array, list, queue, map, grid, range, iter: a kind and its type arguments"""

    def __init__(self, kind, *args, n=None):
        self.kind, self.args, self.n = kind, tuple(args), n
        self.name = f'{kind}[{", ".join(map(repr, args))}]' if kind != 'array' else f'{args[0]!r}[{"" if n is None else n}]'

    def __eq__(self, o):
        return isinstance(o, Gen) and o.kind == self.kind and o.args == self.args

    def __hash__(self):
        return hash((self.kind, self.args))


CONTAINERS = ('list', 'queue', 'map', 'grid')        # the generic kinds a program can make; heap and set come next


def widens(a, b):
    return a == b or b in WIDENS.get(a, ())


def is_int(t):
    return isinstance(t, IntT)


def wrap(v, t):
    m = 1 << t.bits
    v &= m - 1
    return v - m if t.signed and v > t.hi else v


def fit(v, t, line):
    """the result of arithmetic in type t: unsigned types wrap, signed types trap"""
    if t.lo <= v <= t.hi:
        return v
    if t.signed:
        raise BarleyError(f'{t.name} overflow', line)
    return wrap(v, t)


def zero(t):
    if is_int(t):
        return 0
    if t is BOOL or t is BIT:
        return False
    if t is FLOAT:
        return 0.0
    if t is STR:
        return b''
    if isinstance(t, RecordT):
        return tuple(zero(ft) for _, ft in t.fields)
    if isinstance(t, Gen) and t.kind == 'array':
        return [zero(t.args[0]) for _ in range(t.n)]
    return None


# -- lexer -----------------------------------------------------------------------------------------------------

KEYWORDS = {'const', 'var', 'func', 'record', 'end', 'if', 'then', 'elif', 'else', 'while', 'do', 'for', 'in',
            'break', 'continue', 'return', 'case', 'when', 'and', 'or', 'not', 'print', 'assert',
            'true', 'false', 'asm', 'stop'}
OPS = ['<<=', '>>=', '..', '**', '<<', '>>', '==', '!=', '<=', '>=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=',
       '+', '-', '*', '/', '%', '&', '|', '^', '~', '<', '>', '=', '(', ')', '[', ']', '{', '}', ',', ':', ';', '.', '#', '@']
CONTINUES = {'<<', '>>', '==', '!=', '<=', '>=', '+', '-', '*', '/', '%', '&', '|', '^', '~', '<', '>', '=',
             '..', 'and', 'or', 'not', '(', '[', '{', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='}
OPERAND_END = ('num', 'float', 'name', 'str', 'char')
ESCAPES = {'n': 10, 't': 9, 'r': 13, '0': 0, '\\': 92, "'": 39, '"': 34}


class Tok:
    def __init__(self, kind, val, line):
        self.kind, self.val, self.line = kind, val, line

    def __repr__(self):
        return f'{self.kind}:{self.val!r}'


def unescape(body, line):
    out, i = bytearray(), 0
    while i < len(body):
        ch = body[i]
        if ord(ch) > 126 or (ord(ch) < 32 and ch != '\t'):
            raise BarleyError(f'string literals are ASCII: U+{ord(ch):04X} needs an escape such as \\x{ord(ch):02X}', line)
        if ch != '\\':
            out.append(ord(ch))
            i += 1
            continue
        e = body[i + 1]
        if e == 'x':
            if not re.fullmatch(r'[0-9A-Fa-f]{2}', body[i + 2:i + 4]):
                raise BarleyError('\\x wants two hex digits after it, as \\x41', line)
            out.append(int(body[i + 2:i + 4], 16))
            i += 4
        elif e in ESCAPES:
            out.append(ESCAPES[e])
            i += 2
        else:
            raise BarleyError(f'unknown escape \\{e}', line)
    return bytes(out)


def lex(src, file=0):
    toks, line, depth, i = [], 1, 0, 0
    base = file << LINE_BITS                       # stamped on every token's line at the end
    opre = '|'.join(re.escape(o) for o in OPS)
    pat = re.compile(rf"""(?P<ws>[ \t\r]+) | (?P<comment>--[^\n]*) | (?P<nl>\n)
      | (?P<hex>(?:0x|\$)[0-9A-Fa-f]+) | (?P<bin>(?:0b|%)[01]+)
      | (?P<float>[0-9]+\.[0-9]+(?:[eE][-+]?[0-9]+)?|[0-9]+[eE][-+]?[0-9]+) | (?P<num>[0-9]+)
      | (?P<char>'(?:[^'\\]|\\x[0-9A-Fa-f]{{2}}|\\.)') | (?P<str>"(?:[^"\\\n]|\\.)*")
      | (?P<name>[A-Za-z_][A-Za-z_0-9]*) | (?P<op>{opre})""", re.X)
    while i < len(src):
        m = pat.match(src, i)
        if not m:
            raise BarleyError(f'unexpected character {src[i]!r}', base | line)
        kind, text = m.lastgroup, m.group()
        prev = toks[-1] if toks else None
        if kind == 'bin' and text.startswith('%') and prev and (prev.kind in OPERAND_END or prev.val in (')', ']')):
            kind, text = 'op', '%'                     # a % after an operand is the operator, not binary 0b...
            m = re.compile(r'%').match(src, i)
        i = m.end()
        if kind in ('ws', 'comment'):
            continue
        if kind == 'nl':
            if depth == 0 and toks and toks[-1].kind != 'nl' and toks[-1].val not in CONTINUES:
                toks.append(Tok('nl', '\n', line))
            line += 1
            if line > LINE_MASK:
                raise BarleyError(f'{"the program" if file == 0 else FILES[file][0]} has more than {LINE_MASK:,} '
                                  f'lines, as many as a line number can say: put some of it in a file of its own, '
                                  f'and include that')
            continue
        if kind == 'hex':
            toks.append(Tok('num', int(text[2:] if text.startswith('0x') else text[1:], 16), line))
        elif kind == 'bin':
            toks.append(Tok('num', int(text[2:] if text.startswith('0b') else text[1:], 2), line))
        elif kind == 'num':
            toks.append(Tok('num', int(text), line))
        elif kind == 'float':
            if math.isinf(float(text)):
                raise BarleyError(f"{text} doesn't fit in a float", base | line)
            toks.append(Tok('float', float(text), line))
        elif kind == 'char':
            b = unescape(text[1:-1], base | line)
            toks.append(Tok('char', b[0], line))
        elif kind == 'str':
            toks.append(Tok('str', unescape(text[1:-1], base | line), line))
        elif kind == 'name':
            toks.append(Tok('kw' if text in KEYWORDS else 'name', text, line))
        else:
            if text in '([{':
                depth += 1
            elif text in ')]}':
                depth -= 1
            toks.append(Tok('op', text, line))
    toks.append(Tok('nl', '\n', line))
    toks.append(Tok('eof', None, line))
    for t in toks:
        t.line |= base
    return toks


# -- syntax tree -------------------------------------------------------------------------------------------------

class N:
    """a node: k is its kind; the rest are fields. The checker adds ty (and cval for constants)."""

    def __init__(self, k, line, **kw):
        self.k, self.line, self.ty, self.cval = k, line, None, None
        self.__dict__.update(kw)

    def __repr__(self):
        return f'N({self.k}, {", ".join(f"{a}={b!r}" for a, b in self.__dict__.items() if a not in ("k", "line"))})'


GENERIC_KINDS = ('list', 'queue', 'map', 'grid', 'heap', 'set')
BLOCK_END = ('end', 'elif', 'else', 'when')


class Parser:
    def __init__(self, src, file=0):
        """file: 0 for the program itself (and FILES starts again), or an included file's number"""
        if file == 0:
            FILES[:] = [None]
        self.file = file
        self.toks, self.i = lex(src, file), 0

    @property
    def t(self):
        return self.toks[self.i]

    def peek(self, n=1):
        return self.toks[self.i + n]

    def at(self, val, kind=None):
        t = self.t
        return t.val == val and (kind is None or t.kind == kind) and t.kind != 'str'

    def next(self):
        t = self.t
        self.i += 1
        return t

    def expect(self, val):
        if not self.at(val):
            raise BarleyError(f'expected {val!r} but found {self.describe()}', self.t.line)
        return self.next()

    def describe(self):
        t = self.t
        return {'nl': 'the end of the line', 'eof': 'the end of the file'}.get(t.kind, repr(t.val))

    def name(self):
        if self.t.kind != 'name':
            raise BarleyError(f'expected a name but found {self.describe()}', self.t.line)
        return self.next().val

    def skip_nl(self):
        while self.t.kind == 'nl' or self.at(';', 'op'):
            self.next()

    def end_stmt(self):
        if self.t.kind == 'nl' or self.at(';', 'op'):
            self.next()
        elif not (self.t.kind == 'kw' and self.t.val in BLOCK_END) and self.t.kind != 'eof':
            raise BarleyError(f'expected the end of the statement but found {self.describe()}', self.t.line)

    # -- program
    def program(self):
        decls = []
        self.skip_nl()
        while self.t.kind != 'eof':
            line = self.t.line
            if self.at('const', 'kw'):
                self.next()
                name = self.name()
                ty = self.type_() if self.at(':') and self.next() else None
                self.expect('=')
                if self.at('@', 'op'):             # const F = @embed("font.fzx"): worked out as it's compiled
                    self.next()
                    at = self.name()
                    decls.append(N('const', line, name=name, tyx=ty, e=N('compile', line, name=at, args=self.args())))
                else:
                    decls.append(N('const', line, name=name, tyx=ty, e=self.expr()))
            elif self.at('var', 'kw'):
                decls.append(self.var())
            elif self.at('func', 'kw'):
                decls.append(self.func())
            elif self.at('record', 'kw'):
                decls.append(self.record())
            elif self.t.kind == 'name' and self.t.val == 'include' and self.peek().kind == 'str':
                self.next()
                decls += self.include(self.next().val.decode('latin-1'), line)
            elif self.t.kind == 'name' and self.t.val == 'frame' and self.peek().val == 'do':
                self.next()                         # frame do ... end: run every frame, in the interrupt (IM 2)
                self.expect('do')
                body = self.block()
                self.expect('end')
                decls.append(N('func', line, name='frame', params=[], retx=None, body=body, asm=None, frame=True))
            else:
                raise BarleyError(f'expected const, var, func, record, frame or include but found {self.describe()}',
                                  line)
            self.end_stmt()
            self.skip_nl()
        return decls

    def var(self):
        line = self.expect('var').line
        name = self.name()
        if name in GENERIC_KINDS:                       # map[0] would read as a container being made
            raise BarleyError(f'{name} names a container type ({name}[...](capacity)): call it something else', line)
        ty = None
        if self.at(':'):
            self.next()
            ty = self.type_()
        banked = False
        if ty is not None and self.at('banked', 'name'):      # a word only here, so banked stays a name elsewhere
            self.next()
            banked = True
        e = None
        if self.at('='):
            self.next()
            e = self.expr()
        return N('var', line, name=name, tyx=ty, e=e, banked=banked)

    def record(self):
        line = self.expect('record').line
        name = self.name()
        fields = []
        self.skip_nl()
        while not self.at('end', 'kw'):
            names = [self.name()]
            while self.at(','):
                self.next()
                names.append(self.name())
            self.expect(':')
            ty = self.type_()
            fields += [(n, ty) for n in names]
            self.skip_nl()
        self.expect('end')
        return N('record', line, name=name, fields=fields)

    def func(self):
        line = self.expect('func').line
        name = self.name()
        self.expect('(')
        params = []
        while not self.at(')'):
            pname = self.name()
            if pname in GENERIC_KINDS:
                raise BarleyError(f'{pname} names a container type ({pname}[...](capacity)): call it something else',
                                  line)
            self.expect(':')
            params.append((pname, self.type_()))
            if not self.at(')'):
                self.expect(',')
        self.expect(')')
        ret = None
        if self.at(':'):
            self.next()
            ret = self.type_()
        body = self.block(BLOCK_END + ('asm',))            # a body ends at its asm clause, if it has one
        asm = asm_line = None
        if self.at('asm', 'kw'):
            asm_line = self.next().line
            if self.t.kind != 'str':
                raise BarleyError('asm takes a file name in quotes', self.t.line)
            asm = self.next().val.decode()
            self.skip_nl()
        end_line = self.expect('end').line                 # where a function with a result ends without one
        return N('func', line, name=name, params=params, retx=ret, body=body, asm=asm, asm_line=asm_line,
                 end_line=end_line)

    def include(self, name, line):
        """include "name": the file's declarations, here, the first time it's included (and nothing after, which
        also ends a file that includes itself); its path is beside the file that includes it"""
        full = os.path.normpath(os.path.join(file_dir(line), name))
        if any(f[2] == full for f in FILES[1:]):
            return []
        if len(FILES) > MAX_FILES:
            raise BarleyError(f'a program can include at most {MAX_FILES} files, as many as a line number can say',
                              line)
        try:
            src = open(full).read()
        except OSError:
            raise BarleyError(f'{name} isn\'t there: include looks beside the file that includes it', line)
        shown = os.path.relpath(full, EMBED_DIR or '.')       # as the program's own folder sees it, nested or not
        FILES.append((shown, os.path.dirname(full), full))
        return Parser(src, len(FILES) - 1).program()

    def type_(self):
        line = self.t.line
        name = self.name()
        if name in GENERIC_KINDS:
            self.expect('[')
            args = [self.type_()]
            while self.at(','):
                self.next()
                args.append(self.type_())
            self.expect(']')
            return ('gen', name, args, line)
        if self.at('['):
            self.next()
            if self.at(']'):
                self.next()
                return ('array', ('name', name, line), None, line)
            size = self.expr()
            self.expect(']')
            return ('array', ('name', name, line), size, line)
        return ('name', name, line)

    # -- statements
    def block(self, ends=BLOCK_END):
        stmts = []
        self.skip_nl()
        while not (self.t.kind == 'kw' and self.t.val in ends):
            if self.t.kind == 'eof':
                raise BarleyError('the file ended inside a block: is an end missing?', self.t.line)
            stmts.append(self.stmt())
            self.skip_nl()
        return stmts

    def stmt(self):
        t, line = self.t, self.t.line
        if t.kind == 'kw':
            if t.val == 'var':
                s = self.var()
                self.end_stmt()
                return s
            if t.val == 'if':
                self.next()
                arms = [(self.expr(), self.then_block())]
                else_ = []
                had_else = False
                while True:
                    if self.at('elif', 'kw') or self.at('else', 'kw'):
                        if had_else:                    # a second else, or an elif after it, would be lost
                            raise BarleyError('an if has one else, after its elifs', self.t.line)
                    if self.at('elif', 'kw'):
                        self.next()
                        arms.append((self.expr(), self.then_block()))
                    elif self.at('else', 'kw'):
                        self.next()
                        else_ = self.block()
                        had_else = True
                    else:
                        break
                self.expect('end')
                self.end_stmt()
                return N('if', line, arms=arms, else_=else_)
            if t.val == 'while':
                self.next()
                cond = self.expr()
                self.expect('do')
                body = self.block()
                self.expect('end')
                self.end_stmt()
                return N('while', line, cond=cond, body=body)
            if t.val == 'for':
                self.next()
                names = [self.name()]
                if self.at(','):
                    self.next()
                    names.append(self.name())
                tyx = None
                if self.at(':'):
                    self.next()
                    tyx = self.type_()
                self.expect('in')
                it = self.expr()
                self.expect('do')
                body = self.block()
                self.expect('end')
                self.end_stmt()
                return N('for', line, names=names, tyx=tyx, it=it, body=body)
            if t.val == 'case':
                self.next()
                subject = self.expr()
                self.skip_nl()
                whens, else_ = [], []
                while self.at('when', 'kw'):
                    self.next()
                    vals = [self.expr()]
                    while self.at(','):
                        self.next()
                        vals.append(self.expr())
                    whens.append((vals, self.then_block()))
                if self.at('else', 'kw'):
                    self.next()
                    else_ = self.block()
                self.expect('end')
                self.end_stmt()
                return N('case', line, e=subject, whens=whens, else_=else_)
            if t.val in ('break', 'continue', 'stop'):          # stop: the program ends, as at main's end
                self.next()
                self.end_stmt()
                return N(t.val, line)
            if t.val == 'return':
                self.next()
                e = None
                if not (self.t.kind in ('nl', 'eof') or self.at(';', 'op') or (self.t.kind == 'kw' and self.t.val in BLOCK_END)):
                    e = self.expr()
                self.end_stmt()
                return N('return', line, e=e)
            if t.val == 'assert':
                self.next()
                e = self.expr()
                self.end_stmt()
                return N('assert', line, e=e)
            if t.val == 'print':
                return self.print_()
        if t.kind == 'op' and t.val in ('+', '-', '*', '/', '%', '&', '|', '^', '<<', '>>', '**', '==', '!=', '<',
                                        '>', '<=', '>=', '..') or t.kind == 'kw' and t.val in ('and', 'or'):
            raise BarleyError(f'a statement can\'t start with {t.val}: to carry an expression on to the next line, '
                              f'end the line before with the operator', line)
        if t.kind == 'name' and (t.val == 'repeat' and self.peek().kind in ('nl', 'eof')
                                 or t.val == 'until' and self.peek().kind != 'op'):
            raise BarleyError(f'{t.val} isn\'t Barleycorn: for a loop that tests at its end, write while true do ... '
                              f'if c then break end end', line)
        e = self.expr()
        if self.t.kind == 'op' and self.t.val in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='):
            op = self.next().val
            s = N('assign', line, target=e, op=op[:-1] or None, e=self.expr())
        else:
            s = N('expr', line, e=e)
        self.end_stmt()
        return s

    def then_block(self):
        self.expect('then')
        return self.block()

    def print_(self):
        """BASIC's PRINT: ; joins, , moves to the next 16-column zone, a trailing ; or , keeps the line open. As in
        BASIC, they can come anywhere: first, twice or more in a row, and straight after at's column.
        A print takes the rest of its line. print #n; ... prints to stream n: #2 is the screen, as print alone,
        and #0 and #1 the lower screen's two lines, as BASIC's."""
        line = self.expect('print').line
        items, newline, stream = [], True, 2

        def ends():
            return self.t.kind in ('nl', 'eof') or (self.t.kind == 'kw' and self.t.val in BLOCK_END)

        if self.at('#', 'op'):
            self.next()
            if self.t.kind != 'num' or self.t.val not in (0, 1, 2, 4):
                raise BarleyError('print # takes a stream: #0 or #1 (the lower screen), #2 (the screen) or #4 '
                                  '(FZX text)', line)
            stream = self.next().val
            if not ends():
                if not self.at(';', 'op'):
                    raise BarleyError(f'print #{stream} needs a ; before what it prints', line)
                self.next()
                if ends():
                    newline = False

        need_sep = False                                    # an item went by, so a separator comes next
        while not ends():
            if self.at(';', 'op') or self.at(',', 'op'):    # anywhere, as BASIC's: first, twice, after at's column
                if self.next().val == ',':
                    if stream == 4:
                        raise BarleyError('print #4 has no zones: use ; or at', line)
                    items.append(('zone', None))
                need_sep, newline = False, False
                continue
            if need_sep:
                break
            if self.t.kind == 'name' and self.t.val == 'at' and self.peek().kind not in ('nl', 'eof') \
                    and self.peek().val not in (';', ','):        # at is a keyword only here, as in BASIC
                self.next()
                r = self.expr()
                self.expect(',')
                items.append(('at', (r, self.expr())))
                newline = True
                continue
            if self.t.kind == 'kw' and self.t.val not in ('not', 'true', 'false'):
                raise BarleyError(f'a print takes the rest of its line, so {self.t.val} here would be something to '
                                  f'print: put it on a line of its own', self.t.line)
            items.append(('item', self.expr()))
            need_sep, newline = True, True
        if self.t.kind == 'op' and self.t.val in ('=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>='):
            raise BarleyError(f'a print takes the rest of its line, so this {self.t.val} is part of it: put the '
                              f'assignment on a line of its own', self.t.line)
        if self.t.kind not in ('nl', 'eof') and not (self.t.kind == 'kw' and self.t.val in BLOCK_END):
            raise BarleyError("print's items are joined with ; or ,", self.t.line)    # not the next statement
        if self.t.kind == 'nl':
            self.next()
        return N('print', line, items=items, newline=newline, stream=stream)

    # -- expressions, loosest first
    def expr(self):
        return self.or_()

    def binlevel(self, ops, sub, kw=False):
        e = sub()
        while (self.t.kind == ('kw' if kw else 'op')) and self.t.val in ops:
            t = self.next()
            e = N('bin', t.line, op=t.val, a=e, b=sub())
        return e

    def or_(self):
        return self.binlevel(('or',), self.and_, kw=True)

    def and_(self):
        return self.binlevel(('and',), self.not_, kw=True)

    def not_(self):
        if self.at('not', 'kw'):
            line = self.next().line
            return N('un', line, op='not', a=self.not_())
        return self.cmp()

    def cmp(self):
        e = self.range_()
        if (self.t.kind == 'op' and self.t.val in ('==', '!=', '<', '>', '<=', '>=')) or self.at('in', 'kw'):
            t = self.next()
            e = N('bin', t.line, op=t.val, a=e, b=self.range_())
        return e

    def range_(self):
        e = self.bitor()
        if self.at('..', 'op'):
            line = self.next().line
            e = N('range', line, a=e, b=self.bitor(), rev=False)
        return e

    def bitor(self):
        return self.binlevel(('|', '^'), self.bitand)

    def bitand(self):
        return self.binlevel(('&',), self.shift)

    def shift(self):
        return self.binlevel(('<<', '>>'), self.add)

    def add(self):
        return self.binlevel(('+', '-'), self.mul)

    def mul(self):
        return self.binlevel(('*', '/', '%'), self.unary)

    def unary(self):
        if self.at('-', 'op') or self.at('~', 'op'):
            t = self.next()
            return N('un', t.line, op=t.val, a=self.unary())
        return self.power()

    def power(self):
        e = self.postfix()
        if self.at('**', 'op'):
            t = self.next()
            return N('bin', t.line, op='**', a=e, b=self.unary())
        return e

    def args(self):
        self.expect('(')
        args = []
        while not self.at(')'):
            args.append(self.expr())
            if not self.at(')'):
                self.expect(',')
        self.expect(')')
        return args

    def postfix(self):
        e = self.primary()
        while True:
            if self.at('(', 'op') and e.k == 'name':
                e = N('call', e.line, name=e.name, args=self.args())
            elif self.at('[', 'op'):
                line = self.next().line
                idx = [self.expr()]
                while self.at(','):
                    self.next()
                    idx.append(self.expr())
                self.expect(']')
                e = N('index', line, obj=e, idx=idx)
            elif self.at('.', 'op'):
                line = self.next().line
                name = self.name()
                args = self.args() if self.at('(', 'op') else None
                e = N('dot', line, obj=e, name=name, args=args)
            else:
                return e

    def primary(self):
        t = self.t
        if t.kind == 'num':
            self.next()
            return N('num', t.line, v=t.val)
        if t.kind == 'float':
            self.next()
            return N('float', t.line, v=t.val)
        if t.kind == 'char':
            self.next()
            return N('char', t.line, v=t.val)
        if t.kind == 'str':
            self.next()
            return N('str', t.line, v=t.val)
        if self.at('true', 'kw') or self.at('false', 'kw'):
            self.next()
            return N('bool', t.line, v=t.val == 'true')
        if self.at('(', 'op'):
            self.next()
            e = self.expr()
            self.expect(')')
            return e
        if t.kind == 'name':
            self.next()
            if t.val in GENERIC_KINDS and self.at('[', 'op'):
                self.next()
                targs = [self.type_()]
                while self.at(','):
                    self.next()
                    targs.append(self.type_())
                self.expect(']')
                return N('new', t.line, kind=t.val, targs=targs, args=self.args())
            return N('name', t.line, name=t.val)
        if t.kind == 'op' and t.val == '@':
            raise BarleyError('a compile-time @ is a const\'s value: const F = @embed("font.fzx")', t.line)
        raise BarleyError(f'expected a value but found {self.describe()}', t.line)


# -- checker -----------------------------------------------------------------------------------------------------

ORDINALS = ('first', 'second', 'third', 'fourth', 'fifth')


class Var:
    def __init__(self, name, ty, where, const=False, loop=False, cval=None):
        self.name, self.ty, self.where, self.const, self.loop, self.cval = name, ty, where, const, loop, cval
        self.banked = False                         # a global array kept in a 128's banks (z80gen: the window)


SCREEN_FUNCS = {                                   # the Spectrum's screen and sound (z80/zxgfx.py is their meaning)
    'cls': ([], VOID), 'ink': ([INT], VOID), 'paper': ([INT], VOID), 'border': ([INT], VOID),
    'bright': (['level'], VOID), 'flash': (['level'], VOID), 'inverse': (['flag'], VOID), 'over': (['flag'], VOID),
    'plot': ([INT, INT], VOID), 'line': ([INT] * 4, VOID), 'circle': ([INT] * 3, VOID),
    'point': ([INT, INT], BOOL), 'attr': ([INT, INT, BYTE], VOID), 'udg': ([INT, Gen('array', BYTE, n=None)], VOID),
    'fzx': ([Gen('array', BYTE, n=None)], VOID), 'frames': (['flag'], VOID),
    'key': ([], BYTE), 'inkey': ([], BYTE), 'ticks': ([], LONG), 'pause': ([INT], VOID), 'beep': ([INT, INT], VOID)}
COLOUR_ITEMS = ('ink', 'paper', 'bright', 'flash', 'inverse', 'over')    # in a print, for the rest of it, as BASIC's
MACHINE_FUNCS = {                                  # the machine's 64K: an address is any whole number, as an index is
    'peek': (['addr'], BYTE), 'poke': (['addr', BYTE], VOID),
    'inp': (['port'], BYTE), 'outp': (['port', BYTE], VOID)}   # and its ports (IN and OUT), numbered the same way
FLOAT_FUNCS = {'sqrt': math.sqrt, 'sin': math.sin, 'cos': math.cos, 'tan': math.tan, 'asin': math.asin,
               'acos': math.acos, 'atan': math.atan, 'ln': math.log, 'exp': math.exp,
               'trunc': lambda x: float(math.trunc(x)), 'floor': lambda x: float(math.floor(x)),
               'round': lambda x: float(math.floor(x + 0.5))}
BUILTIN_FUNCS = {'lines', 'grid', 'input', 'intern', 'name', 'chr', 'min', 'max', 'abs', 'sign', 'gcd', 'lcm', 'mod',
                 'rev', 'pos', 'ask', 'random', 'randomize'}


# -- random numbers: Melissa's chaotic generator (her prng-test.cpp, -s; DESIGN.md, "Random numbers") --------------
# Its state is a 32-bit BCDE, which perm32 (four byte swizzles, each invertible) permutes, and a 16-bit HL, which
# each step's BC and DE feed; HL is the output. Seeding puts 0x48300000 | (20 bits) in BCDE, all inside a run of
# states on the permutation's two long cycles (3,244,470,814 and 1,050,471,109), and 16 bits in HL: 36 bits.
RNG_BASE = 0x48300000


def perm32(s):
    rl = lambda a: ((a << 1) | (a >> 7)) & 0xFF
    rr = lambda a, k: ((a >> k) | (a << (8 - k))) & 0xFF
    b, c, d, e = s >> 24, (s >> 16) & 0xFF, (s >> 8) & 0xFF, s & 0xFF
    d = rl(b) ^ d
    c = (rl(d) + c) & 0xFF
    e = rr(c, 3) ^ e
    b = (rr(e, 1) - b) & 0xFF
    return (b << 24) | (c << 16) | (d << 8) | e


def rng_seed(n):
    """the state randomize(n) gives: n's low 36 bits (two's complement), 20 into BCDE and 16 into HL"""
    n &= (1 << 36) - 1
    return [RNG_BASE | (n >> 16), n & 0xFFFF]


def rng_word(st):
    """the next 16 bits, and the state stepped"""
    st[0] = perm32(st[0])
    h = (st[1] + (st[0] >> 16)) & 0xFFFF
    h ^= h >> 8
    st[1] = (h + (st[0] & 0xFFFF)) & 0xFFFF
    return st[1]


def rng_below(st, n):
    """0..n-1, the same on every backend: each try draws 1, 2 or 4 words (as n - 1 needs 16, 32 or 64 bits), the
    first the most significant, masks them to n - 1's bits, and keeps them if they're below n"""
    m = n - 1
    k = 1 if m < 1 << 16 else 2 if m < 1 << 32 else 4
    mask = (1 << m.bit_length()) - 1
    while True:
        v = 0
        for _ in range(k):
            v = (v << 16) | rng_word(st)
        v &= mask
        if v <= m:
            return v
TARGET_CONSTS = ('ZX', 'CPM', 'C')
EMBED_DIR = None                                   # where @embed finds files: beside the program (each tool's main)


def embed(path, beside='.'):
    """a file's name: its bytes, as a byte table (read from beside the file that says it)"""
    if not isinstance(path, bytes):
        raise TypeError
    name = path.decode('latin-1')
    try:
        data = open(os.path.join(beside, name), 'rb').read()
    except OSError:
        raise ValueError(f'{name}: no such file beside the program')
    if not data:
        raise ValueError(f'{name} is empty')
    return data


COMPILE_TIME = {'embed': embed}                    # @f(...) in a const: what each runs as the program's compiled


class Checker:
    def __init__(self, decls, target):
        self.decls, self.target = decls, target
        self.records, self.funcs, self.globals = {}, {}, {}
        self.scopes, self.func = [], None
        for t in TARGET_CONSTS:
            self.globals[t] = Var(t, BOOL, 'const', const=True, cval=(t == {'zx48': 'ZX', 'cpm': 'CPM'}[target]))
            self.globals[t].target = True
        self.globals['dirs4'] = Var('dirs4', Gen('array', POS, n=4), 'const', const=True,
                                    cval=[(-1, 0), (0, 1), (1, 0), (0, -1)])
        self.globals['dirs8'] = Var('dirs8', Gen('array', POS, n=8), 'const', const=True,
                                    cval=[(-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1)])

    # -- types from syntax
    def ty(self, tx):
        kind = tx[0]
        if kind == 'name':
            _, name, line = tx
            if name in INTS:
                return INTS[name]
            if name == 'bool':
                return BOOL
            if name == 'bit':
                return BIT
            if name == 'float':
                return FLOAT
            if name == 'str':
                return STR
            if name == 'pos':
                return POS
            if name in self.records:
                return self.records[name]
            raise BarleyError(f'unknown type {name}', line)
        if kind == 'array':
            _, elem, size, line = tx
            et = self.ty(elem)
            if size is None:
                return Gen('array', et, n=None)
            n = self.const_int(size)
            if n <= 0:
                raise BarleyError('an array needs at least one element', line)
            if n > 65535:                             # its .len is a word, as a container's is
                raise BarleyError('an array holds at most 65535', line)
            return Gen('array', et, n=n)
        _, gkind, args, line = tx
        targs = [self.ty(a) for a in args]
        want = 2 if gkind == 'map' else 1
        if BIT in targs and gkind not in ('grid', 'list'):
            raise BarleyError('bit is for arrays, lists and grids', line)
        if len(targs) != want:
            raise BarleyError(f'{gkind} takes {want} type argument{"s" * (want > 1)}', line)
        if gkind in ('map', 'set') and not (is_int(targs[0]) or targs[0] is POS):
            raise BarleyError(f'a {gkind} key is a number or a pos (intern makes names into numbers)', line)
        if any(isinstance(a, Gen) and a.kind == 'array' for a in targs):
            raise BarleyError(f'a {gkind} can\'t hold arrays: an array is a value in a place of its own, so hold '
                              f'lists instead', line)
        if gkind == 'heap' and not ordered(targs[0]):
            raise BarleyError(f'a heap\'s elements need an order, to give back the smallest: numbers, strs, '
                              f'positions, or records of them', line)
        if gkind == 'grid' and not ordered(targs[0]):
            raise BarleyError(f'a grid holds values it can compare and print, as find does: numbers, strs, '
                              f'positions, or records of them (a map from pos holds containers)', line)
        return Gen(gkind, *targs)

    def const_int(self, e):
        t = self.expr(e)
        if e.cval is None or not (is_int(t) or t is FLEX):
            raise BarleyError('this has to be a constant', e.line)
        return e.cval

    # -- scopes
    def lookup(self, name, line):
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        if name in self.globals:
            return self.globals[name]
        raise BarleyError(f'{name} is not defined', line)

    def not_a_kind(self, name, line):
        """list, queue, map, grid, heap and set name containers' types, and map[...] is one being made: a variable
        of that name could be declared but never indexed (S1 found it in the Pasta/80 bake-off), so none can be"""
        if name in GENERIC_KINDS:
            raise BarleyError(f'{name} names a container type ({name}[...](capacity)): call it something else', line)

    def declare(self, var, line):
        self.not_a_kind(var.name, line)
        var.line = line                                 # for a message that says where a type came from
        for scope in self.scopes:
            if var.name in scope:
                raise BarleyError(f'{var.name} is already defined in this function', line)
        g = self.globals.get(var.name)                  # no local takes a global's name: a variable's, or a
        if g is not None and g.where == 'global':       # constant's, ZX, CPM and C among them
            raise BarleyError(f'{var.name} is already a global', line)
        if g is not None:
            raise BarleyError(f'{var.name} is already a constant' + (' (it says which machine this is)'
                              if getattr(g, 'target', False) else '') + ': call the local something else', line)
        self.scopes[-1][var.name] = var

    # -- the program
    def check(self):
        for d in self.decls:
            if d.k == 'record':
                if d.name in self.records:
                    raise BarleyError(f'record {d.name} is defined twice', d.line)
                self.records[d.name] = RecordT(d.name)
        for d in self.decls:
            if d.k == 'record':
                fields = [(f, self.ty(tx)) for f, tx in d.fields]
                for k, (f, ft) in enumerate(fields):
                    if f in [g for g, _ in fields[:k]]:
                        raise BarleyError(f'record {d.name} has two fields called {f}', d.line)
                    if isinstance(ft, Gen) and ft.kind == 'array':
                        raise BarleyError("a record's field can't be an array: a record is a value, and copies whole",
                                          d.line)
                self.records[d.name].set_fields(fields)
            elif d.k == 'func':
                if d.name in self.funcs:
                    raise BarleyError('there can be one frame do ... end' if d.name == 'frame' and
                                      getattr(d, 'frame', False) else f'func {d.name} is defined twice', d.line)
                if d.name == 'frame' and not getattr(d, 'frame', False):
                    raise BarleyError('frame is the block run every frame: frame do ... end, not a func', d.line)
                d.ptys = [self.ty(tx) for _, tx in d.params]
                if BIT in d.ptys:
                    raise BarleyError('bit is an element type: a bit parameter is a bool', d.line)
                d.rty = self.ty(d.retx) if d.retx else VOID
                if isinstance(d.rty, Gen) and d.rty.kind == 'array':
                    raise BarleyError("a function can't give back an array: pass one in as a T[] parameter", d.line)
                self.funcs[d.name] = d
        def inside(r, seen):                            # the records r holds by value, all the way down
            for _, ft in r.fields:
                if isinstance(ft, RecordT) and ft not in seen:
                    seen.add(ft)
                    inside(ft, seen)
            return seen
        for d in self.decls:
            if d.k == 'record' and self.records[d.name] in inside(self.records[d.name], set()):
                raise BarleyError(f'record {d.name} contains itself, so it would never end', d.line)
        for d in self.decls:
            if d.k in ('const', 'var', 'func', 'record'):
                self.not_a_kind(d.name, d.line)
                if getattr(self.globals.get(d.name), 'target', False):
                    del self.globals[d.name]          # a program's own C (a column, say) hides the target's
            if d.k == 'const' and d.e.k == 'compile':
                if d.name in self.globals:
                    raise BarleyError(f'{d.name} is defined twice', d.line)
                self.globals[d.name] = self.compile_time(d)
                continue
            if d.k == 'const' and self.is_table(d.e):
                if d.name in self.globals:
                    raise BarleyError(f'{d.name} is defined twice', d.line)
                self.globals[d.name] = self.table(d)
                continue
            if d.k == 'const':
                t = self.expr(d.e)
                if d.e.k == 'str':                    # a string constant: each use becomes the literal itself
                    self.globals[d.name] = Var(d.name, STR, 'const', const=True)
                    self.globals[d.name].sval = d.e.v
                    continue
                if d.tyx:
                    t = self.ty(d.tyx)
                    self.coerce(d.e, t)
                    self.fold_shift(d.e)
                if d.e.cval is None:
                    if t is FLEX:                     # a literal shifted, with no type to settle in
                        raise BarleyError(f'const {d.name} needs a type to shift in: const {d.name}: long = ...',
                                          d.line)
                    raise BarleyError(f'const {d.name} has to be a constant', d.line)
                self.globals[d.name] = Var(d.name, t, 'const', const=True, cval=d.e.cval)
            elif d.k == 'var':
                self.scopes = [{}]
                d.ty = self.var_type(d)
                self.scopes = []
                if d.name in self.globals:
                    raise BarleyError(f'{d.name} is defined twice', d.line)
                self.globals[d.name] = Var(d.name, d.ty, 'global')
                if getattr(d, 'banked', False):
                    if not (isinstance(d.ty, Gen) and d.ty.kind == 'array') or d.e is not None:
                        raise BarleyError('banked is for a global array', d.line)
                    if d.ty.args[0] not in (BYTE, WORD, INT, BOOL):
                        raise BarleyError("a banked array's elements are one or two bytes", d.line)
                    self.globals[d.name].banked = True
        if 'main' not in self.funcs:
            raise BarleyError('there is no func main()')
        if self.funcs['main'].params:
            raise BarleyError('main takes no parameters', self.funcs['main'].line)
        if self.funcs['main'].retx is not None:
            raise BarleyError('main gives back nothing', self.funcs['main'].line)
        for d in self.decls:
            if d.k == 'func':
                self.func = d
                self.scopes = [{}]
                for (pname, _), pty in zip(d.params, d.ptys):
                    if is_int(pty) or pty in (BOOL, STR, FLOAT) or isinstance(pty, RecordT) or isinstance(pty, Gen):
                        self.declare(Var(pname, pty, 'local'), d.line)
                self.loops = 0                                  # how many loops a statement is inside
                self.block(d.body)
                self.scopes = []
        self.tables_unchanged()
        self.banked_uses()
        if 'frame' in self.funcs:
            self.frame_rules(self.funcs['frame'])
        self.reachable = self.reach()
        if self.target == 'cpm':
            self.spectrum_only()

    # -- constant tables
    def is_table(self, e):
        """int[0, 2, 4], pos[pos(0, 1), ...], Step[Step(1, p), ...]: a type's name, indexed"""
        return (e.k == 'index' and e.obj.k == 'name' and not any(e.obj.name in sc for sc in self.scopes)
                and (e.obj.name in INTS or e.obj.name in ('bool', 'float', 'str', 'pos', 'bit')
                     or e.obj.name in self.records))

    def compile_time(self, d):
        """const NAME = @f(args): f runs as the program is compiled, in Python, and its value is the constant. So
        every backend sees only the constant: the work is done once, here. The args are constants. Only
        @embed for now; the same door would let a program bring its own (a .py beside it), which would mean
        the compiler running that program's Python."""
        f = COMPILE_TIME.get(d.e.name)
        if f is None:
            raise BarleyError(f'there is no compile-time @{d.e.name} (there is @embed)', d.line)
        args = []
        for a in d.e.args:
            self.expr(a)
            if a.k == 'str':
                args.append(a.v)
            elif a.cval is not None:
                args.append(a.cval)
            else:
                raise BarleyError(f'@{d.e.name} takes constants', a.line)
        if d.tyx:
            raise BarleyError(f'{d.name}: @{d.e.name} gives its own type', d.line)
        try:
            data = f(*args, beside=file_dir(d.line))
        except TypeError:
            raise BarleyError(f'@{d.e.name} takes {f.__doc__.split(":")[0]}', d.line)
        except ValueError as err:
            raise BarleyError(f'@{d.e.name}: {err}', d.line)
        if len(data) > 65535:
            raise BarleyError(f'{d.name}: a table holds at most 65535, and @{d.e.name} gave {len(data)}', d.line)
        d.table, d.ty = True, Gen('array', BYTE, n=len(data))
        return Var(d.name, d.ty, 'const', const=True, cval=list(data))

    def table(self, d):
        """const NAME = T[e1, e2, ...]: a constant array, its elements constants of type T"""
        et = self.ty(('name', d.e.obj.name, d.line))
        if et is BIT:
            raise BarleyError(f'{d.name}: a table of bits is a table of bools: bool[...]', d.line)
        if len(d.e.idx) > 65535:
            raise BarleyError(f'{d.name}: a table holds at most 65535', d.line)
        vals = [self.table_elem(el, et, d.name) for el in d.e.idx]
        d.table, d.ty = True, Gen('array', et, n=len(vals))
        return Var(d.name, d.ty, 'const', const=True, cval=vals)

    def table_elem(self, el, t, name):
        """a table element's value, as the interpreter holds it (a record is a tuple); it has to be a constant"""
        if isinstance(t, RecordT):
            rname = 'pos' if t is POS else t.name
            if el.k != 'call' or el.name != rname:
                raise BarleyError(f'{name}: each element of a {rname} table is {rname}(...)', el.line)
            if len(el.args) != len(t.fields):
                raise BarleyError(f'{rname}(...) takes {len(t.fields)} values', el.line)
            return tuple(self.table_elem(a, ft, name) for a, (_, ft) in zip(el.args, t.fields))
        self.expr(el)
        if t is STR:
            if el.k != 'str':
                raise BarleyError(f"{name}: a table's elements have to be constants", el.line)
            return el.v
        if not (is_int(t) or t in (BOOL, FLOAT)):
            raise BarleyError(f"a table's elements are numbers, bools, floats, text or records, not {article(t)}",
                              el.line)
        self.coerce(el, t)
        self.fold_shift(el)
        if el.cval is None:
            raise BarleyError(f"{name}: a table's elements have to be constants", el.line)
        return float(el.cval) if t is FLOAT else el.cval

    def fold_shift(self, e):
        """a literal shifted, its type now settled, is a constant where one is needed (a const, a table's element):
        1 << 40 in a quad. (Elsewhere it's worked out where it runs, so a shift a run never reaches can't fail.)"""
        if e.cval is None and e.k == 'bin' and e.op in ('<<', '>>') and is_int(e.ty) \
                and e.a.cval is not None and e.b.cval is not None:
            self.fold_shift(e.a)
            e.cval = arith(e.op, e.a.cval, e.b.cval, e.ty, e.line)

    def tables_unchanged(self):
        """a constant array (a table, dirs4, dirs8) passed to a function that may change that parameter is an error.
        A function may change an array parameter if it assigns into it, sorts it, or passes it on to a function
        that may change it (worked out to a fixed point)"""
        def nodes(x):
            if isinstance(x, (list, tuple)):
                for v in x:
                    yield from nodes(v)
            elif isinstance(x, N):
                yield x
                for k, v in x.__dict__.items():
                    if k not in ('func', 'var', 'ty', 'record', 'cast', 'opnode', 'cval'):
                        yield from nodes(v)

        def root(e):
            while e.k in ('index', 'dot'):
                e = e.obj
            return e

        writes, passes, calls = {n: set() for n in self.funcs}, [], []
        for name, f in self.funcs.items():
            arrays = {p: i for i, ((p, _), t) in enumerate(zip(f.params, f.ptys))
                      if isinstance(t, Gen) and t.kind == 'array'}
            for x in nodes(f.body):
                if x.k == 'assign' and x.target.k != 'name':
                    r = root(x.target)
                    if r.k == 'name' and r.name in arrays:
                        writes[name].add(arrays[r.name])
                elif x.k == 'dot' and x.name == 'sort' and x.obj.k == 'name' and x.obj.name in arrays:
                    writes[name].add(arrays[x.obj.name])
                elif x.k == 'call' and getattr(x, 'func', None) is not None:
                    calls.append(x)
                    for j, a in enumerate(x.args):
                        if a.k == 'name' and a.name in arrays:
                            passes.append((name, arrays[a.name], x.func.name, j))
        changed = True
        while changed:
            changed = False
            for f, i, g, j in passes:
                if j in writes[g] and i not in writes[f]:
                    writes[f].add(i)
                    changed = True
        for d in self.decls:
            if d.k == 'var' and d.e is not None:
                calls += [x for x in nodes(d.e) if x.k == 'call' and getattr(x, 'func', None) is not None]
        for c in calls:
            for j, a in enumerate(c.args):
                if a.k == 'name' and getattr(a, 'var', None) is not None and a.var.const and j in writes[c.func.name]:
                    pname = c.func.params[j][0]
                    raise BarleyError(f"{a.name} is a constant table, and {c.func.name}() may change its {pname}",
                                      c.line)

    def banked_uses(self):
        """a banked array can only be indexed (a[i], read, written or added to) or asked its .len: anything else
        (passed, walked with for, sorted) would see an ordinary array's address, and on a 128 there isn't one"""
        allowed = set()

        def walk(x):
            if isinstance(x, (list, tuple)):
                for y in x:
                    yield from walk(y)
            elif isinstance(x, N):
                yield x
                for k, v in x.__dict__.items():
                    if k not in ('func', 'var', 'ty', 'record', 'cast', 'opnode', 'cval'):
                        yield from walk(v)

        roots = [d.body for d in self.decls if d.k == 'func'] + [d.e for d in self.decls if d.k == 'var']
        every = [x for r in roots for x in walk(r)]
        for x in every:
            if x.k == 'index' and x.obj.k == 'name':
                allowed.add(id(x.obj))
            elif x.k == 'dot' and x.name == 'len' and x.args is None and x.obj.k == 'name':
                allowed.add(id(x.obj))
        banked = {n for n, v in self.globals.items() if v.banked}     # a local can't take a global's name
        for x in every:
            if x.k == 'name' and x.name in banked and id(x) not in allowed:
                raise BarleyError('a banked array can only be indexed or asked its .len', x.line)

    # -- what this target can reach
    def walk_live(self, x, visit):
        """call visit(node) on every node a run can reach on this target: a branch that folds away here (if ZX on
        CP/M, say), and a constant expression's parts (false and f()), are skipped"""
        if isinstance(x, (list, tuple)):
            for v in x:
                self.walk_live(v, visit)
            return
        if not isinstance(x, N):
            return
        if getattr(x, 'cval', None) is not None and x.k != 'name':
            return
        visit(x)
        if x.k == 'if':
            for cond, body in x.arms:
                if cond.cval is not None and not cond.cval:
                    continue
                self.walk_live(cond, visit)
                self.walk_live(body, visit)
                if cond.cval:
                    return                            # a true arm: nothing after it can run
            self.walk_live(x.else_, visit)
            return
        if x.k == 'while' and x.cond.cval is not None and not x.cond.cval:
            return
        for k, v in x.__dict__.items():
            if k not in ('func', 'var', 'ty', 'record', 'cast', 'opnode', 'cval'):
                self.walk_live(v, visit)

    def frame_rules(self, f):
        """frame do ... end runs inside the interrupt, between any two instructions of the rest, so it may only do
        what can't be in the middle of being done: 16-bit Barley, whose arithmetic (int16.asm) keeps nothing
        in memory. Each refusal says why."""
        ok_ty = lambda t: t in (BYTE, WORD, INT, BOOL, FLEX, VOID, None) or \
            isinstance(t, Gen) and t.kind in ('array', 'range') and all(ok_ty(a) for a in t.args)
        calls = {'peek', 'poke', 'inp', 'outp', 'border', 'inkey', 'attr', 'min', 'max', 'abs', 'sign'}
        def visit(x):
            if isinstance(x, (list, tuple)):
                for v in x:
                    visit(v)
                return
            if not isinstance(x, N):
                return
            if x.k == 'print':
                raise BarleyError("frame can't print: print is the ROM's RST 10, which the program may be in the "
                                  "middle of", x.line)
            if x.k == 'call' and getattr(x, 'func', None) is not None:
                raise BarleyError(f"frame can't call {x.name}(): a function's slots are the program's too, and it "
                                  "may be in the middle of it", x.line)
            if x.k == 'call' and getattr(x, 'cast', None) is None and getattr(x, 'builtin', x.name) not in calls:
                why = {'pause': 'a frame waiting for frames would wait for ever',
                       'ticks': 'it turns interrupts back on, from inside the interrupt',
                       'beep': "the ROM's BEEPER keeps interrupts off for as long as it sounds",
                       'key': "it's the program's (frame has inkey())", 'ask': "it's the program's",
                       'frames': "it's the program's", 'random': "its numbers would depend on where the frames fell",
                       'randomize': "it's the program's"}.get(x.name)
                if why is None and x.name in SCREEN_FUNCS:
                    why = 'drawing keeps its place, and patches its own code, which the program may be in the middle of'
                raise BarleyError(f"frame can't use {x.name}(): " + (why or "it isn't safe in the middle of the "
                                  "program (frame has peek, poke, inp, outp, border, inkey and attr)"), x.line)
            if not ok_ty(x.ty) or x.k == 'var' and not ok_ty(getattr(x, 'ty', None)):
                raise BarleyError(f"frame can't use {article(x.ty)}: only byte, word, int and bool, whose "
                                  "arithmetic keeps nothing in memory", x.line)
            for k, v in x.__dict__.items():
                if k not in ('func', 'var', 'ty', 'record', 'cast', 'opnode', 'cval'):
                    visit(v)
        visit(f.body)

    def reach(self):
        """the functions a run can reach on this target, from main (and frame) and the globals' first values"""
        seen, todo = set(), ['main'] + (['frame'] if 'frame' in self.funcs else [])
        def calls(node):
            if node.k == 'call' and getattr(node, 'func', None) is not None and node.func.name not in seen:
                todo.append(node.func.name)
        for d in self.decls:
            if d.k == 'var' and d.e is not None:
                self.walk_live(d.e, calls)
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            self.walk_live(self.funcs[name].body, calls)
        return seen

    def spectrum_only(self):
        """on CP/M, the screen and sound are an error wherever a run can reach them: the same rule in the interpreter
        (--as cpm) and every compiler, said at the line"""
        found = []
        if 'frame' in self.funcs:
            found.append((self.funcs['frame'].line, 'frame do ... end'))
        def visit(node):
            if node.k == 'call' and (getattr(node, 'name', None) in SCREEN_FUNCS or getattr(node, 'name', None)
                                     in MACHINE_FUNCS) and not hasattr(node, 'func'):
                found.append((node.line, f'{node.name}()'))
            elif node.k == 'print' and getattr(node, 'stream', 2) != 2:
                found.append((node.line, f'print #{node.stream}'))
            elif node.k == 'print' and any(kind == 'at' for kind, _ in node.items):
                found.append((node.line, 'print at'))
        for d in self.decls:
            if d.k == 'var' and d.e is not None:
                self.walk_live(d.e, visit)
        for name in sorted(self.reachable, key=lambda n: self.funcs[n].line):
            self.walk_live(self.funcs[name].body, visit)
        if found:
            line, what = min(found)
            if what == 'frame do ... end':
                raise BarleyError('frame do ... end is Spectrum-only: CP/M has no frames to run it in', line)
            raise BarleyError(f'{what} is Spectrum-only: put it inside if ZX then ... end', line)

    def var_type(self, d):
        if d.tyx:
            t = self.ty(d.tyx)
            if t is BIT:
                raise BarleyError('bit is an element type: a bit variable is a bool', d.line)
            if isinstance(t, Gen) and t.kind == 'array' and t.n is None:
                raise BarleyError('an array variable needs a size: T[N]', d.line)
            if d.e is not None:
                if isinstance(t, Gen) and t.kind == 'array':
                    raise BarleyError('a whole array can\'t be assigned; assign its elements', d.line)
                self.coerce(d.e, t)
            elif isinstance(t, Gen) and t.kind != 'array':
                raise BarleyError(f'a {t.kind} needs making, with its capacity: {t.kind}[...](n)', d.line)
            return t
        if d.e is None:
            raise BarleyError(f'var {d.name} needs a type or a value', d.line)
        t = self.expr(d.e)
        if t is FLEX:
            t = self.settle_default(d.e)
        if t is VOID:
            raise BarleyError('that has no value', d.line)
        if isinstance(t, Gen) and t.kind in ('iter', 'range'):
            raise BarleyError('split(), ints() and ranges are walked by for, directly', d.line)
        if isinstance(t, Gen) and t.kind == 'array':
            raise BarleyError('a whole array can\'t be assigned; assign its elements', d.line)
        return t

    # -- statements
    def block(self, stmts):
        self.scopes.append({})
        for s in stmts:
            self.stmt(s)
        self.scopes.pop()

    def stmt(self, s):
        k = s.k
        if k == 'var':
            if getattr(s, 'banked', False):
                raise BarleyError('banked is for a global array', s.line)
            s.ty = self.var_type(s)
            v = Var(s.name, s.ty, 'local')
            v.inferred = not s.tyx                      # var x = ...: its type is its value's
            self.declare(v, s.line)
        elif k == 'assign':
            self.assign(s)
        elif k == 'expr':
            t = self.expr(s.e)
            if s.e.k not in ('call', 'dot'):
                raise BarleyError('this value is computed and then thrown away', s.line)
            if t is FLEX:
                self.settle_default(s.e)
        elif k == 'if':
            for cond, body in s.arms:
                self.want_bool(cond)
                self.block(body)
            self.block(s.else_)
        elif k == 'while':
            self.want_bool(s.cond)
            self.loops += 1
            self.block(s.body)
            self.loops -= 1
        elif k == 'for':
            self.loops += 1
            self.for_(s)
            self.loops -= 1
        elif k == 'case':
            t = self.expr(s.e)
            if t is FLEX:
                t = self.settle_default(s.e)
            if not (is_int(t) or t is BOOL):
                raise BarleyError('case works on numbers and bytes', s.line)
            for vals, body in s.whens:
                for v in vals:
                    self.expr(v)
                    if v.cval is None:
                        raise BarleyError('a when needs constants', v.line)
                    self.coerce(v, t)
                self.block(body)
            self.block(s.else_)
        elif k in ('break', 'continue'):
            if not self.loops:                          # in a function called from a loop, it would break the caller's
                raise BarleyError(f'{k} is for inside a loop', s.line)
        elif k == 'stop':
            pass
        elif k == 'return':
            rty = self.func.rty
            if s.e is None:
                if rty is not VOID:
                    raise BarleyError(f'{self.func.name} must return {article(rty)}', s.line)
            else:
                if rty is VOID:
                    raise BarleyError(f'{self.func.name} returns nothing', s.line)
                self.expr(s.e)
                self.coerce(s.e, rty)
        elif k == 'assert':
            self.want_bool(s.e)
        elif k == 'print':
            for i, (kind, e) in enumerate(s.items):
                if kind == 'at':
                    for x in e:
                        self.expr(x)
                        self.coerce(x, INT)
                    continue
                if kind == 'item':
                    t = self.expr(e)
                    if e.k == 'call' and e.name in COLOUR_ITEMS and getattr(e, 'func', None) is None:
                        if getattr(s, 'stream', 2) == 4:
                            raise BarleyError('print #4 has no colours: FZX text is pixels alone', e.line)
                        if not any(k2 in ('item', 'zone') for k2, _ in s.items[i + 1:]):
                            raise BarleyError(f'{e.name}() in a print colours the rest of that print, and nothing '
                                              f'printed follows it here: for {e.name} from here on, put it on a line '
                                              f'of its own', e.line)
                        s.items[i] = ('colour', e)    # BASIC's PRINT INK 2; ...: the temporary colours alone
                        continue
                    if t is FLEX:
                        self.settle_default(e)
                    elif t is VOID and e.k in ('call', 'method') and (kind, e) != s.items[0]:
                        raise BarleyError(f"print can't show a void: a print takes the rest of its line, so this "
                                          f"call is one of its items: put it on a line of its own", e.line)
                    elif t is LINES:
                        raise BarleyError("print can't show lines(): walk them with for, or take one with .next()",
                                          e.line)
                    elif t is VOID or isinstance(t, Gen):
                        raise BarleyError(f"print can't show {article(t)}", e.line)
        else:
            raise BarleyError(f'unknown statement {k}', s.line)

    def want_bool(self, e):
        if self.expr(e) is not BOOL:
            raise BarleyError(f'this needs to be true or false, not a {e.ty!r}', e.line)

    def assign(self, s):
        tt = self.lvalue(s.target)
        if s.op is None:
            self.expr(s.e)
            self.coerce(s.e, tt)
        else:
            op = N('bin', s.line, op=s.op, a=s.target, b=s.e)
            rt = self.binary(op, keep_a=True)
            if not widens(rt, tt):
                raise BarleyError(f'{s.op}= would make {article(rt)} but this is {article(tt)}', s.line)
            s.opnode = op

    def lvalue(self, e):
        if e.k == 'name':
            v = self.lookup(e.name, e.line)
            if v.const:
                raise BarleyError(f"{e.name} is a constant and can't be assigned", e.line)
            if v.loop:
                raise BarleyError(f'{e.name} is the loop variable; the loop owns it', e.line)
            if isinstance(v.ty, Gen) and v.ty.kind == 'array':
                raise BarleyError('a whole array can\'t be assigned; assign its elements', e.line)
            e.var, e.ty = v, v.ty
            return v.ty
        if e.k == 'index':
            t = self.expr(e)
            ot = e.obj.ty
            if ot is STR:
                raise BarleyError("a str can't be changed; it's a view of the text", e.line)
            r = e.obj                                     # (a field inside a table comes here through .lvalue)
            if r.k == 'name' and getattr(r, 'var', None) is not None and r.var.const:
                raise BarleyError(f"{r.name} is a constant table and can't be changed", e.line)
            if e.slice:
                raise BarleyError("a slice can't be assigned", e.line)
            return t
        if e.k == 'dot' and e.args is None:
            t = self.expr(e)
            if not isinstance(e.obj.ty, RecordT):
                raise BarleyError(f".{e.name} can't be assigned", e.line)
            self.lvalue(e.obj)
            return t
        raise BarleyError("that can't be assigned to", e.line)

    def for_(self, s):
        decl = self.ty(s.tyx) if s.tyx else None
        if decl is not None and s.it.k == 'range' and is_int(decl):
            s.it.want = decl                                # its literals take the loop variable's type
        t = self.expr(s.it)
        names = s.names
        if isinstance(t, Gen) and t.kind == 'map':
            vts = [t.args[0], t.args[1]][:len(names)]
        elif len(names) == 2:
            raise BarleyError('two loop variables walk a map: for k, v in m', s.line)
        elif isinstance(t, Gen) and t.kind == 'range':
            vts = [t.args[0]]
        elif isinstance(t, Gen) and t.kind in ('array', 'list', 'queue', 'set'):
            vts = [BOOL if t.args[0] is BIT else t.args[0]]
        elif isinstance(t, Gen) and t.kind == 'heap':
            raise BarleyError("a heap can't be walked in order; pop it", s.line)
        elif isinstance(t, Gen) and t.kind == 'grid':
            vts = [POS]
        elif isinstance(t, Gen) and t.kind == 'iter':
            vts = [t.args[0]]
        elif t is STR:
            vts = [BYTE]
        elif t is LINES:
            vts = [STR]
        else:
            raise BarleyError(f"for can't walk {article(t)}", s.line)
        if decl is not None:
            if vts[0] is FLEX:
                if not is_int(decl):
                    raise BarleyError('these are numbers', s.line)
                vts[0] = decl
            elif vts[0] != decl:
                raise BarleyError(f'the loop variable is a {vts[0]!r}', s.line)
        if vts[0] is FLEX:
            vts[0] = LONG
        s.vtys = vts
        if isinstance(t, Gen) and t.kind == 'iter':
            s.it.elem = vts[0]
        self.scopes.append({})
        for name, vt in zip(names, vts):
            self.declare(Var(name, vt, 'local', loop=True), s.line)
        self.block(s.body)
        self.scopes.pop()

    # -- expressions
    def settle(self, e, t):
        """give a flexible constant (or s.int(), or a literal shifted) the type t"""
        if e.k == 'bin' and e.op in ('<<', '>>') and e.ty is FLEX:
            if not is_int(t):
                raise BarleyError(f'a number where {article(t)} is needed', e.line)
            self.settle(e.a, t)
            e.ty = t
            return t
        if t is FLOAT and e.cval is not None:
            e.ty, e.cval = FLOAT, float(e.cval)
            return FLOAT
        if not is_int(t):
            raise BarleyError(f'a number where {article(t)} is needed', e.line)
        if self.complement_fits(e, t):                      # ~%10 as a byte is %11111101, as ~ works in a byte
            self.settle(e.a, t)
            e.cval = ~e.a.cval & t.hi
        if e.cval is not None and not (t.lo <= e.cval <= t.hi):
            raise BarleyError(f"{e.cval} doesn't fit in {article(t.name)}", e.line)
        e.ty = t
        return t

    @staticmethod
    def complement_fits(e, t):
        """~ on a literal that fits an unsigned t is the complement in t's width, as a literal shifted fits where its
        literal does: flags &= ~%10 on a byte (the numbers me found ~ didn't, where 1 << 5 did)"""
        return e.k == 'un' and e.op == '~' and e.ty in (FLEX, None) and is_int(t) and t.lo == 0 \
            and e.a.cval is not None and 0 <= e.a.cval <= t.hi

    def settle_default(self, e):
        if e.k == 'bin' and e.op in ('<<', '>>') and e.ty is FLEX:
            return self.settle(e, self.settle_default(e.a))     # with nothing to say, as its literal would be
        if e.cval is None:
            return self.settle(e, LONG)
        for t in (INT, LONG, QUAD):
            if t.lo <= e.cval <= t.hi:
                return self.settle(e, t)
        raise BarleyError(f"{e.cval} doesn't fit in a quad", e.line)

    def coerce(self, e, t, what=None):
        """what names the place that wants a t (f's n), for the message"""
        et = e.ty if e.ty is not None else self.expr(e)
        if et is FLEX:
            return self.settle(e, t)
        if et == t or (is_int(et) and is_int(t) and widens(et, t)):
            return t
        if isinstance(et, Gen) and isinstance(t, Gen) and et.kind == t.kind == 'array' and et.args == t.args \
                and (t.n is None or t.n == et.n):
            return t
        raise BarleyError(f'{article(et)} where {article(t)} is needed' + self.why(e, et, t, what), e.line)

    def why(self, e, et, t, what):
        """where the mismatch's two types came from: the porters' types turned up lines from their causes"""
        parts = [f'{what} is {article(t)}'] if what else []
        while e.k == 'bin' and e.ty == et:                  # 1 + j is a word because j is
            e = e.a if e.a.ty == et and e.a.k in ('name', 'bin') else e.b
        v = getattr(e, 'var', None) if e.k == 'name' else None
        if v is not None and v.where == 'local' and getattr(v, 'line', None) and is_int(et) and is_int(t):
            if v.loop:
                parts.append(f'{e.name} is {article(et)} (its for at line {v.line} made it one)')
            elif getattr(v, 'inferred', False):
                parts.append(f'{e.name} is {article(et)} (var {e.name} took its value\'s type at line {v.line}: '
                             f'var {e.name}: {t!r} = ... makes it {article(t)})')
        return ': ' + ', and '.join(parts) if parts else ''

    def unify(self, a, b, line):
        if widens(a, b):
            return b
        if widens(b, a):
            return a
        raise BarleyError(f'mixing {a!r} and {b!r} needs a cast: {a!r}(x) or {b!r}(x)', line)

    def flex_with(self, f, other, line):
        """a flexible operand meets a typed one"""
        v = f.cval
        if v is None and f.k == 'bin' and f.op in ('<<', '>>'):
            v = f.a.cval                              # a literal shifted fits where its literal does
        if self.complement_fits(f, other):
            v = f.a.cval                              # and so does a literal complemented, in an unsigned type
        if v is None or other.lo <= v <= other.hi:
            return self.settle(f, other)
        for t in (INT, LONG, QUAD):
            if widens(other, t) and t.lo <= v <= t.hi:
                self.settle(f, t)
                return t
        raise BarleyError(f"{v} doesn't fit with {article(other)}", line)

    def expr(self, e):
        t = getattr(self, 'x_' + e.k)(e)
        e.ty = t
        return t

    def x_num(self, e):
        e.cval = e.v
        return FLEX

    def x_float(self, e):
        e.cval = e.v
        return FLOAT

    def x_char(self, e):
        e.cval = e.v
        return BYTE

    def x_str(self, e):
        return STR

    def x_bool(self, e):
        e.cval = e.v
        return BOOL

    def x_name(self, e):
        v = self.lookup(e.name, e.line)
        if v.const and hasattr(v, 'sval'):           # a string constant is its literal, everywhere it's used
            e.k, e.v = 'str', v.sval
            return STR
        e.var = v
        if v.const:
            e.cval = v.cval
        return v.ty

    def x_range(self, e):
        ta, tb = self.expr(e.a), self.expr(e.b)
        t = self.arith_type(e.a, e.b, ta, tb, e.line)
        if t is FLEX and getattr(e, 'want', None):          # for i: word in 0..8: the literals are words
            self.coerce(e.a, e.want)
            self.coerce(e.b, e.want)
            t = e.want
        if t is FLEX:
            t = self.unify(self.settle_default(e.a), self.settle_default(e.b), e.line)
        if not is_int(t):
            raise BarleyError('a range is made of numbers', e.line)
        return Gen('range', t)

    def arith_type(self, a, b, ta, tb, line):
        if FLOAT in (ta, tb):
            for x, tx in ((a, ta), (b, tb)):
                if tx is FLEX and x.cval is not None:
                    self.settle(x, FLOAT)
                elif tx is not FLOAT:
                    raise BarleyError(f'mixing float and {tx!r} needs a conversion: float(x), or a cast such as int(x)', line)
            return FLOAT
        if ta is FLEX and tb is FLEX:
            if a.cval is None or b.cval is None:
                self.settle_default(a)
                self.settle_default(b)
                return self.unify(a.ty, b.ty, line)
            return FLEX
        if ta is FLEX:
            if not is_int(tb):
                raise BarleyError(f'a number with {article(tb)}', line)
            return self.flex_with(a, tb, line)
        if tb is FLEX:
            if not is_int(ta):
                raise BarleyError(f'{article(ta)} with a number', line)
            return self.flex_with(b, ta, line)
        if is_int(ta) and is_int(tb):
            return self.unify(ta, tb, line)
        raise BarleyError(f"can't do arithmetic with {article(ta)} and {article(tb)}", line)

    def x_bin(self, e):
        return self.binary(e)

    def binary(self, e, keep_a=False):
        op = e.op
        if op in ('and', 'or'):
            self.want_bool(e.a)
            self.want_bool(e.b)
            if e.a.cval is not None:                  # a constant on the left decides, or hands over to the right:
                if (op == 'and') != bool(e.a.cval):   # so `if ZX and x > 2` folds away where ZX is false, and the
                    e.cval = bool(e.a.cval)           # right side is never evaluated, as at run time
                elif e.b.cval is not None:
                    e.cval = bool(e.b.cval)
            e.ty = BOOL
            return BOOL
        if op == 'in':
            tb = self.expr(e.b)
            self.expr(e.a)
            if not (isinstance(tb, Gen) and tb.kind in ('map', 'set')):
                raise BarleyError('in asks a map or a set whether it holds a key', e.line)
            self.coerce(e.a, tb.args[0])
            e.ty = BOOL
            return BOOL
        ta = e.a.ty if keep_a else self.expr(e.a)
        tb = self.expr(e.b)
        if op in ('==', '!=', '<', '>', '<=', '>='):
            if (is_int(ta) or ta in (FLEX, FLOAT)) and (is_int(tb) or tb in (FLEX, FLOAT)):
                self.arith_type(e.a, e.b, ta, tb, e.line)
                if e.a.cval is not None and e.b.cval is not None:
                    e.cval = compare(op, e.a.cval, e.b.cval)
            elif ta != tb or not (ta in (BOOL, STR) or isinstance(ta, RecordT)):
                raise BarleyError(f"can't compare {article(ta)} with {article(tb)}", e.line)
            elif isinstance(ta, RecordT) and not ordered(ta):
                raise BarleyError(f'records compare field by field, and {ta.name} has a field that can\'t be '
                                  f'compared (a container)', e.line)
            elif ta is BOOL and op not in ('==', '!='):
                raise BarleyError('true and false are equal or not; they have no order', e.line)
            e.ty = BOOL
            return BOOL
        if op in ('<<', '>>'):
            if tb is FLEX:
                self.settle_default(e.b)
            if ta is FLEX and e.a.cval is not None:   # a literal shifted takes its type from where it's used, as a
                if not is_int(e.b.ty):                # literal does: w |= 1 << d makes a word
                    raise BarleyError('shifts are for numbers', e.line)
                e.ty = FLEX
                return FLEX
            if ta is FLEX:
                ta = self.settle_default(e.a)
            if not (is_int(ta) and is_int(e.b.ty)):
                raise BarleyError('shifts are for numbers', e.line)
            e.ty = ta
            return ta
        if ta is POS and tb is POS and op in ('+', '-'):
            e.ty = POS
            return POS
        if op == '**' and FLOAT not in (ta, tb):
            if ta is FLEX and tb is FLEX and e.a.cval is not None and e.b.cval is not None:
                self.settle(e.a, FLOAT)
            else:
                raise BarleyError('** is for floats: float(x) ** y', e.line)
        t = self.arith_type(e.a, e.b, ta, tb, e.line)
        if t is FLOAT and op in ('%', '&', '|', '^'):
            raise BarleyError(f'{op} is for whole numbers', e.line)
        if t is FLEX:
            e.cval = arith(op, e.a.cval, e.b.cval, None, e.line)
        e.ty = t
        return t

    def x_un(self, e):
        t = self.expr(e.a)
        if e.op == 'not':
            if t is not BOOL:
                raise BarleyError('not needs true or false', e.line)
            if e.a.cval is not None:
                e.cval = not e.a.cval
            return BOOL
        if t is FLEX and e.a.cval is None:            # s.int(), or a literal shifted: not a constant, so it
            t = self.settle_default(e.a)              # settles as it would with nothing to say
        elif t is FLEX:
            e.cval = -e.a.cval if e.op == '-' else ~e.a.cval
            return FLEX
        if t is FLOAT and e.op == '-':
            if e.a.cval is not None:                  # a negative float literal is a constant too
                e.cval = -e.a.cval
            return t
        if not is_int(t):
            raise BarleyError(f'{e.op} is for numbers', e.line)
        return t

    def x_index(self, e):
        if self.is_table(e):
            raise BarleyError(f'{e.obj.name}[...] is a table, and a table is a const: const NAME = {e.obj.name}[...]',
                              e.line)
        ot = self.expr(e.obj)
        e.slice = False
        if ot is STR and len(e.idx) == 1 and e.idx[0].k == 'range':
            self.expr(e.idx[0])
            e.slice = True
            return STR
        if isinstance(ot, Gen) and ot.kind == 'grid':
            if len(e.idx) == 2:
                for i in e.idx:
                    self.index_int(i)
            elif len(e.idx) == 1:
                self.expr(e.idx[0])
                self.coerce(e.idx[0], POS)
            else:
                raise BarleyError('a grid takes g[p] or g[r, c]', e.line)
            return BOOL if ot.args[0] is BIT else ot.args[0]
        if len(e.idx) != 1:
            raise BarleyError('one index here', e.line)
        if isinstance(ot, Gen) and ot.kind == 'map':
            self.expr(e.idx[0])
            self.coerce(e.idx[0], ot.args[0])
            return ot.args[1]
        self.index_int(e.idx[0])
        if ot is STR:
            return BYTE
        if isinstance(ot, Gen) and ot.kind in ('array', 'list'):
            return BOOL if ot.args[0] is BIT else ot.args[0]
        raise BarleyError(f"{article(ot)} can't be indexed", e.line)

    def index_int(self, i):
        t = self.expr(i)
        if t is FLEX:
            t = self.settle_default(i)
        if not is_int(t):
            raise BarleyError(f'an index is a number, not {article(t)}', i.line)

    def x_dot(self, e):
        ot = self.expr(e.obj)
        name, args = e.name, e.args
        if args is None:                                         # a field or a property
            if isinstance(ot, RecordT):
                if name not in ot.index:
                    raise BarleyError(f'{article(ot)} has no field {name}', e.line)
                return ot.fields[ot.index[name]][1]
            if name == 'len' and (ot is STR or (isinstance(ot, Gen) and ot.kind in ('array', 'list', 'queue', 'map', 'heap', 'set'))):
                return WORD
            if name in ('rows', 'cols') and isinstance(ot, Gen) and ot.kind == 'grid':
                return INT
            raise BarleyError(f'{article(ot)} has no .{name}', e.line)
        sig = self.method_sig(ot, name, e)
        if sig is None:
            raise BarleyError(f'{article(ot)} has no .{name}()', e.line)
        if name == 'sort' and e.obj.k == 'name' and getattr(e.obj, 'var', None) is not None and e.obj.var.const:
            raise BarleyError(f"{e.obj.name} is a constant table and can't be changed", e.line)
        if name == 'sort' and not ordered(ot.args[0]):
            raise BarleyError('sort needs elements with an order: numbers, strs, positions, or records of them',
                              e.line)
        params, ret = sig
        if len(args) != len(params) and not (name == 'int' and len(args) <= len(params)):
            raise BarleyError(f'.{name}() takes {len(params)} argument{"s" * (len(params) != 1)}', e.line)
        for a, p in zip(args, params):
            self.expr(a)
            if p == 'text':                                       # a byte or a str
                if a.ty is not STR and a.ty is not BYTE:
                    raise BarleyError('this wants a character or a str', a.line)
            elif p == 'int':
                if a.ty is FLEX:
                    self.settle_default(a)
                elif not is_int(a.ty):
                    raise BarleyError('this wants a number', a.line)
            else:
                self.coerce(a, p)
        if ret is FLEX:
            e.cval = None                                         # s.int(): a number whose type comes from use
        return ret

    def method_sig(self, ot, name, e):
        if ot is STR:
            return {'int': (['int'], FLEX), 'ints': ([], Gen('iter', FLEX)), 'split': (['text'], Gen('iter', STR)),
                    'find': (['text'], INT), 'starts': (['text'], BOOL), 'trim': ([], STR),
                    'float': ([], FLOAT)}.get(name)
        if ot is LINES:
            return {'next': ([], STR)}.get(name)
        if isinstance(ot, Gen):
            el = ot.args[0]
            if ot.kind == 'array':
                return {'sort': ([], VOID)}.get(name)
            if ot.kind == 'list':
                el = BOOL if el is BIT else el
                return {'push': ([el], VOID), 'pop': ([], el), 'sort': ([], VOID), 'clear': ([], VOID)}.get(name)
            if ot.kind == 'queue':
                return {'put': ([el], VOID), 'get': ([], el)}.get(name)
            if ot.kind == 'heap':
                return {'push': ([el], VOID), 'pop': ([], el)}.get(name)
            if ot.kind == 'set':
                return {'add': ([el], VOID), 'del': ([el], VOID), 'clear': ([], VOID)}.get(name)
            if ot.kind == 'map':
                return {'get': ([el, ot.args[1]], ot.args[1]), 'del': ([el], VOID), 'clear': ([], VOID)}.get(name)
            if ot.kind == 'grid':                       # a grid of bits holds bools, as its indexing says (L8)
                return {'has': ([POS], BOOL), 'find': ([BOOL if el is BIT else el], POS)}.get(name)
        return None

    def x_new(self, e):
        t = self.ty(('gen', e.kind, [tx for tx in e.targs], e.line))
        if e.kind == 'grid':
            if len(e.args) not in (2, 3):
                raise BarleyError('grid[T](rows, cols[, value])', e.line)
            for a in e.args[:2]:
                self.index_int(a)
            if len(e.args) == 3:
                self.expr(e.args[2])
                self.coerce(e.args[2], BOOL if t.args[0] is BIT else t.args[0])
        else:
            if len(e.args) != 1:
                raise BarleyError(f'{e.kind}[...](capacity)', e.line)
            self.index_int(e.args[0])
        return t

    def x_call(self, e):
        name, args = e.name, e.args
        f = self.funcs.get(name)
        if f is not None and not any(name in s for s in self.scopes):
            if getattr(f, 'frame', False):
                raise BarleyError('frame runs by itself, every frame, once frames(true) starts it: it isn\'t called',
                                  e.line)
            if len(args) != len(f.params):
                raise BarleyError(f'{name} takes {len(f.params)} argument{"s" * (len(f.params) != 1)}', e.line)
            for a, (pname, _), pt in zip(args, f.params, f.ptys):
                self.expr(a)
                self.coerce(a, pt, f"{name}'s {pname}")
            e.func = f
            return f.rty
        if name in self.records or name == 'pos':
            rt = POS if name == 'pos' else self.records[name]
            if len(args) != len(rt.fields):
                raise BarleyError(f'{name}(...) takes {len(rt.fields)} values', e.line)
            for a, (_, ft) in zip(args, rt.fields):
                self.expr(a)
                self.coerce(a, ft)
            e.record = rt
            return rt
        if name in INTS or name in ('bool', 'float'):
            if len(args) != 1:
                raise BarleyError(f'{name}(x) takes one value', e.line)
            t = self.expr(args[0])
            if t is FLEX:
                self.settle_default(args[0])
            elif not (is_int(t) or t is BOOL or (t is FLOAT and name != 'bool')):
                raise BarleyError(f"can't make {article(name)} from {article(t)}", e.line)
            e.cast = {'bool': BOOL, 'float': FLOAT}.get(name) or INTS[name]
            return e.cast
        if name in SCREEN_FUNCS or name in MACHINE_FUNCS:
            params, ret = SCREEN_FUNCS.get(name) or MACHINE_FUNCS[name]
            if name == 'attr' and len(args) == 2:                 # attr(r, c) reads a square back, as BASIC's ATTR
                params, ret = [INT, INT], BYTE
            elif name == 'attr' and len(args) != 3:
                raise BarleyError('attr takes 2 values (to read a square) or 3 (to set it)', e.line)
            if len(args) != len(params):
                raise BarleyError(f'{name} takes {len(params)} value{"s" * (len(params) != 1)}', e.line)
            for nth, (a, p) in enumerate(zip(args, params)):
                t = self.expr(a)
                if p == 'level':                                  # bright: true or false, or 0, 1 or 8, as BASIC
                    if t is BOOL:
                        continue
                    if not (is_int(t) or t is FLEX):
                        raise BarleyError(f'{name} takes true or false, or 0, 1 or 8', a.line)
                    self.coerce(a, INT)
                elif p == 'flag':                                 # inverse(1) and inverse(true) both, as BASIC
                    if not (t is BOOL or is_int(t) or t is FLEX):
                        raise BarleyError(f'{name} takes true or false (or 0 or 1)', a.line)
                    if t is FLEX:
                        self.settle_default(a)
                elif p in ('addr', 'port'):                       # checked when it's used: 0..65536
                    if not (is_int(t) or t is FLEX):
                        raise BarleyError(f'{name} takes {"an address" if p == "addr" else "a port"}, a whole number',
                                          a.line)
                    if t is FLEX:
                        self.settle_default(a)
                else:
                    self.coerce(a, p, f"{name}'s values" if len(set(map(repr, params))) == 1 else
                                f"{name}'s {ORDINALS[nth]} value")
            if name == 'frames' and 'frame' not in self.funcs:
                raise BarleyError('frames turns frame do ... end on and off, and there isn\'t one', e.line)
            if name == 'fzx':                                     # a font, read when the program's compiled
                a = args[0]
                var = getattr(a, 'var', None) if a.k == 'name' else None
                if var is None or var.where != 'const' or var.cval is None:
                    raise BarleyError('fzx takes a font: a constant table, as const F = embed "font.fzx"', a.line)
                sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'z80'))
                import zxgfx
                why = zxgfx.fzx_problem(bytes(var.cval))
                if why:
                    raise BarleyError(f'fzx: {a.name} is not an FZX font: {why}', a.line)
            e.builtin = name
            return ret
        e.builtin = name
        tys = [self.expr(a) for a in args]
        if name in ('lines', 'grid', 'input'):
            if args:
                raise BarleyError(f'{name}() takes nothing', e.line)
            return {'lines': LINES, 'grid': Gen('grid', BYTE), 'input': STR}[name]
        if name == 'intern':
            self.one(e, STR)
            return WORD
        if name == 'ask':                                 # ask() or ask(prompt): a line typed at the keyboard
            if len(args) > 1:
                raise BarleyError('ask takes a prompt, or nothing', e.line)
            if args:
                self.coerce(args[0], STR)
            return STR
        if name == 'name':
            self.one(e, WORD)
            return STR
        if name == 'chr':
            self.one(e, BYTE)
            return STR
        if name == 'rev':
            if len(args) != 1 or not (isinstance(tys[0], Gen) and tys[0].kind == 'range'):
                raise BarleyError('rev(a..b) walks a range downwards', e.line)
            args[0].rev = True
            e.passthrough = True
            return tys[0]
        if name in FLOAT_FUNCS:
            if len(args) != 1:
                raise BarleyError(f'{name} takes one float', e.line)
            if tys[0] is FLEX and args[0].cval is not None:
                self.settle(args[0], FLOAT)
            elif tys[0] is not FLOAT:
                raise BarleyError(f'{name} is for floats: {name}(float(x))', e.line)
            return FLOAT
        if name in ('min', 'max') and FLOAT in tys:
            for a in args:
                if a.ty is FLEX and a.cval is not None:
                    self.settle(a, FLOAT)
                elif a.ty is not FLOAT:
                    raise BarleyError(f'{name} of a float and a {a.ty!r}', e.line)
            return FLOAT
        if name in ('min', 'max', 'gcd', 'lcm', 'mod'):
            if len(args) < 2 or (name != 'min' and name != 'max' and len(args) != 2):
                raise BarleyError(f'{name} takes {"two or more" if name in ("min", "max") else "two"} numbers', e.line)
            t = None
            for a in args:
                if a.ty is FLEX:
                    continue
                if not is_int(a.ty):
                    raise BarleyError(f'{name} is for numbers', a.line)
                t = a.ty if t is None else self.unify(t, a.ty, e.line)
            if t is None:
                t = INT
                for a in args:
                    t = self.unify(t, self.settle_default(a), e.line)
            for a in args:
                if a.ty is FLEX:
                    self.flex_with(a, t, e.line)
                    t = self.unify(t, a.ty, e.line)
            return t
        if name in ('random', 'randomize'):
            if len(args) > 1:
                raise BarleyError(f'{name} takes one whole number, or none', e.line)
            if not args:
                return WORD if name == 'random' else VOID
            t = tys[0] if tys[0] is not FLEX else self.settle_default(args[0])
            if not is_int(t):
                raise BarleyError(f'{name} takes a whole number' + (': random(n) is 0..n-1' if name == 'random'
                                                                    else ', its seed'), e.line)
            return t if name == 'random' else VOID
        if name in ('abs', 'sign'):
            if len(args) != 1:
                raise BarleyError(f'{name} takes one number', e.line)
            t = tys[0] if tys[0] is not FLEX else self.settle_default(args[0])
            if t is FLOAT:
                return FLOAT if name == 'abs' else INT
            if not is_int(t):
                raise BarleyError(f'{name} is for numbers', e.line)
            return t
        raise BarleyError(f'{name} is not defined', e.line)

    def one(self, e, t):
        if len(e.args) != 1:
            raise BarleyError(f'{e.name} takes one value', e.line)
        self.coerce(e.args[0], t)


def compare(op, a, b):
    return {'==': a == b, '!=': a != b, '<': a < b, '>': a > b, '<=': a <= b, '>=': a >= b}[op]


def tdiv(a, b, line):
    if b == 0:
        raise BarleyError('division by zero', line)
    q = abs(a) // abs(b)
    return q if (a < 0) == (b < 0) else -q


def farith(op, a, b, line):
    """floats: whatever the machine gives (here, Python's doubles)"""
    try:
        return {'+': lambda: a + b, '-': lambda: a - b, '*': lambda: a * b, '/': lambda: a / b,
                '**': lambda: math.pow(a, b)}[op]()
    except ZeroDivisionError:
        raise BarleyError('division by zero', line)
    except OverflowError:
        raise BarleyError('float overflow', line)
    except ValueError:
        raise BarleyError(f'float {op} has no answer', line)


def arith(op, a, b, t, line):
    """exact arithmetic; t is the result type (None for a constant, settled later)"""
    if t is FLOAT or isinstance(a, float) or isinstance(b, float):
        return farith(op, a, b, line)
    if op == '+':
        r = a + b
    elif op == '-':
        r = a - b
    elif op == '*':
        r = a * b
    elif op == '/':
        r = tdiv(a, b, line)
    elif op == '%':
        r = a - b * tdiv(a, b, line)
    elif op == '&':
        r = a & b
    elif op == '|':
        r = a | b
    elif op == '^':
        r = a ^ b
    elif op in ('<<', '>>'):
        if b < 0:
            raise BarleyError('negative shift count', line)
        if op == '>>':
            return a >> b
        return wrap(a << min(b, 64), t) if t else a << b        # shifts are bit operations: they wrap
    else:
        raise BarleyError(f'unknown operator {op}', line)
    if t is None:
        return r
    if op in ('&', '|', '^'):
        return wrap(r, t)
    return fit(r, t, line)


# -- the runtime's containers and text ---------------------------------------------------------------------------

NUM_RE = re.compile(rb'\d+')
FLOAT_RE = re.compile(rb'\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)')   # s.float(): what a number can be


def ints_in(s):
    """every integer in s; a minus is a sign unless it follows a digit, so 2-4 is two numbers"""
    out = []
    for m in NUM_RE.finditer(s):
        v, st = int(m.group()), m.start()
        if st > 0 and s[st - 1:st] == b'-' and not (st > 1 and s[st - 2:st - 1].isdigit()):
            v = -v
        out.append(v)
    return out


class BList:
    """every container counts the changes to which items it holds (ver), so a for walking it can stop if that
    happens under it; changing an element's value isn't such a change"""

    def __init__(self, cap, kind='list'):
        self.cap, self.items, self.kind, self.ver = cap, [], kind, 0

    def push(self, v, line):
        if len(self.items) >= self.cap:
            raise BarleyError(f'{self.kind} full ({self.cap})', line)
        self.items.append(v)
        self.ver += 1


class BQueue:
    def __init__(self, cap):
        self.cap, self.items, self.ver = cap, deque(), 0


class BMap:
    """maps iterate in insertion order, so every implementation walks them the same way"""

    def __init__(self, cap):
        self.cap, self.d, self.ver = cap, {}, 0


class BHeap:
    def __init__(self, cap):
        self.cap, self.items, self.ver = cap, [], 0


class BSet:
    """sets iterate in insertion order too"""

    def __init__(self, cap):
        self.cap, self.d, self.ver = cap, {}, 0


class BGrid:
    def __init__(self, rows, cols, fill):
        self.rows, self.cols = rows, cols
        self.cells = [[fill] * cols for _ in range(rows)]

    def check(self, r, c, line):
        if not (0 <= r < self.rows and 0 <= c < self.cols):
            raise BarleyError(f'({r}, {c}) is off the grid ({self.rows} x {self.cols})', line)


class BLines:
    def __init__(self, lines):
        self.lines, self.i = lines, 0


class Range:
    def __init__(self, a, b, rev):
        self.a, self.b, self.rev = a, b, rev

    def __iter__(self):
        return iter(range(self.b - 1, self.a - 1, -1) if self.rev else range(self.a, self.b))


# -- the interpreter ---------------------------------------------------------------------------------------------

class Break(Exception):
    pass


class Continue(Exception):
    pass


class Return(Exception):
    def __init__(self, v):
        self.v = v


class Stop(Exception):
    """stop: the program ends here, as it does at main's end"""


class Interp:
    def __init__(self, checker, text, out, need_rom=False):
        self.ck, self.out = checker, out
        self.asm_line = None                            # inside an asm function's twin: its clause's line
        self.rng = rng_seed(0)                          # random()'s state: as randomize(0), until it's seeded
        self.text = text
        self.input_lines = re.split(rb'\r\n|\n|\r', text)
        if self.input_lines and self.input_lines[-1] == b'':
            self.input_lines.pop()
        for n, ln in enumerate(self.input_lines):
            if len(ln) > 65535:
                raise BarleyError(f'input line {n + 1} is longer than 65535')
        self.globals = {}
        self.frames_on = False                              # frames(true): frame do ... end runs as frames pass
        self.interned, self.names = {}, []
        self.col = 0
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'z80'))
        import zxgfx                                       # the screen and sound's meaning
        self.zx = zxgfx
        self.machine = need_rom or checker is None or uses_machine(checker.decls)          # only then does anything need the 48K ROM
        self.screen = zxgfx.Screen() if self.machine else zxgfx.Screen(bytes(96 * 8))
        # the machine's 64K, which peek and poke see: the 48K's ROM at 0000h (poke there does nothing, as on the real
        # one), and the screen's own bytes, which the screen draws into, at 4000h (6,912) and FF58h (the 21 UDGs)
        self.memory = bytearray(65536)
        if self.machine:
            self.memory[0:0x4000] = zxgfx.rom()
        self.memory[0x4000:0x5B00] = self.screen.mem
        self.memory[0xFF58:0x10000] = self.screen.udgs
        mem = memoryview(self.memory)
        self.screen.mem, self.screen.udgs = mem[0x4000:0x5B00], mem[0xFF58:0x10000]

    def run(self):
        try:
            for d in self.ck.decls:                     # every global has its zero first, as C's statics and the
                if d.k == 'var':                        # Z80's slots do, so one read before its turn reads zero
                    self.globals[d.name] = zero(d.ty)
            for d in self.ck.decls:
                if d.k == 'var' and d.e is not None:
                    self.globals[d.name] = self.ev(d.e, {})
            self.call(self.ck.funcs['main'], [])
        except Stop:
            pass

    # -- output, as BASIC prints
    def write(self, s, screen_only=False):
        """print's text: on the virtual screen, and in the output unless it was printed at a place (screen_only)"""
        data = s.encode('latin-1')
        for ch in data:                                     # every printed byte also lands on the virtual screen
            self.screen.out(ch)
        if screen_only:
            pass
        elif hasattr(self.out, 'buffer'):                   # bytes as they are, 80h-FFh included, as C and the Z80 print
            self.out.flush()
            self.out.buffer.write(data)
        else:
            self.out.write(s)
        nl = s.rfind('\n')
        self.col = len(s) - nl - 1 if nl >= 0 else self.col + len(s)

    def failed(self, msg):
        """a failure's words on the screen, where print's text goes next, made readable as the 48K's are; main
        prints them as output"""
        for ch in msg.encode('latin-1'):
            self.screen.out(ch)
        self.screen.failed(self.col + len(msg))
        self.screen.out(10)

    def ask(self, prompt, line):
        """a line typed at the keyboard (the keys: zxgfx.Keys). On the 48K, and so here and in C, the prompt and
        the typing are display, not output: the prompt goes to stderr. On CP/M there's one console, so they're
        output, taken a key at a time as cpmask.asm takes them: a printable key echoed, DELETE or backspace
        rubbing one out (echoed as backspace, space, backspace), ENTER ending the line and a newline printed;
        ^C, or the keys running out before anything's typed, is a STOP, as it is everywhere"""
        keys = self.screen.keys
        if self.ck.target != 'cpm':
            self.out.flush()                                 # what was printed first shows first
            if hasattr(self.out, 'buffer'):
                self.out.buffer.flush()
            sys.stderr.buffer.write(prompt)
            sys.stderr.flush()
            got = keys.line() if keys else None
            self.screen.asked()
            if got is None:
                raise BarleyError('STOP in ask', line)
            if len(got) > 65535:
                raise BarleyError('the line typed is longer than 65535, too long for one str', line)
            return got
        self.write(prompt.decode('latin-1'))
        got, echo = bytearray(), []
        while True:
            b = keys.stream.read(1) if keys and keys.stream else b''
            c = b[0] if b else 0x1A                          # tnylpo reads the end of stdin as 1Ah, and so do we
            if c in (13, 10) or c == 0x1A and got:
                self.write(''.join(echo) + '\n')
                if len(got) > 65535:
                    raise BarleyError('the line typed is longer than 65535, too long for one str', line)
                return bytes(got)
            if c in (3, 0x1A):
                self.write(''.join(echo))
                raise BarleyError('STOP in ask', line)
            if c in (8, 0x7F):
                if got:
                    got.pop()
                    echo.append('\b \b')
            elif c >= 32:
                got.append(c)
                echo.append(chr(c))

    def show(self, v, t):
        if t is BOOL:
            return 'true' if v else 'false'
        if t is STR:
            return v.decode('latin-1')
        if t is FLOAT:
            return f'{v if v != 0 else 0.0:.10g}'    # the ROM has no negative zero, so -0.0 prints as 0
        if isinstance(t, RecordT):
            inner = ', '.join(self.show(x, ft) for x, (_, ft) in zip(v, t.fields))
            return f'({inner})' if t is POS else f'{t.name}({inner})'
        return str(v)

    # -- calls and statements
    def call(self, f, args):
        env = {pname: a for (pname, _), a in zip(f.params, args)}
        outer = self.asm_line
        if f.asm is not None and outer is None:
            self.asm_line = f.asm_line                  # a failure inside is the clause's: the fragment runs there
        try:
            self.block(f.body, env)
            if f.rty is not VOID:                       # run off the end of a function that has a result to give
                raise BarleyError(f'{f.name} ended without returning {article(f.rty)}', f.end_line)
        except Return as r:
            return r.v
        except BarleyError as err:
            if self.asm_line is not None and outer is None:
                err.line = self.asm_line
            raise
        finally:
            self.asm_line = outer
        return None

    def block(self, stmts, env):
        for s in stmts:
            self.stmt(s, env)

    def stmt(self, s, env):
        k = s.k
        if k == 'var':
            env[s.name] = self.ev(s.e, env) if s.e is not None else zero(s.ty)
        elif k == 'assign':                                   # the target's parts first, once, then the value:
            read, write = self.locate(s.target, env)          # left to right, as DESIGN.md says
            if s.op is None:
                write(self.ev(s.e, env))
            else:
                old = read()
                write(self.apply_bin(s.opnode, old, self.ev(s.e, env)))
        elif k == 'expr':
            self.ev(s.e, env)
        elif k == 'if':
            for cond, body in s.arms:
                if self.ev(cond, env):
                    self.block(body, env)
                    return
            self.block(s.else_, env)
        elif k == 'while':
            while self.ev(s.cond, env):
                try:
                    self.block(s.body, env)
                except Break:
                    break
                except Continue:
                    continue
        elif k == 'for':
            self.for_(s, env)
        elif k == 'case':
            v = self.ev(s.e, env)
            for vals, body in s.whens:
                if any(v == w.cval for w in vals):
                    self.block(body, env)
                    return
            self.block(s.else_, env)
        elif k == 'break':
            raise Break()
        elif k == 'continue':
            raise Continue()
        elif k == 'stop':
            raise Stop()
        elif k == 'return':
            raise Return(self.ev(s.e, env) if s.e is not None else None)
        elif k == 'assert':
            if not self.ev(s.e, env):
                raise BarleyError('assertion failed', s.line)
        elif k == 'print' and getattr(s, 'stream', 2) == 4:     # #4: FZX text, the screen's, and not output
            sc = self.screen
            for kind, e in s.items:
                if kind == 'item':
                    text = self.show(self.ev(e, env), e.ty).encode('latin-1')
                    self.screen_call(lambda: [sc.fzx_out(b) for b in text], s.line)
                    sc.temps()                          # each piece ends with stream 2 again on the 48K: TEMPS
                else:
                    y, x = self.ev(e[0], env), self.ev(e[1], env)
                    self.screen_call(lambda: sc.fzx_at(y, x), s.line)
            if s.newline:
                self.screen_call(lambda: sc.fzx_out(10), s.line)
                sc.temps()
        elif k == 'print' and getattr(s, 'stream', 2) != 2:     # #0, #1: the lower screen's, and not output
            sc = self.screen
            seen = False            # a colour item has gone by in this print: each piece after it puts the
                                    # print's temporary colours back (channel K's TEMPS starts from the border's),
                                    # from one place, as the 48K keeps them (zxlower.asm's three bytes)

            def piece(f, colour=False):         # as the 48K's bly_zx_lower ... bly_zx_upper, TEMPS at each end
                nonlocal seen
                if seen:
                    sc.set_temps(sc.lower_kept)
                else:
                    sc.lower_temps()
                seen = seen or colour
                try:
                    self.screen_call(f, s.line)
                except BarleyError:
                    sc.temps()
                    raise
                if seen:
                    sc.lower_kept = sc.get_temps()
                sc.temps()

            def put(text):
                piece(lambda: [sc.lout(b) for b in text.encode('latin-1')])
            for kind, e in s.items:
                if kind == 'item':
                    put(self.show(self.ev(e, env), e.ty))
                elif kind == 'colour':
                    v = self.ev(e.args[0], env)
                    self.screen_call(lambda: sc.check_colour(e.name, v), s.line)     # worked out first, upstairs
                    piece(lambda: self.colour(e.name, v, temp=True), colour=True)
                elif kind == 'at':
                    r, c = self.ev(e[0], env), self.ev(e[1], env)
                    self.screen_call(lambda: sc.lat(r, c), s.line)
                else:
                    put(' ' * (16 - sc.lcol % 16))
            if s.newline:
                put('\n')
        elif k == 'print':
            placed = False                                  # from the first at on, the text is the screen's alone
            colours = any(kind == 'colour' for kind, _ in s.items)
            if colours:                                     # TEMPS: a print with colour items starts from the
                self.screen.temps()                         # permanent ones, and ends with them again
            for kind, e in s.items:
                if kind == 'colour':
                    v = self.ev(e.args[0], env)
                    self.screen_call(lambda: self.colour(e.name, v, temp=True), s.line)
                    continue
                if kind == 'item':
                    self.write(self.show(self.ev(e, env), e.ty), placed)
                elif kind == 'at':
                    r, c = self.ev(e[0], env), self.ev(e[1], env)
                    self.screen_call(lambda: self.screen.at(r, c), s.line)
                    self.col = c
                    placed = True
                else:
                    self.write(' ' * (16 - self.col % 16), placed)
            if s.newline:
                self.write('\n', placed)
            if colours:
                self.screen.temps()

    def walk(self, it, t, s):
        """what for walks, one item at a time, live: a for sees element changes, and stops if the container's
        items change under it"""
        if isinstance(t, Gen) and t.kind in ('list', 'queue', 'map', 'set'):
            ver, i = it.ver, 0
            keys = list(it.d) if t.kind in ('map', 'set') else None
            while True:
                if it.ver != ver:
                    raise BarleyError(f'the {t.kind} changed while for was walking it', s.line)
                if keys is not None:
                    if i >= len(keys):
                        return
                    k = keys[i]
                    yield (k, it.d[k]) if len(s.names) == 2 else k
                else:
                    if i >= len(it.items):
                        return
                    yield it.items[i]
                i += 1
        elif isinstance(t, Gen) and t.kind == 'array':
            for i in range(len(it)):
                yield it[i]
        elif isinstance(t, Gen) and t.kind == 'grid':
            for r in range(it.rows):
                for c in range(it.cols):
                    yield (r, c)
        elif t is LINES:
            while it.i < len(it.lines):
                it.i += 1
                yield it.lines[it.i - 1]
        elif isinstance(t, Gen) and t.kind == 'iter' and t.args[0] is FLEX:
            for v in it:
                if not (s.vtys[0].lo <= v <= s.vtys[0].hi):
                    raise BarleyError(f"{v} doesn't fit in {article(s.vtys[0].name)}", s.line)
                yield v
        else:
            yield from it

    def for_(self, s, env):
        it = self.ev(s.it, env)
        for v in self.walk(it, s.it.ty, s):
            if len(s.names) == 2:
                env[s.names[0]], env[s.names[1]] = v
            else:
                env[s.names[0]] = v
            try:
                self.block(s.body, env)
            except Break:
                break
            except Continue:
                continue

    def locate(self, target, env):
        """(read, write) for an assignment's target, its parts (the container, the index or key) evaluated now,
        once, left to right; the index is checked when it's used, after the value, as every backend does"""
        k = target.k
        if k == 'name':
            if target.var.where == 'global':
                return (lambda: self.globals[target.name]), (lambda v: self.globals.__setitem__(target.name, v))
            return (lambda: env[target.name]), (lambda v: env.__setitem__(target.name, v))
        if k == 'dot':
            rd, wr = self.locate(target.obj, env)
            i = target.obj.ty.index[target.name]
            return (lambda: rd()[i]), (lambda v: (lambda rec: wr(rec[:i] + (v,) + rec[i + 1:]))(rd()))
        obj = self.ev(target.obj, env)
        ot = target.obj.ty
        if ot.kind == 'map':
            key = self.ev(target.idx[0], env)

            def rd():
                if key not in obj.d:
                    raise BarleyError(f'no key {self.show(key, ot.args[0])} in the map', target.line)
                return obj.d[key]

            def wr(v):
                if key not in obj.d:
                    if len(obj.d) >= obj.cap:
                        raise BarleyError(f'map full ({obj.cap})', target.line)
                    obj.ver += 1
                obj.d[key] = v
            return rd, wr
        if ot.kind == 'grid':
            r, c = self.grid_rc(target, env)

            def gset(v):
                obj.check(r, c, target.line)
                obj.cells[r][c] = v
            return (lambda: (obj.check(r, c, target.line), obj.cells[r][c])[1]), gset
        items = obj if ot.kind == 'array' else obj.items
        i = self.ev(target.idx[0], env)

        def check():
            if not 0 <= i < len(items):
                raise BarleyError(f'index {i} is outside 0..{len(items)}', target.line)

        def iset(v):
            check()
            items[i] = v
        return (lambda: (check(), items[i])[1]), iset

    def store(self, target, v, env):
        k = target.k
        if k == 'name':
            if target.var.where == 'global':
                self.globals[target.name] = v
            else:
                env[target.name] = v
        elif k == 'index':
            obj = self.ev(target.obj, env)
            ot = target.obj.ty
            if ot.kind == 'map':
                key = self.ev(target.idx[0], env)
                if key not in obj.d:
                    if len(obj.d) >= obj.cap:
                        raise BarleyError(f'map full ({obj.cap})', target.line)
                    obj.ver += 1
                obj.d[key] = v
            elif ot.kind == 'grid':
                r, c = self.grid_rc(target, env)
                obj.check(r, c, target.line)
                obj.cells[r][c] = v
            else:
                items = obj if ot.kind == 'array' else obj.items
                i = self.ev(target.idx[0], env)
                if not 0 <= i < len(items):
                    raise BarleyError(f'index {i} is outside 0..{len(items)}', target.line)
                items[i] = v
        elif k == 'dot':
            rec = self.ev(target.obj, env)
            i = target.obj.ty.index[target.name]
            self.store(target.obj, rec[:i] + (v,) + rec[i + 1:], env)

    def screen_call(self, f, line):
        try:
            return f()
        except self.zx.ScreenError as err:
            raise BarleyError(str(err), line)

    def colour(self, name, v, temp=False):
        """ink(v) and the rest, as a statement (the permanent colours and the temporary ones) or as an item of a
        print (temp: the temporary ones alone)"""
        sc = self.screen
        ({'inverse': sc.set_inverse, 'over': sc.set_over}.get(name) or getattr(sc, name))(v, temp=temp)

    def grid_rc(self, e, env):
        if len(e.idx) == 2:
            return self.ev(e.idx[0], env), self.ev(e.idx[1], env)
        return self.ev(e.idx[0], env)

    # -- expressions
    def ev(self, e, env):
        if e.cval is not None and e.k != 'name' or (e.k == 'name' and e.var.const):
            return e.cval
        return getattr(self, 'e_' + e.k)(e, env)

    def e_str(self, e, env):
        return e.v

    def e_name(self, e, env):
        v = e.var
        if v.where == 'global':
            return self.globals[e.name]
        return env[e.name]

    def e_range(self, e, env):
        return Range(self.ev(e.a, env), self.ev(e.b, env), e.rev)

    def e_bin(self, e, env):
        op = e.op
        if op == 'and':
            return bool(self.ev(e.a, env)) and bool(self.ev(e.b, env))
        if op == 'or':
            return bool(self.ev(e.a, env)) or bool(self.ev(e.b, env))
        a = self.ev(e.a, env)
        if op == 'in':
            return a in self.ev(e.b, env).d
        return self.apply_bin(e, a, self.ev(e.b, env))

    def apply_bin(self, e, a, b):
        op = e.op
        if op in ('==', '!=', '<', '>', '<=', '>='):
            return compare(op, a, b)
        if e.ty is POS:
            return fit(a[0] + b[0] if op == '+' else a[0] - b[0], INT, e.line), \
                fit(a[1] + b[1] if op == '+' else a[1] - b[1], INT, e.line)
        return arith(op, a, b, e.ty, e.line)

    def e_un(self, e, env):
        a = self.ev(e.a, env)
        if e.op == 'not':
            return not a
        if e.op == '-':
            return -a if e.ty is FLOAT else fit(-a, e.ty, e.line)
        return wrap(~a, e.ty)

    def e_index(self, e, env):
        obj = self.ev(e.obj, env)
        ot = e.obj.ty
        if e.slice:
            rg = self.ev(e.idx[0], env)
            if not (0 <= rg.a <= rg.b <= len(obj)):
                raise BarleyError(f'slice {rg.a}..{rg.b} is outside 0..{len(obj)}', e.line)
            return obj[rg.a:rg.b]
        if isinstance(ot, Gen) and ot.kind == 'map':
            key = self.ev(e.idx[0], env)
            if key not in obj.d:
                raise BarleyError(f'no key {self.show(key, ot.args[0])} in the map', e.line)
            return obj.d[key]
        if isinstance(ot, Gen) and ot.kind == 'grid':
            r, c = self.grid_rc(e, env)
            obj.check(r, c, e.line)
            return obj.cells[r][c]
        i = self.ev(e.idx[0], env)
        items = obj if ot is STR or ot.kind == 'array' else obj.items
        if not 0 <= i < len(items):
            raise BarleyError(f'index {i} is outside 0..{len(items)}', e.line)
        return items[i]

    def e_dot(self, e, env):
        obj = self.ev(e.obj, env)
        ot, name = e.obj.ty, e.name
        if e.args is None:
            if isinstance(ot, RecordT):
                return obj[ot.index[name]]
            if name == 'len':
                if ot is STR or ot.kind == 'array':
                    return len(obj)
                return len(obj.d) if ot.kind in ('map', 'set') else len(obj.items)
            return obj.rows if name == 'rows' else obj.cols
        args = [self.ev(a, env) for a in e.args]
        line = e.line
        if ot is STR:
            if name == 'int':
                if args:
                    found = ints_in(obj)
                    if not 0 <= args[0] < len(found):
                        raise BarleyError(f'there is no integer {args[0]} in "{obj.decode("latin-1")}"', line)
                    v = found[args[0]]
                else:
                    m = re.match(rb'\s*([-+]?\d+)', obj)
                    if not m:
                        raise BarleyError(f'"{obj.decode("latin-1")}" doesn\'t start with an integer', line)
                    v = int(m.group(1))
                if not (e.ty.lo <= v <= e.ty.hi):
                    raise BarleyError(f"{v} doesn't fit in {article(e.ty.name)}", line)
                return v
            if name == 'float':                               # the machine's own float, so too big is its own too
                m = FLOAT_RE.match(obj)
                if not m:
                    raise BarleyError(f'"{obj.decode("latin-1")}" doesn\'t start with a number', line)
                v = float(m.group(1))
                if math.isinf(v):
                    raise BarleyError(f"{m.group(1).decode('latin-1')} doesn't fit in a float", line)
                return v
            if name == 'ints':
                return ints_in(obj)
            if name == 'split':
                sep = args[0] if isinstance(args[0], bytes) else bytes([args[0]])
                if not sep:
                    raise BarleyError('split needs a separator', line)
                return obj.split(sep)
            if name == 'find':
                sep = args[0] if isinstance(args[0], bytes) else bytes([args[0]])
                return fit(obj.find(sep), INT, line)
            if name == 'starts':
                sep = args[0] if isinstance(args[0], bytes) else bytes([args[0]])
                return obj.startswith(sep)
            if name == 'trim':
                return obj.strip(b' \t')
        if ot is LINES:
            if obj.i >= len(obj.lines):
                raise BarleyError('no more input lines', line)
            obj.i += 1
            return obj.lines[obj.i - 1]
        kind = ot.kind
        if kind == 'array':
            obj.sort()
            return None
        if kind == 'list':
            if name == 'push':
                obj.push(args[0], line)
            elif name == 'pop':
                if not obj.items:
                    raise BarleyError('list empty', line)
                obj.ver += 1
                return obj.items.pop()
            elif name == 'sort':
                obj.items.sort()
                obj.ver += 1
            elif name == 'clear':
                obj.items.clear()
                obj.ver += 1
            return None
        if kind == 'queue':
            if name == 'put':
                if len(obj.items) >= obj.cap:
                    raise BarleyError(f'queue full ({obj.cap})', line)
                obj.items.append(args[0])
                obj.ver += 1
                return None
            if not obj.items:
                raise BarleyError('queue empty', line)
            obj.ver += 1
            return obj.items.popleft()
        if kind == 'heap':
            if name == 'push':
                if len(obj.items) >= obj.cap:
                    raise BarleyError(f'heap full ({obj.cap})', line)
                heapq.heappush(obj.items, args[0])
                return None
            if not obj.items:
                raise BarleyError('heap empty', line)
            return heapq.heappop(obj.items)
        if kind in ('set', 'map') and name == 'clear':      # empty again, its room kept: no new one in the arena
            obj.d.clear()
            obj.ver += 1
            return None
        if kind == 'set':
            if name == 'add':
                if args[0] not in obj.d:
                    if len(obj.d) >= obj.cap:
                        raise BarleyError(f'set full ({obj.cap})', line)
                    obj.d[args[0]] = True
                    obj.ver += 1
            elif args[0] in obj.d:
                del obj.d[args[0]]
                obj.ver += 1
            return None
        if kind == 'map':
            if name == 'get':
                return obj.d.get(args[0], args[1])
            if args[0] in obj.d:
                del obj.d[args[0]]
                obj.ver += 1
            return None
        if kind == 'grid':
            if name == 'has':
                r, c = args[0]
                return 0 <= r < obj.rows and 0 <= c < obj.cols
            for r in range(obj.rows):
                for c in range(obj.cols):
                    if obj.cells[r][c] == args[0]:
                        return (r, c)
            raise BarleyError(f'{self.show(args[0], ot.args[0])} is not on the grid', line)
        raise BarleyError(f'.{name}() is not implemented', line)

    def e_new(self, e, env):
        args = [self.ev(a, env) for a in e.args]
        t = e.ty
        if e.kind == 'grid':
            if args[0] < 0 or args[1] < 0:
                raise BarleyError('a grid has no negative sides', e.line)
            if args[0] > 32767 or args[1] > 32767:
                raise BarleyError('a grid side is at most 32767', e.line)
            return BGrid(args[0], args[1], args[2] if len(args) == 3 else zero(t.args[0]))
        if args[0] <= 0:
            raise BarleyError(f'a {e.kind} needs a capacity of at least 1', e.line)
        if args[0] > 65535:
            raise BarleyError(f'a {e.kind} holds at most 65535', e.line)
        return {'list': BList, 'queue': BQueue, 'map': BMap, 'heap': BHeap, 'set': BSet}[e.kind](args[0])

    def e_call(self, e, env):
        if hasattr(e, 'func'):
            return self.call(e.func, [self.ev(a, env) for a in e.args])
        args = [self.ev(a, env) for a in e.args]
        if hasattr(e, 'record'):
            return tuple(args)
        if hasattr(e, 'cast'):
            v = args[0]
            if e.cast is BOOL:
                return v != 0
            if e.cast is FLOAT:
                return float(v)
            if isinstance(v, float):                     # a float to a whole number: truncate, and it must fit
                if v != v or v in (math.inf, -math.inf) or not (e.cast.lo <= math.trunc(v) <= e.cast.hi):
                    raise BarleyError(f"{v:.10g} doesn't fit in {article(e.cast.name)}", e.line)
                return math.trunc(v)
            return wrap(int(v), e.cast)
        name = e.builtin
        if name in MACHINE_FUNCS:
            a = args[0]
            if not 0 <= a <= 65535:
                raise BarleyError(f'{"port" if name in ("inp", "outp") else "address"} {a} is outside 0..65536', e.line)
            if name == 'peek':
                return self.memory[a]
            if name == 'inp':                                # the ULA, the Kempston joystick, nothing (zxgfx.py)
                return self.screen.inp(a)
            if name == 'outp':
                self.screen.outp(a, args[1])
            elif a >= 0x4000:                                # poke: the ROM can't be written
                self.memory[a] = args[1]
            return None
        if name == 'frames':                                 # frame do ... end, on or off (IM 2 on the 48K)
            self.frames_on = bool(args[0])
            return None
        if name in SCREEN_FUNCS:
            sc = self.screen
            f = {'inverse': sc.set_inverse, 'over': sc.set_over}.get(name) or getattr(sc, name)
            got = self.screen_call(lambda: f(*args), e.line)
            if name in ('pause', 'ticks') and self.frames_on:   # the frames the model counts are frame's frames:
                for _ in range(args[0] if name == 'pause' else 1):   # pause(n) runs it n times, ticks() once
                    self.call(self.ck.funcs['frame'], [])
            return got
        if name == 'lines':
            return BLines(self.input_lines)
        if name == 'ask':
            return self.ask(args[0] if args else b'', e.line)
        if name == 'input':
            if len(self.text) > 65535:
                raise BarleyError('the input is longer than 65535, too long for one str', e.line)
            return self.text
        if name == 'grid':
            rows = self.input_lines
            g = BGrid(len(rows), len(rows[0]) if rows else 0, 0)
            for r, row in enumerate(rows):
                if len(row) != g.cols:
                    raise BarleyError(f'the input is not a grid: line {r + 1} is {len(row)} long, not {g.cols}',
                                      e.line)
                g.cells[r] = list(row)
            return g
        if name == 'intern':
            s = args[0]
            if s not in self.interned:
                if len(self.names) >= 65536:
                    raise BarleyError('too many names: intern holds 65536', e.line)
                self.interned[s] = len(self.names)
                self.names.append(s)
            return self.interned[s]
        if name == 'name':
            if not 0 <= args[0] < len(self.names):
                raise BarleyError(f'no name has the number {args[0]}', e.line)
            return self.names[args[0]]
        if name == 'chr':
            return bytes([args[0]])
        if name in FLOAT_FUNCS:
            try:
                return FLOAT_FUNCS[name](args[0])
            except (ValueError, OverflowError):
                raise BarleyError(f'{name}({args[0]:.10g}) has no answer', e.line)
        if name == 'rev':
            return args[0]
        t = e.ty
        if name == 'min':
            return min(args)
        if name == 'max':
            return max(args)
        if name == 'abs':
            return abs(args[0]) if t is FLOAT else fit(abs(args[0]), t, e.line)
        if name == 'sign':
            return (args[0] > 0) - (args[0] < 0)
        if name == 'mod':
            if args[1] == 0:
                raise BarleyError('mod by zero', e.line)
            return args[0] % args[1]
        if name == 'random':
            if not args:
                return rng_word(self.rng)
            if args[0] <= 0:
                raise BarleyError(f'random({args[0]}) has nothing to choose from', e.line)
            return rng_below(self.rng, args[0])
        if name == 'randomize':
            import time
            self.rng[:] = rng_seed(args[0] if args else time.time_ns() // 1000)      # none: the clock, so each run
            return None                                                             # is its own
        if name == 'gcd':
            a, b = abs(args[0]), abs(args[1])
            while b:
                a, b = b, a % b
            return fit(a, t, e.line)
        if name == 'lcm':
            a, b = abs(args[0]), abs(args[1])
            if a == 0 or b == 0:
                return 0
            g, x = a, b
            while x:
                g, x = x, g % x
            return fit(a // g * b, t, e.line)
        raise BarleyError(f'{name} is not implemented', e.line)


def uses_machine(decls):
    """does the program draw, sound, print at, peek or poke? Only those can see the screen's pixels or the ROM, so only
    they need the 48K ROM (its font, and its bytes for peek)"""
    def walk(x):
        if isinstance(x, N):
            if x.k == 'call' and (getattr(x, 'name', None) in SCREEN_FUNCS or getattr(x, 'name', None) in MACHINE_FUNCS):
                return True
            if x.k == 'print' and (any(kind == 'at' for kind, _ in x.items) or getattr(x, 'stream', 2) != 2):
                return True
            return any(walk(v) for k, v in x.__dict__.items() if k not in ('func', 'var', 'ty', 'record', 'cast'))
        if isinstance(x, (list, tuple)):
            return any(walk(v) for v in x)
        return False
    return walk(decls)


def uses_keys(decls, names=('ask', 'inkey', 'key')):
    """does the program read the keyboard (ask, inkey, key; or just those in names)? Only then does anything need
    stdin"""
    def walk(x):
        if isinstance(x, N):
            if x.k == 'call' and getattr(x, 'name', None) in names and not hasattr(x, 'func'):
                return True
            return any(walk(v) for k, v in x.__dict__.items() if k not in ('func', 'var', 'ty', 'record', 'cast'))
        if isinstance(x, (list, tuple)):
            return any(walk(v) for v in x)
        return False
    return walk(decls)


def run(src, text=b'', target='zx48', out=sys.stdout, screen=None, sound=None, keys=None):
    """screen: a .png path to save the virtual screen to at the end (and a .scr beside it); sound: a path for the
    beep log, one "ms semitone" a line; keys: what was typed (a zxgfx.Keys), or none"""
    decls = Parser(src).program()
    ck = Checker(decls, target)
    ck.check()
    it = Interp(ck, text, out, need_rom=bool(screen))
    it.screen.keys = keys
    try:
        it.run()
    except BarleyError as err:                          # a failure's words are on the screen too, as on the 48K
        it.failed(str(err))
        raise
    finally:
        if screen:
            it.screen.png(screen)
            open(os.path.splitext(screen)[0] + '.scr', 'wb').write(it.screen.scr())
        if sound:
            open(sound, 'w').write(''.join(f'{ms} {st}\n' for ms, st in it.screen.sound))


def it_keys(stdin):
    """the keyboard: stdin's keys, unless it's a terminal, where only ask() reads (a line at a time)"""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'z80'))
    import zxgfx
    return zxgfx.Keys(stdin.buffer, stdin.isatty())


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog='barley.py', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('program', metavar='PROGRAM.bly', help='the program')
    ap.add_argument('input', metavar='INPUT', nargs='?', help='its input: what lines(), grid() and input() read')
    ap.add_argument('--as', dest='target', choices=['zx48', 'cpm'], default='zx48',
                    help='the machine it is, as far as the program can tell (default zx48)')
    ap.add_argument('--screen', metavar='OUT.png',
                    help="save the Spectrum's screen at the end as a picture (and OUT.scr beside it)")
    ap.add_argument('--sound', metavar='OUT.txt', help='save a log of the notes it played')
    ap.add_argument('--check', action='store_true', help='only read and check it, for the machine --as says: '
                                                          'run nothing')
    a = ap.parse_args(argv)
    global EMBED_DIR
    EMBED_DIR = os.path.dirname(os.path.abspath(a.program))
    try:
        src = open(a.program).read()
        text = open(a.input, 'rb').read() if a.input else b''
    except OSError as err:
        sys.exit(f'barley.py: {err.filename}: {err.strerror}')
    sys.setrecursionlimit(20000)
    if a.check:
        try:
            Checker(Parser(src).program(), a.target).check()
        except BarleyError as err:
            print(err)
            sys.exit(1)
        return
    try:
        keys = None if sys.stdin is None else it_keys(sys.stdin)
        run(src, text, a.target, screen=a.screen, sound=a.sound, keys=keys)
    except BarleyError as err:
        sys.stdout.flush()
        sys.stdout.buffer.flush()
        print(err)
        sys.exit(1)
    except BrokenPipeError:                           # its reader stopped reading (bly run X.bly | head): nothing's
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())     # wrong with the program, so no traceback
        sys.exit(1)


if __name__ == '__main__':
    main(sys.argv[1:])
