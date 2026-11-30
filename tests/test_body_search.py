import json
import shutil

import pytest

from codectx.body import DATABASE, search_bodies
from codectx.cli import main
from codectx.doctor import diagnose
from codectx.hybrid import HybridSearcher
from codectx.store import Store


def test_upgrade_search_update_delete(tmp_path, capsys, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.py").write_text("\n" * 20 + 'def f():\n    raise ValueError("sentinel")\n')
    (source / "b.py").write_text('def g():\n    return "preserved"\n')
    db = source / "custom index"
    repo = [str(source), "--db", str(db)]
    assert main(["index", *repo]) == 0
    assert main(["search", "sentinel", *repo, "--mode", "body"]) == 1
    assert "--bodies" in capsys.readouterr().err
    assert main(["index", *repo, "--bodies"]) == 0
    before = {
        p: p.stat().st_mtime_ns for p in db.iterdir() if p.suffix in {".jsonl", ".json", ".sqlite3"}
    }
    assert main(["index", *repo]) == 0
    assert before == {p: p.stat().st_mtime_ns for p in before}
    assert set(Store.open_at(db).get_files()) == {"a.py", "b.py"}
    capsys.readouterr()
    with monkeypatch.context() as patch:

        def unexpected_store_load(*args, **kwargs):
            pytest.fail("body search loaded the symbol store")

        patch.setattr(Store, "_load", unexpected_store_load)
        assert main(["context", "sentinel", *repo, "--mode", "body", "--tokens", "30"]) == 0
        output = capsys.readouterr().out
        assert "a.py:21-22" in output and 'raise ValueError("sentinel")' in output
        assert len(output) <= 120
        assert main(["context", "sentinel", *repo, "--mode", "body", "--tokens", "1"]) == 1
        assert not capsys.readouterr().out

    (source / "a.py").write_text("changed = 1\n")
    assert main(["index", *repo]) == 0
    assert not search_bodies(db, "sentinel")
    assert search_bodies(db, "changed")[0].path == "a.py"
    (source / "a.py").unlink()
    assert main(["index", *repo]) == 0
    assert not search_bodies(db, "changed")
    assert search_bodies(db, "preserved")[0].path == "b.py"

    manifest = db / "manifest.json"
    data = json.loads(manifest.read_bytes())
    data["indexed_at"] += 1
    manifest.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="out of date"):
        search_bodies(db, "preserved")
    assert main(["index", *repo]) == 0
    assert search_bodies(db, "preserved")
    (db / DATABASE).write_bytes(b"corrupt")
    assert main(["index", *repo, "--force"]) == 0
    assert search_bodies(db, "preserved")


def test_exact_queries_route_around_boost(tmp_path):
    (tmp_path / "a.py").write_text(
        'class Service:\n    """Handles requests."""\n    def handle(self): pass\n'
        + "".join(f"class Child{i}(Service): pass\n" for i in range(5))
    )
    assert main(["index", str(tmp_path)]) == 0
    store = Store.open(tmp_path)
    searcher = HybridSearcher(store)
    for name in ("Service", "Service.handle"):
        assert searcher.search(name) == searcher.search(name, boost=False)
        assert searcher.search(name) != searcher.search(name, boost=True)
    assert searcher.search("handles requests") == searcher.search("handles requests", boost=True)


