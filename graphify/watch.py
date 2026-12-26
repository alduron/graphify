# monitor a folder and auto-trigger --update when files change
from __future__ import annotations
import contextlib
import json
import os
import re
import sys
import time
from collections.abc import Collection
from pathlib import Path

# Single source of truth in graphify.paths (#1423); re-exported as _GRAPHIFY_OUT.
from graphify.paths import GRAPHIFY_OUT as _GRAPHIFY_OUT
_PENDING_FILENAME = ".pending_changes"
_PENDING_DRAIN_MAX_PASSES = 20


def _queue_pending(out_dir: Path, changed_paths: list[Path]) -> None:
    """Append ``changed_paths`` to ``out_dir/.pending_changes`` (one per line).

    Used by a post-commit hook process that cannot acquire ``_rebuild_lock``
    so its change set is not silently dropped (#1059). The lock-holding
    process drains this file before and after its rebuild and merges the
    contents with its own change set.

    Opened in append mode so concurrent writers do not clobber each other on
    POSIX; each ``write()`` of a small payload is effectively atomic. A
    trailing newline is always written so partial-line corruption stays
    confined to the offending entry and is skipped on drain.
    """
    if not changed_paths:
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    pending = out_dir / _PENDING_FILENAME
    payload = "".join(f"{os.fspath(p)}\n" for p in changed_paths)
    with open(pending, "a", encoding="utf-8") as fh:
        fh.write(payload)


def _drain_pending(out_dir: Path) -> list[Path]:
    """Read + unlink ``out_dir/.pending_changes`` and return deduplicated paths.

    Returns an empty list if the file does not exist. Empty/whitespace lines
    are silently skipped so a partial concurrent write that left only a
    fragment cannot poison the merge.
    """
    pending = out_dir / _PENDING_FILENAME
    if not pending.exists():
        return []
    try:
        raw = pending.read_text(encoding="utf-8")
    except OSError:
        return []
    # Unlink BEFORE returning so a crash between read and process retains the
    # data in the next caller's view via the lines we are about to return —
    # i.e. losing the file after reading is fine, losing it before would be a
    # bug. Use missing_ok to tolerate a racing drain on platforms where
    # rename/unlink may interleave.
    with contextlib.suppress(FileNotFoundError):
        pending.unlink()
    seen: set[str] = set()
    out: list[Path] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(Path(s))
    return out


def _merge_changed_paths(*sources: "list[Path] | None") -> list[Path]:
    """Concatenate path lists, preserving order and dropping duplicates.

    Used to combine a hook process's own ``changed_paths`` with the drained
    contents of ``.pending_changes`` so the lock-holding rebuild covers
    every queued commit's worth of files (#1059).
    """
    seen: set[str] = set()
    out: list[Path] = []
    for src in sources:
        if not src:
            continue
        for p in src:
            key = os.fspath(p)
            if key in seen:
                continue
            seen.add(key)
            out.append(p)
    return out


@contextlib.contextmanager
def _rebuild_lock(out_dir: Path, *, blocking: bool = False):
    """Per-repo advisory lock around a rebuild.

    Yields True if acquired, False if another rebuild is already running and
    ``blocking`` is False. Uses fcntl.flock so the lock is released
    automatically if the process is killed (no stale-lock cleanup needed).

    While the lock is held, ``.rebuild.lock`` contains the owning PID followed
    by a newline so external pollers (publish scripts, etc.) can read it.
    On successful release the file is unlinked so downstream tooling that
    waits for the lock to clear by polling for its absence unblocks promptly.

    Falls back to a no-op yield(True) on platforms without fcntl (Windows).
    """
    try:
        import fcntl
    except ImportError:
        yield True
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / ".rebuild.lock"
    # "a+" creates the file if missing without truncating an existing holder's
    # PID payload — important because another process may have already written
    # its PID before we attempt the flock.
    fh = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    try:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fh.fileno(), flags)
        except BlockingIOError:
            yield False
            return
        acquired = True
        # Replace any prior owner's PID with ours so external readers see a
        # single parseable line, not a digit-concatenation across rebuilds.
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
        except OSError:
            pass
        yield True
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()
        # Signal "rebuild done" by removing the lock file. Only the holder
        # unlinks; a non-acquiring caller leaves the existing lock in place.
        if acquired:
            with contextlib.suppress(OSError):
                lock_path.unlink()


def _apply_resource_limits() -> None:
    """Best-effort nice + memory cap. Called from inline hook scripts.

    GRAPHIFY_REBUILD_MEMORY_LIMIT_MB caps RSS-ish memory. Uses RLIMIT_DATA on
    macOS (RLIMIT_AS is unreliable under Apple's libmalloc) and RLIMIT_AS on
    Linux. Silently skips if the platform doesn't support it.
    """
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass
    mb = os.environ.get("GRAPHIFY_REBUILD_MEMORY_LIMIT_MB", "").strip()
    if not mb:
        return
    try:
        limit = int(mb) * 1024 * 1024
    except ValueError:
        return
    try:
        import resource
        which = resource.RLIMIT_DATA if sys.platform == "darwin" else resource.RLIMIT_AS
        soft, hard = resource.getrlimit(which)
        new_hard = hard if hard != resource.RLIM_INFINITY and hard < limit else limit
        resource.setrlimit(which, (limit, new_hard))
    except (ImportError, ValueError, OSError):
        pass


def _git_head() -> str | None:
    """Return current git HEAD commit hash, or None outside a repo."""
    import subprocess as _sp
    try:
        r = _sp.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


from graphify.detect import (
    CODE_EXTENSIONS,
    DOC_EXTENSIONS,
    PAPER_EXTENSIONS,
    IMAGE_EXTENSIONS,
    _load_graphifyignore,
    _is_ignored,
)

