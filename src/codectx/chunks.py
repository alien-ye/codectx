"""Source-preserving Tree-sitter passages with bounded structural context."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path

from .languages._util import parser

CHUNK_CHARS = 2000
PARENT_CHARS = 6000
CONTEXT_CHARS = 512
_CLASSES = {
    "class_definition",
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
}
_FUNCTIONS = {
    "function_definition",
    "method_declaration",
    "constructor_declaration",
    "compact_constructor_declaration",
    "decorated_definition",
}
_BLOCKS = {
    "module",
    "program",
    "block",
    "class_body",
    "interface_body",
    "enum_body",
    "annotation_type_body",
    "constructor_body",
    "if_statement",
    "elif_clause",
    "else_clause",
    "try_statement",
    "try_with_resources_statement",
    "except_clause",
    "catch_clause",
    "finally_clause",
    "for_statement",
    "enhanced_for_statement",
    "while_statement",
    "with_statement",
    "match_statement",
    "case_clause",
    "switch_expression",
    "switch_block",
    "switch_block_statement_group",
    "switch_rule",
    "synchronized_statement",
    "do_statement",
}

_STRUCTURAL = _CLASSES | _FUNCTIONS | _BLOCKS
_CONTAINERS = _CLASSES | {
    "module",
    "program",
    "class_body",
    "interface_body",
    "enum_body",
    "annotation_type_body",
}


@dataclass(frozen=True, slots=True)
class Chunk:
    start: int
    end: int
    scope: str
    context: str
    parent_start: int
    parent_end: int


def source_chunks(
    source,
    path,
    symbols,
    *,
    chunk_chars=CHUNK_CHARS,
    parent_chars=PARENT_CHARS,
    context_chars=CONTEXT_CHARS,
):
    """Partition source by definitions and statements, splitting oversized leaves as text.

    Offsets are UTF-8 bytes, as in the symbol index. The size budget counts characters.
    Groovy uses original source offsets and text fallback because normalization changes bytes.
    """
    data = source.encode()
    language = {".py": "python", ".java": "java"}.get(Path(path).suffix.lower())
    definitions = {
        s.start_byte: s for s in symbols if s.parse_ok and s.kind in {"class", "method", "function"}
    }
    definition_starts = sorted(definitions)

    def contains_definition(node):
        first = bisect_left(definition_starts, node.start_byte)
        declaration = (
            node.child_by_field_name("definition") if node.type == "decorated_definition" else node
        )
        if (
            declaration is not None
            and node.type in _CLASSES | _FUNCTIONS | {"object_creation_expression"}
            and declaration.start_byte in definitions
        ):
            first += 1
        return first < len(definition_starts) and definition_starts[first] < node.end_byte

    tree = parser(language).parse(data) if language else None
    stack = [(0, len(data), tree.root_node if tree else None, "", (), (0, len(data)))]
    if not language:
        boundaries = sorted(
            {
                0,
                len(data),
                *(s.start_byte for s in definitions.values()),
                *(s.end_byte for s in definitions.values()),
            }
        )
        stack = []
        active = []
        ordered = iter(sorted(definitions.values(), key=lambda s: (s.start_byte, -s.end_byte)))
        upcoming = next(ordered, None)
        for a, b in zip(boundaries, boundaries[1:], strict=False):
            while active and active[-1].end_byte <= a:
                active.pop()
            while upcoming and upcoming.start_byte == a:
                active.append(upcoming)
                upcoming = next(ordered, None)
            owner = active[-1] if active else None
            stack.append((a, b, None, owner.qualified_name if owner else "", (), (a, b)))
        stack.reverse()
    while stack:
        start, end, node, scope, headers, parent = stack.pop()
        text = data[start:end].decode()
        if not text.strip():
            continue
        if node:
            symbol = (
                definitions.get(node.start_byte) if node.type in _CLASSES | _FUNCTIONS else None
            )
            if symbol:
                scope = symbol.qualified_name
            body = node.child_by_field_name("body") or node.child_by_field_name("consequence")
            if not body and node.type in _BLOCKS:
                body = next((c for c in node.named_children if c.type == "block"), None)
            if node.type == "decorated_definition":
                definition = node.child_by_field_name("definition")
                body = definition.child_by_field_name("body") if definition else None
                symbol = definitions.get(definition.start_byte) if definition else None
                if symbol:
                    scope = symbol.qualified_name
            if body and node.type in _STRUCTURAL:
                header = data[node.start_byte : body.start_byte].decode().strip()
                if header:
                    headers = (*headers, f"line {node.start_point.row + 1}: {header}")
        context = "\n".join(headers)[-context_chars:]
        # Always give methods separate passages, even in a small class or module.
        container = node and node.type in _CONTAINERS
        if node and node.type == "block":
            container = any(c.type in _CLASSES | _FUNCTIONS for c in node.named_children)
        if node and contains_definition(node):
            container = True
        if node and node.type in _FUNCTIONS and len(text) <= parent_chars:
            parent = (start, end)
        if len(text) <= chunk_chars and not container:
            yield Chunk(start, end, scope, context, *parent)
            continue
        if (
            node
            and len(text) <= parent_chars
            and node.type in _STRUCTURAL
            and (
                node.type not in {"block", "constructor_body"}
                or len(data[parent[0] : parent[1]].decode()) > parent_chars
            )
        ):
            parent = (start, end)
        children = []
        if node and (node.type in _STRUCTURAL or container):
            children = [c for c in node.named_children if c.end_byte > c.start_byte]
        if not children:
            offset = start
            # Line-aware fallback also bounds a single long string or malformed expression.
            pending = ""
            for line in text.splitlines(keepends=True):
                if pending and len(pending) + len(line) > chunk_chars:
                    stop = offset + len(pending.encode())
                    yield Chunk(offset, stop, scope, context, *parent)
                    offset, pending = stop, ""
                while len(line) > chunk_chars:
                    piece, line = line[:chunk_chars], line[chunk_chars:]
                    stop = offset + len(piece.encode())
                    yield Chunk(offset, stop, scope, context, *parent)
                    offset = stop
                pending += line
            if pending:
                yield Chunk(offset, end, scope, context, *parent)
            continue
        tasks = []
        cursor = start
        # Preserve gaps (comments, whitespace, punctuation) alongside their statements.
        for child in children:
            if cursor < child.start_byte:
                tasks.append((cursor, child.start_byte, None, scope, headers, parent))
            tasks.append((child.start_byte, child.end_byte, child, scope, headers, parent))
            cursor = child.end_byte
        if cursor < end:
            tasks.append((cursor, end, None, scope, headers, parent))
        # Pack adjacent small statements. Control blocks and definitions keep their identity.
        grouped = []
        for task in tasks:
            a, b, child, *_ = task
            structural = child and (child.type in _STRUCTURAL or contains_definition(child))
            if grouped and not structural and grouped[-1][2] is None:
                previous = grouped[-1]
                if len(data[previous[0] : b].decode()) <= chunk_chars:
                    grouped[-1] = (previous[0], b, None, scope, headers, parent)
                    continue
            grouped.append(task if structural else (a, b, None, scope, headers, parent))
        stack.extend(reversed(grouped))


def line_range(line_starts, start, end):
    return bisect_right(line_starts, start), bisect_right(line_starts, max(start, end - 1))
