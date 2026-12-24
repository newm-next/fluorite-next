"""
Locks the screen. xsecurelock and the like are X11 programs, here it has to be the compositor who does not let anything through
"""
from __future__ import annotations
from typing import Any, Callable, Optional, TYPE_CHECKING

import getpass
import logging
import math
import time
from threading import Thread

import cairo
from pywm import PyWMWidget, PyWMWidgetDownstreamState, PyWMCairoWidget, PyWMOutput

from .conf import parse_color
from .keymap import Keymap

if TYPE_CHECKING:
    from .compositor import Compositor

logger = logging.getLogger(__name__)


def _authenticate(password: str) -> bool:
    import pam  # type: ignore
    return bool(pam.pam().authenticate(getpass.getuser(), password))


def is_available() -> bool:
    try:
        import pam  # type: ignore  # noqa: F401
        return True
    except ImportError:
        return False


class _Curtain(PyWMWidget):
    def __init__(self, wm: Compositor, output: PyWMOutput, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, *args, **kwargs)
        self._output = output
        self.set_primitive("rect", [], [.04, .05, .08, 1.])

    def process(self) -> PyWMWidgetDownstreamState:
        o = self._output
        p = self.wm.locker.progress()
        if p not in (0., 1.):
            self.damage()
        return PyWMWidgetDownstreamState(90000, (o.pos[0], o.pos[1], o.width, o.height), opacity=p, lock_enabled=True)


class _Prompt(PyWMCairoWidget):
    W, H = 420, 260

    def __init__(self, wm: Compositor, output: PyWMOutput, *args: Any, **kwargs: Any) -> None:
        super().__init__(wm, output, round(self.W * output.scale), round(self.H * output.scale), *args, **kwargs)
        self._output = output
        self.render()

    def _render(self, surface: cairo.ImageSurface) -> None:
        l = self.wm.locker
        ctx = cairo.Context(surface)
        ctx.scale(self._output.scale, self._output.scale)
        accent = parse_color(self.wm.core.theme.border_focused)[:3]

        def text(t: str, size: float, y: float, color: tuple[float, float, float], bold: bool = False) -> None:
            ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
            ctx.set_font_size(size)
            e = ctx.text_extents(t)
            ctx.move_to((self.W - e.x_advance) / 2, y)
            ctx.set_source_rgb(*color)
            ctx.show_text(t)

        text(time.strftime("%H:%M"), 76, 80, (.93, .94, .96), True)
        text(time.strftime("%A %d %B"), 17, 112, (.6, .63, .7))

        ctx.set_line_width(2)
        ctx.new_path()
        x, y, w, h, r = 60., 150., self.W - 120., 46., 23.
        ctx.arc(x + r, y + r, r, .5 * math.pi, 1.5 * math.pi)
        ctx.arc(x + w - r, y + r, r, 1.5 * math.pi, .5 * math.pi)
        ctx.close_path()
        ctx.set_source_rgb(.1, .12, .17)
        ctx.fill_preserve()
        ctx.set_source_rgb(*((.9, .35, .4) if l.failed else accent))
        ctx.stroke()

        if l.checking:
            text("...", 20, 178, (.8, .82, .88), True)
        elif len(l.typed) == 0:
            text("Wrong password" if l.failed else "Password", 15, 178, (.55, .58, .66))
        else:
            # Not the exact number once it gets crowded
            n = min(len(l.typed), 16)
            ctx.set_source_rgb(.93, .94, .96)
            for i in range(n):
                ctx.arc(self.W / 2 + (i - (n - 1) / 2) * 15, 173, 4.5, 0, 2 * math.pi)
                ctx.fill()
        surface.flush()

    def process(self) -> PyWMWidgetDownstreamState:
        o = self._output
        p = self.wm.locker.progress()
        if p not in (0., 1.):
            self.damage()
        return PyWMWidgetDownstreamState(
            90001, (o.pos[0] + (o.width - self.W) / 2, o.pos[1] + (o.height - self.H) / 2 + 40 * (1 - p), self.W, self.H), opacity=p, lock_enabled=True)


class Locker:
    def __init__(self, wm: Compositor, authenticate: Callable[[str], bool] = _authenticate) -> None:
        self.wm = wm
        self.locked = False
        self.typed = ""
        self.failed = False
        self.checking = False
        self._authenticate = authenticate
        self._changed = 0.
        self._keymap: Optional[Keymap] = None
        self._widgets: list[Any] = []
        self._minute = ""

    def progress(self) -> float:
        x = min(1., (time.time() - self._changed) / .35)
        x = 1 - (1 - x)**3
        return x if self.locked else 1. - x

    def active(self) -> bool:
        return self.locked or self.progress() > 0.

    def lock(self) -> bool:
        """
        Nobody is locked out: Returns False if there would be no way to get back in
        """
        if self.locked:
            return True
        try:
            if self._authenticate is _authenticate and not is_available():
                raise RuntimeError("The module pam (python-pam) is needed to check the password")
            k = self.wm.wconf.keyboard
            self._keymap = Keymap(k['layout'], k['variant'], k['model'], k['options'])
        except Exception as e:
            logger.error("Not locking the screen: %s", e)
            self.wm.notify("Not locking the screen: %s" % e)
            return False

        self.locked = True
        self._changed = time.time()
        self.typed, self.failed, self.checking = "", False, False
        self.setup()
        return True

    def setup(self) -> None:
        """
        Also when outputs have changed meanwhile
        """
        for w in self._widgets:
            w.destroy()
        self._widgets = []
        if self.locked:
            for o in self.wm.layout:
                self._widgets += [self.wm.create_widget(_Curtain, o), self.wm.create_widget(_Prompt, o)]
        self.wm.wake(.5)

    def _render(self) -> None:
        for w in self._widgets:
            if isinstance(w, _Prompt):
                w.render()
                w.damage()
        self.wm.wake(.05)

    def tick(self) -> None:
        if self.locked and time.strftime("%H:%M") != self._minute:
            self._minute = time.strftime("%H:%M")
            self._render()

    def key(self, keycode: int, name: str, modifiers: tuple[int, int, int, int]) -> None:
        if not self.locked or self.checking or self._keymap is None:
            return
        if name in ('Return', 'KP_Enter'):
            if len(self.typed) > 0:
                self.checking = True
                Thread(target=self._check, args=(self.typed,), daemon=True).start()
                self.typed = ""
        elif name == 'BackSpace':
            self.typed = self.typed[:-1]
        elif name == 'Escape':
            self.typed = ""
        else:
            text = self._keymap.get_text(keycode, modifiers)
            if text and text.isprintable():
                self.typed += text
                self.failed = False
        self._render()

    def _check(self, password: str) -> None:
        ok = False
        try:
            ok = self._authenticate(password)
        except Exception:
            logger.exception("Checking the password")
        with self.wm.mutex:
            self.checking = False
            self.failed = not ok
            if ok:
                self.locked = False
                self._changed = time.time()
                self.wm.wake(.5, self.finish)
            else:
                self._render()

    def finish(self) -> None:
        if not self.locked:
            for w in self._widgets:
                w.destroy()
            self._widgets = []
            self.wm.act(self.wm.refocus)
