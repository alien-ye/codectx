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


def _quantize_int8(arr):
    import numpy as np

    mat = np.asarray(arr, dtype=np.float32)
    single = mat.ndim == 1
    if single:
        mat = mat[None, :]
    max_abs = np.max(np.abs(mat), axis=1, keepdims=True)
    scale = np.where(max_abs > 0, 127.0 / max_abs, 0.0)
    q = np.clip(np.rint(mat * scale), -127, 127).astype(np.int8)
    return q[0] if single else q


def _matrix_norms(matrix):
    import numpy as np

    norms = np.empty(len(matrix), dtype=np.float32)
    for start in range(0, len(matrix), 16384):
        block = np.asarray(matrix[start : start + 16384], dtype=np.float32)
        norms[start : start + len(block)] = np.maximum(np.linalg.norm(block, axis=1), 1e-12)
    return norms


def _top_k_indices(matrix, norms, model, query, k):
    import numpy as np

    if matrix is None or len(matrix) == 0 or k <= 0:
        return []
    vec = np.asarray(model.encode([query], use_multiprocessing=False)[0], dtype=np.float32)
    norm = np.linalg.norm(vec)
    if norm == 0:
        return []
    q = vec / norm
    if len(matrix) <= 16384 and matrix.dtype == np.float32:
        scores = (matrix @ q) / norms
    else:
        scores = np.empty(len(matrix), dtype=np.float32)
        for start in range(0, len(matrix), 16384):
            block = np.asarray(matrix[start : start + 16384], dtype=np.float32)
            scores[start : start + len(block)] = (block @ q) / norms[start : start + len(block)]
    limit = min(k, len(scores))
    indices = np.argpartition(-scores, limit - 1)[:limit]
    return [(int(i), float(scores[i])) for i in sorted(indices, key=lambda i: (-scores[i], i))]


