import os
import threading
import unittest
from fnmatch import fnmatch
from unittest.mock import patch

from storage import Database


class _FakeRedis:
    def __init__(self):
        self.values = {}
        self.options = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, **kwargs):
        self.values[key] = value
        self.options[key] = kwargs
        return True

    def delete(self, *keys):
        deleted = 0
        for key in keys:
            deleted += int(self.values.pop(key, None) is not None)
        return deleted

    def scan_iter(self, match):
        return iter(key for key in list(self.values) if fnmatch(key, match))


class _Cursor:
    def __init__(self, row=None, rowcount=0):
        self.row = row
        self.rowcount = rowcount

    def fetchone(self):
        return self.row


class _StateConnection:
    def __init__(self):
        self.values = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, query, params):
        if query.startswith("SELECT"):
            value = self.values.get(params[0])
            return _Cursor({"value": value} if value is not None else None)
        if query.startswith("INSERT"):
            self.values[params[0]] = params[1]
            return _Cursor(rowcount=1)
        if query.startswith("DELETE"):
            return _Cursor(rowcount=int(self.values.pop(params[0], None) is not None))
        raise AssertionError(f"Unexpected query: {query}")


class RedisStateCacheTests(unittest.TestCase):
    def setUp(self):
        self.connection = _StateConnection()
        self.redis = _FakeRedis()

    def _database(self):
        database = Database.__new__(Database)
        database.lock = threading.RLock()
        database.conn = self.connection
        with patch.dict(os.environ, {
                "REDIS_URL": "", "STATE_CACHE_TTL_SECONDS": "300",
                "STATE_CACHE_VOLATILE_TTL_SECONDS": "5"}):
            database._init_state_cache()
        database._state_cache_redis = self.redis
        return database

    def test_cache_is_shared_between_database_instances_and_invalidated(self):
        first = self._database()
        second = self._database()
        first.set_state("hijri_month", "Shaban")

        self.assertEqual("Shaban", second.get_state("hijri_month"))
        self.assertEqual(0, second.state_cache_stats()["queries"])

        first.set_state("hijri_month", "Ramadan")
        self.assertEqual("Ramadan", second.get_state("hijri_month"))
        first.delete_state("hijri_month")
        self.assertIsNone(second.get_state("hijri_month"))

    def test_fresh_read_bypasses_redis_and_refreshes_shared_value(self):
        first = self._database()
        second = self._database()
        first.set_state("hijri_month", "Shaban")
        self.connection.values["hijri_month"] = "Ramadan"

        self.assertEqual("Shaban", second.get_state("hijri_month"))
        self.assertEqual("Ramadan", second.get_state("hijri_month", fresh=True))
        self.assertEqual("Ramadan", first.get_state("hijri_month"))

    def test_volatile_state_uses_configured_redis_ttl(self):
        database = self._database()
        database.set_state("monitoring", "1")
        database.set_state("hijri_month", "Shaban")

        self.assertEqual(
            {"px": 5000},
            self.redis.options["moon-sighting-monitor:state:monitoring"])
        self.assertEqual(
            {"px": 300000},
            self.redis.options["moon-sighting-monitor:state:hijri_month"])

    def test_redis_failure_falls_back_to_postgres_and_logs(self):
        database = self._database()
        database.set_state("monitoring", "1")

        with patch.object(self.redis, "get", side_effect=ConnectionError("offline")):
            with self.assertLogs("storage", level="WARNING") as logs:
                self.assertEqual("1", database.get_state("monitoring"))

        self.assertIn("falling back to PostgreSQL", "\n".join(logs.output))

    def test_redis_write_failure_does_not_undo_postgres_state(self):
        database = self._database()
        with patch.object(self.redis, "set", side_effect=ConnectionError("offline")):
            with self.assertLogs("storage", level="WARNING"):
                database.set_state("monitoring", "1")

        self.assertEqual("1", self.connection.values["monitoring"])


if __name__ == "__main__":
    unittest.main()
