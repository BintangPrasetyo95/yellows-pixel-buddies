"""Memory search work (temp/MEMORY_SEARCH_PLAN.md).

Phase A: error turns are collapsed when they repeat and never reach prompts or past-session search.
Phase B: a full fact store is reported honestly, and the shop can't bypass MAX_FACTS.
"""
from __future__ import annotations

import datetime
import json
import types

import pytest
import requests

import yellows_pixel_buddies as ypb
from pink.storage import actions as A
from pink.storage import manager as M
from pink.storage import sessions as S


def _session_lines(mem) -> list[dict]:
    return S.load_session(mem.session_file)["messages"] if mem.session_file.exists() else []


# =====================================================================================
# Phase A - error noise
# =====================================================================================

def test_is_error_turn():
    assert S.is_error_turn({"status": "error"})
    assert not S.is_error_turn({"status": "ok"})
    assert not S.is_error_turn({})
    assert not S.is_error_turn("not a dict")


def test_error_loop_is_recorded_once(mem):
    for _ in range(500):                                    # a failing timer tick, like 2026-10-23
        mem.record_error("[Runtime Exception]", "name 'force' is not defined", spoken_text="* KABOOM?!")
    assert len(_session_lines(mem)) == 1
    assert len(mem.history) == 1


def test_different_errors_are_each_recorded(mem):
    mem.record_error("[Runtime Exception]", "boom A")
    mem.record_error("[Runtime Exception]", "boom B")
    mem.record_error("hello", "boom A")                    # same error, different trigger text
    assert len(_session_lines(mem)) == 3


