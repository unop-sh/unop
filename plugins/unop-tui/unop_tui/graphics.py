"""The graph as a PNG image. It uses only the standard library.

The font has 5 x 8 points for each character. A line joins the points that touch, thus a large character stays smooth.
"""

import math
import struct
import zlib
from collections.abc import Mapping
from functools import cache

from .graph import Graph, layout

CELL_W, CELL_H = 24, 48  # pixels of one cell of the terminal, on a display with a high density
PITCH, LEFT, TOP = 4, 4, 9  # pixels between two points of a character, and its first point
LEVELS = 8
MAX_SIDE = 10_000  # pixels. Kitty refuses a larger image
RGB = tuple[int, int, int]
BACK: RGB = (18, 18, 21)
FILL: RGB = (32, 33, 38)
COLORS: Mapping[str, RGB] = {"": (232, 230, 225), "bold": (255, 255, 255), "dim": (150, 152, 160), "ok": (118, 205, 145), "warn": (240, 186, 90), "bad": (246, 110, 100)}
EDGE: RGB = (110, 113, 124)

# One byte for each column of a character, from the space to the tilde, then the ellipsis. Bit 0 is the top point.
FONT = bytes.fromhex(
    "0000000000 00005f0000 0007000700 147f147f14 242a7f2a12 2313086462 3649562050 0000070000 001c224100 0041221c00 14083e0814 08083e0808 0080600000 0808080808 0000400000 2010080402"
    "3e5149453e 00427f4000 4261514946 2141494d33 1814127f10 2745454539 3c4a494930 0171090503 3649494936 064949291e 0000440000 0080440000 0814224100 1414141414 0041221408 0201510906"
    "324979413e 7e1111117e 7f49494936 3e41414122 7f4141413e 7f49494941 7f09090901 3e4149497a 7f0808087f 00417f4100 2040413f01 7f08142241 7f40404040 7f0204027f 7f0408107f 3e4141413e"
    "7f09090906 3e4151215e 7f09192946 4649494931 01017f0101 3f4040403f 1f2040201f 3f4038403f 6314081463 0708700807 6151494543 007f414100 0204081020 0041417f00 0402010204 8080808080"
    "0001020400 2054545478 7f48444438 3844444428 384444487f 3854545418 087e090102 18a4a4a47c 7f08040478 00447d4000 4080847d00 7f10284400 00417f4000 7c04780478 7c08040478 3844444438"
    "fc24242418 18242424fc 7c08040408 4854545424 043f444020 3c4040207c 1c2040201c 3c4030403c 4428102844 1ca0a0a07c 4464544c44 0008364100 00007f0000 0041360800 1008102010 4000400040".replace(" ", ""))
CHARS = {chr(32 + index) if index < 95 else "…": FONT[index * 5:index * 5 + 5] for index in range(96)}


def supported(graph: Graph) -> bool:
    """The font has each character of the graph."""
    return all(char in CHARS for node in graph.nodes.values() for text in (node.title, *(line for line, _ in node.lines)) for char in text)


@cache
def _stroke(dx: int, dy: int) -> tuple[tuple[int, int, int], ...]:
    """The pixels of a round line from (0, 0) to the next point, with the strength of each one."""
    found = []
    for y in range(-3, PITCH + 4):
        for x in range(-3 - PITCH, PITCH + 4):
            length = dx * dx + dy * dy
            along = max(0.0, min(1.0, (x * dx + y * dy) / length)) if length else 0.0
            strength = round((LEVELS - 1) * max(0.0, min(1.0, 2.3 - math.hypot(x - along * dx, y - along * dy))))
            if strength:
                found.append((x, y, strength))
    return tuple(found)


@cache
def _glyph(char: str) -> tuple[tuple[int, bytes], ...]:
    """The rows of a character that have pixels: the number of the row, and one level for each pixel."""
    columns = CHARS.get(char, CHARS["?"])
    points = {(x, y) for x in range(5) for y in range(8) if columns[x] >> y & 1}
    rows = [bytearray(CELL_W) for _ in range(CELL_H)]
    for x, y in points:
        near = [(1, 0)] * ((x + 1, y) in points) + [(0, 1)] * ((x, y + 1) in points)
        near += [(side, 1) for side in (-1, 1) if (x + side, y + 1) in points and (x + side, y) not in points and (x, y + 1) not in points]  # no corner is filled
        for dx, dy in near or [(0, 0)]:
            for px, py, strength in _stroke(dx * PITCH, dy * PITCH):
                column, row = LEFT + x * PITCH + px, TOP + y * PITCH + py
                if 0 <= column < CELL_W:
                    rows[row][column] = max(rows[row][column], strength)
    return tuple((index, bytes(row)) for index, row in enumerate(rows) if any(row))


