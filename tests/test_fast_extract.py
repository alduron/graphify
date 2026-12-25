"""Speed-path guards: the fast code must give the same answers as the plain code."""
import fnmatch
import os
from collections import Counter
from pathlib import Path

import pytest

from graphify import detect as detect_mod
from graphify import extract as extract_mod
from graphify.detect import _is_ignored, detect
from graphify.py_modules import PyModules
from graphify.resolve_state import Reads


def _reference_is_ignored(path, root, patterns):
    """The pre-optimisation algorithm (per-pattern fnmatch, relative_to per pattern)."""

    def _eval(target):
        def _matches(rel, p, anchored):
            if anchored:
                return fnmatch.fnmatch(rel, p)
            parts = rel.split("/")
            if fnmatch.fnmatch(rel, p):
                return True
            if fnmatch.fnmatch(target.name, p):
                return True
            for i, part in enumerate(parts):
                if fnmatch.fnmatch(part, p):
                    return True
                if fnmatch.fnmatch("/".join(parts[: i + 1]), p):
                    return True
            return False

        result = False
        for anchor, pattern in patterns:
            negated = pattern.startswith("!")
            raw = pattern[1:] if negated else pattern
            anchored = raw.startswith("/")
            p = raw.strip("/")
            if not p:
                continue
            matched = False
            if anchored:
                try:
                    rel_anchor = str(target.relative_to(anchor)).replace(os.sep, "/")
                    matched = _matches(rel_anchor, p, True)
                except ValueError:
                    pass
            else:
                try:
                    rel = str(target.relative_to(root)).replace(os.sep, "/")
                    matched = _matches(rel, p, False)
                except ValueError:
                    pass
                if not matched and anchor != root:
                    try:
                        rel_anchor = str(target.relative_to(anchor)).replace(os.sep, "/")
                        matched = _matches(rel_anchor, p, False)
                    except ValueError:
                        pass
            if matched:
                result = not negated
        return result

    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return _eval(path)
    ancestor = root
    for part in rel_parts[:-1]:
        ancestor = ancestor / part
        if _eval(ancestor):
            return True
    return _eval(path)


PATTERNS = [
    "*.log",
    "build/",
    "/top.txt",
    "docs/*.md",
    "!docs/keep.md",
    "**/gen/*",
    "src/[ab]*.py",
    "?x.c",
    "/",
    "!",
    "vendor",
    "!vendor/keep",
]

PATHS = [
    "a.log",
    "src/a.log",
    "build/out.o",
    "src/build/out.o",
    "top.txt",
    "sub/top.txt",
    "docs/readme.md",
    "docs/keep.md",
    "docs/deep/x.md",
    "src/gen/y.py",
    "src/alpha.py",
    "src/zeta.py",
    "ax.c",
    "sub/bx.c",
    "vendor/lib.py",
    "vendor/keep/lib.py",
    "README",
]


def test_ignore_results_equal_over_pattern_table(tmp_path):
    root = tmp_path / "proj"
    sub = root / "src"
    patterns = [(root, p) for p in PATTERNS] + [(sub, "zeta*"), (sub, "/alpha.py")]
    cache: dict = {}
    for rel in PATHS:
        path = root / rel
        want = _reference_is_ignored(path, root, patterns)
        assert _is_ignored(path, root, patterns) == want, rel
        assert _is_ignored(path, root, patterns, _cache=cache) == want, rel
    outside = tmp_path / "elsewhere" / "a.log"
    assert _is_ignored(outside, root, patterns) == _reference_is_ignored(outside, root, patterns)


def test_ignore_prepared_patterns_follow_list_changes(tmp_path):
    root = tmp_path
    patterns = [(root, "*.log")]
    assert _is_ignored(root / "a.log", root, patterns)
    patterns.append((root, "!a.log"))
    assert not _is_ignored(root / "a.log", root, patterns)


def _tree(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("some words here\n", encoding="utf-8")
    return tmp_path


def test_detect_skips_count_words_when_disabled(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    calls = []
    real = detect_mod.count_words
    monkeypatch.setattr(detect_mod, "count_words", lambda p: calls.append(p) or real(p))
    skipped = detect(root, count_corpus_words=False)
    assert calls == []
    assert skipped["total_words"] == 0
    assert skipped["warning"] is None
    counted = detect(root)
    assert calls and counted["total_words"] > 0
    assert skipped["files"] == counted["files"]


def test_resolve_called_once_per_distinct_path(tmp_path, monkeypatch):
    (tmp_path / "a.ts").write_text(
        "import { b } from './b';\nexport function a() { return b(); }\n", encoding="utf-8"
    )
    (tmp_path / "b.ts").write_text("export function b() { return 1; }\n", encoding="utf-8")
    paths = [tmp_path / "a.ts", tmp_path / "b.ts"]
    seen: Counter = Counter()
    real = Path.resolve

    def counting(self, *a, **k):
        seen[str(self)] += 1
        return real(self, *a, **k)

    extract_mod._RESOLVE_MEMO.clear()
    nodes: list = []
    edges: list = []
    monkeypatch.setattr(Path, "resolve", counting)
    extract_mod._augment_symbol_resolution_edges(
        paths, nodes, edges, tmp_path, PyModules([]), Reads(), extract_mod.Surroundings()
    )
    monkeypatch.undo()
    for p in paths:
        assert seen[str(p)] <= 1, (str(p), seen[str(p)])
    assert max(seen.values(), default=0) <= 1
    assert extract_mod._rp(paths[0]) == real(paths[0])
