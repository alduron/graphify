"""An update must leave the graph a full run would build: the same nodes and edges after every edit, also for
files that did not change themselves. And no name may tie files that have nothing to do with each other."""
import json
import random
import shutil
from pathlib import Path

import pytest

from graphify.build import dedupe_edges, dedupe_nodes
from graphify.extract import extract
from graphify.ids import make_id
from graphify.incremental import note_sharers, relative_files, update_graph
from graphify.py_modules import PyModules
from graphify.resolve_state import STATE_KEY, STATE_NAME, ResolveState
from graphify.watch import _rebuild_code

FIXTURES = Path(__file__).parent / "fixtures"


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _files(root):
    return relative_files(sorted(p for p in root.rglob("*") if p.is_file() and "cache" not in p.parts), root)


def _full(root, cache):
    state = ResolveState()
    result = extract(list(_files(root).values()), cache_root=cache, source_root=root, parallel=False, record=state)
    note_sharers(state, result["nodes"], result["edges"])
    return {"nodes": dedupe_nodes(result["nodes"]), "links": dedupe_edges(result["edges"])}, state


def _content(graph):
    # `Lab` and `lab`, only mentioned, are one node; which file's spelling it has depends on the order.
    return (
        {
            (n["id"], n["label"] if n.get("source_file") else n["label"].lower(), n.get("source_file"))
            for n in graph["nodes"]
        },
        {(e["source"], e["target"], e["relation"], e.get("confidence")) for e in graph["links"]},
    )


class _Project:
    def __init__(self, tmp_path, files=None):
        self.root = (tmp_path / "proj").resolve()
        self.root.mkdir(exist_ok=True)
        self.cache = tmp_path / "cache"
        self.runs = 0
        _write(self.root, files or {})
        self.graph, self.state = _full(self.root, self.cache)

    def update(self, *changed):
        """Update for ``changed`` and compare with a cold full run; returns the files resolved again."""
        update = update_graph(self.graph, self.state, set(changed), _files(self.root), self.root, self.cache)
        self.runs += 1
        want, want_state = _full(self.root, self.cache / f"cold{self.runs}")
        if update is None:
            self.graph, self.state = want, want_state
            return None
        self.graph = {"nodes": update.nodes, "links": update.edges}
        self.state = ResolveState()
        vars(self.state).update(json.loads(json.dumps(vars(update.state))))
        nodes, edges = _content(self.graph)
        want_nodes, want_edges = _content(want)
        assert edges - want_edges == set() and want_edges - edges == set(), changed
        assert nodes == want_nodes
        return update.resolved

    def edges(self, relation):
        return {(e["source"], e["target"]) for e in self.graph["links"] if e["relation"] == relation}


def _edit(project, name, text, mode="a"):
    with (project.root / name).open(mode, encoding="utf-8") as f:
        f.write(text)


# --- one case per way a file depends on another ------------------------------------------------


def test_an_edited_file_keeps_its_edges_to_unchanged_files(tmp_path):
    p = _Project(tmp_path, {
        "proc.py": "def no_window_flags():\n    return {}\n",
        "tip.py": "from proc import no_window_flags\n\n\ndef run():\n    return no_window_flags()\n",
    })
    _edit(p, "tip.py", "\n\ndef more():\n    return 1\n")
    assert p.update("tip.py") == {"tip.py"}
    assert ("tip", "proc_no_window_flags") in p.edges("imports")
    assert ("tip_run", "proc_no_window_flags") in p.edges("calls")


def test_typescript_alias_import_survives_an_edit(tmp_path):
    p = _Project(tmp_path, {
        "tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/lib/*"]}}}',
        "src/lib/client.ts": "export function getClient() { return 1; }\n",
        "src/app.ts": "import { getClient } from '@lib/client';\nexport function start() { return getClient(); }\n",
    })
    _edit(p, "src/app.ts", "export function more() { return 2; }\n")
    p.update("src/app.ts")
    assert ("src_app", "src_lib_client_getclient") in p.edges("imports")
    assert ("src_app_start", "src_lib_client_getclient") in p.edges("calls")


