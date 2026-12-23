"""Which local files a test imports, so the evidence can identify all the code that ran."""

import ast
import hashlib
import importlib.util
import sys
import sysconfig
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent
_STDLIB = {Path(sysconfig.get_path(p)).resolve() for p in ("stdlib", "platstdlib")}


def _imported_names(source: bytes, package: str = "") -> set[str]:
    """Dotted names of every module `source` may import, parent packages included."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                try:
                    base = importlib.util.resolve_name("." * node.level + base, package)
                except ImportError:
                    continue
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)  # may be a submodule or just a name
    return {".".join(parts[:i]) for parts in (n.split(".") for n in found) for i in range(1, len(parts) + 1)}


def _module_file(name: str) -> Path | None:
    """File of module `name`, without importing it if it is not loaded yet."""
    if name in sys.modules:
        origin = getattr(sys.modules[name], "__file__", None)
    else:
        parent = name.rpartition(".")[0]
        if parent and parent not in sys.modules:
            return None  # find_spec would import the parent
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError, AttributeError):
            return None
        origin = spec.origin if spec else None
    path = Path(origin).resolve() if origin else None
    return path if path and path.is_file() else None


def _is_local(path: Path) -> bool:
    """Neither the standard library, an installed package, nor ammtest itself."""
    if {"site-packages", "dist-packages"} & set(path.parts):
        return False
    return not any(folder in path.parents for folder in (*_STDLIB, _PKG_DIR))


def local_imports(source: bytes) -> dict[Path, str]:
    """{file: SHA-256} of every local file `source` imports, directly or through another local file.

    Found by reading the import statements, so modules loaded by name at run
    time (importlib) are not seen.
    """
    files: dict[Path, str] = {}
    pending = [(source, "")]
    while pending:
        content, package = pending.pop()
        for name in sorted(_imported_names(content, package)):
            path = _module_file(name)
            if path is None or path in files or not _is_local(path):
                continue
            content_of_path = path.read_bytes()
            files[path] = hashlib.sha256(content_of_path).hexdigest()
            if path.suffix == ".py":
                pending.append((content_of_path, name if path.stem == "__init__" else name.rpartition(".")[0]))
    return dict(sorted(files.items()))


def misloaded_import(source: bytes, folders: list[Path]) -> str | None:
    """Explain the problem if `source` did not get its helpers from the first of `folders` that has them.

    Python loads each module name once per process: if two folders have their own
    `_helpers.py`, the second folder would silently run the first one's code.
    """
    for name in sorted(n for n in _imported_names(source) if "." not in n):
        loaded = getattr(sys.modules.get(name), "__file__", None)
        if loaded is None or not _is_local(Path(loaded).resolve()):
            continue
        candidates = (f for d in folders for f in (d / name / "__init__.py", d / f"{name}.py"))
        expected = next((f for f in candidates if f.is_file()), None)
        if expected and expected.resolve() != Path(loaded).resolve():
            return (f"'import {name}' should load {expected}, but {loaded} is already loaded under "
                    "that name; give the two files different names")
    return None
