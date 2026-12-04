"""pink/storage/index.py: the rebuildable FTS5 index over session files (plan Phase D)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading

import pytest

from pink.storage import index as I
from pink.storage import sessions as S

HEADER = {"session_id": "s", "started_at": "2026-10-01T09:00:00"}


def _msg(user: str, pink: str = "* Hmph.", ts: str = "2026-10-01T09:00:00", **extra) -> dict:
    m = {"timestamp": ts, "status": "ok", "user": user, "pink": pink}
    m.update(extra)
    return m


def _write_jsonl(path, *msgs):
    for m in msgs:
        S.append_message(path, m, header=HEADER)


def _found(mem, query: str) -> str:
    return mem.search_past_sessions(query)


@pytest.fixture
def sdir(mem):
    mem.sessions_dir.mkdir(parents=True, exist_ok=True)
    yield mem.sessions_dir
    mem.close_index()


# --- words ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("word,stem", [
    ("kittens", "kitten"), ("stories", "story"), ("adopted", "adopt"), ("coding", "cod"),
    ("memasak", "masak"), ("menulis", "tulis"), ("memukul", "pukul"), ("mengirim", "kirim"),
    ("dimakan", "makan"), ("adikku", "adik"), ("bukunya", "buku"), ("masakan", "masak"),
])
def test_variants_include_the_stem(word, stem):
    assert stem in I.variants(word)


def test_variants_leave_short_and_double_s_words_alone():
    assert I.variants("cat") == {"cat"}
    assert "clas" not in I.variants("class")


def test_query_words_drop_filler_in_both_languages():
    assert I.query_words("do you remember what my cat's name is?") == ["cat", "name"]
    assert I.query_words("kapan aku masak kemarin?") == ["masak"]
    assert I.query_words("tooth 36") == ["tooth", "36"]
    assert I.query_words("what did we talk about today?") == []


# --- sync -----------------------------------------------------------------------------------------------------

def test_appended_turns_are_found_after_the_next_sync(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("my cat is called Mochi"))
    assert "Mochi" in _found(mem, "Mochi")
    _write_jsonl(f, _msg("Mochi learned to open the fridge"))
    assert "fridge" in _found(mem, "fridge")
    turns = mem.index._connect().execute("SELECT count(*) FROM turns").fetchone()[0]
    assert turns == 2                                    # appended, not re-indexed twice


def test_half_written_line_waits_until_it_is_complete(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("first line about pancakes"))
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_msg("second line about waffles"))[:-5])        # crash mid-append
    assert "pancakes" in _found(mem, "pancakes")
    assert _found(mem, "waffles") == ""
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_msg("second line about waffles"))[-5:] + "\n")  # the rest arrives
    assert "waffles" in _found(mem, "waffles")


def test_deleted_session_file_is_purged(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("secret plan about the surprise party"))
    assert "surprise" in _found(mem, "surprise party")
    f.unlink()
    assert _found(mem, "surprise party") == ""
    conn = mem.index._connect()
    assert conn.execute("SELECT count(*) FROM turns").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM turns_fts WHERE turns_fts MATCH 'surprise'").fetchone()[0] == 0


def test_rewritten_jsonl_is_reindexed_whole(mem, sdir):
    """_scrub_saved_secrets_once and similar rewrites replace a file's content: old text must disappear."""
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("key is AIzaSyFAKEKEY123 for the weather app"), _msg("more about the weather app"))
    assert "AIzaSyFAKEKEY123" in _found(mem, "weather app")
    f.write_text(json.dumps(HEADER) + "\n" + json.dumps(_msg("key is [REDACTED]")) + "\n", encoding="utf-8")
    out = _found(mem, "key")
    assert "REDACTED" in out and "AIzaSyFAKEKEY123" not in out


def test_rewritten_json_is_reindexed(mem, sdir):
    f = sdir / "session_20261001_090000.json"
    f.write_text(json.dumps({"messages": [_msg("old note about tulips" + "x" * 50)]}), encoding="utf-8")
    assert "tulips" in _found(mem, "tulips")
    f.write_text(json.dumps({"messages": [_msg("new note about roses" + "y" * 80)]}), encoding="utf-8")
    os.utime(f, ns=(f.stat().st_atime_ns, f.stat().st_mtime_ns + 10_000_000))
    assert _found(mem, "tulips") == "" and "roses" in _found(mem, "roses")


def test_error_turns_are_never_indexed(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("[Runtime Exception]", "[ERROR] * KABOOM?! name 'force' is not defined", status="error"))
    assert _found(mem, "force KABOOM") == ""
    assert mem.index._connect().execute("SELECT count(*) FROM turns").fetchone()[0] == 0


