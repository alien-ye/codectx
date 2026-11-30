import json
import os
import sqlite3
import time

import numpy as np
import pytest

from codectx.body import DATABASE, search_bodies
from codectx.cli import main
from codectx.store import Store


def test_mtime_fast_path_skips_hashing_untouched_files(tmp_path, monkeypatch):
    from codectx import index as idx_mod

    file_a = tmp_path / "a.py"
    file_a.write_text("def stable():\n    return 1\n")
    old_ns = time.time_ns() - 10_000_000_000
    os.utime(file_a, ns=(old_ns, old_ns))
    assert main(["index", str(tmp_path), "--bodies"]) == 0

    called = []
    real_hash = idx_mod.content_hash

    def spy_hash(text):
        called.append(text)
        return real_hash(text)

    monkeypatch.setattr(idx_mod, "content_hash", spy_hash)
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    assert called == []


def test_int8_vectors_and_gc_prunes_stale_models(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.delenv("CODECTX_MODEL_NAME", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text('def alpha():\n    """Alpha helper."""\n    return 1\n')
    assert main(["index", str(repo), "--bodies"]) == 0
    assert main(["embed", str(repo), "--bodies", "--model", "minishlab/blink-code-16M"]) == 0
    assert main(["embed", str(repo), "--bodies", "--model", "minishlab/blink-code-16M-int8"]) == 0

    vec_dir = repo / ".codectx" / "vectors"
    sym_mat = np.load(vec_dir / "minishlab_blink-code-16M-int8.npy", allow_pickle=False)
    chunk_mat = np.load(vec_dir / "minishlab_blink-code-16M-int8.chunks.npy", allow_pickle=False)
    assert sym_mat.dtype == np.int8
    assert chunk_mat.dtype == np.int8

    capsys.readouterr()
    assert main(["gc", str(repo), "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert any("blink-code-16M." in f for f in dry["removed_files"])
    assert (vec_dir / "minishlab_blink-code-16M.npy").exists()

    assert main(["gc", str(repo), "--json"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["freed_bytes"] > 0
    assert not (vec_dir / "minishlab_blink-code-16M.npy").exists()
    assert (vec_dir / "minishlab_blink-code-16M-int8.npy").exists()


def test_java_license_imports_stripped_and_javadoc_bound(tmp_path):
    java_src = """/*
 * Licensed to the Apache Software Foundation (ASF) under one or more
 * contributor license agreements.
 */
package org.example.client;

import java.util.List;
import org.example.common.Record;

/**
 * Public client for publishing records to topics.
 */
public class TopicPublisher {
    public void sendRecord() {
        publish();
    }
    private void publish() {}
}
"""
    (tmp_path / "TopicPublisher.java").write_text(java_src)
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    with sqlite3.connect(tmp_path / ".codectx" / DATABASE) as db:
        rows = db.execute("SELECT start_line, end_line, scope, context FROM chunks").fetchall()
    assert not any(sl == 1 for sl, *_ in rows)
    assert not any("import java.util" in ctx for _, _, _, ctx in rows)
    doc_hits = search_bodies(tmp_path / ".codectx", "publishing records topics")
    assert doc_hits and doc_hits[0].scope == "TopicPublisher"


def test_unified_body_hybrid_context_attaches_graph_without_store_load(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.delenv("CODECTX_MODEL_NAME", raising=False)
    (tmp_path / "app.py").write_text(
        "def leaf_compute(x):\n"
        "    return x * 42\n\n"
        "def dispatch_work(x):\n"
        '    """Publish records into batch queue."""\n'
        "    return leaf_compute(x)\n\n"
        "def controller(x):\n"
        "    return dispatch_work(x)\n"
    )
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    assert main(["embed", str(tmp_path), "--bodies"]) == 0

    with monkeypatch.context() as patch:

        def fail_store_load(*args, **kwargs):
            pytest.fail("unified body-hybrid context loaded full Store")

        patch.setattr(Store, "_load", fail_store_load)
        capsys.readouterr()
        assert (
            main(
                [
                    "context",
                    "publish records batch queue",
                    str(tmp_path),
                    "--mode",
                    "body-hybrid",
                    "--tokens",
                    "3000",
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
    assert "dispatch_work" in out
    assert "[via callee" in out or "[via caller" in out


def test_symbol_stats_and_exact_test_identifier_ranking(tmp_path):
    (tmp_path / "src" / "main" / "java" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "test" / "java" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "main" / "java" / "pkg" / "Core.java").write_text(
        "public class Core {\n    public void streamsWithBuilder() {}\n}\n"
        "class SubA extends Core {}\nclass SubB extends Core {}\n"
    )
    (tmp_path / "src" / "test" / "java" / "pkg" / "CoreTests.java").write_text(
        "public class CoreTests {\n    void uniqueTestFactoryMethodName() { new Core().streamsWithBuilder(); }\n}\n"
    )
    assert main(["index", str(tmp_path), "--bodies"]) == 0
    store = Store.open(tmp_path, readonly=True)
    core = store.symbols_by_name("Core")[0]
    assert store.subtype_count(core.id) == 2

    hits = search_bodies(tmp_path / ".codectx", "uniqueTestFactoryMethodName")
    assert hits and hits[0].path.endswith("CoreTests.java")
