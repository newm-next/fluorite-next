"""
Reads the very same ~/.config/fluorite/fluorite.conf (libconfuse syntax) as Fluorite on X11, plus ~/.config/fluorite/wayland.conf for
its colors, borders and gaps, and whatever X11 leaves to other programs (keyboard layout, outputs, compositor effects, ...)
"""
from __future__ import annotations
from typing import Any, Callable, Iterator, Optional, Union

import ctypes
import logging
import os
import re

logger = logging.getLogger(__name__)

CASCADE, DWM, CENTERED, STACKED, SCROLLING = range(5)
# The last one is that of newm
LAYOUTS = ["cascade", "dwm", "centered", "stacked", "scrolling"]
UP, DOWN, RESET = range(3)
MAX_WS = 10


class ConfigError(Exception):
    pass


"""
libconfuse
"""
_token = re.compile(r'''
    (?P<skip>\s+|\#[^\n]*|//[^\n]*|/\*.*?\*/)
  | (?P<punct>\+=|[={},()])
  | "(?P<double>(?:\\.|[^"\\])*)"
  | '(?P<single>(?:\\.|[^'\\])*)'
  | (?P<word>[^\s"'={},()\#+]+)
''', re.X | re.S)

_escapes = {'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f', 'a': '\a', 'e': '\x1b', '\n': ''}


def _unescape(s: str) -> str:
    s = re.sub(r'\$\{(\w+)(?::-([^}]*))?\}', lambda m: os.environ.get(m[1], m[2] or ''), s)
    return re.sub(r'\\(.)', lambda m: _escapes.get(m[1], m[1]), s, flags=re.S)


def _tokenize(text: str) -> Iterator[tuple[str, str, int]]:
    at = 0
    while at < len(text):
        m = _token.match(text, at)
        line = text.count('\n', 0, at) + 1
        if m is None:
            raise ConfigError("line %d: unexpected %r" % (line, text[at:at + 20]))
        at = m.end()
        if m['punct'] is not None:
            yield 'punct', m['punct'], line
        elif m['double'] is not None:
            yield 'value', _unescape(m['double']), line
        elif m['single'] is not None:
            yield 'value', re.sub(r"\\(['\\])", r'\1', m['single']), line
        elif m['word'] is not None:
            yield 'value', m['word'], line


TValue = Union[str, list[str]]


class Section:
    """
    Values are strings or lists of strings, sections with a title might occur several times
    """
    def __init__(self, title: str = '') -> None:
        self.title = title
        self.values: dict[str, TValue] = {}
        self.sections: dict[str, list[Section]] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def get_list(self, key: str) -> list[str]:
        v = self.values.get(key, [])
        return v if isinstance(v, list) else [v]

    def get_bool(self, key: str, default: bool) -> bool:
        v = self.values.get(key)
        if v is None:
            return default
        if str(v).lower() in ('true', 'yes', 'on', '1'):
            return True
        if str(v).lower() in ('false', 'no', 'off', '0'):
            return False
        raise ConfigError("%s: %r is neither true nor false" % (key, v))

    def get_float(self, key: str, default: float) -> float:
        v = self.values.get(key)
        try:
            return default if v is None else float(v)  # type: ignore
        except (TypeError, ValueError):
            raise ConfigError("%s: %r is not a number" % (key, v))


