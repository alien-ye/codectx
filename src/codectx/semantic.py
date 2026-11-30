import hashlib
import json
import os
import sqlite3
import zlib
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import load_config
from .store import _safe_filename, atomic


def _env_model_name(root=None, index_dir=None):
    return load_config(root, index_dir).model_name


def _compose_doc(sym):
    return "\n".join(
        str(x)
        for x in (
            sym.name,
            sym.name,
            sym.qualified_name if sym.qualified_name != sym.name else None,
            sym.signature,
            sym.docstring,
        )
        if x
    )


def _compose_chunk_doc(path, scope, context, body):
    parts = [f"File: {path}"]
    if scope:
        parts.append(f"Scope: {scope}")
    if context:
        parts.append(context)
    parts.append(body)
    return "\n".join(parts)


@lru_cache(maxsize=2)
def _load_model(name):
    from model2vec import StaticModel

    return StaticModel.from_pretrained(name)


@dataclass(frozen=True, slots=True)
class SemanticHit:
    symbol_id: int
    score: float


def _matrix_norms(matrix):
    import numpy as np

    norms = np.empty(len(matrix), dtype=np.float32)
    for start in range(0, len(matrix), 8192):
        norms[start : start + 8192] = np.maximum(
            np.linalg.norm(matrix[start : start + 8192], axis=1), 1e-12
        )
    return norms


def _top_k_indices(matrix, norms, model, query, k):
    import numpy as np

    if matrix is None or len(matrix) == 0 or k <= 0:
        return []
    vec = model.encode([query], use_multiprocessing=False)[0]
    norm = np.linalg.norm(vec)
    if norm == 0:
        return []
    scores = (matrix @ (vec / norm)) / norms
    limit = min(k, len(scores))
    indices = np.argpartition(-scores, limit - 1)[:limit]
    return [(int(i), float(scores[i])) for i in sorted(indices, key=lambda i: (-scores[i], i))]


def _encode_docs_cached(index_dir, docs, model_name, work_path, *, force=False):
    import numpy as np

    model = _load_model(model_name)
    if not docs:
        return np.zeros((0, model.dim), dtype=np.float32), 0, 0
    vector_dir = Path(index_dir) / "vectors"
    vector_dir.mkdir(parents=True, exist_ok=True)
    cache_path = vector_dir / (_safe_filename(model_name) + ".cache.sqlite3")
    hashes = [hashlib.sha256(doc.encode("utf-8", "replace")).digest() for doc in docs]
    cached = {}
    with closing(sqlite3.connect(cache_path, timeout=60)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS vec_cache(doc_hash BLOB PRIMARY KEY, vec BLOB NOT NULL)"
        )
        if not force:
            unique_hashes = list(dict.fromkeys(hashes))
            for start in range(0, len(unique_hashes), 500):
                batch = unique_hashes[start : start + 500]
                placeholders = ",".join("?" * len(batch))
                for digest, blob in db.execute(
                    f"SELECT doc_hash, vec FROM vec_cache WHERE doc_hash IN ({placeholders})",
                    batch,
                ):
                    if len(blob) == model.dim * 2:
                        cached[digest] = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
                    elif len(blob) == model.dim * 4:
                        cached[digest] = np.frombuffer(blob, dtype=np.float32)
        missing_docs = {}
        for h, doc in zip(hashes, docs, strict=True):
            if h not in cached and h not in missing_docs:
                missing_docs[h] = doc
        new_rows = []
        missing_items = list(missing_docs.items())
        for start in range(0, len(missing_items), 1024):
            batch = missing_items[start : start + 1024]
            encoded = model.encode([doc for _, doc in batch], use_multiprocessing=False)
            for (h, _), vec in zip(batch, encoded, strict=True):
                arr = np.asarray(vec, dtype=np.float16)
                cached[h] = arr.astype(np.float32)
                new_rows.append((h, arr.tobytes()))
        if new_rows:
            stmt = (
                "INSERT OR REPLACE INTO vec_cache VALUES(?,?)"
                if force
                else "INSERT OR IGNORE INTO vec_cache VALUES(?,?)"
            )
            with db:
                db.executemany(stmt, new_rows)
    matrix = np.lib.format.open_memmap(
        work_path, mode="w+", dtype=np.float32, shape=(len(docs), model.dim)
    )
    for idx, h in enumerate(hashes):
        matrix[idx] = cached[h]
    matrix.flush()
    hits = len(docs) - sum(1 for h in hashes if h in missing_docs)
    return matrix, hits, len(missing_docs)


def embed_symbols(store, symbols, model_name=None, *, force=False):
    name = model_name or _env_model_name(store.root, store.index_dir)
    directory = store.index_dir / "vectors"
    directory.mkdir(parents=True, exist_ok=True)
    work = directory / ".embedding-work.npy"
    versions = {
        r.lang: r.extraction_version for r in store.get_files().values() if r.lang != "unknown"
    }
    docs = [_compose_doc(s) for s in symbols]
    matrix, _, _ = _encode_docs_cached(store.index_dir, docs, name, work, force=force)
    try:
        store.set_vectors([s.id for s in symbols], matrix, name)
    finally:
        del matrix
        work.unlink(missing_ok=True)
    store.set_meta("vector_fingerprint", store.fingerprint())
    store.set_meta("vector_extraction_versions", versions)
    return len(symbols)


def _chunk_vector_paths(index_dir, model_name):
    vector_dir = Path(index_dir) / "vectors"
    stem = _safe_filename(model_name)
    return (
        vector_dir / f"{stem}.chunks.npy",
        vector_dir / f"{stem}.chunks.ids.npy",
        vector_dir / f"{stem}.chunks.norms.npy",
        vector_dir / "chunks.meta.json",
    )


