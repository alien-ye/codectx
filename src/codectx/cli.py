import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import load_config
from .store import Store


def resolve_index_dir(repo, db):
    return Path(db).resolve() if db else Path(repo).resolve() / ".codectx"


def build_parser():
    parser = argparse.ArgumentParser(
        prog="codectx", description="Local symbol search and graph context"
    )
    parser.add_argument("-V", "--version", action="version", version=f"codectx {__version__}")
    subs = parser.add_subparsers(dest="command")
    p = subs.add_parser("doctor")
    p.add_argument("--repo")
    p.add_argument("--db")
    p.add_argument("--json", action="store_true")
    for command in (
        "index",
        "symbols",
        "search",
        "embed",
        "graph",
        "context",
        "diff",
        "coverage",
        "config",
        "gc",
    ):
        p = subs.add_parser(command)
        if command == "config":
            p.add_argument("--json", action="store_true")
        if command == "gc":
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--json", action="store_true")
        if command == "symbols":
            p.add_argument("file")
            p.add_argument("--json", action="store_true")
        if command in {"search", "context"}:
            p.add_argument("query")
            p.add_argument("-k", type=int, default=10)
        if command == "graph":
            p.add_argument("symbol")
            group = p.add_mutually_exclusive_group()
            for kind in (
                "callers",
                "callees",
                "subtypes",
                "supertypes",
                "overrides",
                "overridden-by",
            ):
                group.add_argument("--" + kind, action="store_true")
        p.add_argument(
            "repo", **({} if command in {"index", "embed"} else {"nargs": "?", "default": "."})
        )
        p.add_argument("--db")
        if command in {"embed", "search", "context", "config", "gc"}:
            p.add_argument("--model")
        if command in {"index", "embed"}:
            p.add_argument("--force", action="store_true")
        if command == "index":
            p.add_argument("--stats", action="store_true")
            p.add_argument(
                "--bodies", action="store_true", help="index source passages for body search"
            )
        if command == "embed":
            p.add_argument(
                "--bodies", action="store_true", help="also embed body chunks for body-hybrid"
            )
        if command == "search":
            p.add_argument(
                "--mode",
                choices=("lexical", "semantic", "hybrid", "body", "body-hybrid"),
                default="lexical",
            )
        if command == "graph":
            p.add_argument("--depth", type=int, default=1)
        if command in {"context", "diff"}:
            p.add_argument("--depth", type=int, default=None)
            p.add_argument("--tokens", type=int, default=None)
        if command == "context":
            p.add_argument("--mode", choices=("hybrid", "body", "body-hybrid"), default="hybrid")
        if command == "diff":
            p.add_argument(
                "--rev", help="git revision or range (default: working tree or HEAD~1..HEAD)"
            )
            p.add_argument("--log", type=int, default=10, help="recent git commits to include")
        if command == "coverage":
            p.add_argument("--sample", type=int, default=100)
    return parser