def test_callers_follow_the_file_they_call_into(tmp_path):
    p = _Project(tmp_path, {
        "lib.py": "def old_name():\n    return 1\n",
        "use.py": "from lib import new_name\n\n\ndef go():\n    return new_name()\n",
    })
    assert p.edges("calls") == set()
    _edit(p, "lib.py", "\n\ndef new_name():\n    return 2\n")
    assert p.update("lib.py") == {"lib.py", "use.py"}
    assert ("use_go", "lib_new_name") in p.edges("calls")
    _edit(p, "lib.py", "def old_name():\n    return 1\n", "w")
    p.update("lib.py")
    assert p.edges("calls") == set()


def test_a_second_definition_makes_a_name_ambiguous_and_back(tmp_path):
    p = _Project(tmp_path, {
        "a.py": "class Widget:\n    def draw(self):\n        return 1\n",
        "b.py": "def paint(w: Widget):\n    return w.draw()\n",
        "c.py": "x = 1\n",
    })
    assert ("b_paint", "a_widget_draw") in p.edges("calls")
    _edit(p, "c.py", "\n\nclass Widget:\n    def draw(self):\n        return 2\n")
    assert "b.py" in p.update("c.py")
    assert p.edges("calls") == set()
    (p.root / "c.py").unlink()
    p.update("c.py")
    assert ("b_paint", "a_widget_draw") in p.edges("calls")


def test_a_changed_base_class_reaches_the_files_below_it(tmp_path):
    p = _Project(tmp_path, {
        "root.py": "class Root:\n    def close(self):\n        return 1\n",
        "base.py": "from root import Root\n\n\nclass Base:\n    def open(self):\n        return 1\n",
        "leaf.py": "from base import Base\n\n\nclass Leaf(Base):\n    def go(self):\n        return self.close()\n",
    })
    assert p.edges("calls") == set()
    _edit(p, "base.py", "from root import Root\n\n\nclass Base(Root):\n    def open(self):\n        return 1\n", "w")
    assert "leaf.py" in p.update("base.py")
    assert ("leaf_leaf_go", "root_root_close") in p.edges("calls")


def test_a_moved_reexport_reaches_the_importer(tmp_path):
    p = _Project(tmp_path, {
        "one.ts": "export function make() { return 1; }\n",
        "two.ts": "export function make() { return 2; }\n",
        "index.ts": "export { make } from './one';\n",
        "use.ts": "import { make } from './index';\nexport function go() { return make(); }\n",
    })
    assert ("use_go", "one_make") in p.edges("calls")
    _edit(p, "index.ts", "export { make } from './two';\n", "w")
    assert "use.ts" in p.update("index.ts")
    assert ("use_go", "two_make") in p.edges("calls")


def test_rename_and_delete(tmp_path):
    p = _Project(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/tools.py": "def cut():\n    return 1\n",
        "main.py": "from pkg.tools import cut\n\n\ndef go():\n    return cut()\n",
    })
    (p.root / "pkg/tools.py").rename(p.root / "pkg/knives.py")
    p.update("pkg/tools.py", "pkg/knives.py")
    assert p.edges("imports") == set()
    (p.root / "pkg/knives.py").rename(p.root / "pkg/tools.py")
    p.update()  # found by comparing the files, although nothing named them
    assert ("main_go", "pkg_tools_cut") in p.edges("calls")
    (p.root / "pkg/tools.py").unlink()
    p.update("pkg/tools.py")
    assert p.edges("calls") == set()


def test_a_new_module_reaches_the_files_that_import_it_already(tmp_path):
    p = _Project(tmp_path, {"src/pkg/__init__.py": "", "tests/conftest.py": "from pkg import diag\n"})
    _write(p.root, {"src/pkg/diag.py": "def f():\n    pass\n"})
    assert "tests/conftest.py" in p.update("src/pkg/diag.py")
    assert ("tests_conftest", "src_pkg_diag") in p.edges("imports_from")


