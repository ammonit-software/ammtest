"""Execution: run every collected test, keep the SUT in safe state, write the evidence.

Exit codes: 0 all tests passed, 1 a test failed or errored, 2 the run could not
be completed (collection error, no tests, ammio unreachable or lost, safe state
failed, Ctrl+C).
"""

import inspect
import io
import os
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import evidence
from .client import AmmioClient, AmmioConnectionError, AmmioError
from .discovery import Case, CollectionError, SafeState, discover
from .evidence import Logger, Out, Outcome, Term, format_exception, last_line
from .signals import built, declared
from .sut import DEFAULT_MAX_AGE, PreconditionFailed, Sut, require_nonneg, signal_problem

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
_INTERRUPTED = "interrupted by user"


def _call(func: Callable, sut: Sut) -> None:
    """Call a test or safe_state function, making sure its body really ran."""
    result = func(sut)
    if inspect.iscoroutine(result) or inspect.isgenerator(result) or inspect.isasyncgen(result):
        if not inspect.isasyncgen(result):
            result.close()
        raise TypeError(f"{func.__name__} did not run: it must be a plain function, without async or yield")


def _apply_safe_state(safe_state: SafeState, client: AmmioClient, log: Logger, max_age: float) -> str | None:
    """Run safe_state(sut). Returns None on success, else what went wrong."""
    log.restart()
    sut = Sut(client, log, max_age)
    try:
        _call(safe_state.func, sut)
    except PreconditionFailed:
        pass  # recorded in sut.failures
    except KeyboardInterrupt:
        return _INTERRUPTED
    except BaseException as e:  # also sys.exit()
        return format_exception(e)
    if sut.failures:
        return f"{len(sut.failures)} check(s) failed: " + "; ".join(f.message for f in sut.failures)
    return None


def _execute(outcome: Outcome, client: AmmioClient, sut: Sut, out: Out, log: Logger) -> None:
    """Safe state, initial snapshot and the test itself; what happened is stored in `outcome`."""
    case = outcome.case
    if case.safe_state:
        out.section("SAFE STATE")
        problem = _apply_safe_state(case.safe_state, client, log, sut.max_age)
        if problem == _INTERRUPTED:  # the safe state itself is fine: it is applied at the end of the run
            outcome.status, outcome.error = "ERROR", "interrupted by user during the safe state, test not run"
            outcome.abort = _INTERRUPTED
            return
        if problem:
            outcome.status, outcome.error = "ERROR", f"safe state failed, test not run:\n{problem}"
            outcome.abort = f"safe state failed before {case.id}: {last_line(problem)}"
            outcome.unsafe = "safe state failed"
            return

    try:
        evidence.write_snapshot(out, sut._snapshot())
        out.section("LOG")
        log.restart()
        built.clear()
        t0 = time.monotonic()
        try:
            _call(case.func, sut)
        finally:
            outcome.duration = time.monotonic() - t0
        unused = [f"{c.signal.name} {c}" for c in built if not c.used]
        if sut.failures:
            outcome.status = "FAIL"
        elif unused:
            outcome.status = "ERROR"
            outcome.error = f"condition written but never checked (missing sut.check?): {', '.join(unused)}"
        elif not sut.passed:
            outcome.status = "ERROR"
            outcome.error = "the test made no checks, so it verified nothing (a plain assert leaves no evidence)"
    except PreconditionFailed:  # recorded in sut.failures
        outcome.status = "FAIL"
    except AssertionError as e:
        outcome.status, outcome.error = "FAIL", format_exception(e)
    except AmmioConnectionError as e:
        outcome.status, outcome.error = "ERROR", format_exception(e)
        outcome.abort, outcome.unsafe = f"connection to ammio lost: {e}", "connection lost"
    except KeyboardInterrupt:
        outcome.status, outcome.error = "ERROR", _INTERRUPTED
        outcome.abort = _INTERRUPTED
    except BaseException as e:  # also sys.exit(): it must not end the run, let alone with exit code 0
        outcome.status, outcome.error = "ERROR", format_exception(e)


def _run_one(case: Case, client: AmmioClient, run_dir: Path, ctx: dict, git: dict[Path, dict | None],
             term: Term, verbose: bool) -> Outcome:
    outcome = Outcome(case, datetime.now(), case.rel.parent / f"{case.rel.stem}.{case.func.__name__}.txt")
    report = run_dir / outcome.report
    report.parent.mkdir(parents=True, exist_ok=True)
    if not verbose:
        term.write(f"{case.id} ... ", end="")

    with report.open("w", encoding="utf-8") as f:
        out = Out(f, term if verbose else None)
        evidence.write_test_header(out, case, git, ctx, outcome.started)
        log = Logger(out)
        sut = Sut(client, log, ctx["max_value_age_s"])
        _execute(outcome, client, sut, out, log)
        outcome.checks_passed, outcome.failures = sut.passed, sut.failures
        evidence.write_test_result(out, outcome)

    if not verbose:
        evidence.print_test_result(term, outcome)
    return outcome


