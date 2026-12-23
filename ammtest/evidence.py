"""Evidence: everything written to the results folder or shown on the terminal.

Report files, run summary, and the identification of what ran (hashes, git
state, environment). Nothing here talks to the SUT.
"""

import getpass
import hashlib
import json
import os
import platform
import socket
import subprocess
import time
import traceback
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import __version__
from .discovery import Case, SafeState
from .sut import Failure

RESULTS_FILE = "results.json"
SAFE_STATE_REPORT = "safe_state.txt"
_W = 80
_NO_SUT = "(not identified: use --sut)"
_SEP, _DASH = "=" * _W, "-" * _W
_PKG_DIR = Path(__file__).resolve().parent


@dataclass
class Outcome:
    """What happened to one executed test."""

    case: Case
    started: datetime
    report: Path  # relative to the run folder
    status: str = "PASS"  # PASS | FAIL | ERROR
    duration: float = 0.0
    checks_passed: int = 0
    failures: list[Failure] = field(default_factory=list)
    error: str | None = None
    abort: str | None = None  # why the run stops after this test
    unsafe: str | None = None  # why the safe state cannot be applied after this test


# --- environment ---------------------------------------------------------------


def run_context(endpoint: str, max_age: float, sut_id: str | None) -> dict:
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return {
        "ammtest": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "user": user,
        "host": socket.gethostname(),
        "endpoint": endpoint,
        "sut": sut_id or None,
        "max_value_age_s": max_age,
    }


def git_state(file: Path) -> dict | None:
    """{"commit": HEAD, "committed": file is tracked and identical to HEAD}, or None outside git."""
    def git(*args):
        return subprocess.run(["git", "-C", str(file.parent), *args], capture_output=True, text=True, timeout=10)

    try:
        head = git("rev-parse", "HEAD")
        if head.returncode != 0:
            return None
        tracked = git("ls-files", "--error-unmatch", "--", file.name).returncode == 0
        committed = tracked and git("diff", "--quiet", "HEAD", "--", file.name).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {"commit": head.stdout.strip(), "committed": committed}


def _git_text(state: dict | None) -> str:
    if state is None:
        return "(not under git)"
    return f"{state['commit']}  " + ("(committed)" if state["committed"] else "(UNCOMMITTED CHANGES)")


def shown(path: Path) -> str:
    try:
        return os.path.relpath(path)
    except ValueError:  # other drive on Windows
        return str(path)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- terminal and report files -------------------------------------------------


class _C:
    RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
    GREEN, RED, YELLOW = "\033[92m", "\033[91m", "\033[93m"


_STYLES = {
    "pass": _C.GREEN,
    "fail": _C.RED,
    "warn": _C.YELLOW,
    "PASS": _C.GREEN + _C.BOLD,
    "FAIL": _C.RED + _C.BOLD,
    "ERROR": _C.YELLOW + _C.BOLD,
    "bold": _C.BOLD,
    "dim": _C.DIM,
}


class Term:
    def __init__(self, color: bool):
        self.color = color

    def write(self, text: str = "", style: str = "", end: str = "\n") -> None:
        if self.color and style:
            text = f"{_STYLES[style]}{text}{_C.RESET}"
        print(text, end=end, flush=True)


class Out:
    """One report file; every line can also be echoed live to the terminal (verbose)."""

    def __init__(self, file, echo: Term | None):
        self.file = file
        self.echo = echo

    def line(self, text: str = "", style: str = "") -> None:
        self.file.write(text + "\n")
        self.file.flush()
        if self.echo:
            self.echo.write(text, style)

    def lines(self, texts: Iterable[str], style: str = "") -> None:
        for text in texts:
            self.line(text, style)

    def section(self, title: str, style: str = "bold") -> None:
        self.line()
        self.line(f"--- {title} ---", style)
        self.line()


class Logger:
    """Timestamped log lines: wall clock + seconds since `restart()`."""

    def __init__(self, out: Out):
        self.out = out
        self.t0 = time.monotonic()

    def restart(self) -> None:
        self.t0 = time.monotonic()

    def __call__(self, text: str, style: str = "") -> None:
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        elapsed = f"+{time.monotonic() - self.t0:.3f}s"
        self.out.line(f"{stamp} {elapsed:>10}  {text}", style)


def _kv(label: str, value: object) -> str:
    return f"  {label + ':':<16}{value}"


