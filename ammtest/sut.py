"""Sut: the single object every test receives. Drive inputs, check outputs."""

import difflib
import linecache
import math
import os
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .client import AmmioClient, AmmioError, StaleValueError, Value
from .signals import Condition, Input, Output, Signal

POLL_INTERVAL = 0.01  # seconds between samples in timed checks
DEFAULT_MAX_AGE = 1.0  # seconds; older SUT outputs are stale (ammio interfaces refresh every 100 ms by default)
_PKG_DIR = os.path.dirname(os.path.abspath(__file__))

# ammio stores a written value with a plain C cast: out-of-range integers wrap
# and decimals are truncated without any error. Refuse those writes instead.
INT_RANGES = {
    "uint8": (0, 2**8 - 1),
    "int8": (-(2**7), 2**7 - 1),
    "uint16": (0, 2**16 - 1),
    "int16": (-(2**15), 2**15 - 1),
    "uint32": (0, 2**32 - 1),
    "int32": (-(2**31), 2**31 - 1),
}


def stored_value(var_id: str, vtype: str | None, value: Value) -> Value:
    """The value ammio will actually hold after writing `value` to a `vtype` variable.

    Raises ValueError for writes ammio would silently corrupt.
    """
    if isinstance(value, bool):
        value = int(value)
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"cannot write {value!r} to {var_id!r}: a finite number is required")
    if vtype == "bool":
        if value not in (0, 1):
            raise ValueError(f"cannot write {value!r} to {var_id!r}: a bool only holds True or False")
        return bool(value)
    if vtype in INT_RANGES:
        low, high = INT_RANGES[vtype]
        if value != int(value):
            raise ValueError(f"cannot write {value!r} to {var_id!r}: {vtype} only holds whole numbers")
        if not low <= value <= high:
            raise ValueError(f"cannot write {value!r} to {var_id!r}: {vtype} range is [{low}, {high}]")
        return int(value)
    if vtype == "float32":
        try:
            return struct.unpack("<f", struct.pack("<f", value))[0]
        except OverflowError:
            raise ValueError(f"cannot write {value!r} to {var_id!r}: out of float32 range") from None
    return value


Log = Callable[..., None]


@dataclass(frozen=True)
class Failure:
    message: str
    file: str
    line: int
    source: str


def value_age(stamp: int | None) -> float | None:
    """Seconds since ammio last updated a value (ammio's clock vs this computer's clock)."""
    return None if not stamp else time.time() - stamp / 1e9


def check_fresh(var_id: str, stamp: int | None, max_age: float) -> None:
    """Raise StaleValueError unless ammio updated `var_id` within the last `max_age` seconds."""
    if stamp is None:
        raise StaleValueError(f"ammio reported no timestamp for {var_id!r}; freshness cannot be verified")
    if stamp == 0:
        raise StaleValueError(f"{var_id!r} has never been received from the SUT")
    age = value_age(stamp)
    if age > max_age:
        raise StaleValueError(f"{var_id!r} is stale: last received from the SUT {age:.3f}s ago (max age {max_age}s)")
    if age < -max_age:
        raise StaleValueError(
            f"{var_id!r} has a timestamp {-age:.3f}s in the future: "
            "ammio's clock and this computer's clock are not synchronized"
        )


def _print_log(text: str, style: str = "") -> None:
    print(text)


def require_nonneg(**values: float) -> None:
    """NaN is refused too: every comparison with it is false, so a limit of NaN never triggers."""
    for name, value in values.items():
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")


@dataclass(frozen=True)
class Moment:
    """When something was done to the SUT: returned by `write`, used as `since=` in timed checks."""

    time: float  # time.monotonic()
    what: str
    before: dict[str, Value] = field(default_factory=dict, repr=False)  # last value seen of each signal by then


class _Span:
    """What "held for the whole time" rests on: between samples, and between SUT updates, nothing is known."""

    def __init__(self, signal: Signal):
        self._output = isinstance(signal, Output)
        self._start = self._last = time.monotonic()
        self._samples, self._gap, self._stamps = 0, 0.0, set()

    def add(self, at: float, stamp: int | None) -> None:
        """Count a sample taken at monotonic time `at`."""
        self._samples += 1
        self._gap, self._last = max(self._gap, at - self._last), at
        self._stamps.add(stamp)

    def elapsed(self) -> float:
        return self._last - self._start

    def __str__(self) -> str:
        updates = f", {len(self._stamps) - 1} SUT updates" if self._output else ""
        return f"({self._samples} samples{updates}, max gap {self._gap:.3f}s)"


