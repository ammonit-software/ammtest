"""Execution: run every collected test, keep the SUT in safe state, write the evidence.

Exit codes: 0 all tests passed, 1 a test failed or errored, 2 the run could not
be completed (collection error, no tests, ammio unreachable or lost, safe state
failed, Ctrl+C).
"""

import os
import sys
import time
from datetime import datetime
from pathlib import Path

from . import evidence
from .client import AmmioClient, AmmioConnectionError, AmmioError
from .discovery import Case, CollectionError, SafeState, discover
from .evidence import Logger, Out, Outcome, Term, format_exception, last_line
from .sut import DEFAULT_MAX_AGE, Sut

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2


def _apply_safe_state(safe_state: SafeState, client: AmmioClient, log: Logger, max_age: float) -> str | None:
    """Run safe_state(sut). Returns None on success, else what went wrong."""
    log.restart()
    sut = Sut(client, log, max_age)
    try:
        safe_state.func(sut)
    except KeyboardInterrupt:
        return "interrupted by user"
    except Exception as e:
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
        if problem:
            outcome.status, outcome.error = "ERROR", f"safe state failed, test not run:\n{problem}"
            outcome.abort = f"safe state failed before {case.id}: {last_line(problem)}"
            outcome.unsafe = "safe state failed"
            return

    try:
        evidence.write_snapshot(out, sut._snapshot())
        out.section("LOG")
        log.restart()
        t0 = time.monotonic()
        try:
            case.func(sut)
        finally:
            outcome.duration = time.monotonic() - t0
        if sut.failures:
            outcome.status = "FAIL"
    except AssertionError as e:
        outcome.status, outcome.error = "FAIL", format_exception(e)
    except AmmioConnectionError as e:
        outcome.status, outcome.error = "ERROR", format_exception(e)
        outcome.abort, outcome.unsafe = f"connection to ammio lost: {e}", "connection lost"
    except KeyboardInterrupt:
        outcome.status, outcome.error = "ERROR", "interrupted by user"
        outcome.abort = "interrupted by user"
    except Exception as e:
        outcome.status, outcome.error = "ERROR", format_exception(e)


def _run_one(case: Case, client: AmmioClient, run_dir: Path, ctx: dict, git: dict | None,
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
                      term: Term, verbose: bool) -> str:
    """Leave the SUT in safe state at the end of the run; logged to safe_state.txt."""
    if not verbose:
        term.write("safe state (end of run) ... ", end="")
    with (run_dir / "safe_state.txt").open("w", encoding="utf-8") as f:
        out = Out(f, term if verbose else None)
        evidence.write_safe_state_header(out, safe_state, ctx)
        out.section("LOG")
        problem = _apply_safe_state(safe_state, client, Logger(out), ctx["max_value_age_s"])
        evidence.write_safe_state_result(out, problem)
    if not verbose:
        term.write("FAILED" if problem else "APPLIED", "ERROR" if problem else "PASS")
    return f"FAILED: {last_line(problem)}" if problem else "applied"


def _new_run_dir(results: Path, now: datetime) -> Path:
    base = results / now.strftime("%Y-%m-%d_%H-%M-%S")
    candidate, n = base, 1
    while True:
        try:
            candidate.mkdir(parents=True)
            return candidate
        except FileExistsError:
            n += 1
            candidate = base.with_name(f"{base.name}_{n}")


def run(path: str | Path, endpoint: str, results: str | Path = "results", verbose: bool = False,
        max_age: float = DEFAULT_MAX_AGE) -> int:
    """Discover and run every test under `path`. Returns the process exit code."""
    cases = discover(path)
    if not cases:
        raise CollectionError(f"no @ammtest tests found in {path}")

    if not isinstance(max_age, (int, float)) or max_age < 0:
        raise CollectionError(f"max age must be a number of seconds >= 0, got {max_age!r}")
    ctx = evidence.run_context(endpoint, max_age)
    term = Term(sys.stdout.isatty() and "NO_COLOR" not in os.environ)
    files = {c.path for c in cases} | {c.safe_state.path for c in cases if c.safe_state}
    git = {f: evidence.git_state(f) for f in files}
    started = datetime.now()
    outcomes: list[Outcome] = []
    final_safe_state = None

    with AmmioClient(endpoint) as client:
        if not client.list_vars():
            raise AmmioError(f"ammio at {endpoint} exposes no variables: is it fully initialized?")
        run_dir = _new_run_dir(Path(results), started)
        for case in cases:
            outcomes.append(_run_one(case, client, run_dir, ctx, git[case.path], term, verbose))
            if outcomes[-1].abort:
                break

        last = outcomes[-1]
        if last.unsafe and last.case.safe_state:
            final_safe_state = f"NOT APPLIED: {last.unsafe}"
        elif last.case.safe_state:
            final_safe_state = _final_safe_state(last.case.safe_state, client, run_dir, ctx, term, verbose)

    not_run = [c.id for c in cases[len(outcomes):]]
    summary = evidence.build_summary(ctx, started, outcomes, not_run, last.abort, final_safe_state, git, run_dir)
    evidence.write_summary(run_dir, summary)
    evidence.print_summary(term, run_dir, summary)
    return {"PASS": EXIT_PASS, "FAIL": EXIT_FAIL, "ERROR": EXIT_ERROR}[summary["status"]]
