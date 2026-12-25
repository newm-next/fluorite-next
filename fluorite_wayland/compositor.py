"""
Connects Fluorite (core.py) to Wayland by means of pywm
"""
from __future__ import annotations
from typing import Any, Callable, Optional, Union

import logging
import math
import os
import subprocess
import time
from threading import Thread, RLock, Condition

from pywm import PyWM, PyWMView, PyWMViewDownstreamState, PyWMViewUpstreamState, PyWMDownstreamState, PyWMOutput, PyWMModifiers, PYWM_PRESSED

from .conf import Config, Theme, WaylandConfig, ConfigError, keysym, matches, parse_color, MAX_WS, SCROLLING, \
    MOD_SHIFT, MOD_CTRL, MOD_ALT, MOD_3, MOD_LOGO, MOD_5, ACTIONS
from .core import Core, Backend
from .model import Monitor, Window, Workspace
from .effects import Target, Animated, Camera, Border, Shadow, Blur, Wallpaper, ScreenCorner, OverviewCell, OverviewLabel, \
    get_curve, smooth, Box
from .gestures import Gestures
from .ipc import Ipc
from .keymap import Keymap
from .lock import Locker

logger = logging.getLogger(__name__)

URGENT_COLOR = '#f6c177'
Z_WINDOWS, Z_FULLSCREEN = 100., 3000.
Z_LAYERS = [-2000., -1000., 2000., 4000.]
OVERVIEW_COLUMNS = 5

_modifier_keys = ("Shift_", "Control_", "Alt_", "Super_", "Meta_", "Hyper_", "ISO_Level", "Caps_Lock", "Num_Lock", "Mode_switch")
# Those which are useful to be repeated while the key is held
_repeated = ("change_master_offset", "focus_", "window_rotate", "stack_rotate", "scrolling_")


def config_dir() -> str:
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fluorite")


class View(PyWMView):
    def __init__(self, wm: Compositor, handle: int) -> None:
        super().__init__(wm, handle)
        self.wm: Compositor = wm
        self.anim: Optional[Animated] = None
        self.displayed = Target((0, 0, 0, 0), 0., opacity=0.)
        self.visible = False
        self.managed = False
        self.window: Optional[Window] = None
        self._was_mapped = False
        self._gone = False

        self._size = (-1, -1)
        self._pending_size = (-1, -1)
        self._size_changed = 0.

        self.border: Optional[Border] = None
        self.shadow: Optional[Shadow] = None
        self.shadow_depth = .2
        self.blur: Optional[Blur] = None

        self._focused = False
        self._focus_changed = 0.
        self._angle = 0.
        self._workspace_shown: Optional[int] = None
        self.layer_hidden = False
        self._starts_fullscreen = False

    __eq__ = object.__eq__
    __hash__ = object.__hash__

    """
    Information
    """
    def is_layer(self) -> bool:
        return self.role == "layer"

    def names(self) -> list[Optional[str]]:
        # X11: class and instance
        return [self.app_id, self.role if self.is_xwayland else None]

    def is_floating(self) -> bool:
        if self.parent is not None or matches(self.wm.conf.floating_windows, *self.names(), self.title):
            return True
        c = self.up_state.size_constraints if self.up_state is not None else []
        # Neither can be made any larger or smaller
        return len(c) >= 4 and c[0] > 0 and c[2] > 0 and c[0] == c[1] and c[2] == c[3]

    def is_fixed(self) -> bool:
        return self.parent is None and matches(self.wm.conf.fixed_windows, *self.names())

    """
    pywm
    """
    _layer_state: list[int] = []

    def _update(self, *args: Any) -> Any:
        with self.wm.mutex:
            res = super()._update(*args)
            if self._was_mapped and self.up_state is not None and not self.up_state.is_mapped:
                self._was_mapped = False
                self.unmapped()
            elif self._was_mapped and self.is_layer() and self.up_state is not None and self.up_state.size_constraints != self._layer_state:
                # Wants another place, or the keyboard
                self._layer_state = list(self.up_state.size_constraints)
                self.wm.act(lambda: None)
            return res

    def init(self) -> PyWMViewDownstreamState:
        """
        Tell the client about its size before it draws anything
        """
        res = PyWMViewDownstreamState(opacity=0.)
        with self.wm.mutex:
            if self.is_layer():
                res.fixed_output = self.up_state.fixed_output if self.up_state is not None else None
                self.wm.update_layers()
                if self._size[0] > 0:
                    res.size = self._size
            elif not self.is_floating() and not self.is_fixed() and not self.wm.conf.force_floating:
                w = self.wm.core.preview()
                if w is not None:
                    self._size = self._pending_size = (max(1, w.ww), max(1, w.wh))
                    res.size = self._size
                    res.floating = False
        return res

    def on_map(self) -> None:
        self._was_mapped = True
        if self.is_layer():
            self.wm.act(self.wm.layer_mapped, self)
            return
        assert self.up_state is not None
        logger.info("Window %s (%s)%s", self.app_id, self.title, " XWayland" if self.is_xwayland else "")
        self.managed = True
        with self.wm.mutex:
            self.wm.gestures.interrupt()
        self.wm.act(self.wm.core.map, self, self.pid, self.is_floating(), self.is_fixed(), self.names() + [self.title],
                    self.up_state.size, self.parent)
        if self._starts_fullscreen and self.wm.core.active is self and self.window is not None and not self.wm.core.is_fullscreen(self.window):
            self.wm.act(self.wm.core.toggle_fullscreen)

    def unmapped(self) -> None:
        self._drop_widgets()
        if self.is_layer():
            self.wm.act(self.wm.layer_gone, self)
        elif self.managed:
            self.managed = False
            self.anim = None
            self.window = None
            self.wm.act(self.wm.core.unmap, self)

    def destroy(self) -> None:
        with self.wm.mutex:
            self._gone = True
            self._was_mapped = False
            self.unmapped()

    def on_resized(self, width: int, height: int, client_leading: bool) -> None:
        if self.is_layer():
            if self._was_mapped:
                self.wm.act(lambda: None)
        elif self.managed and self.window is not None and width > 0 and height > 0 and time.time() - self._size_changed > .5 and \
                (width, height) != self._size:
            self.wm.act(self.wm.core.resized, self, width, height)

    def on_focus_change(self) -> None:
        if self.up_state is None or not self.up_state.is_focused:
            return
        self.wm.client_focused(self)

    def on_event(self, event: str) -> None:
        if event in ("request_activate", "request_attention"):
            self.wm.act(self.wm.core.activate, self)
        elif event in ("request_fullscreen", "request_nofullscreen"):
            on = event == "request_fullscreen"
            if self.wm.wconf.client_fullscreen:
                w = self.window
                if w is None:
                    # Before there is anything to be seen
                    self._starts_fullscreen = on
                elif self.wm.core.is_fullscreen(w) != on and self.wm.core.active is self:
                    self.wm.act(self.wm.core.toggle_fullscreen)
            self.set_fullscreen(on)

    """
    What is displayed
    """
    def set_target(self, target: Target, visible: bool, duration: Optional[float] = None, curve: Optional[Callable[[float], float]] = None,
                   start: Optional[Target] = None, camera: Optional[Camera] = None) -> None:
        wm = self.wm
        t = time.time()
        if self.anim is None:
            self.anim = Animated(start if start is not None else target)
        elif start is not None:
            self.anim.jump(start)
        elif not visible and not self.visible:
            self.anim.jump(target)
        if camera is not None:
            self.anim.camera = camera
        if duration is None:
            duration = wm.wconf.anim_time
        if not wm.wconf.anim_enabled:
            duration = 0.
        self.anim.set(target, t, duration, curve if curve is not None else wm.curve, wm.wconf.anim_squash)
        self.visible = visible
        if self.anim.running(t):
            wm.wake(max(duration, self.anim.camera.duration if self.anim.camera is not None else 0.))

    def set_size(self, width: int, height: int) -> None:
        new = max(1, width), max(1, height)
        if new != self._pending_size:
            self._pending_size = new
            self._size_changed = time.time()

    _maximized = False

    def set_maximized_if_needed(self, maximized: bool) -> None:
        """
        As on X11 a window in fullscreen is just told to be maximized. Otherwise e.g. Firefox would hide its tabs
        """
        if maximized != self._maximized:
            self._maximized = maximized
            self.set_maximized(maximized)

    def set_focused(self, focused: bool) -> None:
        if focused != self._focused:
            self._focused = focused
            self._focus_changed = time.time()
            if focused:
                self._angle += self.wm.wconf.border_turn
            self.wm.wake(max(.25, self.wm.wconf.border_turn_time if focused else 0.))

    def get_border_colors(self) -> list[float]:
        """
        Two colors and the angle between them, blending after the focus has changed
        """
        c, theme = self.wm.wconf, self.wm.core.theme
        since = time.time() - self._focus_changed
        on = min(1., since / .2)
        on = on if self._focused else 1. - on

        gradient = c.border_gradient
        focused = [parse_color(x) for x in gradient[:2]] if isinstance(gradient, list) and len(gradient) >= 2 else [parse_color(theme.border_focused)] * 2
        other = parse_color(URGENT_COLOR if self in self.wm.core.urgent else theme.border_unfocused)
        colors = [q + (p - q) * on for f in focused for p, q in zip(f, other)]

        angle = c.border_angle + self._angle
        if self._focused and c.border_turn_time > 0:
            angle -= c.border_turn * (1. - min(1., since / c.border_turn_time))**3
        angle += self.wm.border_loop_angle
        return colors + [angle % 360. if gradient is not None else 0.]

    def get_light(self) -> float:
        """
        Strength of the reactive border, above 0 only for the focused window (or the one which has been a moment ago)
        """
        c = self.wm.wconf
        if not c.border_reactive or self.wm.core.overview:
            return 0.
        on = min(1., (time.time() - self._focus_changed) / .2)
        return c.border_reactive_strength * (on if self._focused else 1. - on)

    def _validate_widgets(self) -> None:
        c = self.wm.wconf
        if self.border is None:
            self.border = self.wm.create_widget(Border, None, self, override_parent=self)
        if self.shadow is None and c.shadow_enabled:
            self.shadow = self.wm.create_widget(Shadow, None, self, override_parent=self)
        if self.blur is None and (matches(c.blur_windows, *self.names()) or '*' in c.blur_windows):
            self.blur = self.wm.create_widget(Blur, None, self, override_parent=self)

    def _drop_widgets(self) -> None:
        for w in (self.border, self.shadow, self.blur):
            if w is not None:
                w.destroy()
        self.border = self.shadow = self.blur = None

    def reconfigured(self) -> None:
        self._drop_widgets()
        if self.managed and self.window is not None:
            self._validate_widgets()

    def process(self, up_state: PyWMViewUpstreamState) -> PyWMViewDownstreamState:
        res = PyWMViewDownstreamState(opacity=0.)
        res.size = self._size
        if self.is_layer():
            res.fixed_output = up_state.fixed_output
        if self.anim is None or self._gone:
            return res

        t = time.time()
        cur = self.anim.at(t)
        running = self.anim.running(t)
        self.displayed = cur
        if running or t - self._focus_changed < max(.25, self.wm.wconf.border_turn_time) + .05:
            self.damage()

        if not self.visible and not running:
            self.displayed = cur.copy(opacity=0.)
            return res

        x, y, w, h = cur.box
        b = cur.border
        x, y, w, h = x + b, y + b, max(1., w - 2 * b), max(1., h - 2 * b)

        # Asking for more at once, but for less only on the way: Too large contents look good when made smaller
        if self._pending_size != self._size:
            larger = self._pending_size[0] >= self._size[0] and self._pending_size[1] >= self._size[1]
            if larger or not running or self.anim.progress(t) > .35:
                self._size = self._pending_size
                self._size_changed = t
            else:
                self.damage()
        res.size = self._size

        width, height = up_state.size
        ox = oy = 0.
        bw, bh, mw, mh = w, h, w, h
        if width > 0 and height > 0:
            sx, sy = w / width, h / height
            if self._size[0] > 0 and not self.is_layer() and t - self._size_changed > .6 and \
                    (abs(width - self._size[0]) > 1 or abs(height - self._size[1]) > 1):
                # Insists on another size. As on X11 whatever is too much is not visible, and nothing gets distorted
                sx, sy = w / self._size[0], h / self._size[1]
                bw, bh = width * sx, height * sy
                mw, mh = min(w, bw), min(h, bh)
            ox, oy = up_state.offset[0] * sx, up_state.offset[1] * sy
        elif self._size[0] > 0 and t - self._size_changed < .7:
            self.damage()

        res.box = (x - ox, y - oy, bw, bh)
        # Client side shadows are cut off, ours is the one to be seen
        res.mask = (ox, oy, mw, mh)
        res.corner_radius = cur.radius
        res.opacity = cur.opacity * self.wm.fade
        res.z_index = cur.z
        res.accepts_input = cur.accepts_input and self.visible
        res.workspace = cur.clip
        if not self.is_layer() and self.window is not None:
            res.floating = not self.wm.is_tiled(self.window)
        return res