@pytest.mark.parametrize("spelled,file", [
    ("./types", "src/types.ts"),
    ("./types.js", "src/types.ts"),
    ("./types.jsx", "src/types.tsx"),
    ("./types.mjs", "src/types.mjs"),
    ("./types.ts", "src/types.ts"),
    ("./date.helper", "src/date.helper.ts"),
    ("./date.helper.js", "src/date.helper.ts"),
    ("./store.svelte", "src/store.svelte.ts"),
    ("./lib", "src/lib/index.ts"),
    ("./lib/index.js", "src/lib/index.ts"),
])
def test_a_new_typescript_file_reaches_its_importers_however_they_spell_it(tmp_path, spelled, file):
    p = _Project(tmp_path, {
        "src/user.ts": f"import {{ T }} from '{spelled}';\nexport function use(t: T) {{ return t; }}\n",
        **{f"src/pad{i}.ts": f"export function pad{i}() {{ return {i}; }}\n" for i in range(4)},
    })
    assert all(target.startswith("external_module") for _, target in p.edges("imports_from"))
    _write(p.root, {file: "export interface T { a: number }\n"})
    assert p.update(file) == {file, "src/user.ts"}
    assert not any(target.startswith("external_module") for _, target in p.edges("imports_from"))
    (p.root / file).unlink()
    assert "src/user.ts" in p.update(file)


@pytest.mark.parametrize("top", ["", "src/"])
@pytest.mark.parametrize("spelled", [".", "./", "./index", "./index.js", "..", "../", "../index", "../.."])
def test_a_new_index_reaches_the_files_that_import_its_folder(tmp_path, spelled, top):
    user = {"..": "a/", "../..": "a/b/"}.get(spelled.removesuffix("/").removesuffix("/index"), "") + "user.ts"
    p = _Project(tmp_path, {
        f"{top}{user}": f"import {{ lab }} from '{spelled}';\nexport function use() {{ return lab(); }}\n",
        "other/far.ts": "export function far() { return 1; }\n",
        **{f"other/pad{i}.py": f"def pad{i}():\n    return {i}\n" for i in range(4)},
    })
    index = f"{top}index.ts"
    _write(p.root, {index: "export function lab() { return 1; }\n"})
    resolved = p.update(index)  # compares with a full run
    assert f"{top}{user}" in resolved and ("other/far.ts" in resolved) == (not top)
    source = f"{top}{user}".removesuffix(".ts").replace("/", "_")
    assert {target for s, target in p.edges("imports_from") if s == source} == {make_id(f"{top}index")}
    (p.root / index).unlink()
    assert f"{top}{user}" in p.update(index)


def test_an_include_that_resolves_by_its_path_does_not_hang_on_other_files(tmp_path):
    p = _Project(tmp_path, {
        "Source/Game/Interaction/Target.h": "class Target { public: void Use(); };\n",
        "Source/Other/Target.h": "class Other {};\n",
        "Source/Game/Holder.h": "class Holder { Target* t; };\n",
        "Source/Game/Extra.h": "int extra();\n",
        "Source/Game/Tasks/Task.cpp": '#include "Interaction/Target.h"\n#include "Vendor/Holder.h"\n#include <string>\n#include "Extra.h"\nvoid Go() {}\n',
    })
    edges = p.edges("imports")
    assert ("source_game_tasks_task", "source_game_interaction_target") in edges
    assert ("source_game_tasks_task", "external_module_vendor_holder_h") in edges
    (p.root / "Source/Game/Extra.h").unlink()
    p.update("Source/Game/Extra.h")
    assert ("source_game_tasks_task", "source_game_interaction_target") in p.edges("imports")
    _write(p.root, {"Plugins/Vendor/Holder.h": "class V {};\n"})
    assert "Source/Game/Tasks/Task.cpp" in p.update("Plugins/Vendor/Holder.h")
    assert ("source_game_tasks_task", "plugins_vendor_holder") in p.edges("imports")


def test_cpp_header_and_definition_apart(tmp_path):
    p = _Project(tmp_path, {
        "Gun.h": "class Gun { public: void Fire(); };\n",
        "Gun.cpp": '#include "Gun.h"\nvoid Gun::Fire() {}\n',
        "Hero.cpp": '#include "Gun.h"\nvoid Shoot() { Gun* g; g->Fire(); }\n',
        "Kit.swift": "class Kit {}\nextension Kit { func a() {} }\n",
        "More.swift": "extension Kit { func b() {} }\n",
    })
    calls = p.edges("calls")
    assert len(calls) == 1
    _edit(p, "Hero.cpp", "void Wait() {}\n")
    p.update("Hero.cpp")
    assert p.edges("calls") == calls
    (p.root / "Gun.cpp").unlink()
    assert "Hero.cpp" in p.update("Gun.cpp")
    assert p.edges("calls") != calls


