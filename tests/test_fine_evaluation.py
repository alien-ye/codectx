"""Regression checks for benchmark validity, without model or tokenizer downloads."""

import sqlite3

import pytest

from bench.fine_evaluate import context_metrics, exact_pack, target_spans
from bench.fine_metrics import (
    TokenMeter,
    claim_coverage,
    geometry,
    line_spans,
    ranking_metrics,
    supplied_lines,
)


def span(file, start, end):
    return {"file": file, "start": start, "end": end}


@pytest.fixture
def meter():
    tiktoken = pytest.importorskip("tiktoken")
    result = TokenMeter.__new__(TokenMeter)
    # Byte tokens make expected Unicode evidence counts exact and need no cache.
    result.encoding = tiktoken.Encoding(
        name="test-bytes",
        pat_str=r"[\s\S]",
        mergeable_ranks={bytes([n]): n for n in range(256)},
        special_tokens={},
    )
    result.name = "test-bytes"
    return result


def test_containment_does_not_award_whole_file_localization():
    gold = [span("a.py", 10, 20)]
    chunks = [span("a.py", 1, 100), span("b.py", 10, 12), span("a.py", 11, 12)]
    result = ranking_metrics(gold, chunks)
    assert result["file_rank"] == 1
    assert result["File R@10"] == 1
    assert result["contained_rank"] == 3
    assert result["overlap_rank"] == 1
    assert result["MRR@10"] == pytest.approx(1 / 3)
    assert result["R@1"] == 0
    assert result["R@5"] == 1
    assert result["span@1"] == {"coverage": 1, "iou": 0.11}
    assert ranking_metrics(gold, [span("b.py", 10, 20)])["MRR@10"] == 0


def test_geometry_unions_duplicates_and_counts_distractor_files():
    result = geometry([span("a", 1, 4)], [span("a", 1, 2), span("a", 2, 3), span("b", 1, 2)])
    assert result == {"coverage": 0.75, "iou": 0.5}


def test_source_verification_excludes_skeletons_and_unseen_lines():
    source = lambda _: ["    def f():", "        return 42", "        unseen()"]  # noqa: E731
    text = (
        "## a.py:1-3  A.f\nContext (a.py)\nline 1: def f():\n```\n"
        "def f():\n        return 42\n```\n\n"
        "## A.g  (method)  a.py:3\nsignature: unseen()\n[via callee, qualified]\n"
    )
    assert line_spans(supplied_lines(text, source)) == [span("a.py", 1, 2)]
    forged = "## a.py:1-3\n```\nnot_the_source\n        unseen()\n```\n"
    assert supplied_lines(forged, source) == []


def test_duplicate_evidence_is_noise_and_unicode_offsets_are_bytes(meter):
    text = "# 中文\n## a.py:1-1\n```\n值 = 42\n```\n\n"
    source = lambda _: ["值 = 42"]  # noqa: E731
    gold = [span("a.py", 1, 1)]
    once = meter.evidence(text, supplied_lines(text, source), gold)
    twice = meter.evidence(text + text, supplied_lines(text + text, source), gold)
    assert once["evidence_tokens"] == len("值 = 42\n".encode())
    assert twice["evidence_tokens"] == once["evidence_tokens"]
    assert twice["context_precision"] == once["context_precision"] / 2
    unanswerable = context_metrics(text, [], source, meter, 100)
    assert unanswerable["target_hit"] is None
    assert unanswerable["target_complete"] is None
    assert unanswerable["context_precision"] is None
    assert unanswerable["iou"] is None


def test_true_budget_counts_framing_skips_big_blocks_and_tries_later(meter):
    blocks = [
        (span("a", 1, 1), "x" * 100, None),
        (span("b", 1, 1), "值", (span("b", 1, 3), "y" * 100)),
        (span("b", 1, 1), "duplicate", None),
        (span("c", 1, 1), "z", None),
    ]
    assert exact_pack(blocks, 6, meter, "#\n") == "#\n值z"
    assert meter.count(exact_pack(blocks, 6, meter, "#\n")) == 6


def test_claim_modes_and_empty_gold():
    case = {
        "essential_claims": [
            {"id": "all", "evidence": [span("a", 1, 2), span("b", 1, 2)]},
            {"id": "any", "evidence_mode": "any", "evidence": [span("a", 1, 2), span("b", 1, 2)]},
        ]
    }
    result = claim_coverage(case, [span("a", 1, 2)])
    assert result["claim_recall"] == 0.5
    assert result["all_required_evidence"] is False
    assert claim_coverage({"essential_claims": []}, [])["all_required_evidence"] is None


def test_gold_requires_file_name_and_line_without_first_match_guess():
    with sqlite3.connect(":memory:") as db:
        db.executescript(
            "CREATE TABLE files(id,path); "
            "CREATE TABLE symbols(file_id,name,start_line,end_line,parse_ok); "
            "INSERT INTO files VALUES(1,'a'); "
            "INSERT INTO symbols VALUES(1,'F',2,10,1),(1,'F',20,30,1);"
        )
        query = {"file": "a", "name": "F", "line": 20}
        assert target_spans(db, query) == [span("a", 20, 30)]
        assert target_spans(db, {**query, "line": 21}) == [span("a", 20, 30)]
        with pytest.raises(ValueError, match="uniquely"):
            target_spans(db, {**query, "line": 31})
