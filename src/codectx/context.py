import math
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import graph
from .body import search_bodies
from .config import load_config
from .hybrid import search_hybrid

CHARS_PER_TOKEN = 4
DEFAULT_TOKEN_BUDGET = 8000
DEFAULT_GRAPH_DEPTH = 1
MAX_SNIPPET_LINES = 60


@dataclass(slots=True)
class PackedSymbol:
    symbol: object
    source: str
    via_edge_kind: str | None = None
    score: float = 0


@dataclass(slots=True)
class ContextPack:
    text: str
    symbol_count: int
    token_estimate: int
    truncated: bool
    sources: dict


def _render_symbol(p, root, store, *, skeleton_only=False, max_snippet_lines=MAX_SNIPPET_LINES):
    s = p.symbol
    lines = [f"## {s.qualified_name}  ({s.kind})  {s.file_path}:{s.start_line}"]
    if s.signature:
        lines.append("signature: " + s.signature)
    if s.docstring:
        lines.append("doc: " + s.docstring)
    for ref in store.refs_from(s.id):
        if ref.evidence == "dynamic_dispatch":
            lines.append(f"[dynamic_dispatch at {ref.file_path}:{ref.line} via {ref.target_name}]")
    if root and not skeleton_only:
        path = (Path(root) / s.file_path).resolve()
        if path.is_relative_to(Path(root).resolve()):
            try:
                source = path.read_text(errors="replace").splitlines()[
                    s.start_line - 1 : s.end_line
                ]
                lines.extend(["```", *source[:max_snippet_lines]])
                if len(source) > max_snippet_lines:
                    lines.append(
                        f"    // ... ({len(source) - max_snippet_lines} more lines truncated)"
                    )
                lines.append("```")
            except OSError:
                pass
    if p.source != "search":
        lines.append(f"[via {p.source}, {p.via_edge_kind}]")
    return "\n".join(lines) + "\n\n"


_TRUSTED_EDGES = {
    "receiver_match",
    "qualified",
    "scope_match",
    "arity_match",
    "polymorphic",
    "override_candidate",
}


def _pack_priority(p):
    if p.source == "search":
        return (0, -p.score)
    if p.source in {"callee", "caller"} and p.via_edge_kind in _TRUSTED_EDGES:
        return (1, 0 if p.source == "callee" else 1, -p.score)
    if p.source in {"supertype", "subtype"}:
        return (2, 0 if p.source == "supertype" else 1, -p.score)
    return (3, 0 if p.source == "callee" else 1, -p.score)


def build_context(
    store, query, *, root=None, token_budget=None, graph_depth=None, k=10, config=None
):
    cfg = config or load_config(root or store.root, store.index_dir)
    token_budget = cfg.token_budget if token_budget is None else token_budget
    graph_depth = cfg.graph_depth if graph_depth is None else graph_depth
    if token_budget < 1 or graph_depth < 0:
        raise ValueError("Token budget must be positive and depth nonnegative")
    seeds = [
        PackedSymbol(store.symbol_by_id(h.symbol_id), "search", score=h.score)
        for h in search_hybrid(store, query, k, config=cfg)
    ]
    seeds = [p for p in seeds if p.symbol and p.symbol.parse_ok]
    if not seeds:
        return ContextPack("", 0, 0, False, {})
    packed = list(seeds)
    seen = {p.symbol.id for p in seeds}
    for seed in seeds:
        operations = [
            ("callee", graph.callees, graph_depth, None),
            ("caller", graph.callers, graph_depth, None),
        ]
        if seed.symbol.kind == "class" and graph_depth:
            operations += [
                ("supertype", graph.supertypes, 10, 5),
                ("subtype", graph.subtypes, 10, 5),
            ]
        for source, fn, depth, limit in operations:
            added = 0
            for hop in fn(store, seed.symbol.id, depth):
                if hop.target and hop.target.parse_ok and hop.target.id not in seen:
                    seen.add(hop.target.id)
                    packed.append(
                        PackedSymbol(
                            hop.target, source, hop.ref.resolution_kind, score=seed.score * 0.5
                        )
                    )
                    added += 1
                    if limit is not None and added >= limit:
                        break
    packed.sort(key=_pack_priority)
    budget = token_budget * 4
    header = f"# Context for: {query}\n\n"
    text = header[:budget]
    counts = Counter()
    truncated = len(header) > budget
    for p in packed:
        block = _render_symbol(p, root, store, max_snippet_lines=cfg.max_snippet_lines)
        if len(text) + len(block) > budget:
            truncated = True
            if p.source != "search":
                skel = _render_symbol(
                    p, root, store, skeleton_only=True, max_snippet_lines=cfg.max_snippet_lines
                )
                if len(text) + len(skel) <= budget:
                    text += skel
                    counts[p.source] += 1
            continue  # A huge first symbol must not hide smaller useful ones.
        text += block
        counts[p.source] += 1
    if not counts:
        text = (header + "[truncated: no symbol fits the context budget]\n")[:budget]
    return ContextPack(
        text, sum(counts.values()), math.ceil(len(text) / 4), truncated, dict(counts)
    )


