"""
What fingers do on the wall, as in newm (https://github.com/newm-next/newm-next, MIT License, see wall.py):

    three                   scroll
    four, up or down        zoom out or in. To the side: another workspace, which newm does not have
    five                    launcher
    Super and one           move the focused window
    Super and two           resize it. A wheel does so as well, and moving the pointer with the right button

Everything follows the fingers with some inertia (Lowpass), is drawn towards the tiles (Snap), and can be thrown.
"""
from __future__ import annotations
from typing import Any, Callable, Optional, TYPE_CHECKING

import math
import time
from threading import Thread, Condition
import logging

from .conf import SCROLLING
from .model import Window, Workspace

if TYPE_CHECKING:
    from .compositor import Compositor

logger = logging.getLogger(__name__)

# Pixels of the pointer which are one unit, which gets multiplied by the factors of the configuration
UNIT = 800.
RATE = 120.
MIN_DIST = .05
TIME_SCALE = .3
# Tiles per second it takes to get one further, two, ..
THROW = [1., 5., 15.]


class Snap:
    """
    One dimension: Where something is for x, which is where the fingers are. It rather stays at whole numbers (the more so for a
    larger snap), and does not get further than beyond outside of low and high
    """
    def __init__(self, low: float, high: float, start: float, beyond: float, snap: float) -> None:
        self.low, self.high = int(low), int(high)
        self.start = start
        self.beyond = beyond
        self.snap = snap
        # It might have been outside from the beginning
        self._outside = True
        self._last: Optional[tuple[float, float, float]] = None
        self._speed = 0.

    def _bounds(self, x: float) -> tuple[int, int]:
        if self.low <= x <= self.high:
            self._outside = False
        if not self._outside:
            return self.low, self.high
        return min(self.low, math.floor(x)), max(self.high, math.ceil(x))

    def _towards(self, y: float) -> float:
        return 0. if y <= 0. else 1. if y >= 1. else 1. / (1. + ((1. - y) / y)**self.snap)

    def at(self, x: float) -> float:
        low, high = self._bounds(x)
        t = time.time()
        if x < low:
            if self.snap == 1:
                res = low - self._soft(low - x)
            else:
                res = low - self.beyond + self.beyond * self._towards(x - low + 1)
        elif x < high:
            res = math.floor(x) + self._towards(x - math.floor(x))
        elif self.snap == 1:
            res = high + self._soft(x - high)
        else:
            res = high + self.beyond * self._towards(x - high)
        if self._last is not None and t > self._last[0]:
            self._speed = (x - self._last[1]) / (t - self._last[0])
        self._last = t, x, res
        return res

    def _soft(self, y: float) -> float:
        return self.beyond * (1. - 1. / (1. + y / self.beyond)) if self.beyond > 0. else 0.

    def final(self, furthest: float = 1. - MIN_DIST) -> tuple[int, float]:
        """
        Where it comes to rest, and how long that takes
        """
        if self._last is None:
            return round(self.start), 0.
        base, p = self._last[2], self._speed
        low, high = self._bounds(base)
        candidates = [round(base)]
        if p != 0.:
            sign = 1 if p > 0. else -1
            x = candidates[0] + sign
            while (x - base) * sign < furthest:
                candidates += [x]
                x += sign
        at = sum(1 for limit in THROW if abs(p) >= limit)
        end = min(high, max(low, candidates[min(at, len(candidates) - 1)]))
        distance = abs(base - end)
        return end, min(distance * TIME_SCALE, distance / max(abs(p), .01))


class Hysteresis:
    """
    Contents change their size at some point on the way to the next number, but not back and forth
    """
    def __init__(self, amount: float, start: float) -> None:
        self._amount = amount
        self._at = round(start)

    def __call__(self, value: float) -> int:
        i, j = math.floor(value), math.ceil(value)
        if self._at not in (i, j):
            self._at = round(value)
        if value - i + self._amount < j - value and self._at == j:
            self._at = i
        if j - value + self._amount < value - i and self._at == i:
            self._at = j
        return self._at


class Overlay:
    """
    Something fingers are about. All of these are called with the mutex held
    """
    def __init__(self, wm: Compositor, ws: Workspace) -> None:
        self.wm = wm
        self.ws = ws
        self.wall = ws.wall
        self.done = False

    def begin(self, kind: str) -> bool:
        """
        Another gesture, False if this is something else
        """
        return False

    def update(self, dx: float, dy: float) -> None: ...
    def end(self) -> None: ...
    def tick(self, t: float) -> None: ...

    def finish(self, duration: float) -> None:
        self.done = True
        self.wm.wall_released(self.ws, duration)


