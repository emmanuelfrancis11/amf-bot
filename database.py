"""SQLite persistence layer for the forwarder bot.

All access is synchronous sqlite3. Calls are short and the whole app runs in a
single asyncio thread, so this stays simple and safe.
"""
import sqlite3
import time
from typing import Optional

import config

_conn: Optional[sqlite3.Connection] = None


def connect() -> None:
    global _conn
    _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA foreign_keys=ON")
    _init_schema()


def _init_schema() -> None:
    _conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id           INTEGER PRIMARY KEY,
            phone             TEXT,
            session           TEXT,
            authorized        INTEGER NOT NULL DEFAULT 0,
            forwarding_active INTEGER NOT NULL DEFAULT 0,
            active_rule_id    INTEGER,
            created_at        INTEGER
        );

        CREATE TABLE IF NOT EXISTS rules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            name        TEXT NOT NULL,
            active      INTEGER NOT NULL DEFAULT 1,
            copy_mode   TEXT NOT NULL DEFAULT 'copy',   -- 'copy' | 'forward'
            delay       INTEGER NOT NULL DEFAULT 0,     -- seconds before forwarding
            url_preview INTEGER NOT NULL DEFAULT 1,     -- show link previews
            remove_links INTEGER NOT NULL DEFAULT 0,    -- strip URLs from text
            sync_deletes INTEGER NOT NULL DEFAULT 0,    -- mirror source deletions
            content_mode TEXT NOT NULL DEFAULT 'all',   -- all|text|photo|video|media|admin
            created_at  INTEGER,
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS replacements (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id INTEGER NOT NULL,
            find    TEXT NOT NULL,
            repl    TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (rule_id) REFERENCES rules(id) ON DELETE CASCADE
        );

        -- maps a forwarded source message to the copies made in destinations,
        -- so deletions/edits at the source can be mirrored.
        CREATE TABLE IF NOT EXISTS fwd_map (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id   INTEGER NOT NULL,
            src_chat  INTEGER NOT NULL,
            src_msg   INTEGER NOT NULL,
            dst_chat  INTEGER NOT NULL,
            dst_msg   INTEGER NOT NULL,
            FOREIGN KEY (rule_id) REFERENCES rules(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_fwd_src ON fwd_map (src_chat, src_msg);

        CREATE TABLE IF NOT EXISTS chats (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id INTEGER NOT NULL,
            role    TEXT NOT NULL,          -- 'source' | 'destination'
            chat_id INTEGER NOT NULL,       -- resolved peer id (e.g. -100...)
            title   TEXT,
            raw     TEXT,                   -- what the user typed
            FOREIGN KEY (rule_id) REFERENCES rules(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS keywords (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id INTEGER NOT NULL,
            kind    TEXT NOT NULL,          -- 'whitelist' | 'blacklist'
            word    TEXT NOT NULL,
            FOREIGN KEY (rule_id) REFERENCES rules(id) ON DELETE CASCADE
        );
        """
    )
    _conn.commit()
    _migrate()


def _migrate() -> None:
    """Add newer columns to an existing rules table if they're missing."""
    have = {r["name"] for r in _conn.execute("PRAGMA table_info(rules)").fetchall()}
    for col, ddl in (
        ("delay", "delay INTEGER NOT NULL DEFAULT 0"),
        ("url_preview", "url_preview INTEGER NOT NULL DEFAULT 1"),
        ("remove_links", "remove_links INTEGER NOT NULL DEFAULT 0"),
        ("sync_deletes", "sync_deletes INTEGER NOT NULL DEFAULT 0"),
        ("content_mode", "content_mode TEXT NOT NULL DEFAULT 'all'"),
    ):
        if col not in have:
            _conn.execute(f"ALTER TABLE rules ADD COLUMN {ddl}")
    _conn.commit()


# ---------------------------------------------------------------- users
def get_user(user_id: int) -> Optional[sqlite3.Row]:
    return _conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def ensure_user(user_id: int) -> sqlite3.Row:
    row = get_user(user_id)
    if row is None:
        _conn.execute(
            "INSERT INTO users (user_id, created_at) VALUES (?, ?)",
            (user_id, int(time.time())),
        )
        _conn.commit()
        row = get_user(user_id)
    return row


def set_session(user_id: int, phone: str, session: str) -> None:
    ensure_user(user_id)
    _conn.execute(
        "UPDATE users SET phone=?, session=?, authorized=1 WHERE user_id=?",
        (phone, session, user_id),
    )
    _conn.commit()


def clear_user(user_id: int) -> None:
    _conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))
    _conn.commit()


def set_forwarding(user_id: int, active: bool) -> None:
    _conn.execute(
        "UPDATE users SET forwarding_active=? WHERE user_id=?",
        (1 if active else 0, user_id),
    )
    _conn.commit()


def set_active_rule(user_id: int, rule_id: Optional[int]) -> None:
    _conn.execute("UPDATE users SET active_rule_id=? WHERE user_id=?", (rule_id, user_id))
    _conn.commit()


def all_authorized_users() -> list[sqlite3.Row]:
    return _conn.execute("SELECT * FROM users WHERE authorized=1").fetchall()


# ---------------------------------------------------------------- rules
def add_rule(user_id: int, name: str) -> int:
    cur = _conn.execute(
        "INSERT INTO rules (user_id, name, created_at) VALUES (?, ?, ?)",
        (user_id, name, int(time.time())),
    )
    _conn.commit()
    return cur.lastrowid


def get_rule(rule_id: int) -> Optional[sqlite3.Row]:
    return _conn.execute("SELECT * FROM rules WHERE id=?", (rule_id,)).fetchone()


def get_rules(user_id: int) -> list[sqlite3.Row]:
    return _conn.execute(
        "SELECT * FROM rules WHERE user_id=? ORDER BY id", (user_id,)
    ).fetchall()


def get_active_rules(user_id: int) -> list[sqlite3.Row]:
    return _conn.execute(
        "SELECT * FROM rules WHERE user_id=? AND active=1", (user_id,)
    ).fetchall()


def delete_rule(rule_id: int) -> None:
    _conn.execute("DELETE FROM rules WHERE id=?", (rule_id,))
    _conn.commit()


def rename_rule(rule_id: int, name: str) -> None:
    _conn.execute("UPDATE rules SET name=? WHERE id=?", (name, rule_id))
    _conn.commit()


def toggle_rule(rule_id: int) -> int:
    _conn.execute("UPDATE rules SET active = 1 - active WHERE id=?", (rule_id,))
    _conn.commit()
    return get_rule(rule_id)["active"]


def set_copy_mode(rule_id: int, mode: str) -> None:
    _conn.execute("UPDATE rules SET copy_mode=? WHERE id=?", (mode, rule_id))
    _conn.commit()


_SETTING_COLS = {"delay", "url_preview", "remove_links", "sync_deletes"}


def set_setting(rule_id: int, key: str, value: int) -> None:
    if key not in _SETTING_COLS:
        raise ValueError(f"unknown setting {key}")
    _conn.execute(f"UPDATE rules SET {key}=? WHERE id=?", (int(value), rule_id))
    _conn.commit()


def set_content_mode(rule_id: int, mode: str) -> None:
    _conn.execute("UPDATE rules SET content_mode=? WHERE id=?", (mode, rule_id))
    _conn.commit()


# ---------------------------------------------------------------- fwd_map (delete-sync)
def record_map(rule_id: int, src_chat: int, src_msg: int, dst_chat: int, dst_msg: int) -> None:
    _conn.execute(
        "INSERT INTO fwd_map (rule_id, src_chat, src_msg, dst_chat, dst_msg) "
        "VALUES (?, ?, ?, ?, ?)",
        (rule_id, src_chat, src_msg, dst_chat, dst_msg),
    )
    _conn.commit()


def pop_maps(src_chat: int, src_msg: int) -> list[sqlite3.Row]:
    """Return and delete all mappings for a given source message."""
    rows = _conn.execute(
        "SELECT * FROM fwd_map WHERE src_chat=? AND src_msg=?", (src_chat, src_msg)
    ).fetchall()
    if rows:
        _conn.execute(
            "DELETE FROM fwd_map WHERE src_chat=? AND src_msg=?", (src_chat, src_msg)
        )
        _conn.commit()
    return rows


# ---------------------------------------------------------------- replacements
def add_replacement(rule_id: int, find: str, repl: str) -> None:
    _conn.execute(
        "INSERT INTO replacements (rule_id, find, repl) VALUES (?, ?, ?)",
        (rule_id, find, repl),
    )
    _conn.commit()


def get_replacements(rule_id: int) -> list[sqlite3.Row]:
    return _conn.execute(
        "SELECT * FROM replacements WHERE rule_id=? ORDER BY id", (rule_id,)
    ).fetchall()


def clear_replacements(rule_id: int) -> None:
    _conn.execute("DELETE FROM replacements WHERE rule_id=?", (rule_id,))
    _conn.commit()


# ---------------------------------------------------------------- chats
def add_chat(rule_id: int, role: str, chat_id: int, title: str, raw: str) -> bool:
    exists = _conn.execute(
        "SELECT 1 FROM chats WHERE rule_id=? AND role=? AND chat_id=?",
        (rule_id, role, chat_id),
    ).fetchone()
    if exists:
        return False
    _conn.execute(
        "INSERT INTO chats (rule_id, role, chat_id, title, raw) VALUES (?, ?, ?, ?, ?)",
        (rule_id, role, chat_id, title, raw),
    )
    _conn.commit()
    return True


def get_chats(rule_id: int, role: str) -> list[sqlite3.Row]:
    return _conn.execute(
        "SELECT * FROM chats WHERE rule_id=? AND role=? ORDER BY id", (rule_id, role)
    ).fetchall()


def get_chat_ids(rule_id: int, role: str) -> list[int]:
    rows = _conn.execute(
        "SELECT chat_id FROM chats WHERE rule_id=? AND role=?", (rule_id, role)
    ).fetchall()
    return [r["chat_id"] for r in rows]


def remove_chat(rule_id: int, role: str, chat_id: int) -> bool:
    cur = _conn.execute(
        "DELETE FROM chats WHERE rule_id=? AND role=? AND chat_id=?",
        (rule_id, role, chat_id),
    )
    _conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------- keywords
def add_keyword(rule_id: int, kind: str, word: str) -> None:
    _conn.execute(
        "INSERT INTO keywords (rule_id, kind, word) VALUES (?, ?, ?)",
        (rule_id, kind, word.lower()),
    )
    _conn.commit()


def get_keywords(rule_id: int, kind: str) -> list[str]:
    rows = _conn.execute(
        "SELECT word FROM keywords WHERE rule_id=? AND kind=? ORDER BY word",
        (rule_id, kind),
    ).fetchall()
    return [r["word"] for r in rows]


def clear_keywords(rule_id: int, kind: str) -> None:
    _conn.execute("DELETE FROM keywords WHERE rule_id=? AND kind=?", (rule_id, kind))
    _conn.commit()
