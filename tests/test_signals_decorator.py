import pytest

from ammtest import Input, Output, Signal
from ammtest.decorator import META_ATTR, ammtest

x = Output("x")


@pytest.mark.parametrize(
    "cond, text, true, false",
    [
        (x == 1, "== 1", 1, 0),
        (x != 1, "!= 1", 0, 1),
        (x < 5, "< 5", 4, 5),
        (x <= 5, "<= 5", 5, 6),
        (x > 5, "> 5", 6, 5),
        (x >= 5, ">= 5", 5, 4),
        (5 > x, "< 5", 4, 5),  # Python swaps the operands
        (x == True, "== True", 1, 0),  # noqa: E712
        (x.between(1, 3), "in [1, 3]", 3, 4),
        (x.approx(3.3, tol=0.1), "== 3.3 +- 0.1", 3.39, 3.41),
        (x.satisfies(lambda v: v % 2 == 0, "is even"), "is even", 2, 3),
    ],
)
def test_conditions(cond, text, true, false):
    assert str(cond) == text and cond.signal is x
    assert cond.holds(true) is True
    assert cond.holds(false) is False


@pytest.mark.parametrize(
    "misuse",
    [
        lambda: bool(x == 1),  # assert x == 1
        lambda: 1 < x < 3,
        lambda: x > 1 and x < 3,
        lambda: not x == 1,
        lambda: x in [Output("y")],
    ],
    ids=["assert", "chained", "and", "not", "in"],
)
def test_a_condition_is_never_silently_true(misuse):
    with pytest.raises(TypeError):
        misuse()


@pytest.mark.parametrize(
    "bad",
    [lambda: x == Output("y"), lambda: x == "1", lambda: x != float("nan"), lambda: x.between("a", "b"),
     lambda: x.approx(1, tol=None), lambda: Signal("x"), lambda: Input(""), lambda: Input(3), lambda: {x: 1}],
)
def test_invalid_operands(bad):
    with pytest.raises(TypeError):
        bad()


def test_invalid_ranges():
    with pytest.raises(ValueError):
        x.between(3, 1)
    with pytest.raises(ValueError):
        x.approx(1.0, tol=-0.1)


def test_decorator_attaches_metadata():
    @ammtest(description="d", requirements={"REQ-1": "A", "REQ-2": ""})
    def t(sut):
        pass

    meta = getattr(t, META_ATTR)
    assert (meta.description, meta.requirements) == ("d", {"REQ-1": "A", "REQ-2": ""})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"requirements": [{"req": "REQ-1", "baseline": "A"}]},
        {"requirements": {"": "A"}},
        {"requirements": {"REQ-1": 1}},
        {"description": 1},
        {"version": "1.0"},  # removed: the file hash and git commit identify the test
    ],
)
def test_decorator_rejects_bad_metadata(kwargs):
    with pytest.raises(TypeError):
        ammtest(**kwargs)


def test_decorator_is_keyword_only():
    with pytest.raises(TypeError):
        ammtest("description")