class Scroll(Overlay):
    def __init__(self, wm: Compositor, ws: Workspace) -> None:
        super().__init__(wm, ws)
        w = self.wall
        self._from = w.i, w.j
        self._at = [w.i, w.j]
        self._axis: Optional[int] = None
        a, b, c, d = [round(x) for x in w.extent()]
        n = round(w.size) - 1
        # Nothing to scroll if all of it can be seen
        self._snaps = [Snap(low, high - n, at, .2, 1) if high - n >= low else None for low, high, at in ((a, c, w.i), (b, d, w.j))]

    def update(self, dx: float, dy: float) -> None:
        factor = self.wm.wconf.swipe_factor * self.wall.size * (1. if self.wm.wconf.natural_scroll else -1.)
        if self._axis is None:
            if math.hypot(dx, dy) <= .01:
                return
            self._axis = 0 if abs(dx) > abs(dy) else 1
            self._offset = (dx, dy)[self._axis]
        d = (dx, dy)[self._axis] - self._offset
        self._at[self._axis] = self._from[self._axis] - factor * d
        snap = self._snaps[self._axis]
        if snap is not None:
            at = snap.at(self._at[self._axis])
            if self._axis == 0:
                self.wall.i = at
            else:
                self.wall.j = at

    def end(self) -> None:
        duration = 0.
        if self._axis is not None and (snap := self._snaps[self._axis]) is not None:
            end, duration = snap.final(self.wall.size - MIN_DIST)
            if self._axis == 0:
                self.wall.i = float(end)
            else:
                self.wall.j = float(end)
        self.finish(duration)


class Zoom(Overlay):
    def __init__(self, wm: Compositor, ws: Workspace) -> None:
        super().__init__(wm, ws)
        w = self.wall
        self._from = w.i, w.j
        self._size = round(w.size)
        self._sideways: Optional[bool] = None
        self._switched = 0.
        self._focused = next((x for x in ws.tiled if x.fc and x.gi is not None), None)
        self._corner: Optional[tuple[float, float]] = None
        least = 1
        if self._focused is not None:
            f = self._focused
            assert f.gi is not None
            needs = round(max(f.gw, f.gh))
            least = needs if 0 < needs < self._size else self._size
            if w.i + w.size > f.gi + f.gw - .1 and w.j + w.size > f.gj + f.gh - .1:
                self._corner = f.gi + f.gw, f.gj + f.gh
        self._snap = Snap(least, self._size + 1, self._size, .2, 1)
        self._contents = Hysteresis(.2, w.size)

    def update(self, dx: float, dy: float) -> None:
        if self._sideways is None:
            if math.hypot(dx, dy) <= .02:
                return
            self._sideways = abs(dx) > abs(dy) or self.wall.overview is not None
        if self._sideways:
            step = dx - self._switched
            if abs(step) > .2:
                self._switched = dx
                self.wm.act(self.wm.core.next_workspace, 1 if (step < 0) == self.wm.wconf.natural_scroll else -1)
                self.finish(0.)
            return
        w = self.wall
        w.size_origin = float(self._contents(w.size))
        w.size = max(.5, self._snap.at(self._size - self.wm.wconf.zoom_factor * dy))
        if self._corner is not None:
            w.i, w.j = max(self._from[0], self._corner[0] - w.size), max(self._from[1], self._corner[1] - w.size)
        w.constrain()

    def end(self) -> None:
        w = self.wall
        if self._sideways is not False:
            self.finish(0.)
            return
        size, duration = self._snap.final()
        w.size, w.size_origin = float(size), None
        if self._focused is not None and self._focused in self.ws.tiled:
            w.focus(self._focused)
        if size != self._size:
            w.leave_fullscreen(True)
        self.finish(duration)


