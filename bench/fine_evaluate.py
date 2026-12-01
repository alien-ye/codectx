"""Fine-grained single-target retrieval and real-token context benchmark.

Run from the repository root: uv run --extra bench python -m bench.fine_evaluate --help
Indexes are read only. Each repository runs in a fresh process to bound peak memory.
"""

import argparse
import hashlib
import html
import importlib.metadata
import inspect
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from codectx.bm25 import BM25Index
from codectx.body import BODY_VERSION, search_bodies
from codectx.config import load_config
from codectx.context import build_unified_body_context
from codectx.hybrid import HybridSearcher
from codectx.index import content_hash
from codectx.semantic import chunks_vectors_current
from codectx.store import Store, atomic
from codectx.tokens import query_tokens, split_identifier, tokenize

from .fine_metrics import (
    TokenMeter,
    claim_coverage,
    coordinates,
    file_ranking,
    geometry,
    line_spans,
    ranking_metrics,
    supplied_lines,
)

BASE = Path(__file__).resolve().parent
REPOS = ["django", "langchain", "spring-boot", "kafka", "jdk21u"]
MODES = ["body", "body-hybrid", "hybrid", "file-bm25"]


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def target_spans(db, query):
    rows = db.execute(
        "SELECT s.start_line,s.end_line FROM symbols s JOIN files f ON f.id=s.file_id "
        "WHERE f.path=? AND s.name=? AND s.parse_ok=1 AND s.start_line<=? AND s.end_line>=?",
        (query["file"], query["name"], query["line"], query["line"]),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"Gold must resolve uniquely by file/name/line: {query}: {rows}")
    return [{"file": query["file"], "start": rows[0][0], "end": rows[0][1]}]


def exact_pack(blocks, budget, meter, header):
    """Whole-block greedy packing; smaller later blocks may fit after a skipped block."""
    text = header if meter.count(header) <= budget else ""
    included = []
    for span, block, parent in blocks:
        if coordinates([span]) <= coordinates(included):
            continue
        chosen = span
        if parent and meter.count(text + parent[1]) <= budget:
            chosen, block = parent
        if meter.count(text + block) <= budget:
            text += block
            included.append(chosen)
    assert meter.count(text) <= budget
    return text


def file_blocks(paths, source):
    # A file-only retriever has no line location. Read in source order in 60-line
    # blocks, bounded by real tokens; never use gold to pick a window.
    for file in paths:
        lines = source(file)
        for start in range(0, len(lines), 60):
            end = min(len(lines), start + 60)
            span = {"file": file, "start": start + 1, "end": end}
            block = (
                f"## {file}:{start + 1}-{end}\n```\n" + "\n".join(lines[start:end]) + "\n```\n\n"
            )
            yield span, block, None


def body_blocks(hits):
    for hit in hits:
        span = {"file": hit.path, "start": hit.start_line, "end": hit.end_line}
        parent = None
        if hit.parent:
            p = hit.parent
            parent = ({"file": p.path, "start": p.start_line, "end": p.end_line}, p.render())
        yield span, hit.render(), parent


def symbol_blocks(hits, store, source, limit):
    for hit in hits:
        s = store.symbol_by_id(hit.symbol_id)
        end = min(s.end_line, s.start_line + limit - 1)
        span = {"file": s.file_path, "start": s.start_line, "end": end}
        block = (
            f"## {s.qualified_name}  ({s.kind})  {s.file_path}:{s.start_line}\n"
            f"signature: {s.signature or ''}\ndoc: {s.docstring or ''}\n```\n"
            + "\n".join(source(s.file_path)[s.start_line - 1 : end])
            + "\n```\n\n"
        )
        yield span, block, None


