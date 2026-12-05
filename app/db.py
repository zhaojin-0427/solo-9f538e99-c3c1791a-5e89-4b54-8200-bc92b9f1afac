"""SQLite persistence for the lost-and-found claim desk.

Feature keys form one shared catalogue of at most five characteristics
(``feature_group``); each bag stores only the characteristics the counter
has actually verified.  Answers, checked values and receipts are stored as
JSON text so the schema stays small and auditable.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "lostfound.db"

#: The single group of characteristics used by the counter.  At most five.
DEFAULT_FEATURES: list[tuple[str, str]] = [
    ("lining_color", "内衬颜色"),
    ("exterior_color", "外袋颜色"),
    ("strap_feature", "提带特征"),
    ("hardware_feature", "五金特征"),
    ("inner_item", "内含物"),
]

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS feature_group (
    key       TEXT PRIMARY KEY,
    label     TEXT NOT NULL,
    position  INTEGER NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS bags (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    features    TEXT NOT NULL,              -- JSON object, key -> checked value
    status      TEXT NOT NULL DEFAULT 'in_cabinet'
                CHECK (status IN ('in_cabinet', 'handed_over')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Derived search index over bags.features: one row per verified feature.
-- value_norm is the same domain.normalize_value() form used by evaluation,
-- so a normalized answer can exclude contradicting bags with index probes
-- without parsing every bag's JSON.  Kept in the same write transaction as
-- bags.features (service.register_bag / service.counter_check) and rebuilt
-- from the JSON column at startup so a pre-existing SQLite volume migrates.
CREATE TABLE IF NOT EXISTS bag_feature_index (
    bag_id      INTEGER NOT NULL REFERENCES bags(id) ON DELETE CASCADE,
    feature     TEXT NOT NULL,
    value_raw   TEXT NOT NULL,
    value_norm  TEXT NOT NULL,
    PRIMARY KEY (bag_id, feature)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS claims (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no     TEXT NOT NULL UNIQUE,
    claimant     TEXT NOT NULL,
    answers      TEXT NOT NULL,             -- JSON object, key -> answer
    fingerprint  TEXT NOT NULL,
    receipt      TEXT NOT NULL,             -- JSON, returned for re-reports
    status       TEXT NOT NULL,
    ticket_id    INTEGER,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_no        TEXT NOT NULL UNIQUE,
    claim_id         INTEGER NOT NULL UNIQUE REFERENCES claims(id),
    bag_id           INTEGER NOT NULL REFERENCES bags(id),
    correct_count    INTEGER NOT NULL,
    candidate_count  INTEGER NOT NULL,
    evidence         TEXT NOT NULL,         -- JSON snapshot of matched answers
    issued_at        TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'void', 'consumed'))
);

CREATE TABLE IF NOT EXISTS counter_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id    INTEGER NOT NULL REFERENCES claims(id),
    bag_id      INTEGER NOT NULL REFERENCES bags(id),
    feature     TEXT NOT NULL,
    value       TEXT NOT NULL,
    checked_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (bag_id, feature)
);

CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id    INTEGER NOT NULL REFERENCES claims(id),
    feature     TEXT NOT NULL,
    reason      TEXT NOT NULL,
    question    TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'answered')),
    asked_at    TEXT NOT NULL,
    answered_at TEXT,
    UNIQUE (claim_id, feature)
);

CREATE TABLE IF NOT EXISTS handovers (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id       INTEGER NOT NULL UNIQUE REFERENCES claims(id),
    ticket_id      INTEGER NOT NULL UNIQUE REFERENCES tickets(id),
    ticket_no      TEXT NOT NULL,
    bag_id         INTEGER NOT NULL UNIQUE REFERENCES bags(id),
    correct_count  INTEGER NOT NULL,
    evidence       TEXT NOT NULL,           -- JSON, recheck snapshot
    handed_over_at TEXT NOT NULL,
    received_by    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id    INTEGER REFERENCES claims(id),
    bag_id      INTEGER REFERENCES bags(id),
    event       TEXT NOT NULL,
    detail      TEXT NOT NULL,              -- JSON object
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bags_status ON bags(status);
CREATE INDEX IF NOT EXISTS idx_bfi_feature_value
    ON bag_feature_index(feature, value_norm, bag_id);
CREATE INDEX IF NOT EXISTS idx_claims_status ON claims(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_claims_fingerprint ON claims(fingerprint);
CREATE INDEX IF NOT EXISTS idx_events_claim ON events(claim_id);
CREATE INDEX IF NOT EXISTS idx_questions_claim ON questions(claim_id);
"""


def db_path() -> Path:
    raw = os.environ.get("LOSTFOUND_DB", str(DEFAULT_DB_PATH))
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    target = Path(path) if path is not None else db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(target),
        timeout=30,
        isolation_level=None,  # explicit transaction control
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: Path | str | None = None) -> None:
    with connect(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        existing = conn.execute(
            "SELECT COUNT(*) AS n FROM feature_group"
        ).fetchone()["n"]
        if existing == 0:
            conn.executemany(
                "INSERT INTO feature_group (key, label, position) VALUES (?, ?, ?)",
                [(key, label, pos) for pos, (key, label) in enumerate(DEFAULT_FEATURES, 1)],
            )
        conn.execute(
            "INSERT OR IGNORE INTO ticket_counters (name, value) VALUES ('ticket', 0)"
        )
        # Migrate an existing SQLite volume: populate the derived feature index
        # from the JSON stored on every bag.  Idempotent (full rebuild).
        from .domain import rebuild_bag_feature_index

        rebuild_bag_feature_index(conn)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Write transaction; SQLite serialises concurrent writers."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def loads(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    return json.loads(raw)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def next_number(
    conn: sqlite3.Connection, name: str, prefix: str, width: int = 4
) -> str:
    conn.execute(
        "INSERT OR IGNORE INTO ticket_counters (name, value) VALUES (?, 0)",
        (name,),
    )
    row = conn.execute(
        "UPDATE ticket_counters SET value = value + 1 WHERE name = ? "
        "RETURNING value",
        (name,),
    ).fetchone()
    return f"{prefix}-{row['value']:0{width}d}"
