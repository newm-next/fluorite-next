"""
What Fluorite does, following fluorite.c function by function. Everything Wayland is behind Backend.

Two notions of focus, as on X11: Each list of windows remembers its focused one (Window.fc), and there is the view which actually
has got the keyboard (Core.active).
"""
from __future__ import annotations
from typing import Any, Callable, Optional

import logging
import time

from .conf import Config, Theme, Binding, keysym, matches, \
    CASCADE, DWM, CENTERED, STACKED, SCROLLING, LAYOUTS, UP, DOWN, RESET, MAX_WS, \
    ACTIONS, VOID, MODE, WORKSPACE, LAYOUT, TEXT, parse_mode, parse_layout
from .model import Window, Workspace, Monitor, arrange, div

logger = logging.getLogger(__name__)

BUTTON_LEFT, BUTTON_RIGHT, BUTTON_MIDDLE = 272, 273, 274


class Backend:
    """
    All of these get a view, i.e. whatever has been passed to Core.map
    """
    def close(self, view: Any) -> None: ...
    def execute(self, command: str) -> None: ...
    def warp_cursor(self, x: float, y: float) -> None: ...
    def get_cursor(self) -> tuple[float, float]: return 0., 0.
    def view_at(self, x: float, y: float) -> Any: return None
    def terminate(self) -> None: ...
    def lock(self) -> None: ...
    def reload(self) -> None: ...
    def is_descendant(self, parent: int, child: int) -> bool: return False
    def workspace_changed(self, monitor: Monitor, old: int, new: int) -> None: ...
    def min_size(self, view: Any) -> tuple[int, int]: return 0, 0


