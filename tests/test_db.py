"""Opening a database made by an older version must not crash on the first confirmation."""

import sqlite3

from nomad_mcp.db import connect

OLD_UTTERANCES = """
CREATE TABLE utterances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('voice_shell', 'elicitation')),
    created_at TEXT NOT NULL
)
"""


def test_a_database_without_the_spent_yes_column_gains_it(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(OLD_UTTERANCES)
    old.execute("INSERT INTO utterances (session_id, text, source, created_at) VALUES ('s', 'yes', 'voice_shell', 't')")
    old.commit()
    old.close()

    conn = connect(path)

    row = conn.execute("SELECT text, used_by FROM utterances").fetchone()
    assert (row["text"], row["used_by"]) == ("yes", None)


def test_opening_the_same_database_twice_is_harmless(tmp_path):
    connect(tmp_path / "again.db").close()

    connect(tmp_path / "again.db").close()
