"""Baseline of today's past-session search on the synthetic recall eval (tests/recall_eval.py, plan Phase C).

Every case today's search misses is ``xfail(strict=True, reason="RECALL <category>")``. When the Phase D index
makes one pass, the suite fails until its marker is removed, so improvements are recorded case by case.
Cases a keyword index can't reach (cross-language, paraphrase) are non-strict xfails: not a Phase D target.
"""
from __future__ import annotations

import pytest

import yellows_pixel_buddies as ypb
from pink.storage.manager import MemoryManager
from tests import recall_eval as R

# Cases the current regex search misses (verified, see the report: python -m tests.recall_eval)
BASELINE_MISSES = {"exam_id", "old_session", "detail_truncated", "common_word", "plural", "id_affix", "sighting",
                   "no_beach"}


@pytest.fixture(scope="module")
def corpus_mem(tmp_path_factory):
    mem = MemoryManager(tmp_path_factory.mktemp("recall"))
    R.build_corpus(mem.sessions_dir)
    return mem


def _params():
    for c in R.CASES:
        marks = []
        if c.category in R.KEYWORD_LIMIT:
            marks.append(pytest.mark.xfail(strict=False, reason=f"RECALL {c.category}: beyond keyword search"))
        elif c.id in BASELINE_MISSES:
            marks.append(pytest.mark.xfail(strict=True, reason=f"RECALL {c.category}"))
        yield pytest.param(c, id=c.id, marks=marks)


@pytest.mark.parametrize("case", list(_params()))
def test_past_session_search_recall(corpus_mem, case):
    out = corpus_mem.search_past_sessions(case.query)
    assert R.grade(case, out), f"{case.query!r} -> {out!r}"


def test_corpus_is_big_enough_to_hit_the_file_cap(corpus_mem):
    assert len(list(corpus_mem.sessions_dir.iterdir())) > 200


@pytest.mark.xfail(strict=True, reason="RECALL no_cue: the _PAST_CUES gate skips questions without a past cue")
def test_gate_runs_search_for_implicit_callbacks():
    assert ypb.wants_past_session_search("how's that shader thing going")