# --- random edits over all fixture languages ---------------------------------------------------


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_edits_equal_a_full_run_after_every_step(tmp_path, seed):
    rng = random.Random(seed)
    p = _Project(tmp_path)
    for path in sorted(FIXTURES.rglob("*")):
        if path.is_file() and path.suffix in {".py", ".ts", ".tsx", ".js", ".cpp", ".h", ".c", ".java", ".cs", ".swift", ".rb"}:
            target = p.root / path.relative_to(FIXTURES)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    p.graph, p.state = _full(p.root, p.cache)
    names = [bare for n in p.graph["nodes"] if (bare := n["label"].strip("()").lstrip(".")).isidentifier()]
    code = {
        ".py": "\n\nclass {0}({1}):\n    def {2}(self):\n        {3}()\n        return self.{4}()\n",
        ".ts": "\nexport class {0} extends {1} {{ {2}() {{ {3}(); return this.{4}(); }} }}\n",
        ".cpp": "\nclass {0} : public {1} {{ void {2}() {{ {3}(1); this->{4}(); }} }};\n",
    }
    resolved = 0
    for step in range(10):
        files = _files(p.root)
        name = rng.choice(sorted(f for f in files if Path(f).suffix in {".py", ".ts", ".tsx", ".cpp", ".h"}))
        path = files[name]
        kind = rng.choice(["add", "add", "cut", "delete", "rename"])
        changed = [name]
        if kind == "add":
            template = code[{".tsx": ".ts", ".h": ".cpp"}.get(path.suffix, path.suffix)]
            _edit(p, name, template.format(*(rng.choice(names) for _ in range(5))))
        elif kind == "cut":
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            path.write_text("".join(lines[: rng.randrange(len(lines) + 1)]), encoding="utf-8")
        elif kind == "delete":
            path.unlink()
        else:
            target = path.with_name(f"moved{step}{path.suffix}")
            path.rename(target)
            changed.append(target.relative_to(p.root).as_posix())
        got = p.update(*changed)
        resolved += len(got) if got is not None else len(files)
    assert resolved < 10 * len(_files(p.root)), "an update resolves only what it has to"


@pytest.mark.parametrize("suffix", [".py", ".ts"])
@pytest.mark.parametrize("seed", range(12))
def test_random_edits_of_files_that_share_their_names(tmp_path, seed, suffix):
    """Few names, so that most are defined, mentioned and imported in several files, and the count of each goes
    up and down through none, one and two."""
    rng = random.Random(seed)
    classes, functions, methods = ["Lab", "Unit", "lab", "Path"], ["load", "keep", "lab", "git"], ["run", "keep", "load"]
    modules = [f"m{i}" for i in range(9)]

    def text(own):
        out = []
        for _ in range(rng.randrange(3)):
            other, name = rng.choice(modules), rng.choice(classes + functions)
            if suffix == ".py":
                out.append(rng.choice([f"from {other} import {name}", f"import {other}", f"from outside import {name}"]))
            else:
                out.append(f"import {{ {name} }} from {rng.choice([f'./{other}', 'outside'])!r};")
        for _ in range(rng.randrange(4)):
            cls, base, fn, method, arg = (rng.choice(x) for x in (classes, classes, functions, methods, classes))
            used = rng.choice(functions + classes)
            if suffix == ".py":
                out.append(rng.choice([
                    f"class {cls}({base}):\n    def {method}(self):\n        {used}()\n        return self.{fn}()\n",
                    f"class {cls}:\n    def {method}(self, x: {arg}):\n        return x.{rng.choice(methods)}()\n",
                    f"def {fn}(x: {arg}) -> {cls}:\n    y = {used}()\n    y.{method}()\n    return x.{rng.choice(methods)}()\n",
                ]))
            else:
                out.append(rng.choice([
                    f"export class {cls} extends {base} {{ {method}() {{ {used}(); return this.{fn}(); }} }}",
                    f"export function {fn}(x: {arg}): {cls} {{ {used}(); return x.{method}(); }}",
                ]))
        return "\n".join(out) + "\n"

    p = _Project(tmp_path, {f"{m}{suffix}": text(m) for m in modules[:6]})
    for _ in range(12):
        name = f"{rng.choice(modules)}{suffix}"
        if (p.root / name).exists() and rng.random() < 0.2:
            (p.root / name).unlink()
        else:
            _edit(p, name, text(name), "w")
        p.update(name)