def test_current_session_and_excluded_files_are_skipped(mem, sdir):
    other = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(other, _msg("lasagna recipe from grandma"))
    mem._append_session_message(_msg("lasagna again tonight"))                # the live session file
    out = _found(mem, "lasagna")
    assert "grandma" in out and "tonight" not in out
    assert mem.search_past_sessions("lasagna", exclude_filenames={other.name}) == ""


def test_sightings_are_searchable_by_what_was_seen(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("[Pink peeks at the screen]", "* Busy, busy.", had_screen=True, seen="Blender with donut.blend"))
    out = _found(mem, "did you see my donut?")
    assert "(Screen Sight): Blender with donut.blend" in out


def test_context_turn_is_included(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("I'm applying to the Tokyo office"), _msg("it's for the robotics team"))
    out = _found(mem, "robotics team")
    assert "(just before)" in out and "Tokyo" in out


def test_output_stays_within_the_budget(mem, sdir):
    for i in range(30):
        _write_jsonl(sdir / f"session_202610{i % 28 + 1:02d}_{i:06d}.jsonl",
                     _msg(f"zebra crossing story number {i} " + "blah " * 60, "* " + "mew " * 60))
    out = mem.search_past_sessions("zebra crossing", max_results=50)
    assert out and len(out) <= I.OUTPUT_BUDGET


# --- robustness -----------------------------------------------------------------------------------------------

def test_index_lives_in_the_memory_dir_and_is_gitignored(mem, sdir):
    _write_jsonl(sdir / "session_20261001_090000.jsonl", _msg("hello there"))
    _found(mem, "hello")
    assert mem.index.db_path == mem.memory_dir / "memory_index.sqlite3" and mem.index.db_path.exists()
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run(["git", "check-ignore", "-q", "memory/memory_index.sqlite3"], cwd=repo)
    assert r.returncode == 0


def test_corrupt_index_file_is_rebuilt(mem, sdir):
    _write_jsonl(sdir / "session_20261001_090000.jsonl", _msg("the giraffe is tall"))
    assert "giraffe" in _found(mem, "giraffe")
    mem.close_index()
    mem.index.db_path.write_bytes(b"this is not a database" * 100)
    for suffix in ("-wal", "-shm"):
        (mem.index.db_path.parent / (mem.index.db_path.name + suffix)).unlink(missing_ok=True)
    assert "giraffe" in _found(mem, "giraffe")


def test_schema_change_rebuilds(mem, sdir):
    _write_jsonl(sdir / "session_20261001_090000.jsonl", _msg("the giraffe is tall"))
    _found(mem, "giraffe")
    mem.close_index()
    conn = sqlite3.connect(mem.index.db_path)
    conn.execute(f"PRAGMA user_version={I.SCHEMA_VERSION + 1}")
    conn.execute("DROP TABLE files")
    conn.commit()
    conn.close()
    assert "giraffe" in _found(mem, "giraffe")


def test_rebuild_reindexes_everything(mem, sdir):
    _write_jsonl(sdir / "session_20261001_090000.jsonl", _msg("alpha"), _msg("beta gamma"))
    assert mem.index.rebuild() == 2


