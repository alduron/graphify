# write a large graph.json: fast encoding, unchanged items copied from the old file, no second copy in memory
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from graphify.resolve_state import STATE_KEY

_SCALARS = frozenset({str, int, float, bool, type(None)})
_ITEM_END = re.compile(rb"\n    \}")
_NO_NAME = "0" * 16


@dataclass
class OldGraph:
    """What was parsed from the file about to be replaced. The nodes and edges that the new graph keeps are
    the parsed objects, in their old order, after ``new_nodes`` and ``new_edges`` new ones."""

    data: dict
    new_nodes: int
    new_edges: int


def read_graph(path: Path):
    """graph.json parsed, equal strings held once: file names, ids and relations repeat on every edge, which
    is half of what the parsed graph would take."""
    seen: dict[str, str] = {}

    def shared(pairs: list[tuple[str, object]]) -> dict:
        return {key: seen.setdefault(value, value) if type(value) is str else value for key, value in pairs}

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=shared)


def _indent2_text(value, depth: int) -> str:
    """``json.dumps(value, indent=2, ensure_ascii=False)`` for a value that sits at nesting ``depth``
    (the first line is not indented; later lines carry the depth's indentation already)."""
    text = json.dumps(value, indent=2, ensure_ascii=False)
    return text if depth == 0 else text.replace("\n", "\n" + "  " * depth)


def _item_text(item) -> str:
    """One element of a top-level list (depth 2), byte-equal to the indent=2 encoder's output.

    ``json.dumps(..., indent=2)`` runs the pure-Python encoder; a dict whose values are all scalars is
    encoded in C instead, with the item separator carrying the line break and indentation (a scalar's text
    never contains a raw newline, so nothing else differs). Anything else takes the slow encoder."""
    if type(item) is dict and item and _SCALARS.issuperset(map(type, item.values())) and all(
        type(k) is str for k in item
    ):
        body = json.dumps(item, ensure_ascii=False, separators=(",\n      ", ": "))
        return "    {\n      " + body[1:-1] + "\n    }"
    return "    " + _indent2_text(item, 2)


def _has_ascii_escape(text: bytes) -> bool:
    """Whether JSON ``text`` holds an escape of a character that this module writes as it is. Only control
    characters stay escaped."""
    at = text.find(rb"\u")
    while at >= 0:
        if text[at + 2 : at + 5] not in (b"000", b"001"):
            first = at
            while first and text[first - 1 : first] == b"\\":
                first -= 1
            if (at - first) % 2 == 0:  # else the backslash itself is escaped
                return True
        at = text.find(rb"\u", at + 2)
    return False


def json_pieces(data: dict, old: OldGraph | None = None, old_text: bytes = b"") -> Iterator[bytes]:
    """The pieces of ``json.dumps(data, indent=2, ensure_ascii=False) + "\\n"`` in UTF-8."""

    def encoded(text: str) -> bytes:
        return text.encode("utf-8", "surrogatepass")

    if type(data) is not dict or not data or any(type(key) is not str for key in data):
        yield encoded(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return
    if old is not None and _has_ascii_escape(old_text):
        old = None
    before = "{\n"
    for key, value in data.items():
        yield encoded(before + "  " + json.dumps(key, ensure_ascii=False) + ": ")
        before = ",\n"
        if type(value) is not list or not value:
            yield encoded(_indent2_text(value, 1))
            continue
        yield b"[\n"
        kept = _kept_items(old, old_text, key) if old is not None and key in ("nodes", "links") else None
        fresh = len(value) if kept is None else (old.new_nodes if key == "nodes" else old.new_edges)
        for i, item in enumerate(value[:fresh]):
            yield encoded((",\n" if i else "") + _item_text(item))
        if kept is not None:
            separator = b",\n" if fresh else b""
            for text in kept(value[fresh:]):
                yield separator
                yield text
                separator = b",\n"
        yield b"\n  ]"
    yield b"\n}\n"


def _kept_items(old: OldGraph, text: bytes, key: str) -> Callable[[list[dict]], Iterator[bytes]] | None:
    """A function that gives the text of items kept from the old list for ``key``, neighbours in one piece;
    None when the old text does not have the expected layout."""
    if key == "links" and "edges" in old.data:
        if "links" in old.data:
            return None  # the old edges come from two lists
        key = "edges"
    items = old.data.get(key)
    head = f'\n  "{key}": [\n'.encode()
    start = text.find(head) + len(head)
    if start < len(head) or not isinstance(items, list):
        return None
    ends = [m.end() for m in _ITEM_END.finditer(text, start, text.find(b"\n  ]", start))]
    if len(ends) != len(items):
        return None

    def texts(kept: list[dict]) -> Iterator[bytes]:
        at = 0
        run_start = run_end = -1
        for item in kept:
            while items[at] is not item:
                at += 1
            begin = ends[at - 1] + 2 if at else start
            if begin != run_end + 2:
                if run_start >= 0:
                    yield text[run_start:run_end]
                run_start = begin
            run_end = ends[at]
            at += 1
        if run_start >= 0:
            yield text[run_start:run_end]

    return texts


def write_graph(path: Path, data: dict, old: OldGraph | None = None) -> str:
    """Write ``data`` as graph.json, with a name for its content as the first entry; returns the name.
    ``old``: what was parsed from ``path`` as it is now."""
    old_text = path.read_bytes() if old is not None else b""
    digest = hashlib.sha1()
    head = f'{{\n  "{STATE_KEY}": "'.encode()
    with path.open("wb", buffering=1 << 22) as out:
        out.write(head + _NO_NAME.encode() + b'",')
        opening = True
        for piece in json_pieces(data, old, old_text):
            if opening:
                piece = piece[1:]  # the brace is written
                opening = False
            digest.update(piece)
            out.write(piece)
        name = digest.hexdigest()[: len(_NO_NAME)]
        out.seek(len(head))
        out.write(name.encode())
    return name