def chunks_vectors_current(index_dir, model_name=None, root=None):
    index_dir = Path(index_dir)
    body_db = index_dir / "bodies.sqlite3"
    if not body_db.exists():
        return True
    name = model_name or _env_model_name(root, index_dir)
    vec_path, ids_path, norms_path, meta_path = _chunk_vector_paths(index_dir, name)
    if not (vec_path.exists() and ids_path.exists() and norms_path.exists() and meta_path.exists()):
        return False
    try:
        meta = json.loads(meta_path.read_bytes())
        if meta.get("model_id") != name:
            return False
        with closing(sqlite3.connect(body_db.as_uri() + "?mode=ro", uri=True)) as db:
            state = db.execute("SELECT generation FROM state WHERE id=1").fetchone()
            count = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    except (OSError, sqlite3.Error, ValueError):
        return False
    return state is not None and meta.get("generation") == state[0] and meta.get("count") == count


def embed_chunks(index_dir, model_name=None, *, force=False, root=None):
    import numpy as np

    index_dir = Path(index_dir)
    body_db = index_dir / "bodies.sqlite3"
    if not body_db.exists():
        return 0, 0, 0
    name = model_name or _env_model_name(root, index_dir)
    with closing(sqlite3.connect(body_db.as_uri() + "?mode=ro", uri=True)) as db:
        state = db.execute("SELECT generation FROM state WHERE id=1").fetchone()
        generation = state[0] if state else 0
        rows = db.execute(
            "SELECT c.id, f.path, c.scope, c.context, c.start_byte, c.end_byte, f.source "
            "FROM chunks c JOIN files f ON f.id = c.file_id ORDER BY c.id"
        ).fetchall()
    sources = {}
    chunk_ids = []
    docs = []
    for cid, path, scope, context, start_byte, end_byte, compressed in rows:
        data = sources.get(path)
        if data is None:
            data = zlib.decompress(compressed)
            sources[path] = data
        body_text = data[start_byte:end_byte].decode("utf-8", "replace")
        chunk_ids.append(cid)
        docs.append(_compose_chunk_doc(path, scope, context, body_text))
    vector_dir = index_dir / "vectors"
    vector_dir.mkdir(parents=True, exist_ok=True)
    work = vector_dir / ".chunk-embedding-work.npy"
    vec_path, ids_path, norms_path, meta_path = _chunk_vector_paths(index_dir, name)
    matrix, hits, new_count = _encode_docs_cached(index_dir, docs, name, work, force=force)
    try:
        norms = _matrix_norms(matrix)
        for suffix, dest, arr in (
            (".chunks-vec-", vec_path, matrix),
            (".chunks-ids-", ids_path, np.asarray(chunk_ids, dtype=np.int64)),
            (".chunks-norms-", norms_path, norms),
        ):
            with NamedTemporaryFile(dir=vector_dir, prefix=suffix, delete=False) as stream:
                tmp_path = Path(stream.name)
            try:
                with tmp_path.open("wb") as f:
                    np.save(f, arr, allow_pickle=False)
                os.replace(tmp_path, dest)
            finally:
                tmp_path.unlink(missing_ok=True)
        atomic(
            meta_path,
            json.dumps(
                {
                    "model_id": name,
                    "dim": int(matrix.shape[1]),
                    "count": len(chunk_ids),
                    "generation": generation,
                },
                indent=2,
            ).encode(),
        )
    finally:
        del matrix
        work.unlink(missing_ok=True)
    return len(chunk_ids), hits, new_count


def search_chunk_vectors(index_dir, query, generation, k=30, model_name=None, root=None):
    import numpy as np

    index_dir = Path(index_dir)
    name = model_name or _env_model_name(root, index_dir)
    vec_path, ids_path, norms_path, meta_path = _chunk_vector_paths(index_dir, name)
    if not (vec_path.exists() and ids_path.exists() and meta_path.exists()):
        return None
    try:
        meta = json.loads(meta_path.read_bytes())
    except (OSError, ValueError):
        return None
    if meta.get("model_id") != name or meta.get("generation") != generation:
        return None
    matrix = np.load(vec_path, allow_pickle=False, mmap_mode="r")
    chunk_ids = np.load(ids_path, allow_pickle=False, mmap_mode="r")
    if len(matrix) == 0 or len(matrix) != len(chunk_ids):
        return []
    model = _load_model(name)
    norms = (
        np.load(norms_path, allow_pickle=False, mmap_mode="r")
        if norms_path.exists()
        else _matrix_norms(matrix)
    )
    return [
        (int(chunk_ids[idx]), score)
        for idx, score in _top_k_indices(matrix, norms, model, query, k)
    ]


class SemanticSearcher:
    def __init__(self, store, model_name=None):
        self.ids, self.matrix, self.model, self.norms = [], None, None, None
        vectors = store.get_vectors()
        if vectors is None:
            return
        self.ids, matrix, stored_name = vectors
        name = model_name or _env_model_name(store.root, store.index_dir)
        if stored_name != name:
            raise RuntimeError(f"Stored model {stored_name} differs from {name}; run embed --force")
        self.model = _load_model(name)
        self.matrix = matrix
        self.norms = _matrix_norms(matrix)

    def search(self, query, k=10):
        return [
            SemanticHit(self.ids[i], score)
            for i, score in _top_k_indices(self.matrix, self.norms, self.model, query, k)
        ]


def search_semantic(store, query, k=10, model_name=None):
    return SemanticSearcher(store, model_name).search(query, k)
