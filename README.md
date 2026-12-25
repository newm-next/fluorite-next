# fluorite-next

[Fluorite](https://github.com/L0Wigh/Fluorite) EVO 3 as a Wayland compositor, on top of [pywm](https://github.com/newm-next/pywm-next), with the eye candy of [newm](https://github.com/newm-next/newm-next).

![Cascade](./screenshots/cascade.png)
![Changing workspaces](./screenshots/camera.png)
![Overview](./screenshots/overview.png)

It reads the same `~/.config/fluorite/fluorite.conf` as the X11 version, so layouts, shortcuts and rules are the ones you already have. Colors, borders and gaps are in `~/.config/fluorite/wayland.conf`: the installer takes them over from `~/.Xresources`, which is not used otherwise (`fluorite-wayland --import-xresources` does it by hand). The X11 version has [its own repository](https://github.com/L0Wigh/Fluorite), both can be installed.

## Install

```sh
git clone https://github.com/newm-next/fluorite-next
cd fluorite-next
./install.sh             # again to update, "./install.sh uninstall" to remove it
```

Then choose *Fluorite (Wayland)* on the login screen, or run `fluorite-wayland` from a tty. Run within another session it opens in a window, which is good enough to have a look. pywm is taken from `../pywm-next` if it is there, from GitHub otherwise (`--pywm` for any other place).

`fluorite-wayland --check` tells what is wrong with the configuration. The output of a session started by the login screen is in `~/.local/share/fluorite-wayland/session.log`.

## What is there

Everything of the X11 version: the five layouts (cascade, dwm, centered, stacked, scrolling), workspaces swapped between monitors, hot-plug, floating, fullscreen, swallowing, scratchpads on any key, organizer, moving / resizing / swapping with the mouse, urgent windows, bars reserving space, reload when saving, and `/tmp/fluorite.sock`.

New ones:

| | |
|---|---|
| Animations | with a curve (`snappy`, `jelly`, ..), can be interrupted at any time, moving windows are slightly squashed |
| Windows | gradient borders which turn, or [light up next to the cursor](#borders), rounded corners, shadows, opacity, blur, blending while resizing |
| Workspaces | the camera pulls back while changing them, the wallpaper moves along a bit less |
| `toggle_overview` | all ten workspaces at once. Arrows and Return, or the mouse |
| `lock` | built-in lock screen (PAM), optionally after some time without input |
| `reload` | read the configuration again |
| Scrolling layout | newm, see below |
| Touchpad | three fingers to the side: next workspace. Up: overview. The scrolling layout has its own gestures |

These are set in `~/.config/fluorite/wayland.conf`, see [wayland.conf](./wayland.conf) for all options. New actions only exist here: the X11 version ignores or rejects a `fluorite.conf` using them.

## Borders

The gradient of the focused window turns by half when it gets the focus. Two more effects are off by default, and work on their own or together:

| `loop` | `reactive` |
|---|---|
| ![The gradient turns around the window](./screenshots/border-loop.gif) | ![The border lights up next to the cursor](./screenshots/border-reactive.gif) |
| It turns all the time | The border lights up where the cursor gets close to it |

In `~/.config/fluorite/wayland.conf`, applied as soon as it is saved:

```
border {
	gradient	= { "accent", "color5" }
	loop		= true
	loop_time	= 6					# seconds for a whole turn, below 0 the other way round
	reactive	= true
	reactive_distance	= 200		# pixels from which on it lights up
	reactive_strength	= 1			# 0.5 is subtle, 2 a lot
}
```

`loop` needs a `gradient`, `reactive` works with a plain color (`focused`) as well. `turn = 0` keeps the gradient still when the focus changes.

Only the border is drawn again: about 30 times per second for `loop`, which pauses after two minutes without any input and while the screen is locked, and only while the cursor moves close to it for `reactive`. An existing `wayland.conf` does not have these lines yet, just add them to its `border`.

## Scrolling layout: newm in a workspace

This is [newm](https://github.com/newm-next/newm-next), with one wall per workspace. Windows are on tiles of a wall which goes on in all directions, the screen shows 2 x 2 of them at first. Windows keep `inner_gaps` between them and `outer_gaps` to the edge of the screen, as with the other layouts. A single window is in the center. New ones go right of the others, then below, then onto a free tile, then next to the focused window. Placement, focus, zoom, overview and fullscreen follow its code, and so do the gestures with their inertia, snapping and throwing.

| Touchpad | |
|---|---|
| Three fingers | scroll |
| Four, up / down | zoom out / in |
| Four, to the side | another workspace |
| Five | `launcher` of `wayland.conf` |
| Super and one, or a mouse | move the window |
| Super and two, a wheel (with Shift: the width), or the right button | resize it |
| Super on its own | overview, and back to the window below the pointer |

| Action | |
|---|---|
| `focus_prev_window`, `focus_next_window`, `window_rotate` up / down | focus left, right, **down, up**: with the usual keys this is h l j k of vim |
| `change_master_offset` up / down, `stack_rotate` up / down | move the window left, right, down, up |
| `scrolling_resize_dec`, `_inc`, `_shorter`, `_taller` | resize it by a tile |
| `scrolling_zoom_in`, `scrolling_zoom_out` | fewer or more tiles |
| `reset_master_offset` | a single tile again, 2 x 2 on the screen |
| `toggle_fullscreen` | zooms onto the window. Moving on to another one stays in fullscreen |
| `toggle_overview` | same as Super on its own |
| `toggle_workspace_overview` | all ten workspaces, with any layout |
| `toggle_window_floating` | floating windows are on the wall as well, and move along |
| `scrolling_cycle_stack` | windows can be put on top of each other: the next one of them |

`scrolling_focus_` and `scrolling_move_` left, right, up and down do what they say. `change_layout` knows it as `scrolling` or `newm`, `scrolling { }` in `wayland.conf` has its settings. There are no blocks.

## What replaces what

| X11 | Wayland |
|---|---|
| `setxkbmap`, `xrandr`, `feh`, `.xinitrc` | `keyboard`, `output`, `wallpaper`, `autostart` in `wayland.conf` |
| `xrdb` | `colors`, `layout` and `border` in `wayland.conf` |
| picom | built in |
| xsecurelock | action `lock` |
| dmenu | fuzzel, or dmenu itself by means of XWayland |
| polybar | waybar, quickshell or any other bar with layer-shell |
| `fluoritectl` | still works, `fluorite-msg` can do some more |

Screens are configured in `wayland.conf` and changed as soon as it is saved: `output "HDMI-A-1" { rotate = 90 }` turns one clockwise, `{ enabled = false }` turns it off as if it was unplugged, unless there is no other one.

Programs which only know X11 run with XWayland. Screenshots: `grim`, clipboard: `wl-copy`.

## fluorite-msg and bars

```sh
fluorite-msg show_workspace 2       # any action, workspaces start at 0 as with fluoritectl
fluorite-msg state                  # JSON: workspaces, layout, scratchpads, title, ..
fluorite-msg subscribe              # the same, one line with every change
fluorite-msg windows                # all windows, use their id with "focus" and "close"
```

Modules for waybar (`layout`, `scratchpads`, `workspace`, `title`):

```json
"custom/layout": { "exec": "fluorite-msg waybar layout", "return-type": "json" },
"custom/scratchpads": { "exec": "fluorite-msg waybar scratchpads", "return-type": "json" }
```

## Differences

- `tile_window` and `toggle_fullscreen` act on the window which has the keyboard, also if it is a floating one.
- A floating window gets focused when it is the only one on a workspace.
- Shortcuts with Meta and the wheel do not make a tiled window float.
- If a swallowed terminal dies, the window it has opened stays.
- Conky and other `fixed_windows` cannot choose their place on Wayland, they are in the upper right corner, below all windows.

## Code

| | |
|---|---|
| `core.py`, `model.py` | Fluorite itself, no Wayland in there. Compared with the X11 version by running random actions on both |
| `compositor.py` | connects it to pywm |
| `effects.py` | animations, borders, shadows, wallpaper, overview |
| `conf.py`, `keymap.py` | configuration files, what is on which key |
| `lock.py`, `ipc.py`, `ctl.py` | lock screen, socket, `fluorite-msg` |
