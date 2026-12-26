# update a graph for some changed files so that its edges equal those of a full run
"""The edges of a file that did not change can change all the same: another file now defines the name it
calls, a second class of that name makes the first ambiguous, a re-export moved. ``graphify.resolve_state``
holds what each file's resolution read. An update resolves the changed files against the whole graph,
compares what the resolved files offer before and after, adds every file that read a changed entry, and
repeats until no other file is affected."""
from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from graphify.build import dedupe_edges, dedupe_nodes
from graphify.extract import Surroundings, extract, included_header, salted_ids
from graphify.ids import make_id
from graphify.resolve_state import ResolveState, family_of, offers

#: Relations the resolvers follow through files that are not resolved again.
_STRUCTURE = frozenset({"contains", "method", "inherits"})
#: Families whose resolvers note what they read. In any other family all files are resolved together,
#: except those whose files never look up a name in another file.
_NOTED = frozenset({".py", "js", "c"})
_ALONE = frozenset({"text", "yaml", ".json"})
_JS_CONFIG = re.compile(r"(^|/)([tj]sconfig[^/]*\.json|package\.json|pnpm-workspace\.yaml)$")
#: Past this share of the project a full run is the shorter way.
_MAX_SHARE = 0.5


@dataclass
class Update:
    #: all nodes and edges of the project, without duplicates; the first ``new_nodes`` and ``new_edges`` were
    #: made now, the others are those of the old graph in their old order: its very objects if ``kept_objects``
    nodes: list[dict]
    edges: list[dict]
    new_nodes: int
    new_edges: int
    kept_objects: bool
    #: the files that were resolved again, relative to the root
    resolved: set[str]
    state: ResolveState


def update_graph(
    graph: dict, state: ResolveState, changed: set[str], files: dict[str, Path], root: Path, cache_root: Path
) -> Update | None:
    """The nodes and edges of the project after ``changed`` files changed, or None when a full run is due.

    ``graph`` is graph.json as parsed (not changed here) and ``state`` what was written with it. ``files``
    maps every project file, relative to ``root``, to its path. All other names are relative to ``root``."""
    old = _Before(graph.get("nodes", []), graph_edges(graph), state)
    old_files = set(state.files)
    if any(n.get("_origin") == "ast" and n.get("source_file") and n["source_file"] not in old_files for n in old.nodes):
        return None  # the graph names its files in another way, or was changed since
    every_file = old_files | files.keys()
    changed = changed | (old_files ^ files.keys())
    importers = _affected_by_paths(changed, old_files, files, old.edges)
    todo = changed | importers
    for file in changed:
        todo.update(state.sharers.get(file, ()))
    todo &= every_file

    parsed: dict[Path, bytes] = {}
    while True:
        todo |= _whole_families(todo, every_file)
        now = todo & files.keys()
        if len(now) > max(20, _MAX_SHARE * len(files)):
            return None
        record = ResolveState()
        result = extract(
            [files[f] for f in sorted(now)], cache_root=cache_root, source_root=root, parallel=len(now) > 200,
            around=old.around(todo, files), record=record, parsed=parsed,
            reparse=frozenset(files[f] for f in importers & files.keys()),
        )
        node_of = {str(n.get("id")): n for n in result["nodes"]}
        before = offers(todo & old_files, old.nodes, old.edges, old.node_of.get, state.tables, state.mentions)
        after = offers(
            now, result["nodes"], result["edges"], lambda nid: node_of.get(nid) or old.node_of.get(nid),
            record.tables, record.mentions,
        )
        entries = {number for number, _ in before ^ after}
        affected = {file for file, read in state.reads.items() if not entries.isdisjoint(read)}
        affected |= old.affected_by_ids(todo, _id_owners(result["nodes"], record))
        affected = (affected & files.keys()) - todo
        if not affected:
            return _merged(old, result, record, changed, todo, files)
        todo |= affected


def graph_edges(graph: dict) -> list[dict]:
    """The edges of a parsed graph.json: under ``edges`` from `extract`, under ``links`` from `update`, and
    under both when another program has added its own to the first."""
    if "edges" in graph and "links" in graph:
        return graph["edges"] + graph["links"]
    return graph.get("links", graph.get("edges", []))


def _id_owners(nodes: list[dict], state: ResolveState) -> dict[str, list[tuple[str, list[str]]]]:
    """Id before colliding ids were told apart -> (file that tells it apart, files it comes from) of each
    node that has it."""
    out: dict[str, list[tuple[str, list[str]]]] = {}
    for n in nodes:
        if n.get("_origin") != "ast" or n.get("type") == "module":
            continue  # a module anchor is one node however many files name it
        nid = str(n.get("id"))
        raw = state.raw_ids.get(nid)
        file = n.get("source_file")
        out.setdefault(raw[0] if raw else nid, []).append(
            (file, [file]) if file else (raw[1] if raw else "", state.mentions.get(nid, []))
        )
    for file, folded in state.folded.items():
        for raw_id, _label, key in folded:
            out.setdefault(raw_id, []).append((key, [file]))
    return out