def dispatch(args):
    if args.command == "doctor":
        from .doctor import diagnose

        report = diagnose(args.repo, args.db)
        print(json.dumps(report.to_dict(), indent=2) if args.json else report.to_text())
        return report.exit_code
    root = Path(args.repo).resolve()
    path = resolve_index_dir(root, args.db)
    if not root.is_dir():
        raise ValueError(f"Not a directory: {root}")
    if args.command == "config":
        cfg = load_config(root, path, model_name=args.model)
        if args.json:
            print(json.dumps(cfg.to_dict(), indent=2))
        else:
            for key, value in cfg.to_dict().items():
                print(f"{key} = {value}")
        return 0
    if args.command == "gc":
        from .semantic import prune_vector_cache

        cfg = load_config(root, path, model_name=args.model)
        report = prune_vector_cache(
            path, model_name=cfg.model_name, root=root, dry_run=args.dry_run
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            mb = report["freed_bytes"] / (1024 * 1024)
            action = "Would remove" if args.dry_run else "Removed"
            print(
                f"{action} {len(report['removed_files'])} stale vector file(s) "
                f"({mb:.2f} MiB), kept model {report['kept_model']}."
            )
        return 0
    if args.command != "index" and not (path / "manifest.json").exists():
        raise RuntimeError(f"No index at {path}. Run `codectx index {root}` first.")
    depth = getattr(args, "depth", None)
    tokens = getattr(args, "tokens", None)
    if getattr(args, "k", 1) < 1 or (depth is not None and depth < 0):
        raise ValueError("k must be positive and depth nonnegative")
    if tokens is not None and tokens < 1:
        raise ValueError("Token budget must be positive")
    writable = args.command in {"index", "embed"}
    mode = getattr(args, "mode", None)
    if args.command == "context" and mode == "body-hybrid":
        from .context import build_unified_body_context

        cfg = load_config(root, path, model_name=getattr(args, "model", None))
        pack = build_unified_body_context(
            path,
            args.query,
            root=root,
            token_budget=args.tokens,
            graph_depth=args.depth,
            k=args.k,
            config=cfg,
        )
        print(pack.text, end="")
        print(
            f"--- {pack.symbol_count} items, ~{pack.token_estimate} tokens, truncated={pack.truncated}, sources={pack.sources} ---",
            file=sys.stderr,
        )
        return 0 if pack.symbol_count else 1
    if mode in {"body", "body-hybrid"}:
        return _print_passages(args, path, root)
    if writable:
        from filelock import FileLock

        path.mkdir(parents=True, exist_ok=True)
        with FileLock(path / ".writer.lock"):
            return _dispatch_store(args, root, path, writable)
    return _dispatch_store(args, root, path, writable)


def _print_passages(args, path, root):
    from .body import search_bodies

    cfg = load_config(root, path, model_name=getattr(args, "model", None))
    raw_tokens = getattr(args, "tokens", None)
    tokens = cfg.token_budget if raw_tokens is None else raw_tokens
    budget = tokens * 4 if args.command == "context" else None
    if budget is not None and budget < 4:
        raise ValueError("Token budget must be positive")
    printed = 0
    included = []
    for hit in search_bodies(
        path,
        args.query,
        args.k,
        expand=budget is not None,
        hybrid=args.mode == "body-hybrid",
        config=cfg,
        root=root,
    ):
        block = hit.render()
        if budget is not None:
            if any(
                file == hit.path and start <= hit.start_byte and end >= hit.end_byte
                for file, start, end in included
            ):
                continue
            if hit.parent and len(hit.parent.render()) <= budget:
                hit = hit.parent
                block = hit.render()
            if len(block) > budget:
                continue
            budget -= len(block)
            included.append((hit.path, hit.start_byte, hit.end_byte))
        print(block, end="")
        printed += 1
    if not printed:
        print(
            "No matching passage fits." if budget is not None else "No matches.",
            file=sys.stderr,
        )
    return 0 if printed else 1


def _dispatch_store(args, root, path, writable):
    cfg = load_config(root, path, model_name=getattr(args, "model", None))
    ref_kinds = None
    if (
        args.command in {"embed", "symbols"}
        or args.command == "search"
        and args.mode in {"lexical", "semantic"}
    ):
        ref_kinds = set()
    elif args.command == "search":
        import sqlite3
        from contextlib import closing

        idx_db = path / "index.sqlite3"
        has_stats = False
        if idx_db.exists():
            try:
                with closing(sqlite3.connect(idx_db.as_uri() + "?mode=ro", uri=True)) as db:
                    has_stats = bool(
                        db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='symbol_stats'"
                        ).fetchone()
                    )
            except sqlite3.Error:
                has_stats = False
        ref_kinds = set() if has_stats else {"extends", "implements", "anonymous_base"}
    store = Store(
        path,
        root,
        readonly=not writable,
        recover=args.command == "index" and args.force,
        ref_kinds=ref_kinds,
        lazy_refs=args.command == "index" and not args.force,
    )
    if args.command == "index":
        from .index import index_files

        if args.force:
            store.clear()
        stats = index_files(store, root, bodies=args.bodies, rebuild_bodies=args.force, config=cfg)
        if args.stats:
            print(json.dumps({**stats.to_dict(), **store.stats()}))
        else:
            print(
                f"Indexed {root}: {stats.indexed_files} new, {stats.reindexed} changed, {stats.unchanged} unchanged, {stats.code_files} code files.\nIndex: {path}"
            )
    elif args.command == "symbols":
        file = Path(args.file)
        rel = (root / file).resolve().relative_to(root).as_posix()
        symbols = store.symbols_for_file(rel)
        if args.json:
            print(json.dumps([s.to_dict() for s in symbols]))
        else:
            for s in symbols:
                print(
                    f"{s.kind:<10} {s.start_line:>5}-{s.end_line:<5} {s.name}  {s.signature or ''}"
                    + (" [parse-error]" if not s.parse_ok else "")
                )
        return 0 if symbols else 1
    elif args.command == "embed":
        from .semantic import (
            chunks_vectors_current,
            embed_chunks,
            embed_symbols,
        )

        model_name = cfg.model_name
        sym_ok = store.vectors_current(model_name)
        want_bodies = args.bodies or (path / "vectors" / "chunks.meta.json").exists()
        chunk_ok = (not want_bodies) or chunks_vectors_current(path, model_name)
        if not args.force and sym_ok and chunk_ok:
            print("Embeddings already current.")
            return 0
        if args.force or not sym_ok:
            n = embed_symbols(
                store, [s for s in store.all_symbols() if s.parse_ok], model_name, force=args.force
            )
            store.commit()
        else:
            n = len([s for s in store.all_symbols() if s.parse_ok])
        chunks_msg = ""
        if want_bodies and (args.force or not chunk_ok):
            nc, _, _ = embed_chunks(path, model_name, force=args.force)
            if nc:
                chunks_msg = f" and {nc} body chunks"
        print(f"Embedded {n} symbols{chunks_msg} with {model_name}.")
    elif args.command == "search":
        if args.mode == "lexical":
            from .search import search_lexical

            hits = search_lexical(store, args.query, args.k, config=cfg)
        elif args.mode == "semantic":
            from .semantic import SemanticSearcher, search_semantic

            hits = (
                SemanticSearcher(store, cfg.model_name).search(args.query, args.k)
                if getattr(args, "model", None)
                else search_semantic(store, args.query, args.k)
            )
        else:
            from .hybrid import search_hybrid

            hits = search_hybrid(store, args.query, args.k, config=cfg)
        for hit in hits:
            s = store.symbol_by_id(hit.symbol_id)
            ranks = ""
            if args.mode == "hybrid":
                ranks = f" [L{hit.lexical_rank + 1 if hit.lexical_rank is not None else '-'}+S{hit.semantic_rank + 1 if hit.semantic_rank is not None else '-'}]"
            print(
                f"{hit.score:8.5f}  {s.kind:<10} {s.file_path}:{s.start_line} {s.qualified_name}{ranks}"
            )
        if not hits:
            print("No matches.", file=sys.stderr)
            return 1
    elif args.command == "graph":
        from . import graph

        s = graph.resolve_symbol(store, args.symbol)
        print(f"# {s.qualified_name} ({s.kind}, {s.file_path}:{s.start_line})")
        operations = [
            kind
            for kind in (
                "callers",
                "callees",
                "supertypes",
                "subtypes",
                "overrides",
                "overridden_by",
            )
            if getattr(args, kind)
        ]
        if not operations:
            operations = ["callees", "callers"] + (
                ["supertypes", "subtypes"] if s.kind == "class" else []
            )
        for kind in operations:
            print("## " + kind)
            hops = getattr(graph, kind)(store, s.id, args.depth)
            for hop in hops:
                target = hop.target
                citation = (
                    f"{target.file_path}:{target.start_line} {target.qualified_name}"
                    if target
                    else hop.ref.source_qualifier
                    if kind in {"callers", "subtypes"}
                    else hop.ref.target_qualified or hop.ref.target_name
                )
                ref = hop.ref
                site = f"{ref.file_path}:{ref.line}"
                detail = ", ".join(
                    filter(
                        None,
                        [
                            ref.evidence if ref.evidence != ref.resolution_kind else None,
                            f"receiver={ref.receiver}" if ref.receiver else None,
                            f"type={ref.receiver_type}" if ref.receiver_type else None,
                        ],
                    )
                )
                print(
                    f"  {ref.kind:<10} {citation} [{ref.resolution_kind}, {ref.candidate_count} candidates] at {site}"
                    + (f" ({detail})" if detail else "")
                )
            if not hops:
                print("  (none)")
    elif args.command == "context":
        from .context import build_context

        pack = build_context(
            store,
            args.query,
            root=root,
            token_budget=args.tokens,
            graph_depth=args.depth,
            k=args.k,
            config=cfg,
        )
        print(pack.text, end="")
        print(
            f"--- {pack.symbol_count} symbols, ~{pack.token_estimate} tokens, truncated={pack.truncated}, sources={pack.sources} ---",
            file=sys.stderr,
        )
        return 0 if pack.symbol_count else 1
    elif args.command == "diff":
        from .git_debug import build_diff_context

        pack = build_diff_context(
            store,
            root,
            rev=args.rev,
            graph_depth=args.depth,
            token_budget=args.tokens,
            log_limit=args.log,
            config=cfg,
        )
        print(pack.text, end="")
        print(
            f"--- {pack.symbol_count} symbols, ~{pack.token_estimate} tokens, truncated={pack.truncated}, sources={pack.sources} ---",
            file=sys.stderr,
        )
        return 0 if pack.text.strip() else 1
    elif args.command == "coverage":
        from dataclasses import asdict

        from .rg_tools import differential_coverage

        gaps = differential_coverage(store, root, args.sample)
        print(json.dumps([asdict(gap) for gap in gaps], indent=2))
        return int(bool(gaps))
    return 0


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help(sys.stderr)
        return 2
    try:
        return dispatch(args)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, KeyError) as e:
        print(f"codectx: error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
