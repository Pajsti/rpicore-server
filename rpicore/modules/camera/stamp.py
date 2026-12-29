"""
Date and time drawn into the camera's picture without decoding it.

A JPEG is a long line of small blocks. Many webcams put a restart marker after every row of them, so a row
can be read without the ones before it. The last rows are cut off and replaced with rows made here: a black
strip with white digits. Everything above it stays bit for bit as it came from the camera. The strip is made
once a second and joining it to a frame is only copying; decoding and encoding every frame would keep
a Pi Zero busy and the picture would get worse.
"""
from __future__ import annotations

import base64
import functools
import math
import zlib
from operator import mul

_CHARS, _CHAR_W, _CHAR_H = "0123456789.:", 24, 30
# one bit per point, row by row (drawn from the font DejaVu Sans Mono Bold)
_FONT = zlib.decompress(base64.b85decode(
    'c-pO!J&qeO423DEP>Nug(nYYmLdq0D=4Q4QzL<b1_8JU)0Rh_(Siua*@sDC8O|XLxQ&8j+^~j_(Yb(mA9Zwxsp_eOQ4BCz5$Ccgih;vV'
    '~5--$lA|{oz!XE5P3OMn!0Q?uIW5$$GD`_KT(*9ifmn@KObjU$rzy{P{sc-;qY54j5q{5;yW6I>pE^B-(eUc4jiztIOP>6p-><A{3e9x'
    'O;Uz8W~_UvxNtqc?_!GYnO;f>Q9=M(3Z%gT6U%uJb|Gylw1K4u{EBko531B=X@-7eIIG2*8ppEkRuhK*g3cr}NywT$Rld(xhLvK{+3GY'
    'zZzMrIUMI$Vq*6*>vELG=-Ag1-b+itBJP(+&_m%gkjk+iW)cvKZ3Fwha3#<1)=Om4+E`UuI+NzM?fYxeC5`<hG@kwDp>>ZTq&^t9Nx<X'
    '&<*MTZ!A~Pk!xm>`Rgd=qU6$$QLzUeU>CQlfBE&*kceah5}jOW4`_0_>la6Wc~&WS%^X'))
_BLACK, _WHITE = 16, 235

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


class Stamp:
    """Puts a text at the bottom of the frames of one camera."""

    def __init__(self) -> None:
        self._head = b""                        # everything in front of the picture data of the last frame
        self._kind: tuple = ()                  # the parts of it that matter
        self._known: dict[tuple, _Strip | None] = {}        # None = this kind can't have a text

    @property
    def supported(self) -> bool | None:
        """Can the frames of this camera have a text? None = no frame has come yet."""
        return self._known[self._kind] is not None if self._head else None

    def apply(self, jpeg: bytes, text: str) -> bytes:
        """The frame with *text*, or the same frame when it isn't built in a way that allows it."""
        if not self._head or not jpeg.startswith(self._head):
            if not self._read(jpeg):
                return jpeg
        strip = self._known[self._kind]
        if not strip:
            return jpeg
        try:
            return strip.put(jpeg, len(self._head), text)
        except KeyError:                        # the camera's own Huffman tables don't have every symbol
            self._known[self._kind] = None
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
                self._known[self._kind] = _Strip(parts)
            except (ValueError, IndexError, KeyError, ZeroDivisionError):       # unusual, or damaged
                self._known[self._kind] = None
        return True


