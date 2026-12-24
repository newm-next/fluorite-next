"""
Windows, workspaces and monitors, and where the layouts put things. Does not know about Wayland at all

Same numbers as fluorite.c, down to the rounding: wx, wy is the outer corner of the border, ww, wh the size of what is in there
"""
from __future__ import annotations
from typing import Any, Optional

from .conf import CASCADE, DWM, CENTERED, STACKED, SCROLLING, Theme
from .wall import Wall


def div(a: int, b: int) -> int:
    """
    As in C, towards zero
    """
    return abs(a) // abs(b) * (1 if (a >= 0) == (b > 0) else -1)


class Window:
    def __init__(self, view: Any, pid: Optional[int] = None, can_swallow: bool = False) -> None:
        self.w = view
        self.wx = 0
        self.wy = 0
        self.ww = 0
        self.wh = 0
        self.pid = pid
        # Focused, among the tiled or the floating ones of its workspace
        self.fc = False
        self.fs = False
        self.can_sw = can_swallow
        # The view swallowed by this one
        self.sw: Any = None

        # Scrolling layout, see wall.py: Place and size in tiles, None if it has not got one yet
        self.gi: Optional[float] = None
        self.gj = 0.
        self.gw = self.gh = 1.
        # While it is resized: the size its contents have got
        self.size_origin: Optional[tuple[float, float]] = None
        # Which one, position in there and how many there are. The index is about what is on top
        self.stack = (-1, 0, 1)
        self.stack_index = 0
        # Floating windows: Where on the wall, and what had been wx, wy by then
        self.fi: Optional[float] = None
        self.fj = 0.
        self.float_at = (0, 0)
        # What is displayed, border included, if that is not just wx, wy, ww, wh. scale is about the contents
        self.box: Optional[tuple[float, float, float, float]] = None
        self.scale = 1.
        # By fingers
        self.held = False

    def copy(self) -> Window:
        res = Window(self.w)
        res.__dict__.update(self.__dict__)
        return res


class Monitor:
    def __init__(self, name: str, x: int, y: int, w: int, h: int, scale: float = 1.) -> None:
        self.name = name
        self.x, self.y, self.w, self.h = x, y, w, h
        self.scale = scale
        self.ws = -1
        # Taken by bars: top, bottom, right, left
        self.st = self.sb = self.sr = self.sl = 0
        self.fixed_hidden = False

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h


class Workspace:
    def __init__(self, layout: int, mo: int) -> None:
        self.tiled: list[Window] = []
        self.floating: list[Window] = []
        self.layout = layout
        self.fs = False
        self.floating_hidden = False
        self.mo = mo
        self.wall = Wall(self)

    def windows(self) -> list[Window]:
        return self.tiled + self.floating


def usable(m: Monitor, t: Theme) -> tuple[int, int, int, int]:
    g = t.outer_gaps
    return m.x + m.sl + g, m.y + m.st + g, m.w - (m.sl + m.sr) - 2 * g, m.h - (m.st + m.sb) - 2 * g


def _place(w: Window, x: int, y: int, width: int, height: int) -> None:
    w.wx, w.wy, w.ww, w.wh = x, y, width, height
    w.box, w.scale = None, 1.


def _stacked(ws: Workspace, m: Monitor, t: Theme) -> list[Window]:
    x, y, w, h = usable(m, t)
    bw = t.border_width
    for win in ws.tiled:
        _place(win, x, y, w - 2 * bw, h - 2 * bw)
    return ws.tiled[::-1]


def _dwm(ws: Workspace, m: Monitor, t: Theme) -> list[Window]:
    x, y, w, h = usable(m, t)
    bw, igp = t.border_width, t.inner_gaps
    master_w = div(w - igp, 2) + ws.mo
    stack_w = w - igp - master_w
    _place(ws.tiled[0], x, y, master_w - 2 * bw, h - 2 * bw)

    n = len(ws.tiled) - 1
    each = div(h - (n - 1) * igp, n)
    for i, win in enumerate(ws.tiled[1:]):
        _place(win, x + master_w + igp, y + i * (each + igp), stack_w - 2 * bw, each - 2 * bw)
    return []


def _centered(ws: Workspace, m: Monitor, t: Theme) -> list[Window]:
    x, y, w, h = usable(m, t)
    bw, igp = t.border_width, t.inner_gaps
    stack_n = len(ws.tiled) - 1
    left_n, right_n = (stack_n + 1) // 2, stack_n // 2

    mw = max(100, min(div(w, 2) + ws.mo, w - 2 * igp))
    sw = div(w - mw - 2 * igp, 2)
    mx = x + sw + igp
    _place(ws.tiled[0], mx, y, mw - 2 * bw, h - 2 * bw)

    left_h = div(h - (left_n - 1) * igp, left_n) if left_n > 0 else h
    right_h = div(h - (right_n - 1) * igp, right_n) if right_n > 0 else h
    left_y = right_y = y
    last: list[Optional[Window]] = [None, None]
    for i, win in enumerate(ws.tiled[1:]):
        if i % 2 == 0:
            _place(win, x, left_y, sw - 2 * bw, left_h - 2 * bw)
            left_y += left_h + igp
        else:
            _place(win, mx + mw + igp, right_y, sw - 2 * bw, right_h - 2 * bw)
            right_y += right_h + igp
        last[i % 2] = win

    # Whatever has been lost to rounding
    for win_ in last:
        if win_ is not None and not win_.fs:
            win_.wh += (y + h) - (win_.wy + win_.wh + 2 * bw)
    return []


def _cascade(ws: Workspace, m: Monitor, t: Theme) -> list[Window]:
    x, y, w, h = usable(m, t)
    bw, igp, so = t.border_width, t.inner_gaps, t.stack_offset * 10
    master_w = div(w - igp, 2) + ws.mo
    stack_w = w - igp - master_w
    raised = []

    count = len(ws.tiled) - 1
    if count > 0:
        size_offset = (count - 1) * so
        for i, win in enumerate(ws.tiled[:0:-1]):
            p_off, s_off = div(i * so, count), div(size_offset, count)
            _place(win, x + master_w + igp + p_off, y + p_off, stack_w - bw * 2 - s_off, h - bw * 2 - s_off)
            raised += [win]
    _place(ws.tiled[0], x, y, (master_w if count > 0 else w) - bw * 2, h - bw * 2)
    return raised + [ws.tiled[0]]


def _organizer(ws: Workspace, m: Monitor, t: Theme) -> list[Window]:
    x, y, w, h = usable(m, t)
    bw, igp = t.border_width, t.inner_gaps
    n = len(ws.tiled)
    col_w = div(w - (n - 1) * igp, n)
    for i, win in enumerate(ws.tiled):
        _place(win, x + i * (col_w + igp), y, col_w - 2 * bw, h - 2 * bw)
    return []


def arrange(ws: Workspace, m: Monitor, t: Theme, organizer: bool = False) -> list[Window]:
    """
    Places the tiled windows. Returns those to be raised, in this order
    """
    if ws.layout == SCROLLING and not organizer:
        return ws.wall.arrange(m, t)
    for w in ws.floating:
        w.box, w.scale = None, 1.
    n = len(ws.tiled)
    if n == 0:
        return []
    if organizer:
        return _organizer(ws, m, t)
    if n == 1 or ws.layout == STACKED:
        return _stacked(ws, m, t)
    if ws.layout == DWM:
        return _dwm(ws, m, t)
    if ws.layout == CENTERED and n > 2:
        return _centered(ws, m, t)
    return _cascade(ws, m, t)
