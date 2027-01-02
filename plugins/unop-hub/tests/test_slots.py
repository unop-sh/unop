"""Many clients at the same time: each one gets an answer, and the results of an outbound node always have a place."""

import contextlib
import http.client
import socket
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from unop_hub import server
from unop_hub.slots import Slots

sys.path.insert(0, str(Path(__file__).parent))
from test_outbound import HUB_TOKEN, fleet, wait  # noqa: E402, F401


def test_100_clients_lose_no_answer_of_an_outbound_node(fleet: Any) -> None:  # noqa: F811
    hub = fleet("one")
    hub.start("one")

    def ask(number: int) -> Any:
        try:
            return hub.send("GET", "/api/nodes/one/workflows" if number % 2 else "/api/nodes/one/status")[0]
        except (OSError, http.client.HTTPException) as error:
            return type(error).__name__

    with ThreadPoolExecutor(100) as pool:
        found = Counter(pool.map(ask, range(400)))
    assert found == {200: 400}
    assert hub.server.clients.refused == 0
    wait(lambda: hub.server.clients.used == 0)


def test_clients_cannot_take_the_places_of_a_node(fleet: Any) -> None:  # noqa: F811
    hub = fleet("one")
    hub.start("one")
    clients = hub.server.clients
    while clients.used < clients.limit - 1:
        clients.take()
    assert hub.send("GET", "/api/nodes/one/status") == (200, {"halted": False})  # the last place. The answer of the node needs none
    wait(lambda: clients.used == clients.limit - 1)
    clients.take()
    connection = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=10)
    for method, body in (("GET", None), ("POST", b'{"path": "echo/workflow.py"}')):
        connection.request(method, "/api/runs", body, {"Authorization": f"Bearer {HUB_TOKEN}"})
        reply = connection.getresponse()
        assert (reply.status, reply.headers["Retry-After"]) == (503, "1") and b"too many requests" in reply.read()
    status, run = hub.nodes["one"].call("POST", "/api/runs", {"path": "echo/workflow.py"}, seconds=30)
    assert status == 202 and run["run_id"]  # the action and its result went through, and no client had a place
    assert clients.refused == 2


def test_slow_clients_cannot_keep_a_node_out(fleet: Any, monkeypatch: Any) -> None:  # noqa: F811
    monkeypatch.setattr(server, "MAX_NEW", 20)
    hub = fleet("one")
    slow = [socket.create_connection(("127.0.0.1", hub.port)) for _ in range(60)]
    try:
        for item in slow:
            with contextlib.suppress(OSError):
                item.sendall(b"GET / HT")
        hub.start("one")
        assert hub.send("GET", "/api/nodes/one/status")[0] == 200
        slow[0].settimeout(5)
        with contextlib.suppress(ConnectionResetError):
            assert slow[0].recv(1) == b""  # the oldest one ended
    finally:
        for item in slow:
            item.close()


def test_slots_count_correctly_with_threads() -> None:
    slots, most = Slots(5), []

    def work(_: int) -> bool:
        if not slots.take():
            return False
        most.append(slots.used)
        time.sleep(0.001)
        slots.give()
        return True

    with ThreadPoolExecutor(30) as pool:
        done = list(pool.map(work, range(300)))
    assert slots.used == 0 and max(most) <= 5 and slots.refused == done.count(False)
    assert threading.active_count() < 200