def _req_lines(reqs: dict[str, str]) -> list[str]:
    if not reqs:
        return [_kv("Requirements", "(none)")]
    width = max(map(len, reqs))
    lines = [f"{req:<{width}}  [{baseline or '-'}]" for req, baseline in reqs.items()]
    return [_kv("Requirements", lines[0])] + [" " * 18 + line for line in lines[1:]]


def _ctx_lines(ctx: dict, started: datetime) -> list[str]:
    return [
        _kv("SUT", ctx["sut"] or _NO_SUT),
        _kv("Started", started.strftime("%Y-%m-%d %H:%M:%S")),
        _kv("Executed by", ctx["user"]),
        _kv("Host", ctx["host"]),
        _kv("Endpoint", ctx["endpoint"]),
        _kv("Max value age", _max_age_text(ctx["max_value_age_s"])),
        _kv("Tool", f"ammtest {ctx['ammtest']}, Python {ctx['python']}, {ctx['platform']}"),
    ]


def _max_age_text(max_age: float) -> str:
    return f"{max_age}s (older SUT outputs are an ERROR)" if max_age else "not checked"


def format_exception(e: BaseException) -> str:
    """Traceback showing only user code: ammtest's own frames are dropped."""
    top = traceback.TracebackException.from_exception(e)
    te, seen = top, set()
    while te is not None and id(te) not in seen:  # also the chained causes
        seen.add(id(te))
        frames = [f for f in te.stack if Path(f.filename).resolve().parent != _PKG_DIR]
        te.stack = traceback.StackSummary.from_list(frames)
        te = te.__cause__ or te.__context__
    return "".join(top.format()).rstrip()


def last_line(text: str) -> str:
    return text.strip().splitlines()[-1] if text.strip() else text


# --- reports -------------------------------------------------------------------


def _title(out: Out, title: str) -> None:
    out.line(_SEP, "dim")
    out.line(f"{title:^{_W}}".rstrip(), "bold")
    out.line(_SEP, "dim")


def _safe_state_lines(safe_state: SafeState | None) -> list[str]:
    if safe_state is None:
        return [_kv("Safe state", "(none)")]
    return [_kv("Safe state", shown(safe_state.path)), _kv("Safe state SHA", safe_state.sha256)]


def _helper_lines(helpers: dict[Path, str], git: dict[Path, dict | None]) -> list[str]:
    lines = []
    for path, sha256 in helpers.items():
        state = git[path]
        note = "not under git" if state is None else "committed" if state["committed"] else "UNCOMMITTED CHANGES"
        lines += [f"{shown(path)}  ({note})", f"  {sha256}"]
    if not lines:
        return [_kv("Helper files", "(none)")]
    return [_kv("Helper files", lines[0])] + [" " * 18 + line for line in lines[1:]]


def write_test_header(out: Out, case: Case, git: dict[Path, dict | None], ctx: dict, started: datetime) -> None:
    _title(out, "AMMTEST EXECUTION REPORT")
    out.lines([
        _kv("Test", case.id),
        _kv("Description", case.meta.description or "(none)"),
        *_req_lines(case.meta.requirements),
        _kv("File SHA-256", case.sha256),
        _kv("Git", _git_text(git[case.path])),
        *_safe_state_lines(case.safe_state),
        *_helper_lines(case.all_helpers, git),
    ])
    out.line(_DASH, "dim")
    out.lines(_ctx_lines(ctx, started))
    out.line(_SEP, "dim")


def write_snapshot(out: Out, snapshot: list[tuple[str, str, str, str, str]]) -> None:
    """The INITIAL STATE table: every variable, aligned; stale outputs stand out."""
    out.section("INITIAL STATE")
    widths = [max(map(len, column)) for column in zip(*snapshot)]
    for row in snapshot:
        cells = "  ".join(f"{cell:<{w}}" for cell, w in zip(row, widths))
        out.line(f"  {cells}".rstrip(), "warn" if row[4].startswith(("STALE", "NEVER")) else "")


def write_test_result(out: Out, outcome: Outcome) -> None:
    out.section("RESULT")
    out.line(_kv("Status", outcome.status), outcome.status)
    out.line(_kv("Duration", f"{outcome.duration:.3f}s"))
    out.line(_kv("Checks", f"{outcome.checks_passed} passed, {len(outcome.failures)} failed"))
    if outcome.failures:
        out.section("CHECK FAILURES", "fail")
        for i, fail in enumerate(outcome.failures, 1):
            out.line(f"  [{i}] {fail.message}", "fail")
            out.line(f"      {fail.file}:{fail.line}  {fail.source}", "fail")
    if outcome.error:
        out.section("EXCEPTION", "fail")
        out.lines(outcome.error.splitlines(), "fail")
    out.line(_SEP, "dim")
    out.line()


