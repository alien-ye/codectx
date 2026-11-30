"""Optional SQLite FTS5 index of line-numbered source passages."""

import json
import os
import sqlite3
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from .chunks import CHUNK_CHARS, CONTEXT_CHARS, PARENT_CHARS, line_range, source_chunks
from .config import load_config
from .ranking import is_symbol_query, path_penalty, rrf_weights, saturate_by_file
from .rerank import rerank_candidates
from .tokens import passage_terms, query_tokens

DATABASE = "bodies.sqlite3"
BODY_VERSION = 5


class BodyWriter:
    def __init__(
        self, db, *, chunk_chars=CHUNK_CHARS, parent_chars=PARENT_CHARS, context_chars=CONTEXT_CHARS
    ):
        self.db = db
        self.chunk_chars = chunk_chars
        self.parent_chars = parent_chars
        self.context_chars = context_chars
        self.hashes = dict(db.execute("SELECT path, digest FROM files"))
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in {0, 2, 3, 4, BODY_VERSION}:
            raise RuntimeError(
                f"Unsupported body index version {version}; rebuild with index --force --bodies."
            )
        if version != BODY_VERSION:
            # Schema and rows migrate in the same transaction as incremental writes.
            db.execute("DROP TABLE IF EXISTS passages")
            db.execute("DROP TABLE IF EXISTS chunks")
            db.execute("DROP TABLE files")
            _create_tables(db)
            self.hashes = {}
            db.execute(f"PRAGMA user_version={BODY_VERSION}")

    def needs_update(self, path, digest):
        return self.hashes.get(path) != digest

    def remove(self, path):
        row = self.db.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
        if not row:
            return
        fid = row[0]
        self.db.execute(
            "DELETE FROM passages WHERE rowid IN (SELECT id FROM chunks WHERE file_id=?)",
            (fid,),
        )
        self.db.execute("DELETE FROM chunks WHERE file_id=?", (fid,))
        self.db.execute("DELETE FROM files WHERE id=?", (fid,))

    def update(self, path, digest, source, symbols):
        if path in self.hashes:
            self.remove(path)
        data = source.encode()
        line_starts = [0, *(i + 1 for i, byte in enumerate(data) if byte == 10)]
        fid = self.db.execute(
            "INSERT INTO files(path,digest,source) VALUES(?,?,?)",
            (path, digest, zlib.compress(data, 3)),
        ).lastrowid
        for chunk in source_chunks(
            source,
            path,
            symbols,
            chunk_chars=self.chunk_chars,
            parent_chars=self.parent_chars,
            context_chars=self.context_chars,
        ):
            start, end = line_range(line_starts, chunk.start, chunk.end)
            body_text = data[chunk.start : chunk.end].decode()
            terms = passage_terms(path, chunk.scope, chunk.context, body_text)
            cid = self.db.execute(
                "INSERT INTO chunks(file_id,start_line,end_line,scope,context,start_byte,end_byte,parent_start,parent_end) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    fid,
                    start,
                    end,
                    chunk.scope,
                    chunk.context,
                    chunk.start,
                    chunk.end,
                    chunk.parent_start,
                    chunk.parent_end,
                ),
            ).lastrowid
            self.db.execute(
                "INSERT INTO passages(rowid,body,scope,terms) VALUES(?,?,?,?)",
                (cid, body_text, chunk.scope, terms),
            )

    def finish(self, seen, generation):
        for path in self.hashes.keys() - seen:
            self.remove(path)
        self.db.execute(
            "INSERT INTO state(id,generation) VALUES(1,?) ON CONFLICT(id) DO UPDATE "
            "SET generation=excluded.generation WHERE generation != excluded.generation",
            (generation,),
        )


def _create_tables(db):
    db.execute(
        "CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, source BLOB NOT NULL)"
    )
    db.execute(
        "CREATE TABLE chunks(id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id), "
        "start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, scope TEXT NOT NULL, context TEXT NOT NULL, "
        "start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL, parent_start INTEGER NOT NULL, parent_end INTEGER NOT NULL)"
    )
    db.execute("CREATE INDEX idx_chunks_file ON chunks(file_id)")
    db.execute(
        "CREATE VIRTUAL TABLE passages USING fts5("
        "body,scope,terms,content='',contentless_delete=1,tokenize='porter unicode61')"
    )


