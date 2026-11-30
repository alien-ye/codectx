"""Git diff and commit-log debug context without re-embedding across revisions."""

import math
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import graph
from .config import load_config
from .context import ContextPack, PackedSymbol, _pack_priority, _render_symbol

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_MAX_HUNK_LINES = 40


@dataclass(slots=True)
class DiffFile:
    path: str
    ranges: list[tuple[int, int]] = field(default_factory=list)
    hunks: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class GitCommit:
    sha: str
    date: str
    author: str
    subject: str


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def parse_git_diff(root, rev=None):
    """Collect changed file paths, line ranges, and compact hunks from git diff."""
    root = Path(root).resolve()
    check = _git(root, "rev-parse", "--is-inside-work-tree")
    if check.returncode != 0 or check.stdout.strip() != "true":
        raise RuntimeError(f"Not a git repository: {root}")
    scope = rev or "working tree"
    if rev:
        res = _git(root, "diff", "-U0", "--no-color", rev)
    else:
        has_head = _git(root, "rev-parse", "--verify", "HEAD").returncode == 0
        res = _git(root, "diff", "-U0", "--no-color", *(["HEAD"] if has_head else []))
        if (
            res.returncode == 0
            and not res.stdout.strip()
            and has_head
            and _git(root, "rev-parse", "--verify", "HEAD~1").returncode == 0
        ):
            res = _git(root, "diff", "-U0", "--no-color", "HEAD~1..HEAD")
            scope = "HEAD~1..HEAD"
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"git diff failed for {rev or 'working tree'}")

    files = {}
    current = None
    hunk_lines = []

    def flush_hunk():
        if current and hunk_lines:
            kept = hunk_lines[:_MAX_HUNK_LINES]
            if len(hunk_lines) > _MAX_HUNK_LINES:
                kept.append(f"... ({len(hunk_lines) - _MAX_HUNK_LINES} more diff lines)")
            current.hunks.append("\n".join(kept))
        hunk_lines.clear()

    for line in res.stdout.splitlines():
        if line.startswith("diff --git "):
            flush_hunk()
            current = None
        elif line.startswith("+++ b/"):
            rel = line[6:]
            current = files.setdefault(rel, DiffFile(rel))
        elif line.startswith("+++ /dev/null"):
            current = None
        elif current is not None and line.startswith("@@ "):
            flush_hunk()
            m = _HUNK_RE.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                end = start + max(count, 1) - 1
                current.ranges.append((start, end))
            hunk_lines.append(line)
        elif current is not None and hunk_lines:
            hunk_lines.append(line)
    flush_hunk()

    if not rev:
        untracked = _git(root, "ls-files", "--others", "--exclude-standard")
        if untracked.returncode == 0:
            for rel in untracked.stdout.splitlines():
                if rel and rel not in files:
                    files[rel] = DiffFile(rel, [(1, 1)], ["[untracked file]"])
    return scope, list(files.values())


def recent_git_log(root, paths=(), limit=10):
    """Return recent git commits touching the given paths (or repo if empty)."""
    if limit <= 0:
        return []
    args = ["log", f"-n{limit}", "--date=short", "--format=%h%x09%ad%x09%an%x09%s"]
    if paths:
        args.extend(["--", *paths])
    res = _git(root, *args)
    if res.returncode != 0:
        return []
    commits = []
    for line in res.stdout.splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4:
            commits.append(GitCommit(*parts))
    return commits


def map_diff_to_symbols(store, diff_files):
    """Map changed line intervals to enclosing indexed symbols (innermost first)."""
    matched = []
    seen = set()
    unmapped = []
    for df in diff_files:
        syms = [s for s in store.symbols_for_file(df.path) if s.parse_ok]
        hit_any = False
        for start, end in df.ranges:
            overlapping = [s for s in syms if s.start_line <= end and s.end_line >= start]
            if not overlapping:
                continue
            # Prefer innermost methods/functions over enclosing classes.
            overlapping.sort(key=lambda s: (s.kind == "class", s.end_line - s.start_line, s.id))
            chosen = [s for s in overlapping if s.kind != "class"] or overlapping[:1]
            for s in chosen:
                hit_any = True
                if s.id not in seen:
                    seen.add(s.id)
                    matched.append((s, df))
        if not hit_any:
            unmapped.append(df)
    return matched, unmapped