class _Holding:
    """`with sut.holding(condition):` see Sut.holding."""

    def __init__(self, sut: "Sut", condition: Condition):
        self._sut = sut
        self._condition = condition

    def __enter__(self) -> None:
        self._signal = _signal_of(self._condition)
        self._sut._info(self._signal)
        self._sut._log(f"HOLD   {self._signal.name}  [{self._condition}]  from here")
        self._span = _Span(self._signal)
        self._sut._held.append(self)
        self.sample()

    def sample(self) -> None:
        """One more sample; the first one that does not hold is the failure, and ends the monitoring."""
        at = time.monotonic()
        value, stamp = self._sut._sample(self._signal)
        self._span.add(at, stamp)
        self._seen = _seen(self._condition, value)
        if not self._condition.holds(value):
            self._sut._held.remove(self)
            self._sut._verdict("holding", False, f"{self._seen}  broke after {self._span.elapsed():.3f}s")

    def __exit__(self, exc_type, *_) -> None:
        if self not in self._sut._held:
            return  # already failed
        if exc_type is None:
            self.sample()
        if self in self._sut._held:
            self._sut._held.remove(self)
            if exc_type is None:
                self._sut._verdict("holding", True, f"{self._seen}  held for {self._span.elapsed():.3f}s {self._span}")
            else:
                self._sut._log(f"NOTE   {self._signal.name}  [{self._condition}]  no verdict: the test stopped")


class PreconditionFailed(Exception):
    """A `sut.require` was not met: the test stops. The failure is already recorded."""