class Core:
    def __init__(self, backend: Backend, config: Config, theme: Theme) -> None:
        self.backend = backend
        self.conf = config
        self.theme = theme
        self.ws = [Workspace(config.starting_layout, theme.default_master_offset) for _ in range(MAX_WS)]
        self.monitors: list[Monitor] = []
        self.cr_mon = 0
        self.cr_ws = 0

        self.pads: dict[Any, list[Window]] = {}
        self.pad_names: dict[Any, str] = {}
        self.shown_pad: Any = None
        # Called with the next key pressed
        self.capture: Optional[Callable[[Any, str], None]] = None

        self.fixed: list[tuple[Any, str]] = []
        self.organizer = False
        self.overview = False
        self.overview_selected = 0

        self.active: Any = None
        self.urgent: set[Any] = set()
        # Bottom to top
        self.stack: list[Any] = []

        self._no_warp = False
        # Moving, resizing or swapping windows using the pointer
        self.drag: Optional[dict[str, Any]] = None

    """
    Helpers
    """
    @property
    def mon(self) -> Monitor:
        return self.monitors[self.cr_mon]

    @property
    def cur(self) -> Workspace:
        return self.ws[self.cr_ws]

    @property
    def pad(self) -> list[Window]:
        return self.pads.get(self.shown_pad, []) if self.shown_pad is not None else []

    def monitor_showing(self, ws: int) -> Optional[int]:
        return next((i for i, m in enumerate(self.monitors) if m.ws == ws), None)

    def monitor_at(self, x: float, y: float) -> Optional[int]:
        return next((i for i, m in enumerate(self.monitors) if m.contains(x, y)), None)

    def workspace_of(self, view: Any) -> Optional[int]:
        return next((i for i, ws in enumerate(self.ws) for w in ws.windows() if w.w is view), None)

    def find(self, view: Any) -> Optional[Window]:
        """
        Also in scratchpads
        """
        for ws in self.ws:
            for w in ws.windows():
                if w.w is view:
                    return w
        return next((w for pad in self.pads.values() for w in pad if w.w is view), None)

    def is_managed_here(self, view: Any) -> bool:
        if view is None:
            return False
        if any(w.w is view for w in self.pad):
            return True
        hidden = self.cur.floating_hidden or self.organizer
        return any(w.w is view for w in self.cur.tiled + ([] if hidden else self.cur.floating))

    def focused_view(self) -> Any:
        if self.is_managed_here(self.active):
            return self.active
        return next((w.w for w in self.cur.windows() if w.fc), None)

    def focused_window(self) -> Optional[Window]:
        view = self.focused_view()
        return self.find(view) if view is not None else None

    @staticmethod
    def _reset_focus(l: list[Window]) -> None:
        for w in l:
            w.fc = False

    def _add(self, l: list[Window], w: Window) -> None:
        self._reset_focus(l)
        if len(l) > 0:
            l[0].fs = False
        l.insert(0, w)
        w.fc = True

    def _add_tiled(self, ws: Workspace, w: Window) -> None:
        w.gi = None
        if ws.layout != SCROLLING:
            self._add(ws.tiled, w)
            return
        focused = next((o for o in ws.tiled if o.fc), None)
        self._reset_focus(ws.tiled)
        w.fc = True
        ws.tiled.append(w)
        ws.wall.add(w, focused, self.backend.min_size(w.w) if w.w is not None else (0, 0))

    def _remove(self, l: list[Window], w: Window) -> None:
        """
        The next one (or the previous one if it has been the last one) is focused. On a wall: the closest one, if it had the focus
        """
        i = l.index(w)
        del l[i]
        wall = next((ws.wall for ws in self.ws if ws.tiled is l and ws.layout == SCROLLING), None)
        if len(l) == 0:
            self.active = None
        elif wall is not None and w.gi is not None:
            successor = next((o for o in l if o.fc), None)
            if successor is None:
                successor = wall.closest(w.gi + w.gw / 2, w.gj + w.gh / 2) or l[-1]
                successor.fc = True
                wall.focus(successor)
            self.active = successor.w
        else:
            successor = l[i] if i < len(l) else l[-1]
            self._reset_focus(l)
            successor.fc = True
            self.active = successor.w
        w.gi = w.fi = w.box = None
        w.scale = 1.

    def raise_(self, view: Any) -> None:
        if view in self.stack:
            self.stack.remove(view)
        self.stack.append(view)

    def lower(self, view: Any) -> None:
        if view in self.stack:
            self.stack.remove(view)
        self.stack.insert(0, view)

    def _warp(self, w: Optional[Window]) -> None:
        if w is not None and self.conf.warp_cursor and not self._no_warp:
            self.backend.warp_cursor(*self._center(w))

    def _center(self, w: Window) -> tuple[float, float]:
        if w.fs:
            m = self.mon
            return m.x + m.w / 2, m.y + m.h / 2
        if w.box is not None:
            return w.box[0] + w.box[2] / 2, w.box[1] + w.box[3] / 2
        bw = self.theme.border_width
        return w.wx + bw + w.ww / 2, w.wy + bw + w.wh / 2

    """
    Redraw
    """
    def redraw(self, mon: Optional[int] = None) -> None:
        mon = self.cr_mon if mon is None else mon
        if len(self.monitors) == 0:
            return
        m = self.monitors[mon]
        ws = self.ws[m.ws]

        if self.organizer and m.ws == self.cr_ws and len(ws.tiled) < 2:
            self._leave_organizer()
        organizer = self.organizer and m.ws == self.cr_ws

        for w in arrange(ws, m, self.theme, organizer):
            self.raise_(w.w)
        if organizer:
            return

        for w in ws.floating[::-1]:
            self._move_to_monitor(w, m)
            self.raise_(w.w)
        if mon == self.cr_mon:
            for w in self.pad[::-1]:
                self._move_to_monitor(w, m)
                self.raise_(w.w)

        if ws.fs:
            for w in ws.windows():
                if w.fs:
                    self.raise_(w.w)
            # Something opened on top, e.g. a dialog
            for w in ws.floating + (self.pad if mon == self.cr_mon else []):
                if w.w is self.active and not w.fs:
                    self.raise_(w.w)

    def redraw_all(self) -> None:
        for i in range(len(self.monitors)):
            self.redraw(i)

    def _move_to_monitor(self, w: Window, to: Monitor) -> None:
        """
        Same place on another monitor
        """
        m = next((m for m in self.monitors if m.contains(w.wx, w.wy)), None)
        if m is not None and m is not to:
            w.wx = to.x + int((w.wx - m.x) / m.w * to.w)
            w.wy = to.y + int((w.wy - m.y) / m.h * to.h)

    def apply_focus(self) -> None:
        """
        FApplyBorders
        """
        self._apply_focus()
        self.urgent.discard(self.active)

    def _apply_focus(self) -> None:
        if self.cur.fs:
            if not self.is_managed_here(self.active):
                self.active = next((w.w for w in self.cur.windows() if w.fs), None)
            return
        self.active = self.focused_view()
        self._warp(self.find(self.active) if self.active is not None else None)

    def _refresh(self) -> None:
        self.redraw()
        self.apply_focus()

    """
    Monitors
    """
    def set_monitors(self, monitors: list[Monitor], primary: Optional[str] = None) -> None:
        """
        At startup and whenever outputs come, go, or change. Nobody loses a workspace, as far as possible
        """
        if len(monitors) == 0:
            return
        previous = {m.name: m for m in self.monitors}
        hot_plug = len(previous) > 0
        p = next((i for i, m in enumerate(monitors) if m.name == primary), 0)

        used = set()
        monitors[p].ws = self.cr_ws if hot_plug else p % MAX_WS
        used.add(monitors[p].ws)
        for i, m in enumerate(monitors):
            old = previous.get(m.name)
            if old is not None:
                m.fixed_hidden = old.fixed_hidden
                m.st, m.sb, m.sr, m.sl = old.st, old.sb, old.sr, old.sl
            if i == p:
                continue
            if old is not None and old.ws not in used:
                m.ws = old.ws
            else:
                m.ws = next((w for w in range(MAX_WS) if w not in used), i % MAX_WS)
            used.add(m.ws)

        same = hot_plug and [m.name for m in monitors] == [m.name for m in self.monitors]
        if same:
            # Merely a different size or position, everything stays where it is
            for m in monitors:
                m.ws = previous[m.name].ws

        if hot_plug:
            # Floating windows would get lost otherwise
            for w in [w for ws in self.ws for w in ws.floating] + [w for pad in self.pads.values() for w in pad]:
                old = next((m for m in self.monitors if m.contains(w.wx, w.wy)), None)
                ws_ = next((i for i, ws in enumerate(self.ws) if w in ws.floating), None)
                to = next((m for m in monitors if m.ws == ws_), None) or next((m for m in monitors if old is not None and m.name == old.name), monitors[p])
                if old is not None:
                    w.wx = to.x + int((w.wx - old.x) / old.w * to.w)
                    w.wy = to.y + int((w.wy - old.y) / old.h * to.h)

        self.monitors = monitors
        if not same:
            self.cr_mon = p
        self.cr_mon = min(self.cr_mon, len(monitors) - 1)
        self.cr_ws = self.mon.ws
        self._no_warp = True
        self.redraw_all()
        self.apply_focus()
        self._no_warp = False

    def change_monitor(self, mon: int) -> None:
        if self.organizer:
            self.toggle_organizer()
        self.active = None
        self.cr_mon = mon
        self.cr_ws = self.mon.ws
        self.focus_under_cursor()
        self._no_warp = True
        self.redraw()
        self.apply_focus()
        self._no_warp = False

    def focus_next_monitor(self) -> None:
        if self.organizer or len(self.monitors) < 2:
            return
        self.active = None
        self.cr_mon = (self.cr_mon + 1) % len(self.monitors)
        self.cr_ws = self.mon.ws
        self.backend.warp_cursor(self.mon.x + self.mon.w / 2, self.mon.y + self.mon.h / 2)
        ws = self.cur
        w = next((w for w in ([] if ws.floating_hidden else ws.floating) + ws.tiled if w.fc), None)
        if w is None and len(ws.tiled) > 0:
            w = ws.tiled[0]
            w.fc = True
        self.active = w.w if w is not None else None
        self._refresh()

    """
    Windows coming and going
    """
    def preview(self, ws_index: Optional[int] = None) -> Optional[Window]:
        """
        Where a new tiled window will be, for it to have the right size from the beginning
        """
        if len(self.monitors) == 0:
            return None
        i = self.cr_ws if ws_index is None else ws_index
        mon = self.monitor_showing(i)
        ws = Workspace(self.ws[i].layout, self.ws[i].mo)
        ws.tiled = [w.copy() for w in self.ws[i].tiled]
        ws.wall = self.ws[i].wall.copy(ws)
        new = Window(None)
        self._add_tiled(ws, new)
        arrange(ws, self.monitors[mon if mon is not None else self.cr_mon], self.theme)
        return new

    def map(self, view: Any, pid: Optional[int], floating: bool, fixed: bool, names: list[Optional[str]],
            size: tuple[int, int] = (0, 0), parent: Any = None) -> None:
        if len(self.monitors) == 0:
            self.monitors = [Monitor("none", 0, 0, 1280, 720)]
            self.monitors[0].ws = self.cr_ws
        if self.overview:
            self.toggle_workspace_overview()
        if self.organizer:
            self.toggle_organizer()

        if fixed:
            self.fixed += [(view, self.mon.name)]
            self.raise_(view)
            return

        floating = floating or self.conf.force_floating
        new = Window(view, pid, matches(self.conf.swallowing_windows, *names))
        if not floating and self._swallow(new):
            return

        if self.cur.fs and not floating:
            self.toggle_fullscreen()

        if floating:
            self._place_floating(new, size, parent)
            self.cur.floating_hidden = False
            self._add(self.cur.floating, new)
        else:
            self._add_tiled(self.cur, new)
        self.active = view
        self.raise_(view)
        self._refresh()

    def _place_floating(self, w: Window, size: tuple[int, int], parent: Any = None) -> None:
        m, bw = self.mon, self.theme.border_width
        w.ww, w.wh = size
        around: tuple[int, int, int, int] = (m.x, m.y, m.w, m.h)
        p = self.find(parent) if parent is not None else None
        if p is not None and p.w is parent and self.is_managed_here(parent) and not p.fs:
            around = (p.wx, p.wy, p.ww + 2 * bw, p.wh + 2 * bw)
        w.wx = around[0] + div(around[2] - w.ww, 2)
        w.wy = around[1] + div(around[3] - w.wh, 2)
        w.wx = max(m.x, min(w.wx, m.x + m.w - w.ww - 2 * bw))
        w.wy = max(m.y, min(w.wy, m.y + m.h - w.wh - 2 * bw))

    def _swallow(self, new: Window) -> bool:
        if not new.pid or new.can_sw:
            return False
        for mon, m in enumerate(self.monitors):
            for w in self.ws[m.ws].windows():
                if w.can_sw and w.sw is None and w.pid and self.backend.is_descendant(w.pid, new.pid):
                    had_focus = self.active is w.w
                    w.sw = w.w
                    w.w = new.w
                    if w.sw in self.stack:
                        self.stack[self.stack.index(w.sw)] = new.w
                    if had_focus or (mon == self.cr_mon and w.fc):
                        self.active = w.w
                    self.redraw(mon)
                    self.apply_focus()
                    return True
        return False

    def unmap(self, view: Any) -> None:
        self.urgent.discard(view)
        if view in self.stack:
            self.stack.remove(view)
        if any(v is view for v, _ in self.fixed):
            self.fixed = [(v, m) for v, m in self.fixed if v is not view]
            return
        if self.drag is not None and self.drag['window'].w is view:
            self.drag = None

        # The terminal of a window which has swallowed it
        for l in [ws.windows() for ws in self.ws] + list(self.pads.values()):
            for w in l:
                if w.sw is view:
                    w.sw = None
                    return

        w_ = self.find(view)
        if w_ is None:
            if self.active is view:
                self.active = None
            return
        if self.organizer:
            self.toggle_organizer()

        keep = self.active if self.active is not view else None
        if w_.sw is not None:
            w_.w, w_.sw = w_.sw, None
            if self.active is view:
                self.active = w_.w
            self.raise_(w_.w)
            ws_ = self.workspace_of(w_.w)
            mon = self.monitor_showing(ws_) if ws_ is not None else self.cr_mon
            if mon is not None:
                self.redraw(mon)
            self.apply_focus()
            return

        for key, pad in list(self.pads.items()):
            if w_ in pad:
                self._remove(pad, w_)
                if len(pad) == 0:
                    self._drop_pad(key)
                self.active = keep if self.is_managed_here(keep) else self.active if self.is_managed_here(self.active) else None
                self._refresh()
                return

        i = next(i for i, ws in enumerate(self.ws) if w_ in ws.windows())
        ws = self.ws[i]
        if ws.fs and w_.fs:
            ws.fs = False
        self._remove(ws.tiled if w_ in ws.tiled else ws.floating, w_)

        if keep is not None and any(w.w is keep for w in self.pad):
            self.active = keep
        else:
            self.active = next((w.w for w in self.cur.tiled + ([] if self.cur.floating_hidden else self.cur.floating) if w.fc), None)
            if self.active is None and len(self.cur.windows()) > 0 and not (len(self.cur.tiled) == 0 and self.cur.floating_hidden):
                first = self.cur.windows()[0]
                first.fc = True
                self.active = first.w
        mon = self.monitor_showing(i)
        if mon is not None:
            self.redraw(mon)
        self.apply_focus()

    def resized(self, view: Any, width: int, height: int) -> None:
        """
        A floating window has chosen another size by itself
        """
        w = self.find(view)
        if w is not None and not w.fs and not any(w in ws.tiled for ws in self.ws):
            w.ww, w.wh = width, height

    def activate(self, view: Any) -> None:
        """
        Somebody (a notification, a link, ..) wants this window to get attention
        """
        w = self.find(view)
        if w is None or view is self.active:
            return
        if not self.conf.jump_to_urgent:
            self.urgent.add(view)
            return
        self.show_window(view)

    def show_window(self, view: Any) -> None:
        w = self.find(view)
        if w is None:
            return
        if self.organizer:
            self.toggle_organizer()
        if self.overview:
            self.toggle_workspace_overview()
        key = next((k for k, pad in self.pads.items() if w in pad), None)
        if key is not None:
            if self.shown_pad != key:
                self.toggle_pad(key)
            self._reset_focus(self.pads[key])
        else:
            i = self.workspace_of(view)
            assert i is not None
            if i != self.cr_ws:
                mon = self.monitor_showing(i)
                if mon is not None:
                    self.change_monitor(mon)
                else:
                    self.show_workspace(i)
            if w in self.cur.floating:
                self.cur.floating_hidden = False
            self._reset_focus(self.cur.tiled)
            self._reset_focus(self.cur.floating)
            if self.cur.layout == SCROLLING and w in self.cur.tiled:
                self.cur.wall.focus(w)
        w.fc = True
        self.active = view
        self._refresh()

    """
    Workspaces
    """
    def show_workspace(self, ws: int) -> None:
        if self.overview:
            self.toggle_workspace_overview()
        if ws == self.cr_ws or self.organizer or not 0 <= ws < MAX_WS:
            return

        old = self.cr_ws
        other = self.monitor_showing(ws)
        if other is not None:
            # Two monitors changing places
            self.monitors[other].ws = old
            self.mon.ws = ws
            self.cr_ws = ws
            self.active = None
            self.redraw(other)
        else:
            self.cr_ws = ws
            self.mon.ws = ws
            self.active = None
            self.ws[old].wall.set_overview(False)
            self.backend.workspace_changed(self.mon, old, ws)

        cur = self.cur
        candidates = cur.tiled if len(cur.tiled) > 0 else cur.floating if not cur.floating_hidden and len(cur.floating) > 0 else self.pad
        w = next((w for w in candidates if w.fc), candidates[0] if len(candidates) > 0 else None)
        if w is not None:
            w.fc = True
            self.active = w.w
        self._refresh()

    def next_workspace(self, delta: int = 1) -> None:
        if self.overview:
            self.overview_selected = (self.overview_selected + delta) % MAX_WS
        elif not self.organizer:
            self.show_workspace((self.cr_ws + delta) % MAX_WS)

    def send_to_workspace(self, ws: int) -> None:
        if ws == self.cr_ws or self.organizer or self.overview or not 0 <= ws < MAX_WS:
            return
        w = self.focused_window()
        if w is None or w not in self.cur.windows():
            return
        target = self.ws[ws]
        if target.fs:
            target.fs = False
            for x in target.windows():
                x.fs = False

        if w.fs:
            w.fs = False
            self.cur.fs = False
        if w in self.cur.tiled:
            self._remove(self.cur.tiled, w)
            self._add_tiled(target, w)
        else:
            self._remove(self.cur.floating, w)
            self._add(target.floating, w)

        mon = self.monitor_showing(ws)
        if mon is not None:
            self.redraw(mon)
        self.active = None
        self._refresh()
        if self.conf.follow_windows:
            self.show_workspace(ws)

    def send_to_next_workspace(self, delta: int = 1) -> None:
        self.send_to_workspace((self.cr_ws + delta) % MAX_WS)

    """
    Tiled windows
    """
    def rotate_windows(self, mode: int) -> None:
        if self.on_wall():
            # The keys next to those for left and right: down and up, as in vim
            self._wall_focus(0, 1 if mode == UP else -1)
            return
        ws = self.cur
        l = ws.tiled
        if ws.fs or ws.layout == SCROLLING or len(l) < 2 or mode not in (UP, DOWN):
            return

        if self.organizer:
            i = next((i for i, w in enumerate(l) if w.fc), None)
            if i is None:
                return
            w = l.pop(i)
            l.insert((i - 1) % (len(l) + 1) if mode == UP else (i + 1) % (len(l) + 1), w)
            self.raise_(w.w) if mode == UP else self.lower(w.w)
            self._refresh()
            return

        i = next((i for i, w in enumerate(l) if w.fc), None)
        if mode == UP:
            l.append(l.pop(0))
        else:
            l.insert(0, l.pop())
        # The place keeps the focus, not the window
        self._keep_focused_place(l, i)
        self._refresh()

    def _keep_focused_place(self, l: list[Window], i: Optional[int]) -> None:
        if i is not None:
            self._reset_focus(l)
            l[i].fc = True
            self.active = l[i].w

    def rotate_stack(self, mode: int) -> None:
        if self.on_wall():
            self._wall_move(0, 1 if mode == UP else -1)
            return
        ws = self.cur
        l = ws.tiled
        if ws.fs or self.organizer or ws.layout == SCROLLING or len(l) < 3 or mode not in (UP, DOWN):
            return
        i = next((i for i, w in enumerate(l) if w.fc), None)
        if mode == UP:
            l.append(l.pop(1))
        else:
            l.insert(1, l.pop())
        self._keep_focused_place(l, i)
        self._refresh()

    def change_master_offset(self, mode: int) -> None:
        if mode == RESET:
            self.reset_master_offset()
            return
        if self.on_wall():
            self._wall_move(-1 if mode == UP else 1, 0)
            return
        ws = self.cur
        if ws.fs or len(ws.tiled) < 2 or self.organizer or ws.layout == SCROLLING:
            return
        ws.mo += 25 if mode == DOWN else -25
        # Nothing gets smaller than that
        m = self.mon
        limit = max(0, (m.w - m.sl - m.sr - 2 * self.theme.outer_gaps - self.theme.inner_gaps) // 2 - 100)
        ws.mo = max(-limit, min(limit, ws.mo))
        self._refresh()

    def reset_master_offset(self) -> None:
        if self.on_wall():
            w = self._wall_window()
            if w is not None:
                w.gw = w.gh = 1.
                self.cur.wall.zoom(2 - round(self.cur.wall.size))
                self.cur.wall.focus(w)
                self._refresh()
            return
        if not self.cur.fs and len(self.cur.tiled) >= 2 and not self.organizer:
            self.cur.mo = self.theme.default_master_offset
            self._refresh()

    def swap_with_master(self) -> None:
        if self.organizer or self.overview or self.on_wall():
            return
        w = self.focused_window()
        l = self.cur.tiled
        if w is None or w not in l or w is l[0]:
            return
        if self.cur.fs:
            self.toggle_fullscreen()
        self._remove(l, w)
        self._add_tiled(self.cur, w)
        self.active = w.w
        self.raise_(w.w)
        self._refresh()

    def focus_next(self) -> None:
        if self.on_wall():
            self._wall_focus(1, 0)
            return
        ws = self.cur
        if self.overview or ws.layout == SCROLLING or len(ws.tiled) < 2 or ws.fs or (ws.layout == STACKED and not self.organizer):
            return
        if ws.layout == CASCADE and not self.organizer:
            self.focus_prev()
            return
        self._focus_tiled(lambda i, n: (i + 1) % n)

    def focus_prev(self) -> None:
        if self.on_wall():
            self._wall_focus(-1, 0)
            return
        ws = self.cur
        if self.overview or ws.layout == SCROLLING or len(ws.tiled) < 2 or ws.fs or (ws.layout == STACKED and not self.organizer):
            return
        if ws.layout == CASCADE and not self.organizer:
            # From the master to the top of the stack
            self._focus_tiled(lambda i, n: i - 1 if i > 0 else 1)
        else:
            self._focus_tiled(lambda i, n: (i - 1) % n)

    def _focus_tiled(self, move: Callable[[int, int], int]) -> None:
        l = self.cur.tiled
        i = next((i for i, w in enumerate(l) if w.fc), None)
        if i is None:
            return
        self._reset_focus(l)
        w = l[move(i, len(l))]
        w.fc = True
        self.active = w.w
        self.apply_focus()

    def change_layout(self, layout: int) -> None:
        ws = self.cur
        if ws.fs or self.organizer or self.overview or not 0 <= layout < len(LAYOUTS):
            return
        if ws.layout == SCROLLING:
            ws.wall.set_overview(False)
            ws.wall.leave_fullscreen()
        ws.layout = self.conf.starting_layout if ws.layout == layout else layout
        focused = next((w for w in ws.tiled if w.fc), None)
        if ws.layout == SCROLLING and focused is not None:
            # Everything gets its place first
            self.redraw()
            ws.wall.focus(focused)
            self.active = focused.w
            self._refresh()
            return
        self._reset_focus(ws.tiled)
        self._reset_focus(ws.floating)
        if len(ws.tiled) > 0:
            ws.tiled[0].fc = True
            self.active = ws.tiled[0].w
        self._refresh()

    def cycle_layouts(self) -> None:
        if not self.organizer:
            layout = (self.cur.layout + 1) % len(LAYOUTS)
            self.change_layout(layout)

    def is_fullscreen(self, w: Window) -> bool:
        return w.fs or any(ws.layout == SCROLLING and w in ws.tiled and ws.wall.covers(w) for ws in self.ws)

    def toggle_fullscreen(self) -> None:
        if self.organizer or self.overview:
            return
        ws = self.cur
        if self.on_wall():
            ws.wall.set_overview(False)
            w = self._wall_window()
            if ws.wall.fullscreen is not None:
                ws.wall.leave_fullscreen()
            elif w is not None and self.active is w.w:
                ws.wall.enter_fullscreen(w)
            self._refresh()
            return
        if ws.fs:
            for w in ws.windows():
                if w.fs:
                    w.fs = False
                    self.active = w.w
            ws.fs = False
        else:
            w_ = self.focused_window()
            if w_ is None or w_ not in ws.windows():
                return
            w_.fs = ws.fs = True
            self.active = w_.w
        self._refresh()
        self._warp(self.find(self.active) if self.active is not None else None)

    """
    Floating windows
    """
    def toggle_window_floating(self) -> None:
        """
        On a wall it stays about where it is
        """
        w = self.focused_window()
        if w is None or self.organizer or self.overview or self.cur.fs or w not in self.cur.windows():
            return
        if w in self.cur.floating:
            self.tile_window()
            return
        box = w.box if w.box is not None else (float(w.wx), float(w.wy), 0., 0.)
        self._remove(self.cur.tiled, w)
        w.wx, w.wy = round(box[0]) + 40, round(box[1]) + 40
        self.cur.floating_hidden = False
        self._add(self.cur.floating, w)
        self.active = w.w
        self._refresh()

    def tile_window(self) -> None:
        if self.organizer or self.overview or self.cur.fs:
            return
        w = self.focused_window()
        if w is None or w not in self.cur.floating:
            return
        if self.on_wall() and w.fi is not None:
            wall, bw = self.cur.wall, 2 * self.theme.border_width
            wall.set_overview(False)
            place = (float(round(w.fi)), float(round(w.fj)), float(max(1, round((w.ww + bw) * wall.size / wall.width))),
                     float(max(1, round((w.wh + bw) * wall.size / wall.height))))
            self._remove(self.cur.floating, w)
            self._reset_focus(self.cur.tiled)
            self.cur.tiled.append(w)
            w.gi, w.gj, w.gw, w.gh = place
            w.fc = True
            wall.focus(w)
            wall.validate_stacks(w)
            self.active = w.w
            self._refresh()
            return
        self._remove(self.cur.floating, w)
        self._add_tiled(self.cur, w)
        self.active = w.w
        self._refresh()

    def tile_all(self) -> None:
        ws = self.cur
        if self.organizer or self.overview or ws.fs or len(ws.floating) == 0:
            return
        keep = self.active if self.is_managed_here(self.active) else None
        ws.tiled = ws.floating + ws.tiled
        ws.floating = []
        ws.floating_hidden = False
        self._reset_focus(ws.tiled)
        w = next((w for w in ws.tiled if w.w is keep), ws.tiled[0])
        w.fc = True
        self.active = w.w
        self._refresh()

    def toggle_floating(self) -> None:
        ws = self.cur
        if ws.fs or self.organizer or self.overview or len(ws.floating) == 0:
            return
        ws.floating_hidden = not ws.floating_hidden
        l = ws.tiled if ws.floating_hidden else ws.floating
        w = next((w for w in l if w.fc), l[0] if len(l) > 0 else None)
        if w is not None:
            w.fc = True
        self.active = w.w if w is not None else None
        self._refresh()

    """
    Scratchpads
    """
    def add_to_scratchpad(self) -> None:
        if not self.organizer and not self.overview:
            self.capture = self._add_to_pad

    def _add_to_pad(self, key: Any, name: str) -> None:
        w = self.focused_window()
        if w is None or w not in self.cur.windows():
            return
        self._remove(self.cur.tiled if w in self.cur.tiled else self.cur.floating, w)
        if w.fs or self.cur.fs:
            w.fs = self.cur.fs = False
            for x in self.cur.windows():
                x.fs = False

        m = self.mon
        w.ww, w.wh = m.w // 2, m.h // 2
        w.wx, w.wy = m.x + (m.w - w.ww) // 2, m.y + (m.h - w.wh) // 2

        self._add(self.pads.setdefault(key, []), w)
        self.pad_names[key] = name
        self.shown_pad = key
        self.active = w.w
        self._refresh()

    def _drop_pad(self, key: Any) -> None:
        del self.pads[key]
        if self.shown_pad == key:
            self.shown_pad = None

    def del_from_scratchpad(self) -> None:
        if self.shown_pad is None or self.organizer or self.overview:
            return
        w = self.focused_window()
        if w is None or w not in self.pad:
            return
        key = self.shown_pad
        self._remove(self.pad, w)
        if len(self.pads[key]) == 0:
            self._drop_pad(key)
        if self.cur.fs:
            self.toggle_fullscreen()
        self._add_tiled(self.cur, w)
        self.active = w.w
        self._refresh()

    def toggle_scratchpad(self) -> None:
        if not self.organizer and not self.overview:
            self.capture = lambda key, name: self.toggle_pad(key)

    def toggle_scratchpad_key(self, name: str) -> None:
        if not self.organizer and not self.overview and name:
            self.toggle_pad(keysym(name))

    def toggle_pad(self, key: Any) -> None:
        if len(self.pads.get(key, [])) == 0:
            return
        if self.shown_pad != key:
            self.shown_pad = key
            w = next((w for w in self.pad if w.fc), self.pad[0])
            w.fc = True
            self.active = w.w
        else:
            self.shown_pad = None
            self.active = next((w.w for w in ([] if self.cur.floating_hidden else self.cur.floating) + self.cur.tiled if w.fc), None)
        self._refresh()

    def center_scratchpad(self) -> None:
        if self.organizer:
            return
        w = next((w for w in self.pad if w.w is self.active), None)
        if w is not None:
            m = self.mon
            w.wx, w.wy = m.x + div(m.w - w.ww, 2), m.y + div(m.h - w.wh, 2)
            self._warp(w)

    """
    Bars, organizer, overview
    """
    def toggle_fixed_strut(self) -> None:
        if not self.organizer and not self.overview:
            # The backend computes the struts
            self.mon.fixed_hidden = not self.mon.fixed_hidden

    def set_struts(self, mon: int, top: int, bottom: int, right: int, left: int) -> bool:
        m = self.monitors[mon]
        if (m.st, m.sb, m.sr, m.sl) == (top, bottom, right, left):
            return False
        m.st, m.sb, m.sr, m.sl = top, bottom, right, left
        self.redraw(mon)
        return True

    def toggle_organizer(self) -> None:
        if self.organizer:
            self._leave_organizer()
        else:
            if self.cur.fs or len(self.cur.tiled) < 2 or self.overview:
                return
            self.organizer = True
            for w in self.cur.floating + self.pad:
                w.fc = False
        self._reset_focus(self.cur.tiled)
        if len(self.cur.tiled) > 0:
            self.cur.tiled[0].fc = True
            self.active = self.cur.tiled[0].w
        self._refresh()

    def _leave_organizer(self) -> None:
        self.organizer = False

    def toggle_overview(self) -> None:
        """
        With the scrolling layout that is the one of newm: Everything on the wall, on each monitor having one
        """
        if self.on_wall():
            walls = [self.ws[m.ws] for m in self.monitors if self.ws[m.ws].layout == SCROLLING and not self.ws[m.ws].fs]
            on = any(ws.wall.overview is None for ws in walls)
            for ws in walls:
                ws.wall.set_overview(on, next((w for w in ws.tiled if w.fc), None))
            self.redraw_all()
            self._no_warp = True
            self.apply_focus()
            self._no_warp = False
        else:
            self.toggle_workspace_overview()

    def toggle_workspace_overview(self) -> None:
        if self.organizer or len(self.monitors) == 0:
            return
        for ws in self.ws:
            ws.wall.set_overview(False)
        self.overview = not self.overview
        self.overview_selected = self.cr_ws
        if self.overview:
            # All of them as if they were shown here
            shown = self.mon.ws
            for i in range(MAX_WS):
                if self.monitor_showing(i) is None or i == shown:
                    self.mon.ws = i
                    ws = self.ws[i]
                    arrange(ws, self.mon, self.theme)
                    for w in ws.floating:
                        self._move_to_monitor(w, self.mon)
            self.mon.ws = shown
        else:
            self.redraw()

    def leave_overview(self, ws: Optional[int]) -> None:
        if self.overview:
            self.toggle_workspace_overview()
            if ws is not None:
                self.show_workspace(ws)

    """
    Scrolling layout, see wall.py. What fingers do is in gestures.py
    """
    def on_wall(self) -> bool:
        return len(self.monitors) > 0 and self.cur.layout == SCROLLING and not self.cur.fs and not self.organizer and not self.overview

    def _wall_window(self) -> Optional[Window]:
        return next((w for w in self.cur.tiled if w.fc and w.gi is not None), None) if self.on_wall() else None

    def _wall_focus(self, di: int, dj: int) -> None:
        w = self._wall_window()
        if w is None:
            return
        if self.active is not w.w and self.is_managed_here(self.active):
            # From a floating one back to the wall
            o: Optional[Window] = w
        else:
            o = self.cur.wall.next(w, di, dj)
        if o is not None:
            self._reset_focus(self.cur.tiled)
            o.fc = True
            self.active = o.w
            self.cur.wall.focus(o)
            self._refresh()

    def _wall_move(self, di: int, dj: int) -> None:
        w = self._wall_window()
        if w is not None:
            self.cur.wall.move(w, di, dj)
            self._refresh()

    def _wall_resize(self, dw: int, dh: int) -> None:
        w = self._wall_window()
        if w is not None:
            self.cur.wall.resize(w, dw, dh)
            self._refresh()

    def _wall_zoom(self, delta: int) -> None:
        if self.on_wall() and self.cur.wall.overview is None:
            self.cur.wall.zoom(delta)
            w = self._wall_window()
            if w is not None:
                self.cur.wall.focus(w)
            self._refresh()

    def cycle_stack(self) -> None:
        """
        The next one of those on top of each other
        """
        w = self._wall_window()
        if w is None:
            return
        n, at, length = w.stack
        o = next((o for o in self.cur.tiled if o.stack[:2] == (n, (at + 1) % length)), None)
        if o is not None and o is not w:
            self._reset_focus(self.cur.tiled)
            o.fc = True
            self.active = o.w
            self._refresh()

    """
    Pointer
    """
    def focus_under_cursor(self) -> None:
        self.enter(self.backend.view_at(*self.backend.get_cursor()))

    def enter(self, view: Any) -> None:
        """
        The pointer has moved onto a window
        """
        if view is None or view is self.active or self.drag is not None or not self.is_managed_here(view):
            return
        if self.cur.fs and not any(w.w is view and w.fs for w in self.cur.windows()) and not any(w.w is view for w in self.pad + self.cur.floating):
            return
        for l in (self.pad, self.cur.tiled, self.cur.floating):
            w = next((w for w in l if w.w is view), None)
            if w is not None:
                self._reset_focus(l)
                w.fc = True
                self.active = view
                break
        self._no_warp = True
        self.apply_focus()
        self._no_warp = False

    def motion(self, x: float, y: float) -> None:
        mon = self.monitor_at(x, y)
        if self.drag is not None:
            self._drag_motion(x, y, mon)
        elif mon is not None and mon != self.cr_mon and not self.overview:
            self.change_monitor(mon)

    def button_press(self, button: int, alt: bool, x: float, y: float) -> bool:
        """
        While meta is pressed. Returns True if there is something to be done
        """
        if self.organizer or self.overview or self.cur.fs or self.drag is not None or self.on_wall():
            return False
        view = self.backend.view_at(x, y)
        ws = self.cur
        w = self.find(view) if view is not None and self.is_managed_here(view) else None
        if w is None:
            return False

        if button == BUTTON_LEFT and alt:
            if w not in ws.tiled:
                return False
            self.drag = {'kind': 'swap', 'window': w, 'ws': self.cr_ws, 'x': x, 'y': y, 'dx': 0., 'dy': 0.}
            self.raise_(view)
            self._reset_focus(ws.tiled)
            w.fc = True
            self.active = view
            return True

        if button not in (BUTTON_LEFT, BUTTON_RIGHT):
            return False

        if w in ws.tiled:
            # Keeps its current place and size
            self._remove(ws.tiled, w)
            ws.floating_hidden = False
            self._add(ws.floating, w)
            self.redraw()
        elif w in ws.floating:
            ws.floating.remove(w)
            self._add(ws.floating, w)
        else:
            self.pad.remove(w)
            self._add(self.pad, w)
        self.active = w.w
        self.raise_(w.w)
        self.drag = {'kind': 'move' if button == BUTTON_LEFT else 'resize', 'window': w, 'ws': self.cr_ws, 'mon': self.cr_mon,
                     'x': x, 'y': y, 'wx': w.wx, 'wy': w.wy, 'ww': w.ww, 'wh': w.wh}
        return True

    def _drag_motion(self, x: float, y: float, mon: Optional[int]) -> None:
        d = self.drag
        assert d is not None
        w: Window = d['window']
        dx, dy = round(x - d['x']), round(y - d['y'])
        if d['kind'] == 'swap':
            d['dx'], d['dy'] = dx, dy
        elif d['kind'] == 'resize':
            w.ww, w.wh = max(50, d['ww'] + dx), max(50, d['wh'] + dy)
        else:
            w.wx, w.wy = d['wx'] + dx, d['wy'] + dy
            if mon is not None and mon != d['mon'] and w in self.ws[d['ws']].floating:
                to = self.monitors[mon].ws
                if not self.ws[to].fs:
                    self.ws[d['ws']].floating.remove(w)
                    self._add(self.ws[to].floating, w)
                    self.ws[to].floating_hidden = False
                    d['mon'], d['ws'] = mon, to

    def button_release(self, x: float, y: float) -> bool:
        d, self.drag = self.drag, None
        if d is None:
            return False
        w: Window = d['window']
        self._no_warp = True

        if d['kind'] == 'swap':
            target = next(((m.ws, o) for m in self.monitors for o in self.ws[m.ws].tiled if o is not w and
                           self._outer_contains(o, x, y)), None)
            if target is not None:
                a, b = self.ws[d['ws']].tiled, self.ws[target[0]].tiled
                i, j = a.index(w), b.index(target[1])
                # The other one might be on a wall
                o = target[1]
                w.gi, w.gj, w.gw, w.gh, o.gi, o.gj, o.gw, o.gh = o.gi, o.gj, o.gw, o.gh, w.gi, w.gj, w.gw, w.gh
                w.fs = target[1].fs = False
                a[i], b[j] = target[1], w
                self._reset_focus(a)
                self._reset_focus(b)
                target[1].fc = target[0] != d['ws']
                if target[0] != self.cr_ws:
                    self.cr_mon = self.monitor_showing(target[0]) or 0
                    self.cr_ws = target[0]
                w.fc = True
                self.active = w.w
            self.redraw_all()
        elif d['kind'] == 'move' and d['mon'] != self.cr_mon and w in self.ws[d['ws']].floating:
            self.cr_mon, self.cr_ws = d['mon'], d['ws']
            self.active = w.w
        self.apply_focus()
        self._no_warp = False
        return True

    def _outer_contains(self, w: Window, x: float, y: float) -> bool:
        bw = self.theme.border_width * 2
        return w.wx <= x <= w.wx + w.ww + bw and w.wy <= y <= w.wy + w.wh + bw

    """
    Actions
    """
    def close_window(self) -> None:
        view = self.focused_view()
        if view is not None and not self.organizer and not self.overview:
            self.backend.close(view)

    def key(self, mod: int, key: Any, name: str) -> bool:
        """
        Returns whether this one is not for the clients
        """
        if self.capture is not None:
            capture, self.capture = self.capture, None
            if key != keysym("Escape"):
                capture(key, name)
            return True

        found = False
        for b in self.conf.bindings:
            if b.key == key and b.mod == mod:
                found = True
                self.run(b.action, b.arg)
        return found

    def run(self, action: str, arg: Any = None) -> None:
        simple: dict[str, Callable[[], None]] = {
            'close_window': self.close_window,
            'swap_with_master': self.swap_with_master,
            'focus_next_window': self.focus_next,
            'focus_prev_window': self.focus_prev,
            'focus_next_workspace': self.next_workspace,
            'focus_prev_workspace': lambda: self.next_workspace(-1),
            'tile_window': self.tile_window,
            'tile_all': self.tile_all,
            'toggle_fullscreen': self.toggle_fullscreen,
            'hide_show_floating': self.toggle_floating,
            'hide_show_scratchpad': self.toggle_scratchpad,
            'send_window_next_workspace': self.send_to_next_workspace,
            'send_window_prev_workspace': lambda: self.send_to_next_workspace(-1),
            'focus_next_monitor': self.focus_next_monitor,
            'reset_master_offset': self.reset_master_offset,
            'add_window_scratchpad': self.add_to_scratchpad,
            'del_window_scratchpad': self.del_from_scratchpad,
            'center_scratchpad_window': self.center_scratchpad,
            'toggle_fixed_strut': self.toggle_fixed_strut,
            'cycle_layouts': self.cycle_layouts,
            'close_fluorite': self.backend.terminate,
            'toggle_organizer': self.toggle_organizer,
            'scrolling_focus_left': lambda: self._wall_focus(-1, 0),
            'scrolling_focus_right': lambda: self._wall_focus(1, 0),
            'scrolling_focus_up': lambda: self._wall_focus(0, -1),
            'scrolling_focus_down': lambda: self._wall_focus(0, 1),
            'scrolling_move_left': lambda: self._wall_move(-1, 0),
            'scrolling_move_right': lambda: self._wall_move(1, 0),
            'scrolling_move_up': lambda: self._wall_move(0, -1),
            'scrolling_move_down': lambda: self._wall_move(0, 1),
            'scrolling_move_window_to_column_left': lambda: self._wall_move(-1, 0),
            'scrolling_move_window_to_column_right': lambda: self._wall_move(1, 0),
            'scrolling_resize_inc': lambda: self._wall_resize(1, 0),
            'scrolling_resize_dec': lambda: self._wall_resize(-1, 0),
            'scrolling_resize_taller': lambda: self._wall_resize(0, 1),
            'scrolling_resize_shorter': lambda: self._wall_resize(0, -1),
            'scrolling_zoom_in': lambda: self._wall_zoom(-1),
            'scrolling_zoom_out': lambda: self._wall_zoom(1),
            'scrolling_cycle_stack': self.cycle_stack,
            'toggle_workspace_overview': self.toggle_workspace_overview,
            'toggle_window_floating': self.toggle_window_floating,
            'toggle_overview': self.toggle_overview,
            'lock': self.backend.lock,
            'reload': self.backend.reload,
        }
        with_arg: dict[str, Callable[[Any], None]] = {
            'window_rotate': self.rotate_windows,
            'stack_rotate': self.rotate_stack,
            'change_master_offset': self.change_master_offset,
            'show_workspace': self.show_workspace,
            'send_window_to_workspace': self.send_to_workspace,
            'change_layout': self.change_layout,
            'toggle_scratchpad_key': self.toggle_scratchpad_key,
            'exec': lambda command: None if self.organizer else self.backend.execute(command),
        }
        if action in simple:
            simple[action]()
        elif action in with_arg:
            with_arg[action](arg)

    def command(self, action: str, arg: str) -> bool:
        """
        From fluoritectl. In contrast to the configuration workspaces are counted from 0, as they have always been there
        """
        kind = ACTIONS.get(action.lower())
        if kind is None:
            return False
        parsed: Any = arg
        if kind == MODE:
            parsed = parse_mode(arg)
        elif kind in (WORKSPACE, LAYOUT):
            if kind == LAYOUT and arg.lower() in (*LAYOUTS, 'newm', 'grid'):
                parsed = parse_layout(arg)
            else:
                try:
                    parsed = int(arg)
                except ValueError:
                    return False
        self.run(action.lower(), parsed)
        return True

    def reconfigure(self, config: Config, theme: Theme, names: Callable[[Any], list[Optional[str]]]) -> None:
        self.conf = config
        self.theme = theme
        for ws in self.ws:
            if len(ws.windows()) == 0:
                ws.layout = config.starting_layout
            for w in ws.windows():
                w.can_sw = matches(config.swallowing_windows, *names(w.sw if w.sw is not None else w.w))
        self._no_warp = True
        self.redraw_all()
        self.apply_focus()
        self._no_warp = False

    def get_state(self) -> dict[str, Any]:
        """
        For bars
        """
        return {
            'layout': LAYOUTS[self.cur.layout],
            'workspace': self.cr_ws,
            'monitor': self.mon.name if len(self.monitors) > 0 else None,
            'workspaces': [{
                'name': self.conf.workspaces_names[i],
                'focused': i == self.cr_ws,
                'monitor': self.monitors[mon].name if (mon := self.monitor_showing(i)) is not None else None,
                'windows': len(ws.windows()),
                'urgent': any(w.w in self.urgent for w in ws.windows()),
                'layout': LAYOUTS[ws.layout],
            } for i, ws in enumerate(self.ws)],
            'scratchpads': [{'key': self.pad_names[k], 'shown': k == self.shown_pad, 'windows': len(pad)} for k, pad in self.pads.items()],
            'fullscreen': self.cur.fs or (self.cur.layout == SCROLLING and self.cur.wall.fullscreen is not None),
            'wall': {'i': self.cur.wall.i, 'j': self.cur.wall.j, 'size': self.cur.wall.size, 'overview': self.cur.wall.overview is not None} if self.cur.layout == SCROLLING else None,
            'organizer': self.organizer,
            'overview': self.overview,
            'floating_hidden': self.cur.floating_hidden,
        }