def test_one_more_of_a_common_name_does_not_reach_its_users(tmp_path):
    p = _Project(tmp_path, {
        "a.py": "def project():\n    raise RuntimeError\n",
        "b.py": "def project():\n    raise RuntimeError\n",
        "imports.py": "from c import project\n\n\ndef one():\n    return project()\n",
        "calls.py": "def two():\n    project()\n    raise RuntimeError\n",
        "c.py": "x = 1\n",
    })
    _edit(p, "c.py", "\n\ndef project():\n    raise RuntimeError\n")
    assert p.update("c.py") == {"c.py", "imports.py"}
    assert ("imports_one", "c_project") in p.edges("calls")


def test_a_second_class_reaches_the_files_that_use_the_first(tmp_path):
    p = _Project(tmp_path, {
        "a.py": "class Lab:\n    def close(self):\n        return 1\n",
        "b.py": "from a import Lab\n\n\ndef lab():\n    return 1\n\n\ndef use(lab: Lab):\n    return lab.close()\n",
        "c.py": "x = 1\n",
        **{f"d{i}.py": "def lab():\n    return 1\n" for i in range(2)},  # a common name otherwise
    })
    assert ("b_use", "a_lab_close") in p.edges("calls")
    _edit(p, "c.py", "\n\nclass Lab:\n    def close(self):\n        return 2\n")
    p.update("c.py")


# --- the update command and its state ----------------------------------------------------------


@pytest.fixture
def built(tmp_path):
    root = tmp_path / "proj"
    _write(root, {
        "proc.py": "def flags():\n    return {}\n",
        "tip.py": "import json\nfrom proc import flags\n\n\ndef run():\n    return flags()\n",
    })
    options = {"no_cluster": True, "out_dir": tmp_path / "out", "acquire_lock": False}
    assert _rebuild_code(root, **options)
    return root, options


def _graph(options):
    return json.loads((options["out_dir"] / "graphify-out" / "graph.json").read_text(encoding="utf-8"))


def _has_the_edges(graph):
    edges = {(e["source"], e["target"], e["relation"]) for e in graph["links"]}
    return {("tip", "proc_flags", "imports"), ("tip_run", "proc_flags", "calls")} <= edges and any(
        s == "tip" and t.endswith("json") for s, t, _ in edges
    )


def test_update_of_one_file_keeps_all_edges(built, capsys):
    root, options = built
    _write(root, {"tip.py": (root / "tip.py").read_text(encoding="utf-8") + "\n\ndef more():\n    return 1\n"})
    assert _rebuild_code(root, changed_paths=[root / "tip.py"], **options)
    assert "Resolving all" not in capsys.readouterr().out
    assert _has_the_edges(_graph(options))


@pytest.mark.parametrize("damage", ["state gone", "state torn", "other graph", "graph torn", "graph gone"])
def test_an_update_without_its_state_resolves_everything(built, damage, capsys):
    root, options = built
    folder = options["out_dir"] / "graphify-out"
    if damage == "state gone":
        (folder / STATE_NAME).unlink()
    elif damage == "state torn":
        (folder / STATE_NAME).write_text('{"version": 1, "files": 5', encoding="utf-8")
    elif damage == "other graph":
        graph = _graph(options)
        graph[STATE_KEY] = "written by someone else"
        (folder / "graph.json").write_text(json.dumps(graph, indent=2), encoding="utf-8")
    elif damage == "graph torn":
        (folder / "graph.json").write_text("{torn", encoding="utf-8")
    else:
        (folder / "graph.json").unlink()
    _write(root, {"proc.py": "def flags():\n    return {1: 1}\n"})
    assert _rebuild_code(root, changed_paths=[root / "proc.py"], **options)
    assert "Resolving all 2 files" in capsys.readouterr().out
    assert _has_the_edges(_graph(options))


