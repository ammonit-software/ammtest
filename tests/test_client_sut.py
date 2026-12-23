import re
import threading
import time

import pytest

from ammtest import AmmioClient, AmmioConnectionError, AmmioError, Input, Output, StaleValueError
from ammtest.sut import PreconditionFailed


# --- client -------------------------------------------------------------------


def test_client_read_write_list(ammio, client):
    ammio.define("x", 0, type="int16", dir="input")
    client.write("x", 5)
    assert client.read("x") == 5
    assert client.list_vars() == [{"var_id": "x", "type": "int16", "dir": "input"}]


def test_client_error_names_come_from_ammio(ammio, client):
    ammio.define("out", 1, dir="output")
    with pytest.raises(AmmioError, match="variable not found: nope"):
        client.read("nope")
    with pytest.raises(AmmioError, match="read-only variable: out"):
        client.write("out", 0)


def test_client_sends_booleans_as_numbers(ammio, client):
    ammio.define("flag", 0, type="uint8")
    client.write("flag", True)  # ammio before 0.6 rejects JSON true
    assert ammio.requests[-1]["value"] is not True and ammio.values["flag"] == 1


def test_client_shows_the_explanation_of_ammio(ammio, client):
    ammio.define("x", 0, type="uint8")
    with pytest.raises(AmmioError, match=r"invalid value: x \(300 does not fit 'x' \(uint8\)\)"):
        client.write("x", 300)


def test_client_cannot_connect():
    with pytest.raises(AmmioConnectionError, match="cannot connect"):
        AmmioClient("inproc://nobody-listens-here", retries=1)


def test_client_invalid_endpoint():
    with pytest.raises(AmmioConnectionError):
        AmmioClient("not-an-endpoint", retries=1)


# --- sut: io and immediate checks -----------------------------------------------


def test_write_read_log(ammio, sut):
    ammio.define("x", 0, type="int32")
    sut.write(Input("x"), 1)
    assert sut.read(Input("x")) == 1
    sut.log("step 2")
    assert sut.lines == ["WRITE  x = 1", "READ   x = 1", "NOTE   step 2"]


def test_unknown_variable_suggests_closest(ammio, sut):
    ammio.define("brake_status", 0)
    with pytest.raises(AmmioError, match="unknown variable 'brake_stauts' \\(did you mean 'brake_status'\\?\\)"):
        sut.check(Input("brake_stauts") == 1)
    assert ammio.requests[-1]["cmd"] == "list_vars"  # refused before reading


def test_variable_table_is_refreshed_for_new_names(ammio, sut):
    ammio.define("a", 1)
    sut.read(Input("a"))
    ammio.define("b", 2)  # appears after the table was fetched
    assert sut.read(Input("b")) == 2


def test_write_to_output_is_refused(ammio, sut):
    ammio.define("brake_status", 0, dir="output")
    with pytest.raises(AmmioError, match="SUT output"):
        sut.write(Output("brake_status"), 1)
    assert ammio.writes() == []


@pytest.mark.parametrize(
    "vtype, value, match",
    [
        ("uint8", 300, "uint8 range is \\[0, 255\\]"),  # ammio would store 44
        ("uint16", -1, "uint16 range"),
        ("int16", 1.7, "whole numbers"),  # ammio would store 1
        ("float32", 1e39, "float32 range"),
        ("bool", 5, "only holds True or False"),
        ("bool", 0.5, "only holds True or False"),
        ("float64", float("nan"), "finite number"),
        ("float64", "1", "finite number"),
    ],
)
def test_write_refuses_values_ammio_would_corrupt(ammio, sut, vtype, value, match):
    ammio.define("x", 0, type=vtype)
    with pytest.raises(ValueError, match=match):
        sut.write(Input("x"), value)
    assert ammio.writes() == []


def test_write_logs_what_is_actually_stored(ammio, sut):
    ammio.define("door", 0, type="uint8")
    ammio.define("volt", 0, type="float32")
    ammio.define("speed", 0, type="int32")
    sut.write(Input("door"), True)
    sut.write(Input("volt"), 0.1)
    sut.write(Input("speed"), 5.0)
    assert sut.lines == [
        "WRITE  door = True  (stored as uint8 1)",
        "WRITE  volt = 0.1  (stored as float32 0.10000000149011612)",
        "WRITE  speed = 5.0  (stored as int32 5)",
    ]
    assert ammio.values == {"door": 1, "volt": 0.10000000149011612, "speed": 5}


def test_check_pass_and_fail_location(ammio, sut):
    ammio.set("x", 1)
    assert sut.check(Input("x") == 1) is True
    assert sut.check(Input("x").between(2, 3)) is False  # FAIL-LINE
    assert sut.passed == 1
    assert sut.lines == ["PASS   x = 1  [== 1]", "FAIL   x = 1  [in [2, 3]]"]
    (fail,) = sut.failures
    assert fail.message == "check: x = 1  [in [2, 3]]"
    assert fail.file.endswith("test_client_sut.py")
    assert "FAIL-LINE" in fail.source


