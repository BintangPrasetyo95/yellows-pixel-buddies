"""Recall eval for past-session search (temp/MEMORY_SEARCH_PLAN.md, Phase C).

A synthetic memory corpus (no real user data) plus questions with known answers. ``evaluate(search_fn)`` runs every
case against any search function with the signature of ``MemoryManager.search_past_sessions`` (query -> str), so
the Phase D index can be scored on exactly the same cases as today's regex search.

    python -m tests.recall_eval            # print the report for the current search

Each case records:
* found   - every ``expect`` substring is in the search output (or the output is empty, for ``expect_none`` cases)
* gated   - whether ``wants_past_session_search`` would even run the search for this question today

Categories marked ``KEYWORD_LIMIT`` are out of reach for any keyword index (FTS5 included): they need bilingual
tags, embeddings or a model rephrasing the query. They are here so the report shows that gap honestly.
"""
from __future__ import annotations

import datetime
import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

KEYWORD_LIMIT = {"cross_language", "semantic"}


# ---------------------------------------------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------------------------------------------

def _turn(ts: datetime.datetime, user: str, pink: str, **extra) -> dict:
    t = {"timestamp": ts.isoformat(), "status": "ok", "user": user, "pink": pink, "anim": "laughing",
         "had_screen": False}
    t.update(extra)
    return t


# Everyday banter. Deliberately full of the words people use all the time ("code", "work", "need", "aku", ...), so
# a query that shares one common word with a target competes with many newer, irrelevant turns.
_NOISE_EN = [
    ("ugh I have so much work today", "* Then stop talking to me and do it, minion!"),
    ("can you help me with my code", "* Your code? Hmph. Show me, I suppose."),
    ("I need coffee", "* You need sleep, dummy."),
    ("this code is so messy", "* Like your desk. Mew."),
    ("back to work I guess", "* Finally. Go!"),
    ("lol", "* Don't 'lol' me."),
    ("what should I eat for lunch", "* Something that isn't instant noodles for once."),
    ("I need to finish this before the meeting", "* Then why are you here?!"),
    ("writing more code today", "* Try not to break anything."),
    ("good morning pink", "* Morning. You look terrible."),
]
_NOISE_ID = [
    ("aku capek banget hari ini", "* Hmph, istirahat sana, minion."),
    ("aku lagi ngoding nih", "* Jangan bikin bug lagi ya!"),
    ("pink lagi ngapain", "* Mengawasimu, tentu saja."),
    ("aku bosen", "* Kerjakan tugasmu, dong!"),
]
_PEEK_PINK = ["* Still at it? Impressive. Not.", "* So many tabs... are you even reading them?",
              "* Typing so fast. Are you thinking at all?"]
_PEEK_SEEN = ["a browser with many tabs", "a spreadsheet", "a chat window", "a music player"]


@dataclass
class _Session:
    start: datetime.datetime
    turns: list[dict] = field(default_factory=list)


