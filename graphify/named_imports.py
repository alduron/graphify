# imports that name something without saying where it is: C includes, Java classes, any bare module name
from __future__ import annotations

import posixpath
from collections.abc import Callable, Iterable

from graphify.ids import make_id
from graphify.py_modules import shared_folders
from graphify.resolve_state import Reads, family_of, name_key

#: Families where an import names a type by its full dotted path, and the first names that are never the
#: project's own.
_OUTSIDE = {
    "jvm": ("java", "javax", "jakarta", "jdk", "sun", "kotlin", "kotlinx", "scala", "groovy", "android", "androidx"),
    "php": (),
    ".rs": ("std", "core", "alloc"),
}
#: Families where an import names a package or a namespace, never a type.
_NAMESPACES = frozenset({"dotnet", ".json", "yaml", "text"})


def external_module_id(name: str) -> str:
    """The import target for a module that is not (or not yet known to be) a file of the project.

    No symbol has this id. The bare name would be the id of any symbol called that: `import json` must
    not point at a project symbol named json."""
    return make_id("external_module", name)


def is_outside(family: str, first_name: str) -> bool:
    """Whether a dotted import that starts with ``first_name`` names the standard library of its language."""
    return first_name in _OUTSIDE.get(family, ())


def bare_imports(source_file: str, edges: list[dict], own_ids: set[str], root_prefix: str) -> list[tuple[dict, str]]:
    """The import edges of one file, as its extractor made them, whose target is only a name, with that name.

    Until :func:`resolve` has seen all files they point outside of the project. Python and JS/TS resolve
    theirs elsewhere."""
    out: list[tuple[dict, str]] = []
    if family_of(source_file) in (".py", "js"):
        return out
    for edge in edges:
        if edge.get("relation") not in ("imports", "imports_from"):
            continue
        name = edge.pop("import_path", None)
        if name is None:
            target = str(edge.get("target"))
            if target in own_ids or target.startswith((root_prefix, "external_module_", "go_pkg_", "ref_")):
                continue
            name = target
        edge["target"] = external_module_id(name)
        out.append((edge, name))
    return out


def resolve(
    pending: Iterable[tuple[dict, str]],
    rel: Callable[[str], str],
    c_files: Iterable[str],
    file_ids: dict[str, str],
    types: dict[tuple[str, str], list[str]],
    reads: Reads,
) -> None:
    """Point the edges of :func:`bare_imports` at the file or the type of the project they name, if any.

    ``rel`` gives a source file relative to the root; ``c_files`` are all C-family files that way;
    ``file_ids`` maps files to their nodes, ``types`` (family, name key) to the types of that name."""
    by_base: dict[str, list[str]] = {}
    for file in sorted(c_files):
        by_base.setdefault(posixpath.basename(file).lower(), []).append(file)
    for edge, name in pending:
        source_file = str(edge.get("source_file", ""))
        family = family_of(source_file)
        reads.of(source_file)
        target: str | None = None
        if family == "c":
            file = _included(name, rel(source_file), by_base, reads)
            target = file_ids.get(file) if file else None
        elif family not in _NAMESPACES:
            parts = [p for p in name.replace("\\", ".").replace("::", ".").split(".") if p]
            if parts and not is_outside(family, parts[0]):
                found = types.get((family, name_key(parts[-1])), ())
                target = found[0] if len(found) == 1 else None
        if target is not None:
            edge["target"] = target


def _included(raw: str, importer: str, by_base: dict[str, list[str]], reads: Reads) -> str | None:
    """The project file that ``#include`` of ``raw`` (with its angle brackets, if any) means in ``importer``:
    the one beside it, else the one file whose path ends that way, as if its folder were on the include path."""
    system = raw.startswith("<")
    path = raw.strip("<>").replace("\\", "/")
    base = posixpath.basename(path).lower()
    reads.note("include", base)
    candidates = by_base.get(base)
    if not candidates or (system and "/" not in path):
        return None
    folder = posixpath.dirname(importer)
    beside = posixpath.normpath(posixpath.join(folder, path)).lower()
    for file in candidates:
        if file.lower() == beside:
            return file
    ending = "/" + path.lower()
    matches = [f for f in candidates if ("/" + f.lower()).endswith(ending)]
    if len(matches) > 1:
        closeness = {f: shared_folders(posixpath.dirname(f), folder) for f in matches}
        best = max(closeness.values())
        matches = [f for f in matches if closeness[f] == best]
    return matches[0] if len(matches) == 1 else None