def test_same_error_is_recorded_again_after_the_window(mem, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(M.time, "monotonic", lambda: clock[0])
    mem.record_error("[Runtime Exception]", "boom")
    clock[0] += M.ERROR_DEDUP_WINDOW_S - 1
    mem.record_error("[Runtime Exception]", "boom")
    clock[0] += 2
    mem.record_error("[Runtime Exception]", "boom")
    assert len(_session_lines(mem)) == 2


def _write_today_session(mem, messages: list[dict], name_suffix: str = "090000") -> None:
    today = datetime.date.today().strftime("%Y%m%d")
    f = mem.sessions_dir / f"session_{today}_{name_suffix}.jsonl"
    for m in messages:
        S.append_message(f, m, header={"session_id": "s", "started_at": "t"})


def _turn(user: str, pink: str, status: str = "ok") -> dict:
    t = {"timestamp": datetime.datetime.now().isoformat(), "status": status, "user": user, "pink": pink}
    if status == "error":
        t["error"] = pink
    return t


def test_recent_overview_skips_error_turns(mem):
    msgs = [_turn("my cat is called Mochi", "* What a ridiculous name, mew!")]
    msgs += [_turn("[Runtime Exception]", "[ERROR] * KABOOM?! Internal error", "error") for _ in range(20)]
    _write_today_session(mem, msgs)
    overview, files = mem.get_recent_sessions_overview()
    assert "Mochi" in overview
    assert "KABOOM" not in overview and "[ERROR]" not in overview
    assert "1 turns" in overview                            # the count ignores error turns too
    assert len(files) == 1


def test_recent_overview_drops_a_session_that_is_only_errors(mem):
    _write_today_session(mem, [_turn("[Runtime Exception]", "[ERROR] * KABOOM?! " + "x" * 200, "error")])
    overview, files = mem.get_recent_sessions_overview()
    assert overview == "" and files == set()


def test_past_search_skips_error_turns(mem):
    f = mem.sessions_dir / "session_20261001_090000.json"
    f.write_text(json.dumps({"messages": [
        _turn("pancake recipe please", "* Fine. Flour, eggs, milk." + "x" * 120),
        _turn("pancake again", "[ERROR] * KABOOM?! pancake overflow", "error"),
    ]}), encoding="utf-8")
    found = mem.search_past_sessions("pancake", max_results=10)
    assert "pancake recipe" in found
    assert "KABOOM" not in found and "pancake again" not in found


def test_worker_never_replays_error_turns_to_gemini(qapp, monkeypatch):
    sent = []

    def post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        raise requests.exceptions.ConnectionError("offline")

    monkeypatch.setattr(ypb.requests, "post", post)
    history = [
        _turn("hi pink", "* Hmph. Hello."),
        _turn("[Runtime Exception]", "[ERROR] * KABOOM?! Internal error", "error"),
        _turn("what's up", "* Nothing, minion."),
    ]
    th = ypb.GeminiWorkerThread(api_key="k", user_prompt="hello", system_instruction="sys", history=history)
    th.run()
    assert sent
    payload = repr(sent[0]["contents"])
    assert "hi pink" in payload and "what's up" in payload
    assert "KABOOM" not in payload and "Runtime Exception" not in payload


# =====================================================================================
# Phase B - fact cap honesty
# =====================================================================================

def _fill_facts(mem, n: int = M.MAX_FACTS) -> None:
    for i in range(n):
        assert mem.add_fact_status(f"fact number {i}") == M.FACT_ADDED


def _notes(mem) -> list[str]:
    return json.loads(mem.facts_path.read_text(encoding="utf-8"))["notes"]


def test_add_fact_status_tells_the_cases_apart(mem):
    assert mem.add_fact_status("likes tea") == M.FACT_ADDED
    assert mem.add_fact_status("  LIKES TEA ") == M.FACT_DUPLICATE
    assert mem.add_fact_status("   ") == M.FACT_EMPTY
    _fill_facts(mem, M.MAX_FACTS - 1)
    assert mem.add_fact_status("one too many") == M.FACT_FULL
    assert len(_notes(mem)) == M.MAX_FACTS


def test_add_fact_status_reports_a_corrupt_store(mem):
    mem.facts_path.write_text('{"notes": ["a"', encoding="utf-8")       # cut off mid-write
    assert mem.add_fact_status("likes tea") == M.FACT_ERROR
    assert mem.facts_path.read_text(encoding="utf-8") == '{"notes": ["a"'  # never overwritten


def test_add_fact_bool_is_unchanged(mem):
    assert mem.add_fact("likes tea") is True
    assert mem.add_fact("likes tea") is False


def _fact_cmd(mem, text: str) -> str:
    said = []
    fake = types.SimpleNamespace(_memory=mem, _say=lambda msg, **kw: said.append(msg))
    assert ypb.YellowsPixelBuddies._cmd_fact(fake, text, text.lower()) is True
    return said[-1]


def test_fact_command_says_full_not_duplicate(mem):
    assert "Stored" in _fact_cmd(mem, "/fact I like tea")
    assert "already knew" in _fact_cmd(mem, "/fact I like tea")
    _fill_facts(mem, M.MAX_FACTS - 1)
    reply = _fact_cmd(mem, "/fact I own a cat")
    assert "FULL" in reply and "already knew" not in reply


def test_ai_fact_tag_on_a_full_store_adds_one_note(mem):
    _fill_facts(mem)
    acts = A.parse_memory_tags("* sure [add_fact: owns a cat] [add_fact: likes jazz]")
    notes = A.apply_memory_actions(mem, acts, A.MemoryPolicy.FULL)
    assert len([n for n in notes if "full" in n]) == 1
    assert len(_notes(mem)) == M.MAX_FACTS


def test_ai_fact_tag_still_records_visual_source(mem):
    A.apply_memory_actions(mem, A.parse_memory_tags("[add_fact: uses a dark theme]"), A.MemoryPolicy.ADDITIVE)
    data = json.loads(mem.facts_path.read_text(encoding="utf-8"))
    assert data["note_sources"] == {"uses a dark theme": "visual"}


@pytest.fixture
def shop(qapp, mem):
    import shop_window
    w = shop_window.DeltaruneShopWindow(pet_ref=None, memory=mem, font_family="Arial")
    yield w
    w.hide()
    w.close()


def _submit_fact(shop, text: str) -> str:
    shop._input_mode = "fact_note"
    shop._ai_input.setText(text)
    shop._on_input_submitted()
    return shop._dialogue_text


def test_shop_cannot_bypass_the_fact_cap(shop, mem):
    _fill_facts(mem)
    reply = _submit_fact(shop, "sneaky extra fact")
    assert "full" in reply and "Inscribed" not in reply
    assert len(_notes(mem)) == M.MAX_FACTS
    assert "sneaky extra fact" not in _notes(mem)


def test_shop_reports_duplicates_and_saves_new_facts(shop, mem):
    assert "Inscribed" in _submit_fact(shop, "likes tea")
    assert "already" in _submit_fact(shop, "Likes Tea")
    assert _notes(mem) == ["likes tea"]


def test_shop_without_memory_manager_still_enforces_the_cap(shop, mem, monkeypatch):
    import shop_window
    _fill_facts(mem)
    monkeypatch.setattr(shop_window, "FACTS_PATH", mem.facts_path)   # this test's own store, not the shared one
    shop._memory = None                                   # standalone fallback writes the file itself
    assert shop._save_facts(new_note="one more") == "full"
    assert len(_notes(mem)) == M.MAX_FACTS


# =====================================================================================
# Test isolation: the shop never touches <repo>/memory
# =====================================================================================

def test_shop_fallback_paths_follow_pink_data_dir():
    import os
    from pathlib import Path

    import shop_window
    data_dir = Path(os.environ["PINK_DATA_DIR"]).resolve()
    repo_memory = (Path(shop_window.__file__).resolve().parent / "memory").resolve()
    for p in (shop_window.WALLET_PATH, shop_window.FACTS_PATH, shop_window.GOALS_PATH):
        assert p.resolve().is_relative_to(data_dir), p
        assert not p.resolve().is_relative_to(repo_memory), p


def test_shop_with_memory_uses_only_its_facts_file(shop, mem, monkeypatch, tmp_path):
    import shop_window
    decoy = tmp_path / "decoy" / "facts.json"           # stands in for <repo>/memory/facts.json
    decoy.parent.mkdir()
    decoy.write_text('{"user_name": "Real", "notes": ["real private fact"]}', encoding="utf-8")
    monkeypatch.setattr(shop_window, "FACTS_PATH", decoy)
    mem.facts_path.unlink(missing_ok=True)               # the trap: memory's file doesn't exist (yet)
    assert shop._get_facts_file_path() == mem.facts_path
    assert shop._get_fact_notes() == []                  # never reads the decoy
    _submit_fact(shop, "likes tea")
    assert _notes(mem) == ["likes tea"]
    assert "real private fact" in decoy.read_text(encoding="utf-8")
    assert "likes tea" not in decoy.read_text(encoding="utf-8")
