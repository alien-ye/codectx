"""Shared ranking heuristics: symbol-query detection, path penalties, and saturation decay."""

import re
from pathlib import PurePosixPath

_SYMBOL_QUERY_RE = re.compile(r"(?:^_|::|->|[a-z][A-Z]|[A-Z]{2,}|[_.])")
_TEST_QUERY_WORDS = {"test", "tests", "testing", "spec", "mock", "fixture", "example", "examples"}
_TEST_PATH_PARTS = {
    "test",
    "tests",
    "__tests__",
    "testing",
    "spec",
    "specs",
    "example",
    "examples",
    "fixture",
    "fixtures",
    "mock",
    "mocks",
}
_TEST_FILE_RE = re.compile(
    r"^(?:test_.+|.+_test\.py|.+Tests?\.java|.+Spec\.(?:java|groovy)|.+Test\.groovy)$"
)
_REEXPORT_FILES = {"__init__.py", "package-info.java"}


def is_symbol_query(query):
    """Return True when query looks like an identifier, qualified name, or partial symbol."""
    stripped = query.strip()
    if not stripped:
        return False
    tokens = stripped.split()
    return any(_SYMBOL_QUERY_RE.search(tok) or tok[:1].isupper() for tok in tokens)


def rrf_weights(query):
    """Return (lexical_weight, semantic_weight) tuned for symbol vs natural-language queries."""
    return (0.7, 0.3) if is_symbol_query(query) else (0.5, 0.5)


def path_penalty(file_path, query_terms):
    """Down-weight test/example/re-export boilerplate unless the query explicitly asks for it."""
    p = PurePosixPath(file_path)
    parts_lower = {part.lower() for part in p.parts[:-1]}
    name = p.name
    query_set = set(query_terms)
    if not (query_set & _TEST_QUERY_WORDS) and (
        parts_lower & _TEST_PATH_PARTS or _TEST_FILE_RE.match(name)
    ):
        return 0.45
    if name in _REEXPORT_FILES and not (query_set & {"init", "package"}):
        return 0.65
    return 1.0


def saturate_by_file(items, score_fn, file_fn, *, decay=0.5, threshold=1):
    """Decay repeat hits from the same file so top-k spans multiple source files."""
    counts = {}
    adjusted = []
    for item in items:
        path = file_fn(item)
        seen = counts.get(path, 0)
        counts[path] = seen + 1
        factor = decay ** (seen - threshold + 1) if seen >= threshold else 1.0
        adjusted.append((score_fn(item) * factor, item))
    adjusted.sort(key=lambda pair: pair[0], reverse=True)
    return adjusted