def _targets() -> dict[str, _Session]:
    """The sessions the questions are about. Keys are only labels."""
    d = datetime.datetime
    s: dict[str, _Session] = {}

    def add(key: str, when: datetime.datetime, *turns: tuple) -> None:
        sess = _Session(when)
        for i, t in enumerate(turns):
            user, pink, *extra = t
            sess.turns.append(_turn(when + datetime.timedelta(minutes=i), user, pink, **(extra[0] if extra else {})))
        s[key] = sess

    add("band", d(2026, 9, 1, 20, 0), ("my favourite band is Mili, I listen to them every night",
                                       "* Mili? Hmph. Acceptable taste, for once."))
    add("cat", d(2026, 10, 2, 19, 0), ("my cat is called Mochi and she bites everyone",
                                       "* Mochi sounds like a tyrant. I approve, mew."))
    add("shader", d(2026, 10, 5, 22, 0), ("the shader in my Unity project keeps rendering magenta",
                                          "* Magenta means a missing material, dummy! Check the URP pipeline asset."))
    add("exam", d(2026, 10, 8, 21, 0), ("besok aku ujian kalkulus, deg-degan banget",
                                        "* Hmph, ujian kalkulus? Kamu pasti bisa, minion!"))
    add("nre", d(2026, 10, 12, 15, 0), ("I finally fixed the NullReferenceException in PlayerController.cs",
                                        "* About time. That bug lived longer than my patience."))
    add("dentist", d(2026, 10, 15, 11, 0), (
        "so today at the dentist they told me a lot of things but the important part is that I need a "
        "root canal on tooth 36 next friday",
        "* A root canal?! Don't you dare cancel it."))
    add("kittens", d(2026, 10, 17, 18, 0), ("I adopted two kittens yesterday!", "* MORE cats?! ...Fine. Names?"))
    add("payment", d(2026, 10, 20, 9, 0), ("I need to refactor the payment code before the client demo",
                                           "* Then refactor it! The demo won't wait for you."))
    add("cooking", d(2026, 10, 22, 19, 30), ("tadi aku memasak nasi goreng buat adikku",
                                             "* Nasi goreng? Hmph, simpan sedikit untukku."))
    add("headache", d(2026, 10, 24, 14, 0), ("I have a terrible headache today", "* Drink water, dummy. Now."))
    add("internship", d(2026, 10, 25, 16, 0), ("I got rejected from the Google internship",
                                               "* Their loss. Truly. ...Are you okay?"))
    add("tetris", d(2026, 10, 26, 23, 0), ("[Pink peeks at the screen]", "* Typing so fast, are you even thinking?",
                                           {"had_screen": True, "seen": "VS Code with tetris.py open"}))
    return s


def build_corpus(sessions_dir: Path, seed: int = 7) -> None:
    """Write ~240 session files: the targets plus 220+ noise sessions dated after the oldest target.

    Files before 2026-10-01 use the old ``.json`` format and later ones ``.jsonl``, like real data.
    """
    rng = random.Random(seed)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    all_sessions = list(_targets().values())

    day = datetime.datetime(2026, 9, 2, 8, 0)
    end = datetime.datetime(2026, 10, 28, 23, 0)
    while day < end:                                   # 4 noise sessions a day, ~4 turns each
        for slot in range(4):
            start = day + datetime.timedelta(hours=3 * slot, minutes=rng.randint(0, 50))
            sess = _Session(start)
            for i in range(rng.randint(3, 5)):
                ts = start + datetime.timedelta(minutes=2 * i)
                r = rng.random()
                if r < 0.2:
                    sess.turns.append(_turn(ts, "[Pink peeks at the screen]", rng.choice(_PEEK_PINK),
                                            had_screen=True, seen=rng.choice(_PEEK_SEEN)))
                elif r < 0.4:
                    sess.turns.append(_turn(ts, *rng.choice(_NOISE_ID)))
                else:
                    sess.turns.append(_turn(ts, *rng.choice(_NOISE_EN)))
            all_sessions.append(sess)
        day += datetime.timedelta(days=1)

    for sess in all_sessions:
        stamp = sess.start.strftime("%Y%m%d_%H%M%S")
        if sess.start < datetime.datetime(2026, 10, 1):
            f = sessions_dir / f"session_{stamp}.json"
            f.write_text(json.dumps({"session_id": stamp, "started_at": sess.start.isoformat(),
                                     "messages": sess.turns}, ensure_ascii=False), encoding="utf-8")
        else:
            f = sessions_dir / f"session_{stamp}.jsonl"
            lines = [json.dumps({"session_id": stamp, "started_at": sess.start.isoformat()})]
            lines += [json.dumps(t, ensure_ascii=False) for t in sess.turns]
            f.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Case:
    id: str
    category: str
    query: str
    expect: tuple[str, ...] = ()        # all must appear in the output (case-insensitive)
    expect_none: bool = False           # nothing relevant exists: the output must be empty
    note: str = ""
    reject: tuple[str, ...] = ()        # none of these may appear (an unrelated turn sneaking in)
    implicit: bool = False              # an ordinary message (Phase E implicit search), not a question


