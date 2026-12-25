"""The two hash caches (manifest_hashes.json, cache/stat-index.json) must notice every changed file, survive
any content on disk, and stay portable; and a failed save or an unreadable graph.json must be said."""
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from graphify import cache as cache_mod
from graphify import detect as detect_mod
from graphify.detect import save_manifest
from graphify.watch import _rebuild_code

_OLD_NS = 1_600_000_000 * 10**9


@pytest.fixture(autouse=True)
def _fresh_stat_index():
    def reset():
        cache_mod._stat_index = {}
        cache_mod._stat_index_root = None
        cache_mod._stat_index_dirty = False

    reset()
    yield
    reset()


@pytest.fixture
def settled(monkeypatch):
    """The files of these tests are seconds old; the racy window would hide what the stamp decides."""
    monkeypatch.setattr(detect_mod, "_HASH_RACY_NS", -(10**12))


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode())
    os.utime(path, ns=(_OLD_NS, _OLD_NS))


def _change_in_place(path: Path) -> None:
    _write(path, "v = 2\n")


def _change_by_replace(path: Path) -> None:
    other = path.with_name("other.tmp")
    _write(other, "v = 2\n")
    os.replace(other, path)


def _change_by_copy(path: Path) -> None:
    source = path.with_name("source.tmp")
    _write(source, "v = 2\n")
    shutil.copy2(source, path)
    source.unlink()


CHANGES = [_change_in_place, _change_by_replace, _change_by_copy]


def _saved(root: Path, files: dict, **kwargs) -> dict:
    manifest = root / "out" / "manifest.json"
    save_manifest(files, str(manifest), kind="ast", root=root, **kwargs)
    return json.loads(manifest.read_text(encoding="utf-8"))


@pytest.mark.parametrize("change", CHANGES)
def test_manifest_sees_a_change_with_equal_size_and_mtime(tmp_path, settled, change):
    root = tmp_path.resolve()
    f = root / "a.py"
    _write(f, "v = 1\n")
    files = {"code": [str(f)]}
    before = _saved(root, files)["a.py"]
    time.sleep(0.05)
    change(f)
    assert (f.stat().st_size, f.stat().st_mtime_ns) == (6, _OLD_NS)
    after = _saved(root, files)["a.py"]
    assert after["ast_hash"] == detect_mod._md5_file(f) != before["ast_hash"]


@pytest.mark.parametrize("change", CHANGES)
def test_ast_cache_sees_a_change_with_equal_size_and_mtime(tmp_path, change):
    f = tmp_path / "a.py"
    _write(f, "v = 1\n")
    before = cache_mod.file_hash(f, tmp_path)
    assert cache_mod.file_hash(f, tmp_path) == before
    time.sleep(0.05)
    change(f)
    after = cache_mod.file_hash(f, tmp_path)
    cache_mod._stat_index.clear()
    assert after == cache_mod.file_hash(f, tmp_path) != before


def test_an_unchanged_file_is_not_read_again(tmp_path, settled, monkeypatch):
    root = tmp_path.resolve()
    f = root / "a.py"
    _write(f, "v = 1\n")
    files = {"code": [str(f)]}
    _saved(root, files)
    digest = cache_mod.file_hash(f, root)
    f.read_bytes()  # reading a file is no change
    reads = []
    monkeypatch.setattr(detect_mod, "_md5_file", lambda p: reads.append(p) or "")
    monkeypatch.setattr(Path, "read_bytes", lambda p: reads.append(p) or b"")
    _saved(root, files)
    assert cache_mod.file_hash(f, root) == digest
    assert reads == []


def test_hash_cache_is_dropped_when_the_extractor_changes(tmp_path, settled, monkeypatch):
    root = tmp_path.resolve()
    f = root / "a.py"
    _write(f, "v = 1\n")
    files = {"code": [str(f)]}
    _saved(root, files)
    monkeypatch.setattr(cache_mod, "extractor_fingerprint", lambda: "another extractor")
    read = []
    real = detect_mod._md5_file
    monkeypatch.setattr(detect_mod, "_md5_file", lambda p: read.append(Path(p).name) or real(p))
    _saved(root, files)
    _saved(root, files)
    assert read == ["a.py"]


def test_hash_cache_names_files_like_the_manifest(tmp_path, settled):
    root = (tmp_path / "proj").resolve()
    (root / "pkg").mkdir(parents=True)
    outside = tmp_path.resolve() / "outside.py"
    _write(root / "pkg" / "a.py", "v = 1\n")
    _write(outside, "v = 1\n")
    manifest = _saved(root, {"code": [str(root / "pkg" / "a.py"), str(outside)]})
    text = (root / "out" / detect_mod._HASH_CACHE_NAME).read_text(encoding="utf-8")
    assert set(json.loads(text)["entries"]) == set(manifest) == {"pkg/a.py", str(outside)}


def _odd_entries(good: list) -> list:
    stamp, digest, hashed_at = good
    return [
        [stamp, digest, "yesterday"],
        [stamp, digest, None],
        [stamp, 5, hashed_at],
        [stamp, "", hashed_at],
        [None, digest, hashed_at],
        [stamp, digest],
        {"stamp": stamp},
        "text",
        None,
        [stamp[1], stamp[0], digest, "yesterday"],  # the layout of version 1, hand edited
    ]


