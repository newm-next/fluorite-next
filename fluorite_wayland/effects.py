"""
Everything which is just nice to look at - the same effects as in newm: Animations with a curve, squashed windows, shadows, gradient
borders, a camera, a wallpaper with some depth, ..
"""
from __future__ import annotations
from typing import Any, Callable, Optional, TYPE_CHECKING

import math
import time

import cairo
from pywm import PyWMWidget, PyWMWidgetDownstreamState, PyWMBlurWidget, PyWMBackgroundWidget, PyWMCairoWidget, PyWMOutput

from .conf import parse_color

if TYPE_CHECKING:
    from .compositor import Compositor, View

Box = tuple[float, float, float, float]

"""
Curves
"""
def _damped_spring(damping: float, frequency: float) -> Callable[[float], float]:
    a, w = damping * frequency, frequency * math.sqrt(1 - damping**2)

    def ease(x: float) -> float:
        remaining = math.exp(-a * x) * (math.cos(w * x) + a / w * math.sin(w * x))
        return 1 - remaining * (1 - x**6)
    return ease


def _cubic_bezier(x1: float, y1: float, x2: float, y2: float) -> Callable[[float], float]:
    def at(t: float, p1: float, p2: float) -> float:
        return 3 * (1 - t)**2 * t * p1 + 3 * (1 - t) * t**2 * p2 + t**3
    x1, x2 = min(1., max(0., x1)), min(1., max(0., x2))

    def ease(x: float) -> float:
        lower, upper = 0., 1.
        for _ in range(16):
            t = (lower + upper) / 2
            if at(t, x1, x2) < x:
                lower = t
            else:
                upper = t
        return at((lower + upper) / 2, y1, y2)
    return ease


CURVES: dict[str, Callable[[float], float]] = {
    'linear': lambda x: x,
    'ease-out': lambda x: 1 - (1 - x)**3,
    'ease-in-out': lambda x: x * x * (3 - 2 * x),
    'smooth': lambda x: x**3 * (x * (6. * x - 15.) + 10.),
    'snappy': _damped_spring(.75, 11.),
    'jelly': _damped_spring(.68, 9.),
    'spring': lambda x: 1 + 2.2 * (x - 1)**3 + 1.2 * (x - 1)**2,
}


def get_curve(conf: Any) -> Callable[[float], float]:
    if isinstance(conf, str):
        curve = CURVES.get(conf, CURVES['snappy'])
    elif len(conf) == 4:
        curve = _cubic_bezier(*conf)
    else:
        curve = CURVES['snappy']
    return lambda x: float(x) if x <= 0. or x >= 1. else curve(x)


def smooth(x: float) -> float:
    x = min(1., max(0., x))
    return x**3 * (x * (6. * x - 15.) + 10.)


"""
Animation of a window
"""
class Target:
    """
    Where a window is supposed to be. box includes the border, as wx, wy do
    """
    def __init__(self, box: Box, z: float, border: float = 0., radius: float = 0., opacity: float = 1., border_opacity: float = 1.,
                 clip: Optional[Box] = None, accepts_input: bool = True, scale: float = 1.) -> None:
        self.box = box
        self.z = z
        self.border = border
        self.radius = radius
        self.opacity = opacity
        self.border_opacity = border_opacity
        self.clip = clip
        self.accepts_input = accepts_input
        # Of the contents, compared to the size asked for
        self.scale = scale

    def copy(self, **kwargs: Any) -> Target:
        res = Target.__new__(Target)
        res.__dict__.update({**self.__dict__, **kwargs})
        return res

    def key(self) -> tuple[Any, ...]:
        return self.box, self.border, self.radius, self.opacity, self.border_opacity, self.scale


FRONT_LAG = .12


def _squash(start: tuple[float, float], end: tuple[float, float], at: float, front_at: float, limit: float) -> tuple[float, float]:
    """
    One dimension, position and extent: The edge in front follows a bit later than the one in the back
    """
    low = start[0] + (end[0] - start[0]) * at
    high = low + start[1] + (end[1] - start[1]) * at
    d_low = end[0] - start[0]
    d_high = d_low + end[1] - start[1]
    most = limit * (high - low)
    if most < .5 or d_low * d_high <= 0.:
        return low, high - low
    if d_high > 0.:
        high += most * math.tanh(d_high * (front_at - at) / most)
    else:
        low += most * math.tanh(d_low * (front_at - at) / most)
    return low, high - low


