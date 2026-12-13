"""SQLite persistence with idempotency keys for service recovery."""
from __future__ import annotations

import sqlite3
import threading
import os
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


logger = logging.getLogger(__name__)


class Database:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.RLock()
        self._init_state_cache()
        self.init()

    # State is read on virtually every scheduler tick and command.  Most keys
    # are configuration/anchor values and are safe to retain until this process
    # changes them.  Coordination keys get a short, deliberately separate TTL.
    _VOLATILE_STATE_KEYS = {
        "monitoring",
        "telegram_offset",
        "pending_declaration",
        "pending_initialization_confirmation",
    }
    _VOLATILE_STATE_PREFIXES = ("declaration_rss:", "pending_admin_action:")

    def _init_state_cache(self):
        """Initialise only local structures; never pre-load the state table."""
        self._state_cache = {}
        # Process-local invalidation for the dashboard schedule projection.
        # Durable delivery idempotency does not depend on this counter.
        self._schedule_revision = 0
        self._state_cache_stats = {
            "get_calls": 0,
            "hits": 0,
            "misses": 0,
            "queries": 0,
            "invalidations": 0,
            "fresh_reads": 0,
        }
        try:
            self._volatile_state_ttl = max(
                0.0, float(os.getenv("STATE_CACHE_VOLATILE_TTL_SECONDS", "5")))
        except ValueError:
            self._volatile_state_ttl = 5.0
            logger.warning("Invalid STATE_CACHE_VOLATILE_TTL_SECONDS; using 5 seconds")

    def _state_ttl(self, key):
        if key in self._VOLATILE_STATE_KEYS or key.startswith(self._VOLATILE_STATE_PREFIXES):
            return self._volatile_state_ttl
        return None

    def _cache_state(self, key, value):
        ttl = self._state_ttl(key)
        expires_at = None if ttl is None else time.monotonic() + ttl
        self._state_cache[key] = (value, expires_at)

    def state_cache_stats(self):
        """Return local state-cache counters without querying the database."""
        with self.lock:
            return dict(self._state_cache_stats)

    def log_state_cache_stats(self):
        """Emit cache diagnostics for operations dashboards or troubleshooting."""
        stats = self.state_cache_stats()
        logger.info("state cache stats: %s", stats)
        return stats

    def init(self):
        with self.lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS schema_migrations(
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS state(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS users(
                    chat_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL DEFAULT 0,
                    announcements INTEGER NOT NULL DEFAULT 0,
                    reminders INTEGER NOT NULL DEFAULT 0,
                    reminder_days TEXT NOT NULL DEFAULT '13,14',
                    daily_hijri INTEGER NOT NULL DEFAULT 0,
                    fasting_reminders INTEGER NOT NULL DEFAULT 0,
                    worship_reminders INTEGER NOT NULL DEFAULT 0,
                    sunnah_fasting_reminders INTEGER NOT NULL DEFAULT 0,
                    prayer_reminders INTEGER NOT NULL DEFAULT 0,
                    duha_tahajjud_reminders INTEGER NOT NULL DEFAULT 0,
                    khaf_thursday_reminders INTEGER NOT NULL DEFAULT 0,
                    khaf_friday_reminders INTEGER NOT NULL DEFAULT 0,
                    baqarah_reminders INTEGER NOT NULL DEFAULT 0,
                    timezone TEXT NOT NULL DEFAULT 'Africa/Lagos',
                    language TEXT NOT NULL DEFAULT 'en',
                    registered_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS posts(
                    post_id TEXT PRIMARY KEY, url TEXT, text TEXT NOT NULL DEFAULT '',
                    published_at TEXT, score INTEGER NOT NULL DEFAULT 0,
                    matched TEXT NOT NULL DEFAULT '', seen_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS declarations(
                    id INTEGER PRIMARY KEY, post_id TEXT UNIQUE NOT NULL DEFAULT '',
                    month TEXT NOT NULL DEFAULT '', first_day TEXT,
                    verification TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS deliveries(
                    kind TEXT NOT NULL DEFAULT '', event_key TEXT NOT NULL DEFAULT '',
                    chat_id INTEGER NOT NULL DEFAULT 0, sent_at TEXT NOT NULL DEFAULT '',
                    scheduled_at TEXT NOT NULL DEFAULT '',
                    attempted_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'sent',
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    error_code TEXT,
                    recipient TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '',
                    lease_until TEXT NOT NULL DEFAULT '',
                    next_attempt_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(kind, event_key, chat_id));
                CREATE TABLE IF NOT EXISTS worship_reminder_completions(
                    user_id INTEGER NOT NULL, reminder_id TEXT NOT NULL,
                    local_date TEXT NOT NULL, completed_at TEXT NOT NULL,
                    PRIMARY KEY(user_id, reminder_id, local_date));
                CREATE TABLE IF NOT EXISTS processed_updates(
                    update_id INTEGER PRIMARY KEY, received_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS activity(
                    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS calendar_audit(
                    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '',
                    administrator_id INTEGER, previous_pair TEXT,
                    new_pair TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                    source TEXT, declaration_link TEXT);
                CREATE TABLE IF NOT EXISTS calendar_initializations(
                    initialization_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'NOT_STARTED',
                    started_at TEXT,
                    last_attempt_at TEXT,
                    attempt_number INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 10,
                    next_retry_at TEXT,
                    last_rss_fetch_status TEXT,
                    last_http_status INTEGER,
                    last_candidate_post_id TEXT,
                    last_candidate_score INTEGER,
                    llm_verification_status TEXT,
                    verification_confidence REAL,
                    verification_response TEXT,
                    failure_reason TEXT,
                    final_calendar_anchor TEXT,
                    administrator_review_status TEXT,
                    completion_at TEXT,
                    updated_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS month_end_decisions(
                    decision_id TEXT PRIMARY KEY, month TEXT NOT NULL, year INTEGER NOT NULL,
                    current_day INTEGER NOT NULL, proposed_day INTEGER NOT NULL,
                    proposed_month TEXT NOT NULL, proposed_year INTEGER NOT NULL,
                    proposed_gregorian TEXT NOT NULL, alternative_day INTEGER NOT NULL,
                    alternative_month TEXT NOT NULL, alternative_year INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING_REVIEW', reason TEXT NOT NULL DEFAULT '',
                    rss_status TEXT NOT NULL DEFAULT '', announcement_post_id TEXT,
                    announcement_link TEXT, evidence TEXT, created_at TEXT NOT NULL,
                    review_deadline TEXT NOT NULL, reviewed_by INTEGER, reviewed_at TEXT,
                    previous_decision TEXT, finalized_at TEXT, notification_status TEXT NOT NULL DEFAULT 'PENDING');
                CREATE TABLE IF NOT EXISTS workflow_events(
                    id INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL DEFAULT '',
                    initialization_id TEXT,
                    level TEXT NOT NULL DEFAULT '',
                    component TEXT NOT NULL DEFAULT '',
                    event_type TEXT NOT NULL DEFAULT '',
                    telegram_update_id INTEGER,
                    candidate_post_id TEXT,
                    attempt_number INTEGER,
                    result TEXT,
                    error_code TEXT,
                    duration_ms INTEGER,
                    message TEXT);
                CREATE TABLE IF NOT EXISTS scheduler_locks(
                    name TEXT PRIMARY KEY, holder TEXT NOT NULL,
                    expires_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_users_announcements ON users(announcements);
                CREATE INDEX IF NOT EXISTS idx_users_reminders ON users(reminders);
            """)
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(1,?) ON CONFLICT(version) DO NOTHING",
                (self.now(),))
            delivery_columns = {
                row["name"] for row in self.conn.execute(
                    "PRAGMA table_info(deliveries)").fetchall()
            }
            delivery_migrations = {
                "scheduled_at": "TEXT NOT NULL DEFAULT ''",
                "attempted_at": "TEXT NOT NULL DEFAULT ''",
                "status": "TEXT NOT NULL DEFAULT 'sent'",
                "attempt_count": "INTEGER NOT NULL DEFAULT 1",
                "error_code": "TEXT",
                "recipient": "TEXT NOT NULL DEFAULT ''",
                "payload": "TEXT NOT NULL DEFAULT ''",
                "lease_until": "TEXT NOT NULL DEFAULT ''",
                "next_attempt_at": "TEXT NOT NULL DEFAULT ''",
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            }
            for column, definition in delivery_migrations.items():
                if column not in delivery_columns:
                    self.conn.execute(
                        f"ALTER TABLE deliveries ADD COLUMN {column} {definition}")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_deliveries_scheduled_at "
                "ON deliveries(scheduled_at)")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_deliveries_claimable "
                "ON deliveries(status,scheduled_at,lease_until)")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(4,?) "
                "ON CONFLICT(version) DO NOTHING",
                (self.now(),))
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_month_end_pending ON month_end_decisions(status,review_deadline)")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(5,?) ON CONFLICT(version) DO NOTHING",
                (self.now(),))
            user_columns = {
                row["name"] for row in self.conn.execute("PRAGMA table_info(users)").fetchall()
            }
            migrations = {
                "daily_hijri": "INTEGER NOT NULL DEFAULT 0",
                "fasting_reminders": "INTEGER NOT NULL DEFAULT 0",
                "worship_reminders": "INTEGER NOT NULL DEFAULT 0",
                "sunnah_fasting_reminders": "INTEGER NOT NULL DEFAULT 0",
                "prayer_reminders": "INTEGER NOT NULL DEFAULT 0",
                "duha_tahajjud_reminders": "INTEGER NOT NULL DEFAULT 0",
                "khaf_thursday_reminders": "INTEGER NOT NULL DEFAULT 0",
                "khaf_friday_reminders": "INTEGER NOT NULL DEFAULT 0",
                "baqarah_reminders": "INTEGER NOT NULL DEFAULT 0",
                "language": "TEXT NOT NULL DEFAULT 'en'",
                "username": "TEXT",
                "first_name": "TEXT",
                "last_name": "TEXT",
                "display_name": "TEXT",
                "language_code": "TEXT",
                "is_bot": "INTEGER NOT NULL DEFAULT 0",
                "private_chat_id": "INTEGER",
                "first_interaction_at": "TEXT",
                "last_interaction_at": "TEXT",
                "last_interaction_type": "TEXT",
                "last_command": "TEXT",
                "last_known_chat_type": "TEXT",
                "account_status": "TEXT NOT NULL DEFAULT 'active'",
                "timezone": "TEXT NOT NULL DEFAULT 'Africa/Lagos'",
                "moon_sighting_subscription": "INTEGER NOT NULL DEFAULT 0",
                "privacy_notice_accepted": "INTEGER NOT NULL DEFAULT 0",
            }
            for column, definition in migrations.items():
                if column not in user_columns:
                    self.conn.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
            post_columns = {
                row["name"] for row in self.conn.execute("PRAGMA table_info(posts)").fetchall()
            }
            post_migrations = {
                "title": "TEXT",
                "description": "TEXT",
                "raw_response": "TEXT",
                "source_account": "TEXT",
            }
            for column, definition in post_migrations.items():
                if column not in post_columns:
                    self.conn.execute(f"ALTER TABLE posts ADD COLUMN {column} {definition}")
            self.conn.execute(
                "UPDATE users SET fasting_reminders=reminders "
                "WHERE fasting_reminders=0 AND reminders=1")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(2,?) ON CONFLICT(version) DO NOTHING",
                (self.now(),))
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(3,?) ON CONFLICT(version) DO NOTHING",
                (self.now(),))
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(6,?) ON CONFLICT(version) DO NOTHING",
                (self.now(),))
            self.conn.commit()

    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    def set_state(self, k, v):
        started = time.monotonic()
        logger.info("storage.state.write.started key=%s destination=database", k)
        try:
            with self.lock:
                with self.conn:
                    self.conn.execute(
                        "INSERT INTO state VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                        (k, v, self.now()))
                # Only expose the new value after the transaction has committed,
                # while still excluding readers from an old-cache/new-DB gap.
                self._cache_state(k, v)
            logger.info("storage.state.write.succeeded key=%s destination=database duration_ms=%d",
                        k, round((time.monotonic() - started) * 1000))
        except Exception:
            logger.exception("storage.state.write.failed key=%s destination=database duration_ms=%d",
                             k, round((time.monotonic() - started) * 1000))
            raise

    def get_state(self, k, *, fresh=False):
        """Return a state value, optionally bypassing the process-local cache.

        ``fresh=True`` is for correctness-sensitive coordination reads.  It
        always queries the database and refreshes the local entry after a
        successful query; a database error is propagated and leaves the old
        entry untouched.
        """
        started = time.monotonic()
        try:
            with self.lock:
                self._state_cache_stats["get_calls"] += 1
                if fresh:
                    self._state_cache_stats["fresh_reads"] += 1
                else:
                    cached = self._state_cache.get(k)
                    if cached is not None:
                        value, expires_at = cached
                        if expires_at is None or time.monotonic() < expires_at:
                            self._state_cache_stats["hits"] += 1
                            logger.info("storage.state.read.succeeded key=%s source=memory_cache cache_hit=true found=%s duration_ms=%d",
                                        k, value is not None, round((time.monotonic() - started) * 1000))
                            return value
                        del self._state_cache[k]
                self._state_cache_stats["misses"] += 1
                self._state_cache_stats["queries"] += 1
                logger.info("storage.state.read.cache_miss key=%s source=memory_cache fresh=%s database_fallback=true",
                            k, fresh)
                row = self.conn.execute("SELECT value FROM state WHERE key=?", (k,)).fetchone()
                value = row["value"] if row else None
                # Cache None too: absent keys are often checked on every tick.
                self._cache_state(k, value)
                logger.info("storage.state.read.succeeded key=%s source=database cache_hit=false found=%s duration_ms=%d",
                            k, value is not None, round((time.monotonic() - started) * 1000))
                return value
        except Exception:
            logger.exception("storage.state.read.failed key=%s duration_ms=%d", k,
                             round((time.monotonic() - started) * 1000))
            raise

    def delete_state(self, k):
        """Delete a state key and invalidate its local cached value."""
        started = time.monotonic()
        logger.info("storage.state.delete.started key=%s", k)
        try:
            with self.lock:
                with self.conn:
                    affected = self.conn.execute("DELETE FROM state WHERE key=?", (k,)).rowcount
                invalidated = int(k in self._state_cache)
                self._state_cache.pop(k, None)
                self._state_cache_stats["invalidations"] += invalidated
            logger.info("storage.state.delete.succeeded key=%s affected_rows=%d cache_invalidated=%d duration_ms=%d",
                        k, affected, invalidated, round((time.monotonic() - started) * 1000))
        except Exception:
            logger.exception("storage.state.delete.failed key=%s duration_ms=%d", k,
                             round((time.monotonic() - started) * 1000))
            raise

    def invalidate_state_cache(self, k=None):
        """Discard one key (or all keys) after an external state update."""
        try:
            with self.lock:
                if k is None:
                    invalidated = len(self._state_cache)
                    self._state_cache.clear()
                    scope = "all"
                else:
                    invalidated = int(k in self._state_cache)
                    self._state_cache.pop(k, None)
                    scope = "key"
                self._state_cache_stats["invalidations"] += invalidated
            logger.info("storage.state.cache_invalidated scope=%s key=%s entries=%d", scope, k, invalidated)
            return invalidated
        except Exception:
            logger.exception("storage.state.cache_invalidation_failed scope=%s key=%s", "all" if k is None else "key", k)
            raise

    def log(self, level, message):
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO activity(created_at,level,message) VALUES(?,?,?)",
                              (self.now(), level, message[:2000]))

    def upsert_user(self, chat_id, user_id, profile=None):
        profile = profile or {}
        now = self.now()
        display_name = profile.get("display_name")
        if not display_name:
            display_name = " ".join(part for part in (
                profile.get("first_name"), profile.get("last_name")) if part) or profile.get("username")
        with self.lock, self.conn:
            existing = self.conn.execute(
                "SELECT * FROM users WHERE user_id=? OR chat_id=?", (user_id, chat_id)).fetchone()
            if existing:
                values = {
                    "chat_id": chat_id,
                    "username": profile.get("username", existing["username"]),
                    "first_name": profile.get("first_name", existing["first_name"]),
                    "last_name": profile.get("last_name", existing["last_name"]),
                    "display_name": display_name or existing["display_name"],
                    "language_code": profile.get("language_code", existing["language_code"]),
                    "is_bot": 1 if profile.get("is_bot", False) else existing["is_bot"],
                    "private_chat_id": chat_id if profile.get("chat_type") == "private" else existing["private_chat_id"],
                    "last_interaction_at": now,
                    "last_interaction_type": profile.get("interaction_type", existing["last_interaction_type"]),
                    "last_command": profile.get("last_command", existing["last_command"]),
                    "last_known_chat_type": profile.get("chat_type", existing["last_known_chat_type"]),
                    "account_status": "active",
                }
                self.conn.execute(
                    """UPDATE users SET chat_id=?, username=?, first_name=?, last_name=?,
                    display_name=?, language_code=?, is_bot=?, private_chat_id=?,
                    last_interaction_at=?, last_interaction_type=?, last_command=?,
                    last_known_chat_type=?, account_status=? WHERE chat_id=?""",
                    (values["chat_id"], values["username"], values["first_name"],
                     values["last_name"], values["display_name"], values["language_code"],
                     values["is_bot"], values["private_chat_id"], values["last_interaction_at"],
                     values["last_interaction_type"], values["last_command"],
                     values["last_known_chat_type"], values["account_status"], existing["chat_id"]))
                return
            self.conn.execute(
                """INSERT INTO users(chat_id,user_id,username,first_name,last_name,display_name,
                language_code,is_bot,private_chat_id,registered_at,first_interaction_at,
                last_interaction_at,last_interaction_type,last_command,last_known_chat_type,
                account_status,timezone,announcements,reminders,daily_hijri,fasting_reminders,
                worship_reminders,sunnah_fasting_reminders,prayer_reminders,
                duha_tahajjud_reminders,khaf_thursday_reminders,khaf_friday_reminders,baqarah_reminders,
                moon_sighting_subscription)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (chat_id, user_id, profile.get("username"), profile.get("first_name"),
                 profile.get("last_name"), display_name, profile.get("language_code"),
                 1 if profile.get("is_bot") else 0,
                 chat_id if profile.get("chat_type") == "private" else None,
                 now, now, now, profile.get("interaction_type"),
                 profile.get("last_command"), profile.get("chat_type"), "active",
                 profile.get("timezone", os.getenv("TIMEZONE", "Africa/Lagos")),
                 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1))

    def register_telegram_update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message") if callback else update.get("message")
        source = callback.get("from") if callback else (message or {}).get("from")
        chat = (message or {}).get("chat") or {}
        if not source or not source.get("id"):
            return None
        text = (message or {}).get("text") or ""
        command = text.strip().split()[0].split("@")[0].lower() if text.strip().startswith("/") else None
        profile = {
            "username": source.get("username"),
            "first_name": source.get("first_name"),
            "last_name": source.get("last_name"),
            "language_code": source.get("language_code"),
            "is_bot": source.get("is_bot", False),
            "chat_type": chat.get("type"),
            "interaction_type": "callback" if callback else ("message"),
            "last_command": command if command else (callback.get("data") if callback else None),
        }
        chat_id = chat.get("id")
        if chat_id is not None:
            self.upsert_user(chat_id, source["id"], profile)
        return source["id"]

    def set_user(self, chat_id, field, value):
        if field not in {
            "announcements", "reminders", "reminder_days", "daily_hijri",
            "fasting_reminders", "timezone", "language", "moon_sighting_subscription",
            "privacy_notice_accepted", "worship_reminders", "sunnah_fasting_reminders",
            "prayer_reminders", "duha_tahajjud_reminders",
            "khaf_thursday_reminders", "khaf_friday_reminders", "baqarah_reminders",
        }:
            raise ValueError("invalid preference")
        with self.lock, self.conn:
            self.conn.execute(f"UPDATE users SET {field}=? WHERE chat_id=?", (value, chat_id))
            if field == "fasting_reminders":
                self.conn.execute(
                    "UPDATE users SET reminders=? WHERE chat_id=?", (value, chat_id))
            elif field == "reminders":
                self.conn.execute(
                    "UPDATE users SET fasting_reminders=? WHERE chat_id=?", (value, chat_id))
            # Future occurrences are durable, so disabling a setting must be
            # durable too.  Enabling is picked up by the next schedule job.
            if field == "timezone" or not bool(value):
                kinds = {
                    "daily_hijri": ("daily_hijri", "islamic_new_day"),
                    "fasting_reminders": ("reminder",),
                    "reminders": ("reminder",),
                    "worship_reminders": ("worship_reminder",),
                    "sunnah_fasting_reminders": ("worship_reminder",),
                    "prayer_reminders": ("worship_reminder",),
                    "duha_tahajjud_reminders": ("worship_reminder",),
                    "khaf_thursday_reminders": ("worship_reminder",),
                    "khaf_friday_reminders": ("worship_reminder",),
                    "baqarah_reminders": ("worship_reminder",),
                    "reminder_days": ("reminder",),
                }.get(field)
                if field == "timezone":
                    kinds = ("daily_hijri", "islamic_new_day", "reminder", "worship_reminder")
                if kinds:
                    placeholders = ",".join("?" for _ in kinds)
                    self.conn.execute(
                        f"UPDATE deliveries SET status='cancelled',updated_at=? WHERE chat_id=? "
                        f"AND status IN ('scheduled','failed') AND scheduled_at>? AND kind IN ({placeholders})",
                        (self.now(), chat_id, self.now(), *kinds))
            self._schedule_revision += 1

    def user(self, chat_id):
        with self.lock:
            return self.conn.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()

    def subscribers(self, kind):
        with self.lock:
            columns = {
                "announcement": "announcements",
                "announcement_alert": "announcements",
                "reminder": "fasting_reminders",
                "daily": "daily_hijri",
                "worship": "worship_reminders",
            }
            column = columns.get(kind)
            if not column:
                raise ValueError("invalid subscriber kind")
            return self.conn.execute(f"SELECT * FROM users WHERE {column}=1").fetchall()

    def counts(self):
        with self.lock:
            return dict(self.conn.execute(
                "SELECT COALESCE(sum(announcements),0) announcements,"
                "COALESCE(sum(fasting_reminders),0) fasting_reminders,"
                "COALESCE(sum(reminders),0) reminders,"
                "COALESCE(sum(daily_hijri),0) daily_hijri,"
                "count(*) users FROM users").fetchone())

    def search_users(self, query="", limit=20):
        query = str(query).strip()
        with self.lock:
            if query:
                if query.isdigit():
                    return self.conn.execute(
                        "SELECT * FROM users WHERE user_id=? OR chat_id=? OR username=? "
                        "ORDER BY last_interaction_at DESC LIMIT ?",
                        (int(query), int(query), query, max(1, int(limit)))).fetchall()
                needle = f"%{query}%"
                return self.conn.execute(
                    "SELECT * FROM users WHERE username LIKE ? OR display_name LIKE ? "
                    "OR first_name LIKE ? OR last_name LIKE ? "
                    "ORDER BY last_interaction_at DESC LIMIT ?",
                    (needle, needle, needle, needle, max(1, int(limit)))).fetchall()
            return self.conn.execute(
                "SELECT * FROM users ORDER BY last_interaction_at DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()

    def log_event(self, level="INFO", component="service", event_type="event",
                  initialization_id=None, telegram_update_id=None, candidate_post_id=None,
                  attempt_number=None, result=None, error_code=None, duration_ms=None,
                  message=""):
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO workflow_events(created_at,initialization_id,level,component,event_type,
                telegram_update_id,candidate_post_id,attempt_number,result,error_code,duration_ms,message)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.now(), initialization_id, level, component, event_type,
                 telegram_update_id, candidate_post_id, attempt_number, result,
                 error_code, duration_ms, str(message)[:2000]))
            if event_type in {"calendar_initialization", "rss_fetch", "llm_verification",
                              "admin_confirm", "retry_exhausted", "restart_recovery"}:
                self.conn.execute(
                    "INSERT INTO activity(created_at,level,message) VALUES(?,?,?)",
                    (self.now(), level, f"[{component}/{event_type}] {str(message)[:1800]}"))

    def recent_events(self, limit=20):
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM workflow_events ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()

    def add_calendar_audit(self, administrator_id, previous_pair, new_pair,
                           reason="Administrator correction", source=None,
                           declaration_link=None):
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO calendar_audit(created_at,administrator_id,previous_pair,"
                "new_pair,reason,source,declaration_link) VALUES(?,?,?,?,?,?,?)",
                (self.now(), administrator_id, previous_pair, new_pair,
                 reason, source, declaration_link))

    def calendar_history(self, limit=10):
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM calendar_audit ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()

    def active_initialization(self):
        with self.lock:
            return self.conn.execute(
                """SELECT * FROM calendar_initializations
                WHERE status NOT IN ('CONFIRMED','CANCELLED','FAILED_RETRY_LIMIT')
                ORDER BY updated_at DESC LIMIT 1""").fetchone()

    def initialization_status(self):
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM calendar_initializations ORDER BY updated_at DESC LIMIT 1").fetchone()

    def create_initialization(self, initialization_id, max_attempts):
        now = self.now()
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO calendar_initializations
                (initialization_id,status,started_at,attempt_number,max_attempts,updated_at)
                VALUES(?,?,?,?,?,?)""",
                (initialization_id, "RUNNING", now, 0, max_attempts, now))

    def update_initialization(self, initialization_id, **values):
        allowed = {
            "status", "started_at", "last_attempt_at", "attempt_number", "max_attempts",
            "next_retry_at", "last_rss_fetch_status", "last_http_status",
            "last_candidate_post_id", "last_candidate_score", "llm_verification_status",
            "verification_confidence", "verification_response", "failure_reason",
            "final_calendar_anchor", "administrator_review_status", "completion_at",
        }
        fields = {key: value for key, value in values.items() if key in allowed}
        if not fields:
            return
        fields["updated_at"] = self.now()
        assignments = ", ".join(f"{key}=?" for key in fields)
        params = list(fields.values()) + [initialization_id]
        with self.lock, self.conn:
            self.conn.execute(
                f"UPDATE calendar_initializations SET {assignments} WHERE initialization_id=?",
                params)

    def save_post(self, post, score):
        with self.lock, self.conn:
            row = self.conn.execute(
                """INSERT INTO posts
                (post_id,url,text,published_at,score,matched,seen_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(post_id) DO NOTHING""",
                (str(post.get("id")), post.get("link"), post.get("text", ""),
                 post.get("pubDate"), score["score"], ",".join(score["matched_keywords"]), self.now()))
            self.conn.execute(
                "UPDATE posts SET title=?,description=?,raw_response=?,source_account=? WHERE post_id=?",
                (post.get("title"), post.get("description"), post.get("raw"),
                 post.get("source_account"), str(post.get("id"))))
            return row.rowcount == 1

    def declaration_exists(self, post_id):
        with self.lock:
            return bool(self.conn.execute("SELECT 1 FROM declarations WHERE post_id=?", (str(post_id),)).fetchone())

    def save_declaration(self, post_id, month, first_day, verification):
        import json
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO declarations(post_id,month,first_day,verification,created_at)"
                " VALUES(?,?,?,?,?) ON CONFLICT(post_id) DO NOTHING",
                (str(post_id), month, first_day, json.dumps(verification), self.now()))

    def active_month_end_decision(self):
        with self.lock:
            return self.conn.execute("""SELECT * FROM month_end_decisions
                WHERE status IN ('PENDING_REVIEW','AWAITING_CONFIRMATION')
                ORDER BY created_at DESC LIMIT 1""").fetchone()

    def month_end_decision(self, decision_id):
        with self.lock:
            return self.conn.execute("SELECT * FROM month_end_decisions WHERE decision_id=?", (decision_id,)).fetchone()

    def create_month_end_decision(self, values):
        columns = ("decision_id","month","year","current_day","proposed_day","proposed_month",
                   "proposed_year","proposed_gregorian","alternative_day","alternative_month",
                   "alternative_year","status","reason","rss_status","announcement_post_id",
                   "announcement_link","evidence","created_at","review_deadline","previous_decision")
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO month_end_decisions(" + ",".join(columns) + ") VALUES(" + ",".join("?" for _ in columns) + ")",
                              tuple(values.get(column) for column in columns))

    def update_month_end_decision(self, decision_id, **values):
        allowed = {"status","reason","rss_status","announcement_post_id","announcement_link","evidence",
                   "reviewed_by","reviewed_at","previous_decision","finalized_at","notification_status"}
        fields = {key:value for key,value in values.items() if key in allowed}
        if not fields: return False
        assignments=", ".join(f"{key}=?" for key in fields)
        with self.lock, self.conn:
            cursor=self.conn.execute(f"UPDATE month_end_decisions SET {assignments} WHERE decision_id=?", list(fields.values())+[decision_id])
            return cursor.rowcount == 1

    def schedule_deliveries(self, deliveries):
        """Insert future occurrences in one transaction, without reviving sent rows.

        A row is ``(kind, event_key, chat_id, scheduled_at, recipient, payload)``.
        The five-field form remains supported for older callers.
        """
        started = time.monotonic()
        now = self.now()
        rows = [tuple(item) + ("",) if len(tuple(item)) == 5 else tuple(item)
                for item in deliveries]
        summary = {"generated": len(rows), "inserted": 0, "updated": 0,
                   "unchanged": 0, "cancelled": 0}
        if not rows:
            self.last_notification_schedule_summary = summary
            logger.info("notification.persistence.schedule.empty generated=0 duration_ms=%d",
                        round((time.monotonic() - started) * 1000))
            return 0
        logger.info("notification.persistence.schedule.started generated=%d", len(rows))
        try:
            with self.lock, self.conn:
                # One set lookup lets reconciliation report useful counts without
                # rewriting every active occurrence on each run.
                existing = {}
                # Keep SQLite's bound-variable limit intact for large audiences.
                for chunk_start in range(0, len(rows), 250):
                    chunk = rows[chunk_start:chunk_start + 250]
                    clauses = " OR ".join("(kind=? AND event_key=? AND chat_id=?)" for _ in chunk)
                    existing.update({
                        (row["kind"], row["event_key"], row["chat_id"]): row
                        for row in self.conn.execute(
                            "SELECT kind,event_key,chat_id,status,scheduled_at,recipient,payload "
                            "FROM deliveries WHERE " + clauses,
                            [value for row in chunk for value in row[:3]]).fetchall()
                    })
                for row in rows:
                    prior = existing.get(row[:3])
                    if prior is None:
                        summary["inserted"] += 1
                    elif prior["status"] in ("cancelled", "skipped"):
                        summary["updated"] += 1
                    elif prior["status"] == "scheduled" and (
                            prior["scheduled_at"], prior["recipient"], prior["payload"]
                    ) != (row[3], row[4], row[5]):
                        summary["updated"] += 1
                    else:
                        summary["unchanged"] += 1
                self.conn.executemany(
                    """INSERT INTO deliveries
                    (kind,event_key,chat_id,scheduled_at,status,attempt_count,recipient,payload,created_at,updated_at)
                    VALUES(?,?,?,?,'scheduled',0,?,?,?,?)
                    ON CONFLICT(kind,event_key,chat_id) DO UPDATE SET
                        scheduled_at=excluded.scheduled_at,
                        recipient=excluded.recipient,
                        payload=excluded.payload,
                        updated_at=excluded.updated_at,
                        status='scheduled'
                    WHERE deliveries.status IN ('cancelled','skipped')
                       OR (deliveries.status='scheduled' AND (
                           deliveries.scheduled_at<>excluded.scheduled_at
                           OR deliveries.recipient<>excluded.recipient
                           OR deliveries.payload<>excluded.payload))""",
                    [row + (now, now) for row in rows],
                )
        except Exception:
            logger.exception("notification.persistence.schedule.failed generated=%d duration_ms=%d", len(rows),
                             round((time.monotonic() - started) * 1000))
            raise
        self.last_notification_schedule_summary = summary
        logger.info("notification.persistence.schedule.succeeded generated=%d inserted=%d updated=%d unchanged=%d duration_ms=%d",
                    len(rows), summary["inserted"], summary["updated"], summary["unchanged"],
                    round((time.monotonic() - started) * 1000))
        return len(rows)

    def next_due_delivery_at(self, now=None):
        """Return the next claimable delivery or retry time without claiming it."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        grace_seconds = max(0, int(os.getenv(
            "NOTIFICATION_DELIVERY_GRACE_SECONDS",
            os.getenv("WORSHIP_REMINDER_GRACE_SECONDS", "900"),
        )))
        oldest_allowed = (now - timedelta(seconds=grace_seconds)).isoformat()
        max_attempts = max(1, int(os.getenv("NOTIFICATION_MAX_ATTEMPTS", "5")))
        try:
            with self.lock, self.conn:
                row = self.conn.execute("""SELECT CASE
                    WHEN status='failed' AND next_attempt_at<>'' AND next_attempt_at>scheduled_at
                        THEN next_attempt_at
                    WHEN status='pending' AND lease_until<>'' AND lease_until>scheduled_at
                        THEN lease_until
                    ELSE scheduled_at END AS dispatch_at
                    FROM deliveries
                    WHERE scheduled_at<>'' AND scheduled_at>=? AND attempt_count<?
                      AND (status IN ('scheduled','failed')
                           OR (status='pending' AND lease_until<>''))
                    ORDER BY dispatch_at,scheduled_at
                    LIMIT 1""", (oldest_allowed, max_attempts)).fetchone()
        except Exception:
            logger.exception("notification.persistence.next_due.failed now_utc=%s",
                             now.isoformat())
            raise
        if not row or not row["dispatch_at"]:
            return None
        try:
            dispatch_at = datetime.fromisoformat(row["dispatch_at"])
        except (TypeError, ValueError):
            logger.exception(
                "notification.persistence.next_due.invalid_timestamp value=%r",
                row["dispatch_at"])
            raise
        return dispatch_at if dispatch_at.tzinfo else dispatch_at.replace(tzinfo=timezone.utc)

    def claim_due_deliveries(self, now=None, batch_size=None, lease_seconds=None):
        """Claim a bounded due batch.  SQLite serializes writers; PostgreSQL
        overrides this with ``FOR UPDATE SKIP LOCKED`` for multi-worker use."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now_text = now.isoformat()
        batch_size = max(1, int(batch_size or os.getenv("NOTIFICATION_BATCH_SIZE", "50")))
        lease = now + timedelta(seconds=max(30, int(lease_seconds or os.getenv("NOTIFICATION_LEASE_SECONDS", "300"))))
        max_attempts = max(1, int(os.getenv("NOTIFICATION_MAX_ATTEMPTS", "5")))
        grace_seconds = max(0, int(os.getenv(
            "NOTIFICATION_DELIVERY_GRACE_SECONDS",
            os.getenv("WORSHIP_REMINDER_GRACE_SECONDS", "900"),
        )))
        oldest_allowed = (now - timedelta(seconds=grace_seconds)).isoformat()
        started = time.monotonic()
        logger.info("notification.persistence.claim.started now_utc=%s batch_size=%d max_attempts=%d",
                    now_text, batch_size, max_attempts)
        try:
            with self.lock, self.conn:
                rows = self.conn.execute("""SELECT kind,event_key,chat_id,scheduled_at,recipient,payload,attempt_count
                FROM deliveries WHERE scheduled_at<>'' AND scheduled_at<=?
                AND scheduled_at>=?
                AND ((status='scheduled') OR (status='failed' AND (next_attempt_at='' OR next_attempt_at<=?))
                     OR (status='pending' AND lease_until<>'' AND lease_until<=?))
                AND attempt_count<? ORDER BY scheduled_at,kind,event_key,chat_id LIMIT ?""",
                    (now_text, oldest_allowed, now_text, now_text, max_attempts, batch_size)).fetchall()
                keys = [(row["kind"], row["event_key"], row["chat_id"]) for row in rows]
                if keys:
                    self.conn.executemany("""UPDATE deliveries SET status='pending',attempt_count=attempt_count+1,
                    attempted_at=?,lease_until=?,error_code=NULL,updated_at=?
                    WHERE kind=? AND event_key=? AND chat_id=?""",
                        [(now_text, lease.isoformat(), now_text) + key for key in keys])
                claimed = []
                for row in rows:
                    row = dict(row)
                    row["attempt_count"] += 1
                    row["lease_until"] = lease.isoformat()
                    claimed.append(row)
        except Exception:
            logger.exception("notification.persistence.claim.failed now_utc=%s batch_size=%d max_attempts=%d duration_ms=%d",
                             now_text, batch_size, max_attempts, round((time.monotonic() - started) * 1000))
            raise
        identifiers = [(row["kind"], row["event_key"], row["chat_id"]) for row in claimed]
        level = logging.INFO if claimed else logging.DEBUG
        logger.log(level, "notification.persistence.claim.succeeded now_utc=%s batch_size=%d max_attempts=%d eligible_rows_observed=%d claimed_rows=%d empty=%s identifiers=%s duration_ms=%d",
                   now_text, batch_size, max_attempts, len(claimed), len(claimed), not bool(claimed), identifiers,
                   round((time.monotonic() - started) * 1000))
        return claimed

    def complete_deliveries(self, outcomes, now=None):
        """Persist a dispatch batch in two bulk statements."""
        started = time.monotonic()
        if not outcomes:
            logger.info("notification.persistence.complete.empty outcomes=0 duration_ms=0")
            return
        now_text = (now or datetime.now(timezone.utc)).isoformat()
        sent = [item for item in outcomes if item[3]]
        failed = [item for item in outcomes if not item[3]]
        logger.info("notification.persistence.complete.started outcomes=%d sent=%d failed=%d", len(outcomes), len(sent), len(failed))
        affected = 0
        try:
            with self.lock, self.conn:
                # Current queue callers include the lease token.  executemany
                # preserves batch writes while rejecting stale workers atomically.
                guarded_sent = [item for item in sent if len(item) > 6 and item[6]]
                legacy_sent = [item for item in sent if item not in guarded_sent]
                guarded_failed = [item for item in failed if len(item) > 6 and item[6]]
                legacy_failed = [item for item in failed if item not in guarded_failed]
                if guarded_sent:
                    cursor = self.conn.executemany("""UPDATE deliveries SET status='sent',sent_at=?,attempted_at=?,lease_until='',error_code=NULL,updated_at=?
                    WHERE kind=? AND event_key=? AND chat_id=? AND status='pending' AND lease_until=?""",
                        [(now_text, now_text, now_text, *item[:3], item[6]) for item in guarded_sent])
                    affected += max(0, cursor.rowcount)
                if legacy_sent:
                    cursor = self.conn.executemany("""UPDATE deliveries SET status='sent',sent_at=?,attempted_at=?,lease_until='',error_code=NULL,updated_at=?
                    WHERE kind=? AND event_key=? AND chat_id=?""",
                        [(now_text, now_text, now_text, *item[:3]) for item in legacy_sent])
                    affected += max(0, cursor.rowcount)
                def failure_params(item, guarded):
                    retry = item[5].isoformat() if len(item) > 5 and hasattr(item[5], "isoformat") else (item[5] if len(item) > 5 else now_text)
                    values = (now_text, retry, item[4] or 'TELEGRAM_ERROR', now_text, *item[:3])
                    return values + ((item[6],) if guarded else ())
                if guarded_failed:
                    cursor = self.conn.executemany("""UPDATE deliveries SET status='failed',attempted_at=?,lease_until='',next_attempt_at=?,error_code=?,updated_at=?
                    WHERE kind=? AND event_key=? AND chat_id=? AND status='pending' AND lease_until=?""",
                        [failure_params(item, True) for item in guarded_failed])
                    affected += max(0, cursor.rowcount)
                if legacy_failed:
                    cursor = self.conn.executemany("""UPDATE deliveries SET status='failed',attempted_at=?,lease_until='',next_attempt_at=?,error_code=?,updated_at=?
                    WHERE kind=? AND event_key=? AND chat_id=?""",
                        [failure_params(item, False) for item in legacy_failed])
                    affected += max(0, cursor.rowcount)
        except Exception:
            logger.exception("notification.persistence.complete.failed outcomes=%d duration_ms=%d", len(outcomes),
                             round((time.monotonic() - started) * 1000))
            raise
        logger.info("notification.persistence.complete.succeeded outcomes=%d affected_rows=%d duration_ms=%d",
                    len(outcomes), affected, round((time.monotonic() - started) * 1000))

    def cancel_future_deliveries(self, chat_id, kinds=None, now=None):
        now_text = (now or datetime.now(timezone.utc)).isoformat()
        kinds = tuple(kinds or ())
        query = "UPDATE deliveries SET status='cancelled',updated_at=? WHERE chat_id=? AND status IN ('scheduled','failed') AND scheduled_at>?"
        params = [now_text, chat_id, now_text]
        if kinds:
            query += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(kinds)
        with self.lock, self.conn:
            return self.conn.execute(query, params).rowcount

    def cancel_future_hijri_deliveries(self, now=None):
        """Invalidate Hijri-derived occurrences in one statement.

        Calendar anchor changes affect every recipient, so iterating users here
        created an avoidable N-update storm.
        """
        started = time.monotonic()
        now_text = (now or datetime.now(timezone.utc)).isoformat()
        logger.info("notification.persistence.cancel_hijri.started now_utc=%s", now_text)
        try:
            with self.lock, self.conn:
                affected = self.conn.execute(
                """UPDATE deliveries SET status='cancelled',updated_at=?
                WHERE status IN ('scheduled','failed') AND scheduled_at>?
                  AND kind IN ('reminder','daily_hijri','islamic_new_day')""",
                    (now_text, now_text)).rowcount
        except Exception:
            logger.exception("notification.persistence.cancel_hijri.failed now_utc=%s duration_ms=%d", now_text,
                             round((time.monotonic() - started) * 1000))
            raise
        logger.info("notification.persistence.cancel_hijri.%s affected_rows=%d duration_ms=%d",
                    "empty" if not affected else "succeeded", affected, round((time.monotonic() - started) * 1000))
        return affected

    def claim_delivery(self, kind, event, chat_id, scheduled_at=None, recipient=""):
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with self.lock, self.conn:
            updated = self.conn.execute(
                """UPDATE deliveries SET status='pending',attempt_count=attempt_count+1,
                attempted_at=?,error_code=NULL
                WHERE kind=? AND event_key=? AND chat_id=?
                AND status IN ('scheduled','failed')""",
                (now_text, kind, event, chat_id),
            )
            if updated.rowcount:
                return True
            cursor = self.conn.execute(
                """INSERT INTO deliveries
                (kind,event_key,chat_id,sent_at,scheduled_at,attempted_at,status,
                attempt_count,recipient)
                VALUES(?,?,?,'',?,?,'pending',1,?)
                ON CONFLICT(kind,event_key,chat_id) DO NOTHING""",
                (kind, event, chat_id, scheduled_at or "", now_text, recipient),
            )
            return cursor.rowcount == 1

    def update_delivery_status(self, kind, event, chat_id, status, error_code=None):
        now = self.now()
        with self.lock, self.conn:
            if status == "sent":
                self.conn.execute(
                    """UPDATE deliveries SET status='sent',sent_at=?,attempted_at=?,
                    error_code=NULL WHERE kind=? AND event_key=? AND chat_id=?""",
                    (now, now, kind, event, chat_id),
                )
            else:
                self.conn.execute(
                    """UPDATE deliveries SET status=?,attempted_at=?,error_code=?
                    WHERE kind=? AND event_key=? AND chat_id=?""",
                    (status, now, error_code, kind, event, chat_id),
                )

    def skip_scheduled_delivery(self, kind, event, chat_id):
        with self.lock, self.conn:
            self.conn.execute(
                """UPDATE deliveries SET status='skipped'
                WHERE kind=? AND event_key=? AND chat_id=? AND status='scheduled'""",
                (kind, event, chat_id),
            )

    def daily_delivery_records(self, start, end):
        with self.lock:
            rows = self.conn.execute(
                """SELECT kind,event_key,chat_id,sent_at,scheduled_at,attempted_at,
                status,attempt_count,error_code,recipient
                FROM deliveries
                WHERE (scheduled_at>=? AND scheduled_at<?)
                   OR (scheduled_at='' AND
                       COALESCE(NULLIF(sent_at,''),attempted_at)>=? AND
                       COALESCE(NULLIF(sent_at,''),attempted_at)<?)
                ORDER BY CASE WHEN scheduled_at='' THEN
                    COALESCE(NULLIF(sent_at,''),attempted_at) ELSE scheduled_at END,
                kind,event_key,chat_id""",
                (start, end, start, end),
            ).fetchall()
            return [dict(row) for row in rows]

    def worship_reminder_was_sent(self, chat_id, reminder_id, local_date):
        with self.lock:
            return bool(self.conn.execute(
                "SELECT 1 FROM deliveries WHERE kind=? AND event_key LIKE ? "
                "AND chat_id=? AND status='sent'",
                ("worship_reminder", f"{reminder_id}:{local_date}:%", chat_id),
            ).fetchone())

    def record_reminder_completion(self, user_id, reminder_id, local_date):
        with self.lock, self.conn:
            cursor = self.conn.execute(
                """INSERT INTO worship_reminder_completions
                (user_id,reminder_id,local_date,completed_at) VALUES(?,?,?,?)
                ON CONFLICT(user_id,reminder_id,local_date) DO NOTHING""",
                (user_id, reminder_id, local_date, self.now()),
            )
            return cursor.rowcount == 1

    def reminder_completion_exists(self, user_id, reminder_id, local_date):
        with self.lock:
            return bool(self.conn.execute(
                """SELECT 1 FROM worship_reminder_completions
                WHERE user_id=? AND reminder_id=? AND local_date=?""",
                (user_id, reminder_id, local_date),
            ).fetchone())

    def release_delivery(self, kind, event, chat_id):
        self.update_delivery_status(kind, event, chat_id, "failed")

    def all_users(self):
        with self.lock:
            return self.conn.execute("SELECT * FROM users").fetchall()

    def claim_scheduler_lock(self, name, holder, expires_at, now=None):
        """Atomically take a short-lived cross-process job lease."""
        now = now or self.now()
        with self.lock, self.conn:
            cursor = self.conn.execute(
                """INSERT INTO scheduler_locks(name,holder,expires_at) VALUES(?,?,?)
                ON CONFLICT(name) DO UPDATE SET holder=excluded.holder,
                    expires_at=excluded.expires_at
                WHERE scheduler_locks.expires_at<=?""",
                (name, holder, expires_at, now))
            return cursor.rowcount == 1

    def release_scheduler_lock(self, name, holder):
        with self.lock, self.conn:
            self.conn.execute(
                "DELETE FROM scheduler_locks WHERE name=? AND holder=?", (name, holder))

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


def create_database(*, migrate=True):
    provider = os.getenv("DATABASE_PROVIDER", "local").strip().lower()
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    if provider == "cloudsync":
        from cloudsync_database import CloudSyncDatabase
        return CloudSyncDatabase()
    if provider in {"postgres", "postgresql"}:
        from postgres_database import PostgresDatabase
        return PostgresDatabase(os.getenv("DATABASE_URL", "").strip(), migrate=migrate)
    if provider != "local":
        raise RuntimeError("Unsupported DATABASE_PROVIDER")
    if app_env == "production":
        raise RuntimeError("Local SQLite fallback is disabled in production")
    path = os.getenv("DATABASE_PATH", str(Path(__file__).resolve().parent / "data" / "monitor.sqlite3"))
    return Database(path)