def _final_safe_state(safe_state: SafeState, client: AmmioClient, run_dir: Path, ctx: dict,
                      git: dict[Path, dict | None], term: Term, verbose: bool) -> str:
    """Leave the SUT in safe state at the end of the run; logged to safe_state.txt."""
    if not verbose:
        term.write("safe state (end of run) ... ", end="")
    with (run_dir / evidence.SAFE_STATE_REPORT).open("w", encoding="utf-8") as f:
        out = Out(f, term if verbose else None)
        evidence.write_safe_state_header(out, safe_state, git, ctx)
        out.section("LOG")
        problem = _apply_safe_state(safe_state, client, Logger(out), ctx["max_value_age_s"])
        evidence.write_safe_state_result(out, problem)
    if not verbose:
        term.write("FAILED" if problem else "APPLIED", "ERROR" if problem else "PASS")
    return f"FAILED: {last_line(problem)}" if problem else "applied"


def _emergency_safe_state(safe_state: SafeState, client: AmmioClient, max_age: float, term: Term) -> None:
    """Safe state when the run itself breaks (e.g. disk full): logged to the terminal only."""
    term.write("\nrun interrupted, applying safe state", "ERROR")
    problem = _apply_safe_state(safe_state, client, Logger(Out(io.StringIO(), term)), max_age)
    term.write(f"safe state FAILED: {last_line(problem)}" if problem else "safe state APPLIED",
               "ERROR" if problem else "PASS")


def _new_run_dir(results: Path, now: datetime) -> Path:
    results.mkdir(parents=True, exist_ok=True)
    base = results / now.strftime("%Y-%m-%d_%H-%M-%S")
    candidate, n = base, 1
    while True:
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            n += 1
            candidate = base.with_name(f"{base.name}_{n}")


def run(path: str | Path, endpoint: str, results: str | Path = "results", verbose: bool = False,
        max_age: float = DEFAULT_MAX_AGE, sut_id: str | None = None) -> int:
    """Discover and run every test under `path`. Returns the process exit code.

    `sut_id` is free text identifying the SUT under test (version, build, serial number).
    """
    if sys.flags.optimize:
        raise CollectionError("python -O (PYTHONOPTIMIZE) removes the assert statements of the tests: run without it")
    try:
        require_nonneg(max_age=max_age)
    except ValueError as e:
        raise CollectionError(str(e)) from None
    cases = discover(path)
    signals = list(declared)
    if not cases:
        raise CollectionError(f"no @ammtest tests found in {path}")

    ctx = evidence.run_context(endpoint, max_age, sut_id)
    term = Term(sys.stdout.isatty() and "NO_COLOR" not in os.environ)
    git = {f: evidence.git_state(f) for f in set().union(*(c.files for c in cases))}
    started = datetime.now()
    outcomes: list[Outcome] = []
    final_safe_state = None

    with AmmioClient(endpoint) as client:
        variables = {v["var_id"]: v for v in client.list_vars()}
        if not variables:
            raise AmmioError(f"ammio at {endpoint} exposes no variables: is it fully initialized?")
        # Before the rig moves: every declared signal must exist, with the right direction.
        problems = sorted({p for p in (signal_problem(s, variables) for s in signals) if p})
        if problems:
            raise CollectionError(f"signals do not match ammio at {endpoint}:\n  " + "\n  ".join(problems))
        shown_dir = _new_run_dir(Path(results), started)
        run_dir = shown_dir.absolute()  # a test may change the working directory
        try:
            for case in cases:
                outcomes.append(_run_one(case, client, run_dir, ctx, git, term, verbose))
                if outcomes[-1].abort:
                    break
            last = outcomes[-1]
            if last.unsafe and case.safe_state:
                final_safe_state = f"NOT APPLIED: {last.unsafe}"
            elif case.safe_state:
                final_safe_state = _final_safe_state(case.safe_state, client, run_dir, ctx, git, term, verbose)
        except BaseException:  # not a test error: evidence not writable, or Ctrl+C outside a test
            if case.safe_state:
                _emergency_safe_state(case.safe_state, client, max_age, term)
            raise

    not_run = cases[len(outcomes):]
    summary = evidence.build_summary(ctx, started, outcomes, not_run, last.abort, final_safe_state, git, run_dir)
    evidence.write_summary(run_dir, summary)
    evidence.print_summary(term, run_dir, shown_dir, summary)
    return {"PASS": EXIT_PASS, "FAIL": EXIT_FAIL, "ERROR": EXIT_ERROR}[summary["status"]]
