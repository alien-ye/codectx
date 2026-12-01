"""Line geometry and exact-token accounting, independent of retrieval rankings."""

import re


def coordinates(spans):
    return {(s["file"], n) for s in spans for n in range(s["start"], s["end"] + 1)}


def geometry(gold, provided):
    target, found = coordinates(gold), coordinates(provided)
    intersection = len(target & found)
    return {
        "coverage": intersection / len(target) if target else None,
        "iou": intersection / len(target | found) if target else None,
    }


def file_ranking(gold, chunks):
    files = list(dict.fromkeys(c["file"] for c in chunks))
    gold_files = {g["file"] for g in gold}
    rank = next((i for i, file in enumerate(files, 1) if file in gold_files), 0)
    return {
        "file_rank": rank,
        "File R@10": int(0 < rank <= 10),
        "File MRR@10": 1 / rank if 0 < rank <= 10 else 0,
    }


def ranking_metrics(gold, chunks, cutoffs=(1, 5, 10)):
    # Containment excludes an entire file that merely contains a tiny target.
    def contained(chunk):
        return any(
            chunk["file"] == g["file"] and g["start"] <= chunk["start"] and chunk["end"] <= g["end"]
            for g in gold
        )

    rank = next((i for i, c in enumerate(chunks, 1) if contained(c)), 0)
    overlap = next((i for i, c in enumerate(chunks, 1) if coordinates([c]) & coordinates(gold)), 0)
    return {
        **file_ranking(gold, chunks),
        "contained_rank": rank,
        "overlap_rank": overlap,
        "MRR@10": 1 / rank if 0 < rank <= 10 else 0,
        **{f"R@{k}": int(0 < rank <= k) for k in cutoffs},
        **{f"span@{k}": geometry(gold, chunks[:k]) for k in cutoffs},
    }


# Recognize only headings emitted by Passage.render and symbol context rendering.
_PASSAGE = re.compile(r"^## (.+):(\d+)-(\d+)(?:  .*)?$")
_SYMBOL = re.compile(r"^## .*  \(\w+\)  (.+):(\d+)$")


def supplied_lines(text, source):
    """Return verified code-line occurrences and character offsets; skeletons earn no credit.

    Match each code line against the frozen source, so header ranges and truncation
    notices cannot claim unseen lines. Used for both production and baseline packs.
    """
    result = []
    file, number, active, fenced = None, 0, False, False
    offset = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        match = _PASSAGE.match(line) or _SYMBOL.match(line)
        if not fenced and match:
            file, number = match[1], int(match[2])
            active = True
        elif active and line == "```" and not fenced:
            fenced = True
        elif fenced:
            lines = source(file)
            if 1 <= number <= len(lines) and (
                line == lines[number - 1] or line == lines[number - 1].lstrip()
            ):
                result.append((file, number, offset, offset + len(raw)))
                number += 1
            elif line == "```":
                fenced, active = False, False
            else:
                # A truncated or altered line is never attributed to source.
                fenced, active = False, False
        offset += len(raw)
    return result


def line_spans(occurrences):
    spans = []
    for file, number in sorted({(f, n) for f, n, *_ in occurrences}):
        if spans and spans[-1]["file"] == file and spans[-1]["end"] + 1 == number:
            spans[-1]["end"] = number
        else:
            spans.append({"file": file, "start": number, "end": number})
    return spans


class TokenMeter:
    def __init__(self, encoding="cl100k_base"):
        import tiktoken

        self.encoding = tiktoken.get_encoding(encoding)
        self.name = encoding

    def encode(self, text):
        return self.encoding.encode(text, disallowed_special=())

    def count(self, text):
        return len(self.encode(text))

    def evidence(self, text, occurrences, gold):
        """Credit each BPE token intersecting unique gold source bytes at most once.

        Framing, metadata, and repeated source occurrences remain in the denominator.
        Tokens crossing an evidence boundary receive one token of credit; this explicit
        boundary convention avoids adding non-additive per-line token counts.
        """
        target = coordinates(gold)
        byte_offsets = [0]
        for char in text:
            byte_offsets.append(byte_offsets[-1] + len(char.encode()))
        seen, ranges = set(), []
        for file, number, start, end in occurrences:
            key = file, number
            if key in target and key not in seen:
                seen.add(key)
                ranges.append((byte_offsets[start], byte_offsets[end]))
        ranges.sort()
        tokens = self.encode(text)
        cursor, selected, pos = 0, 0, 0
        for token in tokens:
            end = cursor + len(self.encoding.decode_single_token_bytes(token))
            while pos < len(ranges) and ranges[pos][1] <= cursor:
                pos += 1
            if pos < len(ranges) and ranges[pos][0] < end:
                selected += 1
            cursor = end
        return {
            "actual_tokens": len(tokens),
            "evidence_tokens": selected,
            "context_precision": selected / len(tokens) if tokens else 0,
        }


def claim_coverage(case, spans):
    present = coordinates(spans)
    claims = []
    for claim in case["essential_claims"]:
        checks = [coordinates([s]) <= present for s in claim["evidence"]]
        available = any(checks) if claim.get("evidence_mode") == "any" else all(checks)
        claims.append({"id": claim["id"], "available": available})
    return {
        "claims": claims,
        "all_required_evidence": all(c["available"] for c in claims) if claims else None,
        "claim_recall": sum(c["available"] for c in claims) / len(claims) if claims else None,
    }
