"""Discovery: find @ammtest functions and the safe state that applies to each one."""

import hashlib
import importlib.util
import inspect
import re
import shutil
import sys
import tempfile
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .decorator import META_ATTR, Metadata, registered
from .imports import local_imports, misloaded_import
from .signals import declared

SAFE_STATE_FILE = "_safe_state.py"
SIGNALS_FILE = "_signals.py"


class CollectionError(Exception):
    """Tests could not be collected; nothing is run."""


@dataclass(frozen=True)
class SafeState:
    path: Path
    func: Callable
    sha256: str
    helpers: dict[Path, str]  # local files it imports -> SHA-256


@dataclass(frozen=True)
class Case:
    id: str  # "sub/TC_001.py::test_brake"
    rel: Path  # file path relative to the tests root
    path: Path  # absolute file path
    func: Callable
    meta: Metadata
    sha256: str  # of the test file, as executed
    safe_state: SafeState | None
    helpers: dict[Path, str]  # local files the test file imports -> SHA-256

    @property
    def all_helpers(self) -> dict[Path, str]:
        """Local files imported by the test or by its safe state."""
        return self.helpers | (self.safe_state.helpers if self.safe_state else {})

    @property
    def files(self) -> set[Path]:
        """Every local file this test executes."""
        return {self.path, *self.all_helpers} | ({self.safe_state.path} if self.safe_state else set())


def discover(path: str | Path) -> list[Case]:
    """Collect every @ammtest function under `path`: a file, a folder, or `file::test_name`.

    In folders, files and folders whose name starts with "." or "_" are skipped
    (use `_helpers.py` for shared code). Files are taken in sorted order,
    tests in definition order. Each test gets the nearest `_safe_state.py`
    found in its folder or any parent folder.
    """
    path, name = str(path), None
    if "::" in path:
        path, name = path.rsplit("::", 1)
    root_path = Path(path).resolve()
    if not root_path.exists():
        raise CollectionError(f"path not found: {root_path}")
    root = root_path if root_path.is_dir() else root_path.parent
    if root_path.is_file():
        files = [root_path]
    else:
        files = sorted(
            (f for f in root_path.rglob("*.py")
             if not any(part.startswith((".", "_")) for part in f.relative_to(root).parts)),
            key=lambda f: f.relative_to(root).parts,  # same order on every OS (Windows paths sort caseless)
        )
    safe_states: dict[Path, SafeState | None] = {}
    declared.clear()
    cases = []
    # Compile helpers from source too: a stale .pyc would not be the file that is hashed.
    pycache_prefix, sys.pycache_prefix = sys.pycache_prefix, tempfile.mkdtemp(prefix="ammtest_")
    try:
        for file in files:
            cases += _collect(file, root, safe_states)
    finally:
        shutil.rmtree(sys.pycache_prefix, ignore_errors=True)
        sys.pycache_prefix = pycache_prefix
    if name is not None:
        cases = [c for c in cases if c.func.__name__ == name]
        if not cases:
            raise CollectionError(f"no @ammtest test named {name!r} in {path}")
    return cases


def _import_folders(file: Path, root: Path) -> list[Path]:
    """Where `file` finds its helpers, nearest first.

    Its own folder, the tests root, and any parent folder with shared signals or
    a safe state: a test imports the same files whether the run is started on
    the whole suite, on its folder or on the file.
    """
    parents = file.parent.parents
    return [file.parent] + [d for d in parents
                            if d == root or (d / SIGNALS_FILE).is_file() or (d / SAFE_STATE_FILE).is_file()]


def _load_module(file: Path, source: bytes, label: str, root: Path):
    """Execute exactly `source`, the bytes whose hash goes in the report (never a cached .pyc)."""
    folders = _import_folders(file, root)
    for folder in reversed(folders):
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
    name = "ammtest_suite_" + re.sub(r"\W", "_", label)
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        exec(compile(source, str(file), "exec", dont_inherit=True), module.__dict__)
    except (Exception, SystemExit) as e:
        sys.modules.pop(name, None)
        raise CollectionError(f"cannot import {label}:\n{''.join(traceback.format_exception(e))}") from e
    problem = misloaded_import(source, folders)
    if problem:
        raise CollectionError(f"{file}: {problem}")
    return module


def _collect(file: Path, root: Path, safe_states: dict) -> list[Case]:
    rel = file.relative_to(root)
    source = file.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    registered.clear()
    module = _load_module(file, source, rel.with_suffix("").as_posix(), root)
    defined = [f.__name__ for f in registered if inspect.isfunction(f) and f.__module__ == module.__name__]
    safe_state = _find_safe_state(file.parent, root, safe_states)
    helpers = local_imports(source)

    cases = []
    for obj in vars(module).values():
        meta = getattr(obj, META_ATTR, None)
        if not (inspect.isfunction(obj) and isinstance(meta, Metadata) and obj.__module__ == module.__name__):
            continue
        case_id = f"{rel.as_posix()}::{obj.__name__}"
        nparams = len(inspect.signature(obj).parameters)
        if nparams != 1:
            raise CollectionError(f"{case_id}: a test takes exactly one argument (sut), it takes {nparams}")
        cases.append(Case(case_id, rel, file, obj, meta, digest, safe_state, helpers))
    for names in (defined, [c.func.__name__ for c in cases]):
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:  # only one would run, or both would write the same report
            raise CollectionError(f"{rel.as_posix()}: more than one test named {', '.join(repeated)}")
    return cases


def _find_safe_state(folder: Path, root: Path, cache: dict) -> SafeState | None:
    if folder in cache:
        return cache[folder]
    file = folder / SAFE_STATE_FILE
    if file.is_file():
        source = file.read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        module = _load_module(file, source, f"safe_state_{digest[:12]}", root)
        func = getattr(module, "safe_state", None)
        if not inspect.isfunction(func) or len(inspect.signature(func).parameters) != 1:
            raise CollectionError(f"{file}: must define a function `safe_state(sut)`")
        found = SafeState(file, func, digest, local_imports(source))
    elif folder.parent != folder:
        found = _find_safe_state(folder.parent, root, cache)
    else:
        found = None
    cache[folder] = found
    return found
