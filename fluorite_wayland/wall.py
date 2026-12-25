"""
The scrolling layout: newm within a workspace.

Windows are on a wall without any limits, which is divided into tiles. The screen shows a square part of it, size x size tiles
starting at (i, j). See LICENSE.newm: This is WorkspaceState and ViewState of newm, https://github.com/newm-next/newm-next:

    Copyright (c) 2018 Iliya Bozhinov, Copyright (c) 2023 Atharv "atha" Gupte, Copyright (c) 2024 newm-next organisation (MIT License)

Unlike there, everything belongs to one of the ten workspaces, and there are no blocks.
"""
from __future__ import annotations
from typing import Optional, TYPE_CHECKING

import math
from itertools import product

if TYPE_CHECKING:
    from .conf import Theme
    from .model import Monitor, Window, Workspace

Rect = tuple[float, float, float, float]
EMPTY = 1000000.


def place_of(w: Window) -> Rect:
    assert w.gi is not None
    return w.gi, w.gj, w.gw, w.gh


class Wall:
    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self.i = -.5
        self.j = -.5
        self.size = 2.
        # Windows keep the size they have with this one, and are just drawn larger or smaller
        self.size_origin: Optional[float] = None
        # Those which have been inserted for a window to be as wide as it is high
        self.rows: list[int] = []
        self.cols: list[int] = []
        # i, j, size before, and i, j, size in fullscreen
        self.fullscreen: Optional[tuple[float, float, float, float, float, float]] = None
        # i, j, size, size_origin before
        self.overview: Optional[tuple[float, float, float, Optional[float]]] = None

        # Fingers are on it: Whatever is there right now is shown, no matter if it is allowed to be like this
        self.live = False
        # Of the workspace, to have floating windows in terms of tiles
        self.width = 1280.
        self.height = 720.

    def copy(self, ws: Workspace) -> Wall:
        res = Wall(ws)
        res.__dict__.update({**self.__dict__, 'ws': ws, 'rows': list(self.rows), 'cols': list(self.cols), 'live': False})
        return res

    def tiles(self) -> list[Window]:
        return [w for w in self.ws.tiled if w.gi is not None]

    """
    Information
    """
    def extent(self) -> Rect:
        """
        First and last one, i.e. all of them are 0 for a window on the first tile
        """
        rects = [place_of(w) for w in self.tiles()]
        if not self.ws.floating_hidden:
            rects += [(w.fi, w.fj, w.ww * self.size / self.width, w.wh * self.size / self.height) for w in self.ws.floating if w.fi is not None]
        if len(rects) == 0:
            return 0., 0., 0., 0.
        return min(r[0] for r in rects), min(r[1] for r in rects), max(r[0] + r[2] - 1 for r in rects), max(r[1] + r[3] - 1 for r in rects)

    def is_free(self, i: int, j: int) -> bool:
        return not any(math.floor(a) <= i <= math.ceil(a + w - 1) and math.floor(b) <= j <= math.ceil(b + h - 1)
                       for a, b, w, h in map(place_of, self.tiles()))

    def find_place(self, w: int, h: int, focused: Optional[Window]) -> tuple[int, int]:
        """
        While there is more to see than there are windows: right of them, then below. After that the first free tile on the screen, or
        next to the focused window
        """
        if len(self.tiles()) == 0:
            return 0, 0
        min_i, min_j, max_i, max_j = [math.floor(x) for x in self.extent()]
        i0, j0 = math.floor(self.i), math.floor(self.j)
        i1, j1 = math.ceil(self.i + self.size - 1), math.ceil(self.j + self.size - 1)
        if i1 - i0 > max_i - min_i:
            return max_i + 1, max(min_j, j0)
        if j1 - j0 > max_j - min_j:
            return max(min_i, i0), max_j + 1

        for j, i in product(range(j0, math.ceil(self.j + self.size)), range(i0, math.ceil(self.i + self.size))):
            if all(self.is_free(ip, jp) for jp, ip in product(range(j, j + h), range(i, i + w))):
                return i, j
        a, b, c, _ = place_of(focused) if focused is not None and focused.gi is not None else (0., 0., 1., 1.)
        i, j = round(a + c), round(b)
        while not self.is_free(i, j):
            i += 1
        return i, j

    def next(self, w: Window, di: int, dj: int) -> Optional[Window]:
        """
        In this direction. The window itself if it is not entirely there to be seen
        """
        i, j, gw, gh = place_of(w)
        if (i + gw > self.i + self.size and di > 0) or (i < self.i and di < 0) or (j + gh > self.j + self.size and dj > 0) or (j < self.j and dj < 0):
            return w
        best = min(self.tiles(), key=lambda o: _score(place_of(w), di, dj, place_of(o)), default=None)
        return best if best is not None and _score(place_of(w), di, dj, place_of(best)) < 1000. else None

    def closest(self, i: float, j: float) -> Optional[Window]:
        """
        To the center of a window which has been closed
        """
        return min(self.tiles(), key=lambda w: (place_of(w)[0] + w.gw / 2 - i)**2 + (w.gj + w.gh / 2 - j)**2, default=None)

    """
    Rules, applied whenever nothing is moving
    """
    def settle(self) -> None:
        self.constrain()
        self._validate_fullscreen()
        self.validate_stacks()

    def constrain(self) -> None:
        """
        Something is in the center if it is smaller than the screen. There is nothing to see beyond the last window, and
        there are no empty rows and columns in between
        """
        shift_i = shift_j = 0
        used_cols: set[int] = set()
        used_rows: set[int] = set()
        for w in self.tiles():
            i, j, gw, gh = [round(x) for x in place_of(w)]
            used_cols.update(range(i, i + gw))
            used_rows.update(range(j, j + gh))
        for j in reversed([x for x in range(min(used_rows, default=0), max(used_rows, default=0)) if x not in used_rows]):
            self._remove_row(j)
            shift_j += j < self.j
        for i in reversed([x for x in range(min(used_cols, default=0), max(used_cols, default=0)) if x not in used_cols]):
            self._remove_col(i)
            shift_i += i < self.i
        if shift_i or shift_j:
            # What can be seen stays there
            self.i -= shift_i
            self.j -= shift_j
            if self.fullscreen is not None:
                f = self.fullscreen
                self.fullscreen = f[0] - shift_i, f[1] - shift_j, f[2], f[3] - shift_i, f[4] - shift_j, f[5]

        min_i, min_j, max_i, max_j = self.extent()
        a, b, c, d = math.floor(min_i), math.floor(min_j), math.ceil(max_i), math.ceil(max_j)
        n, m = c - a + 1, d - b + 1
        self.i = a + .5 * n - .5 * self.size if self.size > n else min(max(self.i, a), c - self.size + 1)
        self.j = b + .5 * m - .5 * self.size if self.size > m else min(max(self.j, b), d - self.size + 1)

    def _remove_col(self, i: int) -> None:
        for w in self.tiles():
            assert w.gi is not None
            if w.gi >= i:
                w.gi -= 1
            elif w.gi + w.gw - 1 >= i:
                w.gw = max(1, w.gw - 1)

    def _remove_row(self, j: int) -> None:
        for w in self.tiles():
            if w.gj >= j:
                w.gj -= 1
            elif w.gj + w.gh - 1 >= j:
                w.gh = max(1, w.gh - 1)

    def _insert_col(self, i: int) -> None:
        for w in self.tiles():
            assert w.gi is not None
            if w.gi >= i:
                w.gi += 1
            elif w.gi + w.gw - 1 >= i:
                w.gw += 1
        self.cols += [i]

    def _insert_row(self, j: int) -> None:
        for w in self.tiles():
            if w.gj >= j:
                w.gj += 1
            elif w.gj + w.gh - 1 >= j:
                w.gh += 1
        self.rows += [j]

    def _remove_inserted(self, i: float, j: float) -> tuple[int, int]:
        """
        How many of them there have been before i and j
        """
        res = sum(1 for x in self.cols if x <= i), sum(1 for x in self.rows if x <= j)
        for x in sorted(self.rows, reverse=True):
            self._remove_row(x)
        for x in sorted(self.cols, reverse=True):
            self._remove_col(x)
        self.rows, self.cols = [], []
        return res

    def _validate_fullscreen(self) -> None:
        """
        Moving on to another window of the same size keeps it, everything else does not
        """
        if self.fullscreen is None or self.overview is not None:
            return
        i, j, size = self.fullscreen[3:]
        moved, scaled = abs(self.i - i) + abs(self.j - j) > .01, abs(self.size - size) > .01
        if not moved and not scaled:
            return
        if not scaled:
            for w in self.tiles():
                a, b, gw, gh = place_of(w)
                if abs(gw - self.size) + abs(gh - self.size) + abs(a - self.i) + abs(b - self.j) < .01:
                    self.fullscreen = (*self.fullscreen[:3], a, b, size)
                    return
        self.fullscreen = None
        di, dj = self._remove_inserted(round(self.i), round(self.j))
        self.i -= di
        self.j -= dj
        self.constrain()

    def validate_stacks(self, top: Optional[Window] = None) -> None:
        """
        Windows on top of each other are shifted a bit, for all of them to be seen
        """
        def beside(a: float, n: float, b: float, m: float) -> bool:
            return not ((b - .2 <= a < b + m - .8) or (a - .2 <= b < a + n - .8))

        def overlap(p: Rect, q: Rect) -> bool:
            return not beside(p[0], p[2], q[0], q[2]) and not beside(p[1], p[3], q[1], q[3])

        stacks: list[list[Window]] = []
        for w in self.tiles():
            touching = [s for s in stacks if any(overlap(place_of(w), place_of(o)) for o in s)]
            stacks = [s for s in stacks if s not in touching] + [[w] + [o for s in touching for o in s]]
        for n, stack in enumerate(stacks):
            if top is not None and top in stack:
                top.stack_index = max(w.stack_index for w in stack) + 1
            stack.sort(key=lambda w: w.stack_index)
            for k, w in enumerate(stack):
                w.stack = n, k, len(stack)

    """
    Changes
    """
    def add(self, w: Window, focused: Optional[Window], min_size: tuple[int, int] = (0, 0)) -> None:
        """
        New ones take a single tile, unless they need more
        """
        self.set_overview(False)
        gw = max(1, math.ceil(min_size[0] * self.size / self.width))
        gh = max(1, math.ceil(min_size[1] * self.size / self.height))
        w.gi = None
        i, j = self.find_place(gw, gh, focused)
        w.gi, w.gj, w.gw, w.gh = float(i), float(j), float(gw), float(gh)
        self.focus(w)
        self.validate_stacks(w)

    def focus(self, w: Window) -> None:
        """
        As little as possible to see all of it
        """
        if w.gi is None:
            return
        i, j, gw, gh = place_of(w)
        self.size = max(self.size, gw, gh)
        self.i = max(min(self.i, i), i + gw - self.size)
        self.j = max(min(self.j, j), j + gh - self.size)

    def move(self, w: Window, di: int, dj: int) -> None:
        if w.gi is not None:
            w.gi += di
            w.gj += dj
            self.focus(w)
            self.validate_stacks(w)

    def resize(self, w: Window, dw: int, dh: int) -> None:
        """
        A window which cannot get any smaller grows to the other side
        """
        if w.gi is None:
            return
        w.gw += dw
        w.gh += dh
        if w.gw <= 0:
            w.gw = 2
            w.gi -= 1
        if w.gh <= 0:
            w.gh = 2
            w.gj -= 1
        self.focus(w)
        self.validate_stacks(w)

    def zoom(self, delta: int) -> None:
        self.size = float(max(1, round(self.size) + delta))

    def set_overview(self, on: bool, focused: Optional[Window] = None) -> None:
        if on == (self.overview is not None):
            return
        if on:
            a, b, c, d = self.extent()
            self.overview = self.i, self.j, self.size, self.size_origin
            self.size_origin = self.size
            self.size = max(c - a, d - b) + 3
            self.i = a - (self.size - (c - a + 1)) / 2
            self.j = b - (self.size - (d - b + 1)) / 2
        elif self.overview is not None:
            self.i, self.j, self.size, self.size_origin = self.overview
            self.overview = None
            if focused is not None:
                self.focus(focused)

    def enter_fullscreen(self, w: Window) -> None:
        """
        It just fills the screen, the wall is still there
        """
        i, j, gw, gh = [round(x) for x in place_of(w)]
        size = max(gw, gh)
        self.fullscreen = self.i, self.j, self.size, i, j, size
        self.i, self.j, self.size = float(i), float(j), float(size)
        for n in range(gw, size):
            self._insert_col(i + n)
        for n in range(gh, size):
            self._insert_row(j + n)
        w.gw = w.gh = float(size)

    def leave_fullscreen(self, stay: bool = False) -> None:
        if self.fullscreen is None:
            return
        if not stay:
            i, j, size = self.fullscreen[:3]
            if not i <= self.i <= i + size - 1 or not j <= self.j <= j + size - 1:
                # Has moved on meanwhile
                i, j = self.i, self.j
            self.i, self.j, self.size = i, j, size
        self.fullscreen = None
        self._remove_inserted(0, 0)

    def covers(self, w: Window) -> bool:
        """
        Whether this is the window in fullscreen
        """
        return self.fullscreen is not None and self.overview is None and w.gi is not None and \
            abs(w.gi - self.i) + abs(w.gj - self.j) + abs(w.gw - self.size) + abs(w.gh - self.size) < .01

    """
    On the screen
    """
    def area(self, m: Monitor, t: Theme) -> Rect:
        """
        Where the tiles are. Each of them has got inner_gaps to its right and below, those of the last ones are not part of the screen
        """
        if self.is_full():
            return m.x, m.y, m.w, m.h
        g, igp = t.outer_gaps, t.inner_gaps
        return m.x + m.sl + g, m.y + m.st + g, max(1, m.w - m.sl - m.sr - 2 * g + igp), max(1, m.h - m.st - m.sb - 2 * g + igp)

    def is_full(self) -> bool:
        return self.fullscreen is not None and self.overview is None

    def arrange(self, m: Monitor, t: Theme) -> list[Window]:
        x0, y0, width, height = self.area(m, t)
        self.width, self.height = width, height
        for w in self.ws.tiled:
            if w.gi is None:
                self.add(w, next((o for o in self.ws.tiled if o.fc and o is not w), None))
        self._anchor_floating(x0, y0)
        if not self.live:
            self.settle()

        full = self.is_full()
        gap = 0 if full else t.inner_gaps
        border = 0 if full else t.border_width
        origin = self.size_origin if self.size_origin is not None else self.size
        s = origin / self.size
        ratio = width / height

        for w in self.ws.tiled:
            i, j, gw, gh = place_of(w)
            wo, ho = w.size_origin if w.size_origin is not None else (gw, gh)
            _, at, n = w.stack
            if n > 1 and not full:
                i, j = i + .05 * at / (n - 1), j + .05 * ratio * at / (n - 1)
                gw, gh, wo, ho = gw - .05, gh - .05 * ratio, wo - .05, ho - .05 * ratio
            w.box = (x0 + (i - self.i) * width / self.size, y0 + (j - self.j) * height / self.size,
                     max(1., gw * width / self.size - gap * s), max(1., gh * height / self.size - gap * s))
            w.ww = max(1, round(wo * width / origin - gap) - 2 * border)
            w.wh = max(1, round(ho * height / origin - gap) - 2 * border)
            w.wx, w.wy = round(w.box[0]), round(w.box[1])
            w.scale = s

        for w in self.ws.floating:
            assert w.fi is not None
            x, y = x0 + (w.fi - self.i) * width / self.size, y0 + (w.fj - self.j) * height / self.size
            w.wx, w.wy = round(x), round(y)
            w.float_at = w.wx, w.wy
            w.box = (x, y, (w.ww + 2 * t.border_width) * s, (w.wh + 2 * t.border_width) * s)
            w.scale = s
        return [w for w in self.ws.tiled if w.fc]

    def _anchor_floating(self, x0: float, y0: float) -> None:
        """
        They are on the wall as well. Whenever somebody has put one somewhere else that is where it belongs
        """
        for w in self.ws.floating:
            if w.fi is None or w.float_at != (w.wx, w.wy):
                w.fi = self.i + (w.wx - x0) * self.size / self.width
                w.fj = self.j + (w.wy - y0) * self.size / self.height
                w.float_at = w.wx, w.wy


def _score(p: Rect, di: int, dj: int, q: Rect) -> float:
    """
    How far it is from p to q in this direction, 1000 if it is not there at all
    """
    if p == q:
        return 1000.
    (i1, j1, w1, h1), (i2, j2, w2, h2) = p, q
    if di < 0:
        di, i1, i2 = -di, -i1 - w1, -i2 - w2
    if dj < 0:
        dj, j1, j2 = -dj, -j1 - h1, -j2 - h2
    if dj == 1 and di == 0:
        di, dj = 1, 0
        i1, j1, w1, h1 = j1, i1, h1, w1
        i2, j2, w2, h2 = j2, i2, h2, w2

    d_i = i2 - (i1 + w1)
    if d_i < 0:
        return 1000.
    if dj == 1:
        d_j = j2 - (j1 + h1)
        return d_i + d_j if d_j >= 0 else 1000.
    if j2 >= j1 + h1:
        return d_i + j2 - (j1 + h1)
    if j1 >= j2 + h2:
        return d_i + j1 - (j2 + h2)
    return d_i - 1
