"""PostgreSQL persistence adapter for the moon-sighting monitor."""
from __future__ import annotations

import logging
import os
import threading
import time

from storage import Database

logger = logging.getLogger(__name__)


class PostgreSQLConfigurationError(RuntimeError):
    pass


class _PostgresConnection:
    """Keep the shared persistence API's transaction usage while using psycopg.

    Connection retries are bounded. Once the retry budget is exhausted, the
    adapter stays unavailable until the process is restarted (or explicitly
    reset by calling reset_circuit_breaker()).
    """

    def __init__(
        self,
        connection,
        psycopg=None,
        database_url=None,
        row_factory=None,
        max_retries=5,
        connect_timeout=5,
        backoff_base=1,
        backoff_max=30,
    ):
        self.raw = connection
        self._psycopg = psycopg
        self._database_url = database_url
        self._row_factory = row_factory
        self.max_retries = max(1, int(max_retries))
        self.connect_timeout = max(1, int(connect_timeout))
        self.backoff_base = max(0.1, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self._reconnect_failures = 0
        self._circuit_open = False
        self._reconnect_lock = threading.Lock()

    @property
    def unavailable(self):
        return self._circuit_open

    def execute(self, query, params=None):
        self._ensure_connected()
        try:
            return self.raw.execute(query.replace("?", "%s"), params)
        except Exception as exc:
            if self._is_connection_error(exc):
                self._mark_connection_failed(exc)
                return self.raw.execute(query.replace("?", "%s"), params)
            raise

    def executemany(self, query, params):
        self._ensure_connected()
        try:
            cursor = self.raw.cursor()
            cursor.executemany(query.replace("?", "%s"), params)
            return cursor
        except Exception as exc:
            if self._is_connection_error(exc):
                self._mark_connection_failed(exc)
                cursor = self.raw.cursor()
                cursor.executemany(query.replace("?", "%s"), params)
                return cursor
            raise

    def executescript(self, script):
        # psycopg accepts a sequence of semicolon-separated SQL statements.
        return self.execute(script)

    def commit(self):
        self._ensure_connected()
        try:
            self.raw.commit()
        except Exception as exc:
            if self._is_connection_error(exc):
                self._mark_connection_failed(exc)
            raise

    def _ensure_connected(self):
        if self._circuit_open:
            raise RuntimeError(
                "PostgreSQL connection circuit breaker is open; "
                "connection retries have been stopped. Restart the service "
                "after checking database availability."
            )
        if getattr(self.raw, "closed", False):
            self.reconnect()

    def _is_connection_error(self, exc):
        if self._psycopg is not None:
            return isinstance(exc, self._psycopg.OperationalError)
        return False

    def _mark_connection_failed(self, exc):
        logger.error("PostgreSQL connection lost: %s", exc)
        self.reconnect()

    def reconnect(self):
        if not self._psycopg or not self._database_url:
            self._circuit_open = True
            raise RuntimeError("PostgreSQL connection cannot be re-established")
        with self._reconnect_lock:
            if self._circuit_open:
                raise RuntimeError(
                    "PostgreSQL reconnect circuit breaker is open; retries stopped."
                )
            try:
                self.raw.close()
            except Exception:
                pass

            for attempt in range(1, self.max_retries + 1):
                try:
                    logger.warning(
                        "PostgreSQL reconnect attempt %d/%d",
                        attempt, self.max_retries
                    )
                    self.raw = self._psycopg.connect(
                        self._database_url,
                        row_factory=self._row_factory,
                        connect_timeout=self.connect_timeout,
                        application_name="moon-sighting-monitor",
                    )
                    self._reconnect_failures = 0
                    logger.info("PostgreSQL connection restored")
                    return
                except self._psycopg.OperationalError as exc:
                    self._reconnect_failures += 1
                    logger.error(
                        "PostgreSQL reconnect failed (%d/%d): %s",
                        attempt, self.max_retries, exc
                    )
                    if attempt < self.max_retries:
                        delay = min(
                            self.backoff_base * (2 ** (attempt - 1)),
                            self.backoff_max,
                        )
                        logger.warning("Waiting %.1f seconds before retry", delay)
                        time.sleep(delay)

            self._circuit_open = True
            logger.critical(
                "PostgreSQL reconnect retry limit (%d) exhausted. "
                "Circuit breaker opened; no further automatic attempts.",
                self.max_retries,
            )
            raise RuntimeError(
                f"PostgreSQL unavailable after {self.max_retries} reconnect attempts; "
                "automatic retries stopped."
            )

    def reset_circuit_breaker(self):
        """Explicitly allow another bounded reconnect cycle after an operator check."""
        with self._reconnect_lock:
            self._circuit_open = False
            self._reconnect_failures = 0
            logger.warning("PostgreSQL reconnect circuit breaker manually reset")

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
    def __init__(self, database_url, *, migrate=True):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise PostgreSQLConfigurationError(
                "PostgreSQL support requires psycopg; run pip install -r requirements.txt") from exc

        if not database_url:
            raise PostgreSQLConfigurationError(
                "DATABASE_URL is required for PostgreSQL"
            )

        self._psycopg = psycopg
        self.lock = threading.RLock()
        self._init_state_cache()
        max_retries = int(os.getenv("POSTGRES_CONNECT_MAX_RETRIES", "5"))
        connect_timeout = int(os.getenv("POSTGRES_CONNECT_TIMEOUT", "5"))
        backoff_base = float(os.getenv("POSTGRES_CONNECT_BACKOFF_BASE", "1"))
        backoff_max = float(os.getenv("POSTGRES_CONNECT_BACKOFF_MAX", "30"))

        raw_connection = None
        last_error = None
        for attempt in range(1, max(1, max_retries) + 1):
            try:
                logger.info(
                    "PostgreSQL startup connection attempt %d/%d",
                    attempt, max(1, max_retries)
                )
                raw_connection = psycopg.connect(
                    database_url,
                    row_factory=dict_row,
                    connect_timeout=max(1, connect_timeout),
                    application_name="moon-sighting-monitor",
                    options="-c lock_timeout=5s -c statement_timeout=60000",
                )
                break
            except psycopg.OperationalError as exc:
                last_error = exc
                logger.error(
                    "PostgreSQL startup connection failed (%d/%d): %s",
                    attempt, max(1, max_retries), exc
                )
                if attempt < max(1, max_retries):
                    delay = min(
                        max(0.1, backoff_base) * (2 ** (attempt - 1)),
                        max(max(0.1, backoff_base), backoff_max),
                    )
                    logger.warning("Waiting %.1f seconds before startup retry", delay)
                    time.sleep(delay)

        if raw_connection is None:
            logger.critical(
                "PostgreSQL startup retries exhausted. Service initialization "
                "will fail instead of continuing to hammer the database."
            )
            raise PostgreSQLConfigurationError(
                f"Unable to connect to PostgreSQL after {max(1, max_retries)} "
                f"attempts: {last_error}"
            ) from last_error

        self.conn = _PostgresConnection(
            raw_connection,
            psycopg=psycopg,
            database_url=database_url,
            row_factory=dict_row,
            max_retries=max_retries,
            connect_timeout=connect_timeout,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
        )
        if migrate:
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
                    baqarah_reminders INTEGER NOT NULL DEFAULT 0,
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
                    error_code TEXT, status_detail TEXT NOT NULL DEFAULT '',
                    recipient TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',
                    next_attempt_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(kind, event_key, chat_id));
                CREATE TABLE IF NOT EXISTS worship_reminder_completions(
                    user_id BIGINT NOT NULL, reminder_id TEXT NOT NULL,
                    local_date TEXT NOT NULL, completed_at TEXT NOT NULL,
                    PRIMARY KEY(user_id, reminder_id, local_date));
                CREATE TABLE IF NOT EXISTS mosque_attendance(
                    user_id BIGINT NOT NULL, local_date TEXT NOT NULL,
                    attended_before_imam INTEGER NOT NULL,
                    answered_at TEXT NOT NULL,
                    PRIMARY KEY(user_id, local_date));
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
                CREATE TABLE IF NOT EXISTS month_end_decisions(
                    decision_id TEXT PRIMARY KEY, month TEXT NOT NULL, year INTEGER NOT NULL,
                    current_day INTEGER NOT NULL, proposed_day INTEGER NOT NULL,
                    proposed_month TEXT NOT NULL, proposed_year INTEGER NOT NULL,
                    proposed_gregorian TEXT NOT NULL, alternative_day INTEGER NOT NULL,
                    alternative_month TEXT NOT NULL, alternative_year INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING_REVIEW', reason TEXT NOT NULL DEFAULT '',
                    rss_status TEXT NOT NULL DEFAULT '', announcement_post_id TEXT,
                    announcement_link TEXT, evidence TEXT, created_at TEXT NOT NULL,
                    review_deadline TEXT NOT NULL, reviewed_by BIGINT, reviewed_at TEXT,
                    previous_decision TEXT, finalized_at TEXT, notification_status TEXT NOT NULL DEFAULT 'PENDING');
                CREATE TABLE IF NOT EXISTS workflow_events(
                    id BIGSERIAL PRIMARY KEY, created_at TEXT NOT NULL DEFAULT '',
                    initialization_id TEXT, level TEXT NOT NULL DEFAULT '',
                    component TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL DEFAULT '',
                    telegram_update_id BIGINT, candidate_post_id TEXT,
                    attempt_number INTEGER, result TEXT, error_code TEXT,
                    duration_ms INTEGER, message TEXT);
                CREATE TABLE IF NOT EXISTS scheduler_locks(
                    name TEXT PRIMARY KEY, holder TEXT NOT NULL,
                    expires_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_users_announcements ON users(announcements);
                CREATE INDEX IF NOT EXISTS idx_users_reminders ON users(reminders);
            """)
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(1,?) "
                "ON CONFLICT (version) DO NOTHING", (self.now(),))
            # Safe additive migration for databases created by earlier releases.
            for column in ("worship_reminders", "sunnah_fasting_reminders",
                           "prayer_reminders", "duha_tahajjud_reminders",
                           "khaf_thursday_reminders", "khaf_friday_reminders", "baqarah_reminders"):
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
                "status_detail TEXT NOT NULL DEFAULT ''")
            self.conn.execute(
                "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS "
                "recipient TEXT NOT NULL DEFAULT ''")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_deliveries_scheduled_at "
                "ON deliveries(scheduled_at)")
            for column in ("payload", "lease_until", "next_attempt_at", "created_at", "updated_at"):
                self.conn.execute(
                    f"ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS {column} TEXT NOT NULL DEFAULT ''")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_claimable ON deliveries(status,scheduled_at,lease_until)")
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(4,?) "
                "ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_month_end_pending ON month_end_decisions(status,review_deadline)")
            self.conn.execute("INSERT INTO schema_migrations(version,applied_at) VALUES(5,?) ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute("INSERT INTO schema_migrations(version,applied_at) VALUES(6,?) ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute("INSERT INTO schema_migrations(version,applied_at) VALUES(7,?) ON CONFLICT (version) DO NOTHING", (self.now(),))
            onboarding_migration = self.conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version=8").fetchone()
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS city TEXT")
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS country TEXT")
            self.conn.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                "location_onboarding_complete INTEGER NOT NULL DEFAULT 0")
            if onboarding_migration is None:
                self.conn.execute(
                    "UPDATE users SET location_onboarding_complete=1")
                self.conn.execute(
                    "INSERT INTO schema_migrations(version,applied_at) VALUES(8,?) "
                    "ON CONFLICT (version) DO NOTHING", (self.now(),))
            self.conn.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(9,?) "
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

    def claim_due_deliveries(self, now=None, batch_size=None, lease_seconds=None):
        """Atomically lease due rows, committing before Telegram is contacted."""
        from datetime import datetime, timedelta, timezone
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now_text = now.isoformat()
        batch_size = max(1, int(batch_size or os.getenv("NOTIFICATION_BATCH_SIZE", "50")))
        lease = now + timedelta(seconds=max(30, int(lease_seconds or os.getenv("NOTIFICATION_LEASE_SECONDS", "300"))))
        attempts = max(1, int(os.getenv("NOTIFICATION_MAX_ATTEMPTS", "5")))
        grace_seconds = max(0, int(os.getenv(
            "NOTIFICATION_DELIVERY_GRACE_SECONDS",
            os.getenv("WORSHIP_REMINDER_GRACE_SECONDS", "900"),
        )))
        oldest_allowed = (now - timedelta(seconds=grace_seconds)).isoformat()
        started = time.monotonic()
        logger.info("notification.persistence.claim.started backend=postgres now_utc=%s batch_size=%d max_attempts=%d",
                    now_text, batch_size, attempts)
        # The transaction context commits the lease before this method returns;
        # dispatch is intentionally performed by the caller after that return.
        # SKIP LOCKED gives concurrent cron processes disjoint batches.
        try:
            with self.lock, self.conn:
                rows = self.conn.execute("""WITH due AS (
                    SELECT kind,event_key,chat_id FROM deliveries
                    WHERE scheduled_at<>'' AND scheduled_at<=%s
                      AND scheduled_at>=%s
                      AND (status='scheduled' OR (status='failed' AND (next_attempt_at='' OR next_attempt_at<=%s))
                        OR (status='pending' AND lease_until<>'' AND lease_until<=%s))
                      AND attempt_count<%s
                    ORDER BY scheduled_at,kind,event_key,chat_id
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED)
                    UPDATE deliveries AS d SET status='pending',attempt_count=d.attempt_count+1,
                      attempted_at=%s,lease_until=%s,updated_at=%s
                    FROM due WHERE (d.kind,d.event_key,d.chat_id)=(due.kind,due.event_key,due.chat_id)
                    RETURNING d.kind,d.event_key,d.chat_id,d.scheduled_at,d.recipient,d.payload,d.attempt_count,d.lease_until""",
                    (now_text, oldest_allowed, now_text, now_text, attempts, batch_size, now_text,
                     lease.isoformat(), now_text)).fetchall()
                claimed = [dict(row) for row in rows]
        except Exception:
            logger.exception("notification.persistence.claim.failed backend=postgres now_utc=%s batch_size=%d max_attempts=%d duration_ms=%d",
                             now_text, batch_size, attempts, round((time.monotonic() - started) * 1000))
            raise
        identifiers = [(row["kind"], row["event_key"], row["chat_id"]) for row in claimed]
        logger.log(logging.INFO if claimed else logging.DEBUG,
                   "notification.persistence.claim.succeeded backend=postgres now_utc=%s batch_size=%d max_attempts=%d eligible_rows_observed=%d claimed_rows=%d empty=%s identifiers=%s duration_ms=%d",
                   now_text, batch_size, attempts, len(claimed), len(claimed), not bool(claimed), identifiers,
                   round((time.monotonic() - started) * 1000))
        return claimed
