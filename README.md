# Nigerian Moon-Sighting Monitor

An always-running, standard-library Python service that checks the configured official FxTwitter RSS feed, verifies likely Nigerian moon-month declarations with optional OpenRouter, and sends opt-in Telegram notifications. SQLite stores users, calendar anchors, posts, declarations, activity, and delivery idempotency keys.

## Setup

1. Copy `.env.example` to `.env`. Create a bot with Telegram's **@BotFather** and set `TELEGRAM_BOT_TOKEN`. Set `TELEGRAM_ADMIN_IDS` to your numeric Telegram user ID (comma-separated for more admins).
2. Optionally add OpenRouter credentials. Automatic broadcasting deliberately requires OpenRouter verification; without it, candidates are stored but never treated as official declarations.
3. Set a trusted local Hijri anchor: the Gregorian date corresponding to Hijri day 1, taken from an authoritative Nigerian declaration or calendar:

   `py main.py --set-anchor Shaban 2026-02-17`

4. Start it: `py main.py`. For a safe one-cycle run use `py main.py --once`; `py main.py --check-now` forces an RSS fetch.

## Telegram commands

Users: `/start`, `/subscribe`, `/unsubscribe`, `/status`, `/reminders_on`, `/reminders_off`, `/settings`, `/reminders_13`, `/reminders_14`, `/reminders_both`, `/help`.

Administrators only: `/admin_status`, `/admin_monitor_on`, `/admin_monitor_off`, `/admin_fetch`, `/admin_test`. Calendar correction is deliberately a local operator command (`--set-anchor`) to prevent an accidental Telegram message from changing the calendar.

It starts checking after 22:00 Africa/Lagos on Hijri days 29 and 30, and continues when admin monitoring is enabled. White Days reminders run on anchor-derived Hijri days 13 and 14. SQLite delivery keys prevent duplicates after restarts.

## Tests

`py -m unittest discover -s tests -v` — tests are local and never send Telegram messages.

## VPS / systemd

Copy the project and `.env` to `/opt/moon-sighting-monitor`; install the supplied unit:

```sh
sudo cp moon-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now moon-monitor
sudo systemctl status moon-monitor
```

Use `journalctl -u moon-monitor -f` for logs and restart with `sudo systemctl restart moon-monitor`. For Render, use the supplied `render.yaml` as a continuously running Web Service. The service
exposes `/health` and `/telegram/webhook`, and also runs the scheduler in-process.

### CloudSync

`DATABASE_PROVIDER=cloudsync` requires the officially supplied CloudSync SQLite extension:

1. Obtain `CLOUDSYNC_DATABASE_ID`, `CLOUDSYNC_API_KEY`, and the supported SQLite extension
   module from CloudSync.
2. Set `CLOUDSYNC_EXTENSION_PATH` to the extension file available to the Render process.
3. Add all three values to the Render environment; never commit the API key.
4. The application initializes the extension with
   `cloudsync_network_init(...)` and `cloudsync_network_set_apikey(...)`, creates/verifies
   the versioned tables, and fails startup if the remote database is unavailable.

No public Python CloudSync SDK or endpoint could be verified for this database ID, and the
generic package named `cloudsync` on PyPI is unrelated file synchronization software. Therefore
the application intentionally does not invent a REST protocol or silently use local SQLite in
production. A local SQLite database is used only when `APP_ENV` is not `production` and
`DATABASE_PROVIDER=local`.

### Telegram webhooks

Set the public HTTPS Telegram URL and secret, then run:

```sh
python main.py --setup-webhook
python main.py --webhook-status
python main.py --delete-webhook
```

The HTTP endpoint validates `X-Telegram-Bot-Api-Secret-Token`, persists Telegram `update_id`
values, and processes `/start`, subscription, reminder, settings, and callback updates.
Production uses webhooks rather than `getUpdates` polling.

### Render

The Render service must remain running continuously (not a cron request job). Run one web
instance until database-backed scheduler locking is added; horizontal replicas can otherwise
duplicate scheduled announcements and reminders. Webhook deliveries and notifications use
unique database constraints for retry recovery. Restart recovery does not require an incoming
HTTP request to keep the scheduler alive.

## Important limits

Hijri observation cannot safely be inferred from Gregorian dates: this app requires an explicit, auditable anchor and updates it only after verification. RSS, Telegram, and OpenRouter errors are logged; the next tick retries. Confirm the configured source account is authoritative. Never commit credentials; rotate any credential that was pasted into a chat or prompt.
