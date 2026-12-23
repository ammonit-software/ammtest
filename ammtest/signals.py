"""Signals: the SUT variables a test uses, declared once and compared like values.

    brake_request = Input("brake_request")      # driven by the test
    brake_status = Output("brake_status")       # produced by the SUT

    sut.check(brake_status == 1)

Comparing a signal does not read it: it builds a Condition, which `sut` then
evaluates and describes in the report. A Condition has no truth value, so
`assert brake_status == 1` is an error instead of a check that always passes.
"""

from collections.abc import Callable
from typing import Any

declared: list["Signal"] = []  # every signal created, so a run can check them all before it starts
built: list["Condition"] = []  # every condition created, so a run can notice one that was never checked


class Condition:
    """What a signal must satisfy, plus the text that describes it in reports."""

    __slots__ = ("signal", "used", "_fn", "_text")

    def __init__(self, signal: "Signal", fn: Callable[[Any], Any], text: str):
        self.signal = signal
        self.used = False  # set when `sut` evaluates it
        self._fn = fn
        self._text = text
        built.append(self)

    def holds(self, value: Any) -> bool:
        return bool(self._fn(value))

    def __str__(self) -> str:
        return self._text

    def __repr__(self) -> str:
        return f"<condition {self.signal.name} {self._text}>"

    def __bool__(self) -> bool:
        raise TypeError(
            f"'{self.signal.name} {self._text}' is a condition, not a result: pass it to sut.check(...). "
            "It cannot be used with assert, if, and, or, not, or a chained comparison (use .between(low, high))"
        )


class Signal:
    """A variable of the SUT. Declare an Input or an Output."""

    __slots__ = ("name",)
    __hash__ = None  # == builds a Condition, so signals cannot be dict keys

    def __init__(self, name: str):
        if type(self) is Signal:
            raise TypeError("declare an Input or an Output, not a Signal")
        if not isinstance(name, str) or not name:
            raise TypeError(f"a signal needs the name of its ammio variable, got {name!r}")
        self.name = name
        declared.append(self)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"

    def _compare(self, symbol: str, x: Any, fn: Callable[[Any], Any]) -> Condition:
        _require_number(x)
        return Condition(self, fn, f"{symbol} {x!r}")

    def __eq__(self, x: Any) -> Condition:  # type: ignore[override]
        return self._compare("==", x, lambda v: v == x)

    def __ne__(self, x: Any) -> Condition:  # type: ignore[override]
        return self._compare("!=", x, lambda v: v != x)

    def __lt__(self, x: Any) -> Condition:
        return self._compare("<", x, lambda v: v < x)

    def __le__(self, x: Any) -> Condition:
        return self._compare("<=", x, lambda v: v <= x)

    def __gt__(self, x: Any) -> Condition:
        return self._compare(">", x, lambda v: v > x)

    def __ge__(self, x: Any) -> Condition:
        return self._compare(">=", x, lambda v: v >= x)

    def between(self, low: float, high: float) -> Condition:
        """low <= value <= high (both bounds included)."""
        _require_number(low)
        _require_number(high)
        if low > high:
            raise ValueError(f"between: low ({low!r}) is greater than high ({high!r})")
        return Condition(self, lambda v: low <= v <= high, f"in [{low!r}, {high!r}]")

    def approx(self, x: float, tol: float) -> Condition:
        """|value - x| <= tol."""
        _require_number(x)
        _require_number(tol)
        if tol < 0:
            raise ValueError(f"approx: tol must be >= 0, got {tol!r}")
        return Condition(self, lambda v: abs(v - x) <= tol, f"== {x!r} +- {tol!r}")

    def satisfies(self, fn: Callable[[Any], Any], text: str) -> Condition:
        """Any other condition, with its description: mode.satisfies(lambda v: v in (2, 3), "is 2 or 3")."""
        return Condition(self, fn, text)


class Input(Signal):
    """A variable the test drives: it can be written, and read back."""

    __slots__ = ()


class Output(Signal):
    """A variable the SUT produces: it can only be read."""

    __slots__ = ()


def _require_number(x: Any) -> None:
    if not isinstance(x, (int, float)) or x != x:  # NaN: every comparison with it is false, except !=
        raise TypeError(f"a signal can only be compared with a number, got {x!r}")
