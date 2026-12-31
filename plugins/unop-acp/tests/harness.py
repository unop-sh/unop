"""A mock ACP harness: python harness.py PLAN. The plan is a JSON file. Each received message goes to the log file of the plan."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

PLAN = json.loads(Path(sys.argv[1]).read_text())
FAULT = PLAN.get("fault")
FOLDER = Path(sys.argv[1]).parent
cancelled = threading.Event()
lock = threading.Lock()
replies = {}
servers = []


def log(kind, value):
    with lock, open(FOLDER / "log.jsonl", "a") as file:
        file.write(json.dumps([kind, value]) + "\n")


def send(**message):
    with lock:
        print(json.dumps({"jsonrpc": "2.0"} | message), flush=True)


def update(session, **fields):
    send(method="session/update", params={"sessionId": session, "update": fields})


def say(session, text):
    update(session, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})


class Mcp:
    def __init__(self, server):
        env = {"PATH": os.environ.get("PATH", "")} | {item["name"]: item["value"] for item in server["env"]}
        self.process = subprocess.Popen([server["command"], *server["args"]], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.number = 0
        self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "mock", "version": "1"}})
        self.write(method="notifications/initialized")

    def write(self, **message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0"} | message).encode() + b"\n")
        self.process.stdin.flush()

    def begin(self, method, params):
        self.number += 1
        self.write(id=self.number, method=method, params=params)

    def ask(self, method, params):
        self.begin(method, params)
        line = self.process.stdout.readline()
        return json.loads(line) if line else None


def work(number, session, text):
    done = json.loads(text.split("continue the task: ", 1)[1].split("\n", 1)[0]) if "continue the task: " in text else []
    if FAULT == "exit":
        os._exit(3)
    if FAULT == "bad json":
        print("this is not JSON", flush=True)
    if FAULT == "long line":
        print("x" * (9 * 1024 * 1024), flush=True)
    if FAULT == "flood":
        for _ in range(5):
            say(session, "x" * (1024 * 1024))
    if FAULT == "structure":
        send(method="session/update", params=[1])
    if FAULT == "permission":
        send(id="p1", method="session/request_permission", params={"sessionId": session, "toolCall": {"toolCallId": "t"}, "options": [
            {"optionId": "yes", "name": "Yes", "kind": "allow_once"}, {"optionId": "never", "name": "Never", "kind": "reject_always"},
            {"optionId": "no", "name": "No", "kind": "reject_once"}]})
        send(id="p2", method="fs/write_text_file", params={"sessionId": session, "path": "/x", "content": "x"})
        send(id="p3", method="terminal/create", params={"sessionId": session, "command": "id"})
        while len(replies) < 3:
            time.sleep(0.01)
    if FAULT == "stubborn":
        child = subprocess.Popen([sys.executable, "-c", "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(300)"])
        log("child", child.pid)
    if FAULT in ("stubborn", "hang"):
        cancelled.wait(300)
    tools = Mcp(servers[0]) if servers and FAULT != "no tools" else None
    if tools:
        log("tools", tools.ask("tools/list", {})["result"]["tools"])
    for index, (name, args) in enumerate(PLAN.get("calls", [])):
        if not PLAN.get("forgetful") and any((item["tool"], item["args"]) == (name, args) for item in done):
            continue
        say(session, "I start now {")
        update(session, sessionUpdate="tool_call", toolCallId=str(index), title=name)
        if FAULT == "impatient" and not done:
            tools.begin("tools/call", {"name": name, "arguments": args})
            tools.write(method="notifications/cancelled", params={"requestId": tools.number})
            log("impatient", name)
            break
        log("result", tools.ask("tools/call", {"name": name, "arguments": args}))
        if cancelled.is_set():
            break
    say(session, PLAN.get("text", "all "))
    say(session, os.environ.get("PRIVATE", "") if PLAN.get("leak") else "")
    if not cancelled.is_set():
        send(id=number, result={"stopReason": PLAN.get("stop", "end_turn")})


def main():
    log("start", {"pid": os.getpid(), "env": sorted(os.environ), "cwd": os.getcwd()})
    if PLAN.get("look"):
        log("look", os.listdir(PLAN["look"]))
    print("a line on stderr", file=sys.stderr)
    if FAULT == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    turn = worker = None
    for line in sys.stdin:
        message = json.loads(line)
        log("got", message)
        method, number, params = message.get("method"), message.get("id"), message.get("params")
        if method is None:
            replies[number] = message
        elif method == "initialize":
            send(id=number, result={"protocolVersion": PLAN.get("version", 1), "agentInfo": {"name": "mock", "version": "7"},
                                    "agentCapabilities": {"loadSession": bool(PLAN.get("load"))}})
        elif method == "session/new":
            if FAULT == "sign in":
                send(id=number, error={"code": -32000, "message": "Authentication required"})
                continue
            servers[:] = params["mcpServers"]
            send(id=number, result={"sessionId": "s-1"})
        elif method == "session/load":
            if PLAN["load"] == "lost":
                send(id=number, error={"code": -32002, "message": "no session"})
                continue
            servers[:] = params["mcpServers"]
            say(params["sessionId"], "old text")
            send(id=number, result={})
        elif method == "session/prompt":
            turn = number
            text = "\n".join(block["text"] for block in params["prompt"])
            worker = threading.Thread(target=work, args=(number, params["sessionId"], text), daemon=True)
            worker.start()
        elif method == "session/cancel":
            cancelled.set()
            worker.join(1)
            if FAULT != "stubborn":
                send(id=turn, result={"stopReason": "cancelled"})
    log("end", "stdin")
    if FAULT == "stubborn":
        time.sleep(300)


main()