def context_metrics(text, gold, source, meter, budget):
    occurrences = supplied_lines(text, source)
    spans = line_spans(occurrences)
    evidence = meter.evidence(text, occurrences, gold)
    if not gold:
        evidence["context_precision"] = None
    return {
        **evidence,
        **geometry(gold, spans),
        "target_hit": bool(coordinates(gold) & coordinates(spans)) if gold else None,
        "target_complete": coordinates(gold) <= coordinates(spans) if gold else None,
        "budget": budget,
        "over_budget": meter.count(text) > budget,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "provided_spans": spans,
    }


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        row["ranking"].update(file_ranking(row["gold"], row["ranked_spans"]))
        groups[(row["kind"], row["mode"], row["budget"])].append(row)
    output = []
    for (kind, mode, budget), group in sorted(groups.items()):

        def mean(fn, group=group):
            values = [fn(r) for r in group]
            values = [v for v in values if v is not None]
            return sum(values) / len(values) if values else None

        output.append(
            {
                "kind": kind,
                "mode": mode,
                "budget": budget,
                "n": len(group),
                **{
                    key: mean(lambda r, key=key: r["ranking"][key])
                    for key in ["R@1", "R@5", "R@10", "MRR@10", "File R@10", "File MRR@10"]
                },
                "span_coverage@10": mean(lambda r: r["ranking"]["span@10"]["coverage"]),
                "span_iou@10": mean(lambda r: r["ranking"]["span@10"]["iou"]),
                **{
                    key: mean(lambda r, key=key: r["context"][key])
                    for key in [
                        "target_hit",
                        "target_complete",
                        "coverage",
                        "context_precision",
                        "actual_tokens",
                        "over_budget",
                    ]
                },
            }
        )
    return output


