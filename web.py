"""HTTP webhook and health server."""
from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = logging.getLogger(__name__)


class ApplicationServer(ThreadingHTTPServer):
    daemon_threads = True


def make_handler(service, webhook_path, webhook_secret):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            LOG.info("HTTP %s", fmt % args)

        def send_json(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.split("?", 1)[0] == "/health":
                try:
                    service.db.health_check()
                    self.send_json(200, {"status": "ok", "database": "connected"})
                except Exception:
                    self.send_json(503, {"status": "degraded", "database": "unavailable"})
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
