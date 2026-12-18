import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import main
from storage import create_database


class DatabaseConfigTests(unittest.TestCase):
    def test_server_clock_log_includes_timezone_and_local_and_utc_times(self):
        with self.assertLogs("main", level="INFO") as logs:
            main.log_server_clock()

        message = logs.output[0]
        self.assertIn("Server clock timezone=", message)
        self.assertIn("local_time=", message)
        self.assertIn("utc_time=", message)

    def test_database_factory_always_uses_postgres(self):
        database_url = "postgresql://user:password@localhost/moon_monitor_test"
        with patch.dict(os.environ, {"DATABASE_URL": database_url}), \
                patch("postgres_database.PostgresDatabase") as postgres_database:
            create_database(migrate=False)

        postgres_database.assert_called_once_with(database_url, migrate=False)

    def test_startup_requires_postgres_connection_url(self):
        args = SimpleNamespace(once=True, set_anchor=None)
        with patch.dict(os.environ, {"DATABASE_URL": ""}):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is required for PostgreSQL"):
                main.validate_config(args)

    def test_startup_requires_redis_connection_url(self):
        args = SimpleNamespace(once=True, set_anchor=None)
        with patch.dict(os.environ, {
                "DATABASE_URL": "postgresql://user:password@localhost/moon_monitor_test",
                "REDIS_URL": ""}):
            with self.assertRaisesRegex(RuntimeError, "REDIS_URL is required"):
                main.validate_config(args)
