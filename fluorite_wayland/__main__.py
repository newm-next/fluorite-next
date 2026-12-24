from __future__ import annotations

import argparse
import logging
import os
import sys

from . import VERSION


def main() -> int:
    parser = argparse.ArgumentParser(prog="fluorite-wayland", description=VERSION)
    parser.add_argument("-c", "--config", metavar="DIR", help="directory of fluorite.conf and wayland.conf (~/.config/fluorite)")
    parser.add_argument("--import-xresources", metavar="FILE", nargs="?", const="~/.Xresources", help="take colors, borders and gaps over into wayland.conf")
    parser.add_argument("-d", "--debug", action="store_true", help="more logs")
    parser.add_argument("--check", action="store_true", help="just check the configuration")
    parser.add_argument("-v", "--version", action="version", version=VERSION)
    args = parser.parse_args()

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('[%(levelname)s] %(asctime)s: %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    for name in ("fluorite_wayland", "pywm"):
        log = logging.getLogger(name)
        log.setLevel(logging.DEBUG if args.debug else logging.INFO)
        log.addHandler(handler)

    if args.import_xresources is not None:
        from .compositor import config_dir
        from .xresources import main as import_xresources
        path = os.path.join(args.config or config_dir(), "wayland.conf")
        print("Added to %s" % path if import_xresources(path, os.path.expanduser(args.import_xresources)) else "Nothing to take over")
        return 0

    from .compositor import Compositor
    wm = Compositor(args.config, args.debug)
    if args.check:
        print("%d shortcuts, starting with the %s layout" % (len(wm.conf.bindings), ["cascade", "dwm", "centered", "stacked", "scrolling"][wm.conf.starting_layout]))
        for e in wm._errors:
            print("Error:", e)
        return 1 if len(wm._errors) > 0 else 0

    try:
        wm.run()
    finally:
        wm.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
