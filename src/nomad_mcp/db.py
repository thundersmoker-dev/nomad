"""SQLite storage: one shared connection, a re-entrant transaction() and every table in the system.

Conventions
-----------
* Money columns are integer paise (`*_paise`). Timestamps are UTC ISO strings written by `Clock`
  (fixed width, so string comparison orders them). JSON columns end in `_json`.
* `session_id` ties every row to one sandbox; modules never read across sessions.
* Open with `connect(path)`; wrap multi-statement writes in `with transaction(conn):` (nesting is
  allowed and uses savepoints, so BookingService can compose Ledger calls atomically).

Tables
------
sessions        id PK, token_hash UNIQUE (sha256 of the MCP bearer token), voice_key_hash,
                mcp_key UNIQUE (mcp-session-id for header-keyed sandboxes), created_at.
profiles        session_id PK, home_city, preferences_json (seat, meal, no_red_eye, loyalty), updated_at.
utterances      id AUTOINCREMENT, session_id, text, source (voice_shell|elicitation), created_at,
                used_by (id of the hold or change this utterance already confirmed; one yes, one action).
                The only record of what the traveller really said; the agent cannot write here.
postings        id AUTOINCREMENT, session_id, txn_id (all postings of one operation share it),
                from_account, to_account, amount_paise > 0, ref (hold id/ref the money is tracked
                under for `held`), booking_ref (booking the money is tracked under for committed,
                fees, refund_pending, refunded; NULL for hold/release), memo, created_at.
holds           id PK, session_id, status (active|committed|expired|released|voided), token_hash,
                confirm_phrase, option_ids_json, total_paise, quote_json (priced snapshot of the
                options), idempotency_key, created_at, expires_at, used_at.
bookings        id PK, session_id, hold_id, option_id, kind (flight|stay|activity), supplier,
                supplier_ref, pnr, title, city, start_at, end_at (aware ISO), amount_paise (what is
                still committed), status (booked|cancelled|supplier_cancelled), nights_json (stays:
                nights still booked), option_json (Option snapshot incl. attrs and policy),
                created_at, updated_at.
changes         id PK, session_id, action (replace|cancel|cancel_nights), booking_id, new_option_id,
                nights_json, status (active|applied|expired|voided), token_hash, confirm_phrase,
                diff_json, knock_ons_json, hold_ref (ledger ref holding a replacement's price),
                parent_change_id (knock-on follow-ups point at the change that caused them),
                say, created_at, expires_at, used_at.
events          id AUTOINCREMENT, session_id, kind (held|committed|changed|cancelled|
                refund_confirmed|supplier_cancelled), booking_id, detail_json, created_at.
                Append-only itinerary log.
receipts        id PK (8 hex), session_id, kind, body_json (the signed canonical payload),
                signature (base64 Ed25519), created_at.
idempotency     session_id, tool, key (PK together), result_json (the ORIGINAL response), created_at.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

_ISO_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_BUSY_TIMEOUT_MS = 5000
_ONE_MICROSECOND = timedelta(microseconds=1)
_USED_BY_COLUMN = "used_by"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE,
    voice_key_hash TEXT,
    mcp_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    session_id TEXT PRIMARY KEY,
    home_city TEXT,
    preferences_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_flight_sources (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS utterances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('voice_shell', 'elicitation')),
    created_at TEXT NOT NULL,
    used_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_utterances_session ON utterances (session_id, id);
CREATE TABLE IF NOT EXISTS postings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    txn_id TEXT NOT NULL,
    from_account TEXT NOT NULL,
    to_account TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    ref TEXT,
    booking_ref TEXT,
    memo TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    CHECK (from_account <> to_account)
);
CREATE INDEX IF NOT EXISTS idx_postings_session ON postings (session_id);
CREATE TABLE IF NOT EXISTS holds (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    confirm_phrase TEXT NOT NULL,
    option_ids_json TEXT NOT NULL,
    total_paise INTEGER NOT NULL,
    quote_json TEXT NOT NULL DEFAULT '[]',
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_holds_session ON holds (session_id);
CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    hold_id TEXT,
    option_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    supplier TEXT NOT NULL,
    supplier_ref TEXT NOT NULL,
    pnr TEXT,
    title TEXT NOT NULL,
    city TEXT,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    status TEXT NOT NULL,
    nights_json TEXT,
    option_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_session ON bookings (session_id);
CREATE TABLE IF NOT EXISTS changes (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('replace', 'cancel', 'cancel_nights')),
    booking_id TEXT NOT NULL,
    new_option_id TEXT,
    nights_json TEXT,
    status TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    confirm_phrase TEXT NOT NULL,
    diff_json TEXT NOT NULL DEFAULT '[]',
    knock_ons_json TEXT NOT NULL DEFAULT '[]',
    hold_ref TEXT,
    parent_change_id TEXT,
    say TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_changes_session ON changes (session_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    booking_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events (session_id, id);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    body_json TEXT NOT NULL,
    signature TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_session ON receipts (session_id, created_at);
CREATE TABLE IF NOT EXISTS idempotency (
    session_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    key TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, tool, key)
);
"""


