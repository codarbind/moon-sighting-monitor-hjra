"""SQLite persistence with idempotency keys for service recovery."""
from __future__ import annotations

import sqlite3
import threading
import os
from datetime import datetime, timezone
from pathlib import Path


class Database:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.RLock()
        self.init()

    def init(self):
        with self.lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS schema_migrations(
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS state(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS users(
                    chat_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                    announcements INTEGER NOT NULL DEFAULT 0,
                    reminders INTEGER NOT NULL DEFAULT 0,
                    reminder_days TEXT NOT NULL DEFAULT '13,14',
                    timezone TEXT NOT NULL DEFAULT 'Africa/Lagos',
                    registered_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS posts(
                    post_id TEXT PRIMARY KEY, url TEXT, text TEXT NOT NULL,
                    published_at TEXT, score INTEGER NOT NULL, matched TEXT NOT NULL,
                    seen_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS declarations(
                    id INTEGER PRIMARY KEY, post_id TEXT UNIQUE NOT NULL,
                    month TEXT NOT NULL, first_day TEXT, verification TEXT NOT NULL,
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries(
                    kind TEXT NOT NULL, event_key TEXT NOT NULL, chat_id INTEGER NOT NULL,
                    sent_at TEXT NOT NULL, PRIMARY KEY(kind, event_key, chat_id));
                CREATE TABLE IF NOT EXISTS processed_updates(
                    update_id INTEGER PRIMARY KEY, received_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS activity(
                    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
                    level TEXT NOT NULL, message TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_users_announcements ON users(announcements);
                CREATE INDEX IF NOT EXISTS idx_users_reminders ON users(reminders);
            """)
            self.conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(1,?)",
                (self.now(),))
            self.conn.commit()

    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    def set_state(self, k, v):
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO state VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (k, v, self.now()))

    def get_state(self, k):
        with self.lock:
            row = self.conn.execute("SELECT value FROM state WHERE key=?", (k,)).fetchone()
            return row[0] if row else None

    def log(self, level, message):
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO activity(created_at,level,message) VALUES(?,?,?)",
                              (self.now(), level, message[:2000]))

    def upsert_user(self, chat_id, user_id):
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO users(chat_id,user_id,registered_at) VALUES(?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET user_id=excluded.user_id",
                (chat_id, user_id, self.now()))

    def set_user(self, chat_id, field, value):
        if field not in {"announcements", "reminders", "reminder_days"}:
            raise ValueError("invalid preference")
        with self.lock, self.conn:
            self.conn.execute(f"UPDATE users SET {field}=? WHERE chat_id=?", (value, chat_id))

    def user(self, chat_id):
        with self.lock:
            return self.conn.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()

    def subscribers(self, kind):
        with self.lock:
            column = "announcements" if kind == "announcement" else "reminders"
            return self.conn.execute(f"SELECT * FROM users WHERE {column}=1").fetchall()

    def counts(self):
        with self.lock:
            return dict(self.conn.execute(
                "SELECT COALESCE(sum(announcements),0) announcements,"
                "COALESCE(sum(reminders),0) reminders,count(*) users FROM users").fetchone())

    def save_post(self, post, score):
        with self.lock, self.conn:
            row = self.conn.execute(
                "INSERT OR IGNORE INTO posts VALUES(?,?,?,?,?,?,?)",
                (str(post.get("id")), post.get("link"), post.get("text", ""),
                 post.get("pubDate"), score["score"], ",".join(score["matched_keywords"]), self.now()))
            return row.rowcount == 1

    def declaration_exists(self, post_id):
        with self.lock:
            return bool(self.conn.execute("SELECT 1 FROM declarations WHERE post_id=?", (str(post_id),)).fetchone())

    def save_declaration(self, post_id, month, first_day, verification):
        import json
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO declarations(post_id,month,first_day,verification,created_at)"
                " VALUES(?,?,?,?,?)",
                (str(post_id), month, first_day, json.dumps(verification), self.now()))

    def claim_delivery(self, kind, event, chat_id):
        with self.lock:
            try:
                with self.conn:
                    self.conn.execute("INSERT INTO deliveries VALUES(?,?,?,?)",
                                      (kind, event, chat_id, self.now()))
                return True
            except sqlite3.IntegrityError:
                return False

    def release_delivery(self, kind, event, chat_id):
        with self.lock, self.conn:
            self.conn.execute(
                "DELETE FROM deliveries WHERE kind=? AND event_key=? AND chat_id=?",
                (kind, event, chat_id))

    def claim_update(self, update_id):
        with self.lock:
            try:
                with self.conn:
                    self.conn.execute("INSERT INTO processed_updates(update_id,received_at) VALUES(?,?)",
                                      (int(update_id), self.now()))
                return True
            except sqlite3.IntegrityError:
                return False

    def health_check(self):
        with self.lock:
            self.conn.execute("SELECT 1").fetchone()
            return True


def create_database():
    provider = os.getenv("DATABASE_PROVIDER", "local").strip().lower()
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    if provider == "cloudsync":
        from cloudsync_database import CloudSyncDatabase
        return CloudSyncDatabase()
    if provider != "local":
        raise RuntimeError("Unsupported DATABASE_PROVIDER")
    if app_env == "production":
        raise RuntimeError("Local SQLite fallback is disabled in production")
    path = os.getenv("DATABASE_PATH", str(Path(__file__).resolve().parent / "data" / "monitor.sqlite3"))
    return Database(path)
