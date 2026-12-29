"""
Date and time drawn into the camera's picture without decoding it.

A JPEG is a long line of small blocks. Many webcams put a restart marker after every row of them, so a row
can be read without the ones before it. In a few rows near the bottom, the blocks under the label are replaced
with blocks made here: white digits on black with rounded corners. The rest of the picture stays as it came from
the camera. To find those blocks, their row is read up to the end of the label, because each block begins where
the last one ends and has only the difference from its brightness. The label is made once a second. Decoding and
encoding every frame would keep a Pi Zero busy and the picture would get worse.
"""
from __future__ import annotations

import base64
import functools
import math
import zlib
from operator import mul
from typing import Callable

_CHARS, _CHAR_W, _CHAR_H = "0123456789.:", 24, 30
# one bit per point, row by row (drawn from the font DejaVu Sans Mono Bold)
_FONT = zlib.decompress(base64.b85decode(
    'c-pO!J&qeO423DEP>Nug(nYYmLdq0D=4Q4QzL<b1_8JU)0Rh_(Siua*@sDC8O|XLxQ&8j+^~j_(Yb(mA9Zwxsp_eOQ4BCz5$Ccgih;vV'
    '~5--$lA|{oz!XE5P3OMn!0Q?uIW5$$GD`_KT(*9ifmn@KObjU$rzy{P{sc-;qY54j5q{5;yW6I>pE^B-(eUc4jiztIOP>6p-><A{3e9x'
    'O;Uz8W~_UvxNtqc?_!GYnO;f>Q9=M(3Z%gT6U%uJb|Gylw1K4u{EBko531B=X@-7eIIG2*8ppEkRuhK*g3cr}NywT$Rld(xhLvK{+3GY'
    'zZzMrIUMI$Vq*6*>vELG=-Ag1-b+itBJP(+&_m%gkjk+iW)cvKZ3Fwha3#<1)=Om4+E`UuI+NzM?fYxeC5`<hG@kwDp>>ZTq&^t9Nx<X'
    '&<*MTZ!A~Pk!xm>`Rgd=qU6$$QLzUeU>CQlfBE&*kceah5}jOW4`_0_>la6Wc~&WS%^X'))
_BLACK, _WHITE = 16, 235
_WINDOW = 11            # how many bits of a row are looked at at once

