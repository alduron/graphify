# what cross-file resolution read and offered per file, so an update can redo exactly the affected files
"""An edge from file G can depend on any other file: on a name that is unique in the project, on a class
hierarchy, on a re-export. A full run records, per file, the index entries its resolution READ
(:class:`Reads`). :func:`offers` lists the entries a file CONTRIBUTES. An update compares what the changed
files offered before and offer now; the files that read one of those entries are resolved again, and no
other file can have changed (graphify.incremental).
"""
from __future__ import annotations

import json
import os
import re
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from graphify.py_modules import PyModules, module_key

STATE_NAME = "resolve_state.json"
#: The key in graph.json that names the state written with it. No match: the state is not used.
STATE_KEY = "resolve_state"
#: Raise it when the rules of resolution or the content of the state change: a frozen program has no source
#: files, so the code fingerprint in the state cannot tell two builds apart there.
_STATE_VERSION = 1

# Languages that refer to each other's symbols by name. A name is never looked up in another family: a
# python `Response` is not the TypeScript type of that name.
_FAMILIES = {
    "c": ".c .h .cpp .cc .cxx .hpp .cu .cuh .metal .m .mm .swift",
    "js": ".js .jsx .mjs .ts .tsx .vue .svelte .astro",
    "jvm": ".java .groovy .gradle .kt .kts .scala",
    "dotnet": ".cs .xaml .razor .cshtml .sln .slnx .csproj .fsproj .vbproj",
    "pascal": ".pas .pp .dpr .dpk .lpr .inc .dfm .lfm .lpk",
    "php": ".php .blade",
    "lua": ".lua .luau .toc",
    "elixir": ".ex .exs",
    "powershell": ".ps1 .psm1 .psd1",
    "fortran": ".f .f90 .f95 .f03 .f08",
    "verilog": ".v .sv .svh",
    "bash": ".sh .bash",
    "apex": ".cls .trigger",
    "terraform": ".tf .tfvars .hcl",
    "dm": ".dm .dme .dmi .dmm .dmf",
    "text": ".md .mdx .qmd .markdown .rst .txt",
    "yaml": ".yaml .yml",
}
_FAMILY_OF = {suffix: family for family, suffixes in _FAMILIES.items() for suffix in suffixes.split()}


def family_of(source_file: str) -> str:
    suffix = os.path.splitext(source_file)[1].lower()
    return _FAMILY_OF.get(suffix, suffix)


def name_key(label: object) -> str:
    """A label as the type and method indexes compare it: letters and digits only, lower case."""
    return re.sub(r"[^a-zA-Z0-9]+", "", str(label)).lower()


def entry(kind: str, *key: str) -> int:
    """The number of one index entry. Two entries that share a number only cost an extra look at a file."""
    return zlib.crc32("\x1f".join((kind, *key)).encode("utf-8", "surrogatepass"))


class Reads:
    """The index entries read while the edges of each file were resolved, by source file."""

    def __init__(self) -> None:
        self.by_file: dict[str, set[int]] = {}
        self._current: set[int] = set()

    def of(self, source_file: str) -> None:
        """What is read from here on belongs to ``source_file``."""
        current = self.by_file.get(source_file)
        if current is None:
            current = self.by_file[source_file] = set()
        self._current = current

    def note(self, kind: str, *key: str) -> None:
        self._current.add(entry(kind, *key))


class Index(dict):
    """A resolution index that notes each key asked of it with ``get`` (a string or a tuple of strings)."""

    def __init__(self, entries: dict, reads: Reads, *kind: str) -> None:
        super().__init__(entries)
        self._reads = reads
        self._kind = kind

    def get(self, key, default=None):
        self._reads.note(*self._kind, *((key,) if isinstance(key, str) else key))
        return super().get(key, default)


@dataclass
class ResolverRun:
    """What the language resolvers need besides nodes and edges."""

    reads: Reads
    modules: PyModules
    root: Path
    #: (source file, local name) of names imported from outside the project: they mean nothing in it
    foreign: set[tuple[str, str]]


def bare_label(label: object) -> str:
    return str(label).strip().strip("()").lstrip(".")