def test_a_killed_full_run_goes_on_where_it_stopped(tmp_path, monkeypatch):
    from graphify import extract as extract_mod

    root = tmp_path / "proj"
    _write(root, {f"src/f{i}.ts": f"import {{ g{i + 1} }} from './f{i + 1}';\nexport function g{i}() {{ return g{i + 1}(); }}\n" for i in range(119)})
    options = {"no_cluster": True, "out_dir": tmp_path / "out", "acquire_lock": False}
    real = extract_mod._safe_extract_with_xaml_root
    done = []

    class Killed(BaseException):
        pass

    def parse(extractor, path, folder, limit=80):
        if len(done) == limit:
            raise Killed
        done.append(path.name)
        return real(extractor, path, folder)

    monkeypatch.setattr(extract_mod, "_PARALLEL_THRESHOLD", 10**6)
    monkeypatch.setattr(extract_mod, "_safe_extract_with_xaml_root", parse)
    with pytest.raises(Killed):
        _rebuild_code(root, **options)
    assert len(done) == 80
    monkeypatch.setattr(extract_mod, "_safe_extract_with_xaml_root", lambda *a: parse(*a, limit=-1))
    assert _rebuild_code(root, **options)
    assert len(done) == 119, "nothing is parsed twice"
    cold = {**options, "out_dir": tmp_path / "cold"}
    assert _rebuild_code(root, **cold)
    assert _content(_graph(options)) == _content(_graph(cold))
    assert not list((tmp_path / "out").rglob("unfinished-*"))


def test_an_update_keeps_what_another_program_added(built):
    """The aethergraph cli puts its own edges under `links` beside the `edges` of `graphify extract`, and may
    fill in the source of a name the project only mentions."""
    root, options = built
    path = options["out_dir"] / "graphify-out" / "graph.json"
    _write(root, {"more.py": "def other(x: Mystery):\n    return x\n"})
    assert _rebuild_code(root, **options)
    graph = _graph(options)
    graph["edges"] = graph["links"]
    graph["links"] = [{"source": ".fire()", "target": "agun", "relation": "calls", "source_file": "more.py"}]
    (mystery,) = [n for n in graph["nodes"] if n["label"] == "Mystery"]
    mystery["source_file"] = "proc.py"
    path.write_text(json.dumps(graph), encoding="utf-8")
    _write(root, {"proc.py": "def flags():\n    return {2: 2}\n"})
    assert _rebuild_code(root, changed_paths=[root / "proc.py"], **options)
    after = _graph(options)
    assert "edges" not in after and _has_the_edges(after)
    assert {(e["source"], e["target"], e["relation"]) for e in after["links"]} == {
        (e["source"], e["target"], e["relation"]) for e in graph["edges"] + graph["links"]
    }
    assert {n["id"] for n in after["nodes"]} == {n["id"] for n in graph["nodes"]}


# --- names that must not tie -------------------------------------------------------------------


def _extracted(tmp_path, files):
    root = tmp_path.resolve()
    _write(root, files)
    result = extract(list(_files(root).values()), cache_root=root / "cache", source_root=root, parallel=False)
    return (
        {(e["source"], e["target"], e["relation"]) for e in result["edges"]},
        {n["id"] for n in result["nodes"] if n.get("source_file")},
    )


def test_a_library_import_ties_to_no_project_symbol(tmp_path):
    edges, ids = _extracted(tmp_path, {
        "json.ts": "export function json() { return 1; }\n",
        "queue.ts": "export class queue {}\n",
        "tools/json.py": "def dumps(x):\n    return x\n",
        "app/use.py": "import json\nimport queue\nfrom json import dumps\n\n\ndef go(q: queue.Queue):\n    return json.dumps(1) + dumps(2)\n",
        "app/view.ts": "import { useState } from 'client';\nimport json from 'json';\nexport const a = 1;\n",
        "client.py": "def useState():\n    return 1\n",
    })
    for source, target, relation in edges:
        if relation in ("imports", "imports_from") and source.startswith("app_"):
            assert target not in ids, (source, target)
    assert not any(relation == "calls" for _, _, relation in edges)


@pytest.mark.parametrize("name, code, ours, theirs", [
    ("Two.java", "package b;\nimport a.One;\nimport java.util.List;\nclass Two { }\n", "import a.One", "java_util_list"),
    ("Two.php", "<?php\nuse A\\One;\nuse Vendor\\Thing;\nclass Two { }\n", "use A\\One", "vendor_thing"),
    ("two.rs", "use crate::a::One;\nuse std::collections::List;\nstruct Two;\n", "use crate::a::One", "std_collections_list"),
    ("Two.cs", "using System.Collections;\nclass Two { }\n", None, "system_collections"),
])
def test_library_imports_of_other_languages_tie_to_nothing(tmp_path, name, code, ours, theirs):
    suffix = name[name.index("."):]
    kind = {".php": "<?php\nclass {0} {{ }}\n", ".rs": "pub struct {0};\n"}.get(suffix, "class {0} {{ }}\n")
    edges, ids = _extracted(tmp_path, {
        name: code, **{f"a/{c}{suffix}": kind.format(c) for c in ("One", "List", "Collections")},
    })
    targets = {t for s, t, r in edges if r in ("imports", "imports_from") and s == "two"}
    assert f"external_module_{theirs}" in targets
    assert {t for t in targets if t in ids} == ({"a_one_one"} if ours else set())