def parse(text: str) -> Section:
    tokens = list(_tokenize(text)) + [('end', '', text.count('\n') + 1)]
    at = 0

    def expect(kind: str, *values: str) -> str:
        nonlocal at
        k, v, line = tokens[at]
        if k != kind or (values and v not in values):
            raise ConfigError("line %d: expected %s, found %r" % (line, " or ".join(values) if values else "a " + kind, v))
        at += 1
        return v

    def value() -> TValue:
        nonlocal at
        if tokens[at][:2] != ('punct', '{'):
            return expect('value')
        at += 1
        result: list[str] = []
        while tokens[at][:2] != ('punct', '}'):
            result += [expect('value')]
            if tokens[at][:2] == ('punct', ','):
                at += 1
        at += 1
        return result

    def section(title: str, nested: bool) -> Section:
        nonlocal at
        result = Section(title)
        while True:
            kind, name, line = tokens[at]
            if kind == 'end' and not nested:
                return result
            if nested and (kind, name) == ('punct', '}'):
                at += 1
                return result
            expect('value')

            kind, v, line = tokens[at]
            if kind == 'punct' and v in ('=', '+='):
                at += 1
                new = value()
                if v == '+=':
                    new = result.get_list(name) + (new if isinstance(new, list) else [new])
                result.values[name] = new
            else:
                sub_title = expect('value') if kind == 'value' else ''
                expect('punct', '{')
                result.sections.setdefault(name, []).append(section(sub_title, True))

    return section('', False)


"""
Keys
"""
MOD_SHIFT, MOD_CTRL, MOD_ALT, MOD_3, MOD_LOGO, MOD_5 = 1, 4, 8, 32, 64, 128
_modifiers = {'mod4': MOD_LOGO, 'super': MOD_LOGO, 'mod3': MOD_3, 'mod2': 0, 'mod1': MOD_ALT, 'alt': MOD_ALT, 'shift': MOD_SHIFT,
              'ctrl': MOD_CTRL, 'control': MOD_CTRL, 'mod5': MOD_5}

try:
    _xkb: Any = ctypes.CDLL("libxkbcommon.so.0")
    _xkb.xkb_keysym_from_name.restype = ctypes.c_uint32
    _xkb.xkb_keysym_from_name.argtypes = [ctypes.c_char_p, ctypes.c_int]
except OSError:
    _xkb = None


def keysym(name: str) -> Any:
    """
    Something to compare keys by: Some of them have got several names
    """
    if len(name) == 1 and name.isupper():
        # Shift is part of the modifiers
        name = name.lower()
    if _xkb is None:
        return name.lower()
    return _xkb.xkb_keysym_from_name(name.encode(), 0) or _xkb.xkb_keysym_from_name(name.encode(), 1) or None


class Binding:
    def __init__(self, mod: int, key: Any, action: str, arg: Any) -> None:
        self.mod = mod
        self.key = key
        self.action = action
        self.arg = arg

    def __repr__(self) -> str:
        return "<%d+%s %s(%s)>" % (self.mod, self.key, self.action, self.arg)


# Kind of argument each action takes
VOID, MODE, WORKSPACE, LAYOUT, TEXT = range(5)

ACTIONS = {
    'close_window': VOID, 'swap_with_master': VOID, 'focus_next_window': VOID, 'focus_prev_window': VOID,
    'focus_next_workspace': VOID, 'focus_prev_workspace': VOID, 'tile_window': VOID, 'tile_all': VOID, 'toggle_fullscreen': VOID,
    'hide_show_floating': VOID, 'hide_show_scratchpad': VOID, 'send_window_next_workspace': VOID, 'send_window_prev_workspace': VOID,
    'focus_next_monitor': VOID, 'reset_master_offset': VOID, 'add_window_scratchpad': VOID, 'del_window_scratchpad': VOID,
    'center_scratchpad_window': VOID, 'toggle_fixed_strut': VOID, 'cycle_layouts': VOID, 'close_fluorite': VOID,
    'toggle_organizer': VOID, 'window_rotate': MODE, 'stack_rotate': MODE, 'change_master_offset': MODE,
    'show_workspace': WORKSPACE, 'send_window_to_workspace': WORKSPACE, 'change_layout': LAYOUT, 'exec': TEXT,
    'scrolling_focus_left': VOID, 'scrolling_focus_right': VOID, 'scrolling_move_left': VOID, 'scrolling_move_right': VOID,
    'scrolling_resize_inc': VOID, 'scrolling_resize_dec': VOID, 'scrolling_move_window_to_column_left': VOID,
    'scrolling_move_window_to_column_right': VOID, 'scrolling_focus_up': VOID, 'scrolling_focus_down': VOID,
    'scrolling_move_up': VOID, 'scrolling_move_down': VOID, 'toggle_scratchpad_key': TEXT,

    # Only on Wayland
    'toggle_overview': VOID, 'toggle_workspace_overview': VOID, 'toggle_window_floating': VOID, 'lock': VOID, 'reload': VOID,
    'scrolling_resize_taller': VOID, 'scrolling_resize_shorter': VOID, 'scrolling_zoom_in': VOID, 'scrolling_zoom_out': VOID,
    'scrolling_cycle_stack': VOID,
}