def print_test_result(term: Term, outcome: Outcome) -> None:
    """Compact terminal output: one line, plus the reasons if the test did not pass."""
    term.write(f"{outcome.status} ({outcome.duration:.3f}s)", outcome.status)
    for fail in outcome.failures:
        term.write(f"    {fail.message}", "fail")
        term.write(f"      {fail.file}:{fail.line}  {fail.source}", "dim")
    for line in (outcome.error or "").splitlines():
        term.write(f"    {line}", "fail")


def write_safe_state_header(out: Out, safe_state: SafeState, git: dict[Path, dict | None], ctx: dict) -> None:
    _title(out, "AMMTEST SAFE STATE (END OF RUN)")
    out.lines(_safe_state_lines(safe_state))
    out.lines(_helper_lines(safe_state.helpers, git))
    out.lines(_ctx_lines(ctx, datetime.now()))
    out.line(_SEP, "dim")


def write_safe_state_result(out: Out, problem: str | None) -> None:
    out.section("RESULT")
    out.line(_kv("Status", "FAILED" if problem else "APPLIED"), "ERROR" if problem else "PASS")
    out.lines((problem or "").splitlines(), "fail")
    out.line(_SEP, "dim")


# --- summary -----------------------------------------------------------------


def build_summary(ctx: dict, started: datetime, outcomes: list[Outcome], not_run: list[Case], aborted: str | None,
                  final_safe_state: str | None, git: dict[Path, dict | None], run_dir: Path) -> dict:
    """The content of results.json."""
    if aborted or final_safe_state not in (None, "applied"):
        status = "ERROR"
    else:
        status = "PASS" if all(o.status == "PASS" for o in outcomes) else "FAIL"
    safe_report = run_dir / SAFE_STATE_REPORT
    return {
        **ctx,
        "started": started.isoformat(timespec="seconds"),
        "finished": datetime.now().isoformat(timespec="seconds"),
        "status": status,
        "aborted": aborted,
        "final_safe_state": final_safe_state,
        "uncommitted_files": sorted(shown(f) for f, state in git.items() if state and not state["committed"]),
        "totals": _totals(outcomes, not_run),
        "tests": [_test_json(o, run_dir, git) for o in outcomes],
        "not_run": [c.id for c in not_run],
        "requirements": _requirement_verdicts(outcomes, not_run),
        "safe_state_report_sha256": _sha256_file(safe_report) if safe_report.is_file() else None,
    }


def _totals(outcomes: list[Outcome], not_run: list[Case]) -> dict:
    count = lambda s: sum(o.status == s for o in outcomes)  # noqa: E731
    return {
        "tests": len(outcomes) + len(not_run),
        "passed": count("PASS"),
        "failed": count("FAIL"),
        "errors": count("ERROR"),
        "not_run": len(not_run),
    }


def _requirement_verdicts(outcomes: list[Outcome], not_run: list[Case]) -> dict[str, dict]:
    """Per requirement: the worst status among the tests of this run that trace to it."""
    results = [(o.case, o.status) for o in outcomes] + [(c, "NOT RUN") for c in not_run]
    verdicts: dict[str, dict] = {}
    for case, status in results:
        for req in case.meta.requirements:
            verdict = verdicts.setdefault(req, {"status": "PASS", "tests": []})
            verdict["status"] = min(verdict["status"], status, key=("FAIL", "ERROR", "NOT RUN", "PASS").index)
            verdict["tests"].append(case.id)
    return dict(sorted(verdicts.items()))


def _test_json(o: Outcome, run_dir: Path, git: dict[Path, dict | None]) -> dict:
    ss = o.case.safe_state
    return {
        "id": o.case.id,
        "status": o.status,
        "description": o.case.meta.description,
        "requirements": o.case.meta.requirements,
        "file_sha256": o.case.sha256,
        "git": git[o.case.path],
        "helpers": [{"file": shown(f), "sha256": sha, "git": git[f]} for f, sha in o.case.all_helpers.items()],
        "safe_state": None if ss is None else {"file": shown(ss.path), "sha256": ss.sha256},
        "started": o.started.isoformat(timespec="milliseconds"),
        "duration_s": round(o.duration, 3),
        "checks_passed": o.checks_passed,
        "checks_failed": len(o.failures),
        "report": o.report.as_posix(),
        "report_sha256": _sha256_file(run_dir / o.report),
    }


