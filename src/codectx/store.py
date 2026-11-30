"""SQLite-backed store with integer foreign keys and content-keyed vector identities."""

import gc
import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from tempfile import NamedTemporaryFile

import orjson

FORMAT_VERSION = 3
VECTORS_IDS_VERSION = 2
INDEX_DB = "index.sqlite3"


class Record:
    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(**{f.name: value[f.name] for f in fields(cls) if f.name in value})


@dataclass(slots=True)
class FileRecord(Record):
    path: str
    lang: str
    content_hash: str
    mtime_ns: int
    size: int
    extraction_version: int = 0


@dataclass(slots=True)
class SymbolRecord(Record):
    file_path: str
    name: str
    qualified_name: str
    kind: str
    start_line: int = 1
    end_line: int = 1
    start_byte: int = 0
    end_byte: int = 0
    signature: str | None = None
    docstring: str | None = None
    parent_id: int | None = None
    parse_ok: bool = True
    id: int = 0
    canonical_name: str | None = None
    arity: int | None = None
    variadic: bool = False
    override_signature: str | None = None

    def accepts_arity(self, arity):
        return (
            arity is None
            or self.arity is None
            or self.arity == arity
            or (self.variadic and arity >= self.arity - 1)
        )


@dataclass(slots=True)
class RefRecord(Record):
    source_qualifier: str
    target_name: str
    kind: str
    line: int | None = None
    column: int | None = None
    resolution_kind: str = "unresolved"
    candidate_count: int = 0
    file_path: str = ""
    source_start_byte: int | None = None
    target_qualified: str | None = None
    receiver: str | None = None
    receiver_type: str | None = None
    arity: int | None = None
    evidence: str | None = None
    alias: str | None = None
    target_kind: str | None = None

    def to_dict(self):
        # Keep the original wire fields, eliding absent semantic hints on large indexes.
        row = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if value is not None or field.name in {"line", "column"}:
                row[field.name] = value
        return row


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


def jsonl(records):
    return b"".join((json.dumps(r.to_dict(), ensure_ascii=False) + "\n").encode() for r in records)