class Sut:
    """Handle on the System Under Test, passed to every test function.

    - Every call is logged with a timestamp in the test report.
    - Checks are soft: a failed check is recorded and the test goes on; the
      test FAILs at the end if any check failed. `require` stops the test.
    - A condition compares a declared signal: `brake_status == 1`,
      `pressure.between(80, 120)`.
    - Time limits count from the call, or from a stimulus with `since=`.
    - Timed checks sample every `interval` seconds; measured times have that
      resolution plus one ammio round trip.
    - Every read of a SUT output is checked for freshness: if ammio has not
      received it from the SUT within `max_age` seconds, the read raises
      StaleValueError (the test is an ERROR). `max_age=0` disables the check.
    """

    def __init__(self, client: AmmioClient, log: Log = _print_log, max_age: float = DEFAULT_MAX_AGE):
        require_nonneg(max_age=max_age)
        self._client = client
        self._log = log
        self.max_age = max_age
        self._vars: dict[str, dict] = {}  # ammio's variable table, fetched on first use
        self._last: dict[str, Value] = {}  # last value seen of each signal
        self._held: list[_Holding] = []  # conditions being monitored by `with sut.holding(...)`
        self.failures: list[Failure] = []
        self.passed = 0

    # --- I/O -------------------------------------------------------------

    def write(self, signal: Input, value: Value) -> Moment:
        """Force `signal` to `value`. Returns the moment, to time checks from it.

        Refused (ERROR) if `signal` is a SUT output, or if the variable's type
        cannot hold `value` exactly (ammio would wrap or truncate it silently).
        """
        info = self._info(signal)
        if not isinstance(signal, Input):
            raise AmmioError(f"cannot write {signal.name!r}: it is a SUT output (read-only)")
        stored = stored_value(signal.name, info.get("type"), value)
        # Taken before sending, so a measured time never flatters the SUT.
        moment = Moment(time.monotonic(), f"{signal.name} = {value!r}", dict(self._last))
        self._client.write(signal.name, value)
        note = "" if repr(stored) == repr(value) else f"  (stored as {info.get('type')} {stored!r})"
        self._log(f"WRITE  {moment.what}{note}")
        self._sample_held()
        return moment

    def read(self, signal: Signal) -> Value:
        """Read `signal` and log it (no verdict)."""
        value, _ = self._sample(signal)
        self._log(f"READ   {signal.name} = {value!r}")
        return value

    def wait(self, seconds: float) -> None:
        """Sleep for `seconds`."""
        require_nonneg(seconds=seconds)
        self._log(f"WAIT   {seconds}s")
        end = time.monotonic() + seconds
        while self._held and (left := end - time.monotonic()) > 0:
            self._pause(min(POLL_INTERVAL, left))
        time.sleep(max(0.0, end - time.monotonic()))

    def log(self, message: str) -> None:
        """Add a note to the report (test step, rationale, ...)."""
        self._log(f"NOTE   {message}")

    # --- checks ----------------------------------------------------------

    def require(self, condition: Condition, timeout: float = 0.0, interval: float = POLL_INTERVAL) -> None:
        """Precondition: `condition` holds now, or within `timeout` seconds. If not, the test stops (FAIL).

        It does not count as a check: a test that only has preconditions verified nothing.
        """
        ok, detail = self._wait_for(condition, timeout, None, interval)
        if not ok:
            self._fail("require", detail)
            raise PreconditionFailed(detail)
        self._log(f"MET    {detail}")

    def check(self, condition: Condition) -> bool:
        """`condition` holds right now."""
        signal = _signal_of(condition)
        value, _ = self._sample(signal)
        return self._verdict("check", condition.holds(value), _seen(condition, value))

    def check_until(self, condition: Condition, timeout: float, since: Moment | None = None,
                    interval: float = POLL_INTERVAL) -> bool:
        """`condition` holds at some point within `timeout` seconds.

        With `since`, it must become true after that stimulus: it fails if it
        was already true when the stimulus was sent.
        """
        return self._verdict("check_until", *self._wait_for(condition, timeout, since, interval))

    def check_stable(self, condition: Condition, duration: float, interval: float = POLL_INTERVAL) -> bool:
        """`condition` holds continuously for `duration` seconds from now."""
        require_nonneg(duration=duration, interval=interval)
        signal = _signal_of(condition)
        self._info(signal)  # fetch the variable table before the clock starts
        span = _Span(signal)
        while True:
            at = time.monotonic()  # taken before the read: last sample is at/after `duration`
            value, stamp = self._sample(signal)
            span.add(at, stamp)
            elapsed = span.elapsed()
            if not condition.holds(value):
                return self._verdict(
                    "check_stable", False,
                    f"{_seen(condition, value)}  broke after {elapsed:.3f}s (required {duration}s)",
                )
            if elapsed >= duration:
                return self._verdict(
                    "check_stable", True, f"{_seen(condition, value)}  held for {duration}s {span}")
            self._pause(min(interval, duration - elapsed))

    def holding(self, condition: Condition) -> _Holding:
        """Check that `condition` holds during everything inside a `with` block.

            with sut.holding(warning_lamp == 1):
                request = sut.write(brake_request, 1)
                sut.check_until(brake_status == 1, timeout=0.5, since=request)

        It is sampled between the samples of the checks and waits in the block,
        and at its start and end. The report gives the largest gap.
        """
        return _Holding(self, condition)

    def check_at(self, condition: Condition, at: float, tolerance: float = 0.1, since: Moment | None = None,
                 interval: float = POLL_INTERVAL) -> bool:
        """`condition` starts to hold at `at` +- `tolerance` seconds.

        Without `since`, already holding at the first sample counts as starting
        at that moment. With `since`, it fails if it was already true when the
        stimulus was sent.
        """
        require_nonneg(at=at, tolerance=tolerance, interval=interval)
        signal = _signal_of(condition)
        self._info(signal)
        start, origin = _origin(since)
        window = f"expected {at}s +- {tolerance}s{origin}"
        already = _already_true(condition, since)
        while True:
            value, _ = self._sample(signal)
            elapsed = time.monotonic() - start
            seen = _seen(condition, value)
            if condition.holds(value):
                if already:
                    return self._verdict("check_at", False, f"{seen}  {already}")
                if elapsed < at - tolerance:
                    return self._verdict("check_at", False, f"{seen}  too early: {elapsed:.3f}s ({window})")
                if elapsed <= at + tolerance:
                    return self._verdict("check_at", True, f"{seen}  at {elapsed:.3f}s ({window})")
                return self._verdict("check_at", False, f"{seen}  too late: first seen at {elapsed:.3f}s ({window})")
            if elapsed >= at + tolerance:
                return self._verdict(
                    "check_at", False, f"{seen}  no transition by {at + tolerance:.3f}s ({window})")
            already = None  # seen false after the stimulus
            self._pause(min(interval, at + tolerance - elapsed))

    # --- internals -------------------------------------------------------

    def _wait_for(self, condition: Condition, timeout: float, since: Moment | None,
                  interval: float) -> tuple[bool, str]:
        """Sample until `condition` holds or `timeout` expires: (held in time, description)."""
        require_nonneg(timeout=timeout, interval=interval)
        signal = _signal_of(condition)
        self._info(signal)  # fetch the variable table before the clock starts
        start, origin = _origin(since)
        already = _already_true(condition, since)
        while True:
            value, _ = self._sample(signal)
            elapsed = time.monotonic() - start
            seen = _seen(condition, value)
            if condition.holds(value):
                if already:
                    return False, f"{seen}  {already}"
                if not timeout:
                    return True, seen
                if elapsed <= timeout:
                    return True, f"{seen}  after {elapsed:.3f}s (timeout {timeout}s{origin})"
                return False, f"{seen}  too late: first seen after {elapsed:.3f}s (timeout {timeout}s{origin})"
            if elapsed >= timeout:
                return False, f"{seen}  not reached within {timeout}s{origin}" if timeout else seen
            already = None  # seen false after the stimulus
            self._pause(min(interval, timeout - elapsed))

    def _pause(self, seconds: float) -> None:
        """Sleep between samples, using the time to sample the `holding` conditions."""
        end = time.monotonic() + seconds
        self._sample_held()
        time.sleep(max(0.0, end - time.monotonic()))

    def _sample_held(self) -> None:
        for held in list(self._held):
            held.sample()

    def _info(self, signal: Signal) -> dict:
        """ammio's description of `signal`; a wrong name or direction is refused."""
        if not isinstance(signal, Signal):
            raise TypeError(f"expected a declared signal, got {signal!r}: declare it as Input(name) or Output(name)")
        if signal.name not in self._vars:  # first use, or the table changed: refresh once
            self._vars = {v["var_id"]: v for v in self._client.list_vars()}
        problem = signal_problem(signal, self._vars)
        if problem:
            raise AmmioError(problem)
        return self._vars[signal.name]

    def _sample(self, signal: Signal) -> tuple[Value, int | None]:
        """(value, timestamp), refused if stale."""
        self._info(signal)
        value, stamp = self._client.read_sample(signal.name)
        if self.max_age and isinstance(signal, Output):
            check_fresh(signal.name, stamp, self.max_age)
        self._last[signal.name] = value
        return value, stamp

    def _snapshot(self) -> list[tuple[str, str, str, str, str]]:
        """(var_id, type, dir, value, freshness) for every variable, sorted by name.

        Never raises for stale values: unused stale outputs must not fail a test.
        Reads are sequential, not one atomic snapshot.
        """
        self._vars = {v["var_id"]: v for v in self._client.list_vars()}
        rows = []
        for var_id, info in sorted(self._vars.items()):
            value, stamp = self._client.read_sample(var_id)
            self._last[var_id] = value
            freshness = ""
            if info.get("dir") == "output":
                age = value_age(stamp)
                if stamp is None:
                    freshness = "no timestamp"
                elif age is None:
                    freshness = "NEVER RECEIVED"
                elif self.max_age and abs(age) > self.max_age:
                    freshness = f"STALE (age {age:.3f}s)"
                else:
                    freshness = f"age {age:.3f}s"
            rows.append((var_id, str(info.get("type", "")), str(info.get("dir", "")), repr(value), freshness))
        return rows

    def _verdict(self, kind: str, ok: bool, detail: str) -> bool:
        if ok:
            self.passed += 1
            self._log(f"PASS   {detail}", "pass")
        else:
            self._fail(kind, detail)
        return ok

    def _fail(self, kind: str, detail: str) -> None:
        self._log(f"FAIL   {detail}", "fail")
        self.failures.append(Failure(f"{kind}: {detail}", *_caller()))


