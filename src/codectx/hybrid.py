import math
import warnings
from dataclasses import dataclass

from .config import load_config
from .ranking import path_penalty, rrf_weights, saturate_by_file
from .search import LexicalSearcher
from .semantic import SemanticSearcher
from .tokens import query_tokens

RRF_K = 60


@dataclass(frozen=True, slots=True)
class HybridHit:
    symbol_id: int
    score: float
    lexical_rank: int | None
    semantic_rank: int | None


class HybridSearcher:
    def __init__(self, store, lexical=None, semantic=None, *, config=None):
        self.store = store
        self.config = config or load_config(store.root, store.index_dir)
        self.lexical = lexical or LexicalSearcher(store, config=self.config)
        self.degraded_reason = None
        try:
            self.semantic = semantic or SemanticSearcher(store, self.config.model_name)
        except RuntimeError as e:
            self.semantic = None
            self.degraded_reason = str(e)
            warnings.warn(f"Semantic search unavailable: {e}", stacklevel=2)
        self._boosts = {}

    def search(self, query, k=10, boost=None):
        if k <= 0:
            return []
        name = query.strip()
        exact_q = name in self.store.by_name or name in self.store.by_qname
        if boost is None:
            boost = not exact_q
        fetch = max(3 * k, 30)
        w_lex, w_sem = rrf_weights(query, self.config)
        rrf_k = self.config.rrf_k
        q_terms = query_tokens(query)
        has_prod_exact = exact_q and any(
            path_penalty(sym.file_path, q_terms, self.config) == 1.0
            for sym in (self.store.by_name.get(name) or self.store.by_qname.get(name, []))
        )
        lexical = {h.symbol_id: r for r, h in enumerate(self.lexical.search(query, fetch))}
        semantic = (
            {h.symbol_id: r for r, h in enumerate(self.semantic.search(query, fetch))}
            if self.semantic
            else {}
        )
        raw_hits = []
        for sid in sorted(lexical.keys() | semantic.keys()):
            score = 0.0
            if sid in lexical:
                score += w_lex / (rrf_k + lexical[sid] + 1)
            if sid in semantic:
                score += w_sem / (rrf_k + semantic[sid] + 1)
            s = self.store.symbol_by_id(sid)
            if boost:
                if sid not in self._boosts:
                    n = self.store.subtype_count(sid) if s.kind == "class" else 0
                    self._boosts[sid] = math.log2(n + 1) if n else 1
                score *= self._boosts[sid]
            is_exact_self = exact_q and (s.name == name or s.qualified_name == name)
            if not is_exact_self or has_prod_exact:
                score *= path_penalty(s.file_path, q_terms, self.config)
            raw_hits.append(HybridHit(sid, score, lexical.get(sid), semantic.get(sid)))
        raw_hits.sort(key=lambda h: (-h.score, h.symbol_id))
        decayed = saturate_by_file(
            raw_hits,
            lambda h: h.score,
            lambda h: self.store.symbol_by_id(h.symbol_id).file_path,
            decay=self.config.file_saturation_decay,
            threshold=2,
        )
        final = [
            HybridHit(h.symbol_id, adj_score, h.lexical_rank, h.semantic_rank)
            for adj_score, h in decayed
        ]
        return sorted(final, key=lambda h: (-h.score, h.symbol_id))[:k]


def search_hybrid(store, query, k=10, *, config=None):
    return HybridSearcher(store, config=config).search(query, k)