def _encode_doc_slice(db, model, docs, *, force=False):
    import numpy as np

    hashes = [hashlib.sha256(doc.encode("utf-8", "replace")).digest() for doc in docs]
    cached = {}
    if not force:
        unique_hashes = list(dict.fromkeys(hashes))
        for start in range(0, len(unique_hashes), 500):
            batch = unique_hashes[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            for digest, blob in db.execute(
                f"SELECT doc_hash, vec FROM vec_cache WHERE doc_hash IN ({placeholders})",
                batch,
            ):
                if len(blob) == model.dim:
                    cached[digest] = np.frombuffer(blob, dtype=np.int8)
                elif len(blob) == model.dim * 2:
                    cached[digest] = _quantize_int8(np.frombuffer(blob, dtype=np.float16))
                elif len(blob) == model.dim * 4:
                    cached[digest] = _quantize_int8(np.frombuffer(blob, dtype=np.float32))
    missing_docs = {}
    for h, doc in zip(hashes, docs, strict=True):
        if h not in cached and h not in missing_docs:
            missing_docs[h] = doc
    new_rows = []
    missing_items = list(missing_docs.items())
    for start in range(0, len(missing_items), 1024):
        batch = missing_items[start : start + 1024]
        encoded = model.encode([doc for _, doc in batch], use_multiprocessing=False)
        quantized = _quantize_int8(encoded)
        for (h, _), qvec in zip(batch, quantized, strict=True):
            cached[h] = qvec
            new_rows.append((h, qvec.tobytes()))
    if new_rows:
        stmt = (
            "INSERT OR REPLACE INTO vec_cache VALUES(?,?)"
            if force
            else "INSERT OR IGNORE INTO vec_cache VALUES(?,?)"
        )
        with db:
            db.executemany(stmt, new_rows)
    out = np.empty((len(docs), model.dim), dtype=np.int8)
    for idx, h in enumerate(hashes):
        out[idx] = cached[h]
    hits = len(docs) - sum(1 for h in hashes if h in missing_docs)
    return out, hits, len(missing_docs)


def _encode_docs_cached(index_dir, docs, model_name, work_path, *, force=False):
    import numpy as np

    model = _load_model(model_name)
    total = len(docs)
    if total == 0:
        return np.zeros((0, model.dim), dtype=np.int8), 0, 0
    vector_dir = Path(index_dir) / "vectors"
    vector_dir.mkdir(parents=True, exist_ok=True)
    cache_path = vector_dir / (_safe_filename(model_name) + ".cache.sqlite3")
    matrix = np.lib.format.open_memmap(
        work_path, mode="w+", dtype=np.int8, shape=(total, model.dim)
    )
    total_hits = 0
    total_new = 0
    with closing(sqlite3.connect(cache_path, timeout=60)) as db:
        db.execute("PRAGMA cache_size=-4000")
        db.execute(
            "CREATE TABLE IF NOT EXISTS vec_cache(doc_hash BLOB PRIMARY KEY, vec BLOB NOT NULL)"
        )
        for start in range(0, total, 8192):
            slice_docs = docs[start : start + 8192]
            block, hits, new_cnt = _encode_doc_slice(db, model, slice_docs, force=force)
            matrix[start : start + len(slice_docs)] = block
            total_hits += hits
            total_new += new_cnt
    matrix.flush()
    return matrix, total_hits, total_new


def embed_symbols(store, symbols, model_name=None, *, force=False):
    import numpy as np

    name = model_name or _env_model_name(store.root, store.index_dir)
    directory = store.index_dir / "vectors"
    directory.mkdir(parents=True, exist_ok=True)
    work = directory / ".embedding-work.npy"
    versions = {
        r.lang: r.extraction_version for r in store.get_files().values() if r.lang != "unknown"
    }
    model = _load_model(name)
    total = len(symbols)
    cache_path = directory / (_safe_filename(name) + ".cache.sqlite3")
    matrix = np.lib.format.open_memmap(work, mode="w+", dtype=np.int8, shape=(total, model.dim))
    try:
        with closing(sqlite3.connect(cache_path, timeout=60)) as db:
            db.execute("PRAGMA cache_size=-4000")
            db.execute(
                "CREATE TABLE IF NOT EXISTS vec_cache(doc_hash BLOB PRIMARY KEY, vec BLOB NOT NULL)"
            )
            for start in range(0, total, 8192):
                slice_docs = [_compose_doc(s) for s in symbols[start : start + 8192]]
                block, _, _ = _encode_doc_slice(db, model, slice_docs, force=force)
                matrix[start : start + len(slice_docs)] = block
        matrix.flush()
        store.set_vectors([s.id for s in symbols], matrix, name)
        norms = _matrix_norms(matrix)
        norms_path = directory / (_safe_filename(name) + ".norms.npy")
        with NamedTemporaryFile(dir=directory, prefix=".sym-norms-", delete=False) as stream:
            tmp_norms = Path(stream.name)
        try:
            with tmp_norms.open("wb") as f:
                np.save(f, norms, allow_pickle=False)
            os.replace(tmp_norms, norms_path)
        finally:
            tmp_norms.unlink(missing_ok=True)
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
    model = _load_model(name)
    vector_dir = index_dir / "vectors"
    vector_dir.mkdir(parents=True, exist_ok=True)
    work = vector_dir / ".chunk-embedding-work.npy"
    vec_path, ids_path, norms_path, meta_path = _chunk_vector_paths(index_dir, name)
    cache_path = vector_dir / (_safe_filename(name) + ".cache.sqlite3")

    with closing(sqlite3.connect(body_db.as_uri() + "?mode=ro", uri=True)) as db:
        state = db.execute("SELECT generation FROM state WHERE id=1").fetchone()
        generation = state[0] if state else 0
        total_chunks = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        file_ids = [r[0] for r in db.execute("SELECT id FROM files ORDER BY id")]

        matrix = np.lib.format.open_memmap(
            work, mode="w+", dtype=np.int8, shape=(total_chunks, model.dim)
        )
        ids_arr = np.empty(total_chunks, dtype=np.int64)
        norms_arr = np.empty(total_chunks, dtype=np.float32)
        hits_total = 0
        new_total = 0
        offset = 0
        try:
            with closing(sqlite3.connect(cache_path, timeout=60)) as cdb:
                cdb.execute("PRAGMA cache_size=-4000")
                cdb.execute(
                    "CREATE TABLE IF NOT EXISTS vec_cache(doc_hash BLOB PRIMARY KEY, vec BLOB NOT NULL)"
                )
                for fstart in range(0, len(file_ids), 250):
                    fbatch = file_ids[fstart : fstart + 250]
                    ph = ",".join("?" * len(fbatch))
                    rows = db.execute(
                        "SELECT c.id, c.file_id, f.path, c.scope, c.context, c.start_byte, c.end_byte "
                        f"FROM chunks c JOIN files f ON f.id = c.file_id WHERE c.file_id IN ({ph}) ORDER BY c.file_id, c.id",
                        fbatch,
                    ).fetchall()
                    if not rows:
                        continue
                    sources = dict(
                        db.execute(f"SELECT id, source FROM files WHERE id IN ({ph})", fbatch)
                    )
                    last_fid = None
                    last_data = b""
                    batch_cids = []
                    batch_docs = []
                    for cid, fid, path, scope, context, start_byte, end_byte in rows:
                        if fid != last_fid:
                            last_data = zlib.decompress(sources.pop(fid))
                            last_fid = fid
                        body_text = last_data[start_byte:end_byte].decode("utf-8", "replace")
                        batch_cids.append(cid)
                        batch_docs.append(_compose_chunk_doc(path, scope, context, body_text))
                    last_data = b""
                    sources.clear()
                    # Re-sort batch by c.id only when global chunk_ids must be monotonic.
                    # Wait: chunks were inserted per-file cleanly, so file order matches c.id,
                    # and _top_k_indices indexes ids_arr directly by row position anyway!
                    block, h_cnt, n_cnt = _encode_doc_slice(cdb, model, batch_docs, force=force)
                    end = offset + len(batch_cids)
                    matrix[offset:end] = block
                    ids_arr[offset:end] = batch_cids
                    norms_arr[offset:end] = np.maximum(
                        np.linalg.norm(block.astype(np.float32), axis=1), 1e-12
                    )
                    hits_total += h_cnt
                    new_total += n_cnt
                    offset = end
            matrix.flush()
            for suffix, dest, arr in (
                (".chunks-vec-", vec_path, matrix),
                (".chunks-ids-", ids_path, ids_arr),
                (".chunks-norms-", norms_path, norms_arr),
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
                        "count": total_chunks,
                        "generation": generation,
                        "dtype": str(matrix.dtype),
                    },
                    indent=2,
                ).encode(),
            )
        finally:
            del matrix
            work.unlink(missing_ok=True)
    return total_chunks, hits_total, new_total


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
        import numpy as np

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
        vec_dir = store.index_dir / "vectors"
        stem = _safe_filename(name)
        norms_path = vec_dir / f"{stem}.norms.npy"
        mat_path = vec_dir / f"{stem}.npy"
        if (
            norms_path.exists()
            and mat_path.exists()
            and norms_path.stat().st_mtime_ns >= mat_path.stat().st_mtime_ns
        ):
            cached_norms = np.load(norms_path, allow_pickle=False, mmap_mode="r")
            if len(cached_norms) == len(matrix):
                self.norms = cached_norms
        if self.norms is None:
            self.norms = _matrix_norms(matrix)

    def search(self, query, k=10):
        return [
            SemanticHit(self.ids[i], score)
            for i, score in _top_k_indices(self.matrix, self.norms, self.model, query, k)
        ]


