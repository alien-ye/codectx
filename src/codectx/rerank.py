"""Two-stage structural and symbol-graph reranking for body-hybrid candidates."""

import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .ranking import path_penalty
from .tokens import query_tokens, split_identifier

_IDENT_QUERY_RE = re.compile(r"^[A-Za-z_][\w$.]*$")
_AUX_CONFIG_STEMS = (
    "config",
    "configs",
    "configuration",
    "properties",
    "metrics",
    "metricsregistry",
    "registry",
    "constants",
)
_AUX_ERROR_STEMS = ("exception", "exceptions", "error", "errors")


def _load_symbol_rerank_features(index_dir, file_paths):
    """Fetch symbol metadata and precomputed centrality without calling Store._load."""
    idx_db = Path(index_dir) / "index.sqlite3"
    if not file_paths or not idx_db.exists():
        return {}
    features = {}
    unique_paths = sorted(set(file_paths))
    try:
        with closing(sqlite3.connect(idx_db.as_uri() + "?mode=ro", uri=True)) as db:
            file_ids = {}
            for start in range(0, len(unique_paths), 400):
                batch = unique_paths[start : start + 400]
                placeholders = ",".join("?" * len(batch))
                for fid, path in db.execute(
                    f"SELECT id, path FROM files WHERE path IN ({placeholders})", batch
                ):
                    file_ids[fid] = path
            if not file_ids:
                return {}
            has_stats = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='symbol_stats'"
                ).fetchone()
            )
            fids = sorted(file_ids)
            placeholders = ",".join("?" * len(fids))
            if has_stats:
                query = (
                    "SELECT s.file_id, s.name, s.qualified_name, st_kind.val, "
                    "s.start_line, s.end_line, COALESCE(ss.subtype_count, 0), COALESCE(ss.caller_count, 0) "
                    "FROM symbols s "
                    "JOIN strings st_kind ON st_kind.id = s.kind_id "
                    "LEFT JOIN symbol_stats ss ON ss.symbol_id = s.id "
                    f"WHERE s.file_id IN ({placeholders}) AND s.parse_ok = 1"
                )
            else:
                query = (
                    "SELECT s.file_id, s.name, s.qualified_name, st_kind.val, "
                    "s.start_line, s.end_line, 0, 0 "
                    "FROM symbols s "
                    "JOIN strings st_kind ON st_kind.id = s.kind_id "
                    f"WHERE s.file_id IN ({placeholders}) AND s.parse_ok = 1"
                )
            by_file = {}
            for fid, name, qname, kind, sl, el, sub_cnt, call_cnt in db.execute(query, fids):
                by_file.setdefault(file_ids[fid], []).append(
                    (name, qname, kind, sl, el, sub_cnt, call_cnt)
                )
    except sqlite3.Error:
        return {}

    for path, rows in by_file.items():
        by_qname = {
            qname: (name, kind, sub_cnt, call_cnt)
            for name, qname, kind, _, _, sub_cnt, call_cnt in rows
        }
        top_sub = max((sub_cnt for *_, sub_cnt, _ in rows), default=0)
        top_call = max((call_cnt for *_, call_cnt in rows), default=0)
        features[path] = {
            "rows": rows,
            "by_qname": by_qname,
            "top_sub": top_sub,
            "top_call": top_call,
        }
    return features


def _aux_file_penalty(file_path, q_terms_set, symbol_q):
    if symbol_q:
        return 1.0
    stem = Path(file_path).stem.lower()
    if any(stem.endswith(s) for s in _AUX_CONFIG_STEMS) and not (
        q_terms_set
        & {
            "config",
            "configs",
            "configuration",
            "properties",
            "property",
            "metric",
            "metrics",
            "registry",
            "constant",
            "constants",
        }
    ):
        return 0.82
    if any(stem.endswith(s) for s in _AUX_ERROR_STEMS) and not (
        q_terms_set & {"exception", "exceptions", "error", "errors"}
    ):
        return 0.80
    return 1.0


