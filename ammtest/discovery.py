"""Discovery: find @ammtest functions and the safe state that applies to each one."""

import hashlib
import importlib.util
import inspect
import re
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .decorator import META_ATTR, Metadata

SAFE_STATE_FILE = "_safe_state.py"


class CollectionError(Exception):
    """Tests could not be collected; nothing is run."""


@dataclass(frozen=True)
class SafeState:
    path: Path
    func: Callable
    sha256: str


@dataclass(frozen=True)
class Case:
    id: str  # "sub/TC_001.py::test_brake"
    rel: Path  # file path relative to the tests root
    path: Path  # absolute file path
    func: Callable
    meta: Metadata
    sha256: str  # of the test file, as executed
    safe_state: SafeState | None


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
    cases = []
    for file in files:
        cases += _collect(file, root, safe_states)
    if name is not None:
        cases = [c for c in cases if c.func.__name__ == name]
        if not cases:
            raise CollectionError(f"no @ammtest test named {name!r} in {path}")
    return cases


def _load_module(file: Path, label: str):
    name = "ammtest_suite_" + re.sub(r"\W", "_", label)
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        sys.modules.pop(name, None)
        raise CollectionError(f"cannot import {label}:\n{''.join(traceback.format_exception(e))}") from e
    return module


def _collect(file: Path, root: Path, safe_states: dict) -> list[Case]:
    rel = file.relative_to(root)
    for folder in (str(root), str(file.parent)):  # lets tests import their helpers
        if folder not in sys.path:
            sys.path.insert(0, folder)
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    module = _load_module(file, rel.with_suffix("").as_posix())
    safe_state = _find_safe_state(file.parent, safe_states)

    cases = []
    for obj in vars(module).values():
        meta = getattr(obj, META_ATTR, None)
        if not (inspect.isfunction(obj) and isinstance(meta, Metadata) and obj.__module__ == module.__name__):
            continue
        case_id = f"{rel.as_posix()}::{obj.__name__}"
        nparams = len(inspect.signature(obj).parameters)
        if nparams != 1:
            raise CollectionError(f"{case_id}: a test takes exactly one argument (sut), it takes {nparams}")
        cases.append(Case(case_id, rel, file, obj, meta, digest, safe_state))
    return cases


def _find_safe_state(folder: Path, cache: dict) -> SafeState | None:
    if folder in cache:
        return cache[folder]
    file = folder / SAFE_STATE_FILE
    if file.is_file():
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        module = _load_module(file, f"safe_state_{digest[:12]}")
        func = getattr(module, "safe_state", None)
        if not inspect.isfunction(func) or len(inspect.signature(func).parameters) != 1:
            raise CollectionError(f"{file}: must define a function `safe_state(sut)`")
        found = SafeState(file, func, digest)
    elif folder.parent != folder:
        found = _find_safe_state(folder.parent, cache)
    else:
        found = None
    cache[folder] = found
    return found
