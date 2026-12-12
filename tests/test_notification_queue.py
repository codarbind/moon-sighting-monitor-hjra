import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from service import MonitorService
from storage import Database
import main
from postgres_database import PostgresDatabase, _PostgresConnection


class NotificationQueueTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")

    def tearDown(self):
        self.db.conn.close()

    def _schedule(self, key, when=None):
        when = when or datetime.now(timezone.utc) - timedelta(minutes=1)
        self.db.schedule_deliveries([
            ("queued", key, 7, when.isoformat(), "Chat 7", '{"text":"hello"}')])

    def test_claim_is_bounded_and_sent_rows_are_not_reclaimed(self):
        for number in range(3):
            self._schedule(str(number))
        claimed = self.db.claim_due_deliveries(batch_size=2)
        self.assertEqual(2, len(claimed))
        self.db.complete_deliveries([(row["kind"], row["event_key"], row["chat_id"], True, None)
                                     for row in claimed])
        self.assertEqual(1, len(self.db.claim_due_deliveries(batch_size=2)))

    def test_expired_lease_is_recovered_and_failure_is_backed_off(self):
        self._schedule("lease")
        claim = self.db.claim_due_deliveries()[0]
        self.db.conn.execute("UPDATE deliveries SET lease_until=?", (
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        self.assertEqual("lease", self.db.claim_due_deliveries()[0]["event_key"])
        self.db.complete_deliveries([("queued", "lease", 7, False, "TELEGRAM_ERROR",
                                     datetime.now(timezone.utc) + timedelta(hours=1))])
        self.assertEqual([], self.db.claim_due_deliveries())

    def test_dispatcher_only_claims_queue_and_never_reads_subscribers(self):
        self._schedule("dispatch")
        service = MonitorService(db=self.db, recover_calendar=False)
        with patch.object(self.db, "all_users", side_effect=AssertionError("subscriber scan")), \
             patch.object(service.telegram, "send", return_value={"ok": True}) as send:
            self.assertEqual(1, service.dispatch_due_notifications())
        send.assert_called_once()

    def test_stale_worker_completion_cannot_overwrite_reclaimed_lease(self):
        self._schedule("stale")
        first = self.db.claim_due_deliveries()[0]
        self.db.conn.execute("UPDATE deliveries SET lease_until=?", (
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
        second = self.db.claim_due_deliveries()[0]
        self.db.complete_deliveries([(
            first["kind"], first["event_key"], first["chat_id"], True, None,
            None, first["lease_until"])])
        row = self.db.conn.execute("SELECT status,lease_until FROM deliveries").fetchone()
        self.assertEqual("pending", row["status"])
        self.assertEqual(second["lease_until"], row["lease_until"])

    def test_concurrent_claims_are_disjoint(self):
        for number in range(4):
            self._schedule(f"concurrent-{number}")
        import threading
        barrier = threading.Barrier(2)
        results = []

        def claim():
            barrier.wait()
            results.append(self.db.claim_due_deliveries(batch_size=2))

        threads = [threading.Thread(target=claim), threading.Thread(target=claim)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        keys = [(row["kind"], row["event_key"], row["chat_id"])
                for batch in results for row in batch]
        self.assertEqual(4, len(keys))
        self.assertEqual(4, len(set(keys)))

    def test_storage_error_is_logged_and_propagated(self):
        self.db.conn.close()
        with self.assertLogs("storage", level="ERROR") as logs:
            with self.assertRaises(Exception):
                self.db.get_state("missing")
        self.assertIn("storage.state.read.failed", "\n".join(logs.output))

    def test_startup_precompute_runs_once_per_process(self):
        class FakeService:
            def __init__(self):
                self.triggers = []
            def reconcile_notification_schedule(self, **kwargs):
                self.triggers.append(kwargs["trigger"])
                return {"status": "success"}
        service = FakeService()
        original = main._startup_precomputed
        try:
            main._startup_precomputed = False
            self.assertEqual({"status": "success"}, main.precompute_notifications_on_startup(service))
            self.assertIsNone(main.precompute_notifications_on_startup(service))
            self.assertEqual(["startup"], service.triggers)
        finally:
            main._startup_precomputed = original


if __name__ == "__main__":
    unittest.main()


class PostgresClaimTests(unittest.TestCase):
    class _Raw:
        closed = False

        def __init__(self):
            self.executed = []
            self.commits = 0

        def execute(self, query, params):
            self.executed.append((query, params))
            return self

        def fetchall(self):
            return [{"kind": "queued", "event_key": "pg", "chat_id": 7,
                     "scheduled_at": "2025-01-01T00:00:00+00:00", "recipient": "",
                     "payload": "{}", "attempt_count": 1,
                     "lease_until": "2025-01-01T00:05:00+00:00"}]

        def commit(self):
            self.commits += 1

        def rollback(self):
            pass

    def test_claim_uses_psycopg_sql_and_commits_before_return(self):
        raw = self._Raw()
        db = PostgresDatabase.__new__(PostgresDatabase)
        db.lock = __import__("threading").RLock()
        db.conn = _PostgresConnection(raw)
        claimed = db.claim_due_deliveries(
            datetime(2025, 1, 1, tzinfo=timezone.utc), batch_size=3, lease_seconds=60)
        query, params = raw.executed[0]
        self.assertIn("LIMIT %s\n                    FOR UPDATE SKIP LOCKED", query)
        self.assertNotIn("?", query)
        self.assertEqual(8, len(params))
        self.assertEqual(1, raw.commits)
        self.assertEqual("pg", claimed[0]["event_key"])