def test_odd_hash_cache_entries_are_ignored_and_rewritten(tmp_path, settled):
    root = tmp_path.resolve()
    f = root / "a.py"
    _write(f, "v = 1\n")
    files = {"code": [str(f)]}
    want = _saved(root, files)
    sidecar = root / "out" / detect_mod._HASH_CACHE_NAME
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    good = data["entries"]["a.py"]
    for odd in _odd_entries(good):
        sidecar.write_text(json.dumps({**data, "entries": {"a.py": odd}}), encoding="utf-8")
        assert _saved(root, files) == want
        assert json.loads(sidecar.read_text(encoding="utf-8"))["entries"]["a.py"][:2] == good[:2], odd


@pytest.mark.parametrize(
    "content", [b"\xff\xfe\x00", b"[" * 200_000, b"[]", b"5", b'{"entries": 1}', b""],
    ids=["not-utf8", "too-deep", "list", "number", "no-entries", "empty"],
)
def test_an_unreadable_sidecar_is_ignored_and_rewritten(tmp_path, content):
    root = tmp_path.resolve()
    f = root / "a.py"
    _write(f, "v = 1\n")
    files = {"code": [str(f)]}
    want = _saved(root, files)
    sidecar = root / "out" / detect_mod._HASH_CACHE_NAME
    sidecar.write_bytes(content)
    assert _saved(root, files) == want
    assert set(json.loads(sidecar.read_text(encoding="utf-8"))["entries"]) == {"a.py"}

    digest = cache_mod.file_hash(f, root)
    index = cache_mod._stat_index_file(root)
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(content)
    cache_mod._stat_index_root = None
    assert cache_mod.file_hash(f, root) == digest
    cache_mod._flush_stat_index()
    assert any(Path(k).name == "a.py" for k in json.loads(index.read_text(encoding="utf-8")))


def test_odd_stat_index_entries_are_ignored(tmp_path):
    f = tmp_path / "a.py"
    _write(f, "v = 1\n")
    digest = cache_mod.file_hash(f, tmp_path)
    (key,) = [k for k in cache_mod._stat_index if k != "_fingerprint"]
    stamp = cache_mod._stat_index[key]["stamp"]
    for odd in ([1, 2], "text", 7, {"stamp": stamp}, {"stamp": stamp, "hash": 5}):
        cache_mod._stat_index[key] = odd
        assert cache_mod.file_hash(f, tmp_path) == digest


def test_a_manifest_that_is_no_object_is_replaced(tmp_path):
    root = tmp_path.resolve()
    _write(root / "a.py", "v = 1\n")
    files = {"code": [str(root / "a.py")]}
    want = _saved(root, files)
    (root / "out" / "manifest.json").write_text("[1]", encoding="utf-8")
    assert _saved(root, files) == want


# --- a denied create ---------------------------------------------------------------------------


class _StillRetrying(BaseException):
    """Raised past every ``except Exception`` when a denied create is tried over and over."""


@pytest.fixture
def denied_creates(monkeypatch):
    tries = []
    real = os.open

    def deny(path, flags, *args, **kwargs):
        if not flags & os.O_CREAT:
            return real(path, flags, *args, **kwargs)
        tries.append(path)
        if len(tries) > 20:
            raise _StillRetrying
        raise PermissionError(13, "denied", str(path))

    monkeypatch.setattr(os, "open", deny)
    return tries


def test_a_denied_cache_write_fails_at_once(tmp_path, denied_creates):
    _write(tmp_path / "a.py", "v = 1\n")
    with pytest.raises(PermissionError):
        cache_mod.save_cached(tmp_path / "a.py", {"nodes": [], "edges": []}, tmp_path)
    assert len(denied_creates) == 1
    cache_mod._flush_stat_index()
    assert len(denied_creates) == 2


# --- what `update` tells its caller ------------------------------------------------------------


@pytest.fixture
def built(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / f"{name}.py").write_text(f"def {name}():\n    return 1\n", encoding="utf-8")
    assert _rebuild_code(root, no_cluster=True, out_dir=tmp_path / "out", acquire_lock=False)
    return root, tmp_path / "out"


@pytest.mark.parametrize("content", ["{torn", "[]", '{"nodes": [{"label": "no id"}]}'])
def test_update_of_some_files_never_replaces_an_unreadable_graph(built, capsys, content):
    root, out = built
    graph = out / "graphify-out" / "graph.json"
    graph.write_text(content, encoding="utf-8")
    update = {"no_cluster": True, "out_dir": out, "acquire_lock": False}
    assert not _rebuild_code(root, changed_paths=[root / "a.py"], **update)
    assert graph.read_text(encoding="utf-8") == content
    assert "graph.json cannot be updated in place" in capsys.readouterr().err

    assert _rebuild_code(root, **update), "a full update repairs it"
    sources = {n.get("source_file") for n in json.loads(graph.read_text(encoding="utf-8"))["nodes"]}
    assert sources == {"a.py", "b.py", "c.py"}


@pytest.mark.parametrize("no_cluster", [True, False])
def test_a_manifest_that_cannot_be_saved_is_reported(built, monkeypatch, capsys, no_cluster):
    root, out = built

    def broken(*args, **kwargs):
        raise OSError(28, "no space")

    monkeypatch.setattr(detect_mod, "save_manifest", broken)
    (root / "a.py").write_text("def changed():\n    return 2\n", encoding="utf-8")
    assert _rebuild_code(
        root, changed_paths=[root / "a.py"], no_cluster=no_cluster, out_dir=out, acquire_lock=False
    )
    assert "manifest.json was not saved (OSError: [Errno 28] no space)" in capsys.readouterr().err