def parse_mode(arg: str) -> int:
    return {'down': DOWN, 'reset': RESET}.get(arg.lower(), UP)


def parse_layout(arg: str) -> int:
    arg = 'scrolling' if arg.lower() in ('newm', 'grid') else arg
    return LAYOUTS.index(arg.lower()) if arg.lower() in LAYOUTS else CASCADE


def _parse_binding(title: str, action: str, arg: str) -> Optional[Binding]:
    mod, key = 0, None
    for part in title.split('+'):
        if part.lower() in _modifiers:
            mod |= _modifiers[part.lower()]
        else:
            key = keysym(part)
            if key is None:
                logger.warning("bind %s: unknown key %r", title, part)
                return None

    action = action.lower()
    if action not in ACTIONS:
        logger.warning("bind %s: unknown action %r", title, action)
        return None

    parsed: Any = None
    kind = ACTIONS[action]
    if kind == MODE:
        parsed = parse_mode(arg)
    elif kind == LAYOUT:
        parsed = parse_layout(arg)
    elif kind == WORKSPACE:
        try:
            parsed = min(MAX_WS - 1, max(0, int(arg) - 1))
        except ValueError:
            logger.warning("bind %s: %r is not a workspace", title, arg)
            return None
    elif kind == TEXT:
        parsed = arg
    return Binding(mod, key, action, parsed)


"""
fluorite.conf
"""
class Config:
    def __init__(self) -> None:
        self.meta = MOD_LOGO
        self.follow_windows = False
        self.force_floating = False
        self.warp_cursor = False
        self.jump_to_urgent = True
        self.starting_layout = CASCADE
        self.workspaces_names = [str((i + 1) % 10) for i in range(MAX_WS)]
        self.floating_windows: list[str] = []
        self.fixed_windows: list[str] = []
        self.swallowing_windows: list[str] = []
        self.bindings: list[Binding] = []

    @staticmethod
    def load(path: str) -> Config:
        """
        Raises ConfigError or OSError
        """
        with open(path) as f:
            root = parse(f.read())
        c = Config()
        c.meta = _modifiers.get(str(root.get('meta_key', 'Mod4')).lower(), 0) or MOD_LOGO
        c.follow_windows = root.get_bool('follow_windows', c.follow_windows)
        c.force_floating = root.get_bool('force_floating', c.force_floating)
        c.warp_cursor = root.get_bool('warp_cursor', c.warp_cursor)
        c.jump_to_urgent = root.get_bool('jump_to_urgent', c.jump_to_urgent)
        c.starting_layout = parse_layout(str(root.get('starting_layout', 'cascade')))
        for i, name in enumerate(root.get_list('workspaces_names')[:MAX_WS]):
            c.workspaces_names[i] = name
        c.floating_windows = root.get_list('floating_windows')
        c.fixed_windows = root.get_list('fixed_windows')
        c.swallowing_windows = root.get_list('swallowing_windows')

        for s in root.sections.get('bind', []):
            b = _parse_binding(s.title, str(s.get('action', '')), str(s.get('arg', '')))
            if b is not None:
                c.bindings += [b]
        for s in root.sections.get('multi_bind', []):
            args = s.get_list('arg')
            for i, action in enumerate(s.get_list('action')):
                b = _parse_binding(s.title, action, args[i] if i < len(args) else '')
                if b is not None:
                    c.bindings += [b]
        return c


