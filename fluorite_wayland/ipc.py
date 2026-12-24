"""
/tmp/fluorite.sock, as on X11: One line with an action and maybe an argument, answered by OK. And some more to find out about the state,
what has been done by EWMH and polybar-msg there:

  state               everything as JSON
  windows             all windows as JSON
  subscribe           the state, and again with every change
  focus <id>          go to a window, wherever it is
  close <id>
"""
from __future__ import annotations
from typing import Any, TYPE_CHECKING

import json
import logging
import os
import socket
from threading import Thread, Lock

if TYPE_CHECKING:
    from .compositor import Compositor

logger = logging.getLogger(__name__)

SOCKET_PATH = "/tmp/fluorite.sock"


def _in_use(path: str) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


class Ipc:
    def __init__(self, wm: Compositor) -> None:
        self.wm = wm
        self.path = os.environ.get("FLUORITE_SOCKET", SOCKET_PATH)
        self._server: Any = None
        self._subscribers: list[socket.socket] = []
        self._lock = Lock()
        self._last = ""

    def start(self) -> None:
        try:
            if _in_use(self.path):
                # Fluorite on X11, or another one
                self.path = "/tmp/fluorite-%d.sock" % os.getpid()
            if os.path.lexists(self.path):
                os.unlink(self.path)
            os.environ["FLUORITE_SOCKET"] = self.path
            self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            umask = os.umask(0o177)
            try:
                self._server.bind(self.path)
            finally:
                os.umask(umask)
            self._server.listen(8)
            Thread(target=self._run, daemon=True).start()
        except OSError:
            logger.exception("No socket, fluoritectl will not work")
            self._server = None

    def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def _run(self) -> None:
        while (server := self._server) is not None:
            try:
                client, _ = server.accept()
            except OSError:
                return
            Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        keep = False
        try:
            client.settimeout(5)
            data = b""
            while b"\n" not in data and len(data) < 4096:
                received = client.recv(4096)
                if not received:
                    break
                data += received
            action, _, arg = data.split(b"\n")[0].decode('utf-8', 'replace').strip().partition(" ")
            arg = arg.strip()
            if action == "subscribe":
                client.sendall((self._get_state() + "\n").encode())
                with self._lock:
                    self._subscribers += [client]
                keep = True
            elif action == "state":
                client.sendall((self._get_state() + "\n").encode())
            elif action == "windows":
                with self.wm.mutex:
                    res = json.dumps(self.wm.describe_windows())
                client.sendall((res + "\n").encode())
            else:
                client.sendall(b"OK\n" if self.wm.command(action, arg) else b"Unknown command\n")
        except Exception:
            logger.debug("IPC client", exc_info=True)
        finally:
            if not keep:
                client.close()

    def _get_state(self) -> str:
        with self.wm.mutex:
            return json.dumps(self.wm.describe())

    def publish(self) -> None:
        """
        Called with the mutex being held
        """
        with self._lock:
            if len(self._subscribers) == 0:
                return
            state = json.dumps(self.wm.describe())
            if state == self._last:
                return
            self._last = state
            for s in list(self._subscribers):
                try:
                    s.setblocking(False)
                    s.sendall((state + "\n").encode())
                except OSError:
                    # Gone, or not interested enough to read it
                    self._subscribers.remove(s)
                    s.close()
