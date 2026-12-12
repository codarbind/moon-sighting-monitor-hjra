import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from service import MonitorService
from storage import Database
import main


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