def test_names_do_not_cross_languages(tmp_path):
    edges, _ = _extracted(tmp_path, {
        "types.ts": "export interface Response { ok: boolean }\nexport function handler() { return 1; }\n",
        "client.py": "def fetch(r: Response) -> Response:\n    return handler()\n",
    })
    assert not {(s, t) for s, t, _ in edges if s.startswith("client") and t.startswith("types")}


def test_a_name_the_project_only_mentions_can_be_called(tmp_path):
    edges, _ = _extracted(tmp_path, {
        "a.py": "from collections import OrderedDict\n\n\ndef make(d: OrderedDict):\n    return OrderedDict()\n",
    })
    assert ("a_make", "ordereddict", "calls") in edges


def test_an_outside_type_stays_outside(tmp_path):
    edges, ids = _extracted(tmp_path, {
        "ours.py": "class Queue:\n    pass\n\n\nclass Path:\n    def cwd(self):\n        return 1\n",
        "use.py": "import queue\nfrom pathlib import Path\n\n\ndef go(q: queue.Queue, p: Path):\n    Path()\n    return Path.cwd()\n",
        "mine.py": "try:\n    from ours import Path\nexcept ImportError:\n    from pathlib import Path\n\n\ndef go(p: Path):\n    return p.cwd()\n",
    })
    from_use = {(t, r) for s, t, r in edges if s in ("use", "use_go")}
    assert not {t for t, _ in from_use if t.startswith("ours")}
    # An import edge to `Path` itself would make every such name a symbol of its own in the aethergraph cli.
    assert {t for t, r in from_use if r in ("imports", "imports_from")} == {"external_module_queue", "external_module_pathlib"}
    assert ("mine_go", "ours_path_cwd", "calls") in edges


def test_a_package_import_ties_to_its_declaration(tmp_path):
    edges, _ = _extracted(tmp_path, {
        "web/package.json": '{"name": "web", "dependencies": {"react": "19", "@tanstack/react-query": "5"}}',
        "web/src/a.ts": "import { useState } from 'react';\nimport { useQuery } from '@tanstack/react-query';\nimport x from 'left-pad/client';\n",
        "web/src/client.ts": "export const client = 1;\n",
    })
    assert {t for s, t, r in edges if s == "web_src_a" and r == "imports_from"} == {
        "web_package_dependencies_react", "web_package_dependencies_tanstack_react_query", "external_module_left_pad_client",
    }


@pytest.mark.parametrize("importer, module, level, want", [
    ("src/app/main.py", "app.core.db", 0, "src/app/core/db.py"),
    ("tests/test_db.py", "app.core.db", 0, "src/app/core/db.py"),
    ("tests/test_db.py", "app.core", 0, "src/app/core/__init__.py"),
    ("src/app/main.py", "core.db", 1, "src/app/core/db.py"),
    ("src/app/core/db.py", "main", 2, "src/app/main.py"),
    ("src/app/core/db.py", "", 1, "src/app/core/__init__.py"),
    ("tests/test_db.py", "helpers", 0, "tests/helpers.py"),
    ("scripts/run.py", "helpers", 0, None),  # two are equally far
    ("src/app/main.py", "json", 0, None),
    ("src/app/json.py", "json.decoder", 0, None),
    ("scripts/run.py", "json", 0, "scripts/json.py"),  # a script's own folder comes first
    ("src/app/main.py", "requests", 0, None),
])
def test_python_imports_name_the_file_python_would_take(importer, module, level, want):
    modules = PyModules([
        "src/app/__init__.py", "src/app/main.py", "src/app/json.py", "src/app/core/__init__.py",
        "src/app/core/db.py", "tests/test_db.py", "tests/helpers.py", "other/helpers.py", "scripts/run.py",
        "scripts/json.py",
    ])
    assert modules.resolve(importer, module, level) == want
