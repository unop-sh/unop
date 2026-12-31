"""Limits for the connections of the hub. Each group has its own, thus one group cannot take the places of a different one."""

import contextlib
import socket
import threading


class Slots:
    def __init__(self, limit: int) -> None:
        self.limit, self.used, self.refused = limit, 0, 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.used >= self.limit:
                self.refused += 1
                return False
            self.used += 1
            return True

    def give(self) -> None:
        with self._lock:
            self.used -= 1


class Waiting:
    """Connections without a complete request. Nobody knows yet whose they are, thus the oldest one ends when a new one has no place.

    A client that sends slowly then cannot keep a node out.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._found: dict[int, socket.socket] = {}  # by the ID of the first socket, oldest first
        self._lock = threading.Lock()

    def add(self, key: int, connection: socket.socket) -> None:
        with self._lock:
            if key not in self._found and len(self._found) >= self._limit:
                oldest = self._found.pop(next(iter(self._found)))
                with contextlib.suppress(OSError):
                    socket.socket.shutdown(oldest, socket.SHUT_RDWR)  # also for TLS: without a last message
            self._found[key] = connection

    def remove(self, key: int) -> None:
        with self._lock:
            self._found.pop(key, None)
