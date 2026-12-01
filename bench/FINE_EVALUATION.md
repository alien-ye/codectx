# Fine-grained and token-budget evaluation

Run from the checkout root. Output defaults to `/home/alien/share/codectx-fine-eval` (equivalently `~/share/codectx-fine-eval`). Historical evaluation files are never overwritten.

```bash
uv sync --extra dev --extra java --extra bench
# One-time vocabulary cache population (requires network):
TIKTOKEN_CACHE_DIR="$HOME/.cache/tiktoken" uv run --extra bench python -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'

HF_HUB_OFFLINE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
TOKENIZERS_PARALLELISM=false TIKTOKEN_CACHE_DIR="$HOME/.cache/tiktoken" \
uv run --offline --extra bench python -m bench.fine_evaluate
```

Options: `--repo django` (repeatable), `--no-identifiers`, `--budgets 4096 8192 16384`, `--encoding cl100k_base`, `--k 10`, `--indexes PATH`, `--repos-root PATH`, `--output PATH`, `--report-only` (rebuild the HTML/summary from saved matching worker results without retrieval). Explicitly selecting repositories evaluates only that subset; it never treats missing repositories as zero scores. The coordinator runs repository workers serially to bound resident memory. Do not run writers against an evaluated index.

The historical five index caches were deleted on 2026-11-26. If missing, rebuild using the retained source snapshots before evaluating:

```bash
for repo in django langchain spring-boot kafka jdk21u; do
  uv run --offline codectx index "$HOME/repo/$repo" --db "bench/results/indexes/$repo" --bodies --stats
  HF_HUB_OFFLINE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  uv run --offline codectx embed "$HOME/repo/$repo" --db "bench/results/indexes/$repo" --bodies
done
```

These are reconstructed indexes with the current default `minishlab/blink-code-16M-int8`, not the original potion model caches. Body-hybrid must have current chunk vectors, and symbol hybrid must have usable vectors; evaluation fails rather than silently measuring a lexical fallback. Effective configuration is recorded per repository. `body` follows the current production body search path (including Stage-2 rerank for symbol-shaped queries); `hybrid` is the current implementation of the legacy symbol-metadata architecture, not a checkout of historical code.

## Labels and localization

The 50 natural-language queries come from `queries.json`. The 500 identifier diagnostics reuse labels from the historical `*-evaluation.json` rows, not newly sampled names or saved ranks. Their results remain separate. Snapshot HEAD must match the original label commit. Gold is resolved uniquely from SQLite using file, name and a declaration line contained in the symbol interval; this accommodates Java annotations that precede a declaration. Ambiguity and missing labels are errors.

- `R@K` / `MRR@10`: the entire returned chunk interval must lie inside the gold symbol interval in the same file. Methods inside a target class qualify. This is **chunk-to-symbol localization**, not exact symbol-ID recall. A large containing file does not qualify. Zero rank denotes a miss; ranks outside ten contribute zero to MRR@10.
- `overlap_rank`: the first candidate sharing any target source line, retained separately so relaxed hits do not inflate localization.
- Target span coverage: unique target source lines retrieved / all target lines. Span IoU: intersection / union of gold and all top-K candidate lines, including distractor files. Overlapping candidates are deduplicated.
- Ranking uses unexpanded child chunks. Context packing may choose parents; these are distinct evaluation stages.

The manually authored NL set mostly targets large classes, and unique-name identifier labels intentionally avoid ambiguity. Neither is a representative sample of production developer tasks. Historical labels and repositories have already been inspected during development; this is a non-blind diagnostic, not a general superiority result.

## True-token packing comparison

All four retrievers get the same candidate cutoff and a shared exact-BPE budget. Headers, paths, scopes, metadata and fences are charged. Whole blocks are packed greedily; an oversized block is skipped so later smaller blocks can fit. Covered child chunks are skipped. No query gold is used during packing.