def search_semantic(store, query, k=10, model_name=None):
    return SemanticSearcher(store, model_name).search(query, k)


def prune_vector_cache(index_dir, *, model_name=None, root=None, dry_run=False):
    """Remove unused model vector caches and temporary artifacts, keeping the active model."""
    index_dir = Path(index_dir)
    vector_dir = index_dir / "vectors"
    keep_model = model_name or _env_model_name(root, index_dir)
    if not vector_dir.exists():
        return {"kept_model": keep_model, "removed_files": [], "freed_bytes": 0, "dry_run": dry_run}
    keep_stem = _safe_filename(keep_model)
    keep_names = {
        "ids.jsonl",
        "chunks.meta.json",
        f"{keep_stem}.npy",
        f"{keep_stem}.norms.npy",
        f"{keep_stem}.chunks.npy",
        f"{keep_stem}.chunks.ids.npy",
        f"{keep_stem}.chunks.norms.npy",
        f"{keep_stem}.cache.sqlite3",
    }
    removed = []
    freed = 0
    for p in sorted(vector_dir.iterdir()):
        if not p.is_file():
            continue
        if p.name in keep_names:
            continue
        sz = p.stat().st_size
        removed.append(p.name)
        freed += sz
        if not dry_run:
            p.unlink(missing_ok=True)
    return {
        "kept_model": keep_model,
        "removed_files": removed,
        "freed_bytes": freed,
        "dry_run": dry_run,
    }