def _best_symbol_stats(file_feat, scope, start_line):
    if not file_feat:
        return 0, 0
    if scope:
        hit = file_feat["by_qname"].get(scope)
        if hit is not None:
            _, _, sub_cnt, call_cnt = hit
            owner = scope.partition(".")[0]
            owner_hit = file_feat["by_qname"].get(owner)
            if owner_hit:
                sub_cnt = max(sub_cnt, owner_hit[2])
                call_cnt = max(call_cnt, owner_hit[3])
            return sub_cnt, call_cnt
    best = None
    for _, _, kind, sl, el, sub_cnt, call_cnt in file_feat["rows"]:
        if kind in {"class", "function", "method"} and sl <= start_line <= el:
            cand = (kind == "class", el - sl, sub_cnt, call_cnt)
            if best is None or cand < best:
                best = cand
    if best is not None:
        return max(best[2], file_feat["top_sub"] // 2), max(best[3], file_feat["top_call"] // 2)
    return file_feat["top_sub"], file_feat["top_call"]


def rerank_candidates(index_dir, query, candidates, *, config, sym_query):
    """Rescore Stage-1 body-hybrid candidates using lexical coverage, identifier alignment, and graph centrality."""
    if not candidates:
        return []
    q_terms = list(dict.fromkeys(query_tokens(query)))
    q_set = set(q_terms)
    stripped = query.strip()
    is_ident = bool(sym_query and _IDENT_QUERY_RE.match(stripped))
    sym_feats = _load_symbol_rerank_features(index_dir, [c["file_path"] for c in candidates])

    has_prod_exact = False
    if is_ident:
        low_target = stripped.lower()
        for c in candidates:
            scope_tail = c["scope"].rsplit(".", 1)[-1].lower() if c["scope"] else ""
            if scope_tail == low_target and path_penalty(c["file_path"], q_terms, config) == 1.0:
                has_prod_exact = True
                break

    max_s1 = max((c["stage1"] for c in candidates), default=1e-9) or 1e-9
    reranked = []
    for c in candidates:
        file_path = c["file_path"]
        scope = c["scope"]
        s1_norm = c["stage1"] / max_s1
        doc_terms = set(c["terms"].split()) if c.get("terms") else set()
        term_cov = len(q_set & doc_terms) / max(1, len(q_set))

        stem_tokens = set(split_identifier(Path(file_path).stem))
        scope_tail = scope.rsplit(".", 1)[-1] if scope else ""
        scope_tokens = set(split_identifier(scope_tail))
        ident_overlap = len(q_set & (stem_tokens | scope_tokens)) / max(1, len(q_set))
        exact_scope_bonus = 0.0
        is_exact_self = False
        if is_ident and stripped:
            low_target = stripped.lower()
            if scope_tail.lower() == low_target or scope.lower() == low_target:
                exact_scope_bonus = 0.55
                is_exact_self = True
        ident_align = min(1.0, ident_overlap + exact_scope_bonus)

        sub_cnt, call_cnt = _best_symbol_stats(sym_feats.get(file_path), scope, c["start_line"])
        graph_cent = min(1.0, (0.65 * math.log1p(sub_cnt) + 0.35 * math.log1p(call_cnt)) / 4.0)
        scope_bonus = 0.06 if scope else 0.0

        pen = (
            1.0
            if (is_exact_self and not has_prod_exact)
            else path_penalty(file_path, q_terms, config)
        )
        aux_pen = _aux_file_penalty(file_path, q_set, sym_query)

        if sym_query:
            raw = (
                0.45 * s1_norm
                + 0.12 * term_cov
                + 0.42 * ident_align
                + 0.05 * graph_cent
                + scope_bonus
            )
        else:
            rank_prior = 1.0 / (1.0 + 0.30 * c.get("stage1_rank", 0))
            raw = (
                0.55 * s1_norm
                + 0.18 * rank_prior
                + 0.08 * term_cov
                + 0.14 * ident_align
                + 0.10 * graph_cent
                + scope_bonus
            )
        reranked.append((raw * pen * aux_pen, c["cid"], file_path))
    reranked.sort(key=lambda item: (-item[0], item[2], item[1]))
    return reranked