class _Strip:
    """The last rows of a frame with one set of tables. ValueError = these frames can't be changed this way."""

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
                    huff[data[k]] = _huffman(data[k + 1:k + size])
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
        first, dc, ac = scan[0]
        across, down, q = comps[first]
        if len(scan) == 1:
            across = down = 1                   # a grey picture has no groups of blocks
        elif (across, down) != (max(c[0] for c in comps.values()), max(c[1] for c in comps.values())):
            raise ValueError("unusual")
        self._across, self._down, self._quant = across, down, quant[q]
        self._dc, self._ac = huff[dc], huff[16 | ac]
        self._cols, rows = -(-width // (8 * across)), -(-height // (8 * down))
        self._full = width >= 1000
        self._rows = -(-(48 if self._full else 24) // (8 * down))
        self._first = rows - self._rows
        self._seen = height - self._first * 8 * down        # the last row may reach under the picture
        if interval != self._cols or self._first < 1 or len(self._quant) != 64:
            raise ValueError("rows can't be told apart")
        self._markers = [bytes((0xFF, 0xD0 | n & 7)) for n in range(rows - 2, self._first - 2, -1)]
        # colours of a grey strip: nothing changes from block to block
        self._grey = "".join((huff[d][0] + huff[16 | a][0]) * (comps[c][0] * comps[c][1]) for c, d, a in scan[1:])
        self._blocks: dict[bytes, tuple[int, str]] = {}
        self._black = self._block(bytes([_BLACK]) * 64)
        self._rest = (self._dc[0] + self._black[1]) * (across * down) + self._grey      # black after black
        self._text, self._data = "", b""

    def put(self, jpeg: bytes, start: int, text: str) -> bytes:
        """The frame with *text* at the bottom; its picture data begin at *start*."""
        at = len(jpeg)
        for marker in self._markers:            # from the end up to the one in front of the strip
            at = jpeg.rfind(marker, start, at)
            if at < 0:
                return jpeg                     # a damaged frame
        if text != self._text:
            self._data, self._text = self._draw(text), text
        return b"".join((memoryview(jpeg)[:at + 2], self._data))

    def _draw(self, text: str) -> bytes:
        """The strip as the picture data of the last rows, with the end of the file."""
        half = 1 if self._full else 2
        left, top = 16 // half, max(0, (self._seen - _CHAR_H // half) // 2)
        mcu = 8 * self._across
        cols = min(self._cols, -(-(left + len(text) * _CHAR_W // half) // mcu))        # the ones with text
        lines = [bytearray([_BLACK]) * (cols * mcu) for _ in range(self._rows * 8 * self._down)]
        for n, char in enumerate(text):
            x = left + n * _CHAR_W // half
            for y, row in enumerate(_glyph(char, self._full), top):
                lines[y][x:x + len(row)] = row
        if len(self._blocks) > 2000:
            self._blocks.clear()
        out = bytearray()
        for row in range(self._rows):
            bits, last = [], 0
            for col in range(cols):
                for by in range(self._down):
                    y = (row * self._down + by) * 8
                    for x in range(col * mcu, (col + 1) * mcu, 8):
                        dc, ac = self._block(b"".join([line[x:x + 8] for line in lines[y:y + 8]]))
                        size, value = _number(dc - last)
                        bits.append(self._dc[size] + value + ac)
                        last = dc
                bits.append(self._grey)
            if cols < self._cols:               # the first black block may follow a brighter one
                size, value = _number(self._black[0] - last)
                bits.append(self._dc[size] + value + self._black[1])
                bits.append(self._rest[len(self._dc[0] + self._black[1]):] + self._rest * (self._cols - cols - 1))
            code = "".join(bits)
            code += "1" * (-len(code) % 8)
            out += int(code, 2).to_bytes(len(code) // 8, "big").replace(b"\xff", b"\xff\x00")
            out += bytes((0xFF, 0xD0 | self._first + row & 7)) if row < self._rows - 1 else b"\xff\xd9"
        return bytes(out)

    def _block(self, points: bytes) -> tuple[int, str]:
        """8 x 8 points → (brightness, the rest as bits). The same few blocks come again and again."""
        known = self._blocks.get(points)
        if known:
            return known
        rows = [[p - 128 for p in points[y:y + 8]] for y in range(0, 64, 8)]
        half = list(zip(*([sum(map(mul, row, wave)) for wave in _DCT] for row in rows)))
        waves = [sum(map(mul, col, wave)) for wave in _DCT for col in half]
        dc, *rest = (round(waves[i] / q) for i, q in zip(_ZIGZAG, self._quant))
        bits, zeros = [], 0
        for v in rest:
            if not v:
                zeros += 1
                continue
            size, value = _number(v)
            bits.append(self._ac[0xF0] * (zeros // 16) if zeros > 15 else "")
            bits.append(self._ac[zeros % 16 << 4 | size] + value)
            zeros = 0
        if zeros:
            bits.append(self._ac[0])
        self._blocks[points] = known = dc, "".join(bits)
        return known
