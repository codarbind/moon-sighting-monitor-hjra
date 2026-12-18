"""HTTP webhook and health server."""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger(__name__)


def _default_runtime_status():
    setting = os.getenv("RUN_SCHEDULER_IN_WEB")
    return {
        "run_scheduler_in_web": {
            "is_set": setting is not None,
            "value": setting,
        },
        "runner": {
            "name": "In-process web scheduler",
            "running": False,
        },
    }


ADMIN_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Daily notifications | Moon Monitor</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, sans-serif; color: #17231d;
      background: #f3f6f4; }
    body { margin: 0 auto; max-width: 1180px; padding: 2rem 1rem; }
    h1 { margin-bottom: .25rem; } .muted { color: #59665f; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit,minmax(145px,1fr));
      gap: .75rem; margin: 1.5rem 0 2rem; }
    .card, section { background: white; border: 1px solid #dce5df; border-radius: .6rem;
      padding: 1rem; }
    .card strong { display: block; font-size: 1.6rem; }
    section { margin: 1rem 0; overflow-x: auto; }
    .runtime-grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(220px,1fr));
      gap: .75rem; }
    .runtime-item strong { display: block; overflow-wrap: anywhere; }
    table { border-collapse: collapse; min-width: 1040px; width: 100%; }
    th, td { border-bottom: 1px solid #e8ede9; padding: .65rem; text-align: left; }
    th { color: #45554b; font-size: .85rem; }
    .status { border-radius: 1rem; display: inline-block; padding: .15rem .55rem;
      background: #edf1ef; text-transform: capitalize; }
    .status-sent { background: #e2f5e9; color: #176637; }
    .status-failed { background: #ffebeb; color: #9c2525; }
    .status-skipped { background: #fff3d8; color: #76520d; }
    .status-cancelled { background: #e8ebf3; color: #39445f; }
    .state { padding: 1rem; text-align: center; }
    .error { color: #9c2525; } [hidden] { display: none !important; }
    pre.payload { max-width: 34rem; max-height: 18rem; overflow: auto;
      white-space: pre-wrap; overflow-wrap: anywhere; font-size: .8rem; }
  </style>
</head>
<body>
  <header>
    <h1>Daily reminders &amp; notifications</h1>
    <div id="day" class="muted">Loading today's schedule…</div>
    <div id="updated" class="muted" aria-live="polite"></div>
  </header>
  <div id="loading" class="state" role="status">Loading today's notifications…</div>
  <div id="error" class="state error" role="alert" hidden></div>
  <main id="dashboard" hidden>
    <section>
      <h2>Scheduler runtime</h2>
      <div class="runtime-grid">
        <div class="runtime-item">
          <span class="muted">RUN_SCHEDULER_IN_WEB</span>
          <strong id="scheduler-setting">—</strong>
        </div>
        <div class="runtime-item">
          <span class="muted">In-process web runner</span>
          <strong id="scheduler-runner">—</strong>
        </div>
      </div>
      <p class="muted">External cron jobs run as short-lived processes and are not tracked here.</p>
    </section>
    <section>
      <h2>Missing reminder schedules</h2>
      <div id="coverage-empty" class="state muted" hidden>
        Every user time zone has schedules configured.
      </div>
      <table id="coverage-table" hidden>
        <thead><tr><th>Time zone</th><th>Users</th><th>Reminders without a schedule</th></tr></thead>
        <tbody></tbody>
      </table>
    </section>
    <div id="statistics" class="cards"></div>
    <section>
      <h2>Upcoming</h2>
      <div id="upcoming-empty" class="state muted" hidden>No upcoming notifications today.</div>
      <table id="upcoming-table">
        <thead><tr><th>Type</th><th>Scheduled</th><th>Last activity</th>
          <th>Recipient</th><th>Status</th><th>Attempts</th><th>Next retry (local)</th>
          <th>Details / latest error</th><th>Stored payload (JSON)</th></tr></thead>
        <tbody></tbody>
      </table>
    </section>
    <section>
      <h2>Delivery history</h2>
      <div id="history-empty" class="state muted" hidden>No notifications have been dispatched today.</div>
      <table id="history-table">
        <thead><tr><th>Type</th><th>Scheduled</th><th>Last activity</th>
          <th>Recipient</th><th>Status</th><th>Attempts</th><th>Next retry (local)</th>
          <th>Details / latest error</th><th>Stored payload (JSON)</th></tr></thead>
        <tbody></tbody>
      </table>
    </section>
    <p class="muted">“Sent” means Telegram accepted the message; Telegram does not provide
      recipient delivery/read receipts to this application.</p>
  </main>
  <script>
    const labels = [
      ["total_scheduled", "Scheduled"],
      ["successfully_sent", "Sent successfully"],
      ["pending", "Pending / upcoming"],
      ["failed", "Failed"],
      ["skipped", "Skipped"],
      ["cancelled", "Cancelled"],
      ["intended_recipients", "Intended recipients"]
    ];
    function statusCell(value) {
      const span = document.createElement("span");
      span.className = "status status-" + value;
      span.textContent = value === "pending" ? "In progress" : value;
      return span;
    }
    function localTime(value, zone) {
      return value ? value + " " + zone : value;
    }
    function payloadCell(value) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "Inspect";
      const payload = document.createElement("pre");
      payload.className = "payload";
      payload.textContent = value || "[EMPTY PAYLOAD]";
      details.append(summary, payload);
      return details;
    }
    function addRow(body, cells) {
      const row = body.insertRow();
      cells.forEach(value => {
        const cell = row.insertCell();
        if (value && value.nodeType) cell.appendChild(value);
        else cell.textContent = value === null || value === undefined || value === ""
          ? "—" : String(value);
      });
    }
    function fillRows(tableId, emptyId, rows) {
      const table = document.getElementById(tableId);
      const body = table.tBodies[0];
      body.replaceChildren();
      document.getElementById(emptyId).hidden = rows.length !== 0;
      table.hidden = rows.length === 0;
      rows.forEach(item => {
        const details = [item.error_code, item.status_detail]
          .filter(Boolean).join(": ");
        addRow(body, [
          item.type,
          localTime(item.scheduled_time, item.timezone),
          localTime(item.last_activity_time, item.timezone),
          item.recipient,
          statusCell(item.status),
          item.attempts,
          localTime(item.next_attempt_time, item.timezone),
          details,
          payloadCell(item.payload)
        ]);
      });
    }
    function fillCoverage(rows) {
      const table = document.getElementById("coverage-table");
      const body = table.tBodies[0];
      body.replaceChildren();
      const empty = document.getElementById("coverage-empty");
      empty.hidden = rows.length !== 0;
      table.hidden = rows.length === 0;
      rows.forEach(item => {
        const row = body.insertRow();
        [item.timezone, item.users, item.reminders.join(", ")].forEach(value => {
          const cell = row.insertCell();
          cell.textContent = String(value);
        });
      });
    }
    async function refresh() {
      document.getElementById("loading").hidden = false;
      document.getElementById("error").hidden = true;
      try {
        const response = await fetch("/admin/api/reminders/today",
          {cache: "no-store", credentials: "same-origin"});
        if (!response.ok) throw new Error("Dashboard request failed (" + response.status + ").");
        const report = await response.json();
        document.getElementById("day").textContent =
          report.date + " · " + report.timezone;
        const setting = report.runtime.run_scheduler_in_web;
        document.getElementById("scheduler-setting").textContent =
          setting.is_set
            ? (setting.value === "" ? "(set; empty string)" : setting.value)
            : "Not set";
        const runner = report.runtime.runner;
        document.getElementById("scheduler-runner").textContent =
          runner.running ? runner.name + " — running" : "None detected";
        const cards = document.getElementById("statistics");
        cards.replaceChildren();
        labels.forEach(([key, title]) => {
          const card = document.createElement("div");
          card.className = "card";
          const value = document.createElement("strong");
          value.textContent = report.statistics[key];
          const caption = document.createElement("span");
          caption.textContent = title;
          card.append(value, caption);
          cards.appendChild(card);
        });
        const rate = document.createElement("div");
        rate.className = "card";
        const rateValue = document.createElement("strong");
        rateValue.textContent = report.statistics.successful_dispatch_rate === null
          ? "—" : (report.statistics.successful_dispatch_rate * 100).toFixed(1) + "%";
        const rateLabel = document.createElement("span");
        rateLabel.textContent = "Successful dispatch rate";
        rate.append(rateValue, rateLabel);
        cards.appendChild(rate);
        fillRows("upcoming-table", "upcoming-empty", report.upcoming);
        fillRows("history-table", "history-empty", report.history);
        fillCoverage(report.missing_reminder_schedules);
        document.getElementById("updated").textContent =
          "Updated " + new Date(report.updated_at).toLocaleTimeString();
        document.getElementById("dashboard").hidden = false;
      } catch (error) {
        document.getElementById("error").textContent =
          error.message + " The dashboard will retry automatically.";
        document.getElementById("error").hidden = false;
      } finally {
        document.getElementById("loading").hidden = true;
      }
    }
    refresh();
    window.setInterval(refresh, 15000);
  </script>
</body>
</html>"""


class ApplicationServer(ThreadingHTTPServer):
    daemon_threads = True


def make_handler(
        service, webhook_path, webhook_secret, admin_dashboard_token=None,
        runtime_status=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            LOG.info("HTTP %s", fmt % args)

        def send_json(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_html(self, status, content):
            body = content.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'")
            self.end_headers()
            self.wfile.write(body)

        def authorize_dashboard(self):
            if not admin_dashboard_token:
                self.send_json(503, {"error": "admin dashboard authentication is not configured"})
                return False
            authorization = self.headers.get("Authorization", "")
            scheme, _, encoded = authorization.partition(" ")
            try:
                credentials = base64.b64decode(encoded, validate=True).decode("utf-8")
                username, separator, password = credentials.partition(":")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                username, separator, password = "", "", ""
            if (
                scheme.lower() == "basic"
                and separator
                and hmac.compare_digest(username.encode("utf-8"), b"admin")
                and hmac.compare_digest(
                    password.encode("utf-8"), admin_dashboard_token.encode("utf-8"))
            ):
                return True
            self.send_response(401)
            self.send_header(
                "WWW-Authenticate", 'Basic realm="Moon Monitor Admin", charset="UTF-8"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in {"/admin/reminders", "/admin/api/reminders/today"}:
                if not self.authorize_dashboard():
                    return
                if path == "/admin/reminders":
                    self.send_html(200, ADMIN_DASHBOARD_HTML)
                    return
                try:
                    report = service.daily_notification_report()
                    report["runtime"] = (
                        runtime_status() if runtime_status is not None
                        else _default_runtime_status())
                    self.send_json(200, report)
                except Exception:
                    LOG.exception("Unable to load daily notification dashboard")
                    self.send_json(500, {"error": "unable to load today's notifications"})
                return
            if path == "/health":
                self.send_json(200, {"status": "ok"})
                return
            self.send_json(404, {"error": "not found"})

        def do_POST(self):
            if self.path.split("?", 1)[0] != webhook_path:
                self.send_json(404, {"error": "not found"})
                return
            if not webhook_secret:
                self.send_json(503, {"error": "webhook secret is not configured"})
                return
            if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != webhook_secret:
                self.send_json(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 65536:
                    raise ValueError("invalid content length")
                update = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(update, dict) or "update_id" not in update:
                    raise ValueError("invalid Telegram update")
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                self.send_json(400, {"error": "invalid request"})
                return
            try:
                service.handle_webhook_update(update)
                self.send_json(200, {"ok": True})
            except Exception as exc:
                LOG.exception("Webhook processing failed")
                service.db.log("ERROR", "Webhook processing failed")
                self.send_json(500, {"ok": False, "error": "processing failed"})
    return Handler