def write_summary(run_dir: Path, s: dict) -> None:
    (run_dir / RESULTS_FILE).write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")

    commits = sorted({t["git"]["commit"] for t in s["tests"] if t["git"]})
    lines = [
        _SEP,
        f"{'AMMTEST RUN SUMMARY':^{_W}}".rstrip(),
        _SEP,
        _kv("SUT", s["sut"] or _NO_SUT),
        _kv("Started", s["started"].replace("T", " ")),
        _kv("Finished", s["finished"].replace("T", " ")),
        _kv("Executed by", s["user"]),
        _kv("Host", s["host"]),
        _kv("Endpoint", s["endpoint"]),
        _kv("Max value age", _max_age_text(s["max_value_age_s"])),
        _kv("Tool", f"ammtest {s['ammtest']}, Python {s['python']}, {s['platform']}"),
        _kv("Git", ", ".join(commits) or "(not under git)"),
        _DASH,
    ]
    lines += [f"  {t['status']:<7}{t['duration_s']:8.3f}s  {t['id']}" for t in s["tests"]]
    lines += [f"  {'NOT RUN':<7}{'':>9}  {case_id}" for case_id in s["not_run"]]
    if s["requirements"]:
        lines += [_DASH, "  Requirements, over the tests in this run:"]
        lines += [f"  {v['status']:<7}  {req}  <- {', '.join(v['tests'])}" for req, v in s["requirements"].items()]
    lines += [_DASH, _kv("Status", s["status"])]
    lines += [_kv(k.replace("_", " ").capitalize(), v) for k, v in s["totals"].items()]
    if s["final_safe_state"]:
        lines.append(_kv("Safe state", f"{s['final_safe_state']} (end of run)"))
    if s["aborted"]:
        lines.append(_kv("Aborted", s["aborted"]))
    if s["uncommitted_files"]:
        lines.append(_kv("Uncommitted", s["uncommitted_files"][0]))
        lines += [" " * 18 + f for f in s["uncommitted_files"][1:]]
    lines.append(_SEP)
    (run_dir / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_summary(term: Term, run_dir: Path, shown_dir: Path, s: dict) -> None:
    t = s["totals"]
    term.write("-" * 60, "dim")
    for case_id in s["not_run"]:
        term.write(f"NOT RUN  {case_id}", "dim")
    text = f"{t['tests']} tests: {t['passed']} passed, {t['failed']} failed, {t['errors']} errors"
    if t["not_run"]:
        text += f", {t['not_run']} not run"
    term.write(text, "PASS" if t["passed"] == t["tests"] else "FAIL")
    if s["final_safe_state"]:
        term.write(f"Safe state (end of run): {s['final_safe_state']}",
                   "dim" if s["final_safe_state"] == "applied" else "ERROR")
    if s["aborted"]:
        term.write(f"Run aborted: {s['aborted']}", "ERROR")
    if s["uncommitted_files"]:
        term.write(f"Warning: uncommitted changes in {', '.join(s['uncommitted_files'])}", "warn")
    term.write(f"Results: {shown_dir}", "dim")
    term.write(f"SHA-256 of {RESULTS_FILE}: {_sha256_file(run_dir / RESULTS_FILE)}", "dim")


# --- verification of saved evidence --------------------------------------------


def verify_run(run_dir: Path) -> tuple[list[str], str]:
    """(problems, SHA-256 of results.json): every report must match the hash saved in results.json."""
    path = run_dir / RESULTS_FILE
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        expected = {t["report"]: t["report_sha256"] for t in saved["tests"]}
        if saved.get("safe_state_report_sha256"):
            expected[SAFE_STATE_REPORT] = saved["safe_state_report_sha256"]
    except (ValueError, KeyError, TypeError) as e:
        return [f"{RESULTS_FILE} is not a valid results file: {e!r}"], _sha256_file(path)
    problems = []
    for name, sha256 in expected.items():
        if not (run_dir / name).is_file():
            problems.append(f"missing: {name}")
        elif _sha256_file(run_dir / name) != sha256:
            problems.append(f"modified: {name}")
    present = {f.relative_to(run_dir).as_posix() for f in run_dir.rglob("*.txt")}
    problems += [f"not part of the run: {name}" for name in sorted(present - set(expected) - {"summary.txt"})]
    return problems, _sha256_file(path)
