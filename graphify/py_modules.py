# which project file does a python import name, if any
from __future__ import annotations

import sys
from collections.abc import Iterable


def module_key(source_file: str) -> str:
    """A .py path as the module path it is imported by: ``a/b/mod.py`` -> ``a/b/mod``, ``a/b/__init__.py``
    -> ``a/b``."""
    key = str(source_file).replace("\\", "/")
    if key.endswith("/__init__.py"):
        return key[: -len("/__init__.py")]
    if key == "__init__.py":
        return ""
    return key[:-3] if key.endswith(".py") else key


def _parent(path: str) -> str:
    return path.rpartition("/")[0]


class PyModules:
    """The python modules of the project, by their path relative to its root (forward slashes)."""

    def __init__(self, files: Iterable[str]) -> None:
        self._file_of: dict[str, str] = {}
        self._by_last: dict[str, list[str]] = {}
        self._packages: set[str] = set()
        for file in sorted(files):
            key = module_key(file)
            if file.endswith("__init__.py"):
                self._packages.add(key)
            elif key in self._file_of:
                continue  # the package `x/` wins over the module `x.py`, as in python
            self._file_of[key] = file
            self._by_last.setdefault(key.rpartition("/")[2], []).append(key)
        self._names = {name for key in self._file_of for name in key.split("/")}

    def is_foreign(self, module: str) -> bool:
        """Whether an absolute import that names no project file certainly names something outside of it: the
        standard library, or a package no folder or file of the project is called."""
        top = module.partition(".")[0]
        return top in sys.stdlib_module_names or top not in self._names

    def file(self, key: str) -> str | None:
        """The file whose module path (see :func:`module_key`) is exactly ``key``."""
        return self._file_of.get(key)

    def resolve(self, importer: str, module: str, level: int = 0) -> str | None:
        """The project file that ``module`` (dotted or slashed) names in ``importer``, or None.

        A relative import is a path. An absolute one is looked up from the folders above the importer,
        nearest first, then from any other folder when exactly one candidate is closest to the importer
        (``src`` layouts, a ``tests`` folder beside the package). A standard library name is the project's
        own module only for a script beside it: no other folder comes before the standard library."""
        module = module.replace(".", "/").strip("/")
        here = _parent(importer)
        if level:
            base = here
            for _ in range(level - 1):
                base = _parent(base)
            return self._file_of.get(f"{base}/{module}".strip("/") if module else base)
        if not module:
            return None
        roots: list[str] = []
        for key in dict.fromkeys(self._by_last.get(module.rpartition("/")[2], ())):
            if key == module:
                roots.append("")
            elif key.endswith("/" + module):
                roots.append(key[: -len(module) - 1])
        if module.partition("/")[0] in sys.stdlib_module_names:
            roots = [r for r in roots if r == here and here not in self._packages]
        if not roots:
            return None
        above = [r for r in roots if r == "" or here == r or here.startswith(r + "/")]
        if above:
            root = max(above, key=len)
        else:
            closeness = {r: shared_folders(r, here) for r in roots}
            best = max(closeness.values())
            nearest = [r for r in roots if closeness[r] == best]
            if len(nearest) != 1:
                return None
            root = nearest[0]
        return self._file_of[f"{root}/{module}" if root else module]


def shared_folders(a: str, b: str) -> int:
    """How many leading folders two paths have in common."""
    n = 0
    for x, y in zip(a.split("/"), b.split("/")):
        if x != y:
            break
        n += 1
    return n