def test_failure_location_through_user_helper(ammio, sut):
    ammio.set("x", 0)

    def expect_on(s, var):
        s.check(var == 1)  # HELPER-LINE

    expect_on(sut, Input("x"))
    assert "HELPER-LINE" in sut.failures[0].source


def test_snapshot(ammio, sut):
    ammio.define("b", 2, type="uint8", dir="output")
    ammio.define("a", 1.5)
    ammio.define("c", 0, dir="output")
    ammio.freeze("c", 30)
    (a, b, c) = sut._snapshot()
    assert a == ("a", "float64", "input", "1.5", "")  # inputs: no freshness
    assert b[:4] == ("b", "uint8", "output", "2") and b[4].startswith("age 0.0")
    assert c[4].startswith("STALE (age 30.")  # reported, never raised


# --- sut: stale values ------------------------------------------------------------


def test_client_read_sample_has_timestamp(ammio, client):
    ammio.define("x", 1, dir="output")
    value, stamp = client.read_sample("x")
    assert value == 1 and abs(time.time_ns() - stamp) < 1e9


def test_stale_output_is_an_error(ammio, sut):
    ammio.define("brake_status", 1, type="uint8", dir="output")
    assert sut.check(Output("brake_status") == 1)
    ammio.freeze("brake_status", 5)  # SUT stops publishing
    with pytest.raises(StaleValueError, match="'brake_status' is stale: last received from the SUT 5.0"):
        sut.check(Output("brake_status") == 1)
    with pytest.raises(StaleValueError):
        sut.read(Output("brake_status"))


def test_stale_during_timed_check(ammio, sut):
    ammio.define("x", 0, dir="output")
    threading.Timer(0.1, ammio.freeze, ("x", 10)).start()
    with pytest.raises(StaleValueError):
        sut.check_until(Output("x") == 1, timeout=1.0)


def test_inputs_are_not_checked_for_freshness(ammio, sut):
    ammio.define("cmd", 1, dir="input")
    ammio.freeze("cmd", 60)  # last written a minute ago: normal for an input
    assert sut.check(Input("cmd") == 1)


def test_never_received_and_future_timestamps(ammio, sut):
    ammio.define("x", 0, dir="output")
    ammio.stamps["x"] = 0  # ammio starts every value at timestamp 0
    with pytest.raises(StaleValueError, match="never been received"):
        sut.read(Output("x"))
    ammio.freeze("x", -10)
    with pytest.raises(StaleValueError, match="clocks? .*not synchronized"):
        sut.read(Output("x"))


def test_max_age_zero_disables_the_check(ammio, client):
    from ammtest import Sut

    ammio.define("x", 1, dir="output")
    ammio.freeze("x", 3600)
    assert Sut(client, lambda *a: None, max_age=0).check(Output("x") == 1)
    assert Sut(client, lambda *a: None, max_age=7200).check(Output("x") == 1)
    with pytest.raises(ValueError):
        Sut(client, max_age=-1)


def test_negative_durations_rejected(ammio, sut):
    ammio.set("x", 1)
    for call in (
        lambda: sut.wait(-1),
        lambda: sut.check_until(Input("x") == 1, timeout=-1),
        lambda: sut.check_stable(Input("x") == 1, duration=-1),
        lambda: sut.check_at(Input("x") == 1, at=1, tolerance=-1),
    ):
        with pytest.raises(ValueError):
            call()


# --- sut: timed checks ------------------------------------------------------------


def test_check_until_passes_when_reached(ammio, sut):
    ammio.set("x", 0)
    ammio.set_later(0.2, "x", 1)
    t0 = time.monotonic()
    assert sut.check_until(Input("x") == 1, timeout=1.0)
    assert 0.15 < time.monotonic() - t0 < 0.6


def test_check_until_times_out(ammio, sut):
    ammio.set("x", 0)
    t0 = time.monotonic()
    assert not sut.check_until(Input("x") == 1, timeout=0.2)
    assert 0.2 <= time.monotonic() - t0 < 0.5
    assert "not reached within 0.2s" in sut.failures[0].message


def test_check_stable_holds(ammio, sut):
    ammio.set("x", 1)
    t0 = time.monotonic()
    assert sut.check_stable(Input("x") == 1, duration=0.2)
    assert time.monotonic() - t0 >= 0.2  # sampled up to the end of the window


def test_check_stable_breaks(ammio, sut):
    ammio.set("x", 1)
    ammio.set_later(0.1, "x", 0)
    assert not sut.check_stable(Input("x") == 1, duration=1.0)
    assert "broke after" in sut.failures[0].message


