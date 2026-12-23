"""Shared fixtures: an in-process fake ammio that mirrors the real ammio protocol.

Mirrors ammio 0.6: error codes and names, `input`/`output` directions (outputs
are read-only for clients), and storage per type; a value that doesn't fit is
rejected. test_real_ammio.py checks that both give the same answers.
"""

import json
import struct
import sys
import threading
import time
import uuid

import pynng
import pytest

INT_BITS = {"uint8": (8, False), "int8": (8, True), "uint16": (16, False),
            "int16": (16, True), "uint32": (32, False), "int32": (32, True)}


def store(vtype, value):
    """What a variable of type `vtype` holds after writing `value`; None if it doesn't fit."""
    if vtype in INT_BITS:
        bits, signed = INT_BITS[vtype]
        low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        return int(value) if value == int(value) and low <= value <= high else None
    if vtype == "bool":
        return bool(value) if value in (0, 1) else None
    if vtype == "float32":
        try:
            return struct.unpack("<f", struct.pack("<f", value))[0]
        except OverflowError:
            return None
    return float(value)


class FakeAmmio:
    ERRORS = {"0": "ok", "1": "variable not found", "2": "read-only variable",
              "3": "invalid json", "4": "invalid command", "5": "missing value",
              "6": "invalid value"}

    def __init__(self):
        self.endpoint = f"inproc://ammtest-{uuid.uuid4().hex}"
        self.values: dict = {}
        self.meta: dict = {}  # var_id -> (type, dir); default ("float64", "input")
        self.stamps: dict = {}  # var_id -> pinned timestamp (ns); otherwise always fresh, like a live bus
        self.requests: list[dict] = []
        self._timers: list[threading.Timer] = []
        self._socket = pynng.Rep0(listen=self.endpoint, recv_timeout=50)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def define(self, var_id, value=0, type="float64", dir="input"):
        self.meta[var_id] = (type, dir)
        self.values[var_id] = value

    def set(self, var_id, value):
        """SUT side: set any variable, regardless of direction."""
        self.values[var_id] = value

    def freeze(self, var_id, age_s):
        """Simulate the SUT going silent: the last update of `var_id` was `age_s` seconds ago."""
        self.stamps[var_id] = time.time_ns() - int(age_s * 1e9)

    def set_later(self, delay, var_id, value):
        timer = threading.Timer(delay, self.set, (var_id, value))
        self._timers.append(timer)
        timer.start()

    def writes(self):
        return [(r["var_id"], r["value"]) for r in self.requests if r.get("cmd") == "write"]

    def _info(self, var_id):
        return self.meta.get(var_id, ("float64", "input"))

    def _handle(self, req: dict) -> dict:
        cmd, var_id = req.get("cmd"), req.get("var_id")
        if cmd == "list_errors":
            return {"errors": self.ERRORS}
        if cmd == "list_vars":
            return {"vars": [{"var_id": k, "type": self._info(k)[0], "dir": self._info(k)[1]}
                             for k in list(self.values)]}
        if cmd not in ("read", "write") or not isinstance(var_id, str):
            return {"error": 4}
        if var_id not in self.values:
            return {"error": 1}
        vtype, vdir = self._info(var_id)
        if cmd == "read":
            stamp = self.stamps.get(var_id, time.time_ns())
            return {"var_id": var_id, "type": 0, "timestamp": stamp, "value": self.values[var_id]}
        if vdir == "output":
            return {"error": 2}
        if "value" not in req:
            return {"error": 5, "message": "missing 'value'"}
        value = req["value"]
        stored = store(vtype, value) if isinstance(value, (int, float)) else None
        if stored is None:
            return {"error": 6, "message": f"{value!r} does not fit {var_id!r} ({vtype})"}
        self.values[var_id] = stored
        return {"status": "ok"}

    def _serve(self):
        while not self._stop.is_set():
            try:
                msg = self._socket.recv()
            except pynng.Timeout:
                continue
            except pynng.Closed:
                return
            req = json.loads(msg)
            self.requests.append(req)
            self._socket.send(json.dumps(self._handle(req)).encode())

    def close(self):
        for t in self._timers:
            t.cancel()
        self._stop.set()
        self._thread.join()
        self._socket.close()


@pytest.fixture(autouse=True)
def fresh_imports(monkeypatch):
    """A real run is one process: suites created by other tests must not leave their helpers loaded."""
    before = set(sys.modules)
    monkeypatch.setattr(sys, "path", list(sys.path))
    yield
    for name in set(sys.modules) - before:
        file = getattr(sys.modules[name], "__file__", None) or ""
        if "pytest-of-" in file:
            del sys.modules[name]


@pytest.fixture
def ammio():
    fake = FakeAmmio()
    yield fake
    fake.close()


@pytest.fixture
def client(ammio):
    from ammtest import AmmioClient

    with AmmioClient(ammio.endpoint) as cl:
        yield cl


@pytest.fixture
def sut(client):
    from ammtest import Sut

    lines = []
    s = Sut(client, lambda text, style="": lines.append(text))
    s.lines = lines
    return s