_WATCHED_EXTENSIONS = CODE_EXTENSIONS | DOC_EXTENSIONS | PAPER_EXTENSIONS | IMAGE_EXTENSIONS
_CODE_EXTENSIONS = CODE_EXTENSIONS


def _report_root_label(watch_path: Path) -> str:
    if watch_path.is_absolute():
        return watch_path.name or str(watch_path)
    return Path.cwd().name if watch_path == Path(".") else str(watch_path)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _changed_path_candidates(raw: Path, *, change_root: Path, watch_root: Path) -> list[Path]:
    """Return plausible absolute locations for a hook-provided changed path.

    Git hooks pass paths relative to the repository root. Watch callers may
    also pass paths relative to the watched root. Keep both interpretations so
    a graph rooted at ``src`` accepts ``src/app.py`` and ``app.py``.
    """
    if raw.is_absolute():
        return [raw.resolve()]

    candidates: list[Path] = []
    seen: set[str] = set()
    for base in (change_root, watch_root):
        cand = (base / raw).resolve()
        key = os.fspath(cand)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(cand)
    return candidates


def _relativize_source_files(payload: dict, root: Path, touched: "set[int] | None" = None) -> int:
    """Rewrite absolute ``source_file`` values under ``root`` as root-relative posix paths, in place.

    The rewrite is a function of the path text alone, and a graph has a few thousand distinct
    ``source_file`` strings on hundreds of thousands of items, so each distinct string is decided once.
    Returns how many items were rewritten; ``touched`` (when given) collects their ``id()``."""
    decided: dict[str, str | None] = {}
    changed = 0
    for bucket in ("nodes", "edges", "hyperedges"):
        for item in payload.get(bucket, []):
            source = item.get("source_file")
            if not source:
                continue
            if source in decided:
                rel = decided[source]
            else:
                rel = None
                source_path = Path(source)
                if source_path.is_absolute():
                    try:
                        rel = source_path.resolve().relative_to(root).as_posix()
                    except ValueError:
                        rel = None
                decided[source] = rel
            if rel is not None:
                item["source_file"] = rel
                changed += 1
                if touched is not None:
                    touched.add(id(item))
    return changed


def _resolved_set(paths: list[Path]) -> set[Path]:
    """``{p.resolve() for p in paths}`` resolving each directory once instead of each file.

    A file that is not itself a link resolves to its resolved parent joined with its own name; a link (or
    anything that cannot be told apart) takes the original ``Path.resolve``."""
    parents: dict[Path, Path] = {}
    out: set[Path] = set()
    for p in paths:
        try:
            if os.path.islink(p):
                out.add(p.resolve())
                continue
            parent = p.parent
            resolved_parent = parents.get(parent)
            if resolved_parent is None:
                resolved_parent = parents[parent] = parent.resolve()
            out.add(resolved_parent / p.name)
        except OSError:
            out.add(p.resolve())
    return out


def _canonical_equal(existing: dict, candidate: dict) -> bool:
    """``json.dumps(_canonical_graph_for_compare(existing), sort_keys=True) == ...(candidate)``.

    The canonical form sorts each of nodes/links/edges/hyperedges, so those lists compare as multisets of
    their elements' JSON text. An element object present in BOTH lists (the nodes and edges a rebuild keeps
    are the very dicts it parsed) is equal on both sides by identity and needs no serialising; only the
    elements unique to one side are compared, which for one edited file is a few hundred rather than a few
    hundred thousand. Everything else is compared as the original does."""
    list_keys = ("nodes", "links", "edges", "hyperedges")
    e = {k: v for k, v in existing.items() if k != "built_at_commit"}
    c = {k: v for k, v in candidate.items() if k != "built_at_commit"}
    if set(e) != set(c):
        return False
    for key in e:
        ev, cv = e[key], c[key]
        if key in list_keys and isinstance(ev, list) and isinstance(cv, list):
            if len(ev) != len(cv):
                return False
            ids_e = {id(x) for x in ev}
            ids_c = {id(x) for x in cv}
            # Identity only stands in for equality when no object is listed twice on either side.
            shared = ids_e & ids_c if len(ids_e) == len(ev) and len(ids_c) == len(cv) else set()
            only_e = [x for x in ev if id(x) not in shared]
            only_c = [x for x in cv if id(x) not in shared]
            if len(only_e) != len(only_c):
                return False
            fe = sorted(json.dumps(x, sort_keys=True, ensure_ascii=False) for x in only_e)
            fc = sorted(json.dumps(x, sort_keys=True, ensure_ascii=False) for x in only_c)
            if fe != fc:
                return False
        elif json.dumps(ev, sort_keys=True, ensure_ascii=False) != json.dumps(cv, sort_keys=True, ensure_ascii=False):
            return False
    return True