class WaylandBackend(Backend):
    def __init__(self, wm: Compositor) -> None:
        self.wm = wm

    def close(self, view: Any) -> None:
        view.close()

    def execute(self, command: str) -> None:
        self.wm.execute(command)

    def warp_cursor(self, x: float, y: float) -> None:
        self.wm.warp = (x, y)

    def get_cursor(self) -> tuple[float, float]:
        return self.wm.cursor_pos

    def view_at(self, x: float, y: float) -> Any:
        return self.wm.view_at(x, y)

    def terminate(self) -> None:
        self.wm.terminate()

    def lock(self) -> None:
        if self.wm.wconf.lock_command:
            self.wm.execute(self.wm.wconf.lock_command)
        else:
            self.wm.locker.lock()

    def reload(self) -> None:
        self.wm.reload()

    def is_descendant(self, parent: int, child: int) -> bool:
        pid = child
        for _ in range(64):
            if pid == parent:
                return True
            if pid <= 1:
                return False
            try:
                with open("/proc/%d/stat" % pid) as f:
                    # The name might contain anything, including brackets
                    pid = int(f.read().rpartition(")")[2].split()[1])
            except (OSError, ValueError, IndexError):
                return False
        return False

    def workspace_changed(self, monitor: Monitor, old: int, new: int) -> None:
        self.wm.workspace_changed(monitor, old, new)

    def min_size(self, view: Any) -> tuple[int, int]:
        c = view.up_state.size_constraints if view.up_state is not None else []
        return (max(0, c[0]), max(0, c[2])) if len(c) == 4 else (0, 0)