class Camera:
    """
    Pulls back while changing workspaces
    """
    def __init__(self, center: tuple[float, float], strength: float, started: float, duration: float) -> None:
        self.center = center
        self.strength = strength
        self.started = started
        self.duration = duration

    def scale(self, t: float) -> float:
        return 1. - self.strength * math.sin(math.pi * smooth((t - self.started) / self.duration))

    def done(self, t: float) -> bool:
        return t - self.started >= self.duration


def scale_box(box: Box, center: tuple[float, float], s: float) -> Box:
    return center[0] + (box[0] - center[0]) * s, center[1] + (box[1] - center[1]) * s, box[2] * s, box[3] * s


class Animated:
    """
    Interrupting an animation carries on from whatever is displayed
    """
    def __init__(self, target: Target) -> None:
        self.start = target
        self.target = target
        self.started = 0.
        self.duration = 0.
        self.curve = CURVES['linear']
        self.squash = 0.
        self.camera: Optional[Camera] = None

    def running(self, t: float) -> bool:
        return t < self.started + self.duration or (self.camera is not None and not self.camera.done(t))

    def set(self, target: Target, t: float, duration: float, curve: Callable[[float], float], squash: float) -> None:
        if target.key() == self.target.key():
            # Stacking and clipping is nothing to animate
            self.target = target
            return
        self.start = self._at(t)
        self.target = target
        self.started = t
        self.duration = duration
        self.curve = curve
        self.squash = squash

    def jump(self, target: Target) -> None:
        self.start = self.target = target
        self.duration = 0.

    def progress(self, t: float) -> float:
        return 1. if self.duration <= 0. else min(1., (t - self.started) / self.duration)

    def _at(self, t: float) -> Target:
        x = self.progress(t)
        if x >= 1.:
            return self.target
        a, b = self.start, self.target
        pos, front = self.curve(x), self.curve(max(0., x - FRONT_LAG) / (1. - FRONT_LAG))
        at = min(1., max(0., pos))

        def mix(p: float, q: float) -> float:
            return p + (q - p) * at
        bx, bw = _squash((a.box[0], a.box[2]), (b.box[0], b.box[2]), pos, front, self.squash)
        by, bh = _squash((a.box[1], a.box[3]), (b.box[1], b.box[3]), pos, front, self.squash)
        return b.copy(box=(bx, by, max(1., bw), max(1., bh)), border=mix(a.border, b.border), radius=mix(a.radius, b.radius),
                      opacity=mix(a.opacity, b.opacity), border_opacity=mix(a.border_opacity, b.border_opacity), scale=mix(a.scale, b.scale))

    def at(self, t: float) -> Target:
        res = self._at(t)
        if self.camera is not None:
            if self.camera.done(t):
                self.camera = None
            else:
                s = self.camera.scale(t)
                res = res.copy(box=scale_box(res.box, self.camera.center, s), border=res.border * s, radius=res.radius * s, scale=res.scale * s)
        return res


"""
Widgets around a window. They follow whatever the view displays in this very frame
"""
# Space around a reactive border for its glow
REACTIVE_MARGIN = 14.

