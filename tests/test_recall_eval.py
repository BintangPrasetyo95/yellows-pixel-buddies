"""Past-session search on the synthetic recall eval (tests/recall_eval.py, plan Phases C-D).

Phase C recorded the old regex search's misses as strict xfails ("RECALL <category>"). The Phase D index fixes
all of them, so every keyword-reachable case must pass now. ``python -m tests.recall_eval`` prints old vs new.
Cases a keyword index can't reach (cross-language, paraphrase) stay non-strict xfails: not a Phase D target.
"""
from __future__ import annotations

import pytest

import yellows_pixel_buddies as ypb
from pink.storage.manager import MemoryManager
from tests import recall_eval as R

# Cases the old regex search missed; kept to show the fallback still has them (see test_legacy_baseline).
OLD_SEARCH_MISSES = {"exam_id", "old_session", "detail_truncated", "common_word", "plural", "id_affix", "sighting",
                     "no_beach", "music_night", "adopt_pets", "masakan"}


@pytest.fixture(scope="module")
def corpus_mem(tmp_path_factory):
    mem = MemoryManager(tmp_path_factory.mktemp("recall"))
    R.build_corpus(mem.sessions_dir)
    yield mem
    mem.close_index()


def _params():
    for c in R.CASES:
        marks = []
        if c.category in R.KEYWORD_LIMIT:
            marks.append(pytest.mark.xfail(strict=False, reason=f"RECALL {c.category}: beyond keyword search"))
        yield pytest.param(c, id=c.id, marks=marks)


@pytest.mark.parametrize("case", list(_params()))
def test_past_session_search_recall(corpus_mem, case):
    out = corpus_mem.search_past_sessions(case.query)
    assert R.grade(case, out), f"{case.query!r} -> {out!r}"


def test_legacy_baseline_is_what_phase_c_recorded(corpus_mem):
    """The fallback (no FTS5) is still the old search: same misses as the Phase C baseline."""
    exclude = {corpus_mem.session_file.name}
    misses = {c.id for c in R.CASES if c.category not in R.KEYWORD_LIMIT
              and not R.grade(c, corpus_mem._search_past_sessions_legacy(c.query, exclude))}
    assert misses == OLD_SEARCH_MISSES


def test_corpus_is_big_enough_to_hit_the_file_cap(corpus_mem):
    assert len(list(corpus_mem.sessions_dir.iterdir())) > 200


@pytest.mark.xfail(strict=True, reason="RECALL no_cue: the _PAST_CUES gate skips questions without a past cue")
def test_gate_runs_search_for_implicit_callbacks():
    assert ypb.wants_past_session_search("how's that shader thing going")