class _Before:
    """The graph as the last run left it."""

    def __init__(self, nodes: list[dict], edges: list[dict], state: ResolveState) -> None:
        # Another program may have found the source of a name the project only mentions, and written it
        # into the graph. Here the node still belongs to the files that mention it.
        self.intact = not any(n.get("source_file") and str(n.get("id")) in state.mentions for n in nodes)
        if not self.intact:
            nodes = [{**n, "source_file": ""} if str(n.get("id")) in state.mentions else n for n in nodes]
        self.nodes = nodes
        self.edges = edges
        self.state = state
        self.node_of = {str(n.get("id")): n for n in nodes}
        self._owners = _id_owners(nodes, state)

    def around(self, todo: set[str], files: dict[str, Path]) -> Surroundings:
        """The part of the graph that ``todo`` is resolved against."""
        state = self.state
        families = {family_of(f) for f in todo}
        near = {f for f in files if f not in todo and family_of(f) in families}
        mentions = {
            nid: rest for nid, mentioning in state.mentions.items() if (rest := [f for f in mentioning if f in near])
        }
        path_of = {file: str(path) for file, path in files.items()}
        nodes: list[dict] = []
        final_ids: list[tuple[dict, str]] = []
        for n in self.nodes:
            file = n.get("source_file")
            nid = str(n.get("id"))
            if n.get("_origin") != "ast" or not (file in near if file else nid in mentions):
                continue
            n = dict(n)
            if file:
                n["source_file"] = path_of[file]
            raw = state.raw_ids.get(nid)
            if raw is not None and raw[0] != nid:
                n["id"] = raw[0]
                final_ids.append((n, nid))
            nodes.append(n)

        def owners(raw_id: str) -> set[str]:
            return {
                path_of.get(key, key) for key, from_files in self._owners.get(raw_id, ())
                if not todo.issuperset(from_files)
            }

        return Surroundings(
            files={f: path for f, path in path_of.items() if f not in todo},
            nodes=nodes,
            edges=[
                e for e in self.edges
                if (e.get("relation") in _STRUCTURE or e.get("context") == "field") and e.get("source_file") in near
            ],
            tables={f: t for f, t in state.tables.items() if f in near},
            mentions=mentions,
            owners=owners,
            final_ids=final_ids,
        )

    def affected_by_ids(self, todo: set[str], new: dict[str, list[tuple[str, list[str]]]]) -> set[str]:
        """Files whose own ids, or the ids they refer to, change because an id gained or lost an owner in
        ``todo``: ids are told apart by file only while several files have the same one."""
        moved: set[str] = set()
        for raw_id, owners in self._owners.items():
            staying = {key for key, from_files in owners if not todo.issuperset(from_files)}
            if not staying:
                continue
            was = {key for key, _ in owners}
            now = staying.union(key for key, _ in new.get(raw_id, ()))
            if was != now and _ids_given(raw_id, was, staying) != _ids_given(raw_id, now, staying):
                moved.add(raw_id)
        if not moved:
            return set()
        out = {file for raw_id in moved for _key, from_files in self._owners[raw_id] for file in from_files}
        ids = moved | {nid for nid, raw in self.state.raw_ids.items() if raw[0] in moved}
        out.update(
            str(e.get("source_file")) for e in self.edges if e.get("target") in ids or e.get("source") in ids
        )
        return out


def _ids_given(raw_id: str, owners: set[str], to: set[str]) -> object:
    if len(owners) < 2:
        return raw_id
    keys = {file: file.replace("/", os.sep) for file in owners}
    salted = salted_ids(raw_id, set(keys.values()))
    return included_header(set(keys.values())), [salted.get(keys[file]) for file in sorted(to)]


def _whole_families(todo: set[str], every_file: set[str]) -> set[str]:
    families = {family_of(f) for f in todo}
    whole = families - _NOTED - _ALONE
    out = {f for f in every_file if family_of(f) in whole} if whole else set()
    if "c" in families:
        # Swift extensions are folded into their type across files, without a note of what was read.
        out |= {f for f in every_file if f.endswith(".swift")}
    return out


def _affected_by_paths(changed: set[str], old_files: set[str], files: dict[str, Path], edges: list[dict]) -> set[str]:
    """Files whose own extraction depends on which files exist: they import a file that came or went."""
    out: set[str] = set()
    if any(_JS_CONFIG.search(f) for f in changed):
        out |= {f for f in files if family_of(f) == "js"}
    names: set[str] = set()
    for file in changed:
        if (file in old_files) == (file in files):
            continue
        folder, _, name = file.rpartition("/")
        # `date.helper.ts` is imported as ./date.helper.ts, ./date.helper or, in ESM TypeScript, ./date.helper.js
        stem, *suffixes = name.split(".")
        names.update((make_id(stem), make_id(name)))
        for end in range(len(suffixes)):
            spelled = ".".join((stem, *suffixes[:end]))
            names.update(make_id(spelled + suffix) for suffix in ("", ".js", ".jsx"))
        if stem in ("index", "__init__"):
            names.add(make_id(folder.rpartition("/")[2]))
    names.discard("")
    if not names:
        return out
    ends = tuple("_" + name for name in names)
    for e in edges:
        if e.get("relation") in ("imports", "imports_from", "re_exports", "references"):
            target = str(e.get("target")).removesuffix("_index")
            if target in names or target.endswith(ends):
                out.add(str(e.get("source_file")))
    return out


