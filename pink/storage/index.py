"""Search index over chat session files (temp/MEMORY_SEARCH_PLAN.md, Phase D).

``memory/memory_index.sqlite3`` is a derived cache. Session files (``sessions/*.jsonl`` and old ``*.json``) stay
the source of truth: the index can be deleted at any time and is rebuilt from them. It is rebuilt automatically
when its schema version changes or the file is corrupt.

* Sync is incremental and runs before every search (a stat() per file). Append-only ``.jsonl`` files are read
  from the byte offset already indexed, complete lines only; ``.json`` files and rewritten/shrunk ``.jsonl``
  files are re-indexed whole; files that disappeared are purged.
* Error turns (``status == "error"``) are never indexed.
* Matching is word-based (FTS5 ``unicode61``) over an extra column of light English/Indonesian word variants
  (kittens -> kitten, memasak -> masak, adikku -> adik), searched as prefixes. Ranking is BM25 x a mild recency
  factor, and a hit must cover enough of the query's informative words (IDF-weighted), so one common word
  ("code", "aku") can't pull in unrelated turns.
* No Qt, no app imports. Thread-safe: one connection behind a lock (searches run on worker threads).
"""
from __future__ import annotations

import datetime
import json
import logging
import math
import re
import sqlite3
import threading
from pathlib import Path
from typing import Iterable, Optional

from pink.storage import sessions

log = logging.getLogger("yellows_pixel_buddies.index")

SCHEMA_VERSION = 1
INDEX_FILENAME = "memory_index.sqlite3"

MIN_COVERAGE = 0.5            # share of the query's IDF weight a hit must match...
RARE_DF_SHARE = 0.005         # ...unless it matches a distinctive word: one in at most max(3, 0.5% of turns)
MISSING_TERM_WEIGHT = 0.5     # a query word that occurs nowhere still counts, at this share of its weight
RECENCY_HALF_LIFE_DAYS = 60.0  # older hits are down-weighted gently: x0.5 after this many days, never below x0.3
CANDIDATES = 120              # BM25 candidates checked for coverage before the final ranking
MAX_PER_SESSION = 2
TEXT_LIMIT = 240              # chars per user/pink line in results (the old search cut at 80/90)
CONTEXT_LIMIT = 140
OUTPUT_BUDGET = 2400          # total chars of results injected into a prompt

# Implicit mode: the search runs on every typed/voice message, not only on "remember when...?" questions, so it
# must stay quiet unless a turn is clearly about the same thing. A hit needs an exact rare-word match, >= 2 matched
# query words and >= 35% of the query's weight. On a replay of 200 real typed messages (2026-12-04) that injected
# memories into 26% of messages, ~620 chars each (stricter: 16% at 0.5 coverage; looser: 34% with no minimum).
IMPLICIT_KINDS = frozenset({"chat", "sight"})   # music/event turns are app-generated, rarely what a callback wants
IMPLICIT_MIN_COVERAGE = 0.35
IMPLICIT_MIN_WORDS = 2        # informative query words a hit must match
# A question without a past cue ("what was wrong with my shader?") uses the implicit rules with 1 matched word.
# Replay: overall injection 28% -> 32% of typed messages; eval questions answered end to end 10/16 -> 16/16.
QUESTION_MIN_WORDS = 1
IMPLICIT_MAX_RESULTS = 3
IMPLICIT_OUTPUT_BUDGET = 1200

_WORD = re.compile(r"[^\W_]+", re.UNICODE)

# Words that describe the act of remembering, filler, and time words (time filters may come later).
STOPWORDS = frozenset("""
what when where which who whom whose why how this that these those am is are was were be been being have has had
do does did doing done a an the and but if or because as until while of at by for with about against between into
through during before after above below to from up down in out on off over under again further then once here there
all any both each few more most other some such no nor not only own same so than too very can could will would
shall should may might must just don now you your yours my mine me i we our us they them their he she him her it
its remember remembered recall session sessions check tell told talk talked talking said say says saying see saw
seen show find logs cache know knew think thought thing things stuff going go went get got like want also really
ever every again pink today yesterday tonight night morning week weeks month months year time times last ago earlier
lately recently day days
aku kamu saya gue gw lu lo apa itu ini yang dan di ke dari kapan nggak gak ga enggak ya sih dong deh kok lagi
tadi kemarin dulu pernah ingat inget waktu sama untuk ada udah sudah belum mau bisa juga aja kita kami dia nih
tuh banget gimana bagaimana kenapa mengapa siapa mana hari minggu bulan tahun soal tentang
""".split())

