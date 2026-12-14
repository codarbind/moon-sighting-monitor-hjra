"""Telegram Bot API client using the standard library."""
from html import escape
import json
import time
import urllib.error
import urllib.request


def _html_message(text):
    """Escape plain-text messages and bold standalone heading lines."""
    lines = str(text).splitlines()
    if len(lines) > 1 and lines[0].strip() and not lines[1].strip():
        lines[0] = f"<b>{escape(lines[0], quote=False)}</b>"
    else:
        lines = [escape(line, quote=False) for line in lines]
    if len(lines) > 1 and lines[0].startswith("<b>"):
        lines[1:] = [escape(line, quote=False) for line in lines[1:]]
    return "\n".join(lines)


class Telegram:
    def __init__(self, token):
        self.token = token

    def _call(self, method, data=None, timeout=35, retries=3):
        if not self.token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        payload = json.dumps(data or {}).encode("utf-8")
        for attempt in range(retries):
            request = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    body = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                try:
                    error_body = json.loads(exc.read().decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    error_body = {}
                description = (
                    error_body.get("description")
                    if isinstance(error_body, dict) else None
                )
                if exc.code == 429:
                    parameters = (
                        error_body.get("parameters", {})
                        if isinstance(error_body, dict) else {}
                    )
                    try:
                        retry_after = int(parameters.get("retry_after", 1))
                    except (AttributeError, TypeError, ValueError):
                        retry_after = 1
                    if attempt + 1 < retries:
                        time.sleep(retry_after)
                        continue
                message = f"Telegram {method} failed with HTTP {exc.code}"
                if description:
                    message += f": {description}"
                raise RuntimeError(message) from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                if attempt + 1 < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                reason = getattr(exc, "reason", exc)
                raise RuntimeError(
                    f"Telegram {method} failed: {reason}") from exc
            if not body.get("ok"):
                raise RuntimeError(body.get("description", "Telegram rejected request"))
            return body["result"]
        raise RuntimeError(f"Telegram {method} failed")

    def send(self, chat, text, reply_markup=None):
        data = {
            "chat_id": chat,
            "text": _html_message(text),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            data["reply_markup"] = reply_markup
        return self._call("sendMessage", data)

    def set_my_commands(self, commands):
        return self._call("setMyCommands", {"commands": [
            {"command": command, "description": description}
            for command, description in commands
        ]})

    def set_webhook(self, url, secret, max_connections=40):
        return self._call("setWebhook", {
            "url": url,
            "secret_token": secret,
            "allowed_updates": ["message", "callback_query"],
            "max_connections": int(max_connections),
        })

    def webhook_info(self):
        return self._call("getWebhookInfo")

    def delete_webhook(self, drop_pending_updates=False):
        return self._call("deleteWebhook", {
            "drop_pending_updates": bool(drop_pending_updates)})

    def answer_callback_query(self, callback_query_id, text=None):
        data = {"callback_query_id": callback_query_id}
        if text:
            data["text"] = text
        return self._call("answerCallbackQuery", data)

    def updates(self, offset):
        return self._call("getUpdates", {
            "offset": offset,
            "timeout": 25,
            "allowed_updates": ["message", "callback_query"],
        }) or []
