import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from service import MonitorService
import main
from postgres_database import PostgresDatabase, _PostgresConnection
from postgres_test_support import new_test_database
from scheduler import run_background_scheduler


class NotificationQueueTests(unittest.TestCase):
    def setUp(self):
        self.db = new_test_database()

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

    def test_failure_detail_is_durable_and_visible_while_retry_is_pending(self):
        self._schedule("failure-detail")
        claimed = self.db.claim_due_deliveries()[0]
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=2)
        detail = "RuntimeError: Telegram sendMessage failed with HTTP 403"

        self.db.complete_deliveries([(
            "queued", "failure-detail", 7, False, "TELEGRAM_ERROR",
            retry_at, claimed["lease_until"], detail,
        )])
        failed = self.db.conn.execute(
            "SELECT status,error_code,status_detail,next_attempt_at "
            "FROM deliveries WHERE event_key='failure-detail'"
        ).fetchone()
        self.assertEqual(("failed", "TELEGRAM_ERROR", detail),
                         (failed["status"], failed["error_code"], failed["status_detail"]))

        self.assertEqual("failure-detail", self.db.claim_due_deliveries(
            now=retry_at)[0]["event_key"])
        pending = self.db.conn.execute(
            "SELECT status,error_code,status_detail FROM deliveries "
            "WHERE event_key='failure-detail'"
        ).fetchone()
        self.assertEqual(("pending", "TELEGRAM_ERROR", detail),
                         (pending["status"], pending["error_code"], pending["status_detail"]))

    def test_skipped_delivery_keeps_its_reason(self):
        self._schedule("skipped")
        self.db.skip_scheduled_delivery(
            "queued", "skipped", 7, status_detail="Delivery grace period elapsed.")
        row = self.db.conn.execute(
            "SELECT status,status_detail FROM deliveries WHERE event_key='skipped'"
        ).fetchone()
        self.assertEqual(("skipped", "Delivery grace period elapsed."),
                         (row["status"], row["status_detail"]))

    def test_preference_cancellation_keeps_its_reason(self):
        self.db.upsert_user(7, 7)
        scheduled_at = datetime.now(timezone.utc) + timedelta(hours=1)
        self.db.schedule_deliveries([(
            "worship_reminder", "zuhr:2026-12-13:Africa/Lagos", 7,
            scheduled_at.isoformat(), "Chat 7", '{"text":"Zuhr"}',
        )])

        self.db.set_user(7, "prayer_reminders", 0)
        row = self.db.conn.execute(
            "SELECT status,status_detail FROM deliveries WHERE event_key LIKE 'zuhr:%'"
        ).fetchone()
        self.assertEqual("cancelled", row["status"])
        self.assertIn("prayer reminders", row["status_detail"])

    def test_claim_does_not_reclaim_stale_notifications(self):
        now = datetime.now(timezone.utc)
        self._schedule("recent", now - timedelta(minutes=5))
        self._schedule("stale", now - timedelta(hours=2))
        claimed = self.db.claim_due_deliveries(now=now)
        self.assertEqual(["recent"], [row["event_key"] for row in claimed])

    def test_next_due_lookup_finds_earliest_delivery_without_claiming(self):
        now = datetime.now(timezone.utc)
        soon = now + timedelta(minutes=5)
        later = now + timedelta(minutes=10)
        self._schedule("later", later)
        self._schedule("soon", soon)

        self.assertEqual(soon, self.db.next_due_delivery_at(now=now))
        row = self.db.conn.execute(
            "SELECT status,attempt_count FROM deliveries WHERE event_key='soon'"
        ).fetchone()
        self.assertEqual(("scheduled", 0), (row["status"], row["attempt_count"]))

    def test_next_due_lookup_accounts_for_retry_backoff(self):
        now = datetime.now(timezone.utc)
        retry_at = now + timedelta(minutes=2)
        self._schedule("retry", now - timedelta(minutes=5))
        self._schedule("scheduled", now + timedelta(minutes=5))
        self.db.conn.execute(
            "UPDATE deliveries SET status='failed',next_attempt_at=? WHERE event_key='retry'",
            (retry_at.isoformat(),))

        self.assertEqual(retry_at, self.db.next_due_delivery_at(now=now))

    def test_schedule_reconciliation_updates_changed_scheduled_rows_not_sent_rows(self):
        now = datetime.now(timezone.utc)
        original_time = now + timedelta(hours=1)
        changed_time = now + timedelta(hours=2)
        self._schedule("reschedule", original_time)
        self.db.schedule_deliveries([
            ("queued", "reschedule", 7, changed_time.isoformat(), "New recipient",
             '{"text":"updated"}')])

        row = self.db.conn.execute(
            "SELECT scheduled_at,status,recipient,payload FROM deliveries "
            "WHERE event_key='reschedule'").fetchone()
        self.assertEqual(
            (changed_time.isoformat(), "scheduled", "New recipient", '{"text":"updated"}'),
            tuple(row[key] for key in ("scheduled_at", "status", "recipient", "payload")))

        sent_time = now - timedelta(minutes=1)
        self._schedule("sent", sent_time)
        claimed = self.db.claim_due_deliveries()
        sent = next(row for row in claimed if row["event_key"] == "sent")
        self.db.complete_deliveries([
            (sent["kind"], sent["event_key"], sent["chat_id"], True, None,
             None, sent["lease_until"])])
        self.db.schedule_deliveries([
            ("queued", "sent", 7, changed_time.isoformat(), "Chat 7", '{"text":"new"}')])
        sent_row = self.db.conn.execute(
            "SELECT scheduled_at,status,payload FROM deliveries WHERE event_key='sent'"
        ).fetchone()
        self.assertEqual(
            (sent_time.isoformat(), "sent", '{"text":"hello"}'),
            tuple(sent_row[key] for key in ("scheduled_at", "status", "payload")))

    def test_schedule_reconciliation_refreshes_failed_payload_without_resetting_retry(self):
        now = datetime.now(timezone.utc)
        scheduled_at = now - timedelta(minutes=1)
        self._schedule("failed-payload", scheduled_at)
        claimed = self.db.claim_due_deliveries(now=now)[0]
        retry_at = now + timedelta(minutes=2)
        detail = "ValueError: invalid notification payload"
        self.db.complete_deliveries([(
            claimed["kind"], claimed["event_key"], claimed["chat_id"], False,
            "TELEGRAM_ERROR", retry_at, claimed["lease_until"], detail,
        )], now=now)

        self.db.schedule_deliveries([(
            "queued", "failed-payload", 7, scheduled_at.isoformat(), "Chat 7",
            '{"text":"Duha reminder"}',
        )])

        row = self.db.conn.execute(
            "SELECT status,attempt_count,next_attempt_at,status_detail,payload "
            "FROM deliveries WHERE event_key='failed-payload'"
        ).fetchone()
        self.assertEqual(
            ("failed", 1, retry_at.isoformat(), detail, '{"text":"Duha reminder"}'),
            tuple(row[key] for key in (
                "status", "attempt_count", "next_attempt_at", "status_detail", "payload")))

    def test_changed_worship_reminder_time_reconsiders_sent_and_failed_occurrences(self):
        now = datetime.now(timezone.utc)
        original_time = now - timedelta(minutes=1)
        retry_at = now + timedelta(hours=1)
        event_keys = ("duha_early:2026-12-14:Africa/Lagos",
                      "duha_late:2026-12-14:Africa/Lagos")
        self.db.schedule_deliveries([
            ("worship_reminder", event_key, 7, original_time.isoformat(),
             "Chat 7", '{"text":"reminder"}')
            for event_key in event_keys
        ])
        claimed = self.db.claim_due_deliveries(now=now)
        outcomes = [
            (row["kind"], row["event_key"], row["chat_id"], success,
             None if success else "TELEGRAM_ERROR",
             None if success else retry_at, row["lease_until"],
             "" if success else "temporary failure")
            for row, success in zip(claimed, (True, False))
        ]
        self.db.complete_deliveries(outcomes, now=now)

        new_time = now + timedelta(minutes=5)
        self.db.schedule_deliveries([
            ("worship_reminder", event_key, 7, new_time.isoformat(),
             "Chat 7", '{"text":"reminder"}')
            for event_key in event_keys
        ])

        rows = self.db.conn.execute(
            "SELECT status,attempt_count,scheduled_at,sent_at,attempted_at,"
            "next_attempt_at,error_code,status_detail FROM deliveries "
            "WHERE kind='worship_reminder' ORDER BY event_key"
        ).fetchall()
        self.assertEqual(2, len(rows))
        for row in rows:
            self.assertEqual("scheduled", row["status"])
            self.assertEqual(0, row["attempt_count"])
            self.assertEqual(new_time.isoformat(), row["scheduled_at"])
            self.assertEqual("", row["sent_at"])
            self.assertEqual("", row["attempted_at"])
            self.assertEqual("", row["next_attempt_at"])
            self.assertIsNone(row["error_code"])
            self.assertEqual("", row["status_detail"])

        self.assertEqual(
            [], self.db.claim_due_deliveries(
                now=new_time - timedelta(seconds=1)))
        due = self.db.claim_due_deliveries(now=new_time)
        self.assertCountEqual(event_keys, [row["event_key"] for row in due])

    def test_dispatcher_only_claims_queue_and_never_reads_subscribers(self):
        self._schedule("dispatch")
        service = MonitorService(db=self.db, recover_calendar=False)
        with patch.object(self.db, "all_users", side_effect=AssertionError("subscriber scan")), \
             patch.object(service.telegram, "send", return_value={"ok": True}) as send:
            self.assertEqual(1, service.dispatch_due_notifications())
        send.assert_called_once()

    def test_timezone_change_cancels_scheduled_reminders_for_old_zone(self):
        self.db.upsert_user(7, 7)
        now = datetime.now(timezone.utc)
        kinds = ("worship_reminder", "islamic_new_day", "daily_hijri", "reminder")
        deliveries = [
            (kind, f"{kind}:Europe/London", 7,
             (now + timedelta(hours=1)).isoformat(), "Chat 7",
             '{"text":"timezone reminder"}')
            for kind in kinds
        ]
        self.db.schedule_deliveries(deliveries)
        self.db.set_user(7, "timezone", "America/New_York")
        rows = self.db.conn.execute(
            "SELECT kind,status,status_detail FROM deliveries WHERE chat_id=7"
        ).fetchall()
        self.assertEqual(set(kinds), {row["kind"] for row in rows})
        for row in rows:
            self.assertEqual("cancelled", row["status"])
            self.assertIn("timezone changed", row["status_detail"])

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
        with patch.object(self.db.conn, "execute",
                          side_effect=RuntimeError("database unavailable")):
            with self.assertLogs("storage", level="ERROR") as logs:
                with self.assertRaises(RuntimeError):
                    self.db.get_state("missing", fresh=True)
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

    def test_in_process_scheduler_sleeps_until_the_next_delivery(self):
        class FakeService:
            def __init__(self):
                self.db = self
                self.dispatches = []
                self.lookup_results = iter([
                    datetime.now(timezone.utc) - timedelta(seconds=1),
                    None,
                ])
            def next_due_delivery_at(self):
                return next(self.lookup_results)
            def dispatch_due_notifications(self, now):
                self.dispatches.append(now)

        class StopAfterWait:
            stopped = False
            def is_set(self):
                return self.stopped
            def wait(self, timeout):
                self.stopped = True

        service = FakeService()
        run_background_scheduler(service, StopAfterWait())
        self.assertEqual(1, len(service.dispatches))
        self.assertIsNotNone(service.dispatches[0].tzinfo)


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
        self.assertEqual(9, len(params))
        self.assertEqual(1, raw.commits)
        self.assertEqual("pg", claimed[0]["event_key"])