def test_check_at_in_window(ammio, sut):
    ammio.set("x", 0)
    ammio.set_later(0.3, "x", 1)
    assert sut.check_at(Input("x") == 1, at=0.3, tolerance=0.15)


def test_check_at_too_early(ammio, sut):
    ammio.set("x", 0)
    ammio.set_later(0.05, "x", 1)
    assert not sut.check_at(Input("x") == 1, at=0.5, tolerance=0.1)
    assert "too early" in sut.failures[0].message


def test_check_at_already_true_is_too_early(ammio, sut):
    ammio.set("x", 1)
    assert not sut.check_at(Input("x") == 1, at=0.5, tolerance=0.1)


def test_check_at_never(ammio, sut):
    ammio.set("x", 0)
    assert not sut.check_at(Input("x") == 1, at=0.1, tolerance=0.05)
    assert "no transition" in sut.failures[0].message


# --- invalid limits and replies ---------------------------------------------------


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1])
def test_limits_must_be_finite(ammio, client, sut, bad):
    from ammtest import Sut

    ammio.set("x", 1)
    for call in (
        lambda: Sut(client, max_age=bad),  # NaN would silently disable the stale check
        lambda: sut.wait(bad),
        lambda: sut.check_until(Input("x") == 0, timeout=bad),  # NaN would never time out
        lambda: sut.check_until(Input("x") == 0, timeout=1, interval=bad),
        lambda: sut.check_stable(Input("x") == 1, duration=bad),
        lambda: sut.check_at(Input("x") == 0, at=bad),
    ):
        with pytest.raises(ValueError, match="finite number >= 0"):
            call()


def test_client_reports_rejected_handshake(ammio, monkeypatch):
    monkeypatch.setattr(ammio, "_handle", lambda req: {"error": 4})
    with pytest.raises(AmmioError, match="error 4: list_errors"):
        AmmioClient(ammio.endpoint)


def test_check_stable_reports_what_it_rests_on(ammio, sut):
    ammio.define("live", 1, dir="output")
    ammio.define("silent", 1, dir="output")
    ammio.define("cmd", 1)
    ammio.freeze("silent", 0.1)  # fresh enough to be read, but never updated during the check
    for signal in (Output("live"), Output("silent"), Input("cmd")):
        assert sut.check_stable(signal == 1, duration=0.1)
    live, silent, cmd = sut.lines
    assert re.search(r"held for 0.1s \(\d+ samples, [1-9]\d* SUT updates, max gap 0\.\d{3}s\)", live)
    assert " samples, 0 SUT updates, " in silent
    assert "SUT updates" not in cmd


# --- signals in sut ---------------------------------------------------------------


def test_time_counts_from_the_stimulus(ammio, sut):
    ammio.define("cmd", 0)
    ammio.define("x", 0, dir="output")
    x = Output("x")
    moment = sut.write(Input("cmd"), 1)
    time.sleep(0.2)
    ammio.set("x", 1)
    assert sut.check_until(x == 1, timeout=0.1)  # counted from the call
    assert not sut.check_until(x == 1, timeout=0.1, since=moment)
    late = re.search(r"too late: first seen after (\S+)s", sut.failures[0].message)
    assert 0.15 < float(late[1]) < 0.5
    assert "(timeout 0.1s since cmd = 1)" in sut.failures[0].message
    assert sut.check_until(x == 1, timeout=5, since=moment)
    assert sut.check_at(x == 1, at=0.3, tolerance=0.2, since=moment)
    assert not sut.check_at(x == 1, at=0.05, tolerance=0.05, since=moment)
    assert "too late" in sut.failures[1].message
    for bad in (0.5, True):
        with pytest.raises(TypeError, match="since must be"):
            sut.check_until(x == 1, timeout=1, since=bad)


def test_require(ammio, sut):
    ammio.set("x", 0)
    x = Input("x")
    sut.require(x == 0)
    ammio.set_later(0.1, "x", 1)
    sut.require(x == 1, timeout=1.0)
    assert sut.passed == 0 and sut.failures == []
    assert sut.lines[0] == "MET    x = 0  [== 0]"
    with pytest.raises(PreconditionFailed):
        sut.require(x == 5)  # REQUIRE-LINE
    assert "REQUIRE-LINE" in sut.failures[0].source


def test_signal_direction_must_match(ammio, sut):
    ammio.define("out", 0, dir="output")
    with pytest.raises(AmmioError, match="declared as Input but ammio lists it as output"):
        sut.read(Input("out"))


def test_strings_and_results_are_refused_with_a_hint(ammio, sut):
    ammio.set("x", 1)
    with pytest.raises(TypeError, match="declare it as Input"):
        sut.write("x", 1)
    for wrong in ("x", True, Input("x")):
        with pytest.raises(TypeError, match="expected a condition"):
            sut.check(wrong)