_EN_SUFFIXES = (("ies", "y", 5), ("es", "", 5), ("s", "", 4), ("ing", "", 6), ("ed", "", 5))
_ID_SUFFIXES = ("nya", "kan", "lah", "kah", "an", "ku", "mu")
# prefix -> letters that the prefix may have replaced (meN- sound changes: memukul -> pukul, menulis -> tulis)
_ID_PREFIXES = (("meng", ("", "k")), ("meny", ("s",)), ("mem", ("", "p")), ("men", ("", "t")), ("me", ("",)),
                ("di", ("",)), ("ber", ("",)), ("ter", ("",)), ("per", ("",)), ("pe", ("",)), ("ke", ("",)),
                ("se", ("",)))
_MIN_STEM = 4


def words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


def variants(word: str) -> set[str]:
    """The word plus light English/Indonesian stems. Over-generation is fine: variants only widen matching."""
    w = word.lower()
    out = {w}
    if len(w) < _MIN_STEM:
        return out
    for suf, rep, min_len in _EN_SUFFIXES:
        if len(w) >= min_len and w.endswith(suf) and not (suf == "s" and w.endswith("ss")):
            out.add(w[: -len(suf)] + rep)
    for suf in _ID_SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= _MIN_STEM:
            out.add(w[: -len(suf)])
    for base in list(out):
        for pre, reps in _ID_PREFIXES:
            if base.startswith(pre) and len(base) - len(pre) >= _MIN_STEM:
                rest = base[len(pre):]
                out.update(r + rest for r in reps)
    return {v for v in out if len(v) >= 2}


def index_terms(*texts: str) -> str:
    seen: set[str] = set()
    for t in texts:
        for w in words(t):
            seen |= variants(w)
    return " ".join(sorted(seen))


def query_words(query: str) -> list[str]:
    """Informative words of a question, in order, deduplicated."""
    out: list[str] = []
    for w in words(query):
        if w in STOPWORDS or (len(w) < 3 and not any(ch.isdigit() for ch in w)):
            continue
        if w not in out:
            out.append(w)
    return out


def _fts_group(word: str) -> str:
    return "(" + " OR ".join(f'"{v}"*' for v in sorted(variants(word))) + ")"


def turn_kind(turn: dict) -> str:
    u = str(turn.get("user", "") or "")
    if u.startswith("[Pink peeks"):
        return "sight"
    if u.startswith("[Music played:"):
        return "music"
    if u.startswith("["):
        return "event"
    return "chat"


class IndexUnavailable(Exception):
    """FTS5 is missing from this SQLite build, or the index can't be opened. Callers fall back."""