def _sqlite_symbol_row_render(
    row, source_kind, res_kind, root, max_snippet_lines, *, skeleton_only=False
):
    file_path, name, qname, kind, start_line, end_line, sig, doc = row
    lines = [f"## {qname}  ({kind})  {file_path}:{start_line}"]
    if sig:
        lines.append("signature: " + sig)
    if doc:
        lines.append("doc: " + doc)
    if root and not skeleton_only:
        path = (Path(root) / file_path).resolve()
        if path.is_relative_to(Path(root).resolve()):
            try:
                src = path.read_text(errors="replace").splitlines()[start_line - 1 : end_line]
                lines.extend(["```", *src[:max_snippet_lines]])
                if len(src) > max_snippet_lines:
                    lines.append(
                        f"    // ... ({len(src) - max_snippet_lines} more lines truncated)"
                    )
                lines.append("```")
            except OSError:
                pass
    lines.append(f"[via {source_kind}, {res_kind}]")
    return "\n".join(lines) + "\n\n"


def _sqlite_attached_neighbors(index_dir, passages, *, depth=1, limit_per_seed=5):
    """Fetch 1-hop graph neighbors for matched body passages via indexed SQLite point queries."""
    idx_db = Path(index_dir) / "index.sqlite3"
    if depth <= 0 or not passages or not idx_db.exists():
        return []
    neighbors = []
    seen_sym_ids = set()
    try:
        with closing(sqlite3.connect(idx_db.as_uri() + "?mode=ro", uri=True)) as db:
            seeds = []
            for p in passages:
                row = None
                if p.scope:
                    row = db.execute(
                        "SELECT s.id, s.file_id, f.path, s.name, s.qualified_name, sk.val, "
                        "s.start_line, s.end_line, s.start_byte, s.signature, s.docstring "
                        "FROM symbols s JOIN files f ON f.id=s.file_id "
                        "JOIN strings sk ON sk.id=s.kind_id "
                        "WHERE f.path=? AND s.qualified_name=? AND s.parse_ok=1 LIMIT 1",
                        (p.path, p.scope),
                    ).fetchone()
                if row is None:
                    row = db.execute(
                        "SELECT s.id, s.file_id, f.path, s.name, s.qualified_name, sk.val, "
                        "s.start_line, s.end_line, s.start_byte, s.signature, s.docstring "
                        "FROM symbols s JOIN files f ON f.id=s.file_id "
                        "JOIN strings sk ON sk.id=s.kind_id "
                        "WHERE f.path=? AND s.parse_ok=1 AND s.start_line <= ? AND s.end_line >= ? "
                        "ORDER BY (sk.val='class'), (s.end_line - s.start_line) LIMIT 1",
                        (p.path, p.start_line, p.start_line),
                    ).fetchone()
                if row and row[0] not in seen_sym_ids:
                    seen_sym_ids.add(row[0])
                    seeds.append(row)

            def resolve_target(target_name, tq_name, prefer_file_id, kind_filter=None):
                params = [target_name]
                extra = " AND sk.val='class'" if kind_filter == "class" else ""
                if tq_name:
                    rows = db.execute(
                        "SELECT s.id, f.path, s.name, s.qualified_name, sk.val, "
                        "s.start_line, s.end_line, s.signature, s.docstring "
                        "FROM symbols s JOIN files f ON f.id=s.file_id "
                        "JOIN strings sk ON sk.id=s.kind_id "
                        f"WHERE s.canonical_name=? AND s.parse_ok=1{extra} LIMIT 3",
                        (tq_name,),
                    ).fetchall()
                    if rows:
                        return rows[0]
                rows = db.execute(
                    "SELECT s.id, f.path, s.name, s.qualified_name, sk.val, "
                    "s.start_line, s.end_line, s.signature, s.docstring, s.file_id "
                    "FROM symbols s JOIN files f ON f.id=s.file_id "
                    "JOIN strings sk ON sk.id=s.kind_id "
                    f"WHERE s.name=? AND s.parse_ok=1{extra} LIMIT 8",
                    params,
                ).fetchall()
                if not rows:
                    return None
                rows.sort(key=lambda r: (r[9] != prefer_file_id, r[0]))
                return rows[0][:9]

            for _sid, fid, _fp, s_name, qname, s_kind, _sl, _el, sbyte, _sig, _doc in seeds:
                added = 0
                out_rows = db.execute(
                    "SELECT sk.val, r.target_name, stq.val, sres.val, r.candidate_count "
                    "FROM refs r "
                    "JOIN strings ssrc ON ssrc.id=r.src_q_id "
                    "JOIN strings sk ON sk.id=r.kind_id "
                    "JOIN strings sres ON sres.id=r.res_id "
                    "LEFT JOIN strings stq ON stq.id=r.tq_id "
                    "WHERE r.file_id=? AND ssrc.val=? "
                    "AND (r.source_start_byte IS NULL OR r.source_start_byte=?) "
                    "AND sk.val IN ('calls','references','extends','implements','anonymous_base') "
                    "AND r.candidate_count BETWEEN 1 AND 3 "
                    "ORDER BY (sres.val IN ('receiver_match','qualified','scope_match','exact')) DESC, r.line "
                    "LIMIT 20",
                    (fid, qname, sbyte),
                ).fetchall()
                for rkind, tname, tq, res_kind, _cnt in out_rows:
                    if added >= limit_per_seed:
                        break
                    is_inh = rkind in {"extends", "implements", "anonymous_base"}
                    tgt = resolve_target(tname, tq, fid, kind_filter="class" if is_inh else None)
                    if tgt and tgt[0] not in seen_sym_ids:
                        seen_sym_ids.add(tgt[0])
                        src_label = "supertype" if is_inh else "callee"
                        neighbors.append((src_label, res_kind, tgt[1:]))
                        added += 1

                in_rows = db.execute(
                    "SELECT s.id, f.path, s.name, s.qualified_name, skind.val, "
                    "s.start_line, s.end_line, s.signature, s.docstring, "
                    "rk.val, sres.val "
                    "FROM refs r "
                    "JOIN files f ON f.id=r.file_id "
                    "JOIN strings ssrc ON ssrc.id=r.src_q_id "
                    "JOIN strings rk ON rk.id=r.kind_id "
                    "JOIN strings sres ON sres.id=r.res_id "
                    "JOIN symbols s ON s.file_id=r.file_id AND s.qualified_name=ssrc.val "
                    "JOIN strings skind ON skind.id=s.kind_id "
                    "WHERE r.target_name=? AND r.candidate_count BETWEEN 1 AND 3 "
                    "AND rk.val IN ('calls','extends','implements','anonymous_base') "
                    "AND (r.source_start_byte IS NULL OR s.start_byte=r.source_start_byte) "
                    "AND s.parse_ok=1 "
                    "ORDER BY (sres.val IN ('receiver_match','qualified','scope_match','exact')) DESC, r.id "
                    "LIMIT 15",
                    (s_name,),
                ).fetchall()
                in_added = 0
                for row in in_rows:
                    if in_added >= (3 if s_kind != "class" else limit_per_seed):
                        break
                    if row[0] not in seen_sym_ids:
                        seen_sym_ids.add(row[0])
                        src_label = (
                            "subtype"
                            if row[9] in {"extends", "implements", "anonymous_base"}
                            else "caller"
                        )
                        neighbors.append((src_label, row[10], row[1:9]))
                        in_added += 1
    except sqlite3.Error:
        return []
    return neighbors


