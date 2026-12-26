"""Speed paths of `graphify update` / detect(): the fast code must give the same answers as the plain code."""
import json
import os
import random
import time
from pathlib import Path

import pytest

from graphify import detect as detect_mod
from graphify import graph_text
from graphify.detect import (
    _FastIgnore,
    _is_ignored,
    _is_nested_repo_root,
    _is_noise_dir,
    _load_graphifyignore,
    classify_file,
    detect,
    load_manifest,
    save_manifest,
)
from graphify.watch import (
    _canonical_equal,
    _canonical_graph_for_compare,
    _rebuild_code,
    _relativize_source_files,
    _resolved_set,
)

NAMES = ["alpha", "beta", "gen", "build", "keep", "vendor", "src", "docs", "x", "Mixed"]
EXTS = [".py", ".log", ".md", ".c", ".txt", ""]


def _random_patterns(rng, root):
    out = []
    forms = [
        "{n}", "{n}/", "/{n}", "/{n}/", "*{e}", "!{n}", "!/{n}", "{n}*", "?{n}", "{n}/{m}", "**/{n}/*",
        "[ab]*", "{n}{e}", "/{n}/{m}", "!{n}/{m}", "*", "!*{e}", "{n}/*{e}",
    ]
    anchors = [root, root, root, root.parent, root / "src", root / "docs"]
    for _ in range(rng.randint(8, 30)):
        text = rng.choice(forms).format(n=rng.choice(NAMES), m=rng.choice(NAMES), e=rng.choice(EXTS) or ".py")
        out.append((rng.choice(anchors), text))
    return out


def _make_tree(rng, root, depth=0):
    root.mkdir(exist_ok=True)
    for _ in range(rng.randint(2, 5)):
        name = rng.choice(NAMES) + rng.choice(EXTS)
        if not (root / name).is_dir():
            (root / name).write_text("x", encoding="utf-8")
    if depth < 3:
        for _ in range(rng.randint(1, 3)):
            sub = root / rng.choice(NAMES)
            if not sub.is_file():
                _make_tree(rng, sub, depth + 1)


@pytest.mark.parametrize("seed", range(40))
def test_fast_ignore_equals_is_ignored_over_random_trees(tmp_path, seed):
    rng = random.Random(seed)
    root = tmp_path / "proj"
    _make_tree(rng, root)
    patterns = _random_patterns(rng, root)
    fast = _FastIgnore(root, patterns)
    below = any(a in (root / "src", root / "docs") for a, _ in patterns)
    assert fast.usable == (not below)
    if below:
        return  # a pattern anchored below the root stays with the plain evaluator
    checked = 0

    def walk(directory, mask, rel_dir):
        nonlocal checked
        for entry in sorted(directory.iterdir()):
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            child_mask = fast.unanchored(mask, entry.name, rel)
            got = fast.decide(child_mask, rel)
            want = _is_ignored(entry, root, patterns)
            assert got == want, (seed, rel, patterns)
            checked += 1
            if entry.is_dir() and not want:
                walk(entry, child_mask, rel)

    walk(root, fast.base_mask, "")
    assert checked


def test_fast_ignore_anchor_above_root_components(tmp_path):
    """A pattern anchored above the root sees the components between the anchor and the root."""
    top = tmp_path / "outer"
    root = top / "vendor" / "proj"
    root.mkdir(parents=True)
    (root / "a.py").write_text("x", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "b.py").write_text("x", encoding="utf-8")
    for patterns in ([(top, "vendor")], [(top, "/vendor/proj/sub")], [(top, "vendor/proj"), (root, "!sub")], [(top, "*or")]):
        fast = _FastIgnore(root, patterns)
        for rel in ("a.py", "sub", "sub/b.py"):
            path = root / rel
            parent_mask = fast.base_mask
            parts = rel.split("/")
            for i, part in enumerate(parts):
                sofar = "/".join(parts[: i + 1])
                mask = fast.unanchored(parent_mask, part, sofar)
                if i < len(parts) - 1:
                    parent_mask = mask
                    if fast.decide(mask, sofar):
                        break  # the walk never descends into an ignored directory
                    continue
                assert fast.decide(mask, sofar) == _is_ignored(path, root, patterns), (patterns, rel)