_ZIGZAG = sorted(range(64), key=lambda i: (i // 8 + i % 8, i // 8 if (i // 8 + i % 8) % 2 else i % 8))
_DCT = [[0.5 * math.cos((2 * x + 1) * u * math.pi / 16) if u else math.sqrt(0.125) for x in range(8)]
        for u in range(8)]


@functools.lru_cache(maxsize=None)
def _glyph(char: str, full: bool) -> list[bytes]:
    """Brightness of the points of one character, row by row; half the size with smoothed edges."""
    k = _CHARS.find(char)
    size = _CHAR_W * _CHAR_H // 8
    bits = f"{int.from_bytes(_FONT[k * size:(k + 1) * size], 'big'):0{size * 8}b}" if k >= 0 else "0" * size * 8
    rows = [[int(b) for b in bits[y * _CHAR_W:(y + 1) * _CHAR_W]] for y in range(_CHAR_H)]
    span = _WHITE - _BLACK
    if full:
        return [bytes(_BLACK + span * p for p in row) for row in rows]
    return [bytes(_BLACK + span * (a[x] + a[x + 1] + b[x] + b[x + 1]) // 4 for x in range(0, _CHAR_W, 2))
            for a, b in zip(rows[::2], rows[1::2])]


def _huffman(table: bytes) -> dict[int, str]:
    """A Huffman table of a JPEG as {symbol: its code in zeros and ones}."""
    codes, code, at = {}, 0, 16
    for length, count in enumerate(table[:16], 1):
        for symbol in table[at:at + count]:
            codes[symbol] = f"{code:0{length}b}"
            code += 1
        at += count
        code <<= 1
    return codes


def _number(v: int) -> tuple[int, str]:
    """A coefficient the way a JPEG stores it: how many bits and the bits."""
    n = abs(v).bit_length()
    return n, f"{v if v > 0 else v + (1 << n) - 1:0{n}b}" if n else ""


class _Lookup(dict):
    """The answers of a function, remembered: the same few come again and again."""

    def __init__(self, answer: Callable, limit: int = 5000) -> None:
        super().__init__()
        self._answer, self._limit = answer, limit

    def __missing__(self, key):
        if len(self) >= self._limit:
            self.clear()
        self[key] = value = self._answer(key)
        return value


class _Codes:
    """Reads the blocks of one part of the picture (brightness or a colour) and writes the start of a new one."""

    def __init__(self, dc: dict[int, str], ac: dict[int, str]) -> None:
        self._dc, self._ac = {c: v for v, c in dc.items()}, {c: v for v, c in ac.items()}
        self.first = _Lookup(self.start)        # bits → (used, difference in brightness, coefficients, end of the block)
        self.more = _Lookup(self._go_on)        # bits → (used, coefficients, end of the block)
        self.one = _Lookup(lambda bits: self._go_on(bits, 0, 1))        # the same for a single code
        self.write = _Lookup(lambda diff: (lambda size, value: dc[size] + value)(*_number(diff)))

    @staticmethod
    def _code(codes: dict[str, int], bits: str, at: int) -> tuple[int, int]:
        """What the code at *at* means and where it ends. (0, 0) = the bits end sooner."""
        for end in range(at + 1, min(at + 16, len(bits)) + 1):
            if bits[at:end] in codes:
                return codes[bits[at:end]], end
        return 0, 0

    def start(self, bits: str) -> tuple[int, int, int, bool | None]:
        size, at = self._code(self._dc, bits, 0)
        value = bits[at:at + size]
        if not at or len(value) < size:
            return 0, 0, 0, None
        diff = int(value, 2) - (0 if value[0] == "1" else (1 << size) - 1) if size else 0
        used, passed, end = self._go_on(bits, at + size) if at + size < len(bits) else (at + size, 0, False)
        return used, diff, passed % 99, end and passed < 99

    def _go_on(self, bits: str, at: int = 0, limit: int = 99) -> tuple[int, int, bool]:
        """Codes of the coefficients that begin in *bits*; the value of the last one can reach further, it isn't
        needed. When there is no whole code, the answer is too many coefficients."""
        begin, passed = at, 0
        while at < len(bits) and limit:
            symbol, end = self._code(self._ac, bits, at)
            if not end:
                break
            at, limit = end + (symbol & 15), limit - 1
            if not symbol & 15 and symbol != 0xF0:
                return at, passed, True
            passed += (symbol >> 4) + 1
        return (at, passed, False) if at > begin else (at, 99, True)


@functools.lru_cache(maxsize=8)
def _codes(dc: bytes, ac: bytes) -> _Codes:
    return _Codes(_huffman(dc), _huffman(ac))


class Stamp:
    """Puts a text at the bottom of the frames of one camera."""

    def __init__(self) -> None:
        self._head = b""                        # everything in front of the picture data of the last frame
        self._kind: tuple = ()                  # the parts of it that matter
        self._known: dict[tuple, _Label | None] = {}        # None = this kind can't have a text

    @property
    def supported(self) -> bool | None:
        """Can the frames of this camera have a text? None = no frame has come yet."""
        return self._known[self._kind] is not None if self._head else None

    def apply(self, jpeg: bytes, text: str) -> bytes:
        """The frame with *text*, or the same frame when it isn't built in a way that allows it."""
        if not self._head or not jpeg.startswith(self._head):
            if not self._read(jpeg):
                return jpeg
        label = self._known[self._kind]
        if not label:
            return jpeg
        try:
            cols, rows = label.texts[text]
        except KeyError:                        # the camera's own Huffman tables don't have every symbol
            self._known[self._kind] = None
            return jpeg
        try:
            return label.put(jpeg, len(self._head), cols, rows)
        except (KeyError, IndexError, ValueError):          # a damaged frame
            return jpeg

    def _read(self, jpeg: bytes) -> bool:
        """Find where the picture data starts and what the frame is made of. False = a damaged frame."""
        parts, i, kind = [], 2, 0
        while kind != 0xDA:
            if jpeg[i:i + 1] != b"\xff" or i + 4 > len(jpeg):
                return False
            kind = jpeg[i + 1]
            if kind == 0xFF:                    # padding
                i += 1
                continue
            end = i + 2 + int.from_bytes(jpeg[i + 2:i + 4], "big")
            if not 0xE0 <= kind <= 0xEF and kind != 0xFE:       # notes of the camera don't matter
                parts.append((kind, jpeg[i + 4:end]))
            i = end
        self._head, self._kind = jpeg[:i], tuple(parts)
        if self._kind not in self._known:       # some cameras change the tables with the quality of the frame
            if len(self._known) >= 32:
                self._known.clear()
            try:
                self._known[self._kind] = _Label(parts)
            except (ValueError, IndexError, KeyError, ZeroDivisionError):       # unusual, or damaged
                self._known[self._kind] = None
        return True


class _Label:
    """The label for frames with one set of tables. ValueError = these frames can't be changed this way."""

    def __init__(self, parts: list[tuple[int, bytes]]) -> None:
        quant, huff, comps, interval, scan = {}, {}, {}, 0, []
        for kind, data in parts:
            k = 0
            if kind == 0xDB:                    # quantization tables
                while k < len(data):
                    size = 2 if data[k] >> 4 else 1
                    raw = data[k + 1:k + 1 + 64 * size]
                    quant[data[k] & 15] = [int.from_bytes(raw[n:n + size], "big") for n in range(0, len(raw), size)]
                    k += 1 + 64 * size
            elif kind == 0xC4:                  # Huffman tables
                while k < len(data):
                    size = 17 + sum(data[k + 1:k + 17])
                    huff[data[k]] = data[k + 1:k + size]
                    k += size
            elif kind in (0xC0, 0xC1):          # size of the picture and its parts
                height, width = int.from_bytes(data[1:3], "big"), int.from_bytes(data[3:5], "big")
                comps = {data[n]: (data[n + 1] >> 4, data[n + 1] & 15, data[n + 2])
                         for n in range(6, 6 + 3 * data[5], 3)}
            elif kind == 0xDD:                  # how often there is a restart marker
                interval = int.from_bytes(data, "big")
            elif kind == 0xDA:                  # which tables the picture uses
                scan = [(data[n], data[n + 1] >> 4, data[n + 1] & 15) for n in range(1, 1 + 2 * data[0], 2)]
        if not comps or len(scan) != len(comps):
            raise ValueError("progressive or unusual")
        across, down = comps[scan[0][0]][:2]
        if len(scan) == 1:
            across = down = 1                   # a grey picture has no groups of blocks
        elif (across, down) != (max(c[0] for c in comps.values()), max(c[1] for c in comps.values())):
            raise ValueError("unusual")
        # Blocks come in groups: some of brightness, then of the colours, which can be less sharp. Part 0 is the
        # brightness. *_group* has for each block its part, its place and how many points one of its points covers.
        self._parts, self._group = [], []
        for part, (c, dc, ac) in enumerate(scan):
            h, v, q = comps[c] if len(scan) > 1 else (1, 1, comps[c][2])
            if across % h or down % v or len(quant[q]) != 64 or not all(quant[q]):
                raise ValueError("unusual")
            self._parts.append((_codes(huff[dc], huff[16 | ac]), _huffman(huff[16 | ac]), quant[q]))
            self._group += [(part, x * 8 * across // h, y * 8 * down // v, across // h, down // v) for y in range(v) for x in range(h)]
        self._width, self._height = 8 * across, 8 * down                # of a group
        self._first = [next(i for i, b in enumerate(self._group) if b[0] == part) for part in range(len(scan))]
        self._last = [max(i for i, b in enumerate(self._group) if b[0] == part) for part in range(len(scan))]
        self._order = [(b[0], self._parts[b[0]][0]) for b in self._group]
        self._order = [(part, codes.first, codes.more, codes) for part, codes in self._order]
        self._cols, rows = -(-width // self._width), -(-height // self._height)
        self._half = 1 if width >= 1000 else 2
        gap = 32 // self._half
        self._rows, self._left = -(-(48 // self._half) // self._height), -(-gap // self._width)
        below = -(-(gap + rows * self._height - height) // self._height)        # the last row may reach under the picture
        self._top = rows - below - self._rows
        if interval != self._cols or self._top < 1 or self._left + self._size(19) > self._cols:
            raise ValueError("rows can't be told apart, or too small")
        self._markers = [bytes((0xFF, 0xD0 | n & 7)) for n in range(rows - 2, self._top - 2, -1)]
        self._end = self._parts[-1][1][0]                               # the code for the end of a block
        self.texts = _Lookup(self._draw, 30)    # more of them: a clip begins with older frames than somebody watches
        self._blocks = _Lookup(self._block)
        self._corners = _Lookup(self._corner)
        self._masks = _Lookup(self._mask)

    def _size(self, chars: int) -> int:
        """How many groups of blocks wide the label is."""
        return -(-(chars * _CHAR_W + 24) // (self._half * self._width))

    # ── the label ──

    def _draw(self, text: str) -> tuple[int, list[list[tuple]]]:
        """How many groups of blocks wide the label is and what is in it, by rows: (part, brightness, bits, brightness
        of the last block of that part in them). A block in a corner is seen through, so instead of its brightness
        there is what it's made of."""
        cols = self._size(len(text))
        if self._left + cols > self._cols:
            raise KeyError("doesn't fit")
        width, height = cols * self._width, self._rows * self._height
        x0, y0 = (width - len(text) * _CHAR_W // self._half) // 2, (height - _CHAR_H // self._half) // 2
        lines = [bytearray([_BLACK]) * width for _ in range(height)]
        for n, char in enumerate(text):
            x = x0 + n * _CHAR_W // self._half
            for y, row in enumerate(_glyph(char, self._half == 1), y0):
                lines[y][x:x + len(row)] = row
        out = []
        for row in range(self._rows):
            items, known = [], {}               # *known*: part → the item its last block belongs to
            for n, (part, x, y, sx, sy) in enumerate(self._group * cols):
                x, y = x + n // len(self._group) * self._width, y + row * self._height
                points = b"".join([line[x:x + 8] for line in lines[y:y + 8]]) if part == 0 else bytes([128]) * 64
                mask = self._masks[x, y, sx, sy, width, height]
                if mask:
                    items.append([part, (n, mask, points), "", None])
                    known.pop(part, None)
                    continue
                dc, ac = self._blocks[part, points]
                if part in known:
                    items[-1][2] += self._parts[part][0].write[dc - known[part][3]] + ac
                    known[part][3] = dc
                else:
                    known[part] = [part, dc, ac, dc]
                    items.append(known[part])
            out.append([tuple(i) for i in items])
        return cols, out

    def _mask(self, key: tuple[int, ...]) -> bytes | None:
        """How much of the label is in every point of a block at a rounded corner (0 to 16), None = all of it."""
        x, y, sx, sy, width, height = key
        r = 16 // self._half
        if r <= x <= width - r - 8 * sx or r <= y <= height - r - 8 * sy:
            return None
        def inside(px: float, py: float) -> bool:
            dx, dy = max(r - px, px - (width - r), 0), max(r - py, py - (height - r), 0)
            return dx * dx + dy * dy <= r * r
        mask = bytes(sum(inside(x + (i + (k + .5) / 4) * sx, y + (j + (m + .5) / 4) * sy) for m in range(4) for k in range(4))
                     for j in range(8) for i in range(8))
        return None if min(mask) == 16 else mask

    def _corner(self, key: tuple) -> tuple[int, str]:
        """A block at a corner: what isn't the label has the average brightness of the camera's block."""
        part, mask, points, level = key
        return self._blocks[part, bytes([(m * p + (16 - m) * level + 8) // 16 for m, p in zip(mask, points)])]

    def _block(self, key: tuple[int, bytes]) -> tuple[int, str]:
        """8 x 8 points → (brightness, the rest as bits)."""
        part, points = key
        _, codes, quant = self._parts[part]
        rows = [[p - 128 for p in points[y:y + 8]] for y in range(0, 64, 8)]
        half = list(zip(*([sum(map(mul, row, wave)) for wave in _DCT] for row in rows)))
        waves = [sum(map(mul, col, wave)) for wave in _DCT for col in half]
        dc, *rest = (round(waves[i] / q) for i, q in zip(_ZIGZAG, quant))
        bits, zeros = [], 0
        for v in rest:
            if not v:
                zeros += 1
                continue
            size, value = _number(v)
            bits.append(codes[0xF0] * (zeros // 16) if zeros > 15 else "")
            bits.append(codes[zeros % 16 << 4 | size] + value)
            zeros = 0
        if zeros:
            bits.append(codes[0])
        return dc, "".join(bits)

    # ── a frame ──

    def put(self, jpeg: bytes, start: int, cols: int, label: list[list[tuple]]) -> bytes:
        """The frame with the label; its picture data begin at *start*."""
        cuts, at = [], len(jpeg)
        for marker in self._markers:            # from the end up to the one in front of the label
            at = jpeg.rfind(marker, start, at)
            if at < 0:
                return jpeg
            cuts.append(at)
        cuts = cuts[-self._rows - 1:][::-1]
        out = [jpeg[:cuts[0] + 2]]
        for items, a, b in zip(label, cuts, cuts[1:]):
            out += self._row(jpeg[a + 2:b], cols, items), jpeg[b:b + 2]
        out.append(jpeg[cuts[-1] + 2:])
        return b"".join(out)

    def _row(self, data: bytes, cols: int, items: list[tuple]) -> bytes:
        whole = int.from_bytes(b"\1" + data.replace(b"\xff\0", b"\xff"), "big")
        bits, rest_bits = bin(whole)[3:], 0
        group = len(self._group)
        begin, end = self._left * group, (self._left + cols) * group        # blocks of the label
        more = self._left + cols < self._cols                               # is there anything after it?
        starts, values, full = self._read(bits, self._left + cols + more)
        now = [values[begin - group + n] for n in self._last]
        out = [bits[:starts[begin]]]
        for part, value, rest, last in items:
            if last is None:                    # a corner
                n, mask, points = value
                level = values[begin + n] * self._parts[part][2][0] // 8 + 128
                value, block = self._corners[part, mask, points, min(max(level + 2 & ~3, 0), 255)]      # fewer different ones
                rest, last = block + rest, value
            out.append(self._parts[part][0].write[value - now[part]])
            out.append(rest)
            now[part] = last
        if more:
            # The last byte is filled up with ones. They begin after the code for the end of the last block, but if
            # some blocks here have none, they may be a part of its last number: decoders skip a byte more, not less.
            tail = bits.rstrip("1")
            stop = len(tail) if not full and tail.endswith(self._end) and len(bits) - len(tail) < 8 else len(bits)
            ends = [starts[end + n] for n in self._first[1:]] + [stop]
            for part, n in enumerate(self._first):                      # the first block of each part has a new difference
                write, value = self._parts[part][0].write, values[end + n]
                old = write[value - values[end - group + self._last[part]]]
                out.append(write[value - now[part]])
                if part < len(self._first) - 1:
                    out.append(bits[starts[end + n] + len(old):ends[part]])
                else:                                                   # the rest is long, so it isn't made into text
                    rest_bits = stop - starts[end + n] - len(old)
                    whole = whole >> len(bits) - stop & (1 << rest_bits) - 1
        code = "".join(out)
        fill = -(len(code) + rest_bits) % 8
        code = ((int(code, 2) << rest_bits | (whole if rest_bits else 0)) + 1 << fill) - 1, len(code) + rest_bits + fill
        return code[0].to_bytes(code[1] // 8, "big").replace(b"\xff", b"\xff\0")

    def _read(self, bits: str, groups: int) -> tuple[list[int], list[int], bool]:
        """Where the blocks of the first *groups* begin, what brightness they have, and if some have all coefficients."""
        at, now, starts, values, full, size = 0, [0] * len(self._parts), [], [], False, _WINDOW
        for part, first, more, codes in self._order * groups:
            starts.append(at)
            used, diff, passed, end = first[bits[at:at + size]]
            if end is None:                     # a big difference doesn't fit in the window
                used, diff, passed, end = codes.start(bits[at:at + 27])
                if end is None:
                    raise ValueError("damaged")
            now[part] += diff
            values.append(now[part])
            at += used
            begin, before = at, passed
            while not end:
                used, step, end = more[bits[at:at + size]]
                at += used
                passed += step
            if passed > 62:                     # rare: a long code, or a block with all of them, it has no code for its end
                at, passed, end = begin, before, False
                while not end and passed < 63:
                    used, step, end = codes.one[bits[at:at + 16]]
                    if not used:
                        raise ValueError("damaged")
                    at += used
                    passed += step
                if passed > 63:
                    raise ValueError("damaged")
                full = full or not end
        if at > len(bits):
            raise ValueError("damaged")
        return starts, values, full