class MoveResize(Overlay):
    """
    As long as Super is held, one gesture after the other
    """
    def __init__(self, wm: Compositor, ws: Workspace, w: Window) -> None:
        super().__init__(wm, ws)
        self.w = w
        self._kind: Optional[str] = None
        self._released = False
        self._snaps: list[Snap] = []
        # On its way: view (i, j), or window (i, j, w, h)
        self._view: Optional[tuple[tuple[float, ...], tuple[float, ...], float, float]] = None
        self._window: Optional[tuple[tuple[float, ...], tuple[float, ...], float, float]] = None
        wm.update_cursor(False)

    @property
    def tiled(self) -> bool:
        return self.w in self.ws.tiled and self.w.gi is not None

    def exists(self) -> bool:
        return self.wm.core.find(self.w.w) is self.w

    def begin(self, kind: str) -> bool:
        if kind not in ('move', 'resize') or self._released or not self.exists():
            return False
        self._kind = kind
        self._last = [0., 0.]
        w = self.w
        if self.tiled:
            self._land(self._window)
            self._window = None
            assert w.gi is not None
            self._from = w.gi, w.gj, w.gw, w.gh
            self._at = [w.gi, w.gj]
            self._shift = [0., 0.]
            self._snaps = [Snap(round(x) - 3, round(x) + 3, x, .2, 3) for x in (w.gi, w.gj)]
            if kind == 'resize':
                self._snaps += [Snap(1, round(x) + 3, x, .1, 3) for x in (w.gw, w.gh)]
                self._contents = Hysteresis(.2, w.gw), Hysteresis(.2, w.gh)
            w.held = True
            w.stack_index = max(o.stack_index for o in self.ws.tiled) + 1
        else:
            self._rest = [0., 0.]
        return True

    def update(self, dx: float, dy: float) -> None:
        if not self.exists():
            return
        if not self.tiled:
            self._update_floating(dx - self._last[0], dy - self._last[1])
            self._last = [dx, dy]
            return
        w = self.w
        factor = self.wm.wconf.move_factor * self.wall.size
        if self._kind == 'move':
            for k, d in enumerate((dx, dy)):
                self._at[k] += factor * (d - self._last[k])
            self._last = [dx, dy]
            w.gi, w.gj = self._snaps[0].at(self._at[0]) + self._shift[0], self._snaps[1].at(self._at[1]) + self._shift[1]
            self._change_monitor()
        else:
            place = []
            for k, d in enumerate((factor * dx, factor * dy)):
                at, size = self._from[k], self._from[k + 2] + d
                if size < 1.:
                    # It grows to the other side
                    at, size = at - (1. - size), 2. - size
                place += [(self._snaps[k].at(at), self._snaps[k + 2].at(size))]
            (w.gi, w.gw), (w.gj, w.gh) = place
            w.size_origin = float(self._contents[0](w.gw)), float(self._contents[1](w.gh))

    def _update_floating(self, dx: float, dy: float) -> None:
        w = self.w
        m = self.wm.core.mon
        x, y = self._rest[0] + dx * m.w, self._rest[1] + dy * m.h
        self._rest = [x - round(x), y - round(y)]
        if self._kind == 'move':
            w.wx += round(x)
            w.wy += round(y)
        else:
            w.ww, w.wh = max(50, w.ww + round(x)), max(50, w.wh + round(y))

    def _change_monitor(self) -> None:
        """
        Onto the wall of the monitor its center is on
        """
        core, w = self.wm.core, self.w
        mon = core.monitor_showing(core.ws.index(self.ws))
        if mon is None or len(core.monitors) < 2:
            return
        core.redraw(mon)
        if w.box is None:
            return
        cx, cy = w.box[0] + w.box[2] / 2, w.box[1] + w.box[3] / 2
        m = core.monitors[mon]
        if m.x - 10 <= cx <= m.x + m.w + 10 and m.y - 10 <= cy <= m.y + m.h + 10:
            return
        to = core.monitor_at(cx, cy)
        if to is None or to == mon or core.ws[core.monitors[to].ws].layout != SCROLLING or core.ws[core.monitors[to].ws].fs:
            return
        old, new = self.ws, core.ws[core.monitors[to].ws]
        old.tiled.remove(w)
        if len(old.tiled) > 0 and (o := old.wall.closest(w.gi or 0., w.gj)) is not None:
            o.fc = True
        for x in new.tiled:
            x.fc = False
        new.tiled.append(w)
        wall = new.wall
        x0, y0, width, height = wall.area(core.monitors[to], core.theme)
        w.gw = float(max(1, min(round(wall.size), round(w.box[2] * wall.size / width))))
        w.gh = float(max(1, min(round(wall.size), round(w.box[3] * wall.size / height))))
        i, j = wall.i + (cx - x0) * wall.size / width - w.gw / 2, wall.j + (cy - y0) * wall.size / height - w.gh / 2
        self.wm.wall_released(old, self.wm.wconf.anim_time)
        self.ws, self.wall = new, wall
        core.cr_mon, core.cr_ws = to, core.monitors[to].ws
        self._view = None
        self._at = [i, j]
        self._shift = [0., 0.]
        self._snaps = [Snap(round(x) - 3, round(x) + 3, x, .2, 3) for x in (i, j)]
        w.gi, w.gj = i, j
        self.wm.wall_touched(new)

    def end(self) -> None:
        if self._kind is None:
            return
        kind, self._kind = self._kind, None
        w = self.w
        if self.exists() and self.tiled:
            assert w.gi is not None
            ends = [s.final() for s in self._snaps]
            now = w.gi, w.gj, w.gw, w.gh
            if kind == 'move':
                to = ends[0][0] + round(self._shift[0]), ends[1][0] + round(self._shift[1]), max(1, round(w.gw)), max(1, round(w.gh))
            else:
                to = ends[0][0], ends[1][0], ends[2][0], ends[3][0]
            t = time.time()
            self._window = now, tuple(float(x) for x in to), t, t + max(d for _, d in ends)
        if not self.wm._meta():
            self.release()

    def release(self) -> None:
        """
        Super is not held any more
        """
        if self._kind is not None:
            self.end()
        self._released = True

    def _land(self, anim: Any, x: float = 1.) -> None:
        if anim is None:
            return
        a, b = anim[:2]
        i, j, gw, gh = [p + x * (q - p) for p, q in zip(a, b)]
        self.w.gi, self.w.gj, self.w.gw, self.w.gh = i, j, gw, gh

    def tick(self, t: float) -> None:
        if not self.exists():
            self._stop()
            return
        w, wall = self.w, self.wall
        busy = False
        if self._window is not None:
            _, _, t0, t1 = self._window
            busy = t < t1
            self._land(self._window, (t - t0) / (t1 - t0) if busy else 1.)
            if not busy:
                self._window = None
                w.size_origin = None

        if self._view is not None:
            a, b, t0, t1 = self._view
            x = min(1., (t - t0) / (t1 - t0))
            wall.i, wall.j = [p + x * (q - p) for p, q in zip(a, b)]
            if x >= 1.:
                self._view = None
            busy = True
        elif self._kind is not None and self.tiled:
            # The view follows if the window is about to leave it
            i, j, gw, gh = round(w.gi or 0.), round(w.gj), round(w.gw), round(w.gh)
            to = min(max(wall.i, i + gw - wall.size), i), min(max(wall.j, j + gh - wall.size), j)
            if to != (wall.i, wall.j):
                self._view = (wall.i, wall.j), to, t, t + self.wm.wconf.anim_time
        if self._released and not busy:
            self._stop()

    def _stop(self) -> None:
        w = self.w
        w.held = False
        w.size_origin = None
        self.wm.update_cursor(True)
        if self.exists() and self.tiled:
            w.gi, w.gj, w.gw, w.gh = float(round(w.gi or 0.)), float(round(w.gj)), float(max(1, round(w.gw))), float(max(1, round(w.gh)))
            self.wall.focus(w)
            self.wall.validate_stacks(w)
        self.finish(self.wm.wconf.anim_time)


