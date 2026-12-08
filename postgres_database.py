"""PostgreSQL persistence adapter for the moon-sighting monitor."""
from __future__ import annotations

import threading

from storage import Database


class PostgreSQLConfigurationError(RuntimeError):
    pass


class _PostgresConnection:
    """Keep Database's SQLite-style transaction usage while using psycopg."""

    def __init__(self, connection, psycopg=None, database_url=None, row_factory=None):
        self.raw = connection
        self._psycopg = psycopg
        self._database_url = database_url
        self._row_factory = row_factory

    def execute(self, query, params=None):
        for attempt in range(2):
            self._ensure_connected()
            try:
                return self.raw.execute(query.replace("?", "%s"), params)
            except Exception as exc:
                if attempt == 0 and self._is_connection_error(exc):
                    self.reconnect()
                    continue
                raise

    def executemany(self, query, params):
        for attempt in range(2):
            self._ensure_connected()
            try:
                return self.raw.cursor().executemany(
                    query.replace("?", "%s"), params)
            except Exception as exc:
                if attempt == 0 and self._is_connection_error(exc):
                    self.reconnect()
                    continue
                raise

    def executescript(self, script):
        # psycopg accepts a sequence of semicolon-separated SQL statements.
        return self.execute(script)

    def commit(self):
        for attempt in range(2):
            self._ensure_connected()
            try:
                self.raw.commit()
                return
            except Exception as exc:
                if attempt == 0 and self._is_connection_error(exc):
                    self.reconnect()
                    continue
                raise

    def _ensure_connected(self):
        if getattr(self.raw, "closed", False):
            self.reconnect()

    def _is_connection_error(self, exc):
        if self._psycopg is not None:
            return isinstance(exc, self._psycopg.OperationalError)
        return False

    def reconnect(self):
        if not self._psycopg or not self._database_url:
            raise RuntimeError("PostgreSQL connection cannot be re-established")
        try:
            self.raw.close()
        except Exception:
            pass
        self.raw = self._psycopg.connect(
            self._database_url,
            row_factory=self._row_factory,
            connect_timeout=10,
            application_name="moon-sighting-monitor",
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self.commit()
        else:
            # Do not reconnect after an interrupted query.
            # Roll back only if the connection is still usable.
            try:
                if not getattr(self.raw, "closed", False):
                    self.raw.rollback()
            except Exception:
                pass

        return False

    def close(self):
        self.raw.close()


class PostgresDatabase(Database):
    def __init__(self, database_url):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise PostgreSQLConfigurationError(
                "PostgreSQL support requires psycopg; run pip install -r requirements.txt") from exc

        if not database_url:
            raise PostgreSQLConfigurationError("DATABASE_URL is required for DATABASE_PROVIDER=postgres")
        try:
            raw_connection = psycopg.connect(
                    database_url,
                    row_factory=dict_row,
                    connect_timeout=10,
                    application_name="moon-sighting-monitor",
                    options="-c lock_timeout=5s -c statement_timeout=60000"
                )
        except psycopg.Error as exc:
            raise PostgreSQLConfigurationError(f"Unable to connect to PostgreSQL: {exc}") from exc

        self._psycopg = psycopg
        self.conn = _PostgresConnection(
            raw_connection,
            psycopg=psycopg,
            database_url=database_url,
            row_factory=dict_row,
        )
        self.lock = threading.RLock()
        self.init()

    def init(self):
        """Create the current application schema on a fresh PostgreSQL database."""
        with self.lock, self.conn:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS schema_migrations(
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS state(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS users(
                    chat_id BIGINT PRIMARY KEY, user_id BIGINT NOT NULL DEFAULT 0,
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
                    timezone TEXT NOT NULL DEFAULT 'Africa/Lagos',
                    language TEXT NOT NULL DEFAULT 'en',
                    registered_at TEXT NOT NULL DEFAULT '',
                    username TEXT, first_name TEXT, last_name TEXT, display_name TEXT,
                    language_code TEXT, is_bot INTEGER NOT NULL DEFAULT 0,
                    private_chat_id BIGINT, first_interaction_at TEXT,
                    last_interaction_at TEXT, last_interaction_type TEXT,
                    last_command TEXT, last_known_chat_type TEXT,
                    account_status TEXT NOT NULL DEFAULT 'active',
                    moon_sighting_subscription INTEGER NOT NULL DEFAULT 0,
                    privacy_notice_accepted INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS posts(
                    post_id TEXT PRIMARY KEY, url TEXT, text TEXT NOT NULL DEFAULT '',
                    published_at TEXT, score INTEGER NOT NULL DEFAULT 0,
                    matched TEXT NOT NULL DEFAULT '', seen_at TEXT NOT NULL DEFAULT '',
                    title TEXT, description TEXT, raw_response TEXT, source_account TEXT);
                CREATE TABLE IF NOT EXISTS declarations(
                    id BIGSERIAL PRIMARY KEY, post_id TEXT UNIQUE NOT NULL DEFAULT '',
                    month TEXT NOT NULL DEFAULT '', first_day TEXT,
                    verification TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS deliveries(
                    kind TEXT NOT NULL DEFAULT '', event_key TEXT NOT NULL DEFAULT '',
                    chat_id BIGINT NOT NULL DEFAULT 0, sent_at TEXT NOT NULL DEFAULT '',
                    scheduled_at TEXT NOT NULL DEFAULT '',
                    attempted_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'sent',
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    error_code TEXT,
                    recipient TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(kind, event_key, chat_id));
                CREATE TABLE IF NOT EXISTS worship_reminder_completions(
                    user_id BIGINT NOT NULL, reminder_id TEXT NOT NULL,
                    local_date TEXT NOT NULL, completed_at TEXT NOT NULL,
                    PRIMARY KEY(user_id, reminder_id, local_date));
                CREATE TABLE IF NOT EXISTS processed_updates(
                    update_id BIGINT PRIMARY KEY, received_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS activity(
                    id BIGSERIAL PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS calendar_audit(
                    id BIGSERIAL PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '',
                    administrator_id BIGINT, previous_pair TEXT,
                    new_pair TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
                    source TEXT, declaration_link TEXT);
                CREATE TABLE IF NOT EXISTS calendar_initializations(
                    initialization_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'NOT_STARTED', started_at TEXT,
                    last_attempt_at TEXT, attempt_number INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 10, next_retry_at TEXT,
                    last_rss_fetch_status TEXT, last_http_status INTEGER,
                    last_candidate_post_id TEXT, last_candidate_score INTEGER,
                    llm_verification_status TEXT, verification_confidence REAL,
                    verification_response TEXT, failure_reason TEXT,
                    final_calendar_anchor TEXT, administrator_review_status TEXT,
                    completion_at TEXT, updated_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS workflow_events(
                    id BIGSERIAL PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '',
                    initialization_id TEXT, level TEXT NOT NULL DEFAULT '',
                    component TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL DEFAULT '',
                    telegram_update_id BIGINT, candidate_post_id TEXT,
                    attempt_number INTEGER, result TEXT, error_code TEXT,
                    duration_ms INTEGER, message TEXT);
                CREATE INDEX IF NOT EXISTS idx_users_announcements ON users(announcements);
                CREATE INDEX IF NOT EXISTS idx_users_reminders ON users(reminders);
            """)
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(1,?) "
                "ON CONFLICT (version) DO NOTHING", (self.now(),))
            # Safe additive migration for databases created by earlier releases.
            for column in ("worship_reminders", "sunnah_fasting_reminders",
                           "prayer_reminders", "duha_tahajjud_reminders",
                           "khaf_thursday_reminders", "khaf_friday_reminders"):
                self.conn.execute(
                    f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {column} INTEGER NOT NULL DEFAULT 0")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(2,?) "
                "ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute(
                "UPDATE users SET fasting_reminders=reminders "
                "WHERE fasting_reminders=0 AND reminders=1")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(3,?) "
                "ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS "
                "scheduled_at TEXT NOT NULL DEFAULT ''")
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS "
                "attempted_at TEXT NOT NULL DEFAULT ''")
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS "
                "status TEXT NOT NULL DEFAULT 'sent'")
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS "
                "attempt_count INTEGER NOT NULL DEFAULT 1")
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS error_code TEXT")
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS "
                "recipient TEXT NOT NULL DEFAULT ''")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_deliveries_scheduled_at "
                "ON deliveries(scheduled_at)")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(4,?) "
                "ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute("SET lock_timeout = '5s'")


    def claim_update(self, update_id):
        with self.lock:
            try:
                with self.conn:
                    self.conn.execute("INSERT INTO processed_updates(update_id,received_at) VALUES(?,?)",
                                      (int(update_id), self.now()))
                return True
            except self._psycopg.IntegrityError:
                return False

    def health_check(self):
        with self.lock:
            self.conn.execute("SELECT 1").fetchone()
            return True
