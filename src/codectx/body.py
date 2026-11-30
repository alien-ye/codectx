"""Optional SQLite FTS5 index of line-numbered source passages."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from .chunks import PARENT_CHARS, line_range, source_chunks
from .tokens import passage_terms, query_tokens

DATABASE = "bodies.sqlite3"
BODY_VERSION = 3


class BodyWriter:
    def __init__(self, db):
        self.db = db
        self.hashes = dict(db.execute("SELECT path, digest FROM files"))
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in {0, 2, BODY_VERSION}:
            raise RuntimeError(
                f"Unsupported body index version {version}; rebuild with index --force --bodies."
            )
        if version != BODY_VERSION:
            # Schema and rows migrate in the same transaction as incremental writes.
            if version == 0:
                db.execute("ALTER TABLE files ADD COLUMN source BLOB")
            db.execute("DROP TABLE passages")
            _create_passages(db)
            self.hashes = {}
            db.execute("DELETE FROM files")
            db.execute(f"PRAGMA user_version={BODY_VERSION}")

    def needs_update(self, path, digest):
        return self.hashes.get(path) != digest

    def remove(self, path):
        self.db.execute(
            "DELETE FROM passages WHERE rowid BETWEEN "
            "(SELECT first_row FROM files WHERE path=?) AND (SELECT last_row FROM files WHERE path=?)",
            (path, path),
        )
        self.db.execute("DELETE FROM files WHERE path=?", (path,))

    def update(self, path, digest, source, symbols):
        if path in self.hashes:
            self.remove(path)
        first = last = None
        data = source.encode()
        line_starts = [0, *(i + 1 for i, byte in enumerate(data) if byte == 10)]
        for chunk in source_chunks(source, path, symbols):
            start, end = line_range(line_starts, chunk.start, chunk.end)
            body_text = data[chunk.start : chunk.end].decode()
            terms = passage_terms(path, chunk.scope, chunk.context, body_text)
            last = self.db.execute(
                "INSERT INTO passages(body,scope,terms,path,start_line,end_line,context,start_byte,end_byte,parent_start,parent_end) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    body_text,
                    chunk.scope,
                    terms,
                    path,
                    start,
                    end,
                    chunk.context,
                    chunk.start,
                    chunk.end,
                    chunk.parent_start,
                    chunk.parent_end,
                ),
            ).lastrowid
            if first is None:
                first = last
        self.db.execute("INSERT INTO files VALUES(?,?,?,?,?)", (path, digest, first, last, data))

    def finish(self, seen, generation):
        for path in self.hashes.keys() - seen:
            self.remove(path)
        self.db.execute(
            "INSERT INTO state(id,generation) VALUES(1,?) ON CONFLICT(id) DO UPDATE "
            "SET generation=excluded.generation WHERE generation != excluded.generation",
            (generation,),
        )


def _create_passages(db):
    db.execute(
        "CREATE VIRTUAL TABLE passages USING fts5(body,scope,terms,path UNINDEXED,start_line UNINDEXED,"
        "end_line UNINDEXED,context UNINDEXED,start_byte UNINDEXED,end_byte UNINDEXED,"
        "parent_start UNINDEXED,parent_end UNINDEXED, tokenize='porter unicode61')"
    )


@contextmanager
def body_writer(directory, rebuild=False):
    path = directory / DATABASE
    directory.mkdir(parents=True, exist_ok=True)
    temp = None
    if rebuild or not path.exists():
        with NamedTemporaryFile(dir=directory, prefix=".bodies-", delete=False) as stream:
            temp = Path(stream.name)
    try:
        with closing(sqlite3.connect(temp or path, timeout=60)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if temp:
                db.execute(
                    "CREATE TABLE files(path TEXT PRIMARY KEY, digest TEXT, first_row INT, last_row INT, source BLOB)"
                )
                db.execute(
                    "CREATE TABLE state(id INTEGER PRIMARY KEY, generation INTEGER NOT NULL)"
                )
                _create_passages(db)
                db.execute(f"PRAGMA user_version={BODY_VERSION}")
            yield BodyWriter(db)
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


def search_bodies(index_dir, query, k=10, *, expand=False):
    directory = Path(index_dir).resolve()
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
            rows = db.execute(
                "SELECT path,start_line,end_line,body,scope,context,start_byte,end_byte,parent_start,parent_end "
                "FROM passages WHERE passages MATCH ? "
                "ORDER BY bm25(passages,1.0,1.0,0.6), path, start_line LIMIT ?",
                (match, k),
            )
            hits = [Passage(*row) for row in rows]
            if expand:
                expanded = []
                for hit in hits:
                    parent = None
                    if (hit.parent_start, hit.parent_end) != (
                        hit.start_byte,
                        hit.end_byte,
                    ) and hit.parent_end - hit.parent_start <= PARENT_CHARS * 4:
                        raw = db.execute(
                            "SELECT substr(source,?+1,?-?) FROM files WHERE path=?",
                            (hit.parent_start, hit.parent_end, hit.parent_start, hit.path),
                        ).fetchone()[0]
                        text = raw.decode() if raw else ""
                        if text and len(text) <= PARENT_CHARS:
                            # Compute citations from the stored snapshot, independently of the checkout.
                            first = (
                                db.execute(
                                    "SELECT substr(source,1,?) FROM files WHERE path=?",
                                    (hit.parent_start, hit.path),
                                )
                                .fetchone()[0]
                                .count(b"\n")
                                + 1
                            )
                            last = first + text.count("\n") - int(text.endswith("\n"))
                            parent = replace(
                                hit,
                                body=text,
                                start_line=first,
                                end_line=last,
                                start_byte=hit.parent_start,
                                end_byte=hit.parent_end,
                            )
                    expanded.append(replace(hit, parent=parent))
                hits = expanded
            return hits
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"Cannot search body index: {exc}. Rebuild with index --force --bodies."
        ) from exc