def atomic_records(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("wb") as stream:
        for record in records:
            stream.write((json.dumps(record.to_dict(), ensure_ascii=False) + "\n").encode())
    os.replace(temp, path)


def _write_index_db(index_dir, files, symbols, refs, stats_rows=()):
    index_dir.mkdir(parents=True, exist_ok=True)
    path = index_dir / INDEX_DB
    with NamedTemporaryFile(dir=index_dir, prefix=".index-", delete=False) as stream:
        temp = Path(stream.name)
    try:
        db = sqlite3.connect(temp)
        try:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA cache_size=-8000")
            db.execute(
                "CREATE TABLE files("
                "id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, lang TEXT NOT NULL, "
                "content_hash TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, "
                "extraction_version INTEGER NOT NULL DEFAULT 0)"
            )
            db.execute("CREATE TABLE strings(id INTEGER PRIMARY KEY, val TEXT NOT NULL UNIQUE)")
            db.execute(
                "CREATE TABLE symbols("
                "id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id), "
                "name TEXT NOT NULL, qualified_name TEXT NOT NULL, kind_id INTEGER NOT NULL REFERENCES strings(id), "
                "start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, "
                "start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL, "
                "signature TEXT, docstring TEXT, parent_id INTEGER, parse_ok INTEGER NOT NULL, "
                "canonical_name TEXT, arity INTEGER, variadic INTEGER NOT NULL, override_signature TEXT)"
            )
            db.execute(
                "CREATE TABLE symbol_stats("
                "symbol_id INTEGER PRIMARY KEY, subtype_count INTEGER NOT NULL, caller_count INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE refs("
                "id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id), "
                "src_q_id INTEGER NOT NULL REFERENCES strings(id), target_name TEXT NOT NULL, "
                "kind_id INTEGER NOT NULL REFERENCES strings(id), line INTEGER, col INTEGER, "
                "res_id INTEGER NOT NULL REFERENCES strings(id), candidate_count INTEGER NOT NULL, "
                "source_start_byte INTEGER, tq_id INTEGER REFERENCES strings(id), "
                "receiver TEXT, rt_id INTEGER REFERENCES strings(id), arity INTEGER, "
                "ev_id INTEGER REFERENCES strings(id), tk_id INTEGER REFERENCES strings(id), alias TEXT)"
            )
            file_ids = {}
            file_rows = []
            for fid, rec in enumerate(files, 1):
                file_ids[rec.path] = fid
                file_rows.append(
                    (
                        fid,
                        rec.path,
                        rec.lang,
                        rec.content_hash,
                        rec.mtime_ns,
                        rec.size,
                        rec.extraction_version,
                    )
                )
            db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?)", file_rows)
            del file_rows

            string_ids = {}

            def intern(val):
                if val is None:
                    return None
                sid = string_ids.get(val)
                if sid is None:
                    sid = len(string_ids) + 1
                    string_ids[val] = sid
                return sid

            batch = []
            for s in symbols:
                batch.append(
                    (
                        s.id,
                        file_ids[s.file_path],
                        s.name,
                        s.qualified_name,
                        intern(s.kind),
                        s.start_line,
                        s.end_line,
                        s.start_byte,
                        s.end_byte,
                        s.signature,
                        s.docstring,
                        s.parent_id,
                        int(s.parse_ok),
                        s.canonical_name,
                        s.arity,
                        int(s.variadic),
                        s.override_signature,
                    )
                )
                if len(batch) >= 25000:
                    db.executemany(
                        "INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch
                    )
                    batch.clear()
            if batch:
                db.executemany(
                    "INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch
                )
                batch.clear()

            for start in range(0, len(stats_rows), 25000):
                db.executemany(
                    "INSERT INTO symbol_stats VALUES(?,?,?)", stats_rows[start : start + 25000]
                )

            ref_batch = []
            for rid, r in enumerate(refs, 1):
                ref_batch.append(
                    (
                        rid,
                        file_ids[r.file_path],
                        intern(r.source_qualifier),
                        r.target_name,
                        intern(r.kind),
                        r.line,
                        r.column,
                        intern(r.resolution_kind),
                        r.candidate_count,
                        r.source_start_byte,
                        intern(r.target_qualified),
                        r.receiver,
                        intern(r.receiver_type),
                        r.arity,
                        intern(r.evidence),
                        intern(r.target_kind),
                        r.alias,
                    )
                )
                if len(ref_batch) >= 50000:
                    db.executemany(
                        "INSERT INTO refs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ref_batch
                    )
                    ref_batch.clear()
            if ref_batch:
                db.executemany(
                    "INSERT INTO refs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ref_batch
                )
                ref_batch.clear()

            string_batch = []
            for val, sid in string_ids.items():
                string_batch.append((sid, val))
                if len(string_batch) >= 25000:
                    db.executemany("INSERT INTO strings VALUES(?,?)", string_batch)
                    string_batch.clear()
            if string_batch:
                db.executemany("INSERT INTO strings VALUES(?,?)", string_batch)
                string_batch.clear()
            string_ids.clear()
            db.execute("CREATE INDEX idx_symbols_file_line ON symbols(file_id, start_line)")
            db.execute("CREATE INDEX idx_refs_file_src ON refs(file_id, src_q_id)")
            db.execute("CREATE INDEX idx_refs_target ON refs(target_name)")
            db.execute(f"PRAGMA user_version={FORMAT_VERSION}")
            db.commit()
        finally:
            db.close()
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _safe_filename(model_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", model_id)


class Store:
    def __init__(
        self,
        index_dir,
        root=None,
        readonly=False,
        recover=False,
        ref_kinds=None,
        *,
        lazy_refs=False,
    ):
        self.index_dir = Path(index_dir).resolve()
        self.root = Path(root or self.index_dir.parent).resolve()
        self.readonly = readonly
        self._ref_kinds = frozenset(ref_kinds) if ref_kinds is not None else None
        self._lazy_refs = bool(lazy_refs)
        self._refs_loaded = not self._lazy_refs
        self._manifest = {}
        self._files = {}
        self._symbols = []
        self._refs = []
        self._next_id = 1
        self._dirty = False
        self._replacements = None
        self._batch_ref_base = 0
        self._subtype_counts = {}
        self._caller_counts = {}
        self._has_symbol_stats = False
        if self.index_dir.exists() and not recover:
            self._load(use_manifest_root=root is None)
        self._rebuild_maps()

    @classmethod
    def open(cls, root, readonly=False, recover=False):
        return cls(Path(root).resolve() / ".codectx", root, readonly, recover)

    @classmethod
    def open_at(cls, index_dir, readonly=False, recover=False):
        return cls(index_dir, readonly=readonly, recover=recover)

    def _load(self, *, use_manifest_root):
        p = self.index_dir / "manifest.json"
        if p.exists():
            self._manifest = json.loads(p.read_bytes())
            if self._manifest.get("format_version") != FORMAT_VERSION:
                raise RuntimeError("Unsupported index format; rebuild using index --force")
            if use_manifest_root:
                self.root = Path(self._manifest.get("root", self.root))
        index_path = self.index_dir / INDEX_DB
        if not index_path.exists():
            if self._manifest:
                raise RuntimeError("Missing index.sqlite3; rebuild using index --force")
            return
        try:
            with closing(sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] != FORMAT_VERSION:
                    raise RuntimeError("Unsupported index format; rebuild using index --force")
                strings = dict(db.execute("SELECT id, val FROM strings"))
                file_by_id = {}
                files = {}
                for fid, path, lang, content_hash, mtime_ns, size, ext_ver in db.execute(
                    "SELECT id, path, lang, content_hash, mtime_ns, size, extraction_version FROM files"
                ):
                    file_by_id[fid] = path
                    files[path] = FileRecord(path, lang, content_hash, mtime_ns, size, ext_ver)
                self._files = files
                self._symbols = [
                    SymbolRecord(
                        file_path=file_by_id[fid],
                        name=name,
                        qualified_name=qname,
                        kind=strings[kind_id],
                        start_line=start_line,
                        end_line=end_line,
                        start_byte=start_byte,
                        end_byte=end_byte,
                        signature=sig,
                        docstring=doc,
                        parent_id=parent_id,
                        parse_ok=bool(parse_ok),
                        id=sid,
                        canonical_name=canonical,
                        arity=arity,
                        variadic=bool(variadic),
                        override_signature=override_sig,
                    )
                    for (
                        sid,
                        fid,
                        name,
                        qname,
                        kind_id,
                        start_line,
                        end_line,
                        start_byte,
                        end_byte,
                        sig,
                        doc,
                        parent_id,
                        parse_ok,
                        canonical,
                        arity,
                        variadic,
                        override_sig,
                    ) in db.execute(
                        "SELECT id, file_id, name, qualified_name, kind_id, start_line, end_line, "
                        "start_byte, end_byte, signature, docstring, parent_id, parse_ok, "
                        "canonical_name, arity, variadic, override_signature FROM symbols ORDER BY id"
                    )
                ]
                has_stats = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='symbol_stats'"
                ).fetchone()
                if has_stats:
                    self._has_symbol_stats = True
                    for sid, sub_cnt, call_cnt in db.execute(
                        "SELECT symbol_id, subtype_count, caller_count FROM symbol_stats"
                    ):
                        if sub_cnt:
                            self._subtype_counts[sid] = sub_cnt
                        if call_cnt:
                            self._caller_counts[sid] = call_cnt
                if self._ref_kinds == frozenset() or self._lazy_refs:
                    self._refs = []
                else:
                    self._refs = self._read_refs_from_db(db, strings, file_by_id)
                    self._refs_loaded = True
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"Corrupt index database at {index_path}: {exc}. Rebuild using index --force"
            ) from exc
        self._next_id = max((s.id for s in self._symbols), default=0) + 1

    def _read_refs_from_db(self, db, strings, file_by_id):
        query = (
            "SELECT file_id, src_q_id, target_name, kind_id, line, col, res_id, "
            "candidate_count, source_start_byte, tq_id, receiver, rt_id, arity, "
            "ev_id, tk_id, alias FROM refs"
        )
        params = ()
        if self._ref_kinds is not None:
            kind_ids = [sid for sid, val in strings.items() if val in self._ref_kinds]
            if not kind_ids:
                return []
            placeholders = ",".join("?" * len(kind_ids))
            query += f" WHERE kind_id IN ({placeholders})"
            params = tuple(kind_ids)
        return [
            RefRecord(
                source_qualifier=strings[src_q_id],
                target_name=target_name,
                kind=strings[kind_id],
                line=line,
                column=col,
                resolution_kind=strings[res_id],
                candidate_count=candidate_count,
                file_path=file_by_id[fid],
                source_start_byte=source_start_byte,
                target_qualified=strings.get(tq_id) if tq_id is not None else None,
                receiver=receiver,
                receiver_type=strings.get(rt_id) if rt_id is not None else None,
                arity=arity,
                evidence=strings.get(ev_id) if ev_id is not None else None,
                alias=alias,
                target_kind=strings.get(tk_id) if tk_id is not None else None,
            )
            for (
                fid,
                src_q_id,
                target_name,
                kind_id,
                line,
                col,
                res_id,
                candidate_count,
                source_start_byte,
                tq_id,
                receiver,
                rt_id,
                arity,
                ev_id,
                tk_id,
                alias,
            ) in db.execute(query, params)
        ]

    def _ensure_refs(self):
        if self._refs_loaded:
            return
        self._refs_loaded = True
        index_path = self.index_dir / INDEX_DB
        if not index_path.exists() or self._ref_kinds == frozenset():
            return
        with closing(sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True)) as db:
            strings = dict(db.execute("SELECT id, val FROM strings"))
            file_by_id = dict(db.execute("SELECT id, path FROM files"))
            loaded = self._read_refs_from_db(db, strings, file_by_id)
        if self._refs:
            self._refs = loaded + self._refs
        else:
            self._refs = loaded
        self._batch_ref_base += len(loaded)
        self._index_refs(self._refs)

    def _index_refs(self, refs):
        for r in refs:
            self._source_files.add(r.file_path)
            self.outgoing[r.file_path, r.source_qualifier].append(r)
            self.incoming[r.target_name].append(r)
            if r.kind == "imports":
                if r.file_path.endswith(".java") and r.alias == "*" and r.target_qualified:
                    self._java_wildcards[r.file_path].append(r.target_qualified)
                elif (
                    (r.file_path == "__init__.py" or r.file_path.endswith("/__init__.py"))
                    and r.target_qualified
                    and r.alias
                ):
                    pkg = (
                        r.file_path[: -len("/__init__.py")].replace("/", ".")
                        if r.file_path.endswith("/__init__.py")
                        else ""
                    )
                    exported = f"{pkg}.{r.alias}" if pkg else r.alias
                    if exported != r.target_qualified:
                        self._py_reexports[exported] = r.target_qualified
                        self._py_reexports_by_tail[r.alias].append(exported)

    def _rebuild_maps(self):
        self._source_files = {s.file_path for s in self._symbols} | {
            r.file_path for r in self._refs
        }
        self._arity_cache = {}
        self._receiver_names = {}
        self._methods = None
        self._java_package = {}
        self._java_wildcards = defaultdict(list)
        self._py_reexports = {}
        self._py_reexports_by_tail = defaultdict(list)
        self.by_id = {s.id: s for s in self._symbols}
        self.by_file = defaultdict(list)
        self.by_name = defaultdict(list)
        self.by_qname = defaultdict(list)
        self.by_file_qname = defaultdict(list)
        self.outgoing = defaultdict(list)
        self.incoming = defaultdict(list)
        for s in self._symbols:
            self.by_file[s.file_path].append(s)
            self.by_name[s.name].append(s)
            self.by_qname[s.qualified_name].append(s)
            self.by_file_qname[s.file_path, s.qualified_name].append(s)
            if (
                s.canonical_name
                and s.file_path.endswith(".java")
                and s.file_path not in self._java_package
            ):
                suffix = "." + s.qualified_name
                if s.canonical_name.endswith(suffix):
                    self._java_package[s.file_path] = s.canonical_name[: -len(suffix)]
                elif s.canonical_name == s.qualified_name:
                    self._java_package[s.file_path] = ""
        self._index_refs(self._refs)

    def _write_check(self, metadata=False, *, changed=True):
        if self.readonly:
            raise RuntimeError("Store is read-only")
        if self._ref_kinds is not None and not metadata:
            raise RuntimeError("Partial reference views permit vector metadata writes only")
        self._dirty |= changed

    def get_files(self):
        return self._files

    def upsert_file(self, rec):
        self._write_check(changed=self._files.get(rec.path) != rec)
        self._files[rec.path] = rec

    @contextmanager
    def batch_replacements(self):
        """The index scan replaces each discovered file once. Compact the old rows in one pass."""
        symbols = len(self._symbols)
        self._batch_ref_base = len(self._refs)
        self._replacements = set()
        try:
            yield
        finally:
            paths, self._replacements = self._replacements, None
            ref_base = self._batch_ref_base
            self._batch_ref_base = 0
            if paths:
                self._symbols[:symbols] = [
                    s for s in self._symbols[:symbols] if s.file_path not in paths
                ]
                self._refs[:ref_base] = [
                    r for r in self._refs[:ref_base] if r.file_path not in paths
                ]

    def clear_file_symbols(self, path):
        self._write_check()
        self._ensure_refs()
        if path not in self._source_files:
            return
        self._source_files.discard(path)
        self.by_file.pop(path, None)
        if self._replacements is not None:
            self._replacements.add(path)
            return
        self._symbols = [s for s in self._symbols if s.file_path != path]
        self._refs = [r for r in self._refs if r.file_path != path]

    def delete_file(self, path):
        self.clear_file_symbols(path)
        self._files.pop(path, None)
        self._manifest.pop("error:" + path, None)

    def clear(self):
        self._write_check()
        self._refs_loaded = True
        self._files, self._symbols, self._refs = {}, [], []
        self._manifest = {}
        self._next_id = 1
        self._rebuild_maps()

    def add_symbol(self, rec):
        self._write_check()
        rec.id = self._next_id
        self._next_id += 1
        self._symbols.append(rec)
        self.by_file[rec.file_path].append(rec)
        self._source_files.add(rec.file_path)
        return rec.id

    def all_symbols(self):
        return self._symbols

    def symbols_for_file(self, path):
        return sorted(self.by_file.get(path, ()), key=lambda s: s.start_line)

    def symbol_by_id(self, sid):
        return self.by_id.get(sid)

    def symbols_by_name(self, name):
        return self.by_name.get(name, [])

    def add_ref(self, rec):
        self._write_check()
        self._refs.append(rec)
        self._source_files.add(rec.file_path)

    def all_refs(self):
        self._ensure_refs()
        return self._refs

    def refs_from(self, sid):
        self._ensure_refs()
        s = self.symbol_by_id(sid)
        if not s:
            return []
        return [
            r
            for r in self.outgoing.get((s.file_path, s.qualified_name), ())
            if r.source_start_byte is None or r.source_start_byte == s.start_byte
        ]

    def ref_sources(self, ref):
        candidates = self.by_file_qname.get((ref.file_path, ref.source_qualifier), ())
        return [
            s
            for s in candidates
            if ref.source_start_byte is None or s.start_byte == ref.source_start_byte
        ]

    @property
    def methods(self):
        self._ensure_refs()
        if self._methods is None:
            from .dispatch import MethodResolver

            self._methods = MethodResolver(self)
        return self._methods

    def _match_canonical(self, candidates, name, python):
        matched = [
            s
            for s in candidates
            if s.canonical_name
            and s.file_path.endswith(".py") == python
            and (s.canonical_name == name or (python and s.canonical_name.endswith("." + name)))
        ]
        if matched or not python or not self._py_reexports:
            return matched
        tail = name.rsplit(".", 1)[-1]
        frontier = [
            k
            for k in self._py_reexports_by_tail.get(tail, ())
            if k == name or k.endswith("." + name)
        ]
        seen = set(frontier)
        targets = set()
        for _ in range(4):
            if not frontier:
                break
            nxt = []
            for key in frontier:
                target = self._py_reexports[key]
                targets.add(target)
                if target in self._py_reexports and target not in seen:
                    seen.add(target)
                    nxt.append(target)
            frontier = nxt
        if not targets:
            return []
        return [
            s
            for s in candidates
            if s.canonical_name
            and s.file_path.endswith(".py")
            and any(s.canonical_name == t or s.canonical_name.endswith("." + t) for t in targets)
        ]

    def _java_scope_candidates(self, candidates, file_path, name):
        local = [s for s in candidates if s.file_path == file_path]
        if local:
            return local
        pkg = self._java_package.get(file_path, "")
        pkg_target = f"{pkg}.{name}" if pkg else name
        same_pkg = [s for s in candidates if s.canonical_name == pkg_target]
        if same_pkg:
            return same_pkg
        wildcards = self._java_wildcards.get(file_path)
        if wildcards:
            wild_targets = {f"{wp}.{name}" for wp in wildcards}
            wild = [s for s in candidates if s.canonical_name in wild_targets]
            if wild:
                return wild
        return candidates

    def type_candidates(self, name, file):
        python = file.endswith(".py")
        candidates = [
            s
            for s in self.by_name.get(name.rsplit(".", 1)[-1], ())
            if s.kind == "class" and s.file_path.endswith(".py") == python
        ]
        if "." in name:
            return self._match_canonical(candidates, name, python)
        if not python:
            return self._java_scope_candidates(candidates, file, name)
        local = [s for s in candidates if s.file_path == file]
        return local or candidates

    def resolve_ref(self, ref):
        if ref.evidence == "dynamic_dispatch":
            return (), "dynamic_dispatch"
        if (
            ref.kind == "calls"
            and ref.file_path.endswith(".py")
            and (ref.receiver_type or "").startswith("builtins.")
        ):
            return (), "builtin_receiver"
        if (ref.kind == "calls" or ref.evidence == "method_reference") and (
            ref.receiver_type or ref.receiver in {"self", "this", "super", "super()"}
        ):
            return self.methods.resolve(ref)
        candidates = self.by_name.get(ref.target_name, ())
        if ref.target_qualified:
            candidates = self._match_canonical(
                candidates, ref.target_qualified, ref.file_path.endswith(".py")
            )
        if ref.kind in {"extends", "implements", "anonymous_base"}:
            candidates = [
                s
                for s in candidates
                if s.kind == "class"
                and s.file_path.endswith(".py") == ref.file_path.endswith(".py")
            ]
            if ref.file_path.endswith(".py") and not ref.target_qualified:
                prefix = ref.source_qualifier.rpartition(".")[0]
                while True:
                    qname = prefix + "." + ref.target_name if prefix else ref.target_name
                    local = [
                        s
                        for s in self.by_file_qname.get((ref.file_path, qname), ())
                        if s.kind == "class" and (ref.line is None or s.start_line < ref.line)
                    ]
                    if local:
                        return local, "scope_match" if len(local) == 1 else "name_match"
                    if not prefix:
                        break
                    prefix = prefix.rpartition(".")[0]
        java_scoped = False
        if (
            not ref.target_qualified
            and ref.file_path.endswith(".java")
            and (
                ref.kind in {"extends", "implements", "anonymous_base"}
                or ref.target_kind == "class"
            )
        ):
            scoped = self._java_scope_candidates(candidates, ref.file_path, ref.target_name)
            java_scoped = len(scoped) < len(candidates)
            candidates = scoped
        if (
            ref.receiver
            and ref.kind == "calls"
            and not ref.target_qualified
            and ref.file_path.endswith(".py")
        ):
            if ref.target_name not in self._receiver_names:
                self._receiver_names[ref.target_name] = [
                    s for s in candidates if s.kind == "method" and s.file_path.endswith(".py")
                ]
            methods = self._receiver_names[ref.target_name]
            return methods, "name_match" if methods else "unresolved"
        if ref.arity is not None:
            key = (ref.target_name, ref.arity)
            if key not in self._arity_cache:
                self._arity_cache[key] = [
                    s
                    for s in self.by_name.get(ref.target_name, ())
                    if s.kind == "method"
                    and not s.file_path.endswith(".py")
                    and s.accepts_arity(ref.arity)
                ]
            candidates = self._arity_cache[key]
        if ref.evidence and not ref.target_qualified:
            candidates = [
                s
                for s in candidates
                if s.file_path.endswith(".py") == ref.file_path.endswith(".py")
            ]
        if ref.target_kind:
            candidates = [s for s in candidates if s.kind == ref.target_kind]
        if ref.evidence == "reflective":
            return candidates, "reflective"
        if not candidates:
            return (), "unresolved"
        if len(candidates) > 1:
            return candidates, "name_match"
        if ref.target_qualified:
            return candidates, "qualified"
        if ref.arity is not None:
            return candidates, "arity_match"
        if len(self.by_name[ref.target_name]) == 1:
            return candidates, "exact"
        return candidates, "scope_match" if java_scoped else "name_match"

    def refs_to_name(self, name):
        self._ensure_refs()
        return self.incoming.get(name, [])

    def get_meta(self, name, default=None):
        return self._manifest.get(name, default)

    def set_meta(self, name, value):
        changed = name not in self._manifest or self._manifest[name] != value
        self._write_check(metadata=name.startswith("vector_"), changed=changed)
        self._manifest[name] = value

    def commit(self):
        if self.readonly:
            raise RuntimeError("Store is read-only")
        if not self._dirty:
            return
        if self._ref_kinds is not None:
            atomic(self.index_dir / "manifest.json", json.dumps(self._manifest, indent=2).encode())
            self._dirty = False
            return
        self._ensure_refs()
        self._symbols.sort(key=lambda s: (s.file_path, s.start_line, s.start_byte))
        for i, s in enumerate(self._symbols, 1):
            s.id = i
        self._rebuild_maps()
        for s in self._symbols:
            parent = self.by_file_qname.get((s.file_path, s.qualified_name.rpartition(".")[0]), [])
            s.parent_id = parent[0].id if len(parent) == 1 else None
        subtype_sets = defaultdict(set)
        caller_sets = defaultdict(set)
        for r in self._refs:
            candidates, r.resolution_kind = self.resolve_ref(r)
            r.candidate_count = len(candidates)
            if not candidates:
                continue
            if r.kind in {"extends", "implements", "anonymous_base"}:
                srcs = self.ref_sources(r)
                for tgt in candidates:
                    if tgt.kind == "class":
                        for src in srcs:
                            if src.kind == "class":
                                subtype_sets[tgt.id].add(src.id)
            elif r.kind in {"calls", "references"} and r.candidate_count <= 3:
                srcs = self.ref_sources(r)
                for tgt in candidates:
                    for src in srcs:
                        if src.id != tgt.id:
                            caller_sets[tgt.id].add(src.id)
        self._subtype_counts = {sid: len(c) for sid, c in subtype_sets.items() if c}
        self._caller_counts = {sid: len(c) for sid, c in caller_sets.items() if c}
        subtype_sets.clear()
        caller_sets.clear()
        self._has_symbol_stats = True
        stats_rows = [
            (sid, self._subtype_counts.get(sid, 0), self._caller_counts.get(sid, 0))
            for sid in sorted(self._subtype_counts.keys() | self._caller_counts.keys())
        ]
        # Free transient resolution caches (MethodResolver, arity/receiver maps) before SQLite write.
        self._arity_cache.clear()
        self._receiver_names.clear()
        self._methods = None
        gc.collect()
        self._refs.sort(
            key=lambda r: (r.file_path, r.line or 0, r.source_qualifier, r.kind, r.target_name)
        )
        self._manifest.update(
            format_version=FORMAT_VERSION,
            root=str(self.root),
            indexed_at=time.time_ns(),
            file_count=len(self._files),
            symbol_count=len(self._symbols),
            ref_count=len(self._refs),
        )
        _write_index_db(
            self.index_dir,
            sorted(self._files.values(), key=lambda r: r.path),
            self._symbols,
            self._refs,
            stats_rows,
        )
        del stats_rows
        gc.collect()
        for legacy in ("files.jsonl", "symbols.jsonl", "refs.jsonl"):
            (self.index_dir / legacy).unlink(missing_ok=True)
        atomic(self.index_dir / "manifest.json", json.dumps(self._manifest, indent=2).encode())
        self._next_id = len(self._symbols) + 1
        self._dirty = False

    def vector_key(self, s):
        return (s.file_path, s.qualified_name, s.start_byte, self._files[s.file_path].content_hash)

    def subtype_count(self, sid):
        if sid in self._subtype_counts:
            return self._subtype_counts[sid]
        if self._has_symbol_stats:
            return 0
        s = self.symbol_by_id(sid)
        if not s or s.kind != "class":
            self._subtype_counts[sid] = 0
            return 0
        from .graph import subtypes

        n = len({h.target.id for h in subtypes(self, sid, 1) if h.target})
        self._subtype_counts[sid] = n
        return n

    def caller_count(self, sid):
        return self._caller_counts.get(sid, 0)

    def set_vectors(self, ids, matrix, model_id):
        import numpy as np

        self._write_check(metadata=True)
        vector_dir = self.index_dir / "vectors"
        vector_dir.mkdir(parents=True, exist_ok=True)
        arr = np.asarray(matrix)
        if arr.dtype != np.int8:
            arr = arr.astype(np.float32, copy=False)
        if len(ids) != len(arr):
            raise ValueError("Vector row count mismatch")
        path = vector_dir / (_safe_filename(model_id) + ".npy")
        with path.with_suffix(".tmp").open("wb") as f:
            np.save(f, arr, allow_pickle=False)
        ids_path = vector_dir / "ids.jsonl"
        temp = ids_path.with_suffix(".tmp")
        with temp.open("wb") as stream:
            for i, sid in enumerate(ids):
                s = self.symbol_by_id(sid)
                if s is None:
                    raise ValueError(f"Unknown symbol id {sid}")
                row = dict(
                    v=2,
                    row=i,
                    file_path=s.file_path,
                    qualified_name=s.qualified_name,
                    start_byte=s.start_byte,
                    content_hash=self._files[s.file_path].content_hash,
                )
                stream.write((json.dumps(row) + "\n").encode())
        os.replace(path.with_suffix(".tmp"), path)
        os.replace(temp, ids_path)
        self._manifest.update(
            vector_model_id=model_id,
            vector_dim=arr.shape[1],
            vector_count=len(ids),
            vector_dtype=str(arr.dtype),
        )

    def get_vectors(self):
        import numpy as np

        model = self.get_meta("vector_model_id")
        if not model:
            return None
        path = self.index_dir / "vectors"
        matrix_path = path / (_safe_filename(model) + ".npy")
        if not (path / "ids.jsonl").exists() or not matrix_path.exists():
            return None
        matrix = np.load(matrix_path, allow_pickle=False, mmap_mode="r")
        ids, rows = [], []
        with (path / "ids.jsonl").open("rb") as stream:
            for line in stream:
                r = orjson.loads(line)
                if r.get("v") != 2:
                    return None
                file = self._files.get(r["file_path"])
                if file is None or file.content_hash != r.get("content_hash"):
                    continue
                candidates = self.by_file_qname.get((r["file_path"], r["qualified_name"]), ())
                s = next((s for s in candidates if s.start_byte == r.get("start_byte")), None)
                if s and 0 <= r["row"] < len(matrix):
                    ids.append(s.id)
                    rows.append(r["row"])
        if not ids:
            return None
        if len(rows) == len(matrix) and all(i == row for i, row in enumerate(rows)):
            return ids, matrix, model
        return ids, matrix[rows], model

    def fingerprint(self):
        digest = hashlib.sha256()
        for symbol in self._symbols:
            if not symbol.parse_ok:
                continue
            file_rec = self._files.get(symbol.file_path)
            if file_rec:
                digest.update(file_rec.content_hash.encode())
                digest.update(b"\0")
            digest.update(orjson.dumps(symbol.to_dict()))
        return digest.hexdigest()

    def vectors_current(self, model_id):
        if self.get_meta("vector_model_id") != model_id:
            return False
        if self.get_meta("vector_fingerprint") != self.fingerprint():
            return False
        expected = sum(1 for s in self._symbols if s.parse_ok)
        if self.get_meta("vector_count") != expected:
            return False
        vector_dir = self.index_dir / "vectors"
        matrix_path = vector_dir / (_safe_filename(model_id) + ".npy")
        return (vector_dir / "ids.jsonl").exists() and matrix_path.exists()

    def stats(self):
        return dict(
            files_total=len(self._files),
            files_by_language=dict(Counter(r.lang for r in self._files.values())),
            symbols_total=len(self._symbols),
            refs_total=self._manifest.get("ref_count", len(self._refs))
            if (self._ref_kinds is not None or not self._refs_loaded)
            else len(self._refs),
            index=str(self.index_dir),
        )

    def close(self):
        pass

    def is_empty(self):
        return not self._files
