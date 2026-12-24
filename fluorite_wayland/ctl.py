"""
fluorite-msg: What fluoritectl does on X11, and a few more commands to get to know something

  fluorite-msg show_workspace 2      any action
  fluorite-msg state|windows         as JSON
  fluorite-msg subscribe             the state as JSON, one line with every change
  fluorite-msg waybar WHAT [OUTPUT]  for custom modules of waybar: layout, scratchpads, workspace, title
"""
from __future__ import annotations
from typing import Any, Iterator

import json
import os
import signal
import socket
import sys


def _connect() -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(os.environ.get("FLUORITE_SOCKET", "/tmp/fluorite.sock"))
    return s


def _lines(command: str) -> Iterator[str]:
    with _connect() as s:
        s.sendall((command + "\n").encode())
        with s.makefile(encoding='utf-8') as f:
            for line in f:
                yield line.rstrip("\n")


def _waybar(state: dict[str, Any], what: str, output: str) -> dict[str, Any]:
    if what == "layout":
        return {'text': state['layout'], 'class': state['layout']}
    if what == "scratchpads":
        pads = state['scratchpads']
        return {'text': " ".join(("[%s]" if p['shown'] else "%s") % p['key'] for p in pads), 'class': "some" if pads else "none"}
    if what == "title":
        return {'text': state['title'] or "", 'class': state['app_id'] or ""}
    if what == "workspace":
        ws = [w for w in state['workspaces'] if (w['windows'] > 0 or w['monitor'] is not None) and (not output or w['monitor'] in (None, output))]
        text = " ".join(("[%s]" if w['focused'] else "(%s)" if w['monitor'] is not None else "!%s" if w['urgent'] else "%s") % w['name'] for w in ws)
        return {'text': text, 'class': "workspaces"}
    raise ValueError("Unknown module %s" % what)


def main() -> int:
    args = sys.argv[1:]
    if len(args) == 0 or args[0] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return 0 if args else 1
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        if args[0] == "waybar":
            if len(args) < 2:
                raise ValueError("Which module?")
            for line in _lines("subscribe"):
                print(json.dumps(_waybar(json.loads(line), args[1], args[2] if len(args) > 2 else "")), flush=True)
            return 0
        res = 1
        for line in _lines(" ".join(args)):
            res = 0
            if line == "OK":
                continue
            if line == "Unknown command":
                print("Unknown command: %s" % " ".join(args), file=sys.stderr)
                return 1
            print(line, flush=True)
        return res
    except (OSError, ValueError) as e:
        print("fluorite-msg: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