class Canvas:
    """One byte for each pixel: a color of the palette."""

    def __init__(self, width: int, height: int) -> None:
        self.width, self.height = width, height
        self.palette: dict[RGB, int] = {BACK: 0}
        self.rows = [bytearray(width) for _ in range(height)]
        self.ramps: dict[tuple[RGB, RGB], bytes] = {}

    def ramp(self, front: RGB, back: RGB) -> bytes:
        """A table from the strength of a pixel to its color."""
        if (front, back) not in self.ramps:
            mixed = [tuple(round(b + (f - b) * level / (LEVELS - 1)) for f, b in zip(front, back)) for level in range(LEVELS)]
            self.ramps[front, back] = bytes(self.palette.setdefault((r, g, b), len(self.palette)) for r, g, b in mixed) + bytes(256 - LEVELS)
        return self.ramps[front, back]

    def fill(self, x: int, y: int, width: int, height: int, color: RGB) -> None:
        line = self.ramp(color, BACK)[LEVELS - 1:LEVELS] * width
        for row in self.rows[y:y + height]:
            row[x:x + width] = line

    def panel(self, x: int, y: int, width: int, height: int, color: RGB, back: RGB, radius: int) -> None:
        """A rectangle with round corners."""
        table = self.ramp(color, back)
        for index in range(height):
            deep = max(radius - index, radius - (height - 1 - index), 0)
            line = bytearray(table[LEVELS - 1:LEVELS] * width)
            if deep:
                for column in range(radius):
                    strength = max(0.0, min(1.0, radius + 0.5 - math.hypot(radius - column, deep)))
                    level = round(strength * (LEVELS - 1))
                    for place in (column, width - 1 - column):
                        line[place] = table[level] if level else self.rows[y + index][x + place]
            self.rows[y + index][x:x + width] = line

    def text(self, x: int, y: int, text: str, color: RGB) -> None:
        table = self.ramp(color, FILL)
        for char in text:
            for index, levels in _glyph(char):
                self.rows[y + index][x:x + CELL_W] = levels.translate(table)
            x += CELL_W

    def png(self) -> bytes:
        def chunk(kind: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        colors = b"".join(bytes(color) for color in self.palette)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 3, 0, 0, 0)) + chunk(b"PLTE", colors)
                + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row for row in self.rows), 6)) + chunk(b"IEND", b""))


def render(graph: Graph, columns: int) -> tuple[bytes, int, int] | None:
    """The image, and its columns and rows in the terminal. None: there is nothing to show, or the image is too large."""
    found = layout(graph, columns)
    wide, high = found.width + 2, found.height
    if not found.boxes or max(wide * CELL_W, high * CELL_H) > MAX_SIDE:
        return None
    canvas = Canvas(wide * CELL_W, high * CELL_H)
    for x1, y1, x2, y2 in found.lines:
        left, top = (x1 + 1) * CELL_W + CELL_W // 2 - 1, y1 * CELL_H + CELL_H // 2 - 1
        above, below = (CELL_H // 2, CELL_H // 2) if x1 == x2 else (0, 0)  # a vertical line touches the boxes
        if x1 == x2 and any(row == y1 and first <= x1 <= last for first, row, last, end in found.lines if first != last and row == end):
            above = 0  # it starts at a horizontal line
        if x1 == x2 and any(row == y2 and first <= x1 <= last for first, row, last, end in found.lines if first != last and row == end):
            below = 0
        canvas.fill(left, top - above, (x2 - x1) * CELL_W + 3, (y2 - y1) * CELL_H + 3 + above + below, EDGE)
    for x, y in found.arrows:
        for index in range(14):
            canvas.fill((x + 1) * CELL_W + CELL_W // 2 - 13 + index, (y + 1) * CELL_H - 16 + index, 27 - 2 * index, 1, EDGE)
    for box in found.boxes:
        assert box.node
        x, y, width, height = (box.x + 1) * CELL_W, box.y * CELL_H, box.width * CELL_W, box.height * CELL_H
        color = {"": EDGE, "dim": EDGE}.get(box.node.tone, COLORS[box.node.tone or "dim"])
        canvas.panel(x, y, width, height, color, BACK, 14)
        canvas.panel(x + 3, y + 3, width - 6, height - 6, FILL, color, 11)
        for index, (text, tone) in enumerate([(box.node.title, "bold"), *box.node.lines], 1):
            room = box.width - 4
            canvas.text(x + 2 * CELL_W, y + index * CELL_H, text if len(text) <= room else text[:room - 1] + "…", COLORS[tone])
    return canvas.png(), wide, high
