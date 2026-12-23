<p align="center">
  <img src="https://raw.githubusercontent.com/ammonit-software/ammtest/main/assets/ammtest.png" alt="ammtest" width="350"/>
</p>

<p align="center">
  <strong>Python test framework for critical-software systems. Write, run, and trace system-level tests against any System Under Test (SUT).</strong>
</p>

# ammtest

**ammtest** is a small Python test framework for testing critical-software systems. It talks to the SUT through [ammio](https://github.com/ammonit-software/ammio): it writes inputs, checks outputs over time, and leaves a traceable evidence file for every test.

It addresses three pain points in critical-systems testing:

- *The evidence problem*: certification asks for proof, not "it passed". Every run writes one report per test, plus a machine-readable `results.json`. Each report records the SUT version, the exact test code (SHA-256 and git commit), the SUT state before the test, and every stimulus and check.
- *The traceability gap*: requirements and tests drift apart. Here each test declares its requirements, and `ammtest trace` checks them against your requirements file.
- *The infrastructure tax*: you write stimulus and checks, nothing else.

It is deliberately minimal, to keep it easy to learn, review and qualify. The only runtime dependency is `pynng`.

## Quickstart

```bash
uv pip install ammtest
```

Declare the SUT variables once. ammtest writes the file for you from ammio's variable table:

```bash
ammtest vars --signals tests/_signals.py
```

```python
# tests/_signals.py
from ammtest import Input, Output

brake_pressure = Output('brake_pressure')  # float32
brake_request = Input('brake_request')  # uint8
brake_status = Output('brake_status')  # uint8
```

```python
# tests/TC_001_brake.py
from _signals import brake_pressure, brake_request, brake_status
from ammtest import ammtest

@ammtest(
    description="Brake engages within 500 ms of a brake request, and builds and holds pressure",
    requirements={"REQ-1416": "A", "REQ-1418": "B"},   # requirement id -> baseline
)
def test_brake_engages(sut):
    sut.require(brake_status == 0)
    sut.require(brake_pressure < 80, timeout=1.0)

    request = sut.write(brake_request, 1)
    sut.check_until(brake_status == 1, timeout=0.5, since=request)
    sut.check_until(brake_pressure >= 80, timeout=0.8, since=request)
    sut.check_stable(brake_pressure.between(80, 120), duration=1.0)
```

```bash
ammtest run tests/                                  # ammio at tcp://127.0.0.1:5555
ammtest run tests/ -e tcp://10.0.0.7:5555
ammtest run tests/ --sut "brake-ecu 1.4.2"          # record which SUT build was tested
ammtest run tests/TC_001_brake.py::test_brake_engages -v   # one test, full log on screen
```

> Requires [ammio](https://github.com/ammonit-software/ammio) to be running. Set `AMMTEST_ENDPOINT` to change the default endpoint.

The terminal shows one line per test (plus the reason when one fails); `-v` streams the full report instead:

```
TC_001_brake.py::test_brake_engages ... PASS (1.414s)
safe state (end of run) ... APPLIED
------------------------------------------------------------
1 tests: 1 passed, 0 failed, 0 errors
Safe state (end of run): applied
Results: results/2026-11-24_16-03-48
SHA-256 of results.json: 5e0c0b4b0ad0e2b7f3f8f0a4c4b7f5d0c9a86a4f0f0f3a5f7e1f6f0f5b0d9c21
```

The evidence report (`results/<date_time>/TC_001_brake.test_brake_engages.txt`):

```
================================================================================
                            AMMTEST EXECUTION REPORT
================================================================================
  Test:           TC_001_brake.py::test_brake_engages
  Description:    Brake engages within 500 ms of a brake request, and builds and holds pressure
  Requirements:   REQ-1416  [A]
                  REQ-1418  [B]
  File SHA-256:   1422b9fa516a29beb3b548191aae5879a563dc08c2dc8aa5240fcbce3b2ffb69
  Git:            eeecdf97c1dde4818c9c345fe386f56481933a8b  (committed)
  Safe state:     _safe_state.py
  Safe state SHA: 9f272d00e48bfa87b754c0da0772fe386669109f2bc30df42182225cea0f43c4
  Helper files:   _signals.py  (committed)
                    b0f5d3f1a4c7e86f0f1c2ab65a3c9d1f7f2f0a9d5b8e4c3a2918273645546372
--------------------------------------------------------------------------------
  SUT:            brake-ecu 1.4.2
  Started:        2026-11-24 16:03:48
  Executed by:    jdoe
  Host:           bench-01
  Endpoint:       tcp://127.0.0.1:5555
  Max value age:  1.0s (older SUT outputs are an ERROR)
  Tool:           ammtest 0.3.0, Python 3.13.1, Linux-6.8.0-x86_64-with-glibc2.39
================================================================================

--- SAFE STATE ---

16:03:48.887    +0.001s  WRITE  brake_request = 0
16:03:49.098    +0.212s  MET    brake_status = 0  [== 0]  after 0.211s (timeout 1.0s)

--- INITIAL STATE ---

  brake_pressure  float32  output  0.0  age 0.042s
  brake_request   uint8    input   0
  brake_status    uint8    output  0    age 0.042s

--- LOG ---

16:03:49.112    +0.000s  MET    brake_status = 0  [== 0]
16:03:49.112    +0.000s  MET    brake_pressure = 0.0  [< 80]  after 0.000s (timeout 1.0s)
16:03:49.113    +0.001s  WRITE  brake_request = 1
16:03:49.320    +0.208s  PASS   brake_status = 1  [== 1]  after 0.207s (timeout 0.5s since brake_request = 1)
16:03:49.524    +0.412s  PASS   brake_pressure = 86.0  [>= 80]  after 0.411s (timeout 0.8s since brake_request = 1)
16:03:50.526    +1.414s  PASS   brake_pressure = 100.0  [in [80, 120]]  held for 1.0s (98 samples, 10 SUT updates, max gap 0.012s)

--- RESULT ---

  Status:         PASS
  Duration:       1.414s
  Checks:         3 passed, 0 failed
================================================================================
```

## Writing tests

A test is a function decorated with `@ammtest` that takes one argument, `sut`. Its identity in the evidence is its file's SHA-256 and git commit, so there is no version field to maintain.

### Signals

A signal is a SUT variable, declared as an `Input` (the test drives it) or an `Output` (the SUT produces it). Comparing one gives a **condition**, which `sut` evaluates and describes in the report:

| Condition | In the report |
|-----------|---------------|
| `brake_status == 1`, also `!=` `<` `<=` `>` `>=` | `[== 1]` |
| `pressure.between(80, 120)` (bounds included) | `[in [80, 120]]` |
| `voltage.approx(3.3, tol=0.1)` | `[== 3.3 +- 0.1]` |
| `mode.satisfies(lambda v: v in (2, 3), "is 2 or 3")` | `[is 2 or 3]` |

- **Mistakes are found before the rig moves.** Every declared signal is compared with ammio's table when the run starts. If a name is unknown or an input is declared as an output, nothing runs.
- **A condition is not a result.** `assert brake_status == 1`, `if brake_status == 1` and `80 <= pressure <= 120` raise an error instead of being silently true. A condition that is written but never given to `sut` makes the test an ERROR.
- **Sharing them:** `_signals.py` is found from its own folder and every folder below it, whether you run the whole suite, a folder or a single file.

### `sut`: inputs and checks

| Call | Meaning |
|------|---------|
| `sut.write(signal, value)` | Force a SUT input. Returns the moment, for `since=` |
| `sut.read(signal)` | Read and log a value (no verdict) |
| `sut.require(condition, timeout=0)` | Precondition: holds now, or within `timeout` s. If not, the test stops |
| `sut.check(condition)` | Holds **right now** |
| `sut.check_until(condition, timeout, since=None)` | Becomes true **within** `timeout` s |
| `sut.check_stable(condition, duration)` | Stays true for the **whole** `duration` s |
| `sut.check_at(condition, at, tolerance=0.1, since=None)` | **Starts** being true at `at` ± `tolerance` s |
| `with sut.holding(condition):` | Stays true **during everything** in the block |
| `sut.wait(seconds)` | Sleep |
| `sut.log(message)` | Add a note to the report (test step, rationale) |

- **Count time from the stimulus.** Without `since=`, a limit counts from the moment of the call, so a second check gets extra time. With `since=request`, every limit counts from that write.
- **Something already true is not an effect.** With `since=request`, a check fails if the condition was already true the last time the signal was read before that write (ammtest reads every variable before each test). `sut.require(brake_status == 0)` before the stimulus proves the starting point. Without `since=`, there is no such protection.
- **One thing while another happens:**

  ```python
  with sut.holding(warning_lamp == 1):
      request = sut.write(brake_request, 1)
      sut.check_until(brake_status == 1, timeout=0.5, since=request)
  ```

  The held condition is sampled at the start and end of the block, after each write, and during its timed checks and waits. It counts as one check. The report gives the number of samples and the largest gap, because a change shorter than that gap can be missed.
- **Checks are soft.** A failed check is logged and recorded, and the test goes on. The test FAILs at the end if any check failed, and the report lists each failure with `file:line`.
- **`require` is not a check.** It stops the test (FAIL) when it is not met, but meeting it does not verify anything: a test with only preconditions is an ERROR.
- **A test must make at least one check.** Without one it verified nothing, so it is an ERROR. A passing plain `assert` leaves nothing in the report and does not count.
- **`check_stable` and `holding` report what they rest on:** the number of samples, how many times the SUT refreshed the value, and the largest gap between samples. `0 SUT updates` means the whole window rests on one value received before it.
- **Timed checks sample every 10 ms** (`interval=` to change it). Measured times have that resolution plus one ammio round trip. They can never be finer than the bus cycle set in ammio's config (`period_ms`, 100 ms by default).

### Variables are checked against ammio's variable table

Unknown names and wrong directions stop the run before it starts:

```
signals do not match ammio at tcp://127.0.0.1:5555:
  unknown variable 'brake_stauts' (did you mean 'brake_status'?)
```

A write that can't be stored correctly never reaches the SUT. These cases fail the test as ERROR, and ammtest catches them before sending anything:

- **Writing a SUT output:** outputs are read-only.
- **Values the type can't hold:** for example `300` to a `uint8`, or `1.7` to an `int16`.

ammio v0.6.0 and later also reject values that don't fit (error code `6`). Earlier versions store them with a plain C cast (`300` becomes `44`, `1.7` becomes `1`) and report no error, so with those versions ammtest's check is the only protection.

When the stored value differs from the written one, the log shows both:

```
WRITE  door_closed = True  (stored as uint8 1)
WRITE  ref_voltage = 0.1  (stored as float32 0.10000000149011612)
```

Compare `float32` values with `.approx`, not equality.

### Stale values are an ERROR, not a PASS

ammio keeps the last value it received for each output. If the bus or the SUT goes silent, `read` keeps returning that last value, and a test could pass against data that is minutes old.

ammio's reply to each `read` of an output carries the time the value was last received from the SUT, and ammtest checks it every time:

```
StaleValueError: 'brake_status' is stale: last received from the SUT 5.006s ago (max age 1.0s)
```

- **Default limit:** 1 s, which is 10 bus cycles of ammio's default 100 ms `period_ms`.
- **Changing it:** `--max-age SECONDS` or `AMMTEST_MAX_AGE`; `--max-age 0` disables the check. The value used is recorded in every report.
- **In the INITIAL STATE table** each output shows its age. A stale output there is flagged but doesn't fail the test unless the test reads it.
- **Inputs are never checked:** an input that was last written a minute ago is normal.
- **Clocks:** if ammio runs on another machine, both clocks must be synchronised (NTP). A timestamp more than `max_age` in the future is reported as an ERROR, because it means the clocks have drifted.

### Safe state

Put a `_safe_state.py` next to your tests:

```python
from _signals import brake_request, brake_status

def safe_state(sut):
    sut.write(brake_request, 0)
    sut.require(brake_status == 0, timeout=1.0)
```

- **When it runs:** before every test, and at the end of the run. That includes a run stopped by a test error, by Ctrl+C, or because the evidence can't be written (disk full).
- **What it gives you:** every test starts from a known state, and the rig is never left half-way through a test.
- **Which file is used:** the nearest `_safe_state.py` in the test's folder or any parent folder. Different subfolders can have different ones.
- **Where it's logged:** the safe state applied before a test is in that test's report, followed by a snapshot of every variable (INITIAL STATE). The one applied at the end of the run is in `safe_state.txt`.
- **If it fails** (an exception or a failed check), the run stops at once and the remaining tests are NOT RUN. The rig may not be safe.

### Status

| Status | When |
|--------|------|
| `PASS` | At least one check was made and none failed |
| `FAIL` | A check or a `require` failed, or a plain `assert` failed |
| `ERROR` | The test could not execute, or verified nothing: no checks, a condition never checked, unknown variable, refused write, stale SUT output, bug in the test, `sys.exit()`, safe state failed |

If the connection to ammio is lost, a safe state fails, or you press Ctrl+C, the run stops. The remaining tests are reported as `NOT RUN`.

### Organising tests

- `ammtest run` takes a file, a folder (searched recursively), or `file::test_name`. Files run in sorted order, and tests within a file run in definition order.
- Files and folders starting with `.` or `_` are skipped, so put shared code in `_helpers.py` and `from _helpers import ...` it.
- If any file fails to import, a test has the wrong signature, or two tests in a file share a name, nothing runs (exit code 2).
- Tests are plain functions: one written with `async` or `yield` is an ERROR, because its body would never run.
- Helpers in different folders need different names. Python loads each module name once, so a second `_helpers.py` would silently be replaced by the first; ammtest refuses to run instead.
- `python -O` is refused, because it removes `assert` statements.

## Command line

```bash
ammtest run <path> [-e ENDPOINT] [-r RESULTS] [-v] [--max-age SECONDS] [--sut TEXT]   # run tests, write evidence
ammtest vars [-e ENDPOINT] [--signals FILE]           # list the variables ammio exposes, or write them as signals
ammtest trace <path>                                  # tests -> requirements
ammtest trace <path> --reqs reqs.csv [--col N] [--delimiter ";"] [--skip-header]
ammtest verify <results/run>                          # check that saved reports have not been modified
```

`trace` does not connect to ammio:

- **Without `--reqs`**, it lists each test with its requirements and fails if a test has none.
- **With `--reqs`**, it lists each requirement in the file (CSV, or one id per line) with the tests covering it. It fails if a requirement is not covered, or if a test references an id that isn't in the file (typos, withdrawn requirements).

| Exit code | Meaning |
|-----------|---------|
| `0` | All tests passed / traceability complete |
| `1` | A test failed or errored / traceability gap / evidence modified |
| `2` | Could not run or complete: bad usage, import error, no tests, ammio unreachable or lost, safe state failed, evidence not writable, Ctrl+C |

## Results

```
results/2026-11-24_16-03-48/
  TC_001_brake.test_brake_engages.txt   one evidence report per test (folder structure mirrors the tests)
  safe_state.txt                        safe state applied at the end of the run
  summary.txt                           human-readable run summary
  results.json                          machine-readable: statuses, requirements, hashes, git state, timings
```

`summary.txt` and `results.json` also give a verdict per requirement: the worst status among the tests *of that run* that trace to it. Run the whole suite before reading it as the state of a requirement.

Configuration management of the evidence:

- **SUT identified:** `--sut TEXT` (or `AMMTEST_SUT`) records the version, build or serial number under test. ammtest cannot find it out by itself, so a report without it says `(not identified)`.
- **Exact code identified:** each report records the SHA-256 of the test file and of the safe-state file, plus the git commit. The bytes that are hashed are the bytes that run, never a cached `.pyc`. Every local file they import, directly or through another helper, is hashed and checked against git too (a helper imported inside a function may still run from a cached `.pyc`). Installed packages and modules loaded by name with `importlib` are not covered.
- **Uncommitted changes flagged:** an executed file that is modified or untracked is marked `(UNCOMMITTED CHANGES)`. The run also ends with a warning, so an informal run can't pass as formal evidence.
- **Edited reports are detected:** `results.json` holds the SHA-256 of every report and `ammtest verify` checks them. `results.json` itself is protected only if you keep its SHA-256 (printed at the end of the run) somewhere else, such as a signed test record.

## Design for qualification

- **Small and reviewable.** About 1,900 lines including docstrings, a single runtime dependency (`pynng`), and no plugins or hidden configuration.
- **Deterministic evidence.** Report text comes from explicit condition objects, never from parsing source code. Values are logged as ammio actually stores them.
- **Verified.** The framework has its own test suite (`uv run pytest`), run against an in-process fake ammio that mirrors ammio 0.6 (error codes, directions, storage per type). CI runs it on Linux and Windows, with Python 3.12 and 3.13. On Linux, CI also runs it end to end against a released ammio, over Modbus TCP with a simulated controller, and checks that the fake answers like the real one.

## Migrating from 0.1

Generate the signals with `ammtest vars --signals tests/_signals.py`, import the ones each test uses (`from _signals import x`), and change the calls:

| 0.1 | 0.3 |
|-----|-----|
| `def test(cl: AmmioClient, th: AmmTestHelper)` | `def test(sut)` |
| `cl.write("x", 1)` / `cl.read("x")` | `sut.write(x, 1)` / `sut.read(x)` |
| `th.check("x", lambda v: v == 1)` | `sut.check(x == 1)` |
| `th.check("x", lambda v: 80 <= v <= 120)` | `sut.check(x.between(80, 120))` |
| `th.check("x", fn)`, any other function | `sut.check(x.satisfies(fn, "description"))` |
| `th.check_until / check_stable / check_at` | same names on `sut`, with a condition: `sut.check_until(x == 1, timeout=1)` |
| `th.wait` | `sut.wait` |
| `requirements=[{"req": "REQ-1", "baseline": "A"}]` | `requirements={"REQ-1": "A"}` |
| `version="0.1.0"` | removed: the file hash and git commit identify the test |
| `ammtest trace-tests <path>` | `ammtest trace <path>` |
| `ammtest trace-reqs <path> --reqs=f.csv --col=1` | `ammtest trace <path> --reqs f.csv --col 1` |
| `--tests-root`, `--output` | removed (redirect output with `>` if needed) |
| exit code always 0 | 0 pass, 1 failed, 2 could not run |

Version 0.2 was never published. If you used it from the repository: quoted names become signals, `lt(5)`, `between(...)` and `approx(...)` become `x < 5`, `x.between(...)` and `x.approx(...)`, and `assert sut.check_until(...)` becomes `sut.require(...)`.

## Development

```bash
uv sync
uv run pytest
AMMIO_BIN=path/to/ammio uv run pytest tests/test_real_ammio.py   # also against a real ammio
```

## Related Projects

- **[ammio](https://github.com/ammonit-software/ammio)**: Protocol agnostic test interface for critical-software systems. Talk to any System Under Test (SUT) in JSON, regardless of its protocol.
- **[Ammonit Software](https://github.com/ammonit-software)**: Parent organization.

## License

This project is open source and available under the [MIT License](LICENSE).