class Gestures:
    """
    Turns events into gestures, and moves things while there is one
    """
    def __init__(self, wm: Compositor) -> None:
        self.wm = wm
        self.overlay: Optional[Overlay] = None
        self._awake = Condition()
        # Fingers which are down, None if this is nothing for us
        self._fingers: Optional[int] = None
        self._at = [0., 0.]
        self._smooth: Optional[list[float]] = None
        # Those which do not tell about their end
        self._until: Optional[float] = None
        # Not yet far enough to be on purpose
        self._waiting: Optional[tuple[int, float, float, float]] = None
        self.resizing = False

    def start(self) -> None:
        Thread(target=self._run, daemon=True).start()

    """
    Events. They return whether it is something for us
    """
    def swipe(self, fingers: int, d: Optional[tuple[float, float]]) -> bool:
        if d is None:
            self._fingers = None
            return self._begin(fingers)
        if self._fingers != fingers or self._until is not None:
            return False
        self._move(*d)
        return True

    def swipe_end(self) -> bool:
        if self._fingers is None or self._until is not None:
            return False
        self._end()
        return True

    def motion(self, dx: float, dy: float) -> bool:
        """
        One finger, or a mouse, while Super is held
        """
        return self._continuous(2 if self.resizing else 1, dx, dy)

    def axis(self, dx: float, dy: float) -> bool:
        return self._continuous(2, dx, dy)

    def _continuous(self, fingers: int, dx: float, dy: float) -> bool:
        if self._fingers is not None and self._until is None:
            # There are more of them on the touchpad already
            return True
        if self._fingers != fingers:
            t = time.time()
            n, x, y, since = self._waiting if self._waiting is not None and self._waiting[0] == fingers else (fingers, 0., 0., t)
            if t - since > .4:
                x, y, since = 0., 0., t
            x, y = x + dx, y + dy
            self._waiting = fingers, x, y, since
            if math.hypot(x, y) < 6. and self.overlay is None:
                # Just a shaky hand, while using some shortcut
                return False
            if self._fingers is not None:
                self._end()
            self._waiting = None
            if not self._begin(fingers):
                return self.overlay is not None
        self._until = time.time() + .25
        self._move(dx, dy)
        return True

    def _begin(self, fingers: int) -> bool:
        core = self.wm.core
        kind = {1: 'move', 2: 'resize'}.get(fingers, str(fingers))
        if self.overlay is not None:
            if not self.overlay.begin(kind):
                return False
        else:
            if not core.on_wall() or core.drag is not None:
                return False
            ws = core.cur
            overlay: Optional[Overlay] = None
            if fingers <= 2:
                w = core.focused_window()
                if w is None or (w in ws.tiled and ws.wall.fullscreen is not None):
                    return False
                overlay = MoveResize(self.wm, ws, w)
                overlay.begin(kind)
            elif fingers == 3:
                overlay = Scroll(self.wm, ws)
            elif fingers == 4:
                overlay = Zoom(self.wm, ws)
            elif fingers == 5 and self.wm.wconf.launcher:
                self.wm.execute(str(self.wm.wconf.launcher))
            if overlay is None:
                return False
            self.overlay = overlay
            self.wm.wall_touched(ws)
        self._fingers = fingers
        self._at = [0., 0.]
        self._smooth = None
        self._until = None
        with self._awake:
            self._awake.notify()
        return True

    def _move(self, dx: float, dy: float) -> None:
        self._at[0] += dx / UNIT
        self._at[1] += dy / UNIT

    def _end(self) -> None:
        self._fingers = self._until = None
        if self.overlay is not None:
            self.overlay.end()
            self._check()

    def modifiers_released(self) -> None:
        self._waiting = None
        if isinstance(self.overlay, MoveResize):
            if self._until is not None:
                self._fingers = self._until = None
            self.overlay.release()

    def interrupt(self) -> None:
        """
        Something else is about to happen
        """
        if self.overlay is None:
            return
        self._fingers = self._until = None
        if isinstance(self.overlay, MoveResize):
            self.overlay.release()
            self.overlay._land(self.overlay._window)
            self.overlay._window = self.overlay._view = None
            self.overlay._stop()
        elif not self.overlay.done:
            self.overlay.end()
        self._check()

    def _check(self) -> None:
        if self.overlay is not None and self.overlay.done:
            self.overlay = None
            self._fingers = self._until = None

    def _run(self) -> None:
        n = 0
        while self.wm._running:
            if self.overlay is None:
                with self._awake:
                    self._awake.wait(1.)
                continue
            begun = time.time()
            try:
                with self.wm.mutex:
                    n += 1
                    self._tick(begun, n % 2 == 0)
            except Exception:
                logger.exception("Gesture")
                self.overlay = None
                self.wm.update_cursor(True)
            time.sleep(max(.001, 1. / RATE - (time.time() - begun)))

    def _tick(self, t: float, smooth: bool) -> None:
        o = self.overlay
        if o is None:
            return
        if self._fingers is not None and smooth:
            a = self.wm.wconf.finger_inertia
            self._smooth = list(self._at) if self._smooth is None else [a * p + (1. - a) * q for p, q in zip(self._smooth, self._at)]
            o.update(*self._smooth)
        if not o.done:
            o.tick(t)
        if self._until is not None and t > self._until:
            self._end()
        self._check()
        if self.overlay is not None:
            self.wm.sync_live(self.overlay.ws)