class _NoFts5Connection:
    """A real connection whose SQLite build 'lacks' FTS5, like a stripped DLL in a frozen build."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if "USING fts5" in sql:
            raise sqlite3.OperationalError("no such module: fts5")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_without_fts5_the_old_search_answers(mem, sdir, monkeypatch):
    real_connect = sqlite3.connect
    monkeypatch.setattr(I.sqlite3, "connect", lambda *a, **k: _NoFts5Connection(real_connect(*a, **k)))
    f = sdir / "session_20261001_090000.json"
    f.write_text(json.dumps({"messages": [_msg("pancake recipe please", "* Flour, eggs." + "x" * 120)]}),
                 encoding="utf-8")
    assert not mem.index.available
    assert "pancake recipe" in _found(mem, "pancake")
    assert "pancake recipe" in _found(mem, "pancake")      # and keeps answering (no retry storm)


def test_a_failing_index_falls_back_instead_of_raising(mem, sdir, monkeypatch):
    monkeypatch.setattr(I.MemoryIndex, "search", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    f = sdir / "session_20261001_090000.json"
    f.write_text(json.dumps({"messages": [_msg("pancake recipe please", "* Flour, eggs." + "x" * 120)]}),
                 encoding="utf-8")
    assert "pancake recipe" in _found(mem, "pancake")


def test_concurrent_searches_and_appends(mem, sdir):
    f = sdir / "session_20261001_090000.jsonl"
    _write_jsonl(f, _msg("seed turn about owls"))
    errors = []

    def searcher():
        try:
            for _ in range(20):
                mem.search_past_sessions("owls")
        except Exception as e:          # noqa: BLE001 - collected for the assert below
            errors.append(e)

    def writer():
        for i in range(40):
            _write_jsonl(f, _msg(f"owls fact {i}"))

    threads = [threading.Thread(target=searcher) for _ in range(3)] + [threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    mem.search_past_sessions("owls")
    assert mem.index._connect().execute("SELECT count(*) FROM turns").fetchone()[0] == 41


# --- implicit / question modes (Phase E) ---------------------------------------------------------------------

def _two_turn_corpus(sdir):
    _write_jsonl(sdir / "session_20261001_090000.jsonl",
                 _msg("my cat Mochi knocked the vase off the shelf", "* Mochi is a menace, mew."),
                 _msg("unrelated chatter about lunch"))


def test_implicit_search_never_waits_for_the_first_build(mem, sdir):
    _two_turn_corpus(sdir)
    assert not mem.index.ready
    assert mem.search_past_sessions("Mochi knocked the vase again", mode="implicit") == ""
    assert not mem.index.ready                           # it did not build the index either
    mem.index.sync()
    assert "vase" in mem.search_past_sessions("Mochi knocked the vase again", mode="implicit")


def test_implicit_search_does_not_block_while_the_index_is_busy(mem, sdir):
    _two_turn_corpus(sdir)
    mem.index.sync()
    held, release = threading.Event(), threading.Event()

    def hold_lock():
        with mem.index._lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold_lock)
    t.start()
    held.wait(5)
    try:
        import time
        start = time.monotonic()
        assert mem.search_past_sessions("Mochi knocked the vase again", mode="implicit") == ""
        assert time.monotonic() - start < 1.0
    finally:
        release.set()
        t.join()


def test_implicit_search_never_uses_the_fallback(mem, sdir, monkeypatch):
    real_connect = sqlite3.connect
    monkeypatch.setattr(I.sqlite3, "connect", lambda *a, **k: _NoFts5Connection(real_connect(*a, **k)))
    f = sdir / "session_20261001_090000.json"
    f.write_text(json.dumps({"messages": [_msg("pancake recipe please", "* Flour, eggs." + "x" * 120)]}),
                 encoding="utf-8")
    assert mem.search_past_sessions("pancake recipe tonight", mode="implicit") == ""
    assert "pancake recipe" in mem.search_past_sessions("pancake recipe")        # explicit still falls back


def test_implicit_needs_two_matched_words_question_needs_one(mem, sdir):
    _two_turn_corpus(sdir)
    mem.index.sync()
    assert mem.search_past_sessions("Mochi is asleep", mode="implicit") == ""     # one shared word only
    assert "vase" in mem.search_past_sessions("how is Mochi?", mode="question")
    assert "vase" in mem.search_past_sessions("Mochi broke the vase", mode="implicit")


def test_implicit_skips_music_and_event_turns(mem, sdir):
    _write_jsonl(sdir / "session_20261001_090000.jsonl",
                 _msg("[Music played: Mili - Rubber Human]", "* Mili again?"))
    mem.index.sync()
    assert mem.search_past_sessions("Mili Rubber Human is stuck in my head", mode="implicit") == ""
    assert "Rubber Human" in mem.search_past_sessions("Mili Rubber Human")


def test_implicit_output_is_smaller_and_says_mention_only_if_it_fits(mem, sdir):
    for i in range(3):                     # rare words: in at most max(3, 0.5%) turns
        _write_jsonl(sdir / f"session_202610{i + 1:02d}_090000.jsonl",
                     _msg(f"zebra crossing incident {i} " + "words " * 50, "* " + "mew " * 50))
    for i in range(20):                    # filler, so the corpus isn't only the three hits
        _write_jsonl(sdir / f"session_202609{i + 1:02d}_090000.jsonl", _msg(f"filler chat {i}"))
    mem.index.sync()
    out = mem.search_past_sessions("another zebra crossing incident", mode="implicit")
    assert out.startswith(I.IMPLICIT_HEADER)
    assert len(out) <= I.IMPLICIT_OUTPUT_BUDGET
    assert sum(1 for line in out.splitlines() if line.startswith("- ")) <= I.IMPLICIT_MAX_RESULTS