- `body` and `body-hybrid`: production passage rendering, choosing a parent when the full rendered context still fits.
- `hybrid`: each ranked symbol's signature, docstring and first configured `max_snippet_lines` source lines (default 60). No graph expansion in this controlled packing comparison.
- `file-bm25`: whole-file retrieval over the supported source universe, with the historical tokenizer and BM25 scoring; the packer walks files in rank order and their 60-line blocks in source order. Later blocks may fit after oversized ones are skipped. This is an explicit file-to-context policy, not an optimized grep agent.

`target_hit` is single-target Recall@TokenBudget (any verified complete target line); `target_complete` requires the whole target symbol, and `coverage` measures partial coverage. Report all three because a single line inside a huge class is weak evidence of task success.

Context precision credits BPE tokens intersecting verified target code-line bytes, divided by **all** rendered context tokens. Each source line earns credit only on its first occurrence, so duplicate evidence remains overhead. Tokens crossing an evidence boundary earn one token if they intersect it. Character offsets are converted to UTF-8 byte offsets before token attribution. Indentation omitted by an AST boundary is accepted; partial or altered source lines, structural summaries, signatures, truncation notices and graph skeletons do not earn full-line evidence credit. This conservative full-line convention can undercount partial-line chunks. Single-target labels can also penalize useful unlabeled context. These are label-relative precision scores, not answer groundedness.

## Production unified-context Pilot

All 20 reviewed Pilot cases are rerun with the actual `build_unified_body_context`, paired at graph depth 0 and 1 for each requested budget. In particular, inspect D1 (`QuerySet.__getitem__`) and K2 (`RecordAccumulator.close` plus `BufferPool.close`). The current production packer still interprets its budget using four characters per token. Therefore the Pilot records **both** `production_estimate` and actual BPE tokens, and marks `over_budget`; these rows are not presented as exact-budget retrieval scores.

Claims honor the original `evidence_mode=any` / default all-span requirements. Unanswerable cases have null claim recall and null complete-evidence scores, rather than vacuous success. Only text actually supplied earns coverage, never a claimed heading range. Graph depth changes both added neighbors and body budget allocation, so differences are paired packer behavior, not proof of a particular graph edge's correctness. Both K2 spans may already be retrieved at depth 0. Inspect saved contexts and `sources` before attributing improvement to graph traversal. Location questions may be answerable from structural metadata despite failing this source-body-only geometry check. K3 also has a weak historical gold span: its required line 67 is only `@InterfaceAudience.Public`, not the class declaration. This run preserves that frozen label and exposes the limitation rather than tuning golds after seeing results. No answer generation, groundedness judging, pass@1 or cumulative agent-input-token measurement is performed here.

## Artifacts and validation

`bench/results/fine-grained-summary.json` versions the compact measured scores, source commits, index hashes and verification receipt. The full raw outputs default to `~/share/codectx-fine-eval`; original worker JSON is retained in `raw-worker/*.json.gz` before deriving file metrics and rescoring Pilot geometry from saved context text.

`report-zh.html` is a self-contained human report; `summary.json` and `<repo>-fine.json` retain the scores and per-query ranks, candidate spans, gold ranges, supplied ranges, context hashes, source commit, effective config, tokenizer/version and index input hashes. Pilot context texts are saved under `contexts/`. Source hashes are checked before and after evaluation using the same normalization as indexing (UTF-8 replacement/newline normalization for supported source, raw bytes for unsupported files). Core index hashes are checked before and after evaluation; all SQLite reads use read-only connections. Timing fields include retrieval and preparing renderable blocks in a warm/shared process; they are not an isolated retrieval latency or cold-start benchmark.

```bash
uv run --offline --extra bench pytest
uv run --offline --extra bench ruff check .
uv run --offline --extra bench python -m codectx doctor --json
uv build --offline
```

The first-layer benchmark does not build graded commit golds or claim multi-evidence ranking nDCG. Those and the independent-model/agent comparisons remain subsequent work.