class Border(PyWMWidget):
    def __init__(self, wm: Compositor, output: Optional[PyWMOutput], view: View, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, *args, **kwargs)
        self.view = view
        self._params: Any = None
        self._lit = False

    def is_near(self, x: float, y: float) -> bool:
        """
        Close enough for a reactive border to light up
        """
        bx, by, w, h = self.view.displayed.box
        dx, dy = max(bx - x, x - bx - w), max(by - y, y - by - h)
        d = math.hypot(max(dx, 0.), max(dy, 0.)) if max(dx, dy) > 0. else -max(dx, dy)
        return d < self.wm.wconf.border_reactive_distance

    def is_light_changing(self) -> bool:
        return self._lit or self.is_near(*self.wm.cursor_pos)

    def process(self) -> PyWMWidgetDownstreamState:
        t = self.view.displayed
        if t.border <= 0. or t.border_opacity <= 0. or t.opacity <= 0.:
            return PyWMWidgetDownstreamState(opacity=0.)
        scale = self.wm.scale_at(t.box)
        params = [*self.view.get_border_colors(), (t.radius + t.border if t.radius > 0. else 0.) * scale, t.border * scale]
        name, box = "rounded_corners_border", t.box
        strength = self.view.get_light()
        if strength > 0.:
            x, y = self.wm.cursor_pos
            self._lit = self.is_near(x, y)
            m = REACTIVE_MARGIN
            name, box = "reactive_border", (box[0] - m, box[1] - m, box[2] + 2 * m, box[3] + 2 * m)
            light = [(x - box[0]) * scale, (y - box[1]) * scale] if self._lit else [-1e5, -1e5]
            params += [m * scale, *light, self.wm.wconf.border_reactive_distance * scale, strength]
        else:
            self._lit = False
        if params != self._params:
            self._params = params
            self.set_primitive(name, [], params)
        return PyWMWidgetDownstreamState(t.z + .2, box, opacity=t.opacity * t.border_opacity * self.wm.fade, workspace=t.clip, lock_enabled=False)


class Shadow(PyWMWidget):
    def __init__(self, wm: Compositor, output: Optional[PyWMOutput], view: View, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, *args, **kwargs)
        self.view = view
        c = wm.wconf
        self.size = c.shadow_size
        self.offset = c.shadow_offset
        self.set_primitive("shadow", [], [*parse_color(c.shadow_color), self.size, *self.offset])

    def process(self) -> PyWMWidgetDownstreamState:
        t = self.view.displayed
        x, y, w, h = t.box
        ox, oy = self.offset
        return PyWMWidgetDownstreamState(
            t.z - self.view.shadow_depth, (x + ox - self.size, y + oy - self.size, w + 2 * self.size, h + 2 * self.size),
            opacity=t.opacity * t.border_opacity * self.wm.fade, corner_radius=t.radius + t.border if t.radius > 0. else 0., workspace=t.clip, lock_enabled=False)


class Blur(PyWMBlurWidget):
    def __init__(self, wm: Compositor, output: Optional[PyWMOutput], view: View, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, *args, **kwargs)
        self.view = view
        self.set_blur(wm.wconf.blur_radius, wm.wconf.blur_passes)

    def process(self) -> PyWMWidgetDownstreamState:
        t = self.view.displayed
        x, y, w, h = t.box
        b = t.border
        visible = t.opacity > .01
        return PyWMWidgetDownstreamState(t.z - .1, (x + b, y + b, w - 2 * b, h - 2 * b) if visible else (0, 0, 0, 0), opacity=1. if visible else 0.,
                                         corner_radius=t.radius, workspace=t.clip, lock_enabled=False)


"""
Background
"""
class Wallpaper(PyWMBackgroundWidget):
    """
    Something far away: Moves along when changing workspaces, just a lot less
    """
    def __init__(self, wm: Compositor, output: PyWMOutput, path: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, path, *args, **kwargs)
        self._output = output
        self._from = self._to = self._target()
        self._started = 0.
        self._wall = (0., 0.)

    def _target(self) -> float:
        m = next((m for m in self.wm.core.monitors if m.name == self._output.name), None)
        return float(m.ws) if m is not None else 0.

    def _pan(self, t: float) -> float:
        d = self.wm.wconf.ws_time * 1.2
        return self._from + (self._to - self._from) * smooth((t - self._started) / d)

    def moved(self, t: float) -> None:
        target = self._target()
        if target != self._to:
            self._from, self._to, self._started = self._pan(t), target, t
        self.damage()

    def process(self) -> PyWMWidgetDownstreamState:
        t = time.time()
        depth = self.wm.wconf.wallpaper_depth
        pan = self._pan(t)
        if pan != self._to:
            self.damage()
        x, y = self._output.pos
        w, h = float(self._output.width), float(self._output.height)
        cover = max(w / self.width, h / self.height) * (1. + .16 * depth)
        camera = self.wm.get_camera(self._output.name)
        if camera is not None and not camera.done(t):
            cover *= 1. - .04 * depth * (1. - camera.scale(t)) / max(.01, camera.strength)
            self.damage()
        bw, bh = self.width * cover, self.height * cover
        at = pan / 4.5 - 1.
        vertical = self.wm.wconf.ws_style == 'vertical'
        px, py = (0., .05 * depth * h * at) if vertical else (.05 * depth * w * at, 0.)
        # Along with the wall of the scrolling layout, catching up a bit later
        to = self.wm.get_wall_offset(self._output.name)
        a, b = [p + (q - p) * .14 for p, q in zip(self._wall, to)]
        self._wall = a, b
        if abs(a - to[0]) + abs(b - to[1]) > .002:
            self.damage()
        px, py = px + .028 * depth * w * a, py + (.028 if vertical else .07) * depth * h * b
        return PyWMWidgetDownstreamState(-10000, (x + (w - bw) / 2 - px, y + (h - bh) / 2 - py, bw, bh), opacity=self.wm.fade, workspace=(x, y, w, h))