class MemoryIndex:
    def __init__(self, db_path: Path, sessions_dir: Path) -> None:
        self.db_path = Path(db_path)
        self.sessions_dir = Path(sessions_dir)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._unavailable_reason = ""
        self._ready = False         # set once a sync has completed; implicit searches never wait for the first build

    @property
    def ready(self) -> bool:
        return self._ready

    # --- connection -------------------------------------------------------------------------------------------

    @property
    def available(self) -> bool:
        try:
            self._connect()
            return True
        except IndexUnavailable:
            return False

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is not None:
                return self._conn
            if self._unavailable_reason:
                raise IndexUnavailable(self._unavailable_reason)
            for attempt in (1, 2):
                try:
                    self._conn = self._open()
                    return self._conn
                except IndexUnavailable:
                    raise
                except sqlite3.DatabaseError as err:          # corrupt file: throw the cache away, rebuild
                    log.warning("Memory index unusable (%s); rebuilding it from the session files.", err)
                    self._discard_files()
                    if attempt == 2:
                        self._unavailable_reason = f"cannot open index: {err}"
                        raise IndexUnavailable(self._unavailable_reason) from err
            raise IndexUnavailable("unreachable")

    def _open(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                conn.close()
                log.info("Memory index schema %s -> %s: rebuilding.", version, SCHEMA_VERSION)
                self._discard_files()
                conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS files (name TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, "
                         "offset INTEGER, next_seq INTEGER)")
            conn.execute("CREATE TABLE IF NOT EXISTS turns (id INTEGER PRIMARY KEY, file TEXT, seq INTEGER, ts TEXT, "
                         "kind TEXT, user TEXT, pink TEXT, seen TEXT)")
            conn.execute("CREATE INDEX IF NOT EXISTS turns_file_seq ON turns(file, seq)")
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(terms, "
                             "tokenize='unicode61 remove_diacritics 2', prefix='2 3 4')")
            except sqlite3.OperationalError as err:
                if "fts5" in str(err).lower() or "no such module" in str(err).lower():
                    conn.close()
                    self._unavailable_reason = f"SQLite has no FTS5: {err}"
                    log.warning("Memory index disabled: %s. Using the plain session search.", err)
                    raise IndexUnavailable(self._unavailable_reason) from err
                raise
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
            conn.execute("SELECT count(*) FROM turns_fts").fetchone()       # surfaces a corrupt FTS table now
            return conn
        except BaseException:
            try:
                conn.close()
            except sqlite3.Error as err:
                log.debug("Index: close after failed open: %s", err)
            raise

    def _discard_files(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error as err:
                log.debug("Index: close before discard: %s", err)
            self._conn = None
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError as err:
                log.warning("Could not delete %s: %s", p.name, err)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def rebuild(self) -> int:
        """Delete the cache and index every session file again. Returns the number of indexed turns."""
        with self._lock:
            self._discard_files()
            self._unavailable_reason = ""
            self.sync()
            return self._connect().execute("SELECT count(*) FROM turns").fetchone()[0]

    # --- sync -------------------------------------------------------------------------------------------------

    def sync(self) -> None:
        """Bring the index up to date with the session files on disk."""
        with self._lock:
            conn = self._connect()
            try:
                self._sync(conn)
                conn.commit()
            except sqlite3.DatabaseError as err:
                conn.rollback()
                log.warning("Memory index sync failed (%s); rebuilding.", err)
                self._discard_files()
                conn = self._connect()
                self._sync(conn)
                conn.commit()
            self._ready = True

    def _sync(self, conn: sqlite3.Connection) -> None:
        known = {row[0]: row[1:] for row in conn.execute("SELECT name, size, mtime_ns, offset, next_seq FROM files")}
        present: set[str] = set()
        for path in sessions.session_files(self.sessions_dir):
            try:
                st = path.stat()
            except OSError:
                continue
            present.add(path.name)
            prev = known.get(path.name)
            if prev is not None and prev[0] == st.st_size and prev[1] == st.st_mtime_ns:
                continue
            if (path.suffix == ".jsonl" and prev is not None and prev[2] is not None
                    and st.st_size > prev[0] and prev[2] <= st.st_size):
                self._append_jsonl(conn, path, st, offset=prev[2], next_seq=prev[3])
            else:
                self._reindex_file(conn, path, st)
        for gone in set(known) - present:
            self._purge(conn, gone)

    def _purge(self, conn: sqlite3.Connection, name: str) -> None:
        conn.execute("DELETE FROM turns_fts WHERE rowid IN (SELECT id FROM turns WHERE file = ?)", (name,))
        conn.execute("DELETE FROM turns WHERE file = ?", (name,))
        conn.execute("DELETE FROM files WHERE name = ?", (name,))

    def _reindex_file(self, conn: sqlite3.Connection, path: Path, st) -> None:
        self._purge(conn, path.name)
        if path.suffix == ".jsonl":
            self._append_jsonl(conn, path, st, offset=0, next_seq=0)
            return
        try:
            messages = sessions.load_session(path).get("messages", [])
        except (OSError, ValueError) as err:
            log.debug("Index: skipping unreadable %s: %s", path.name, err)
            messages = []
        seq = self._insert(conn, path.name, messages, 0)
        conn.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)",
                     (path.name, st.st_size, st.st_mtime_ns, st.st_size, seq))

    def _append_jsonl(self, conn: sqlite3.Connection, path: Path, st, offset: int, next_seq: int) -> None:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read()
        except OSError as err:
            log.debug("Index: cannot read %s: %s", path.name, err)
            return
        end = data.rfind(b"\n")
        complete = data[: end + 1] if end >= 0 else b""      # a half-written last line waits for the next sync
        messages = []
        for raw in complete.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and not ("session_id" in obj and "user" not in obj):
                messages.append(obj)
        seq = self._insert(conn, path.name, messages, next_seq)
        conn.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)",
                     (path.name, st.st_size, st.st_mtime_ns, offset + len(complete), seq))

    def _insert(self, conn: sqlite3.Connection, name: str, messages: Iterable[dict], seq: int) -> int:
        for m in messages:
            if not isinstance(m, dict):
                continue
            seq += 1                               # error turns use a seq too, so neighbours stay neighbours
            if sessions.is_error_turn(m):
                continue
            user = str(m.get("user", "") or "")
            pink = str(m.get("pink", "") or "")
            seen = str(m.get("seen", "") or "")
            cur = conn.execute("INSERT INTO turns (file, seq, ts, kind, user, pink, seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (name, seq, str(m.get("timestamp", "") or ""), turn_kind(m), user, pink, seen))
            conn.execute("INSERT INTO turns_fts (rowid, terms) VALUES (?, ?)",
                         (cur.lastrowid, index_terms(user, pink, seen)))
        return seq

    # --- search -----------------------------------------------------------------------------------------------

    def search(self, query: str, exclude_files: Iterable[str] = (), only_files: Optional[Iterable[str]] = None,
               max_results: int = 4, now: Optional[datetime.datetime] = None, implicit: bool = False,
               min_words: Optional[int] = None) -> list[dict]:
        """Best matching turns (dicts with file, seq, ts, kind, user, pink, seen, score, context).

        ``implicit``: the query is an ordinary message or a question with no past cue. Stricter matching
        (IMPLICIT_*; ``min_words`` overrides IMPLICIT_MIN_WORDS), and [] instead of waiting while the index is
        being built or synced elsewhere.
        """
        qwords = query_words(query)
        if not qwords:
            return []
        if implicit:
            if not self._ready or not self._lock.acquire(blocking=False):
                return []
            try:
                return self._search(qwords, exclude_files, only_files, min(max_results, IMPLICIT_MAX_RESULTS),
                                    now, implicit=True,
                                    min_words=IMPLICIT_MIN_WORDS if min_words is None else min_words)
            finally:
                self._lock.release()
        with self._lock:
            return self._search(qwords, exclude_files, only_files, max_results, now, implicit=False, min_words=0)

    def _search(self, qwords: list[str], exclude_files: Iterable[str], only_files: Optional[Iterable[str]],
                max_results: int, now: Optional[datetime.datetime], implicit: bool, min_words: int) -> list[dict]:
        with self._lock:
            self.sync()
            conn = self._connect()
            n_docs = conn.execute("SELECT count(*) FROM turns").fetchone()[0]
            if not n_docs:
                return []
            weights = []
            for w in qwords:
                df = conn.execute("SELECT count(*) FROM turns_fts WHERE turns_fts MATCH ?", (_fts_group(w),)).fetchone()[0]
                idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
                weights.append((w, idf if df else idf * MISSING_TERM_WEIGHT, df))
            matchable = [w for w, _, df in weights if df]
            if not matchable:
                return []
            total = sum(wt for _, wt, _ in weights)
            sql = ("SELECT t.id, t.file, t.seq, t.ts, t.kind, t.user, t.pink, t.seen, turns_fts.terms, bm25(turns_fts) "
                   "FROM turns_fts JOIN turns t ON t.id = turns_fts.rowid WHERE turns_fts MATCH ? "
                   "AND t.file NOT IN (SELECT value FROM json_each(?))")
            params: list = [" OR ".join(_fts_group(w) for w in matchable), json.dumps(sorted(set(exclude_files)))]
            if only_files is not None:
                sql += " AND t.file IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(sorted(set(only_files))))
            sql += " ORDER BY bm25(turns_fts) LIMIT ?"
            params.append(CANDIDATES)
            rows = conn.execute(sql, params).fetchall()

            now = now or datetime.datetime.now()
            rare_df = max(3, int(n_docs * RARE_DF_SHARE))
            word_variants = {w: variants(w) for w, _, df in weights if df}
            scored = []
            for (rid, file, seq, ts, kind, user, pink, seen, terms, bm25) in rows:
                tset = terms.split()
                hit_words = [(w, wt, df) for w, wt, df in weights
                             if df and any(t.startswith(v) for v in word_variants[w] for t in tset)]
                coverage = sum(wt for _, wt, _ in hit_words) / total if total else 0.0
                # Distinctive = a rare query word found as the same word (after stemming), not just as a prefix:
                # "every" must not vouch for a turn that only says "everyone".
                tokens = set(tset)
                distinctive = any(df <= rare_df and not word_variants[w].isdisjoint(tokens) for w, _, df in hit_words)
                if implicit:
                    if (not distinctive or kind not in IMPLICIT_KINDS or coverage < IMPLICIT_MIN_COVERAGE
                            or len(hit_words) < min_words):
                        continue
                elif coverage < MIN_COVERAGE and not distinctive:
                    continue
                score = (-bm25) * coverage * _recency(ts, now)
                scored.append({"id": rid, "file": file, "seq": seq, "ts": ts, "kind": kind, "user": user,
                               "pink": pink, "seen": seen, "score": score, "coverage": coverage})
            scored.sort(key=lambda h: h["score"], reverse=True)

            picked, per_file, seen_text = [], {}, set()
            for h in scored:
                key = (h["user"].strip().lower(), h["pink"].strip().lower(), h["seen"].strip().lower())
                if key in seen_text or per_file.get(h["file"], 0) >= MAX_PER_SESSION:
                    continue
                seen_text.add(key)
                per_file[h["file"]] = per_file.get(h["file"], 0) + 1
                prev = conn.execute("SELECT kind, user, pink, seen FROM turns WHERE file = ? AND seq < ? "
                                    "ORDER BY seq DESC LIMIT 1", (h["file"], h["seq"])).fetchone()
                h["context"] = dict(zip(("kind", "user", "pink", "seen"), prev)) if prev else None
                picked.append(h)
                if len(picked) >= max_results:
                    break
            return picked


def _recency(ts: str, now: datetime.datetime) -> float:
    try:
        age_days = max(0.0, (now - datetime.datetime.fromisoformat(ts)).total_seconds() / 86400.0)
    except (TypeError, ValueError):
        return 0.5
    return max(0.3, 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


EXPLICIT_HEADER = "RELEVANT PAST MEMORIES FOUND FROM OLDER SESSIONS:"
IMPLICIT_HEADER = ("POSSIBLY RELATED OLDER MEMORIES (from earlier sessions, found by keyword). Mention one only if "
                   "it genuinely fits what the user just said; never force a callback, and never say you searched:")


def format_hits(hits: list[dict], clean_pink=lambda s: s, implicit: bool = False) -> str:
    """Prompt text for search results. Stays within OUTPUT_BUDGET (IMPLICIT_OUTPUT_BUDGET) chars."""
    if not hits:
        return ""
    budget = IMPLICIT_OUTPUT_BUDGET if implicit else OUTPUT_BUDGET
    lines = [IMPLICIT_HEADER if implicit else EXPLICIT_HEADER]
    used = len(lines[0])

    def describe(t: dict, limit: int) -> str:
        if t.get("kind") == "sight" and t.get("seen"):
            return f"(Screen Sight): {_clip(t['seen'], limit)}"
        pink = _clip(clean_pink(t.get("pink", "")), limit)
        return f"User: \"{_clip(t.get('user', ''), limit)}\" -> Pink: \"{pink}\""

    for h in hits:
        try:
            date_str = datetime.datetime.fromisoformat(h["ts"]).strftime("%b %d, %Y at %I:%M %p")
        except (TypeError, ValueError):
            date_str = h.get("ts") or "unknown date"
        block = [f"- [{date_str}] {describe(h, TEXT_LIMIT)}"]
        ctx = h.get("context")
        if ctx and ctx.get("kind") == "chat":
            block.append(f"  (just before) {describe(ctx, CONTEXT_LIMIT)}")
        size = sum(len(b) + 1 for b in block)
        if used + size > budget:
            break
        lines.extend(block)
        used += size
    return "\n".join(lines) if len(lines) > 1 else ""