@pytest.mark.parametrize("check", [
    lambda sut, cond, t: sut.check_until(cond, timeout=0.3, since=t),
    lambda sut, cond, t: sut.check_at(cond, at=0.1, tolerance=0.2, since=t),
], ids=["check_until", "check_at"])
def test_already_true_before_the_stimulus_is_not_its_effect(ammio, sut, check):
    ammio.define("cmd", 0)
    ammio.define("x", 1, dir="output")
    x = Output("x")
    sut.read(x)
    moment = sut.write(Input("cmd"), 1)
    assert not check(sut, x == 1, moment)
    assert "already true before cmd = 1 (last seen: 1)" in sut.failures[0].message

    # seen false after the stimulus: a real transition
    ammio.set("x", 0)
    ammio.set_later(0.05, "x", 1)
    assert check(sut, x == 1, sut.write(Input("cmd"), 1))
    # proven false before the stimulus
    ammio.set("x", 0)
    sut.require(x == 0)
    moment = sut.write(Input("cmd"), 1)
    ammio.set("x", 1)
    assert check(sut, x == 1, moment)
    assert len(sut.failures) == 1


def test_snapshot_is_the_starting_point(ammio, sut):
    ammio.define("cmd", 0)
    ammio.define("x", 1, dir="output")
    sut._snapshot()
    assert not sut.check_until(Output("x") == 1, timeout=0.1, since=sut.write(Input("cmd"), 1))


# --- sut: holding -----------------------------------------------------------------


@pytest.fixture
def lamp(ammio):
    ammio.define("lamp", 1, dir="output")
    ammio.define("x", 0)
    return Output("lamp")


def test_holding_passes(ammio, sut, lamp):
    ammio.set_later(0.1, "x", 1)
    with sut.holding(lamp == 1):
        assert sut.check_until(Input("x") == 1, timeout=1.0)
        sut.wait(0.1)
    assert sut.passed == 2 and sut.failures == []
    found = re.search(r"lamp = 1  \[== 1\]  held for (\S+)s \((\d+) samples, \d+ SUT updates, max gap", sut.lines[-1])
    assert float(found[1]) > 0.15 and int(found[2]) > 5


@pytest.mark.parametrize("step", [
    lambda sut: sut.check_until(Input("x") == 1, timeout=0.3),
    lambda sut: sut.check_stable(Input("x") == 0, duration=0.3),
    lambda sut: sut.check_at(Input("x") == 1, at=0.3),
    lambda sut: sut.wait(0.3),
], ids=["check_until", "check_stable", "check_at", "wait"])
def test_holding_catches_a_glitch_during_any_step(ammio, sut, lamp, step):
    ammio.set_later(0.1, "lamp", 0)
    ammio.set_later(0.2, "lamp", 1)  # true again at the end of the block
    with sut.holding(lamp == 1):
        step(sut)  # STEP-LINE
    (failure,) = [f for f in sut.failures if f.message.startswith("holding: ")]
    broke = re.search(r"lamp = 0  \[== 1\]  broke after (\S+)s", failure.message)
    assert 0.05 < float(broke[1]) < 0.2  # a range: the Windows clock can have 15 ms steps


def test_holding_is_checked_at_both_ends(ammio, sut, lamp):
    with sut.holding(lamp == 0):
        pass
    with sut.holding(lamp == 1):
        ammio.set("lamp", 0)
    assert [f.message.split("  broke")[0] for f in sut.failures] == [
        "holding: lamp = 1  [== 0]", "holding: lamp = 0  [== 1]"]
    assert "with sut.holding" in sut.failures[0].source


def test_holding_gives_no_pass_when_the_test_stops(ammio, sut, lamp):
    with pytest.raises(PreconditionFailed):
        with sut.holding(lamp == 1):
            sut.require(Input("x") == 5)
    assert sut.passed == 0
    assert "no verdict" in sut.lines[-1]
    sut.wait(0)
    assert sut._held == []


def test_nested_holding(ammio, sut, lamp):
    ammio.set_later(0.05, "x", 1)
    with sut.holding(lamp == 1), sut.holding(Input("x") == 0):
        sut.wait(0.15)
    assert sut.passed == 1 and len(sut.failures) == 1


def test_bool_variables(ammio, sut):
    ammio.define("locked", False, type="bool")
    locked = Input("locked")
    sut.write(locked, True)
    assert sut.read(locked) is True
    assert sut.check(locked == 1) and sut.check(locked == True)  # noqa: E712
    sut.write(locked, 0)
    assert sut.lines[0] == "WRITE  locked = True"
    assert sut.lines[-1] == "WRITE  locked = 0  (stored as bool False)"
