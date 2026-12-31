"""The codec with the examples of the RFCs, and a small agent on a real UDP socket. test_live.py has the same with net-snmp."""

import asyncio
import contextlib
import json
import re
import socket
from collections.abc import Mapping
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop.policy import accepted_layer, plugin_table
from unop_snmp import Snmp, SnmpError, TrapTrigger, wire
from unop_snmp.wire import Engine, User

NAME, STATUS = "1.3.6.1.2.1.1.5.0", "1.3.6.1.2.1.2.2.1.7"
LOGIN = "ops:auth-secret-1:aes:secret-2"
USER = User("ops", "sha256", "auth-secret-1", "aes:secret-2")


class Agent(asyncio.DatagramProtocol):
    """A device with version 2c and 3. script: what it does with the next packets."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {NAME: wire.encode("string", "switch-1"), **{f"{STATUS}.{n}": wire.integer(1) for n in range(1, 61)}, "1.3.6.1.2.1.2.2.1.8.1": wire.integer(9)}
        self.engine = Engine(b"\x80\x00\x1f\x88\x04test", 3, 5000)
        self.user = USER
        self.script: list[str] = []
        self.seen: list[int] = []
        self.packets: list[bytes] = []

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.packets.append(data)
        if wire.version(data) == 1:
            community, request = wire.unpack2(data)
            if community == b"c0mmunity" and (body := self.answer(request)):
                self.transport.sendto(wire.pack2("c0mmunity", body), addr)
            return
        number = wire.Cursor(data).inside()
        number.number()
        head = number.inside()
        message_id = head.number()
        head.number()
        if not head.take(wire.OCTETS)[0] & 1:
            return self.report(message_id, wire.UNKNOWN_ENGINE, addr)
        security = number.inside(wire.OCTETS).inside()
        security.take(wire.OCTETS)
        if security.number() != self.engine.boots or abs(security.number() - self.engine.time) > 150:
            return self.report(message_id, wire.OUTSIDE_WINDOW, addr)
        try:
            request = wire.unpack3(data, self.user).pdu
        except SnmpError:
            return self.report(message_id, "1.3.6.1.6.3.15.1.1.5.0", addr)
        if body := self.answer(request):
            self.transport.sendto(wire.pack3(message_id, body, self.engine, self.user), addr)

    def report(self, number: int, oid: str, addr: Any) -> None:
        self.transport.sendto(wire.pack3(number, wire.pdu(wire.REPORT, 0, [oid], values=[wire.integer(1, 0x41)]), self.engine, None), addr)

    def answer(self, request: wire.Pdu) -> bytes | None:
        self.seen.append(request.kind)
        action = self.script.pop(0) if self.script else "ok"
        if action == "drop":
            return None
        if action.isdigit():
            return wire.pdu(wire.RESPONSE, request.id, [request.values[0].oid], status=int(action), index=1)
        [row] = request.values
        if request.kind == wire.BULK:
            order = sorted(self.values, key=lambda oid: [int(part) for part in oid.split(".")])
            names = [oid for oid in order if [int(p) for p in oid.split(".")] > [int(p) for p in row.oid.split(".")]][:request.more]
            if action == "repeat":
                names = [f"{STATUS}.1", f"{STATUS}.1"]
            return wire.pdu(wire.RESPONSE, request.id, names or [row.oid], values=[self.values[name] for name in names] or [wire.tlv(0x82)])
        if request.kind == wire.SET:
            self.values[row.oid] = wire.encode(row.type, row.value)
            if action == "lost":
                return None
        return wire.pdu(wire.RESPONSE, request.id, [row.oid], values=[self.values.get(row.oid, wire.tlv(0x81))])


def ask(agent: Agent, *requests: tuple[Any, ...], driver: Snmp | None = None, secret: str | None = LOGIN, timeout: float = 4) -> list[Response]:
    async def go() -> list[Response]:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: agent, local_addr=("127.0.0.1", 0))
        port, chosen = transport.get_extra_info("sockname")[1], driver or Snmp()
        replies = []
        for op, oid, *args in requests:
            request = chosen.canonicalize(Request("s", op, f"snmp://127.0.0.1:{port}/{oid}", args[0] if args else {}))
            replies.append(await chosen.send(request, secret, "k", timeout))
        transport.close()
        return replies

    return asyncio.run(go())


# The codec

def test_the_keys_of_the_rfc() -> None:
    engine = bytes.fromhex("000000000000000000000002")
    assert wire.local_key("maplesyrup", "md5", engine).hex() == "526f5eed9fcce26f8964c2930787d82b"
    assert wire.local_key("maplesyrup", "sha", engine).hex() == "6695febc9288e36282235fc7151f128497b38f3f"


@pytest.mark.parametrize("kind, value", [("int", -2**31), ("int", -129), ("int", -128), ("int", 127), ("int", 128), ("counter", 2**32 - 1), ("gauge", 0), ("counter64", 2**64 - 1), ("ticks", 5),
                                         ("string", "ä b"), ("string", ""), ("hex", "00ff"), ("ip", "10.0.0.1"), ("oid", "1.3.6.1.4.1.4294967295.0"), ("oid", "2.999.1"), ("opaque", "9f")])
def test_each_type_comes_back(kind: str, value: Any) -> None:
    tag, start, end = wire.Cursor(raw := wire.encode(kind, value)).next()
    assert wire.decode("1.3", tag, raw[start:end])[1:] == (kind, value) and end == len(raw)


def test_a_wrong_packet_gives_only_one_kind_of_error() -> None:
    good = [wire.pack2("c", wire.pdu(wire.GET, 1, [NAME])), wire.pack3(1, wire.pdu(wire.TRAP2, 1, [NAME]), Engine(b"engine", 1, 1), USER)]
    for raw in good:
        for at in range(len(raw)):
            for changed in (raw[:at], raw[:at] + bytes([raw[at] ^ 0xFF]) + raw[at + 1:], raw[:at] + b"\x84\xff\xff\xff\xff" + raw[at:]):
                for read in (wire.version, wire.unpack2, lambda data: wire.unpack3(data, USER)):
                    with contextlib.suppress(SnmpError):
                        read(changed)


def test_a_changed_bit_breaks_the_signature() -> None:
    raw = wire.pack3(7, wire.pdu(wire.RESPONSE, 7, [NAME]), Engine(b"engine", 1, 1), USER)
    assert wire.unpack3(raw, USER).pdu.id == 7 and b"ops" in raw and b"\x2b\x06\x01\x02\x01\x01\x05" not in raw
    with pytest.raises(SnmpError, match="signature"):
        wire.unpack3(raw[:-1] + bytes([raw[-1] ^ 1]), USER)
    for weak in (wire.pack3(7, wire.pdu(wire.RESPONSE, 7, [NAME]), Engine(b"engine", 1, 1), None),
                 wire.pack3(7, wire.pdu(wire.RESPONSE, 7, [NAME]), Engine(b"engine", 1, 1), USER._replace(priv_password=""))):
        with pytest.raises(SnmpError, match="not signed or not encrypted"):
            wire.unpack3(weak, USER)


# The connection

def test_get_walk_and_set_with_version_3() -> None:
    agent = Agent()
    name, missing, walk, short, changed, one = ask(
        agent, ("GET", NAME), ("GET", "1.3.6.1.9.9"), ("WALK", STATUS), ("WALK", STATUS, {"limit": 3}), ("SET", f"{STATUS}.12", {"type": "int", "value": 2}), ("GET", f".{STATUS}.12"))
    assert name.body == {"oid": NAME, "type": "string", "value": "switch-1"}
    assert missing.body == {"oid": "1.3.6.1.9.9", "type": "missing", "value": None}
    rows: Any = walk.body
    assert [row["oid"] for row in rows["values"]] == [f"{STATUS}.{n}" for n in range(1, 61)] and rows["complete"]  # not 1.3.6.1.2.1.2.2.1.8.1
    assert short.body["complete"] is False and len(short.body["values"]) == 3  # type: ignore[index, call-overload, arg-type]
    assert changed.body == {"oid": f"{STATUS}.12", "type": "int", "value": 2, "before": {"oid": f"{STATUS}.12", "type": "int", "value": 1}}
    assert one.body["value"] == 2  # type: ignore[index, call-overload]
    everything = b"".join(agent.packets)
    assert b"auth-secret" not in everything and b"aes:secret" not in everything


def test_version_2c() -> None:
    [reply] = ask(Agent(), ("GET", NAME), driver=Snmp(version="2c"), secret="c0mmunity")
    assert reply.body["value"] == "switch-1"  # type: ignore[index, call-overload]


def test_a_read_asks_again_and_a_set_does_not() -> None:
    agent = Agent()
    agent.script = ["drop"]
    [reply] = ask(agent, ("GET", NAME))
    assert reply.effect == "applied" and agent.seen == [wire.GET, wire.GET]
    agent = Agent()
    agent.script = ["ok", "lost"]  # the device changed the value, and its answer is lost
    [reply] = ask(agent, ("SET", f"{STATUS}.1", {"type": "int", "value": 2}), timeout=6)
    assert reply.effect == "applied" and agent.seen == [wire.GET, wire.SET, wire.GET] and reply.body["before"]["value"] == 1  # type: ignore[index, call-overload]
    agent = Agent()
    agent.script = ["ok", "drop"]
    [reply] = ask(agent, ("SET", f"{STATUS}.1", {"type": "int", "value": 2}), timeout=6)
    assert reply.effect == "unknown" and agent.seen == [wire.GET, wire.SET, wire.GET]
    agent = Agent()
    agent.script = ["ok", "lost", "5"]  # the device changed the value, and refuses the read that checks it
    [reply] = ask(agent, ("SET", f"{STATUS}.1", {"type": "int", "value": 2}), timeout=6)
    assert reply.effect == "unknown" and "the check failed: the device refused: genErr" in str(reply.body)


def test_clear_errors() -> None:
    agent = Agent()
    agent.script = ["ok", "17"]
    [reply] = ask(agent, ("SET", NAME, {"type": "string", "value": "x"}))
    assert (reply.effect, reply.body) == ("none", "the device refused: notWritable")
    agent = Agent()
    agent.script = ["repeat"]
    [reply] = ask(agent, ("WALK", STATUS))
    assert reply.effect == "none" and "would not end" in str(reply.body)
    [reply] = ask(Agent(), ("GET", NAME), secret="ops:wrong-secret:aes:secret-2")
    assert reply.effect == "none" and "password for the authentication" in str(reply.body) and "wrong-secret" not in str(reply.body)
    [reply] = ask(Agent(), ("GET", NAME), driver=Snmp(version="2c"), secret="not-the-one", timeout=1.5)
    assert reply.effect == "none" and "no answer in time" in str(reply.body)


def test_the_time_of_the_device_can_change() -> None:
    agent = Agent()

    async def go() -> Any:
        from unop_snmp import Link, login
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: agent, local_addr=("127.0.0.1", 0))
        _, link = await asyncio.get_running_loop().create_datagram_endpoint(Link, remote_addr=transport.get_extra_info("sockname"))
        who, until = login(LOGIN, "3", "sha256"), asyncio.get_running_loop().time() + 5
        await link.ask(who, lambda number: wire.pdu(wire.GET, number, [NAME]), until, True)
        agent.engine = Engine(agent.engine.id, 4, 10)  # it started again
        return await link.ask(who, lambda number: wire.pdu(wire.GET, number, [NAME]), until, True)

    assert asyncio.run(go()).values[0].value == "switch-1"


def test_a_community_does_not_leave_this_computer() -> None:
    driver = Snmp(version="2c")
    reply = asyncio.run(driver.send(Request("s", "GET", f"snmp://192.0.2.1/{NAME}", {}), "c0mmunity", "k", 1))
    assert reply.effect == "none" and "allow_insecure_snmp" in str(reply.body) and "c0mmunity" not in str(reply.body)
    table = plugin_table([accepted_layer([], {"plugins": {"snmp": {"version": "2c", "allow_insecure_snmp": True}}})], "snmp")
    assert table == {"version": "2c"}  # a workflow cannot permit it


@pytest.mark.parametrize("op, target, args, text", [
    ("GET", "snmp://h/sysName.0", {}, "as numbers"), ("GET", "snmp://h/1.3.6.*", {}, "as numbers"), ("GET", "snmp://h/1.3.06", {}, "as numbers"), ("GET", "snmp://h/1.3 1.4", {}, "as numbers"),
    ("GET", "snmp://h/1.99.1", {}, "not an OID"), ("GET", "snmp://h/1.3.4294967296", {}, "not an OID"), ("GET", "https://h/1.3", {}, "base_url"), ("GET", "snmp://u@h/1.3", {}, "in the secret"),
    ("GET", "snmp://h/1.3", {"oids": ["1.4"]}, "does not take oids"), ("DELETE", "snmp://h/1.3", {}, "operations are"), ("SET", "snmp://h/1.3", {"value": 1}, "value and type"),
    ("SET", "snmp://h/1.3", {"type": "int", "value": True}, "needs a number"), ("SET", "snmp://h/1.3", {"type": "gauge", "value": -1}, "needs a number"), ("SET", "snmp://h/1.3", {"type": "ip", "value": "1.2.3.256"}, "IPv4"),
    ("SET", "snmp://h/1.3", {"type": "hex", "value": "xy"}, "hexadecimal"), ("SET", "snmp://h/1.3", {"type": "x", "value": 1}, "type must be"), ("WALK", "snmp://h/1.3", {"limit": 0}, "limit")])
def test_a_wrong_request_is_refused_before_it_is_sent(op: str, target: str, args: dict[str, Any], text: str) -> None:
    with pytest.raises(BlockedRequest, match=re.escape(text)):
        Snmp().canonicalize(Request("s", op, target, args))


def test_the_risk() -> None:
    assert [Snmp().classify(Request("s", op, "", {})) for op in Snmp.operations] == ["read", "read", "mutate"]


@pytest.mark.parametrize("secret", [None, "ops", "ops:short:long-enough", ":long-enough:long-enough", "ops:long-enough:", "ops:long-enough:short"])
def test_a_wrong_login_names_no_secret(secret: str | None) -> None:
    reply = asyncio.run(Snmp().send(Request("s", "GET", f"snmp://127.0.0.1/{NAME}", {}), secret, "k", 1))
    assert reply.effect == "none" and "USER:AUTH_PASSWORD" in str(reply.body) and "long-enough" not in str(reply.body)


# The trap trigger

LINK_DOWN = "1.3.6.1.6.3.1.1.5.3"


def trap(kind: int = wire.TRAP2, name: str = LINK_DOWN) -> bytes:
    return wire.pdu(kind, 9, ["1.3.6.1.2.1.1.3.0", "1.3.6.1.6.3.1.1.4.1.0", "1.3.6.1.2.1.2.2.1.1.12"], values=[wire.integer(100, 0x43), wire.oid(name), wire.integer(12)])


def trap1(generic: int, specific: int = 0) -> bytes:
    body = wire.tlv(wire.TRAP1, wire.oid("1.3.6.1.4.1.9"), wire.tlv(0x40, bytes([10, 0, 0, 7])), wire.integer(generic), wire.integer(specific), wire.integer(100, 0x43), wire.tlv(wire.SEQUENCE))
    return wire.tlv(wire.SEQUENCE, wire.integer(0), wire.tlv(wire.OCTETS, b"c0mmunity"), body)


def caught(monkeypatch: pytest.MonkeyPatch, packets: list[bytes], count: int, secret: str = LOGIN, **table: Any) -> tuple[list[Any], list[bytes]]:
    monkeypatch.setenv("TRAP_LOGIN", secret)
    with socket.socket(type=socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    events: list[Any] = []
    answers: list[bytes] = []

    async def go() -> None:
        done = asyncio.Event()

        async def dispatch(event: Mapping[str, Any]) -> dict[str, Any]:
            events.append(event)
            if len(events) >= count:
                done.set()
            return {"state": "SUCCEEDED"}

        task = asyncio.create_task(TrapTrigger(listen=f"127.0.0.1:{port}", secret_ref="env://TRAP_LOGIN", **table).listen(dispatch))
        await asyncio.sleep(0.1)
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            for packet in packets:
                sock.sendto(packet, ("127.0.0.1", port))
            await asyncio.wait_for(done.wait(), 5)
            await asyncio.sleep(0.05)
            with contextlib.suppress(BlockingIOError):
                while True:
                    answers.append(sock.recv(65536))
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    json.dumps(events)
    return events, answers


def test_a_trap_of_version_3(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    engine = Engine(b"device-1", 2, 1000)
    packets = [
        wire.pack3(1, trap(), engine, USER._replace(auth_password="wrong-secret")), wire.pack3(1, trap(), engine, None), wire.pack3(1, trap(), engine, USER._replace(priv_password="")),
        wire.pack3(1, trap(), engine, USER._replace(name="other")), wire.pack2("c0mmunity", trap()), b"junk", wire.pack3(1, trap(name="1.3.6.1.6.3.1.1.5.4"), engine, USER), wire.pack3(1, trap(), engine, USER),
        wire.pack3(1, trap(), Engine(b"device-1", 2, 800), USER), wire.pack3(1, trap(), Engine(b"device-1", 1, 9000), USER), wire.pack3(1, trap(), Engine(b"device-1", 3, 1), USER)]
    events, _ = caught(monkeypatch, packets, 2, traps=[LINK_DOWN])
    assert len(events) == 2 and events[0] == {"trap": LINK_DOWN, "name": "linkDown", "uptime": 100, "sender": "127.0.0.1", "values": [{"oid": "1.3.6.1.2.1.2.2.1.1.12", "type": "int", "value": 12}]}
    errors = capsys.readouterr().err
    for text in ("signature", "not signed or not encrypted", "different user", "not version 3", "too short", "too old"):
        assert text in errors
    assert "secret" not in errors


def test_traps_of_version_1_and_2c_and_an_inform(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    packets = [wire.pack2("wrong-one", trap()), wire.pack2("c0mmunity", wire.pdu(wire.GET, 1, [NAME])), wire.pack2("c0mmunity", trap()), wire.pack2("c0mmunity", trap(wire.INFORM)), trap1(2), trap1(6, 77)]
    events, answers = caught(monkeypatch, packets, 4, secret="c0mmunity", version="2c")
    assert [event["trap"] for event in events] == [LINK_DOWN, LINK_DOWN, LINK_DOWN, "1.3.6.1.4.1.9.0.77"]
    assert events[2]["values"] == [{"oid": "1.3.6.1.6.3.18.1.3.0", "type": "ip", "value": "10.0.0.7"}]
    [answer] = answers
    assert wire.unpack2(answer)[1][:2] == (wire.RESPONSE, 9)
    errors = capsys.readouterr().err
    assert "community is not correct" in errors and "not a trap" in errors and "c0mmunity" not in errors


@pytest.mark.parametrize("table, text", [({"listen": "0.0.0.0:162"}, "sources is necessary"), ({"version": "1"}, "version must"), ({"auth": "x"}, "auth must"), ({"traps": ["linkDown"]}, "not an OID"),
                                         ({"secret_ref": "public"}, "env://"), ({"traps": "1.3"}, "list of texts")])
def test_a_wrong_setting_is_refused(table: dict[str, Any], text: str) -> None:
    with pytest.raises(ValueError, match=re.escape(text)):
        TrapTrigger(**table)
    with pytest.raises(ValueError, match="secret_ref is necessary"):
        asyncio.run(TrapTrigger().listen(lambda event: None))  # type: ignore[arg-type, return-value]