CASES: tuple[Case, ...] = (
    # --- should work with plain keywords
    Case("cat_name", "exact", "do you remember what my cat's name is?", ("Mochi",)),
    Case("shader_bug", "exact", "what was wrong with my shader?", ("magenta",)),
    Case("exam_exact", "exact", "ujian kalkulus kapan ya?", ("kalkulus",)),
    Case("filename", "exact", "when did I fix PlayerController.cs?", ("NullReferenceException",)),
    Case("exam_id", "ranking", "ingat nggak ujian kalkulus aku?", ("kalkulus",),
         note="'aku' matches newer noise (and the same noise line comes back twice)"),
    # --- defects of the current search, a keyword index should fix these
    Case("old_session", "beyond_200_files", "remember my favourite band?", ("Mili",),
         note="target is older than the newest 200 session files"),
    Case("detail_truncated", "truncation", "when is my root canal?", ("tooth 36",),
         note="the answer sits past the 80-char cut of the user line"),
    Case("common_word", "ranking", "what code did I need to refactor before the demo?", ("payment",),
         note="'code' and 'need' match many newer turns; first 4 hits win"),
    Case("plural", "inflection", "how are my kitten doing?", ("adopted",),
         note="'kitten' vs 'kittens' under whole-word matching"),
    Case("id_affix", "id_affix", "kapan aku masak?", ("nasi goreng",),
         note="'masak' vs 'memasak'; 'aku' matches lots of noise"),
    Case("sighting", "sighting", "did you see me working on tetris?", ("tetris",),
         note="only the 'seen' field mentions it; search reads user/pink text only"),
    Case("implicit", "no_cue", "how's that shader thing going", ("magenta",),
         note="no past-tense cue: today's gate never runs the search"),
    # --- nothing to find: any output is a false injection into the prompt
    Case("no_trip", "negative", "do you remember my trip to Japan?", expect_none=True),
    Case("no_dog", "negative", "did I tell you about my dog?", expect_none=True),
    Case("no_beach", "negative", "did we talk about my beach trip today?", expect_none=True,
         note="'today' matches unrelated noise; no beach was ever mentioned"),
    # --- held out: phrasings written after the index was tuned on the cases above
    Case("music_night", "holdout", "what music do I listen to every night?", ("Mili",), reject=("Mochi",),
         note="'every' must not match 'everyone' in the cat turn"),
    Case("adopt_pets", "holdout", "did I adopt any pets?", ("kittens",)),
    Case("urp", "holdout", "remember the URP thing?", ("magenta",)),
    Case("masakan", "holdout", "masakan apa yang kubuat?", ("nasi goreng",)),
    # --- implicit: ordinary messages (no question) that should / should not pull in an old memory
    Case("i_shader", "implicit_callback", "ugh the shader is magenta again", ("URP",), implicit=True),
    Case("i_mochi", "implicit_callback", "Mochi bit me again lol", ("bites everyone",), implicit=True),
    Case("i_nasi", "implicit_callback", "nasi goreng buatanku enak banget", ("adikku",), implicit=True),
    Case("i_root_canal", "implicit_callback", "finally booked the root canal appointment", ("tooth 36",),
         implicit=True),
    Case("i_rent", "implicit_quiet", "my landlord raised the rent again", expect_none=True, implicit=True,
         note="novel words, not in the noise pool"),
    Case("i_octopus", "implicit_quiet", "watching a documentary about octopuses tonight", expect_none=True,
         implicit=True),
    Case("i_bus", "implicit_quiet", "the bus was late so I missed breakfast", expect_none=True, implicit=True),
    Case("i_one_word", "implicit_quiet", "Unity is so slow to open today", expect_none=True, implicit=True,
         note="one shared rare word ('unity') is not enough for an unasked callback"),
    Case("i_common", "implicit_quiet", "need help with my code before the meeting", expect_none=True,
         implicit=True, note="only common words match"),
    # --- out of reach for any keyword index (reported, not targeted by Phase D)
    Case("cross_lang", "cross_language", "kapan aku sakit kepala?", ("headache",)),
    Case("paraphrase", "semantic", "how did that job application go?", ("internship",)),
)


# ---------------------------------------------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------------------------------------------

@dataclass
class Result:
    case: Case
    found: bool
    gated: bool
    output: str


def grade(case: Case, output: str) -> bool:
    if case.expect_none:
        return not output.strip()
    low = output.lower()
    return all(e.lower() in low for e in case.expect) and not any(r.lower() in low for r in case.reject)


