"""Past-session search on the synthetic recall eval (tests/recall_eval.py, plan Phases C-E).

Phase C recorded the old regex search's misses as strict xfails ("RECALL <category>"). The Phase D index fixes
all of them; Phase E routes every typed/spoken message (past_search_mode) so questions without a past cue and
ordinary messages reach it too. ``python -m tests.recall_eval`` prints old vs new and the end-to-end line.
Cases a keyword index can't reach (cross-language, paraphrase) stay non-strict xfails.
"""
from __future__ import annotations

import pytest

import yellows_pixel_buddies as ypb
from pink.storage.manager import MemoryManager
from takeover_gate import TurnOrigin
from tests import recall_eval as R

# Questions the old regex search missed; kept to show the fallback still has them (see test_legacy_baseline).
OLD_SEARCH_MISSES = {"exam_id", "old_session", "detail_truncated", "common_word", "plural", "id_affix", "sighting",
                     "no_beach", "music_night", "adopt_pets", "masakan"}


@pytest.fixture(scope="module")
def corpus_mem(tmp_path_factory):
    mem = MemoryManager(tmp_path_factory.mktemp("recall"))
    R.build_corpus(mem.sessions_dir)
    mem.index.sync()                     # implicit searches never wait for the first build
    yield mem
    mem.close_index()


def _params(implicit: bool):
    for c in R.CASES:
        if c.implicit != implicit:
            continue
        marks = []
        if c.category in R.KEYWORD_LIMIT:
            marks.append(pytest.mark.xfail(strict=False, reason=f"RECALL {c.category}: beyond keyword search"))
        yield pytest.param(c, id=c.id, marks=marks)


@pytest.mark.parametrize("case", list(_params(implicit=False)))
def test_past_session_search_recall(corpus_mem, case):
    out = corpus_mem.search_past_sessions(case.query)
    assert R.grade(case, out), f"{case.query!r} -> {out!r}"


@pytest.mark.parametrize("case", list(_params(implicit=True)))
def test_implicit_search_on_ordinary_messages(corpus_mem, case):
    out = corpus_mem.search_past_sessions(case.query, mode="implicit")
    assert R.grade(case, out), f"{case.query!r} -> {out!r}"
    if out:
        assert "only if it genuinely fits" in out          # Pink is told not to force a callback


def test_typed_questions_end_to_end(corpus_mem):
    """Through the app's routing (explicit / question / implicit), every keyword-reachable question is answered."""
    res = [r for r in R.end_to_end(corpus_mem, ypb.past_search_mode, TurnOrigin.TYPED)
           if r.case.category not in R.KEYWORD_LIMIT]
    assert [r.case.id for r in res if not r.found] == []


def test_legacy_baseline_is_what_phase_c_recorded(corpus_mem):
    """The fallback (no FTS5) is still the old search: same misses as the Phase C baseline."""
    exclude = {corpus_mem.session_file.name}
    misses = {c.id for c in R.CASES if c.category not in R.KEYWORD_LIMIT and not c.implicit
              and not R.grade(c, corpus_mem._search_past_sessions_legacy(c.query, exclude))}
    assert misses == OLD_SEARCH_MISSES


def test_corpus_is_big_enough_to_hit_the_file_cap(corpus_mem):
    assert len(list(corpus_mem.sessions_dir.iterdir())) > 200


# --- routing ------------------------------------------------------------------------------------------------------

USER_WORDS = {TurnOrigin.TYPED, TurnOrigin.VOICE}


@pytest.mark.parametrize("origin", list(TurnOrigin), ids=lambda o: o.value)
def test_only_the_users_own_words_get_implicit_search(origin):
    """Every origin, so a newly added one defaults to no implicit search until someone decides otherwise."""
    expected = "implicit" if origin in USER_WORDS else None
    assert ypb.past_search_mode("Mochi bit me again lol", origin) == expected
    assert ypb.past_search_mode("how's that shader thing going", origin) == ("question" if origin in USER_WORDS
                                                                               else None)


@pytest.mark.parametrize("origin", list(TurnOrigin), ids=lambda o: o.value)
def test_questions_about_the_past_are_explicit_from_any_origin(origin):
    assert ypb.past_search_mode("do you remember my cat's name?", origin) == "explicit"
    assert ypb.past_search_mode("kemarin kita ngomongin apa?", origin) == "explicit"


@pytest.mark.parametrize("text", ["/search mochi", "[User dropped an image: 'a.png'] What do you think?", "  /fact x"])
def test_commands_and_app_prompts_never_search_implicitly(text):
    assert ypb.past_search_mode(text, TurnOrigin.TYPED) is None


@pytest.mark.parametrize("text,expected", [
    ("what was wrong with my shader?", True), ("kapan aku masak", True), ("Is it raining", True),
    ("the shader broke", False), ("ugh, again!", False), ("aku capek", False),
])
def test_is_question(text, expected):
    assert ypb.is_question(text) is expected
