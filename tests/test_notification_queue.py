import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from service import MonitorService
from storage import Database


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


if __name__ == "__main__":
    unittest.main()