def evaluate(args, repo):
    root, index = (args.repos_root / repo).resolve(), (args.indexes / repo).resolve()
    cfg = load_config(root, index)
    meter = TokenMeter(args.encoding)
    required = ["manifest.json", "index.sqlite3", "bodies.sqlite3", "vectors/chunks.meta.json"]
    for name in required:
        if not (index / name).is_file():
            raise ValueError(
                f"Missing {index / name}; rebuild using index --bodies and embed --bodies"
            )
    if not chunks_vectors_current(index, cfg.model_name, root):
        raise ValueError(f"{repo}: chunk vectors stale or missing; refusing lexical fallback")
    before = {name: digest(index / name) for name in required}
    commit = git(root, "rev-parse", "HEAD")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError(f"{repo}: tracked checkout edits prevent snapshot evaluation")
    queries = [q for q in json.loads((BASE / "queries.json").read_text()) if q["repo"] == repo]
    historical = json.loads((BASE / "results" / f"{repo}-evaluation.json").read_text())
    if historical["commit"] != commit:
        raise ValueError(f"{repo}: checkout differs from historical labels")
    if args.identifiers:
        queries += [q for q in historical["rows"] if q["kind"] == "identifier"]
    # Do not carry historical rankings into the rerun.
    queries = [
        {key: q[key] for key in ["repo", "query", "file", "name", "line", "kind"]} for q in queries
    ]
    source_cache = {}

    def source(file):
        if file not in source_cache:
            path = (root / file).resolve()
            if not path.is_relative_to(root):
                raise ValueError(f"Unsafe source path {file}")
            source_cache[file] = path.read_text(errors="replace").splitlines()
        return source_cache[file]

    with closing(sqlite3.connect((index / "index.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        golds = [target_spans(db, q) for q in queries]
        files = db.execute("SELECT path,content_hash,lang FROM files ORDER BY path").fetchall()
    with closing(sqlite3.connect((index / "bodies.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != BODY_VERSION:
            raise ValueError("Body schema stale; rebuild index --bodies")
        body_hashes = dict(db.execute("SELECT path,digest FROM files"))
    # Check content hashes independently of source mtimes, before mixing artifacts.
    for file, expected_hash, lang in files:
        observed = (
            digest(root / file)
            if lang == "unknown"
            else content_hash((root / file).read_text(encoding="utf-8", errors="replace"))
        )
        if observed != expected_hash:
            raise ValueError(f"{repo}: stale source {file}")
        if file in body_hashes and body_hashes[file] != expected_hash:
            raise ValueError(f"{repo}: body/symbol source mismatch {file}")
    paths = [f for f, _, lang in files if lang != "unknown"]
    print(f"{repo}: building file BM25 for {len(paths)} files", flush=True)
    file_index = BM25Index.build(
        (
            [part for token in tokenize("\n".join(source(f))) for part in split_identifier(token)]
            for f in paths
        ),
        k1=cfg.bm25_k1,
        b=cfg.bm25_b,
    )
    store = Store(index, root, readonly=True, lazy_refs=True)
    hybrid = HybridSearcher(store, config=cfg)
    if hybrid.degraded_reason:
        raise ValueError(f"{repo}: symbol hybrid unavailable: {hybrid.degraded_reason}")
    rows = []
    for qi, (q, gold) in enumerate(zip(queries, golds, strict=True), 1):
        for mode in MODES:
            started = time.perf_counter()
            if mode.startswith("body"):
                hits = search_bodies(
                    index,
                    q["query"],
                    args.k,
                    expand=True,
                    hybrid=mode == "body-hybrid",
                    config=cfg,
                    root=root,
                )
                blocks = list(body_blocks(hits))
                spans = [{"file": h.path, "start": h.start_line, "end": h.end_line} for h in hits]
            elif mode == "hybrid":
                hits = hybrid.search(q["query"], args.k)
                blocks = list(symbol_blocks(hits, store, source, cfg.max_snippet_lines))
                spans = [
                    {"file": s.file_path, "start": s.start_line, "end": s.end_line}
                    for h in hits
                    if (s := store.symbol_by_id(h.symbol_id))
                ]
            else:
                ranked = [paths[i] for i, _ in file_index.search(query_tokens(q["query"]), args.k)]
                spans = [{"file": f, "start": 1, "end": len(source(f))} for f in ranked]
                blocks = list(file_blocks(ranked, source))
            elapsed = time.perf_counter() - started
            ranking = ranking_metrics(gold, spans)
            for budget in args.budgets:
                text = exact_pack(blocks, budget, meter, f"# Context for: {q['query']}\n\n")
                rows.append(
                    {
                        **q,
                        "mode": mode,
                        "budget": budget,
                        "gold": gold,
                        "ranking": ranking,
                        "ranked_spans": spans,
                        "retrieval_and_block_preparation_seconds": elapsed,
                        "context": context_metrics(text, gold, source, meter, budget),
                    }
                )
        if qi % 10 == 0:
            print(f"{repo}: {qi}/{len(queries)} queries", flush=True)

    # Paired production packer ablation on all 20 reviewed Pilot cases.
    pilots = []
    for case in json.loads((BASE / "rag_pilot/cases.reviewed.json").read_text()):
        if case["repo"] != repo:
            continue
        if case["commit"] != commit:
            raise ValueError(f"Pilot snapshot mismatch: {case['id']}")
        gold = [s for c in case["essential_claims"] for s in c["evidence"]]
        for span in case["reference_spans"]:
            if "\n".join(source(span["file"])[span["start"] - 1 : span["end"]]) != span["text"]:
                raise ValueError(f"Pilot evidence drift: {case['id']}")
        for budget in args.budgets:
            for depth in [0, 1]:
                pack = build_unified_body_context(
                    index,
                    case["question"],
                    root=root,
                    token_budget=budget,
                    graph_depth=depth,
                    k=args.k,
                    config=cfg,
                )
                result = context_metrics(pack.text, gold, source, meter, budget)
                pilots.append(
                    {
                        "case_id": case["id"],
                        "repo": repo,
                        "kind": case["kind"],
                        "answerable": case["answerable"],
                        "depth": depth,
                        "budget": budget,
                        "production_estimate": pack.token_estimate,
                        "sources": pack.sources,
                        **result,
                        **claim_coverage(case, result["provided_spans"]),
                    }
                )
                atomic(
                    args.output / "contexts" / f"{case['id']}-{budget}-d{depth}.txt",
                    pack.text.encode(),
                )
    after = {name: digest(index / name) for name in required}
    if before != after or git(root, "rev-parse", "HEAD") != commit:
        raise ValueError(f"{repo}: inputs changed during evaluation")
    for file, expected_hash, lang in files:
        observed = (
            digest(root / file)
            if lang == "unknown"
            else content_hash((root / file).read_text(encoding="utf-8", errors="replace"))
        )
        if observed != expected_hash:
            raise ValueError(f"{repo}: source changed during evaluation: {file}")
    return {
        "repo": repo,
        "commit": commit,
        "config": cfg.to_dict(),
        "index_hashes": before,
        "queries": len(queries),
        "index_read_only_verified": True,
        "environment": {
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "tiktoken": importlib.metadata.version("tiktoken"),
            "encoding": meter.name,
            "codectx_commit": git(BASE.parent, "rev-parse", "HEAD"),
            "codectx_diff_sha256": hashlib.sha256(git(BASE.parent, "diff").encode()).hexdigest(),
        },
        "evaluation_inputs": {
            "queries_sha256": digest(BASE / "queries.json"),
            "pilot_sha256": digest(BASE / "rag_pilot/cases.reviewed.json"),
            "historical_labels_sha256": digest(BASE / "results" / f"{repo}-evaluation.json"),
            "scripts": {
                name: digest(BASE / name) for name in ["fine_evaluate.py", "fine_metrics.py"]
            },
        },
        "summary": summarize(rows),
        "rows": rows,
        "pilot": pilots,
    }


def report(results, destination):
    rows = [r for result in results for r in result["rows"]]
    summary = summarize(rows)
    fields = [
        "kind",
        "mode",
        "budget",
        "n",
        "File R@10",
        "R@10",
        "MRR@10",
        "span_coverage@10",
        "span_iou@10",
        "target_hit",
        "target_complete",
        "coverage",
        "context_precision",
        "actual_tokens",
    ]

    def table(data, keys):
        def cell(value):
            return f"{value:.4f}" if isinstance(value, float) else str(value)

        return (
            '<div class="scroll"><table><tr>'
            + "".join(f"<th>{html.escape(k)}</th>" for k in keys)
            + "</tr>"
            + "".join(
                "<tr>" + "".join(f"<td>{html.escape(cell(r.get(k)))}</td>" for k in keys) + "</tr>"
                for r in data
            )
            + "</table></div>"
        )

    implementation_refs = "".join(
        f"<li><code>{html.escape(inspect.getsourcefile(fn))}:{inspect.getsourcelines(fn)[1]}</code> — {html.escape(fn.__name__)}</li>"
        for fn in [
            ranking_metrics,
            supplied_lines,
            TokenMeter.evidence,
            exact_pack,
            build_unified_body_context,
        ]
    )
    pilot = [p for r in results for p in r["pilot"]]
    counts = {
        kind: sum(
            len(
                {
                    (row["query"], row["file"], row["line"])
                    for row in result["rows"]
                    if row["kind"] == kind
                }
            )
            for result in results
        )
        for kind in ["natural_language", "identifier"]
    }
    body = (
        '<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        "<title>codectx 细粒度与 Token 评测</title><style>body{font:16px/1.7 system-ui;max-width:1400px;margin:40px auto;padding:0 24px;color:#172d40;background:#f7fafc}h1,h2{color:#125d76}.scroll{overflow:auto}table{border-collapse:collapse;background:white;font-size:13px}th,td{padding:8px;border:1px solid #d3e0e7;text-align:right}th{background:#e5f1f5}code{word-break:break-all}</style>"
        "<h1>codectx：细粒度检索与真实 Token 预算</h1>"
        f"<p>固定历史标签，本次包含 {counts['natural_language']} 道自然语言与 {counts['identifier']} 道精确标识符诊断；未做答案生成或模型评分。"
        "冷存索引已清理，本次从保留的同一源码快照重新构建。样本非盲测，不代表任意开发任务。</p>"
        "<p>R@K / MRR：候选块完整落在目标符号行区间才算命中；overlap_rank 另存原始 JSON。"
        "Span Coverage / IoU：前 K 项行集合并集与目标比较，包含其他文件与重复去重。"
        "整文件基线的块是整文件，因此不能把“文件包含目标”当成细粒度定位成功。File R@10 在候选结果中按首次出现去重文件后计分；候选 k=10 会限制最多可见文件数。</p>"
        "<p>上下文采用相同真实 BPE 预算、整块贪心打包；body 可扩父块，hybrid 截取每符号前 60 行，"
        "file-bm25 按文件排名、源文件顺序读取 60 行块。target_hit 是预算内任意目标行命中率，"
        "target_complete 是目标全文覆盖率，coverage 是平均目标行覆盖。"
        "Context Precision 是目标源码所占 BPE token 比例：分母含标题、路径、元数据、重复正文；"
        "同一目标行重复出现仅首次计分。跨证据边界 token 有交集即计一个。单目标标签可能把其他有用代码当噪声。</p>"
        f"<p>Tokenizer：{html.escape(results[0]['environment']['encoding'])}；检索 k={results[0]['parameters']['k']}。"
        "耗时仅为共享进程检索观察值，不是冷启动或隔离延迟基准。候选数固定且正文未填满预算时，4K/8K 分数相同不能证明更大预算无效。</p>"
        "<h2>D1 / K2 关键复测</h2>"
        + table(
            [p for p in pilot if p["case_id"] in {"D1", "K2"}],
            [
                "case_id",
                "budget",
                "depth",
                "all_required_evidence",
                "claim_recall",
                "actual_tokens",
            ],
        )
        + "<p>判断是否补齐依赖链须比较同预算的 depth=0/1，并查看实际正文；只有图邻居数量增加不代表目标证据可用。</p>"
        + "<h2>全量对比</h2>"
        + table(summary, fields)
        + "<h2>Pilot：生产打包器 depth=0 / 1</h2><p>这里直接调用 build_unified_body_context；预算参数仍按生产逻辑估算，"
        "actual_tokens 用相同 tokenizer 实测，over_budget 明确标出超额。未把超额结果记为真实预算 Recall。"
        "无答案题没有 gold，完整证据与 claim recall 为 None。参考证据可用性不等于答案正确率，"
        "K2 两段证据齐全也不证明新增图边正确；需结合 sources 与 depth 消融解读。</p>"
        "<p>旧 Pilot 标签局限：location 题可能已从结构上下文识别到类名，但这里严格计源代码行，结果不等于无法回答。"
        "K3 的必需区间仅标注注解行（StreamsBuilder.java:67），对证明类身份偏弱；本轮保留原标签并公开此缺陷。</p>"
        + table(
            pilot,
            [
                "repo",
                "case_id",
                "budget",
                "depth",
                "all_required_evidence",
                "claim_recall",
                "actual_tokens",
                "production_estimate",
                "over_budget",
                "context_precision",
            ],
        )
        + "<h2>可复现来源</h2>"
        + table(
            [
                {
                    "repo": r["repo"],
                    "commit": r["commit"],
                    "queries": r["queries"],
                    "model": r["config"]["model_name"],
                }
                for r in results
            ],
            ["repo", "commit", "queries", "model"],
        )
        + "<p>每仓 JSON 保存完整查询、目标区间、候选排名、配置、索引 SHA256、上下文 SHA256 与输入一致性检查；"
        "contexts/ 保存 Pilot 原文。索引未因评测改写。运行命令与验证见 README。</p>"
        + "<h2>实现位置</h2><ul>"
        + implementation_refs
        + "</ul></html>"
    )
    atomic(destination, body.encode())
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=REPOS, action="append")
    parser.add_argument(
        "--repos-root",
        type=Path,
        default=Path(os.getenv("CODECTX_BENCH_REPOS", Path.home() / "repo")),
    )
    parser.add_argument("--indexes", type=Path, default=BASE / "results/indexes")
    parser.add_argument("--output", type=Path, default=Path.home() / "share/codectx-fine-eval")
    parser.add_argument("--budgets", type=int, nargs="+", default=[4096, 8192])
    parser.add_argument("--encoding", default="cl100k_base")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--identifiers", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument(
        "--report-only", action="store_true", help="aggregate saved results without retrieval"
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.k < 10 or any(b < 1 for b in args.budgets):
        parser.error("k must be >= 10 and budgets positive")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    repos = args.repo or REPOS
    if args.worker:
        if len(repos) != 1:
            parser.error("worker requires exactly one --repo")
        result = evaluate(args, repos[0])
        result["parameters"] = {
            "k": args.k,
            "budgets": args.budgets,
            "identifiers": args.identifiers,
        }
        atomic(
            args.output / f"{repos[0]}-fine.json", (json.dumps(result, indent=2) + "\n").encode()
        )
    else:
        for repo in [] if args.report_only else repos:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "bench.fine_evaluate",
                    "--worker",
                    "--repo",
                    repo,
                    "--repos-root",
                    str(args.repos_root),
                    "--indexes",
                    str(args.indexes),
                    "--output",
                    str(args.output),
                    "--budgets",
                    *map(str, args.budgets),
                    "--encoding",
                    args.encoding,
                    "--k",
                    str(args.k),
                    "--identifiers" if args.identifiers else "--no-identifiers",
                ],
                check=True,
            )
        results = [json.loads((args.output / f"{repo}-fine.json").read_text()) for repo in repos]
        for repo, result in zip(repos, results, strict=True):
            if result["repo"] != repo or result["parameters"] != {
                "k": args.k,
                "budgets": args.budgets,
                "identifiers": args.identifiers,
            }:
                raise ValueError(f"Saved result parameters differ: {repo}")
        summary = report(results, args.output / "report-zh.html")
        atomic(args.output / "summary.json", (json.dumps(summary, indent=2) + "\n").encode())
        print(f"Report: {args.output / 'report-zh.html'}")


if __name__ == "__main__":
    main()