def evaluate(search_fn: Callable[[str], str], gate_fn: Callable[[str], bool] | None = None,
             implicit_fn: Callable[[str], str] | None = None) -> list[Result]:
    """``implicit_fn`` scores the implicit cases (skipped when None, e.g. for the old search, which has none)."""
    out = []
    for c in CASES:
        if c.implicit and implicit_fn is None:
            continue
        text = ((implicit_fn if c.implicit else search_fn)(c.query)) or ""
        out.append(Result(c, grade(c, text), bool(gate_fn(c.query)) if gate_fn else True, text))
    return out


def summary(results: list[Result], label: str, gate_label: str | None = None) -> list[str]:
    questions = [r for r in results if not r.case.implicit]
    targeted = [r for r in questions if r.case.category not in KEYWORD_LIMIT]
    beyond = [r for r in questions if r.case.category in KEYWORD_LIMIT]
    answerable = [r for r in questions if not r.case.expect_none]
    line = (f"{label}: found {sum(r.found for r in targeted)}/{len(targeted)} keyword-reachable questions, "
            f"{sum(r.found for r in beyond)}/{len(beyond)} beyond-keyword")
    if gate_label:      # only meaningful when the gate leads straight to this search (the old setup)
        line += (f"; end to end with {gate_label} "
                 f"{sum(r.found and r.gated for r in answerable)}/{len(answerable)} answerable")
    lines = [line]
    implicit = [r for r in results if r.case.implicit]
    if implicit:
        lines.append(f"implicit search on ordinary messages: {sum(r.found for r in implicit)}/{len(implicit)} "
                     f"(callbacks made + ordinary messages left alone)")
    return lines


def report(results: list[Result], baseline: list[Result] | None = None) -> str:
    """One row per case. With ``baseline`` (the old search + old gate), both columns are shown."""
    old_by_id = {r.case.id: r for r in baseline or []}
    head = f"{'case':<17} {'category':<17} " + (f"{'old':<5} " if baseline else "") + f"{'found':<6} {'gated':<6} note"
    rows = [head]
    for r in results:
        old = ""
        if baseline:
            o = old_by_id.get(r.case.id)
            old = f"{('yes' if o.found else 'NO') if o else '-':<5} "
        rows.append(f"{r.case.id:<17} {r.case.category:<17} {old}{'yes' if r.found else 'NO':<6} "
                    f"{'yes' if r.gated else 'no':<6} {r.case.note}")
    rows.append("")
    if baseline:
        rows += summary(baseline, "old regex search", "the old _PAST_CUES gate")
    rows += summary(results, "search_past_sessions (explicit)")
    return "\n".join(rows)


def main() -> None:
    import os
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="pink_recall_eval_"))
    os.environ["PINK_DATA_DIR"] = str(tmp)           # before any app import: never touch real memory/
    from pink.storage.manager import MemoryManager
    from takeover_gate import TurnOrigin
    from yellows_pixel_buddies import past_search_mode, wants_past_session_search

    mem = MemoryManager(tmp)
    build_corpus(mem.sessions_dir)
    mem.index.sync()
    old = evaluate(lambda q: mem._search_past_sessions_legacy(q, {mem.session_file.name}), wants_past_session_search)
    new = evaluate(mem.search_past_sessions, lambda q: past_search_mode(q, TurnOrigin.TYPED) is not None,
                   implicit_fn=lambda q: mem.search_past_sessions(q, mode="implicit"))
    print(report(new, baseline=old))
    print(end_to_end_line(mem, past_search_mode, TurnOrigin.TYPED))
    mem.close_index()


def end_to_end(mem, mode_fn, origin) -> list[Result]:
    """Each question through the app's real routing: the search past_search_mode picks (explicit, implicit, none)."""
    def routed(q: str) -> str:
        mode = mode_fn(q, origin)
        return mem.search_past_sessions(q, mode=mode) if mode else ""
    return [r for r in evaluate(routed) if not r.case.implicit]


def end_to_end_line(mem, mode_fn, origin) -> str:
    res = [r for r in end_to_end(mem, mode_fn, origin) if not r.case.expect_none]
    reachable = [r for r in res if r.case.category not in KEYWORD_LIMIT]
    return (f"end to end, typed questions routed by past_search_mode: {sum(r.found for r in reachable)}/"
            f"{len(reachable)} keyword-reachable answerable (misses: "
            f"{', '.join(r.case.id for r in reachable if not r.found) or 'none'})")


if __name__ == "__main__":
    main()
