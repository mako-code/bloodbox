#!/usr/bin/env python3
"""Verify MCP catalog selection, request bytes and end-to-end file and process calls."""
import argparse
from contextlib import contextmanager
import json
import os
import selectors
import subprocess
import time

from measure import Run, ROOT, require, timed


EDIT = ("read", "write", "read_many", "exec", "exec_many", "search", "patch", "trial")
INSPECT = ("read", "read_many", "find", "search")
PLAN = ("read", "write", "exec", "run_steps")
FILES = {f"file-{i}": f"module {i}\n" + "abcdefgh" * 7 for i in range(8)}


class Client:
    def __init__(self, process):
        self.proc = process
        self.serial = self.sent = self.received = 0

    def request(self, method, params=None, *, notification=False):
        obj = dict(jsonrpc="2.0", method=method)
        if params is not None:
            obj["params"] = params
        if not notification:
            obj["id"] = self.serial
            self.serial += 1
        line = (json.dumps(obj, separators=(",",":")) + "\n").encode()
        self.proc.stdin.write(line)
        self.proc.stdin.flush()
        self.sent += len(line)
        if notification:
            return
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            require(selector.select(timeout=60), "server response deadline")
        raw = self.proc.stdout.readline(4 << 20)
        require(raw.endswith(b"\n"), "invalid response frame")
        self.received += len(raw)
        reply = json.loads(raw)
        require(reply["id"] == obj["id"] and reply["jsonrpc"] == "2.0", "mismatched reply")
        return reply

    def call(self, name, **args):
        r = self.request("tools/call", dict(name=name, arguments=args))["result"]
        msg = json.loads(r["content"][0]["text"])
        require(not r["isError"] and msg["code"] == 0, (name, msg))
        return msg

    def measure(self, fn):
        start, tx, rx = self.serial, self.sent, self.received
        elapsed, _ = timed(fn)
        return dict(total_us=elapsed, calls=self.serial-start, request_bytes=self.sent-tx,
                    reply_bytes=self.received-rx)


@contextmanager
def client(image, allowed):
    start = time.perf_counter_ns()
    options = ["--tools", ",".join(allowed)] if allowed else []
    proc = subprocess.Popen([ROOT/"bloodbox","mcp",image,*options], env={"PATH":os.environ["PATH"]},
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    with proc:
        try:
            c = Client(proc)
            version = "2025-11-25"
            hello = c.request("initialize", dict(protocolVersion=version, capabilities={},
                              clientInfo=dict(name="bench", version="1")))["result"]
            require(hello["protocolVersion"] == version, hello)
            c.request("notifications/initialized", notification=True)
            received = c.received
            elapsed, result = timed(c.request, "tools/list")
            entries = result["result"]["tools"]
            tools = {item["name"] for item in entries}
            require(len(tools) == len(entries), "duplicate schema")
            if allowed:
                require(tools == set(allowed), tools)
            else:
                require(tools >= set(EDIT + INSPECT + PLAN), tools)
            info = dict(through_catalog_us=(time.perf_counter_ns()-start)/1000,
                        list_us=elapsed, tools=len(entries), reply_bytes=c.received-received)
            if "exec" not in tools:
                denied = c.request("tools/call", dict(name="exec", arguments=dict(cmd="printf forbidden")))
                require(denied["error"]["code"] == -32602, denied)
            yield c, info
            proc.stdin.close()
            require(proc.wait(timeout=10) == 0, "server did not stop cleanly")
        finally:
            if proc.poll() is None:
                proc.kill()


def exercise(c, report, image, rounds):
    for path, data in FILES.items():
        c.call("write", path=path, data=data)

    def reads():
        for path, data in FILES.items():
            require(c.call("read", path=path)["stdout"] == data, path)

    def grouped():
        files = c.call("read_many", paths=list(FILES))["files"]
        require([item["stdout"] for item in files] == list(FILES.values()), "file order or contents")

    def run():
        require(c.call("exec", cmd="printf ready")["stdout"] == "ready", "exec")

    def commands():
        out = c.call("exec_many", commands=[{"cmd":f"printf {i}"} for i in range(5)])
        require([r["stdout"] for r in out["results"]] == list("01234"), "exec_many")

    jobs = {"read-eight":reads, "read-many":grouped, "exec":run, "atomic-five":commands}
    values = {name:[] for name in jobs}
    for i in range(-1, rounds):
        for name in list(jobs)[::1 if i % 2 else -1]:
            sample = c.measure(jobs[name])
            if i >= 0:
                values[name].append(sample)
    for name in jobs:
        report.record("mcp-" + name, values[name], image=image)


def plans(c, report, image, rounds):
    """Same successful update with and without a single guest group.

    Only the mixed plan has a rollback point. Preserve that cost in the
    results. Separate writes can leave a partially updated workspace.
    """
    separate, grouped = [], []
    for i in range(-1, rounds):
        for order, use_group in enumerate([False, True][::1 if i % 2 else -1]):
            data = f"line {10*(i+2)+order}\n"
            command = "cat input >result && wc -c <result"
            steps = [dict(op="write", path="input", data=data),
                     dict(op="exec", cmd=command), dict(op="read", path="result")]

            def execute():
                if use_group:
                    reply = c.call("run_steps", steps=steps)
                    require(not reply["rolled_back"], reply)
                    results = reply["results"]
                else:
                    results = [c.call(step["op"], **{k:v for k,v in step.items() if k != "op"})
                               for step in steps]
                require([r["code"] for r in results] == [0,0,0]
                        and int(results[1]["stdout"]) == len(data)
                        and results[2]["stdout"] == data, results)
            sample = c.measure(execute)
            if i >= 0:
                (grouped if use_group else separate).append(sample)
    report.record("mcp-three-calls", separate, image=image)
    report.record("mcp-atomic-steps", grouped, image=image)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=64)
    parser.add_argument("--boots", type=int, default=6)
    parser.add_argument("--output", default="bench/results/model-tools.json")
    args = parser.parse_args()
    if min(args.rounds, args.boots) < 1:
        parser.error("use positive rounds and boots")
    report = Run(args.output, ["../bench/model_tools.py", "../bloodbox", "../host/mcp.blood",
                               "alpine.sqfs", "ubuntu.sqfs"], __doc__)
    for image in ("alpine","ubuntu"):
        profiles = {"all":(), "edit":EDIT, "inspect":INSPECT, "plan":PLAN}
        records = {key:[] for key in profiles}
        for i in range(args.boots):
            names = list(profiles)
            offset = i % len(names)
            for name in (names[offset:] + names[:offset])[::1 if i % 2 else -1]:
                with client(image, profiles[name]) as (c, sample):
                    records[name].append(sample)
                    if not i and name == "edit":
                        exercise(c, report, image, args.rounds)
                    if not i and name == "plan":
                        plans(c, report, image, args.rounds)
        for name in profiles:
            report.record("mcp-catalog", records[name], image=image, selection=name)
    report.finish()


if __name__ == "__main__":
    main()
