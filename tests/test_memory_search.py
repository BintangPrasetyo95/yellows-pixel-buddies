"""Memory search work (temp/MEMORY_SEARCH_PLAN.md).

Phase A: error turns are collapsed when they repeat and never reach prompts or past-session search.
"""
from __future__ import annotations

import datetime
import json

import requests

import yellows_pixel_buddies as ypb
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