def build_unified_body_context(
    index_dir, query, *, root=None, token_budget=None, graph_depth=None, k=10, config=None
):
    """Locate AST code passages via body-hybrid + rerank, then attach 1-hop symbol graph neighbors."""
    cfg = config or load_config(root, index_dir)
    token_budget = cfg.token_budget if token_budget is None else token_budget
    graph_depth = cfg.graph_depth if graph_depth is None else graph_depth
    if token_budget < 1 or graph_depth < 0:
        raise ValueError("Token budget must be positive and depth nonnegative")

    hits = search_bodies(index_dir, query, k, expand=True, hybrid=True, config=cfg, root=root)
    budget = token_budget * CHARS_PER_TOKEN
    header = f"# Context for: {query}\n\n"
    if not hits:
        return ContextPack(
            (header + "[truncated: no matching passage fits]\n")[:budget],
            0,
            min(token_budget, math.ceil(len(header) / CHARS_PER_TOKEN)),
            False,
            {},
        )

    neighbors = (
        _sqlite_attached_neighbors(index_dir, hits, depth=graph_depth) if graph_depth > 0 else []
    )
    passage_budget = int(budget * 0.68) if (neighbors and budget >= 1600) else budget
    text = header[:budget]
    counts = Counter()
    truncated = len(header) > budget
    included_ranges = []
    packed_hits = []
    for hit in hits:
        if any(
            fp == hit.path and sb <= hit.start_byte and eb >= hit.end_byte
            for fp, sb, eb in included_ranges
        ):
            continue
        chosen = hit
        block = chosen.render()
        if hit.parent:
            pblock = hit.parent.render()
            if len(text) + len(pblock) <= passage_budget:
                chosen = hit.parent
                block = pblock
        if len(text) + len(block) > passage_budget:
            if not packed_hits and len(text) + len(block) <= budget:
                pass
            else:
                truncated = True
                continue
        text += block
        included_ranges.append((chosen.path, chosen.start_byte, chosen.end_byte))
        packed_hits.append(chosen)
        counts["body_hybrid"] += 1

    for src_label, res_kind, sym_row in neighbors:
        block = _sqlite_symbol_row_render(sym_row, src_label, res_kind, root, cfg.max_snippet_lines)
        if len(text) + len(block) > budget:
            truncated = True
            skel = _sqlite_symbol_row_render(
                sym_row, src_label, res_kind, root, cfg.max_snippet_lines, skeleton_only=True
            )
            if len(text) + len(skel) <= budget:
                text += skel
                counts[src_label] += 1
            continue
        text += block
        counts[src_label] += 1

    return ContextPack(
        text, sum(counts.values()), math.ceil(len(text) / CHARS_PER_TOKEN), truncated, dict(counts)
    )