def _reference_files(root, patterns):
    """The pre-optimisation walk: every file tested with _is_ignored."""
    found = []
    cache = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames
            if not _is_noise_dir(d, dp) and not _is_nested_repo_root(dp / d)
            and not _is_ignored(dp / d, root, patterns, _cache=cache)
        ]
        for f in filenames:
            p = dp / f
            if not _is_ignored(p, root, patterns, _cache=cache) and classify_file(p):
                found.append(str(p))
    return sorted(found)


@pytest.mark.parametrize("seed", range(12))
def test_detect_file_lists_equal_reference_walk(tmp_path, seed):
    rng = random.Random(1000 + seed)
    root = (tmp_path / "proj").resolve()
    _make_tree(rng, root)
    (root / ".gitignore").write_text("\n".join(t for _, t in _random_patterns(rng, root)[:6]) + "\n", encoding="utf-8")
    excludes = [t for _, t in _random_patterns(rng, root)[:5]]
    patterns = _load_graphifyignore(root) + [(root, t) for t in excludes]
    got = detect(root, extra_excludes=excludes)
    flat = sorted(f for files in got["files"].values() for f in files)
    want = [p for p in _reference_files(root, patterns) if Path(p).name not in detect_mod._SKIP_FILES]
    # classify may route to different buckets, so compare the union (and sensitive skips are excluded).
    want = [p for p in want if not detect_mod._is_sensitive(Path(p))]
    assert flat == sorted(want)


def test_detect_without_word_count_matches_with(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "n.md").write_text("some words\n", encoding="utf-8")
    full = detect(tmp_path)
    lean = detect(tmp_path, count_corpus_words=False)
    assert full["files"] == lean["files"]
    assert lean["total_words"] == 0


# --- JSON text ---------------------------------------------------------------------------------

FIXTURES = [
    {"a": 1},
    {"nodes": [], "links": [], "hyperedges": []},
    {"nodes": [{"id": "x", "n": 1, "f": 1.5, "b": True, "z": None, "u": "caf\u00e9 \u4e2d \"q\" \\ \n\t"}], "links": []},
    {"nodes": [{"id": "x", "tags": [1, 2, {"k": [3]}], "sub": {"a": "b"}}, {}, "str", 5, [1, [2, 3]], [], {"e": []}]},
    {"nodes": [{"id": "x", "big": 10**20, "neg": -0.0, "nan": float("nan"), "inf": float("inf")}]},
    {"hyperedges": [{"id": "h", "nodes": ["a", "b"]}], "input_tokens": 0, "output_tokens": 0, "meta": {"k": {"j": 1}}},
    {"empty_dict": {}, "empty_list": [], "scalar": "s", "list_of_scalars": ["a", "b", 3]},
    {"nodes": [{"id": "x", "t": (1, 2)}]},
    {"nodes": [{1: "int key", "id": "x"}]},
]