def offers(
    files: set[str],
    nodes: Iterable[dict],
    edges: Iterable[dict],
    node_of: Callable[[str], dict | None],
    tables: dict[str, dict],
    mentions: dict[str, list[str]],
) -> set[tuple[int, str]]:
    """``(entry, value)`` for all that ``files`` contribute to the resolution indexes. Paths are relative."""
    out: set[tuple[int, str]] = set()
    #: entries where the order counts: of two symbols of one name in a file the later one is found
    ordered: dict[int, list[str]] = {}

    def add(value: object, kind: str, *key: str) -> None:
        out.add((entry(kind, *key), str(value)))

    def add_next(value: str, kind: str, *key: str) -> None:
        ordered.setdefault(entry(kind, *key), []).append(value)

    for file in files:
        if file.endswith(".py"):
            key = module_key(file)
            add(file, "module", key.rpartition("/")[2])
            for name in key.split("/"):
                add("", "module name", name)
        elif family_of(file) == "c":
            add(file, "include", file.rpartition("/")[2].lower())
    contained: set[str] = set()
    for e in edges:
        file = e.get("source_file")
        if file not in files:
            continue
        relation, src, tgt = e.get("relation"), str(e.get("source")), str(e.get("target"))
        if relation == "contains":
            contained.add(tgt)
        elif relation == "method":
            label = str((node_of(tgt) or {}).get("label", ""))
            for method in {name_key(label), name_key(label.split("::")[-1])}:
                add_next(tgt, "method", src, method)
            add(tgt, "method_name", name_key(label.split("::")[-1]))
            owner = node_of(src)
            if owner is not None:
                add(src, "class", family_of(file), name_key(owner.get("label", "")))
        elif relation == "inherits":
            add_next(tgt, "bases", src)
            for end in (src, tgt):
                node = node_of(end)
                if node is not None:
                    add(end, "class", family_of(file), name_key(node.get("label", "")))
        elif relation == "defines" and e.get("context") == "field":
            field = node_of(tgt) or {}
            add(field.get("cpp_type"), "field", src, name_key(field.get("label", "")))
    for n in nodes:
        file = n.get("source_file")
        nid, label = str(n.get("id")), str(n.get("label", ""))
        bare = bare_label(label)
        if not file:
            for mentioning in files.intersection(mentions.get(nid, ())):
                add(f"{mentioning} {nid}", "name", family_of(mentioning), bare.lower())
        if file not in files:
            continue
        family = family_of(file)
        if n.get("file_type") != "rationale" and bare:
            add(nid, "name", family, bare.lower())
        add(f"{nid} {nid in contained} {n.get('file_type')} {label}", "type", family, name_key(label))
        add_next(nid, "symbol", file, bare)
    for file in files:
        table = tables.get(file, {})
        for cls, fields in (table.get("fields") or {}).items():
            for field_name, type_name in fields.items():
                add(f"{file} {type_name}", "class_field", cls, field_name)
        for fn, type_name in (table.get("returns") or {}).items():
            add(type_name, "returns", fn)
        for name, origin in (table.get("exports") or {}).items():
            add(origin, "export", file, name)
        for target in table.get("stars") or ():
            add_next(target, "stars", file)
    out.update((number, "\n".join(values)) for number, values in ordered.items())
    return out


class ResolveState:
    """What a run leaves for the next update. File paths are relative to the root, like in graph.json."""

    def __init__(self) -> None:
        self.files: list[str] = []
        #: file -> entries its resolution read
        self.reads: dict[str, list[int]] = {}
        #: file -> {"fields", "returns", "exports", "stars"}: facts that are no nodes or edges
        self.tables: dict[str, dict] = {}
        #: node id -> [id before colliding ids were told apart, file that told it apart] for the nodes
        #: where graph.json does not say it
        self.raw_ids: dict[str, list[str]] = {}
        #: id of a node without a source file (a name the project mentions but does not define) -> the
        #: files that mention it
        self.mentions: dict[str, list[str]] = {}
        #: file -> [id before colliding ids were told apart, label, file that tells it apart] of its nodes
        #: that were folded into another one: they still count when ids are told apart
        self.folded: dict[str, list[list[str]]] = {}
        #: file -> files that also produced one of its nodes or edges (graph.json names one owner)
        self.sharers: dict[str, list[str]] = {}

    def save(self, folder: Path, graph_name: str) -> None:
        target = folder / STATE_NAME
        tmp = folder / (STATE_NAME + ".tmp")
        body = {"version": _STATE_VERSION, "code": _code_fingerprint(), "graph": graph_name, **vars(self)}
        tmp.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        tmp.replace(target)

    @classmethod
    def load(cls, folder: Path, graph_name: object) -> "ResolveState | None":
        """The state written with the graph that names itself ``graph_name``, else None."""
        try:
            raw = json.loads((folder / STATE_NAME).read_text(encoding="utf-8"))
            if (
                not graph_name or raw["version"] != _STATE_VERSION or raw["graph"] != graph_name
                or raw["code"] != _code_fingerprint()
            ):
                return None
            state = cls()
            for name, empty in vars(state).items():
                if type(raw[name]) is not type(empty):
                    return None
            vars(state).update({name: raw[name] for name in vars(state)})
            return state
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return None


def _code_fingerprint() -> str:
    from graphify.cache import extractor_fingerprint

    return extractor_fingerprint()