def build_diff_context(
    store, root, *, rev=None, graph_depth=None, token_budget=None, log_limit=10, config=None
):
    """Build a debug context pack from git diff, affected symbol graph, and recent git log."""
    root = Path(root).resolve()
    cfg = config or load_config(root or store.root, store.index_dir)
    graph_depth = cfg.graph_depth if graph_depth is None else graph_depth
    token_budget = cfg.token_budget if token_budget is None else token_budget
    if token_budget < 1 or graph_depth < 0:
        raise ValueError("Token budget must be positive and depth nonnegative")
    scope, diff_files = parse_git_diff(root, rev)
    matched, unmapped = map_diff_to_symbols(store, diff_files)
    touched_paths = [df.path for df in diff_files]
    commits = recent_git_log(root, touched_paths, limit=log_limit)
    if not commits and touched_paths:
        commits = recent_git_log(root, (), limit=log_limit)

    budget = token_budget * 4
    lines = [f"# Debug Diff Context ({scope})\n"]
    if commits:
        lines.append("## Recent Git Log")
        for c in commits:
            lines.append(f"- `{c.sha}` {c.date} ({c.author}) {c.subject}")
        lines.append("")
    if diff_files:
        lines.append(f"Changed files ({len(diff_files)}): " + ", ".join(touched_paths[:20]))
        lines.append("")
    else:
        lines.append("(no diff changes found)")
        lines.append("")

    text = ("\n".join(lines) + "\n")[:budget]
    truncated = len("\n".join(lines) + "\n") > budget
    counts = Counter()

    seeds = [PackedSymbol(s, "search", score=1.0) for s, _ in matched]
    diff_map = {s.id: df for s, df in matched}
    seen_ids = {s.id for s, _ in matched}
    neighbors = []
    for seed in seeds:
        for src, fn, depth, limit in (
            ("caller", graph.callers, graph_depth, None),
            ("callee", graph.callees, graph_depth, None),
            ("subtype", graph.overridden_by, graph_depth, 5),
        ):
            if depth == 0:
                continue
            added = 0
            for hop in fn(store, seed.symbol.id, depth):
                if hop.target and hop.target.parse_ok and hop.target.id not in seen_ids:
                    seen_ids.add(hop.target.id)
                    neighbors.append(
                        PackedSymbol(hop.target, src, hop.ref.resolution_kind, score=0.5)
                    )
                    added += 1
                    if limit is not None and added >= limit:
                        break
    neighbors.sort(key=_pack_priority)

    for p in [*seeds, *neighbors]:
        block = _render_symbol(p, root, store, max_snippet_lines=cfg.max_snippet_lines)
        if p.symbol.id in diff_map and diff_map[p.symbol.id].hunks:
            hunk_block = "```diff\n" + "\n".join(diff_map[p.symbol.id].hunks[:3]) + "\n```\n"
            block = block + hunk_block + "\n"
        if len(text) + len(block) > budget:
            truncated = True
            if p.source != "search":
                skel = _render_symbol(
                    p, root, store, skeleton_only=True, max_snippet_lines=cfg.max_snippet_lines
                )
                if len(text) + len(skel) <= budget:
                    text += skel
                    counts[p.source] += 1
            continue
        text += block
        counts[p.source] += 1

    for df in unmapped:
        if not df.hunks:
            continue
        extra = f"## {df.path} (unmapped diff)\n```diff\n" + "\n".join(df.hunks[:3]) + "\n```\n\n"
        if len(text) + len(extra) <= budget:
            text += extra
            counts["diff_only"] += 1
        else:
            truncated = True

    return ContextPack(
        text, sum(counts.values()), math.ceil(len(text) / 4), truncated, dict(counts)
    )
