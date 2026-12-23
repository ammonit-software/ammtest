"""End to end: ammtest -> the real ammio -> Modbus TCP -> a simulated brake controller.

Skipped unless AMMIO_BIN is the path of an ammio executable:

    AMMIO_BIN=./ammio uv run pytest tests/test_real_ammio.py
"""

import json
import os
import shutil
import socket
import subprocess
import textwrap
import threading
import time
from pathlib import Path

import pytest
from brake_sim import TYPES, BrakeController

from ammtest import AmmioClient, Input, Output, Sut
from ammtest.cli import main

AMMIO = os.environ.get("AMMIO_BIN")
EXAMPLES = Path(__file__).parent.parent / "examples"

pytestmark = pytest.mark.skipif(not AMMIO, reason="AMMIO_BIN is not set")


class Rig:
    def __init__(self, folder: Path):
        self.controller = BrakeController()
        config = folder / "sut.json"
        config.write_text(json.dumps(self.controller.config()))
        with socket.create_server(("127.0.0.1", 0)) as s:
            self.endpoint = f"tcp://127.0.0.1:{s.getsockname()[1]}"
        self.log = (folder / "ammio.log").open("w")
        self.ammio = subprocess.Popen([os.path.abspath(AMMIO), "--endpoint", self.endpoint, str(config)],
                                      stdout=self.log, stderr=subprocess.STDOUT)
        self._wait_until_live()

    def _wait_until_live(self) -> None:
        deadline = time.monotonic() + 10
        with AmmioClient(self.endpoint, retries=10) as client:
            while not client.read_sample("brake_status")[1]:
                assert time.monotonic() < deadline, "ammio received nothing from the controller"
                time.sleep(0.05)

    def close(self) -> None:
        self.ammio.kill()
        self.ammio.wait()
        self.controller.close()
        self.log.close()


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    yield rig
    rig.close()


def run_example(rig, tmp_path, *args):
    code = main(["run", str(EXAMPLES), "-e", rig.endpoint, "-r", str(tmp_path / "results"), *args])
    (run_dir,) = (tmp_path / "results").iterdir()
    return code, json.loads((run_dir / "results.json").read_text())


def test_example_with_generated_signals(rig, tmp_path):
    tests = tmp_path / "tests"
    shutil.copytree(EXAMPLES, tests, ignore=shutil.ignore_patterns("_signals.py", "__pycache__"))
    assert main(["vars", "-e", rig.endpoint, "--signals", str(tests / "_signals.py")]) == 0
    assert main(["run", str(tests), "-e", rig.endpoint, "-r", str(tmp_path / "results")]) == 0


@pytest.mark.parametrize("vtype, values", {
    "uint8": [0, 255], "int8": [-128, 127], "uint16": [0, 65535], "int16": [-32768, 32767],
    "uint32": [0, 2**32 - 1], "int32": [-(2**31), 2**31 - 1],
    "float32": [0.1, -3.4e38], "float64": [0.1, 1e300], "bool": [True, False],
}.items(), ids=list(TYPES))
def test_every_type_round_trips(rig, vtype, values):
    with AmmioClient(rig.endpoint) as client:
        sut = Sut(client, lambda *_: None)
        for value in values:
            moment = sut.write(Input(f"in_{vtype}"), value)
            stored = sut.read(Input(f"in_{vtype}"))
            assert stored == pytest.approx(value, rel=1e-6)
            assert sut.check_until(Output(f"out_{vtype}") == stored, timeout=1.0, since=moment), sut.failures


def test_silent_controller_is_an_error(rig, tmp_path):
    rig.controller.silent.set()
    time.sleep(1.2)  # longer than the default max age
    code, data = run_example(rig, tmp_path)
    assert code == 2
    assert [t["status"] for t in data["tests"]] == ["ERROR"]
    assert "stale" in data["aborted"]


def test_ammio_killed_during_a_test(rig, tmp_path):
    (tmp_path / "t.py").write_text(textwrap.dedent("""
        from ammtest import Output, ammtest

        @ammtest()
        def test(sut):
            sut.check_stable(Output("brake_pressure") >= 0, duration=2)
        """))
    threading.Timer(0.5, rig.ammio.kill).start()
    assert main(["run", str(tmp_path / "t.py"), "-e", rig.endpoint, "-r", str(tmp_path / "results")]) == 2


REQUESTS = [
    {"cmd": "read", "var_id": "brake_status"},
    {"cmd": "read", "var_id": "in_bool"},
    {"cmd": "read", "var_id": "nope"},
    {"cmd": "read"},
    {"cmd": "nope"},
    {"cmd": "write", "var_id": "brake_status", "value": 1},
    {"cmd": "write", "var_id": "brake_request"},
    {"cmd": "write", "var_id": "brake_request", "value": 1},
    {"cmd": "write", "var_id": "brake_request", "value": 300},
    {"cmd": "write", "var_id": "brake_request", "value": 1.5},
    {"cmd": "write", "var_id": "in_bool", "value": 1},
    {"cmd": "write", "var_id": "in_bool", "value": 5},
    {"cmd": "write", "var_id": "in_float32", "value": 1e39},
    {"cmd": "list_errors"},
]


def test_the_fake_ammio_answers_like_the_real_one(rig, ammio):
    """The rest of the test suite relies on the fake: this is what keeps it honest."""
    for connection in rig.controller.config().values():
        for direction in ("input", "output"):
            for v in connection[direction + "s"]:
                ammio.define(v["var_id"], False if v["type"] == "bool" else 0, type=v["type"], dir=direction)

    def kind(value):  # ammio may write one number as 1798050943000000000 or as 1.798050943e+18
        return "number" if type(value) in (int, float) else type(value).__name__

    def answers(endpoint):
        import pynng

        with pynng.Req0(dial=endpoint, recv_timeout=2000) as sock:
            for request in REQUESTS:
                sock.send(json.dumps(request).encode())
                reply = json.loads(sock.recv())
                shape = {k: kind(v) for k, v in reply.items() if k in ("value", "timestamp", "status")}
                yield request, reply.get("error"), reply.get("errors"), shape

    for real, fake in zip(answers(rig.endpoint), answers(ammio.endpoint)):
        assert fake == real
