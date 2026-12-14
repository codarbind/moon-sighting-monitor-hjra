"""Helpers for tests that require an isolated PostgreSQL database."""
import os
import unittest
from urllib.parse import urlsplit

from postgres_database import PostgresDatabase


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "").strip()
_database_name = urlsplit(TEST_DATABASE_URL).path.rsplit("/", 1)[-1].lower()
if TEST_DATABASE_URL and "test" not in _database_name:
    raise RuntimeError("TEST_DATABASE_URL must point to a database with 'test' in its name")


def new_test_database():
    if not TEST_DATABASE_URL:
        raise unittest.SkipTest("Set TEST_DATABASE_URL to a disposable PostgreSQL test database")

    database = PostgresDatabase(TEST_DATABASE_URL)
    with database.lock, database.conn:
        database.conn.execute("""
            TRUNCATE TABLE
                scheduler_locks, workflow_events, month_end_decisions,
                calendar_initializations, calendar_audit, activity,
                processed_updates, worship_reminder_completions, deliveries,
                declarations, posts, users, state
            RESTART IDENTITY CASCADE
        """)
    return database