def matches(names: list[str], *candidates: Optional[str]) -> bool:
    """
    X11 has got a class and an instance to compare to, usually only differing in case. Wayland just has the app id
    """
    have = {c.lower() for c in candidates if c}
    return any(n.lower() in have for n in names)


"""
wayland.conf
"""
class Theme:
    """
    Colors, borders and gaps. A color can be given by its name in the section "colors": accent, color0 .. color15
    """
    def __init__(self, root: Optional[Section] = None) -> None:
        root = root if root is not None else Section()

        def section(name: str) -> Section:
            return root.sections.get(name, [Section()])[-1]

        colors, b, l = section('colors'), section('border'), section('layout')
        self._colors = {k: v for k, v in colors.values.items() if isinstance(v, str)}
        self.border_width = max(0, int(b.get_float('width', 2)))
        self.border_focused = self.color(b.get('focused', 'accent' if 'accent' in self._colors else None), '#eb6f92')
        self.border_unfocused = self.color(b.get('unfocused', 'color8' if 'color8' in self._colors else None), '#524f67')
        self.inner_gaps = int(l.get_float('inner_gaps', 10))
        self.outer_gaps = int(l.get_float('outer_gaps', 20))
        self.stack_offset = int(l.get_float('stack_offset', 5))
        self.default_master_offset = int(l.get_float('default_master_offset', 0))

    def color(self, value: Any, default: str) -> str:
        if value is None:
            return default
        color = str(value)
        for _ in range(10):
            color = self._colors.get(color, color)
        if re.fullmatch(r'#?([0-9a-fA-F]{6}|[0-9a-fA-F]{8})', color) is None:
            logger.warning("Not a color: %r", value)
            return default
        return '#' + color.lstrip('#')