def test_external_store_respects_explicit_root(tmp_path, capsys):
    root = tmp_path / "old"
    root.mkdir()
    (root / "a.py").write_text("def helper(): pass\n")
    db = tmp_path / "store"
    assert main(["index", str(root), "--db", str(db)]) == 0
    new = root.rename(tmp_path / "moved")
    assert Store.open_at(db).root == root
    assert Store(db, new, readonly=True).root == new
    capsys.readouterr()
    assert main(["symbols", "subdir/../a.py", str(new), "--db", str(db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == "helper"


def test_ripgrep_optional(tmp_path, monkeypatch, capsys):
    binary = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "rg" else binary(name))
    report = diagnose()
    assert report.exit_code == 0
    assert any(c.name == "rg" and not c.ok and not c.required for c in report.checks)
    assert main(["index", str(tmp_path)]) == 0
    assert main(["coverage", str(tmp_path)]) == 1
    assert "requires ripgrep" in capsys.readouterr().err


def test_body_passages_keep_scopes_and_line_numbers(tmp_path):
    source = (
        "class Container:\n    def action(self):\n"
        + "        pass\n" * 50
        + "        return 'hallmark'\n"
        + "    def other(self):\n        return 'adjacent'\n"
    )
    (tmp_path / "a.py").write_text(source)
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    db = tmp_path / ".codectx"
    hit = search_bodies(db, "hallmark")[0]
    assert hit.scope == "Container.action"
    assert hit.start_line <= 53 <= hit.end_line
    assert len(hit.body) <= 2000
    assert hit.body == source.encode()[hit.start_byte : hit.end_byte].decode()
    assert search_bodies(db, "adjacent")[0].scope == "Container.other"
    assert not search_bodies(db, '() " *')


def test_body_transaction_after_failed_update(tmp_path):
    from codectx.index import index_files

    source = tmp_path / "a.py"
    source.write_text("first = 1\n")
    repo = [str(tmp_path), "--bodies"]
    assert main(["index", *repo]) == 0
    db = tmp_path / ".codectx"
    source.write_text("replacement = 1\n")
    (tmp_path / "b.py").write_text("second = 2\n")

    def fail_on_second(store, root, path, lang):
        from codectx.extract import extract_and_persist

        if path == "b.py":
            raise RuntimeError("simulated interruption")
        extract_and_persist(store, root, path, lang)

    with pytest.raises(RuntimeError, match="simulated interruption"):
        index_files(Store.open(tmp_path), tmp_path, extract_fn=fail_on_second)
    assert search_bodies(db, "first")
    assert not search_bodies(db, "replacement")
    assert main(["index", *repo]) == 0
    assert search_bodies(db, "replacement")
    assert not search_bodies(db, "first")


@pytest.mark.parametrize(
    ("filename", "source", "query", "required"),
    [
        (
            "logic.py",
            "class Processor:\n    def process(self, ready):\n"
            + "".join(f"        value{i} = {i}\n" for i in range(180))
            + """        if ready:
            marker = "chosen_branch"
            return marker
        else:
            return "fallback_branch"
""",
            "chosen_branch",
            ("if ready:", 'return "fallback_branch"'),
        ),
        (
            "Logic.java",
            "class Processor { void process(boolean ready) {\n"
            + "".join(f"int value{i} = {i};\n" for i in range(180))
            + """try {
    work("chosen_exception");
} catch (Exception ex) {
    recover(ex);
} finally {
    cleanup();
}
} }
""",
            "chosen_exception",
            ("try {", "catch (Exception ex)", "finally {", "cleanup();"),
        ),
    ],
)
def test_syntax_chunks_preserve_control_blocks(tmp_path, filename, source, query, required):
    from codectx.chunks import CHUNK_CHARS

    (tmp_path / filename).write_text(source)
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    hits = search_bodies(tmp_path / ".codectx", query)
    assert hits
    hit = hits[0]
    assert hit.scope == "Processor.process"
    assert all(text in hit.body for text in required)
    assert "Processor" in hit.context and "process(" in hit.context
    assert len(hit.body) <= CHUNK_CHARS
    assert source.encode()[hit.start_byte : hit.end_byte].decode() == hit.body


def test_parent_expansion_and_budget_fallback(tmp_path, capsys):
    source = "class C:\n    def work(self, ready):\n"
    source += "".join(f"        value{i} = {i}\n" for i in range(110))
    source += '        if ready:\n            return "expansion_sentinel"\n'
    (tmp_path / "a.py").write_text(source)
    args = [str(tmp_path), "--mode", "body", "-k", "5"]
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    db = tmp_path / ".codectx"
    hit = search_bodies(db, "expansion_sentinel", expand=True)[0]
    assert hit.parent and len(hit.parent.body) > len(hit.body)
    assert "def work(" in hit.parent.body
    capsys.readouterr()
    small = (len(hit.render()) + 3) // 4
    assert main(["context", "expansion_sentinel", *args, "--tokens", str(small)]) == 0
    tight = capsys.readouterr().out
    assert len(tight) <= small * 4
    assert "value0 =" not in tight and "if ready:" in tight
    assert main(["context", "expansion_sentinel", *args, "--tokens", "2000"]) == 0
    expanded = capsys.readouterr().out
    assert "value0 =" in expanded and len(expanded) <= 8000
    assert expanded.count("## a.py:") == 1
    # Queries use the indexed snapshot for expanded source and citations.
    (tmp_path / "a.py").write_text("replaced = 1\n")
    assert search_bodies(db, "expansion_sentinel", expand=True)[0].parent == hit.parent


def test_long_unicode_leaf_and_same_line_java(tmp_path):
    import sqlite3
    import zlib

    from codectx.chunks import CHUNK_CHARS

    source = 'class C { void a() { log("first_method"); } void b() { log("second_method"); } }'
    (tmp_path / "C.java").write_text(source)
    (tmp_path / "text.py").write_text('text = "' + "字" * (CHUNK_CHARS * 3) + '"\n')
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    db = tmp_path / ".codectx"
    assert search_bodies(db, "first_method")[0].scope == "C.a"
    assert search_bodies(db, "second_method")[0].scope == "C.b"
    with sqlite3.connect(db / DATABASE) as conn:
        blob = conn.execute("SELECT source FROM files WHERE path='text.py'").fetchone()[0]
        data = zlib.decompress(blob)
        fragments = conn.execute(
            "SELECT c.start_byte, c.end_byte FROM chunks c JOIN files f ON f.id = c.file_id "
            "WHERE f.path='text.py' ORDER BY c.start_byte"
        ).fetchall()
    original = (tmp_path / "text.py").read_bytes()
    assert data == original
    assert all(len(data[a:b].decode()) <= CHUNK_CHARS for a, b in fragments)
    assert "".join(data[a:b].decode() for a, b in fragments).encode().rstrip() == original.rstrip()


def test_body_schema_upgrades_without_source_changes(tmp_path):
    import sqlite3

    (tmp_path / "a.py").write_text('def work(): return "upgrade_sentinel"\n')
    assert main(["index", str(tmp_path)]) == 0
    db = tmp_path / ".codectx"
    # Recreate the format produced before syntax-aware passages.
    with sqlite3.connect(db / DATABASE) as conn:
        conn.execute(
            "CREATE TABLE files(path TEXT PRIMARY KEY,digest TEXT,first_row INT,last_row INT)"
        )
        conn.execute("CREATE TABLE state(id INTEGER PRIMARY KEY,generation INTEGER NOT NULL)")
        conn.execute(
            "CREATE VIRTUAL TABLE passages USING fts5(body,scope,path UNINDEXED,start_line UNINDEXED,end_line UNINDEXED)"
        )
    with pytest.raises(RuntimeError, match="upgrade"):
        search_bodies(db, "upgrade_sentinel")
    from codectx.body import body_writer

    with pytest.raises(RuntimeError, match="interrupted"), body_writer(db):
        raise RuntimeError("interrupted migration")
    with sqlite3.connect(db / DATABASE) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert len(conn.execute("PRAGMA table_info(passages)").fetchall()) == 5
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    assert search_bodies(db, "upgrade_sentinel")[0].scope == "work"
    before = (db / DATABASE).stat().st_mtime_ns
    assert main(["index", str(tmp_path)]) == 0
    assert (db / DATABASE).stat().st_mtime_ns == before


def test_decorated_class_and_malformed_source(tmp_path):
    source = """@registered
class Outer:
    @property
    def first(self):
        return "decorator_sentinel"
    def second(self):
        return "separate_sentinel"
"""
    (tmp_path / "a.py").write_text(source)
    (tmp_path / "broken.py").write_text('def broken(:\n  text = "malformed_sentinel"\n')
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    db = tmp_path / ".codectx"
    hit = search_bodies(db, "decorator_sentinel")[0]
    assert hit.scope == "Outer.first" and "separate_sentinel" not in hit.body
    assert "@property" in hit.body
    assert search_bodies(db, "malformed_sentinel")


def test_nested_definitions_and_anonymous_java_scopes(tmp_path):
    (tmp_path / "C.java").write_text(
        'class C { Runnable task = new Runnable() { public void run() { log("anonymous_sentinel"); } }; }'
    )
    (tmp_path / "a.py").write_text(
        'def outer():\n    def inner():\n        return "nested_sentinel"\n    return inner()\n'
    )
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    db = tmp_path / ".codectx"
    assert search_bodies(db, "nested_sentinel")[0].scope == "outer.inner"
    assert "<anonymous@" in search_bodies(db, "anonymous_sentinel")[0].scope
    assert search_bodies(db, "anonymous_sentinel")[0].scope.endswith(".run")


def test_body_splits_camel_and_snake_and_upgrades_v2(tmp_path):
    import sqlite3

    (tmp_path / "clients" / "NetworkClient.java").parent.mkdir(parents=True)
    (tmp_path / "clients" / "NetworkClient.java").write_text(
        "class NetworkClient { boolean canSendInFlight() { return inFlightRequests > 0; } }\n"
    )
    (tmp_path / "slice_utils.py").write_text(
        "def compute_window():\n    negative_slice_step = -1\n    return negative_slice_step\n"
    )
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    db = tmp_path / ".codectx"
    assert search_bodies(db, "flight requests")[0].scope == "NetworkClient.canSendInFlight"
    assert search_bodies(db, "network client")[0].path == "clients/NetworkClient.java"
    assert search_bodies(db, "negative step")[0].scope == "compute_window"

    # Simulate a v2 body database and confirm clean migration to v3.
    with sqlite3.connect(db / DATABASE) as conn:
        conn.execute("DROP TABLE passages")
        conn.execute(
            "CREATE VIRTUAL TABLE passages USING fts5(body,scope,path UNINDEXED,"
            "start_line UNINDEXED,end_line UNINDEXED,context UNINDEXED,"
            "start_byte UNINDEXED,end_byte UNINDEXED,parent_start UNINDEXED,"
            "parent_end UNINDEXED, tokenize='porter unicode61')"
        )
        conn.execute("PRAGMA user_version=2")
    with pytest.raises(RuntimeError, match="upgrade"):
        search_bodies(db, "flight requests")
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    assert search_bodies(db, "flight requests")[0].scope == "NetworkClient.canSendInFlight"


def test_body_chunk_vectors_hybrid_concept_search(tmp_path, monkeypatch, capsys):
    (tmp_path / "streams" / "topology_builder.py").parent.mkdir(parents=True)
    (tmp_path / "streams" / "topology_builder.py").write_text(
        "class StreamsBuilder:\n"
        '    """Constructs dataflow DAG nodes."""\n'
        "    def build_pipeline(self):\n"
        "        return self\n"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_topology.py").write_text(
        "def test_pipeline():\n    # stream topology pipeline\n    assert True\n"
    )
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    assert main(["embed", str(tmp_path), "--bodies"]) == 0

    with monkeypatch.context() as patch:

        def fail_store_load(*args, **kwargs):
            pytest.fail("body search loaded the symbol store")

        patch.setattr(Store, "_load", fail_store_load)
        hits = search_bodies(tmp_path / ".codectx", "stream topology pipeline", hybrid=True)
        assert hits
        # Production implementation outranks test file due to path penalty + chunk vectors.
        assert hits[0].path == "streams/topology_builder.py"
        capsys.readouterr()
        assert (
            main(["search", "stream topology pipeline", str(tmp_path), "--mode", "body-hybrid"])
            == 0
        )
        assert "streams/topology_builder.py" in capsys.readouterr().out


def test_ranking_heuristics_path_penalty_saturation_and_symbol_alpha(tmp_path):
    from codectx.ranking import is_symbol_query, rrf_weights
    from codectx.search import search_lexical

    assert is_symbol_query("QuerySet.__getitem__")
    assert is_symbol_query("KafkaProducer partition")
    assert not is_symbol_query("how does timeout work")
    assert rrf_weights("KafkaProducer.partition") == (0.7, 0.3)
    assert rrf_weights("how does cache timeout work") == (0.5, 0.5)

    (tmp_path / "urls" / "resolvers.py").parent.mkdir(parents=True)
    (tmp_path / "urls" / "resolvers.py").write_text(
        "class Dispatcher:\n    def route(self): pass\n"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_resolvers.py").write_text(
        "def test_route(): pass\nclass TestRouter:\n    def route(self): pass\n"
    )
    assert main(["index", str(tmp_path)]) == 0
    assert main(["embed", str(tmp_path)]) == 0
    store = Store.open(tmp_path, readonly=True)

    # File path stem ("resolvers") participates in symbol lexical BM25.
    lex_hits = search_lexical(store, "url resolvers")
    assert lex_hits and store.symbol_by_id(lex_hits[0].symbol_id).file_path == "urls/resolvers.py"

    # Production Dispatcher.route outranks TestRouter.route on non-test query.
    hyb_hits = HybridSearcher(store).search("route")
    assert store.symbol_by_id(hyb_hits[0].symbol_id).file_path == "urls/resolvers.py"