class Compositor(PyWM[View]):
    def __init__(self, directory: Optional[str] = None, debug: bool = False) -> None:
        self.mutex = RLock()
        self._dir = directory if directory is not None else config_dir()
        self._debug = debug
        self._nested = "WAYLAND_DISPLAY" in os.environ or "DISPLAY" in os.environ
        self._errors: list[str] = []

        self.conf, self.theme, self.wconf = Config(), Theme(), WaylandConfig()
        self._load()
        self.curve = get_curve(self.wconf.anim_curve)
        self.ws_curve = get_curve(self.wconf.ws_curve)
        super().__init__(View, **self._pywm_config())

        self.core = Core(WaylandBackend(self), self.conf, self.theme)
        self.ipc = Ipc(self)
        self.locker = Locker(self)

        self.warp: Optional[tuple[float, float]] = None
        self.fade = 0. if self.wconf.fade_time > 0. else 1.
        self._fade_started: Optional[float] = None

        self._focus_sent: Any = None
        self._layer_focus: Optional[View] = None
        self._drag_ended = False

        self._raw_modifiers = (0, 0, 0, 0)
        self._captured: set[int] = set()
        self._captured_buttons: set[int] = set()
        self._repeat: Optional[tuple[int, int, Any, str, float]] = None
        self._keysyms: dict[str, Any] = {}
        self._keys: dict[int, list[int]] = {}
        self._find_keys()

        self._cameras: dict[str, Camera] = {}
        self._shown_on: dict[int, str] = {}
        self._widgets_output: list[Any] = []
        self._widgets_overview: list[Any] = []
        self._overview_on = False
        self._overview_changed = 0.
        self._swipe: Optional[list[float]] = None
        self._swipe_done = self._swipe_ours = False
        self._super_alone = False
        self.gestures = Gestures(self)
        # By workspace: how long the next animation takes, until when the last one does, and where its camera has been
        self._wall_time: dict[int, float] = {}
        self._catch_up: dict[int, float] = {}
        self._wall_cameras: dict[int, Camera] = {}
        self._wall_seen: dict[int, tuple[float, float, float, bool]] = {}

        self._awake_until = 0.
        self._awake = Condition()
        self._then: list[tuple[float, Callable[[], None]]] = []
        self._running = True
        self._started = False
        self._idle_locked = False

    """
    Configuration
    """
    def _read(self, name: str, load: Callable[[str], Any], default: Any) -> Any:
        path = os.path.join(self._dir, name)
        try:
            return load(path)
        except FileNotFoundError:
            return default
        except (ConfigError, OSError, ValueError) as e:
            self._errors += ["%s: %s" % (path, e)]
            logger.error("%s: %s", path, e)
            return default

    def _load(self) -> None:
        self._errors = []
        if not os.path.lexists(os.path.join(self._dir, "fluorite.conf")):
            # Without any shortcuts there would not even be a way out
            logger.info("No fluorite.conf in %s - using defaults", self._dir)
            self.conf = Config.load(os.path.join(os.path.dirname(__file__), "default.conf"))
        # Something wrong in there: Keep what we have got
        self.conf = self._read("fluorite.conf", Config.load, self.conf)
        self.wconf = self._read("wayland.conf", WaylandConfig.load, self.wconf)
        self.theme = self.wconf.theme

    def _pywm_config(self) -> dict[str, Any]:
        c = self.wconf
        res: dict[str, Any] = {
            'enable_xwayland': c.xwayland, 'outputs': c.outputs, 'natural_scroll': c.natural_scroll, 'tap_to_click': c.tap_to_click,
            'focus_follows_mouse': True, 'focus_on_enter_only': True, 'encourage_csd': False, 'resize_blend_time': float(c.resize_blend_time),
            'debug': self._debug}
        for key, value in c.keyboard.items():
            res['xkb_' + key] = value
        if c.cursor_theme:
            res['xcursor_theme'] = str(c.cursor_theme)
        if c.cursor_size > 0:
            res['xcursor_size'] = c.cursor_size
        return res

    def _find_keys(self) -> None:
        k = self.wconf.keyboard
        try:
            self._keys = Keymap(k['layout'], k['variant'], k['model'], k['options']).find_keys({b.key for b in self.conf.bindings})
        except Exception:
            logger.exception("Keyboard")
            self._keys = {}

    def reload(self) -> None:
        with self.mutex:
            self._load()
            self._find_keys()
            self.curve = get_curve(self.wconf.anim_curve)
            self.ws_curve = get_curve(self.wconf.ws_curve)
            self.core.reconfigure(self.conf, self.theme, lambda v: v.names() if v is not None else [])
            config = self._pywm_config()
            if config != self.config:
                self.reconfigure(config)
            self._setup_outputs()
            for v in list(self._views.values()):
                v.reconfigured()
            self.act(lambda: None)
        for e in self._errors:
            self.notify(e)

    def _watch(self) -> None:
        """
        Changes to the configuration are applied when saving it
        """
        def stamps() -> list[Any]:
            res = []
            for path in (os.path.join(self._dir, "fluorite.conf"), os.path.join(self._dir, "wayland.conf")):
                try:
                    s = os.stat(path)
                    res += [(s.st_mtime_ns, s.st_size, s.st_ino)]
                except OSError:
                    res += [None]
            return res

        last = stamps()
        while self._running:
            time.sleep(.3)
            current = stamps()
            if current != last:
                # Might be written in several steps
                time.sleep(.1)
                last = stamps()
                logger.info("Configuration has changed")
                try:
                    self.reload()
                except Exception:
                    logger.exception("Applying the configuration")

    def notify(self, message: str) -> None:
        logger.warning(message)
        try:
            subprocess.Popen(["notify-send", "Fluorite", message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            pass

    def execute(self, command: str) -> None:
        def run() -> None:
            try:
                # The shell in between is gone at once, nobody has to wait for the actual program
                subprocess.run(["sh", "-c", command + " &"], stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                logger.exception("Cannot run %s", command)
        Thread(target=run, daemon=True).start()

    """
    Life
    """
    def main(self) -> None:
        for key in ("WAYLAND_DISPLAY", "DISPLAY"):
            # Has been set by pywm, which is unknown to Python
            value = subprocess.run(["sh", "-c", 'printf %%s "$%s"' % key], capture_output=True, text=True).stdout
            if value:
                os.environ[key] = value
        os.environ["XDG_CURRENT_DESKTOP"] = "fluorite"
        os.environ["XDG_SESSION_TYPE"] = "wayland"
        # Java applications stay empty otherwise
        os.environ.setdefault("_JAVA_AWT_WM_NONREPARENTING", "1")

        self.ipc.start()
        if not self._nested:
            # Portals and whatever else is started by D-Bus. In a window of another session this would be messing with that one
            self.execute("dbus-update-activation-environment --systemd WAYLAND_DISPLAY DISPLAY XDG_CURRENT_DESKTOP XDG_SESSION_TYPE FLUORITE_SOCKET 2>/dev/null")
        Thread(target=self._tick, daemon=True).start()
        Thread(target=self._watch, daemon=True).start()
        Thread(target=self._repeat_keys, daemon=True).start()
        self.gestures.start()

        with self.mutex:
            self._started = True
            self._setup_outputs()
            m = self.core.mon if len(self.core.monitors) > 0 else None
            self.update_cursor(True, (m.x + m.w // 2, m.y + m.h // 2) if m is not None else None)
            self._fade_started = time.time()
            self.act(lambda: None)
            self.wake(self.wconf.fade_time + .1)

        for command in self.wconf.autostart:
            self.execute(command)
        for e in self._errors:
            self.notify(e)

    def terminate(self) -> None:
        if self._running:
            self._running = False
            self.ipc.stop()
        super().terminate()
        self.damage_once()

    """
    Frames are only drawn as long as something is moving
    """
    def wake(self, duration: float, then: Optional[Callable[[], None]] = None) -> None:
        with self._awake:
            t = time.time() + duration + .06
            if then is not None:
                self._then += [(t, then)]
            if t > self._awake_until:
                self._awake_until = t
            self._awake.notify()

    def _tick(self) -> None:
        awake = False
        while self._running:
            with self._awake:
                left = self._awake_until - time.time()
                if left <= 0. and not awake:
                    self._awake.wait(1. / 30. if self._is_border_looping() else 1.)
                    left = self._awake_until - time.time()
            try:
                if left > 0. and not awake:
                    awake = True
                    self.enter_constant_damage()
                    self.damage()
                    self.damage_once()
                elif left > 0.:
                    time.sleep(min(left, .02))
                    self._run_pending()
                elif awake:
                    awake = False
                    self.exit_constant_damage()
                    self._run_pending()
                    self.damage()
                    self.damage_once()
                self.locker.tick()
                self._loop_border()
                if self._light_pending:
                    time.sleep(.008)
                    self._light_pending = False
                    self.damage_once()
            except Exception:
                logger.exception("Unexpected")
                time.sleep(.1)

    """
    The gradient of the focused window turning all the time: 30 times per second are enough, and nobody looks at it after a while
    """
    border_loop_angle = 0.
    _border_looped = 0.
    _idle_for = 0.

    def _is_border_looping(self) -> bool:
        c = self.wconf
        return c.border_loop and isinstance(c.border_gradient, list) and self.theme.border_width > 0 and self._started and \
            not self.locker.locked and self._idle_for < 120.

    def _loop_border(self) -> None:
        t = time.time()
        if not self._is_border_looping() or t - self._border_looped < .03:
            return
        # After a break it carries on from where it has been
        self.border_loop_angle = (self.border_loop_angle + 360. * min(.1, t - self._border_looped) / self.wconf.border_loop_time) % 360.
        self._border_looped = t
        v = self.core.active
        border = v.border if v is not None else None
        if border is not None and v.displayed.border > 0. and v.displayed.opacity > 0.:
            border.damage(False)
            self.damage_once()

    """
    Reactive border: Follows the cursor, which might report more often than there are frames
    """
    _light_updated = 0.
    _light_pending = False

    def _update_light(self) -> None:
        if not self.wconf.border_reactive or self.locker.locked:
            return
        v = self.core.active
        border = v.border if v is not None else None
        if border is None or v.displayed.border <= 0. or not border.is_light_changing():
            return
        border.damage(False)
        t = time.time()
        if t - self._light_updated >= .008:
            self._light_updated = t
            self.damage_once()
        elif not self._light_pending:
            with self._awake:
                self._light_pending = True
                self._awake.notify()

    def _run_pending(self) -> None:
        t = time.time()
        with self._awake:
            due = [f for at, f in self._then if at <= t]
            self._then = [(at, f) for at, f in self._then if at > t]
        for f in due:
            f()

        with self.mutex:
            if self.warp is not None:
                # There has to be something below the cursor by now
                v = self.core.active
                if v is None or v.anim is None or v.anim.progress(t) > .8:
                    pos, self.warp = self.warp, None
                    self.update_cursor(True, (round(pos[0]), round(pos[1])))
                    self.damage_once()

    def process(self) -> PyWMDownstreamState:
        t = time.time()
        if self._fade_started is not None:
            d = self.wconf.fade_time
            self.fade = 1. if d <= 0. else smooth((t - self._fade_started) / d)
            if self.fade >= 1.:
                self._fade_started = None
            self.damage()
        p = self.locker.progress()
        if p not in (0., 1.):
            self.damage(False)
        # As long as it is not zero, nothing gets through to the clients
        return PyWMDownstreamState(max(.01, p) if self.locker.locked else p)

    """
    Every change of Fluorite's state
    """
    def act(self, f: Callable[..., None], *args: Any) -> None:
        with self.mutex:
            f(*args)
            self.sync()

    def command(self, action: str, arg: str) -> bool:
        with self.mutex:
            self.gestures.interrupt()
            if action in ("focus", "close"):
                view = next((v for v in self._views.values() if str(v._handle) == arg and v.managed), None)
                if view is None:
                    return False
                if action == "close":
                    view.close()
                else:
                    self.act(self.core.show_window, view)
                return True
            if action.lower() not in ACTIONS:
                return False
            res = [False]

            def run() -> None:
                res[0] = self.core.command(action, arg)
            self.act(run)
            return res[0]

    def is_tiled(self, w: Window) -> bool:
        return any(w in ws.tiled for ws in self.core.ws)

    def sync(self) -> None:
        """
        Makes everything look like the state says
        """
        core = self.core
        if len(core.monitors) == 0:
            return
        self.update_layers()
        self._sync_overview()

        self._sync_wall_cameras()
        self._sync_ws_distance()

        order = {v: i for i, v in enumerate(core.stack)}
        on_top: dict[int, int] = {}
        for i, m in enumerate(core.monitors):
            ws = core.ws[m.ws]
            if ws.fs:
                on_top[m.ws] = max([order.get(w.w, 0) for w in ws.windows() if w.fs], default=0)

        managed: set[Any] = set()
        for i in range(MAX_WS):
            for w in core.ws[i].windows():
                managed.add(w.w)
                self._sync_window(w, i, order, on_top)
            self._sync_shadows([w.w for w in core.ws[i].tiled])
        for key, pad in core.pads.items():
            for w in pad:
                managed.add(w.w)
                self._sync_pad(w, key == core.shown_pad, order, on_top)
        for view, name in core.fixed:
            managed.add(view)
            self._sync_fixed(view, name)
        # Swallowed
        for v in list(self._views.values()):
            if v.managed and v not in managed and v.anim is not None:
                v.window = None
                v._drop_widgets()
                v.set_target(v.anim.target.copy(opacity=0., accepts_input=False), False, 0.)

        for i in range(MAX_WS):
            mon = core.monitor_showing(i)
            if mon is not None:
                self._shown_on[i] = core.monitors[mon].name
        for wp in self._widgets_output:
            if isinstance(wp, Wallpaper):
                wp.moved(time.time())

        self._wall_time = {}
        self._sync_focus()
        self.damage()
        self.damage_once()
        self.ipc.publish()

    """
    Walls, see wall.py and gestures.py
    """
    def wall_touched(self, ws: Workspace) -> None:
        i = self.core.ws.index(ws)
        ws.wall.live = True
        self._catch_up[i] = max([v.anim.started + v.anim.duration for w in ws.windows() if (v := w.w).anim is not None], default=0.)

    def wall_released(self, ws: Workspace, duration: float) -> None:
        ws.wall.live = False
        self._wall_time[self.core.ws.index(ws)] = max(.1, duration)
        self.act(self.core.redraw_all)

    def sync_live(self, ws: Workspace) -> None:
        """
        Only what fingers move
        """
        core, i = self.core, self.core.ws.index(ws)
        mon = core.monitor_showing(i)
        if mon is None or not ws.wall.live:
            return
        core.redraw(mon)
        order = {v: n for n, v in enumerate(core.stack)}
        for w in ws.windows():
            self._sync_window(w, i, order, {})
        if core.cr_ws == i:
            for w in core.pad:
                self._sync_pad(w, True, order, {})
        self._sync_shadows([w.w for w in ws.tiled])
        self.damage()
        self.wake(.1)

    def _sync_ws_distance(self) -> None:
        """
        A wall might be larger than the screen: The way to another workspace leads past everything there is on this side of both of
        them. Otherwise windows which have not been there to be seen would end up in the middle of the screen
        """
        change, self._ws_change = self._ws_change, None
        if change is None:
            return
        m, old, new = change
        vertical = self.wconf.ws_style == 'vertical'
        start, length = (m.y, m.h) if vertical else (m.x, m.w)

        def reach(i: int) -> tuple[float, float]:
            """
            How far it goes beyond the start, and up to where, in screens
            """
            ws = self.core.ws[i]
            boxes = [self._outer(w) for w in ws.tiled + ([] if ws.floating_hidden else ws.floating) if not w.fs]
            k = 1 if vertical else 0
            return max([0., *(start - b[k] for b in boxes)]) / length, max([length, *(b[k] + b[k + 2] - start for b in boxes)]) / length

        first, last = min(old, new), max(old, new)
        self._ws_distance = reach(first)[1] + reach(last)[0]
        camera = self._cameras.get(m.name)
        if camera is not None and self._ws_distance > 1.:
            # Further, but not at the same pace
            camera.duration *= 1. + .4 * math.log2(self._ws_distance)

    def _sync_wall_cameras(self) -> None:
        """
        Going further than what can be seen: the camera pulls back on the way
        """
        t = time.time()
        self._wall_cameras = {}
        for m in self.core.monitors:
            ws = self.core.ws[m.ws]
            if ws.layout != SCROLLING:
                self._wall_seen.pop(m.ws, None)
                continue
            wall = ws.wall
            now = wall.i + wall.size / 2, wall.j + wall.size / 2, wall.size, wall.overview is not None
            before, self._wall_seen[m.ws] = self._wall_seen.get(m.ws, now), now
            distance = math.hypot(now[0] - before[0], now[1] - before[1]) / max(now[2], before[2])
            if distance > 1.01 and not now[3] and not before[3] and self.wconf.camera_enabled and self.wconf.anim_enabled and not wall.live:
                duration = self._wall_time.get(m.ws, self.wconf.anim_time) * (1. + .5 * math.log2(distance))
                strength = 1. - max(.45, 1. / (1. + 3. * self.wconf.camera_strength * (distance - 1.)))
                self._wall_time[m.ws] = duration
                self._cameras[m.name] = self._wall_cameras[m.ws] = Camera((m.x + m.w / 2, m.y + m.h / 2), strength, t, duration)
                self._camera_workspaces = (m.ws,)
                self._camera_old = self._camera_new = -1

    def _outer(self, w: Window) -> Box:
        bw = self.theme.border_width
        x, y = float(w.wx), float(w.wy)
        d = self.core.drag
        if d is not None and d['window'] is w:
            if d['kind'] == 'swap':
                x, y = x + d['dx'], y + d['dy']
        elif w.box is not None:
            return w.box
        return x, y, float(max(1, w.ww) + 2 * bw), float(max(1, w.wh) + 2 * bw)

    def _style(self, view: View) -> dict[str, Any]:
        c = self.wconf
        return {'border': float(self.theme.border_width), 'radius': c.border_radius,
                'opacity': c.opacity_active if view is self.core.active else c.opacity_inactive}

    @staticmethod
    def _sync_shadows(views: list[View]) -> None:
        """
        Tiled windows are next to each other: their shadows are below all of them, and only fall onto those which are really covered
        """
        targets = [(v, v.anim.target) for v in views if v.anim is not None]
        for v, t in targets:
            x, y, w, h = t.box
            covered = [o.z for _, o in targets if o.z < t.z and o.box[0] < x + w and x < o.box[0] + o.box[2] and o.box[1] < y + h and y < o.box[1] + o.box[3]]
            floor = Z_WINDOWS - .5 + (Z_FULLSCREEN if t.z >= Z_FULLSCREEN else 0.)
            depth = t.z - max([floor, *(z + .3 for z in covered)])
            if depth != v.shadow_depth:
                v.shadow_depth = depth
                v.damage()

    def _sync_window(self, w: Window, i: int, order: dict[Any, int], on_top: dict[int, int]) -> None:
        core, view = self.core, w.w
        ws = core.ws[i]
        mon = core.monitor_showing(i)
        floating = w in ws.floating
        first = view.window is None
        view.window = w
        view._validate_widgets()

        name = core.monitors[mon].name if mon is not None else self._shown_on.get(i, core.mon.name)
        m = core.monitors[mon] if mon is not None else next((m for m in core.monitors if m.name == name), core.mon)
        area: Box = (m.x, m.y, m.w, m.h)
        z = Z_WINDOWS + order.get(view, 0)
        if i in on_top and order.get(view, 0) >= on_top[i]:
            z += Z_FULLSCREEN

        if w.fs and ws.fs:
            target = Target(area, z, opacity=1.)
            view.set_size(m.w, m.h)
            view.set_maximized_if_needed(True)
        else:
            target = Target(self._outer(w), z, **self._style(view))
            view.set_size(w.ww, w.wh)
            view.set_maximized_if_needed(False)
            if ws.layout == SCROLLING and w.box is not None:
                # Everything gets smaller together
                wall = ws.wall
                target.scale = w.scale
                target.border *= min(1., w.scale)
                target.radius /= max(1., wall.size / 2)
                if wall.fullscreen is not None and wall.overview is None:
                    target.z += Z_FULLSCREEN
                    if not floating:
                        target.border = target.radius = 0.
                        view.set_maximized_if_needed(wall.covers(w))
        dragged = core.drag is not None and core.drag['window'] is w
        if floating:
            view.shadow_depth = .2
        if not floating and not dragged:
            # Those of the scrolling layout do not end up on other monitors
            target.clip = area if not w.held else None

        view.set_focused(view is core.active and i == core.cr_ws)

        if core.overview and (mon is None or mon == core.cr_mon):
            cell = self.get_overview_cell(i)
            s = cell[2] / m.w
            x, y, bw, bh = target.box
            mapped = target.copy(box=(cell[0] + (x - m.x) * s, cell[1] + (y - m.y) * s, bw * s, bh * s), border=max(1., target.border * s) if target.border > 0 else 0.,
                                 radius=target.radius * s, clip=None if view.visible and mon is not None else cell, accepts_input=False, scale=s)
            hidden = floating and ws.floating_hidden
            view.set_target(mapped.copy(opacity=0. if hidden else 1.), not hidden, start=mapped.copy(opacity=0.) if not view.visible else None)
            view._workspace_shown = mon
            return

        camera = self._cameras.get(m.name)
        if camera is not None and (camera.done(time.time()) or i not in self._camera_workspaces):
            camera = None
        distance = self._ws_distance if camera is not None else 1.
        beside = self._beside(target, m, distance if i > m.ws else -distance).copy(accepts_input=False)

        if mon is None:
            # To the side, together with its workspace
            duration = camera.duration if camera is not None else self.wconf.ws_time
            view.set_target(beside, False, duration, self.ws_curve, camera=camera)
            view._workspace_shown = None
            return

        hidden = floating and (ws.floating_hidden or (core.organizer and i == core.cr_ws))
        if hidden:
            view.set_target(self._smaller(target), False)
        elif first or view.anim is None:
            start = self._smaller(target)
            if ws.layout == SCROLLING and not floating:
                # Out of the middle of its tile
                x, y, bw, bh = target.box
                start = target.copy(box=(x + bw / 2 - .5, y + bh / 2 - .5, 1., 1.), accepts_input=False)
            view.set_target(target, True, start=start)
        elif camera is not None and view._workspace_shown is None and self._camera_new == i:
            # Coming in from the other side
            came_from = distance if i > self._camera_old else -distance
            view.set_target(target.copy(clip=area), True, camera.duration, self.ws_curve,
                            start=self._beside(target, m, came_from) if not view.anim.running(time.time()) else None, camera=camera)
        elif not view.visible:
            view.set_target(target, True, start=self._smaller(target))
        elif dragged:
            view.set_target(target, True, 0.)
        elif ws.wall.live:
            # As it is, unless it has still been on its way when the fingers came down
            view.set_target(target, True, max(0., self._catch_up.get(i, 0.) - time.time()), get_curve('ease-out'))
        else:
            if view._workspace_shown != mon:
                # Moving from one monitor to another
                target.clip = None
                self.wake(self.wconf.anim_time + .05, lambda: self.act(lambda: None))
            elif view.anim.target.clip is None and view.anim.running(time.time()):
                target.clip = None
            view.set_target(target, True, self._wall_time.get(i), camera=self._wall_cameras.get(i))
        view._workspace_shown = mon

    def _beside(self, target: Target, m: Monitor, side: float) -> Target:
        """
        Where windows are as long as another workspace is shown
        """
        style = self.wconf.ws_style
        x, y, w, h = target.box
        area = (m.x, m.y, m.w, m.h)
        if style == 'vertical':
            return target.copy(box=(x, y + side * m.h, w, h), clip=area)
        if style == 'slide':
            return target.copy(box=(x + side * m.w, y, w, h), clip=area)
        return target.copy(opacity=0., clip=area)

    @staticmethod
    def _smaller(target: Target) -> Target:
        x, y, w, h = target.box
        s = .86
        return target.copy(box=(x + w * (1 - s) / 2, y + h * (1 - s) / 2, w * s, h * s), opacity=0., accepts_input=False)

    def _sync_pad(self, w: Window, shown: bool, order: dict[Any, int], on_top: dict[int, int]) -> None:
        core, view = self.core, w.w
        view.window = w
        view.shadow_depth = .2
        view._validate_widgets()
        m = core.mon
        z = Z_WINDOWS + order.get(view, 0)
        if core.cr_ws in on_top and order.get(view, 0) >= on_top[core.cr_ws]:
            z += Z_FULLSCREEN
        target = Target(self._outer(w), z, **self._style(view))
        view.set_size(w.ww, w.wh)
        view.set_maximized_if_needed(False)
        view.set_focused(view is core.active)

        # Coming down from above
        above = target.copy(box=(target.box[0], m.y - target.box[3] - 40., *target.box[2:]), accepts_input=False)
        if not shown or core.organizer or core.overview:
            view.set_target(above, False)
        elif not view.visible:
            view.set_target(target, True, start=above)
        elif (core.drag is not None and core.drag['window'] is w) or w.held or core.cur.wall.live:
            view.set_target(target, True, 0.)
        else:
            view.set_target(target, True)
        view._workspace_shown = core.cr_mon

    def _sync_fixed(self, view: View, name: str) -> None:
        """
        Like Conky: Not a window to work with. There is no way to know about the place it wants to have
        """
        m = next((m for m in self.core.monitors if m.name == name), self.core.mon)
        w, h = view.up_state.size if view.up_state is not None else (0, 0)
        g = self.theme.outer_gaps
        view.set_target(Target((m.x + m.w - m.sr - g - w, m.y + m.st + g, max(1, w), max(1, h)), 50.), not m.fixed_hidden, 0.)

    """
    Bars, launchers, notifications, ..
    """
    def _layers(self) -> list[View]:
        return [v for v in self._views.values() if v.is_layer() and v.up_state is not None and not v._gone]

    def update_layers(self) -> None:
        """
        Where to put them, and how much space they leave
        """
        for i, m in enumerate(self.core.monitors):
            output = next((o for o in self.layout if o.name == m.name), None)
            left, top, right, bottom = 0, 0, 0, 0
            views = [v for v in self._layers() if (v.up_state.fixed_output.name if v.up_state.fixed_output is not None else self.core.mon.name) == m.name]
            # Those which take space for themselves are first
            views.sort(key=lambda v: (v.up_state.size_constraints[3] <= 0, -v.up_state.size_constraints[4], v._handle))
            for v in views:
                anchor, dw, dh, zone, layer, ml, mt, mr, mb = v.up_state.size_constraints[:9]
                a_top, a_bottom, a_left, a_right = bool(anchor & 1), bool(anchor & 2), bool(anchor & 4), bool(anchor & 8)
                x0, y0, x1, y1 = (0, 0, m.w, m.h) if zone < 0 else (left, top, m.w - right, m.h - bottom)

                w = dw if dw > 0 else x1 - x0 - ml - mr
                h = dh if dh > 0 else y1 - y0 - mt - mb
                x = x1 - mr - w if a_right and not a_left else x0 + ml if a_left and (not a_right or dw <= 0) else x0 + (x1 - x0 - w) // 2
                y = y1 - mb - h if a_bottom and not a_top else y0 + mt if a_top and (not a_bottom or dh <= 0) else y0 + (y1 - y0 - h) // 2
                v._size = v._pending_size = (max(1, w), max(1, h))

                hidden = m.fixed_hidden and zone > 0
                horizontal = a_left == a_right
                target = Target((m.x + x, m.y + y, max(1, w), max(1, h)), Z_LAYERS[min(3, max(0, layer))] + .001 * v._handle)
                if hidden:
                    away = (0, -h - y if a_top or not a_bottom else m.h - y) if horizontal and (a_top != a_bottom) else (-w - x if a_left else m.w - x, 0)
                    target = target.copy(box=(target.box[0] + away[0], target.box[1] + away[1], *target.box[2:]), accepts_input=False)
                elif zone > 0:
                    if horizontal and a_top and not a_bottom:
                        top += zone + mt
                    elif horizontal and a_bottom and not a_top:
                        bottom += zone + mb
                    elif a_left and not a_right:
                        left += zone + ml
                    elif a_right and not a_left:
                        right += zone + mr

                if v._was_mapped:
                    if v.anim is None:
                        x_, y_, w_, h_ = target.box
                        v.set_target(target, True, .15, smooth, start=target.copy(opacity=0.) if layer >= 2 and zone <= 0 else None)
                    else:
                        moved = hidden != v.layer_hidden
                        v.set_target(target, True, None if moved else 0.)
                    v.layer_hidden = hidden
            if output is not None or len(views) == 0:
                self.core.set_struts(i, top, bottom, right, left)

    def _wants_keyboard(self, v: View) -> int:
        return v.up_state.size_constraints[9] if v.up_state is not None and len(v.up_state.size_constraints) > 9 else 0

    def layer_mapped(self, view: View) -> None:
        if self._wants_keyboard(view) == 1:
            self._layer_focus = view

    def layer_gone(self, view: View) -> None:
        view.anim = None
        if self._layer_focus is view:
            self._layer_focus = None
        if self._focus_sent is view:
            self._focus_sent = None

    """
    Focus
    """
    def _sync_focus(self) -> None:
        if self.locker.locked:
            return
        exclusive = next((v for v in self._layers() if v._was_mapped and self._wants_keyboard(v) == 1 and v.up_state.size_constraints[4] >= 2), None)
        if exclusive is not None:
            self._layer_focus = exclusive
        elif self._layer_focus is not None and (not self._layer_focus._was_mapped or self._wants_keyboard(self._layer_focus) == 0):
            self._layer_focus = None
        target = self._layer_focus if self._layer_focus is not None else self.core.active
        if target is not self._focus_sent:
            self._focus_sent = target
            if target is not None:
                target.focus()

    def refocus(self) -> None:
        self._focus_sent = None

    def client_focused(self, view: View) -> None:
        """
        The pointer has got onto a view, or it has been clicked
        """
        if view is self._focus_sent or self.locker.locked:
            return
        with self.mutex:
            if view.is_layer():
                self._layer_focus = view
                self._focus_sent = view
                return
            if self._layer_focus is not None and self._wants_keyboard(self._layer_focus) == 1:
                self._focus_sent = None
                self.act(lambda: None)
                return
            self._layer_focus = None
            if self.core.is_managed_here(view) and self.core.drag is None:
                self.core.enter(view)
            self._focus_sent = view if self.core.active is view else None
            self.sync()

    def view_at(self, x: float, y: float) -> Any:
        def contains(box: Box) -> bool:
            return box[0] <= x < box[0] + box[2] and box[1] <= y < box[1] + box[3]

        candidates = [v for v in self._views.values() if v.visible and v.anim is not None and contains(v.anim.target.box) and
                      (v.anim.target.clip is None or contains(v.anim.target.clip))]
        top = max(candidates, key=lambda v: v.anim.target.z if v.anim is not None else 0., default=None)
        return top if top is not None and top.managed and top.window is not None else None

    def _is_empty_at(self, x: float, y: float) -> bool:
        return not any(v.visible and v.anim is not None and v.anim.target.box[0] <= x < v.anim.target.box[0] + v.anim.target.box[2] and
                       v.anim.target.box[1] <= y < v.anim.target.box[1] + v.anim.target.box[3] for v in self._views.values())

    """
    Outputs
    """
    def on_layout_change(self) -> None:
        with self.mutex:
            monitors = [Monitor(o.name, o.pos[0], o.pos[1], o.width, o.height, o.scale) for o in sorted(self.layout, key=lambda o: (o.pos[0], o.pos[1]))]
            if len(monitors) == 0:
                return
            logger.info("Monitors: %s", ", ".join("%s %dx%d+%d+%d" % (m.name, m.w, m.h, m.x, m.y) for m in monitors))
            self.core.set_monitors(monitors, self.wconf.primary)
            if self._started:
                self._setup_outputs()
                if self.locker.locked:
                    self.locker.setup()
                self.act(lambda: None)
                self.wake(.3)

    def _setup_outputs(self) -> None:
        for w in self._widgets_output:
            w.destroy()
        self._widgets_output = []
        for o in self.layout:
            # Never just black: Without any window that would look like something is broken
            path = os.path.expanduser(str(self.wconf.wallpaper or ""))
            if not os.path.isfile(path):
                if self.wconf.wallpaper:
                    logger.warning("There is no wallpaper %s", path)
                path = os.path.join(os.path.dirname(__file__), "default.png")
            self._widgets_output += [self.create_widget(Wallpaper, o, path)]
            if self.wconf.screen_radius > 0:
                self._widgets_output += [self.create_widget(ScreenCorner, o, left, top, self.wconf.screen_radius) for left in (True, False) for top in (True, False)]

    def scale_at(self, box: Box) -> float:
        cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
        scale = next((o.scale for o in self.layout if o.pos[0] <= cx < o.pos[0] + o.width and o.pos[1] <= cy < o.pos[1] + o.height), None)
        return scale if scale is not None else self.layout[0].scale if len(self.layout) > 0 else 1.

    """
    Workspaces, overview
    """
    _camera_workspaces: tuple[int, ...] = ()
    _camera_old = _camera_new = -1
    _ws_change: Optional[tuple[Monitor, int, int]] = None
    _ws_distance = 1.

    def workspace_changed(self, monitor: Monitor, old: int, new: int) -> None:
        self._camera_workspaces = (old, new)
        self._camera_old, self._camera_new = old, new
        self._ws_change = monitor, old, new
        distance = abs(new - old)
        strength = min(.6, self.wconf.camera_strength * (1. + .5 * math.log2(distance))) if self.wconf.camera_enabled and self.wconf.ws_style != 'none' else 0.
        self._cameras[monitor.name] = Camera((monitor.x + monitor.w / 2, monitor.y + monitor.h / 2), strength, time.time(),
                                             self.wconf.ws_time if self.wconf.anim_enabled and self.wconf.ws_style != 'none' else .001)

    def get_wall_offset(self, monitor: str) -> tuple[float, float]:
        """
        How far the wallpaper has moved along with the wall, from -1 to 1
        """
        m = next((m for m in self.core.monitors if m.name == monitor), None)
        if m is None or self.core.ws[m.ws].layout != SCROLLING:
            return 0., 0.
        w = self.core.ws[m.ws].wall
        return math.tanh((w.i + w.size / 2 - 1) / 5), math.tanh((w.j + w.size / 2 - 1) / 5)

    def get_camera(self, monitor: str) -> Optional[Camera]:
        return self._cameras.get(monitor)

    def _sync_overview(self) -> None:
        if self.core.overview == self._overview_on:
            return
        self._overview_on = self.core.overview
        self._overview_changed = time.time()
        for w in self._widgets_overview:
            w.destroy()
        self._widgets_overview = []
        self._overview_monitor = self.core.mon
        if self._overview_on:
            for i in range(MAX_WS):
                self._widgets_overview += [self.create_widget(OverviewCell, None, i, False), self.create_widget(OverviewCell, None, i, True),
                                           self.create_widget(OverviewLabel, None, i, self.conf.workspaces_names[i], max(1., self.core.mon.scale))]
        self.wake(.4)

    def get_overview_progress(self) -> float:
        x = min(1., (time.time() - self._overview_changed) / .3)
        return smooth(x) if self._overview_on else 0.

    def get_overview_cell(self, i: int) -> Box:
        m = self.core.mon
        x0, y0, w, h = m.x + m.sl, m.y + m.st, m.w - m.sl - m.sr, m.h - m.st - m.sb
        rows = math.ceil(MAX_WS / OVERVIEW_COLUMNS)
        gap, label = w * .018, 32.
        cw = min((w - (OVERVIEW_COLUMNS + 1) * gap) / OVERVIEW_COLUMNS, ((h - (rows + 1) * gap) / rows - label) * m.w / m.h)
        ch = cw * m.h / m.w
        left = x0 + (w - OVERVIEW_COLUMNS * cw - (OVERVIEW_COLUMNS - 1) * gap) / 2
        top = y0 + (h - rows * (ch + label) - (rows - 1) * gap) / 2
        return left + (i % OVERVIEW_COLUMNS) * (cw + gap), top + (i // OVERVIEW_COLUMNS) * (ch + label + gap), cw, ch

    def _overview_at(self, x: float, y: float) -> Optional[int]:
        for i in range(MAX_WS):
            bx, by, bw, bh = self.get_overview_cell(i)
            if bx <= x < bx + bw and by <= y < by + bh:
                return i
        return None

    def _overview_key(self, name: str) -> bool:
        s = self.core.overview_selected
        moves = {'Left': s - 1, 'Right': s + 1, 'Up': s - OVERVIEW_COLUMNS, 'Down': s + OVERVIEW_COLUMNS}
        if name in moves:
            self.core.overview_selected = moves[name] % MAX_WS
        elif name in ('Return', 'KP_Enter', 'space'):
            self.core.leave_overview(s)
        elif name == 'Escape':
            self.core.leave_overview(None)
        else:
            return False
        return True

    """
    Input
    """
    def _modifiers(self, depressed: int, latched: int, locked: int, group: int) -> bool:
        self._raw_modifiers = (depressed, latched, locked, group)
        return bool(PyWM._modifiers(self, depressed, latched, locked, group))

    def on_modifiers(self, modifiers: PyWMModifiers, last_modifiers: PyWMModifiers) -> bool:
        """
        Super on its own is the overview, as in newm
        """
        with self.mutex:
            before, now = self._to_mod(last_modifiers), self._to_mod(modifiers)
            meta = self.conf.meta
            if now & meta and not before & meta:
                self._super_alone = now == meta
            elif before & meta and not now & meta:
                moving = self.gestures.overlay is not None
                self.gestures.modifiers_released()
                if self._super_alone and not moving and now == 0 and self.wconf.super_overview and not self.locker.locked and \
                        self.core.capture is None and self.core.on_wall():
                    self.act(self.core.toggle_overview)
                self._super_alone = False
            elif now != before:
                self._super_alone = False
        return False

    def _get_mod(self) -> int:
        return self._to_mod(self.modifiers)

    @staticmethod
    def _to_mod(m: PyWMModifiers) -> int:
        return (MOD_SHIFT if m.shift else 0) | (MOD_CTRL if m.ctrl else 0) | (MOD_ALT if m.alt else 0) | (MOD_LOGO if m.logo else 0) | \
            (MOD_3 if m.mod2 else 0) | (MOD_5 if m.mod3 else 0)

    def _get_keysym(self, name: str) -> Any:
        if name not in self._keysyms:
            self._keysyms[name] = keysym(name)
        return self._keysyms[name]

    def on_key(self, time_msec: int, keycode: int, state: int, keysyms: str) -> bool:
        if self.locker.locked:
            if state == PYWM_PRESSED:
                with self.mutex:
                    self.locker.key(keycode, keysyms, self._raw_modifiers)
            return True
        if any(keysyms.startswith(p) for p in _modifier_keys):
            return False

        with self.mutex:
            self._super_alone = False
            if state != PYWM_PRESSED:
                if self._repeat is not None and self._repeat[0] == keycode:
                    self._repeat = None
                if keycode in self._captured:
                    self._captured.discard(keycode)
                    return True
                return False

            self.gestures.interrupt()
            mod, key = self._get_mod(), self._get_keysym(keysyms)
            key = next((k for k in self._keys.get(keycode, []) if any(b.key == k and b.mod == mod for b in self.conf.bindings)), key)
            if self.core.overview and mod == 0 and self._overview_key(keysyms):
                self._captured.add(keycode)
                self.sync()
                return True
            if self.core.key(mod, key, keysyms):
                self._captured.add(keycode)
                actions = [b for b in self.conf.bindings if b.key == key and b.mod == mod]
                if any(b.action.startswith(_repeated) or (b.action == 'exec' and keysyms.startswith("XF86")) for b in actions):
                    self._repeat = (keycode, mod, key, keysyms, time.time() + .45)
                self.sync()
                return True
            # Nobody there to type into - except for a window which is not visible anymore
            return self._layer_focus is None and self.core.active is None or self.core.overview

    def _repeat_keys(self) -> None:
        while self._running:
            time.sleep(.04)
            if self._repeat is None:
                continue
            with self.mutex:
                r = self._repeat
                if r is not None and time.time() >= r[4]:
                    if self._get_mod() != r[1] or self.locker.locked:
                        self._repeat = None
                    else:
                        self.core.key(r[1], r[2], r[3])
                        self.sync()

    def _meta(self) -> bool:
        return bool(self._get_mod() & self.conf.meta)

    def on_motion(self, time_msec: int, delta_x: float, delta_y: float) -> bool:
        self._update_light()
        if self.locker.locked or len(self.core.monitors) == 0:
            return False
        with self.mutex:
            x, y = self.cursor_pos
            if self._meta() and self.core.on_wall() and self.gestures.motion(delta_x, delta_y):
                self._super_alone = False
                return True
            if self.core.overview:
                i = self._overview_at(x, y)
                if i is not None and i != self.core.overview_selected:
                    self.core.overview_selected = i
                    self.sync()
            elif self.core.drag is not None:
                self.act(self.core.motion, x, y)
            elif self.core.monitor_at(x, y) not in (None, self.core.cr_mon):
                self.act(self.core.motion, x, y)
        return False

    def on_button(self, time_msec: int, button: int, state: int) -> bool:
        if self.locker.locked:
            return True
        with self.mutex:
            x, y = self.cursor_pos
            self._super_alone = False
            if state != PYWM_PRESSED:
                if button == 273:
                    self.gestures.resizing = False
                if button in self._captured_buttons:
                    self._captured_buttons.discard(button)
                    if self.core.drag is not None:
                        self.core.button_release(x, y)
                        # Clients have seen the pointer passing by
                        self._focus_sent = None
                        self.sync()
                    return True
                return False

            if self.core.overview:
                self._captured_buttons.add(button)
                i = self._overview_at(x, y)
                self.act(self.core.leave_overview, i)
                return True

            if self._meta() and self.core.on_wall():
                # Moving the pointer is all it takes, the right button makes it resize instead
                self.gestures.resizing = button == 273
                self._captured_buttons.add(button)
                return True

            if self._meta() and self.core.button_press(button, bool(self._get_mod() & MOD_ALT), x, y):
                self._captured_buttons.add(button)
                self.sync()
                return True

            if self._is_empty_at(x, y):
                # Would take the focus away from everything
                self._captured_buttons.add(button)
                return True
        return False

    def on_axis(self, time_msec: int, source: int, orientation: int, delta: float, delta_discrete: int) -> bool:
        if self.locker.locked:
            return True
        with self.mutex:
            if self.core.overview:
                return True
            if self._meta() and delta != 0 and self.core.on_wall():
                self._super_alone = False
                d = delta if self.wconf.natural_scroll else -delta
                if source != 1:
                    # A wheel only knows one direction, and has got to turn quite a bit
                    d *= 5.
                    if self._get_mod() & MOD_SHIFT:
                        orientation = 1 - orientation
                self.gestures.axis(-d if orientation == 1 else 0., -d if orientation == 0 else 0.)
                return True
        return False

    def on_gesture(self, kind: str, time_msec: int, args: list[Union[float, int]]) -> bool:
        """
        Three fingers to the left or right: Next workspace. Up: Overview. On a wall it is as in newm, see gestures.py
        """
        if kind != "swipe" or self.locker.locked:
            return False
        with self.mutex:
            self._super_alone = False
            if len(args) == 1:
                fingers = int(args[0])
                if fingers < 2:
                    # Has been the end
                    ours, self._swipe_ours, self._swipe = self._swipe_ours, False, None
                    self.gestures.swipe_end()
                    return ours
                if self.gestures.swipe(fingers, None):
                    self._swipe, self._swipe_ours = None, True
                    return True
                self._swipe = [0., 0.] if fingers == 3 or (fingers == 4 and not self.core.on_wall()) else None
                self._swipe_done = False
                self._swipe_ours = self._swipe is not None
                return self._swipe_ours
            if len(args) >= 3 and self.gestures.swipe(int(args[0]), (float(args[1]), float(args[2]))):
                return True
            if self._swipe is None:
                return self._swipe_ours
            if len(args) >= 3 and int(args[0]) != 0:
                if self._swipe_done:
                    return True
                self._swipe = [self._swipe[0] + float(args[1]), self._swipe[1] + float(args[2])]
                x, y = self._swipe
                if abs(x) > 180 and abs(x) > 1.5 * abs(y):
                    self._swipe = [0., 0.]
                    right = (x < 0) == self.wconf.natural_scroll
                    self.act(self.core.next_workspace, 1 if right else -1)
                elif abs(y) > 150 and abs(y) > 1.5 * abs(x):
                    # Only once until the fingers have been lifted
                    self._swipe_done = True
                    if (y < 0) != self.core.overview:
                        self.act(self.core.toggle_workspace_overview)
                return True
        return False

    def on_idle(self, elapsed: float, idle_inhibited: bool) -> None:
        self._idle_for = elapsed
        after = self.wconf.lock_after
        if after > 0 and elapsed >= after and not idle_inhibited and not self.locker.locked and not self._idle_locked:
            self._idle_locked = True
            self.core.backend.lock()
        elif elapsed == 0:
            self._idle_locked = False

    """
    For bars
    """
    def describe(self) -> dict[str, Any]:
        res = self.core.get_state()
        active = self.core.active
        res['title'] = active.title if active is not None else None
        res['app_id'] = active.app_id if active is not None else None
        res['focused'] = active._handle if active is not None else None
        return res

    def describe_windows(self) -> list[dict[str, Any]]:
        res = []
        pads = {id(w): self.core.pad_names[k] for k, pad in self.core.pads.items() for w in pad}
        for v in self._views.values():
            w = v.window
            if not v.managed or w is None:
                continue
            res += [{'id': v._handle, 'title': v.title, 'app_id': v.app_id, 'pid': v.pid, 'xwayland': bool(v.is_xwayland),
                     'workspace': self.core.workspace_of(v), 'scratchpad': pads.get(id(w)), 'floating': not self.is_tiled(w), 'fullscreen': self.core.is_fullscreen(w),
                     'focused': v is self.core.active, 'visible': v.visible, 'urgent': v in self.core.urgent,
                     'geometry': [w.wx, w.wy, w.ww, w.wh]}]
        return res