def _merged(
    old: _Before, result: dict, record: ResolveState, changed: set[str], todo: set[str], files: dict[str, Path]
) -> Update:
    state = old.state
    mentions = {
        nid: rest for nid, mentioning in state.mentions.items() if (rest := [f for f in mentioning if f not in todo])
    }
    fresh = {str(n.get("id")) for n in result["nodes"]}

    def stays(n: dict) -> bool:
        if n.get("_origin") != "ast":  # from a language model: it stays until its own file changes
            return n.get("source_file") not in changed
        return n["source_file"] not in todo if n.get("source_file") else str(n.get("id")) in mentions

    kept_nodes = [n for n in old.nodes if str(n.get("id")) not in fresh and stays(n)]
    model_ids = {n.get("id") for n in kept_nodes if n.get("_origin") != "ast"}
    if model_ids:
        ids = fresh.union(n.get("id") for n in kept_nodes)
        kept_edges = [
            e for e in old.edges
            if (e.get("source_file") not in changed and e.get("source") in ids and e.get("target") in ids
                if e.get("source") in model_ids or e.get("target") in model_ids
                else e.get("source_file") not in todo)
        ]
    else:
        kept_edges = [e for e in old.edges if e.get("source_file") not in todo]

    out = ResolveState()
    out.files = sorted(files)
    for name in ("reads", "tables", "folded"):
        kept = {f: value for f, value in getattr(state, name).items() if f not in todo}
        setattr(out, name, {**kept, **getattr(record, name)})
    for nid, mentioning in record.mentions.items():
        mentions[nid] = sorted({*mentions.get(nid, ()), *mentioning})
    out.mentions = mentions
    alive = {str(n.get("id")) for n in kept_nodes}
    out.raw_ids = {**{i: r for i, r in state.raw_ids.items() if i in alive}, **record.raw_ids}
    out.sharers = {
        f: rest for f, others in state.sharers.items() if f in files and (rest := [s for s in others if s in files])
    }
    also_theirs = [old.node_of[nid] for nid in fresh & old.node_of.keys() if old.node_of[nid].get("source_file") not in todo]
    note_sharers(out, result["nodes"], result["edges"], also_theirs, kept_edges)
    new_nodes, new_edges = dedupe_nodes(result["nodes"]), dedupe_edges(result["edges"])
    pairs = {(e.get("source"), e.get("target"), e.get("relation")) for e in new_edges}
    sources = {e.get("source") for e in new_edges}
    kept_edges = [
        e for e in kept_edges
        if e.get("source") not in sources or (e.get("source"), e.get("target"), e.get("relation")) not in pairs
    ]
    return Update(
        new_nodes + kept_nodes, new_edges + kept_edges, len(new_nodes), len(new_edges), old.intact, todo, out
    )


def note_sharers(
    state: ResolveState, nodes: list[dict], edges: list[dict],
    kept_nodes: Sequence[dict] = (), kept_edges: Sequence[dict] = (),
) -> None:
    """Record the files that produced the same node or edge, before those are deduplicated: graph.json names
    one file for each, and when that file changes the others must be asked too. The ``kept_`` ones have no
    duplicates among themselves."""
    owner_of: dict[object, str] = {}
    pairs: set[tuple[str, str]] = set()

    def note(key: object, file: object) -> None:
        if file:
            owner = owner_of.setdefault(key, str(file))
            if owner != file:
                pairs.update(((owner, str(file)), (str(file), owner)))

    for e in edges:
        note((e.get("source"), e.get("target"), e.get("relation")), e.get("source_file"))
    for n in (*nodes, *kept_nodes):
        note(n.get("id"), n.get("source_file"))
    if kept_edges:
        sources = {e.get("source") for e in edges}
        for e in kept_edges:
            if e.get("source") in sources:
                note((e.get("source"), e.get("target"), e.get("relation")), e.get("source_file"))
    for owner, file in pairs:
        state.sharers[owner] = sorted({*state.sharers.get(owner, ()), file})


def relative_files(paths: list[Path], root: Path) -> dict[str, Path]:
    """``paths`` by their name relative to ``root``, spelled as in graph.json."""
    prefix = str(root) + os.sep
    out: dict[str, Path] = {}
    for path in paths:
        text = str(path)
        rel = text[len(prefix):] if text.startswith(prefix) else os.path.relpath(text, root)
        out[rel.replace(os.sep, "/")] = path
    return out