def _json_text(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _json_text_fast(data):
    return b"".join(graph_text.json_pieces(data)).decode("utf-8")


@pytest.mark.parametrize("data", FIXTURES, ids=range(len(FIXTURES)))
def test_json_text_fast_is_byte_equal(data):
    assert _json_text_fast(data) == _json_text(data)


def test_json_text_fast_empty_and_nonstring_top():
    assert _json_text_fast({}) == _json_text({})
    assert _json_text_fast({1: [{"a": 1}]}) == _json_text({1: [{"a": 1}]})


# --- canonical compare -------------------------------------------------------------------------


def _orig_equal(a, b):
    try:
        return (
            json.dumps(_canonical_graph_for_compare(a), sort_keys=True, ensure_ascii=False)
            == json.dumps(_canonical_graph_for_compare(b), sort_keys=True, ensure_ascii=False)
        )
    except Exception:
        return False


def _graph(n):
    return {
        "directed": False,
        "nodes": [{"id": f"n{i}", "source_file": f"f{i % 3}.py", "label": f"l{i}"} for i in range(n)],
        "links": [{"source": f"n{i}", "target": f"n{(i + 1) % n}", "relation": "calls", "source_file": "f0.py"} for i in range(n)],
        "hyperedges": [],
        "built_at_commit": "aaa",
    }


def test_canonical_equal_matches_original_over_mutations():
    rng = random.Random(7)
    import copy

    base = _graph(20)
    cases = []
    cases.append((base, copy.deepcopy(base)))
    shuffled = copy.deepcopy(base)
    rng.shuffle(shuffled["nodes"])
    rng.shuffle(shuffled["links"])
    cases.append((base, shuffled))
    commit = copy.deepcopy(base)
    commit["built_at_commit"] = "bbb"
    cases.append((base, commit))
    changed = copy.deepcopy(base)
    changed["nodes"][3]["label"] = "different"
    cases.append((base, changed))
    dup = copy.deepcopy(base)
    dup["links"].append(dict(dup["links"][0]))
    cases.append((base, dup))
    missing = copy.deepcopy(base)
    missing["nodes"].pop()
    cases.append((base, missing))
    extra_key = copy.deepcopy(base)
    extra_key["note"] = 1
    cases.append((base, extra_key))
    swapped = copy.deepcopy(base)
    swapped["nodes"][0], swapped["nodes"][1] = swapped["nodes"][1], dict(swapped["nodes"][0], label="zz")
    cases.append((base, swapped))
    edges_key = copy.deepcopy(base)
    edges_key["edges"] = edges_key.pop("links")
    cases.append((base, edges_key))
    float_vs_int = copy.deepcopy(base)
    float_vs_int["nodes"][0]["w"] = 1
    other = copy.deepcopy(float_vs_int)
    other["nodes"][0]["w"] = 1.0
    cases.append((float_vs_int, other))
    for a, b in cases:
        assert _canonical_equal(a, b) == _orig_equal(a, b)


def test_canonical_equal_shared_objects_skip_serialising():
    """Elements both sides hold by identity are equal without being dumped; unique ones still decide."""
    existing = _graph(50)
    kept_nodes = [n for n in existing["nodes"] if n["source_file"] != "f1.py"]
    fresh = [{"id": "n1", "source_file": "f1.py", "label": "l1"}, {"id": "n4", "source_file": "f1.py", "label": "l4"}]
    candidate_same = dict(existing, nodes=fresh + kept_nodes, links=list(existing["links"]))
    # the fresh nodes equal the dropped ones except order, so the graphs are equal
    dropped = [n for n in existing["nodes"] if n["source_file"] == "f1.py"]
    assert len(dropped) > 2
    assert _canonical_equal(existing, candidate_same) == _orig_equal(existing, candidate_same) is False
    candidate_equal = dict(existing, nodes=[dict(n) for n in dropped] + kept_nodes, links=list(existing["links"]))
    assert _canonical_equal(existing, candidate_equal) is True
    assert _orig_equal(existing, candidate_equal) is True


# --- relativize, resolve -----------------------------------------------------------------------


def test_relativize_memo_matches_plain_rewrite(tmp_path):
    root = tmp_path.resolve()
    (root / "a.py").write_text("x", encoding="utf-8")
    payload = {
        "nodes": [
            {"id": "1", "source_file": str(root / "a.py")},
            {"id": "2", "source_file": str(root / "a.py")},
            {"id": "3", "source_file": "rel/b.py"},
            {"id": "4", "source_file": str(tmp_path.parent / "elsewhere" / "c.py")},
            {"id": "5"},
        ],
        "edges": [{"source": "1", "target": "2", "source_file": str(root / "a.py")}],
        "hyperedges": [],
    }
    touched = set()
    changed = _relativize_source_files(payload, root, touched)
    assert changed == 3
    assert [n.get("source_file") for n in payload["nodes"]][:3] == ["a.py", "a.py", "rel/b.py"]
    assert payload["nodes"][3]["source_file"].endswith("c.py") and os.path.isabs(payload["nodes"][3]["source_file"])
    assert payload["edges"][0]["source_file"] == "a.py"
    assert touched == {id(payload["nodes"][0]), id(payload["nodes"][1]), id(payload["edges"][0])}


def test_resolved_set_equals_resolve(tmp_path):
    (tmp_path / "d" / "e").mkdir(parents=True)
    paths = []
    for rel in ("a.py", "d/b.py", "d/e/c.py"):
        p = tmp_path / rel
        p.write_text("x", encoding="utf-8")
        paths.append(p)
    try:
        (tmp_path / "link.py").symlink_to(tmp_path / "a.py")
        paths.append(tmp_path / "link.py")
    except OSError:
        pass  # no symlink privilege on this machine
    assert _resolved_set(paths) == {p.resolve() for p in paths}


# --- manifest ----------------------------------------------------------------------------------


def _manifest_files(tmp_path, n=4):
    files = []
    for i in range(n):
        p = tmp_path / f"f{i}.py"
        p.write_text(f"v = {i}\n", encoding="utf-8")
        old = time.time() - 3600
        os.utime(p, (old, old))
        files.append(str(p))
    return {"code": files}


def _plain_save_manifest_text(files, manifest_path, kind, root):
    """The manifest the pre-optimisation save_manifest would write (hash every file)."""
    existing = load_manifest(manifest_path, root=root)
    out = {}
    for f, entry in existing.items():
        if Path(f).exists():
            out[f] = entry
    for f in [x for lst in files.values() for x in lst]:
        st = Path(f).stat()
        h = detect_mod._md5_file(Path(f))
        prev = existing.get(f, {}) or {}
        entry = {"mtime": st.st_mtime}
        entry["ast_hash"] = h if kind in ("ast", "both") else prev.get("ast_hash", "")
        if kind in ("semantic", "both"):
            entry["semantic_hash"] = h
        else:
            entry["semantic_hash"] = prev.get("semantic_hash", "") if h == prev.get("ast_hash", "") else ""
        out[f] = entry
    rel = {detect_mod._to_relative_for_storage(k, root): v for k, v in out.items()}
    return json.dumps(rel, indent=2)


def test_save_manifest_bytes_equal_plain_and_hash_cache_reused(tmp_path, monkeypatch):
    monkeypatch.setattr(detect_mod, "_HASH_RACY_NS", -1)  # the files were changed a moment ago
    root = tmp_path.resolve()
    files = _manifest_files(root)
    mpath = str(root / "out" / "manifest.json")
    save_manifest(files, mpath, kind="both", root=root)
    first = Path(mpath).read_text(encoding="utf-8")
    assert first == _plain_save_manifest_text(files, mpath, "both", root)
    cache = root / "out" / detect_mod._HASH_CACHE_NAME
    assert cache.exists()

    # change one file's content: the others must not be re-read.
    calls = []
    real = detect_mod._md5_file
    monkeypatch.setattr(detect_mod, "_md5_file", lambda p: (calls.append(Path(p).name), real(p))[1])
    changed = Path(files["code"][1])
    changed.write_text("v = 'changed'\n", encoding="utf-8")
    old = time.time() - 1800
    os.utime(changed, (old, old))
    expected = _plain_save_manifest_text(files, mpath, "ast", root)
    calls.clear()
    save_manifest(files, mpath, kind="ast", root=root)
    assert calls == ["f1.py"]
    assert Path(mpath).read_text(encoding="utf-8") == expected


def test_hash_cache_distrusts_a_fresh_write_and_bad_cache(tmp_path):
    root = tmp_path.resolve()
    p = root / "fresh.py"
    p.write_text("a = 1\n", encoding="utf-8")  # mtime is now: racy, must be re-hashed every time
    mpath = str(root / "m.json")
    files = {"code": [str(p)]}
    save_manifest(files, mpath, kind="ast", root=root)
    p.write_text("a = 2\n", encoding="utf-8")  # same size, same tick possible
    save_manifest(files, mpath, kind="ast", root=root)
    entry = json.loads(Path(mpath).read_text(encoding="utf-8"))["fresh.py"]
    assert entry["ast_hash"] == detect_mod._md5_file(p)
    cache = root / detect_mod._HASH_CACHE_NAME
    cache.write_text("{not json", encoding="utf-8")
    save_manifest(files, mpath, kind="ast", root=root)
    assert json.loads(cache.read_text(encoding="utf-8"))["version"] == detect_mod._HASH_CACHE_VERSION
    cache.write_text(json.dumps({"version": 999, "entries": {str(p): [0, 0, "x", 0]}}), encoding="utf-8")
    save_manifest(files, mpath, kind="ast", root=root)
    entry = json.loads(Path(mpath).read_text(encoding="utf-8"))["fresh.py"]
    assert entry["ast_hash"] == detect_mod._md5_file(p)


def test_an_update_hashes_what_it_read_and_no_more(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    files = _manifest_files(root)
    mpath = str(root / "m.json")
    save_manifest(files, mpath, kind="ast", root=root)
    before = json.loads(Path(mpath).read_text(encoding="utf-8"))
    read, overlooked, new = files["code"][0], files["code"][1], root / "new.py"
    for path in (read, overlooked, new):
        Path(path).write_text("v = 'changed'\n", encoding="utf-8")
    files["code"].append(str(new))
    real, hashed = detect_mod._md5_file, []
    monkeypatch.setattr(detect_mod, "_md5_file", lambda p: hashed.append(p.name) or real(p))
    save_manifest(files, mpath, kind="ast", root=root, changed={read})
    assert sorted(hashed) == ["f0.py", "new.py"]
    after = json.loads(Path(mpath).read_text(encoding="utf-8"))
    assert after["f0.py"]["ast_hash"] != before["f0.py"]["ast_hash"] and set(after) == {*before, "new.py"}
    # The caller did not name this one: nobody extracted it, so it must still show as changed.
    assert after["f1.py"] == before["f1.py"]
    found = detect_mod.detect_incremental(root, mpath, kind="ast")
    assert [Path(f).name for f in found["new_files"]["code"] if f.endswith(".py")] == ["f1.py"]


def test_papers_are_told_from_documents_side_by_side(tmp_path):
    for i in range(40):
        (tmp_path / f"d{i}.md").write_text("# Notes\n", encoding="utf-8")
    (tmp_path / "attention.md").write_text(
        "# Abstract\n\nWe propose a new method. See [1] and [23].\n"
        "This work was published in the Journal of AI. ArXiv preprint.\n"
        "See Equation 3 for details. \\cite{vaswani2017}.\n", encoding="utf-8",
    )
    files = detect(tmp_path)["files"]
    assert [Path(f).name for f in files["paper"]] == ["attention.md"] and len(files["document"]) == 40


def test_a_graph_is_read_like_json_with_equal_strings_held_once(tmp_path):
    graph = {"nodes": [{"id": "a file", "n": i, "in": ["a", {"b": None}]} for i in range(3)], "links": [], "x": 1.5}
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(graph), encoding="utf-8")
    got = graph_text.read_graph(path)
    assert got == graph
    assert len({id(n["id"]) for n in got["nodes"]}) == 1


def test_hash_cache_is_bounded_to_current_files(tmp_path):
    root = tmp_path.resolve()
    files = _manifest_files(root, 5)
    mpath = str(root / "m.json")
    save_manifest(files, mpath, kind="ast", root=root)
    Path(files["code"][4]).unlink()
    files["code"].pop()
    save_manifest(files, mpath, kind="ast", root=root)
    entries = json.loads((root / detect_mod._HASH_CACHE_NAME).read_text(encoding="utf-8"))["entries"]
    assert sorted(Path(k).name for k in entries) == ["f0.py", "f1.py", "f2.py", "f3.py"]


# --- the update itself -------------------------------------------------------------------------


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _fixture_tree(root):
    _write(root, "pkg/a.py", "from pkg.b import helper\n\n\ndef run():\n    return helper()\n")
    _write(root, "pkg/b.py", "def helper():\n    return 1\n")
    _write(root, "pkg/c.py", "class C:\n    def go(self):\n        return 2\n")
    _write(root, "notes.md", "# Title\n\ntext\n")
    _write(root, ".gitignore", "*.log\nbuild/\n")
    _write(root, "build/x.py", "def ignored():\n    pass\n")
    return root


def _nodes_edges(out):
    data = json.loads((out / "graphify-out" / "graph.json").read_text(encoding="utf-8"))
    return (
        sorted(json.dumps(n, sort_keys=True) for n in data["nodes"]),
        sorted(json.dumps(e, sort_keys=True) for e in data["links"]),
    )


def test_update_json_text_always_equals_plain_text(tmp_path, monkeypatch):
    """Every graph.json the update writes is byte-equal to what the plain encoder would write, also where it
    copies the text of unchanged items."""
    root = _fixture_tree(tmp_path / "proj")
    name = "Caf" + chr(0xE9)
    _write(root, "pkg/names.py", f'class {name}:\n    """{name} \\u2192 }}\n    ]"""\n\n    def go(self):\n        return 1\n')
    out = tmp_path / "out"
    encoded = []
    real_item = graph_text._item_text
    monkeypatch.setattr(graph_text, "_item_text", lambda item: encoded.append(1) or real_item(item))

    def check():
        text = (out / "graphify-out" / "graph.json").read_bytes().decode("utf-8")
        assert text == _json_text(json.loads(text))
        return len(encoded)

    assert _rebuild_code(root, no_cluster=True, out_dir=out, acquire_lock=False)
    full = check()
    (root / "pkg" / "b.py").write_text("def helper():\n    return 1\n\n\ndef extra():\n    return 3\n", encoding="utf-8")
    assert _rebuild_code(root, changed_paths=[root / "pkg" / "b.py"], no_cluster=True, out_dir=out, acquire_lock=False)
    assert check() - full < full, "unchanged items are copied, not encoded again"
    nodes, _ = _nodes_edges(out)
    assert any("extra" in n for n in nodes)


def test_update_one_edit_replaces_only_that_file(tmp_path):
    root = _fixture_tree(tmp_path / "proj")
    out = tmp_path / "out"
    assert _rebuild_code(root, no_cluster=True, out_dir=out, acquire_lock=False)
    before_nodes, before_edges = _nodes_edges(out)
    (root / "pkg" / "c.py").write_text("class C:\n    def go(self):\n        return 2\n\n    def more(self):\n        return 4\n", encoding="utf-8")
    assert _rebuild_code(root, changed_paths=[root / "pkg" / "c.py"], no_cluster=True, out_dir=out, acquire_lock=False)
    nodes, edges = _nodes_edges(out)
    assert len(nodes) == len(before_nodes) + 1
    assert [n for n in before_nodes if "pkg/c.py" not in n] == [n for n in nodes if "pkg/c.py" not in n]
    assert [e for e in before_edges if "pkg/c.py" not in e] == [e for e in edges if "pkg/c.py" not in e]


def test_update_without_graph_change_leaves_graph_untouched(tmp_path):
    root = _fixture_tree(tmp_path / "proj")
    out = tmp_path / "out"
    assert _rebuild_code(root, no_cluster=True, out_dir=out, acquire_lock=False)
    graph = out / "graphify-out" / "graph.json"
    # A first incremental pass settles the node order the update writes.
    assert _rebuild_code(root, changed_paths=[root / "pkg" / "b.py"], no_cluster=True, out_dir=out, acquire_lock=False)
    stamp = graph.stat().st_mtime_ns
    data = graph.read_bytes()
    time.sleep(0.02)
    assert _rebuild_code(root, changed_paths=[root / "pkg" / "b.py"], no_cluster=True, out_dir=out, acquire_lock=False)
    assert graph.read_bytes() == data
    assert graph.stat().st_mtime_ns == stamp


def test_update_deletion_and_rename_and_new_file(tmp_path):
    root = _fixture_tree(tmp_path / "proj")
    out = tmp_path / "out"
    assert _rebuild_code(root, no_cluster=True, out_dir=out, acquire_lock=False)
    (root / "pkg" / "c.py").rename(root / "pkg" / "d.py")
    _write(root, "pkg/new.py", "def fresh():\n    return 5\n")
    (root / "pkg" / "b.py").unlink()
    changed = [root / "pkg" / "c.py", root / "pkg" / "d.py", root / "pkg" / "new.py", root / "pkg" / "b.py"]
    assert _rebuild_code(root, changed_paths=changed, no_cluster=True, out_dir=out, acquire_lock=False)
    nodes, _ = _nodes_edges(out)
    blob = "\n".join(nodes)
    assert "pkg/d.py" in blob and "pkg/new.py" in blob
    assert "pkg/c.py" not in blob and "pkg/b.py" not in blob


def test_update_with_absolute_paths_in_prior_graph_takes_the_plain_comparison(tmp_path):
    """A prior graph.json that carries absolute source_file values is rewritten, so it cannot be
    compared by identity; the update must still produce the relative form."""
    root = _fixture_tree(tmp_path / "proj").resolve()
    out = tmp_path / "out"
    assert _rebuild_code(root, no_cluster=True, out_dir=out, acquire_lock=False)
    graph = out / "graphify-out" / "graph.json"
    data = json.loads(graph.read_text(encoding="utf-8"))
    for n in data["nodes"]:
        if n.get("source_file") == "pkg/c.py":
            n["source_file"] = str(root / "pkg" / "c.py")
    graph.write_text(json.dumps(data, indent=2), encoding="utf-8")
    assert _rebuild_code(root, changed_paths=[root / "pkg" / "b.py"], no_cluster=True, out_dir=out, acquire_lock=False)
    nodes = json.loads(graph.read_text(encoding="utf-8"))["nodes"]
    assert {n["source_file"] for n in nodes if "source_file" in n} >= {"pkg/c.py"}
    assert not any(os.path.isabs(n.get("source_file", "")) for n in nodes)


def test_no_cluster_update_skips_word_count(tmp_path, monkeypatch):
    root = _fixture_tree(tmp_path / "proj")
    seen = []
    real = detect_mod.detect

    def spy(*a, **kw):
        seen.append(kw.get("count_corpus_words", True))
        return real(*a, **kw)

    monkeypatch.setattr(detect_mod, "detect", spy)
    assert _rebuild_code(root, no_cluster=True, out_dir=tmp_path / "out", acquire_lock=False)
    assert seen == [False]