def _node_community_map(graph_data: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for node in graph_data.get("nodes", []):
        node_id = node.get("id")
        cid = node.get("community")
        if node_id is None or cid is None:
            continue
        try:
            out[str(node_id)] = int(cid)
        except (TypeError, ValueError):
            print(
                f"[graphify watch] Skipping node with invalid community id: "
                f"node_id={node_id!r} community={cid!r}",
                file=sys.stderr,
            )
            continue
    return out


def _canonical_graph_for_compare(graph_data: dict) -> dict:
    canonical = dict(graph_data)
    canonical.pop("built_at_commit", None)
    for key in ("nodes", "links", "edges", "hyperedges"):
        if key in canonical and isinstance(canonical[key], list):
            canonical[key] = sorted(
                canonical[key],
                key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
            )
    return canonical


def _canonical_topology_for_compare(graph_data: dict) -> dict:
    canonical = dict(graph_data)
    canonical.pop("built_at_commit", None)

    nodes = canonical.get("nodes")
    if isinstance(nodes, list):
        norm_nodes = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            n = dict(node)
            n.pop("community", None)
            n.pop("norm_label", None)
            norm_nodes.append(n)
        canonical["nodes"] = sorted(
            norm_nodes,
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
        )

    for key in ("links", "edges"):
        items = canonical.get(key)
        if not isinstance(items, list):
            continue
        norm_edges = []
        for edge in items:
            if not isinstance(edge, dict):
                continue
            e = dict(edge)
            # to_json writes _src/_tgt as the canonical directed endpoints and
            # overwrites source/target with them before serialising, so the
            # on-disk graph has no _src/_tgt. The candidate topology (fresh from
            # node_link_data) still has them. Popping and reassigning here makes
            # both sides comparable: existing gets no-op pops (None), candidate
            # gets source/target overwritten from _src/_tgt — same result.
            true_src = e.pop("_src", None)
            true_tgt = e.pop("_tgt", None)
            if true_src is not None and true_tgt is not None:
                e["source"] = true_src
                e["target"] = true_tgt
            e.pop("confidence_score", None)
            norm_edges.append(e)
        canonical[key] = sorted(
            norm_edges,
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
        )

    hyperedges = canonical.get("hyperedges")
    if isinstance(hyperedges, list):
        canonical["hyperedges"] = sorted(
            hyperedges,
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
        )

    return canonical


def _topology_from_graph(G) -> dict:
    from networkx.readwrite import json_graph
    try:
        data = json_graph.node_link_data(G, edges="links")
    except TypeError:
        data = json_graph.node_link_data(G)
    data["hyperedges"] = getattr(G, "graph", {}).get("hyperedges", [])
    return data


def _needed_by_a_full_run(graph: dict, code_files: Collection[str]) -> dict:
    """``graph`` without what a full run makes anew: of an AST node only what tells whether it was lost, and
    no edges of ``code_files`` (relative names). The whole of it would lie in memory during the run."""
    from graphify.incremental import graph_edges

    return {
        **{k: v for k, v in graph.items() if k not in ("nodes", "edges", "links")},
        "nodes": [
            {key: n[key] for key in ("id", "source_file", "_origin") if key in n} if n.get("_origin") == "ast" else n
            for n in graph.get("nodes", [])
        ],
        "links": [e for e in graph_edges(graph) if e.get("source_file") not in code_files],
    } if graph else {}


def _check_shrink(
    force: bool,
    existing_data: dict,
    new_data: dict,
    tmp: "Path | None" = None,
    *,
    had_explicit_deletions: bool = False,
    rebuilt_sources: "set[str] | None" = None,
) -> bool:
    """Return True (ok to proceed) or False (shrink refused).

    When False, cleans up *tmp* if provided and prints a warning to stderr.

    The shrink-guard exists to catch SILENT shrinkage from failed extraction
    chunks (a half-written semantic pass leaving thousands of nodes
    unaccounted for). When ``had_explicit_deletions`` is True, the caller
    has declared which files were removed (e.g. the post-commit hook saw
    a ``D`` in ``git diff --name-only``) and a smaller graph is the expected
    outcome — skip the guard so legitimate refactors don't require ``--force``.

    ``rebuilt_sources`` (when given) is the set of source files re-extracted this
    run. A net shrink is legitimate — not a failed chunk — when every *lost* node
    belonged to one of those files (a symbol removed from a re-extracted file) or
    carries no source_file. Only an unexplained loss (a node from a file we did
    NOT touch — e.g. a dropped semantic/doc node) refuses the write. This lets a
    plain ``graphify update`` after deleting a function refresh the graph without
    ``--force`` (#1116 left stale nodes write-blocked even though build dropped them).
    """
    if force or not existing_data or had_explicit_deletions:
        return True
    existing_nodes = existing_data.get("nodes", [])
    new_nodes = new_data.get("nodes", [])
    if len(new_nodes) >= len(existing_nodes):
        return True
    if rebuilt_sources is not None:
        from graphify.build import _norm_source_file
        new_ids = {n.get("id") for n in new_nodes}
        lost = [n for n in existing_nodes if n.get("id") not in new_ids]

        def _accounted(n: dict) -> bool:
            sf = n.get("source_file")
            return (not sf
                    or sf in rebuilt_sources
                    or _norm_source_file(sf) in rebuilt_sources)
        if all(_accounted(n) for n in lost):
            return True
    if tmp is not None:
        tmp.unlink(missing_ok=True)
    print(
        f"[graphify] WARNING: new graph has {len(new_nodes)} nodes but existing "
        f"graph.json has {len(existing_nodes)}. Refusing to overwrite — you may be "
        f"missing chunk files from a previous session. "
        f"Pass --force to override.",
        file=sys.stderr,
    )
    return False


def _report_for_compare(report_text: str) -> str:
    return re.sub(r"^- Built from commit: `[^`]+`\n?", "", report_text, flags=re.MULTILINE)


def _rebuild_code(
    watch_path: Path,
    *,
    changed_paths: list[Path] | None = None,
    follow_symlinks: bool = False,
    force: bool = False,
    no_cluster: bool = False,
    acquire_lock: bool = True,
    block_on_lock: bool = False,
    out_dir: Path | None = None,
    extra_excludes: list[str] | None = None,
) -> bool:
    """Re-run AST extraction + build + optional cluster + report for code files. No LLM needed.

    When ``force`` is True the node-count safety check in ``to_json`` is bypassed
    so the rebuilt graph overwrites graph.json even if it has fewer nodes.
    Use this after refactors that legitimately delete code.

    When ``changed_paths`` is provided, only those files are re-extracted; nodes
    for unchanged files are preserved from the existing graph. Deleted paths
    in ``changed_paths`` (paths that no longer exist on disk) are dropped from
    the preserved set. When ``changed_paths`` is None the full code corpus is
    re-extracted (used by the watcher and post-checkout hook).

    ``acquire_lock`` (default True) takes a non-blocking per-repo flock around
    the rebuild so concurrent post-commit hooks across multiple repos do not
    pile up. Returns False with a log line if the lock is held. Pass
    ``block_on_lock=True`` to wait instead of skip (used by the interactive
    ``graphify update`` CLI).

    ``no_cluster`` skips community detection and writes raw merged extraction
    JSON to graphify-out/graph.json (mirrors ``extract --no-cluster``).

    ``extra_excludes`` are gitignore-style patterns forwarded to ``detect``,
    mirroring ``extract --exclude``. They matter even on the ``changed_paths``
    incremental path: the corpus walk below still runs over the whole tree to
    build the preserved-node set, so without them a nested worktree / nested
    repo clone under the root is walked and its duplicate symbols land in the
    graph (the confirmed cause of a repo ballooning past 100k nodes).

    ``out_dir`` (default None) redirects graph.json, the rebuild lock, the
    pending-change queue, the AST cache and the manifest to
    ``out_dir/<GRAPHIFY_OUT>/`` instead of ``watch_path/<GRAPHIFY_OUT>/`` --
    mirrors ``graphify extract --out DIR`` (DIR is the parent the output
    dir is created under, not the output dir itself) so a caller that
    extracts and later incrementally updates into the same external
    ``--out`` root (e.g. an agent-private cache dir outside the repo) finds
    graph.json in the same place both times. Source-file paths recorded in
    the graph are still relativized against ``watch_path`` regardless of
    ``out_dir`` (#1600 -- the cache/out root must never double as the
    source-relativization anchor).

    Returns True on success, False on error or skipped-due-to-lock.
    """
    out_root = out_dir.resolve() if out_dir is not None else watch_path
    out = out_root / _GRAPHIFY_OUT
    if acquire_lock:
        # #1059: incremental (changed_paths is not None) hooks must not drop
        # their change set when another rebuild is already running. Queue
        # before attempting the lock so a non-blocking failure still records
        # the work; the lock-holder drains the queue and merges it in. Full-
        # corpus rebuilds skip the queue entirely — they already cover every
        # file, so there is nothing to merge.
        if changed_paths is not None and not block_on_lock:
            _queue_pending(out, list(changed_paths))
        with _rebuild_lock(out, blocking=block_on_lock) as got:
            if not got:
                print("[graphify watch] Rebuild already in progress for "
                      f"{watch_path.resolve()} - changes queued.")
                return False
            # Lock acquired. Drain anything queued by earlier contenders
            # (including, importantly, the paths we just queued ourselves)
            # and merge with our own change set so a single rebuild covers
            # everything outstanding.
            if changed_paths is not None:
                merged = _merge_changed_paths(changed_paths, _drain_pending(out))
            else:
                # Full-corpus rebuild supersedes any queued incremental work.
                _drain_pending(out)
                merged = None
            ok = _rebuild_code(
                watch_path,
                changed_paths=merged,
                follow_symlinks=follow_symlinks,
                force=force,
                no_cluster=no_cluster,
                acquire_lock=False,
                out_dir=out_dir,
                extra_excludes=extra_excludes,
            )
            # Late-arrival drain: another hook may have queued work while we
            # were rebuilding. Loop up to _PENDING_DRAIN_MAX_PASSES times so a
            # storm of commits eventually quiesces without livelocking. A full
            # rebuild already saw everything, so skip this for changed_paths is None.
            if merged is not None:
                for _ in range(_PENDING_DRAIN_MAX_PASSES):
                    late = _drain_pending(out)
                    if not late:
                        break
                    ok = _rebuild_code(
                        watch_path,
                        changed_paths=late,
                        follow_symlinks=follow_symlinks,
                        force=force,
                        no_cluster=no_cluster,
                        acquire_lock=False,
                        out_dir=out_dir,
                        extra_excludes=extra_excludes,
                    ) and ok
            return ok

    watch_root = watch_path.resolve()
    project_root = Path.cwd().resolve() if not watch_path.is_absolute() else watch_root
    report_root = _report_root_label(watch_path)
    try:
        from graphify.extract import extract, _get_extractor
        from graphify.detect import detect
        from graphify.build import build_from_json, _norm_source_file as _nsf
        from graphify.cluster import cluster, remap_communities_to_previous, score_all
        from graphify.analyze import god_nodes, surprising_connections, suggest_questions
        from graphify.report import generate
        from graphify.export import to_json, to_html
        from graphify.cache import ParsedAside
        from graphify.incremental import graph_edges, note_sharers, relative_files, update_graph
        from graphify.graph_text import OldGraph, read_graph, write_graph
        from graphify.resolve_state import STATE_KEY, ResolveState
        from graphify.security import check_graph_file_size_cap

        def _save_ast_manifest(files: dict, changed: set[str] | None = None) -> None:
            # Manifest keys are always relativized against project_root (the
            # source tree); only the manifest FILE's own location follows
            # out_dir, mirroring the graphify_out/manifest_path split the
            # `extract` CLI command uses for --out (#1600-adjacent: never let
            # the out root double as the source-relativization anchor).
            #
            # A manifest that cannot be saved does not fail the rebuild: graph.json is right, and an old
            # manifest only makes the next run look at more files. It is said, though, never swallowed.
            from graphify.detect import save_manifest
            kwargs = {"manifest_path": str(out / "manifest.json")} if out_dir is not None else {}
            try:
                save_manifest(files, kind="ast", root=project_root, changed=changed, **kwargs)
            except Exception as exc:
                print(
                    f"[graphify watch] WARNING: manifest.json was not saved ({type(exc).__name__}: {exc})",
                    file=sys.stderr,
                )

        # The word count only feeds the clustered path's report (``detection`` below); the no-cluster write
        # never reads it, so do not read every file in the tree just to count words.
        detected = detect(
            watch_path, follow_symlinks=follow_symlinks, extra_excludes=extra_excludes,
            count_corpus_words=not no_cluster,
        )
        code_files = [Path(f) for f in detected['files']['code']]

        # Include document files that have AST extractors (e.g. .md, .mdx, .qmd)
        for doc_file in detected['files'].get('document', []):
            p = Path(doc_file)
            if _get_extractor(p) is not None:
                code_files.append(p)

        if not code_files:
            print("[graphify watch] No code files found - nothing to rebuild.")
            return False

        # Incremental path: the files of an explicit change list that still exist
        # (``wanted``) and those that are gone (``deleted_paths``).
        deleted_paths: set[str] = set()
        def _add_deleted_source(path: Path) -> None:
            for root in (project_root, watch_root):
                deleted_paths.add(_nsf(str(path), str(root)) or str(path))

        if changed_paths is not None:
            code_set = _resolved_set(code_files)
            wanted: list[Path] = []
            change_root = Path.cwd().resolve()
            for raw in changed_paths:
                candidates = _changed_path_candidates(
                    raw,
                    change_root=change_root,
                    watch_root=watch_root,
                )
                tracked = next((cand for cand in candidates if cand.exists() and cand in code_set), None)
                if tracked is not None:
                    if tracked not in wanted:
                        wanted.append(tracked)
                    continue

                existing_in_root = next(
                    (
                        cand for cand in candidates
                        if cand.exists() and _is_relative_to(cand, watch_root)
                    ),
                    None,
                )
                if existing_in_root is not None:
                    # The path exists under the watched root but detect filtered
                    # it out. Evict any stale nodes that still claim it.
                    _add_deleted_source(existing_in_root)
                    continue

                deleted_in_root = next(
                    (cand for cand in candidates if _is_relative_to(cand, watch_root)),
                    None,
                )
                if deleted_in_root is not None:
                    # File was deleted or renamed away inside the watched root.
                    # Evict preserved nodes that still claim this source path.
                    _add_deleted_source(deleted_in_root)
            if not wanted and not deleted_paths:
                print("[graphify watch] No tracked code files in change set - skipping rebuild.")
                return True

        commit = _git_head()
        # Anchor the AST cache at out_root (== watch_root when out_dir is
        # None, matching prior behaviour exactly), but always relativize
        # node IDs against watch_root -- with an external out_dir the cache
        # dir is unrelated to the source tree, and reusing it as the
        # relativization anchor would leak the local filesystem path into
        # every symbol_key (#1600, see graphify.extract.extract's
        # cache_root/source_root doc).
        ast_cache_root = out_dir.resolve() if out_dir is not None else watch_root
        existing_graph = out / "graph.json"
        existing_graph_data: dict = {}
        if existing_graph.exists():
            try:
                check_graph_file_size_cap(existing_graph)
                existing_graph_data = read_graph(existing_graph)
                if not isinstance(existing_graph_data, dict):
                    raise ValueError("not an object")
            except Exception as exc:
                existing_graph_data = {}
                print(
                    f"[graphify watch] graph.json is not usable ({type(exc).__name__}: {exc}); building it anew.",
                    file=sys.stderr,
                )

        # Resolving some files needs all that was resolved around them: a graph.json written without
        # clustering (that one drops edges) together with its state. Anything else takes a full run.
        update = None
        if changed_paths is not None:
            state = ResolveState.load(out, existing_graph_data.get(STATE_KEY)) if no_cluster else None
            if state is not None:
                update = update_graph(
                    existing_graph_data, state,
                    deleted_paths | relative_files(wanted, watch_root).keys(),
                    relative_files(code_files, watch_root), watch_root, ast_cache_root,
                )
            if update is None:
                print(f"[graphify watch] Resolving all {len(code_files)} files.")
        # Compared at the end only when this run may find nothing to change; not after a fallback.
        compare_with_existing = changed_paths is None or update is not None
        if no_cluster and update is None:
            existing_graph_data = _needed_by_a_full_run(
                existing_graph_data, relative_files(code_files, watch_root).keys()
            )
        if update is not None:
            resolve_state = update.state
            result = {"nodes": update.nodes, "edges": update.edges, "hyperedges": existing_graph_data.get("hyperedges", []),
                      "input_tokens": 0, "output_tokens": 0}
        else:
            resolve_state = ResolveState()
            result = extract(
                code_files, cache_root=ast_cache_root, source_root=watch_root, record=resolve_state,
            )

        # Preserve semantic nodes/edges from a previous full run.
        # AST-only rebuild replaces nodes for changed files; everything else is kept.
        # Filter by node ID membership in the new AST output, not by file_type —
        # INFERRED/AMBIGUOUS nodes extracted from code files also carry file_type="code"
        # and would be wrongly dropped by a file_type-based filter.
        # An update has done all this for its own files.
        # ``existing_pristine``: ``existing_graph_data`` still equals graph.json as it sits on disk, and
        # ``preserved_ids`` names the parsed objects carried into the rebuilt graph, so the no-change
        # comparison below can skip re-reading the file and skip the elements both sides share.
        existing_pristine = update is not None
        preserved_ids: set[int] = set()
        if existing_graph_data and update is None:
            try:
                existing = existing_graph_data
                new_ast_ids = {n["id"] for n in result["nodes"]}
                existing_pristine = _relativize_source_files(existing, project_root) == 0 and not no_cluster
                evict_sources: set[str] = set(deleted_paths)
                # Reconcile against current code files to evict nodes from files deleted
                # since the last run (#1007).
                _root_str = str(project_root)
                current_sources = {
                    _nsf(str(p.relative_to(project_root)), _root_str)
                    for p in code_files
                    if p.is_relative_to(project_root)
                }
                for n in existing.get("nodes", []):
                    sf = n.get("source_file")
                    if not sf:
                        continue
                    if Path(sf).suffix.lower() not in _CODE_EXTENSIONS:
                        continue
                    norm = _nsf(sf, _root_str)
                    if norm not in current_sources:
                        evict_sources.add(sf)
                        evict_sources.add(norm)
                        deleted_paths.add(norm)
                # On a full re-extraction every code file is re-extracted, so
                # new_ast_ids is the complete current AST set. Any AST-marked node
                # missing from it is stale and must be dropped even if its source
                # file still exists (a symbol removed from a surviving file, #1116).
                # Semantic nodes lack the "_origin" marker, so they are never dropped
                # here, only by the deleted-file eviction in evict_sources above.
                preserved_nodes = [
                    n for n in existing.get("nodes", [])
                    if n["id"] not in new_ast_ids
                    and n.get("_origin") != "ast"
                    and (not evict_sources or n.get("source_file") not in evict_sources)
                ]
                all_ids = new_ast_ids | {n["id"] for n in preserved_nodes}
                # An edge is OWNED by the file it was extracted from (its
                # source_file). When that file is re-extracted, its prior edges must
                # not be carried forward — the fresh extraction re-emits whichever
                # ones still exist. Preserving by endpoint membership alone keeps a
                # removed import's edge alive forever whenever both endpoint nodes
                # survive (e.g. `a` no longer imports from `b`, but both `a` and `b`
                # are still present), producing phantom circular dependencies
                # (#1521). So drop preserved edges whose source_file was re-extracted
                # this run (or deleted). Unlike the node-level evict set, this MUST
                # cover the full-rebuild case too — there every file is re-extracted
                # but `evict_sources` only lists deleted files, so a removed import
                # in a surviving file would never be pruned. Edges with no
                # source_file, or owned by a file that was NOT re-extracted, are
                # kept exactly as before, so cross-file edges that merely point at a
                # re-extracted file (#1402 sourceless stubs / cross-file rewire) are
                # not over-pruned — only edges the re-extracted file itself produced.
                edge_evict_sources: set[str] = set(evict_sources)
                for p in code_files:
                    for _root in (project_root, watch_root):
                        edge_evict_sources.add(_nsf(str(p), str(_root)) or str(p))
                # Whether an edge is evicted depends on its source_file string only, and a graph has a few
                # thousand distinct ones on hundreds of thousands of edges: decide each string once.
                existing_edges = graph_edges(existing)
                evicted_sources: set = set()
                if edge_evict_sources:
                    for sf in {e.get("source_file") for e in existing_edges}:
                        if not sf:
                            continue
                        if sf in edge_evict_sources:
                            evicted_sources.add(sf)
                            continue
                        norm = _nsf(sf, str(project_root))
                        if norm and norm in edge_evict_sources:
                            evicted_sources.add(sf)
                preserved_edges = [
                    e for e in existing_edges
                    if e.get("source") in all_ids and e.get("target") in all_ids
                    and e.get("source_file") not in evicted_sources
                ]
                preserved_ids = {id(x) for x in preserved_nodes}
                preserved_ids.update(id(x) for x in preserved_edges)
                result = {
                    "nodes": result["nodes"] + preserved_nodes,
                    "edges": result["edges"] + preserved_edges,
                    "hyperedges": existing.get("hyperedges", []),
                    "input_tokens": 0,
                    "output_tokens": 0,
                }
            except Exception:
                pass  # corrupt graph.json - this full rebuild replaces it (AST-only)

        touched_ids: set[int] = set()
        if update is None:  # an update is relative already
            _relativize_source_files(result, project_root, touched_ids)
        if existing_pristine and not touched_ids.isdisjoint(preserved_ids):
            existing_pristine = False  # a parsed object was rewritten after parsing: graph.json differs
        # Source files re-extracted this run — their symbol sets may legitimately
        # shrink (a removed function), so the shrink-guard should not block the
        # write when every lost node belongs to one of them (or a deleted file).
        _rebuilt_root = str(project_root)
        if update is None:
            rebuilt_sources = {
                _nsf(str(p.relative_to(project_root)), _rebuilt_root)
                for p in code_files if p.is_relative_to(project_root)
            }
        else:
            rebuilt_sources = update.resolved
        rebuilt_sources |= set(deleted_paths)
        out.mkdir(parents=True, exist_ok=True)
        # Write the user-supplied path rather than the resolved absolute form
        # so a committed ``graphify-out/.graphify_root`` is portable across
        # clones and CI runners (#777). When ``watch_path`` is ``.`` (the
        # common case for ``graphify update``), this writes ``.`` and the
        # subsequent re-run resolves it against the caller's CWD.
        (out / ".graphify_root").write_text(str(watch_path), encoding="utf-8")

        if no_cluster:
            # Normalise to "links" key so schema is consistent with the full clustered path.
            # Dedupe parallel edges (the clustered path's DiGraph collapses them implicitly);
            # without it, --no-cluster + repeated `update` accumulate duplicates and edge
            # counts diverge across build modes (#1317).
            if update is None:
                from graphify.build import dedupe_edges as _dedupe_edges, dedupe_nodes as _dedupe_nodes
                note_sharers(resolve_state, result["nodes"], result["edges"])
                result["nodes"] = _dedupe_nodes(result["nodes"])
                result["edges"] = _dedupe_edges(result["edges"])
            candidate_graph_data = {
                **{k: v for k, v in result.items() if k not in ("edges", "nodes")},
                "nodes": result["nodes"],
                "links": result["edges"],
            }
            same_graph = False
            if compare_with_existing and existing_graph.exists():
                try:
                    check_graph_file_size_cap(existing_graph)
                    if existing_pristine and existing_graph_data:
                        # What was parsed above IS graph.json (nothing was rewritten): no second read.
                        existing_payload = existing_graph_data
                    else:
                        existing_payload = json.loads(existing_graph.read_text(encoding="utf-8"))
                    graph_name = existing_payload.get(STATE_KEY)
                    same_graph = bool(graph_name) and _canonical_equal(
                        {k: v for k, v in existing_payload.items() if k != STATE_KEY}, candidate_graph_data
                    )
                except Exception:
                    same_graph = False
            if not same_graph:
                if not _check_shrink(
                    force, existing_graph_data, candidate_graph_data,
                    had_explicit_deletions=bool(deleted_paths),
                    rebuilt_sources=rebuilt_sources,
                ):
                    return False
                graph_name = write_graph(
                    existing_graph, candidate_graph_data,
                    OldGraph(existing_graph_data, update.new_nodes, update.new_edges)
                    if update is not None and update.kept_objects else None,
                )
            resolve_state.save(out, graph_name)
            ParsedAside.forget(ast_cache_root)

            read = None
            if update is not None:
                by_name = relative_files(code_files, watch_root)
                read = {str(by_name[name]) for name in relative_files(wanted, watch_root) if name in by_name}
            _save_ast_manifest(detected["files"], read)

            # clear stale needs_update flag if present
            flag = out / "needs_update"
            if flag.exists():
                flag.unlink()

            if same_graph:
                print("[graphify watch] No code-graph changes detected (--no-cluster); outputs left untouched.")
            else:
                print(
                    "[graphify watch] Rebuilt (no clustering): "
                    f"{len(candidate_graph_data.get('nodes', []))} nodes, "
                    f"{len(candidate_graph_data.get('links', []))} edges"
                )
                print(f"[graphify watch] graph.json updated in {out}")
            return True

        detection = {
            "files": {"code": [str(f) for f in code_files], "document": [], "paper": [], "image": []},
            "total_files": len(code_files),
            "total_words": detected.get("total_words", 0),
        }

        G = build_from_json(result)
        candidate_topology = _topology_from_graph(G)
        if existing_graph_data:
            try:
                same_topology = (
                    json.dumps(_canonical_topology_for_compare(existing_graph_data), sort_keys=True, ensure_ascii=False)
                    == json.dumps(_canonical_topology_for_compare(candidate_topology), sort_keys=True, ensure_ascii=False)
                )
            except Exception:
                same_topology = False
            if same_topology:
                _save_ast_manifest(detected["files"])
                flag = out / "needs_update"
                if flag.exists():
                    flag.unlink()
                print("[graphify watch] No code-graph topology changes detected; outputs left untouched.")
                return True

        communities = cluster(G)
        previous_node_community = _node_community_map(existing_graph_data)
        if previous_node_community:
            communities = remap_communities_to_previous(communities, previous_node_community)
        cohesion = score_all(G, communities)
        gods = god_nodes(G)
        surprises = surprising_connections(G, communities)
        labels_file = out / ".graphify_labels.json"
        try:
            raw = json.loads(labels_file.read_text(encoding="utf-8")) if labels_file.exists() else {}
            labels = {int(k): v for k, v in raw.items() if int(k) in communities}
        except Exception:
            raw = {}
            labels = {}
        for cid in communities:
            if cid not in labels:
                labels[cid] = "Community " + str(cid)
        questions = suggest_questions(G, communities, labels)
        report = generate(G, communities, cohesion, labels, gods, surprises, detection,
                          {"input": 0, "output": 0}, report_root, suggested_questions=questions,
                          built_at_commit=commit)
        report_path = out / "GRAPH_REPORT.md"
        labels_json = json.dumps({str(k): v for k, v in sorted(labels.items())}, ensure_ascii=False, indent=2) + "\n"
        graph_tmp = out / ".graph.tmp.json"
        json_written = to_json(G, communities, str(graph_tmp), force=True, built_at_commit=commit)
        if not json_written:
            return False
        candidate_graph_data = json.loads(graph_tmp.read_text(encoding="utf-8"))
        same_graph = False
        same_report = False
        if existing_graph.exists():
            try:
                check_graph_file_size_cap(existing_graph)
                existing_payload = json.loads(existing_graph.read_text(encoding="utf-8"))
                same_graph = (
                    json.dumps(_canonical_graph_for_compare(existing_payload), sort_keys=True, ensure_ascii=False)
                    == json.dumps(_canonical_graph_for_compare(candidate_graph_data), sort_keys=True, ensure_ascii=False)
                )
            except Exception:
                same_graph = False
        if report_path.exists():
            old_report = report_path.read_text(encoding="utf-8")
            same_report = _report_for_compare(old_report) == _report_for_compare(report)
        no_change = same_graph and same_report
        if no_change:
            graph_tmp.unlink(missing_ok=True)
            print("[graphify watch] No code-graph changes detected; graph.json/GRAPH_REPORT.md left untouched.")
        else:
            if not _check_shrink(
                force, existing_graph_data, candidate_graph_data,
                tmp=graph_tmp,
                had_explicit_deletions=bool(deleted_paths),
                rebuilt_sources=rebuilt_sources,
            ):
                return False
            from graphify.export import backup_if_protected as _backup
            _backup(out)
            graph_tmp.replace(existing_graph)
            report_path.write_text(report, encoding="utf-8")
            labels_file.write_text(labels_json, encoding="utf-8")

        _save_ast_manifest(detected["files"])

        # to_html raises ValueError for graphs > MAX_NODES_FOR_VIZ (5000).
        # Wrap so core outputs (graph.json + GRAPH_REPORT.md) always land.
        html_written = False
        if not no_change:
            try:
                to_html(G, communities, str(out / "graph.html"), community_labels=labels or None)
                html_written = True
            except ValueError as viz_err:
                print(f"[graphify watch] Skipped graph.html: {viz_err}")
                stale = out / "graph.html"
                if stale.exists():
                    stale.unlink()

        # Regenerate callflow HTML if the user previously generated one —
        # opt-in by existence so users who never ran callflow-html aren't affected.
        callflow_files = list(out.glob("*-callflow.html"))
        if callflow_files and not no_change:
            try:
                from graphify.callflow_html import write_callflow_html
                for cf in callflow_files:
                    write_callflow_html(
                        graph=out / "graph.json",
                        report=out / "GRAPH_REPORT.md",
                        labels=out / ".graphify_labels.json",
                        output=cf,
                        verbose=False,
                    )
            except Exception as cf_err:
                print(f"[graphify watch] callflow HTML update skipped: {cf_err}")

        # clear stale needs_update flag if present
        flag = out / "needs_update"
        if flag.exists():
            flag.unlink()

        if not no_change:
            print(f"[graphify watch] Rebuilt: {G.number_of_nodes()} nodes, "
                  f"{G.number_of_edges()} edges, {len(communities)} communities")
            products = "graph.json" + (", graph.html" if html_written else "") + " and GRAPH_REPORT.md"
            if callflow_files:
                products += f", {len(callflow_files)} callflow HTML"
            print(f"[graphify watch] {products} updated in {out}")
        return True

    except Exception as exc:
        print(f"[graphify watch] Rebuild failed: {exc}")
        return False


def check_update(watch_path: Path) -> bool:
    """Check for pending semantic update flag and notify the user if set.

    Cron-safe: always returns True so cron jobs do not alarm.
    Non-code file changes (docs, papers, images) require LLM-backed
    re-extraction via `/graphify --update` — this function only signals
    that the update is needed.
    """
    flag = Path(watch_path) / _GRAPHIFY_OUT / "needs_update"
    if flag.exists():
        print(f"[graphify check-update] Pending non-code changes in {watch_path}.")
        print("[graphify check-update] Run `/graphify --update` to apply semantic re-extraction.")
    return True


def _notify_only(watch_path: Path) -> None:
    """Write a flag file and print a notification (fallback for non-code-only corpora)."""
    flag = watch_path / _GRAPHIFY_OUT / "needs_update"
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("1", encoding="utf-8")
    print(f"\n[graphify watch] New or changed files detected in {watch_path}")
    print("[graphify watch] Non-code files changed - semantic re-extraction requires LLM.")
    print("[graphify watch] Run `/graphify --update` in Claude Code to update the graph.")
    print(f"[graphify watch] Flag written to {flag}")


def _has_non_code(changed_paths: list[Path]) -> bool:
    return any(p.suffix.lower() not in _CODE_EXTENSIONS for p in changed_paths)


def watch(watch_path: Path, debounce: float = 3.0) -> None:
    """
    Watch watch_path for new or modified files and auto-update the graph.

    For code-only changes: re-runs AST extraction + rebuild immediately (no LLM).
    For doc/paper/image changes: writes a needs_update flag and notifies the user
    to run /graphify --update (LLM extraction required).

    debounce: seconds to wait after the last change before triggering (avoids
    running on every keystroke when many files are saved at once).
    """
    try:
        from watchdog.observers import Observer
        from watchdog.observers.polling import PollingObserver
        from watchdog.events import FileSystemEventHandler
    except ImportError as e:
        raise ImportError("watchdog not installed. Run: pip install watchdog") from e

    last_trigger: float = 0.0
    pending: bool = False
    changed: set[Path] = set()

    # Load .graphifyignore patterns ONCE at startup so the handler does not
    # re-parse the file on every filesystem event. Watchdog's handler runs on
    # the observer thread and is invoked for every event the OS delivers
    # (Time Machine writes, Docker/Colima VM I/O, Spotlight indexing, …) —
    # without this short-circuit a busy volume can saturate a CPU core
    # discarding events one extension at a time. (gh-928)
    watch_root_for_ignore = watch_path.resolve()
    ignore_patterns = _load_graphifyignore(watch_root_for_ignore)

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event):
            nonlocal last_trigger, pending
            if event.is_directory:
                return
            path = Path(os.fsdecode(event.src_path))
            # Check .graphifyignore BEFORE the extension/dotfile/out filters so
            # the cheapest short-circuit for users with broad ignore patterns
            # (node_modules/, .venv/, build/, …) fires first. _is_ignored
            # tolerates absolute paths outside watch_root via its internal
            # relative_to guard, so a stray symlinked event won't raise.
            if ignore_patterns and _is_ignored(path, watch_root_for_ignore, ignore_patterns):
                return
            if path.suffix.lower() not in _WATCHED_EXTENSIONS:
                return
            try:
                filter_parts = path.relative_to(watch_root_for_ignore).parts
            except ValueError:
                filter_parts = path.parts
            if any(part.startswith(".") for part in filter_parts):
                return
            if _GRAPHIFY_OUT in filter_parts:
                return
            last_trigger = time.monotonic()
            pending = True
            changed.add(path)

    handler = Handler()
    # Use polling observer on macOS — FSEvents can miss rapid saves in some editors
    observer = PollingObserver() if sys.platform == "darwin" else Observer()
    observer.schedule(handler, str(watch_path), recursive=True)
    observer.start()

    print(f"[graphify watch] Watching {watch_path.resolve()} - press Ctrl+C to stop")
    print(f"[graphify watch] Code changes rebuild graph automatically. "
          f"Doc/image changes require /graphify --update.")
    print(f"[graphify watch] Debounce: {debounce}s")

    try:
        while True:
            time.sleep(0.5)
            if pending and (time.monotonic() - last_trigger) >= debounce:
                pending = False
                batch = list(changed)
                changed.clear()
                print(f"\n[graphify watch] {len(batch)} file(s) changed")
                has_non_code = _has_non_code(batch)
                has_code = any(p.suffix.lower() in _CODE_EXTENSIONS for p in batch)
                if has_code:
                    _rebuild_code(watch_path)
                if has_non_code:
                    _notify_only(watch_path)
    except KeyboardInterrupt:
        print("\n[graphify watch] Stopped.")
    finally:
        observer.stop()
        observer.join()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Watch a folder and auto-update the graphify graph")
    parser.add_argument("path", nargs="?", default=".", help="Folder to watch (default: .)")
    parser.add_argument("--debounce", type=float, default=3.0,
                        help="Seconds to wait after last change before updating (default: 3)")
    args = parser.parse_args()
    watch(Path(args.path), debounce=args.debounce)
