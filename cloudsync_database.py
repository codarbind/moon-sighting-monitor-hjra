"""CloudSync SQLite extension database adapter."""
from __future__ import annotations

import os
import sqlite3
import time
from storage import Database


class CloudSyncConfigurationError(RuntimeError):
    pass


class CloudSyncDatabase(Database):
    def __init__(self):
        database_id = os.getenv("CLOUDSYNC_DATABASE_ID", "").strip()
        api_key = os.getenv("CLOUDSYNC_API_KEY", "").strip()
        extension_path = os.getenv("CLOUDSYNC_EXTENSION_PATH", "").strip()
        if not database_id:
            raise CloudSyncConfigurationError("CLOUDSYNC_DATABASE_ID is required")
        if not api_key:
            raise CloudSyncConfigurationError("CLOUDSYNC_API_KEY is required")
        if not extension_path:
            raise CloudSyncConfigurationError(
                "CLOUDSYNC_EXTENSION_PATH is required for the CloudSync SQLite extension")

        self.database_id = database_id
        self.conn = sqlite3.connect(":memory:", timeout=15, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = __import__("threading").RLock()
        try:
            self.conn.enable_load_extension(True)
            self.conn.load_extension(extension_path)
            self.conn.execute("SELECT cloudsync_network_init(?)", (database_id,))
            self.conn.execute("SELECT cloudsync_network_set_apikey(?)", (api_key,))
        except sqlite3.Error as exc:
            raise CloudSyncConfigurationError(
                f"CloudSync connection initialization failed; verify the extension, database ID, and credentials: {exc}") from exc
        finally:
            try:
                self.conn.enable_load_extension(False)
            except sqlite3.Error:
                pass
        self.init()
        self.health_check()

    def health_check(self):
        last_error = None
        for attempt in range(3):
            try:
                with self.lock:
                    self.conn.execute("SELECT 1").fetchone()
                    return True
            except sqlite3.Error as exc:
                last_error = exc
                time.sleep(0.5 * (attempt + 1))
        raise CloudSyncConfigurationError(
            "CloudSync database is unreachable after startup retries") from last_error