@contextmanager
def body_writer(directory, rebuild=False, *, config=None):
    cfg = config or load_config(index_dir=directory)
    path = directory / DATABASE
    directory.mkdir(parents=True, exist_ok=True)
    temp = None
    if rebuild or not path.exists():
        with NamedTemporaryFile(dir=directory, prefix=".bodies-", delete=False) as stream:
            temp = Path(stream.name)
    try:
        with closing(sqlite3.connect(temp or path, timeout=60)) as db, db:
            db.execute("PRAGMA cache_size=-8000")
            db.execute("BEGIN IMMEDIATE")
            if temp:
                db.execute(
                    "CREATE TABLE state(id INTEGER PRIMARY KEY, generation INTEGER NOT NULL)"
                )
                _create_tables(db)
                db.execute(f"PRAGMA user_version={BODY_VERSION}")
            yield BodyWriter(
                db,
                chunk_chars=cfg.chunk_chars,
                parent_chars=cfg.parent_chars,
                context_chars=cfg.context_chars,
            )
        if temp:
            os.replace(temp, path)
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"Body index at {path}: {exc}. Rebuild with index --force --bodies (requires SQLite FTS5)."
        ) from exc
    finally:
        if temp:
            temp.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class Passage:
    path: str
    start_line: int
    end_line: int
    body: str
    scope: str
    context: str = ""
    start_byte: int = 0
    end_byte: int = 0
    parent_start: int = 0
    parent_end: int = 0
    parent: "Passage | None" = None

    def render(self):
        owner = f"  {self.scope}" if self.scope else ""
        context = f"Context ({self.path})\n{self.context}\n" if self.context else ""
        return f"## {self.path}:{self.start_line}-{self.end_line}{owner}\n{context}```\n{self.body}\n```\n\n"


