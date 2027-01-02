"""The MCP server program that the harness starts. It copies bytes between its stdio and the socket of the runner."""

import contextlib
import os
import socket
import sys
import threading


def _send(link: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := os.read(0, 65536):
            link.sendall(data)
        link.shutdown(socket.SHUT_WR)


def main() -> None:
    link = socket.socket(socket.AF_UNIX)
    link.connect(sys.argv[1])
    link.sendall(os.environ["UNOP_ACP_SECRET"].encode() + b"\n")
    threading.Thread(target=_send, args=(link,), daemon=True).start()
    with contextlib.suppress(OSError):
        while data := link.recv(65536):
            while data:
                data = data[os.write(1, data):]
    os._exit(0)  # the other thread can still wait for stdin


if __name__ == "__main__":
    main()
