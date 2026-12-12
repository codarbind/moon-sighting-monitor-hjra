"""Durable SQLite replica backed by the CloudSync SQLite extension.

CloudSync is a synchronization extension, not a SQLite storage backend. The
application must keep a file-backed local replica, register each table, and
explicitly synchronize it with the managed database.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

from storage import Database


class CloudSyncConfigurationError(RuntimeError):
    pass


# schema_migrations is local implementation metadata; all other durable
# application records must be tracked by CloudSync.
SYNC_TABLES = (
    "state", "users", "posts", "declarations", "deliveries",
    "processed_updates", "activity", "calendar_audit",
    "calendar_initializations", "workflow_events", "scheduler_locks",
)


class _CloudSyncConnection(sqlite3.Connection):
    """Synchronize committed writes without changing the storage API."""

    owner: "CloudSyncDatabase | None" = None

    def commit(self):
        result = super().commit()
        if self.owner is not None:
            self.owner.sync()
        return result

    def __exit__(self, exc_type, exc_value, traceback):
        result = super().__exit__(exc_type, exc_value, traceback)
        if exc_type is None and self.owner is not None:
            self.owner.sync()
        return result


class CloudSyncDatabase(Database):
    def __init__(self):
        database_id = os.getenv("CLOUDSYNC_DATABASE_ID", "").strip()
        api_key = os.getenv("CLOUDSYNC_API_KEY", "").strip()
        extension_path = os.getenv("CLOUDSYNC_EXTENSION_PATH", "").strip()
        replica_path = os.getenv(
            "DATABASE_PATH",
            str(Path(__file__).resolve().parent / "data" / "monitor.sqlite3"),
        ).strip()
        if not database_id:
            raise CloudSyncConfigurationError("CLOUDSYNC_DATABASE_ID is required")
        if not api_key:
            raise CloudSyncConfigurationError("CLOUDSYNC_API_KEY is required")
        if not extension_path:
            raise CloudSyncConfigurationError(
                "CLOUDSYNC_EXTENSION_PATH is required for the CloudSync SQLite extension")
        if not replica_path or replica_path == ":memory:":
            raise CloudSyncConfigurationError(
                "DATABASE_PATH must name a durable SQLite replica when using CloudSync")

        self.database_id = database_id
        self.replica_path = Path(replica_path)
        self.replica_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._syncing = False
        self._sync_ready = False
        self.conn = sqlite3.connect(
            self.replica_path, timeout=15, check_same_thread=False,
            factory=_CloudSyncConnection,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.owner = self

        try:
            self.conn.enable_load_extension(True)
            self.conn.load_extension(extension_path)
            self.conn.execute("PRAGMA journal_mode=WAL")
            # The extension tracks writes only after cloudsync_init().
            self.init()
            self._register_tables()
            self.conn.execute("SELECT cloudsync_network_init(?)", (database_id,))
            self.conn.execute("SELECT cloudsync_network_set_apikey(?)", (api_key,))
            self._sync_ready = True
            self.sync()  # receive existing cloud records and send local records
        except sqlite3.Error as exc:
            self.conn.close()
            raise CloudSyncConfigurationError(
                "CloudSync initialization/synchronization failed; verify the extension, "
                "managed database ID, API key, and deployed table schema: "
                f"{exc}") from exc
        finally:
            try:
                self.conn.enable_load_extension(False)
            except sqlite3.Error:
                pass

    def _register_tables(self):
        for table in SYNC_TABLES:
            # Existing application identifiers include Telegram IDs and local
            # audit IDs.  This is a single-writer service, so retain them and
            # explicitly acknowledge CloudSync's integer-PK warning.
            self.conn.execute("SELECT cloudsync_init(?, 'cls', 1)", (table,))

    def sync(self):
        """Send committed local changes and receive cloud changes in this session."""
        if not self._sync_ready or self._syncing:
            return None
        with self.lock:
            self._syncing = True
            try:
                return self.conn.execute("SELECT cloudsync_network_sync()").fetchone()[0]
            finally:
                self._syncing = False

    def health_check(self):
        last_error = None
        for attempt in range(3):
            try:
                self.sync()
                with self.lock:
                    self.conn.execute("SELECT 1").fetchone()
                return True
            except sqlite3.Error as exc:
                last_error = exc
                time.sleep(0.5 * (attempt + 1))
        raise CloudSyncConfigurationError(
            "CloudSync database is unreachable after startup retries") from last_error