def search_bodies(index_dir, query, k=10, *, expand=False, hybrid=False, config=None, root=None):
    directory = Path(index_dir).resolve()
    cfg = config or load_config(root, directory)
    path = directory / DATABASE
    if not path.exists():
        raise RuntimeError("No body index. Run codectx index with --bodies first.")
    terms = dict.fromkeys(query_tokens(query))
    match = " OR ".join(f'"{term}"' for term in terms)
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] != BODY_VERSION:
                raise RuntimeError(
                    "Body chunk format has changed. Run codectx index --bodies to upgrade."
                )
            state = db.execute("SELECT generation FROM state WHERE id=1").fetchone()
            manifest = json.loads((directory / "manifest.json").read_bytes())
            if state != (manifest["indexed_at"],):
                raise RuntimeError("Body index is out of date. Run codectx index --bodies again.")
            if not match or k <= 0:
                return []
            fetch = max(6 * k, 80) if hybrid else max(3 * k, 30)
            fts_rows = db.execute(
                "SELECT c.id, f.path, c.start_line, c.end_line, c.scope, c.context, "
                "c.start_byte, c.end_byte, c.parent_start, c.parent_end, f.source "
                "FROM ("
                "  SELECT rowid, bm25(passages,1.0,1.0,0.6) AS rank "
                "  FROM passages WHERE passages MATCH ? ORDER BY rank LIMIT ?"
                ") hit "
                "JOIN chunks c ON c.id = hit.rowid "
                "JOIN files f ON f.id = c.file_id "
                "ORDER BY hit.rank, f.path, c.start_line",
                (match, fetch),
            ).fetchall()
            row_map = {row[0]: row[1:] for row in fts_rows}
            fts_ranks = {row[0]: idx for idx, row in enumerate(fts_rows)}
            sem_ranks = {}
            if hybrid and (directory / "vectors" / "chunks.meta.json").exists():
                from .semantic import search_chunk_vectors

                sem_hits = search_chunk_vectors(
                    directory, query, state[0], fetch, model_name=cfg.model_name, root=root
                )
                if sem_hits:
                    sem_ranks = {cid: idx for idx, (cid, _) in enumerate(sem_hits)}
                    missing = [cid for cid in sem_ranks if cid not in row_map]
                    for start in range(0, len(missing), 500):
                        batch = missing[start : start + 500]
                        placeholders = ",".join("?" * len(batch))
                        for row in db.execute(
                            "SELECT c.id, f.path, c.start_line, c.end_line, c.scope, c.context, "
                            "c.start_byte, c.end_byte, c.parent_start, c.parent_end, f.source "
                            f"FROM chunks c JOIN files f ON f.id = c.file_id WHERE c.id IN ({placeholders})",
                            batch,
                        ):
                            row_map[row[0]] = row[1:]
            sym_q = is_symbol_query(query)
            w_lex, w_sem = rrf_weights(query, cfg) if sem_ranks else (1.0, 0.0)
            rrf_k = cfg.rrf_k
            q_terms = list(terms)
            scored = []
            for cid in fts_ranks.keys() | sem_ranks.keys():
                if cid not in row_map:
                    continue
                score = 0.0
                if cid in fts_ranks:
                    score += w_lex / (rrf_k + fts_ranks[cid] + 1)
                if cid in sem_ranks:
                    score += w_sem / (rrf_k + sem_ranks[cid] + 1)
                file_path = row_map[cid][0]
                scored.append(
                    (score * path_penalty(file_path, q_terms, cfg), cid, file_path, score)
                )
            scored.sort(key=lambda item: (-item[0], item[2], row_map[item[1]][1]))
            if cfg.rerank_enabled and (hybrid or sym_q):
                # Cap per-file chunks before taking the Stage-2 rerank pool so diverse files enter.
                pool_limit = max(cfg.rerank_pool, k * 2)
                file_counts = {}
                pool_items = []
                for _sc, cid, fp, raw_sc in scored:
                    seen_cnt = file_counts.get(fp, 0)
                    if seen_cnt >= 2:
                        continue
                    file_counts[fp] = seen_cnt + 1
                    pool_items.append((raw_sc, cid, fp))
                    if len(pool_items) >= pool_limit:
                        break
                candidates = []
                sources_cache = {}
                for rank_idx, (raw_sc, cid, fp) in enumerate(pool_items):
                    _, sl, el, scope, ctx, sb, eb, _, _, compressed = row_map[cid]
                    src_data = sources_cache.get(fp)
                    if src_data is None:
                        src_data = zlib.decompress(compressed)
                        sources_cache[fp] = src_data
                    body_txt = src_data[sb:eb].decode("utf-8", "replace")
                    candidates.append(
                        {
                            "cid": cid,
                            "file_path": fp,
                            "start_line": sl,
                            "end_line": el,
                            "scope": scope,
                            "context": ctx,
                            "terms": passage_terms(fp, scope, ctx, body_txt),
                            "stage1": raw_sc,
                            "stage1_rank": rank_idx,
                        }
                    )
                scored = rerank_candidates(
                    directory, query, candidates, config=cfg, sym_query=sym_q
                )
            else:
                scored = [(sc, cid, fp) for sc, cid, fp, _ in scored]
            decayed = saturate_by_file(
                scored,
                lambda item: item[0],
                lambda item: item[2],
                decay=cfg.file_saturation_decay,
                threshold=1,
            )[:k]
            sources = {}
            hits = []
            for _, (_, cid, _file) in decayed:
                (
                    file_path,
                    start_line,
                    end_line,
                    scope,
                    context,
                    start_byte,
                    end_byte,
                    parent_start,
                    parent_end,
                    compressed,
                ) = row_map[cid]
                data = sources.get(file_path)
                if data is None:
                    data = zlib.decompress(compressed)
                    sources[file_path] = data
                hit = Passage(
                    file_path,
                    start_line,
                    end_line,
                    data[start_byte:end_byte].decode(),
                    scope,
                    context,
                    start_byte,
                    end_byte,
                    parent_start,
                    parent_end,
                )
                parent = None
                if (
                    expand
                    and (parent_start, parent_end) != (start_byte, end_byte)
                    and parent_end - parent_start <= cfg.parent_chars * 4
                ):
                    text = data[parent_start:parent_end].decode()
                    if text and len(text) <= cfg.parent_chars:
                        first = data[:parent_start].count(b"\n") + 1
                        last = first + text.count("\n") - int(text.endswith("\n"))
                        parent = replace(
                            hit,
                            body=text,
                            start_line=first,
                            end_line=last,
                            start_byte=parent_start,
                            end_byte=parent_end,
                        )
                hits.append(replace(hit, parent=parent) if expand else hit)
            return hits
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"Cannot search body index: {exc}. Rebuild with index --force --bodies."
        ) from exc