class WaylandConfig:
    def __init__(self, root: Optional[Section] = None) -> None:
        root = root if root is not None else Section()
        none = Section()

        def section(name: str) -> Section:
            found = root.sections.get(name, [])
            return found[-1] if found else none

        self.theme = Theme(root)
        self.primary = root.get('primary')
        self.autostart = root.get_list('autostart')
        self.wallpaper = root.get('wallpaper')
        # As on X11 an application asking for fullscreen only gets told so, but stays where it is
        self.client_fullscreen = root.get_bool('client_fullscreen', False)
        self.xwayland = root.get_bool('xwayland', True)

        k = section('keyboard')
        self.keyboard = {key: str(k.get(key, '')) for key in ('layout', 'variant', 'model', 'options')}

        p = section('pointer')
        self.natural_scroll = p.get_bool('natural_scroll', True)
        self.tap_to_click = p.get_bool('tap_to_click', True)
        self.cursor_theme = p.get('cursor_theme')
        self.cursor_size = int(p.get_float('cursor_size', 0))

        self.outputs: list[dict[str, Any]] = []
        for o in root.sections.get('output', []):
            output: dict[str, Any] = {'name': o.title, 'scale': o.get_float('scale', 1.)}
            for key in ('width', 'height', 'mHz', 'pos_x', 'pos_y'):
                if o.get(key) is not None:
                    output[key] = int(o.get_float(key, 0))
            # Clockwise, the protocol counts the other way round
            rotate = o.get_float('rotate', 0)
            if rotate in (0, 90, 180, 270):
                output['transform'] = int(-rotate // 90 % 4)
            else:
                logger.warning("output %s: rotate has to be 0, 90, 180 or 270", o.title)
            if not o.get_bool('enabled', True):
                output['enabled'] = False
            self.outputs += [output]

        a = section('animation')
        self.anim_enabled = a.get_bool('enabled', True)
        self.anim_time = max(0.01, a.get_float('time', .4))
        curve = a.get('curve', 'snappy')
        self.anim_curve: Any = curve if isinstance(curve, str) else tuple(float(x) for x in curve)
        self.anim_squash = a.get_float('squash', .04)

        ws = section('workspace')
        style = str(ws.get('style', 'slide')).lower()
        if style not in ('slide', 'vertical', 'fade', 'none'):
            logger.warning("workspace: unknown style %r, using slide", style)
            style = 'slide'
        self.ws_style = style
        self.ws_time = max(0.01, ws.get_float('time', self.anim_time * 1.35))
        curve = ws.get('curve', 'smooth')
        self.ws_curve: Any = curve if isinstance(curve, str) else tuple(float(x) for x in curve)

        b = section('border')
        self.border_radius = max(0., b.get_float('radius', 12))
        gradient = b.get('gradient')
        self.border_gradient = [self.theme.color(c, self.theme.border_focused) for c in gradient] if isinstance(gradient, list) else gradient
        self.border_angle = b.get_float('angle', 45)
        self.border_turn = b.get_float('turn', 180)
        self.border_turn_time = b.get_float('turn_time', .8)
        # Lights up where the cursor gets close
        self.border_reactive = b.get_bool('reactive', False)
        self.border_reactive_distance = max(1., b.get_float('reactive_distance', 200))
        self.border_reactive_strength = max(0., b.get_float('reactive_strength', 1))
        # All the time, seconds for a whole turn
        self.border_loop = b.get_bool('loop', False)
        self.border_loop_time = max(.5, abs(b.get_float('loop_time', 6))) * (-1. if b.get_float('loop_time', 6) < 0 else 1.)

        s = section('shadow')
        self.shadow_enabled = s.get_bool('enabled', True)
        self.shadow_size = max(1., s.get_float('size', 18))
        self.shadow_offset = s.get_float('offset_x', 0), s.get_float('offset_y', 5)
        self.shadow_color = self.theme.color(s.get('color'), '#000000a0')

        o2 = section('opacity')
        self.opacity_active = min(1., max(.05, o2.get_float('active', 1)))
        self.opacity_inactive = min(1., max(.05, o2.get_float('inactive', 1)))

        bl = section('blur')
        self.blur_windows = bl.get_list('windows')
        self.blur_radius = int(bl.get_float('radius', 5))
        self.blur_passes = int(bl.get_float('passes', 2))

        # How fast fingers move things, as in newm
        s = section('scrolling')
        self.swipe_factor = max(.1, s.get_float('swipe_factor', 4))
        self.zoom_factor = max(.1, s.get_float('zoom_factor', 4))
        self.move_factor = max(.1, s.get_float('move_factor', 2))
        self.finger_inertia = min(.98, max(0., s.get_float('inertia', .8)))
        self.super_overview = s.get_bool('super_overview', True)
        self.launcher = s.get('launcher')

        c = section('camera')
        self.camera_enabled = c.get_bool('enabled', True)
        self.camera_strength = min(.6, max(0., c.get_float('strength', .12)))
        self.wallpaper_depth = min(3., max(0., c.get_float('depth', 1)))

        self.resize_blend_time = max(0., root.get_float('resize_blend_time', .15))
        self.fade_time = max(0., root.get_float('fade_time', .6))
        self.screen_radius = max(0., root.get_float('screen_radius', 0))

        lo = section('lock')
        self.lock_command = lo.get('command')
        self.lock_after = max(0., lo.get_float('after', 0))

    @staticmethod
    def load(path: str) -> WaylandConfig:
        with open(path) as f:
            return WaylandConfig(parse(f.read()))


def parse_color(color: str) -> tuple[float, float, float, float]:
    c = color.strip().lstrip('#')
    if len(c) not in (6, 8) or re.fullmatch(r'[0-9a-fA-F]+', c) is None:
        logger.warning("Not a color: %r", color)
        c = 'ff00ff'
    c = c if len(c) == 8 else c + 'ff'
    r, g, b, a = (int(c[i:i + 2], 16) / 255. for i in (0, 2, 4, 6))
    return r, g, b, a