class NomadConnection(sqlite3.Connection):
    """A sqlite connection that carries its own lock and transaction depth."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.lock = threading.RLock()
        self.depth = 0


class Clock:
    """UTC time that never repeats or goes backwards, so 'created after X' is always decidable.

    `advance` shifts the clock forward; fault replays use it to expire holds without sleeping.
    """

    def __init__(self, now_fn: Callable[[], datetime] | None = None) -> None:
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._offset = timedelta(0)
        self._last: datetime | None = None
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            candidate = self._now_fn() + self._offset
            if self._last is not None and candidate <= self._last:
                candidate = self._last + _ONE_MICROSECOND
            self._last = candidate
            return candidate

    def now_iso(self) -> str:
        return to_iso(self.now())

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("a clock only moves forward")
        with self._lock:
            self._offset += delta


DEFAULT_CLOCK = Clock()


def to_iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError(f"datetime must be timezone-aware, got {moment!r}")
    return moment.astimezone(UTC).strftime(_ISO_FORMAT)


def from_iso(text: str) -> datetime:
    return datetime.strptime(text, _ISO_FORMAT).replace(tzinfo=UTC)


def connect(path: str | Path) -> NomadConnection:
    """Open (creating if needed) the database at `path` (':memory:' works) and ensure the schema."""
    if not str(path).strip():
        raise ValueError("database path must not be empty")
    if str(path) != ":memory:":
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        factory=NomadConnection,
        check_same_thread=False,
        isolation_level=None,  # transactions are explicit, see transaction()
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    _add_missing_columns(conn)
    return conn


def _add_missing_columns(conn: NomadConnection) -> None:
    """Why: CREATE TABLE IF NOT EXISTS skips a database file made by an older version, which would
    then crash on the first confirmation; add the columns it lacks instead of asking for a reset."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(utterances)")}
    if _USED_BY_COLUMN not in columns:
        conn.execute(f"ALTER TABLE utterances ADD COLUMN {_USED_BY_COLUMN} TEXT")


@contextmanager
def transaction(conn: NomadConnection) -> Iterator[NomadConnection]:
    """Atomic block. Outermost use is BEGIN IMMEDIATE/COMMIT; nested use is a savepoint.

    The lock is held for the whole block so one shared connection is safe across threads.
    """
    with conn.lock:
        savepoint = f"sp{conn.depth}" if conn.depth else None
        conn.execute(f"SAVEPOINT {savepoint}" if savepoint else "BEGIN IMMEDIATE")
        conn.depth += 1
        try:
            yield conn
        except BaseException:
            conn.depth -= 1
            conn.execute(f"ROLLBACK TO {savepoint}" if savepoint else "ROLLBACK")
            if savepoint:
                conn.execute(f"RELEASE {savepoint}")
            raise
        conn.depth -= 1
        conn.execute(f"RELEASE {savepoint}" if savepoint else "COMMIT")