class ScreenCorner(PyWMWidget):
    def __init__(self, wm: Compositor, output: PyWMOutput, left: bool, top: bool, radius: float, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, *args, **kwargs)
        self._output, self.left, self.top, self.radius = output, left, top, radius
        self.set_primitive("corner", [(2 if top else 0) + (1 if left else 0)], [radius * output.scale, 0., 0., 0.])

    def process(self) -> PyWMWidgetDownstreamState:
        o, r = self._output, self.radius
        return PyWMWidgetDownstreamState(100000, (o.pos[0] + (0 if self.left else o.width - r), o.pos[1] + (0 if self.top else o.height - r), r, r))


"""
Overview
"""
class OverviewCell(PyWMWidget):
    """
    Behind the windows of a workspace, or the frame in front if it is the selected one
    """
    def __init__(self, wm: Compositor, output: Optional[PyWMOutput], index: int, frame: bool, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, *args, **kwargs)
        self.index = index
        self.frame = frame
        self._params: Any = None

    def process(self) -> PyWMWidgetDownstreamState:
        p = self.wm.get_overview_progress()
        if p <= 0.:
            return PyWMWidgetDownstreamState(opacity=0.)
        if p < 1.:
            self.damage()
        box = self.wm.get_overview_cell(self.index)
        selected = self.wm.core.overview_selected == self.index
        scale = self.wm.scale_at(box)
        if self.frame:
            r, g, b, _ = parse_color(self.wm.core.theme.border_focused if selected else self.wm.core.theme.border_unfocused)
            params = [r, g, b, 1., r, g, b, 1., 0., 14. * scale, (3. if selected else 1.) * scale]
            z, name = 2900., "rounded_corners_border"
        else:
            params = [0., 0., 0., .45, 14. * scale]
            z, name = 60., "rounded_corners_rect"
        if params != self._params:
            self._params = params
            self.set_primitive(name, [], params)
        return PyWMWidgetDownstreamState(z, box, opacity=p, lock_enabled=False)


class OverviewLabel(PyWMCairoWidget):
    def __init__(self, wm: Compositor, output: Optional[PyWMOutput], index: int, text: str, scale: float, *args: Any, **kwargs: Any) -> None:
        self.index, self.text = index, text
        self._scale = scale
        ctx = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        self._font(ctx)
        self._extents = ctx.text_extents(text)
        super().__init__(wm, output, math.ceil(self._extents.x_advance + 4 * scale), math.ceil(24 * scale), *args, **kwargs)
        self.render()

    def _font(self, ctx: Any) -> None:
        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(14 * self._scale)

    def _render(self, surface: cairo.ImageSurface) -> None:
        ctx = cairo.Context(surface)
        self._font(ctx)
        ctx.set_source_rgb(1, 1, 1)
        ctx.move_to(2 * self._scale, 17 * self._scale)
        ctx.show_text(self.text)
        surface.flush()

    def process(self) -> PyWMWidgetDownstreamState:
        p = self.wm.get_overview_progress()
        if 0. < p < 1.:
            self.damage()
        x, y, w, h = self.wm.get_overview_cell(self.index)
        sw, sh = self.width / self._scale, self.height / self._scale
        return PyWMWidgetDownstreamState(2901, (x + (w - sw) / 2, y + h + 4, sw, sh), opacity=p, lock_enabled=False)