def signal_problem(signal: Signal, variables: dict[str, dict]) -> str | None:
    """Why `signal` does not match ammio's variable table, if it does not."""
    info = variables.get(signal.name)
    if info is None:
        close = difflib.get_close_matches(signal.name, list(variables), n=1)
        return f"unknown variable {signal.name!r}" + (f" (did you mean {close[0]!r}?)" if close else "")
    if (info.get("dir") == "output") != isinstance(signal, Output):
        return f"{signal.name!r} is declared as {type(signal).__name__} but ammio lists it as {info.get('dir')}"
    return None


def _signal_of(condition: Condition) -> Signal:
    if not isinstance(condition, Condition):
        raise TypeError(f"expected a condition on a declared signal, such as brake_status == 1, got {condition!r}")
    condition.used = True
    return condition.signal


def _seen(condition: Condition, value: Value) -> str:
    return f"{condition.signal.name} = {value!r}  [{condition}]"


def _already_true(condition: Condition, since: Moment | None) -> str | None:
    """Why the stimulus cannot be shown to have caused `condition`, if it was already true by then."""
    name = condition.signal.name
    if since is None or name not in since.before or not condition.holds(since.before[name]):
        return None
    return (f"already true before {since.what} (last seen: {since.before[name]!r}), so not shown to be its effect; "
            "sut.require the opposite before the stimulus")


def _origin(since: Moment | None) -> tuple[float, str]:
    """(start of the clock, how the report describes it)."""
    if since is None:
        return time.monotonic(), ""
    if not isinstance(since, Moment):
        raise TypeError(f"since must be what sut.write(...) returned, got {since!r}")
    return since.time, f" since {since.what}"


def _caller() -> tuple[str, int, str]:
    """Location of the first frame outside ammtest: the line that called the check."""
    frame = sys._getframe(1)
    while frame is not None and os.path.dirname(os.path.abspath(frame.f_code.co_filename)) == _PKG_DIR:
        frame = frame.f_back
    if frame is None:
        return "?", 0, ""
    filename, line = frame.f_code.co_filename, frame.f_lineno
    try:
        shown = os.path.relpath(filename)
    except ValueError:  # other drive on Windows
        shown = filename
    return shown, line, linecache.getline(filename, line).strip()
