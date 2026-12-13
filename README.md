# Nigerian Moon-Sighting Monitor

An always-running, standard-library Python service that checks the configured official FxTwitter RSS feed, verifies likely Nigerian moon-month declarations with optional OpenRouter, and sends opt-in Telegram notifications. SQLite stores users, calendar anchors, posts, declarations, reminder completions, activity, and per-recipient notification delivery state.

## Setup

1. Copy `.env.example` to `.env`. Create a bot with Telegram's **@BotFather** and set `TELEGRAM_BOT_TOKEN`. Set `TELEGRAM_ADMIN_IDS` to your numeric Telegram user ID (comma-separated for more admins).
2. Optionally add OpenRouter credentials. Automatic broadcasting deliberately requires OpenRouter verification; without it, candidates are stored but never treated as official declarations.
3. Set a trusted local Hijri anchor: the Gregorian date corresponding to Hijri day 1, taken from an authoritative Nigerian declaration or calendar:

   `py main.py --set-anchor Shaban 2026-02-17`

4. Start the web process: `py main.py`. In local development, `RUN_SCHEDULER_IN_WEB=true` runs periodic jobs in the same process. For a recovery run use `py main.py --once`; `py main.py --check-now` requests an RSS check, which still runs only on Hijri day 29.

## Automatic calendar initialization

When no confirmed Hijri anchor exists, the bot automatically creates a persistent initialization workflow. To let this workflow fetch the configured RSS feed, set `HIJRI_DAY=29`; without a confirmed anchor, the bot cannot infer the Hijri day and will not fetch the feed. On day 29 it scores candidate declarations and uses OpenRouter for semantic verification only. The workflow uses `CALENDAR_INIT_MAX_RETRIES` as its total attempt count and stops in `FAILED_RETRY_LIMIT` or `NEEDS_ADMIN_REVIEW`.

With a confirmed anchor, routine declaration checks fetch the RSS feed only on Hijri day 29. `RSS_MAX_ATTEMPTS` (default `10`) caps checks for that Hijri month, and `RSS_RETRY_INTERVAL_MINUTES` (default `15`) spaces those attempts out. If no verified declaration is found, the bot notifies administrators and stops RSS polling for that month; it resumes for the next month's day 29. Manual `/admin_fetch` and `--check-now` requests do not bypass these limits.

Before confirmation, `/date` and `/hijri` report that the date is awaiting verification rather than inventing a Hijri date. Administrator commands include `/admin_initcalendar`, `/admin_initstatus`, `/admin_retryinit`, `/admin_cancelinit`, `/admin_confirmcalendar 1448`, `/admin_candidates`, `/admin_users`, `/admin_user`, and `/admin_logs`.

## Telegram commands

Users: `/start`, `/subscribe`, `/unsubscribe`, `/status`, `/reminders_on`, `/reminders_off`, `/settings`, `/reminders_13`, `/reminders_14`, `/reminders_both`, `/help`.

New users start with notification subscriptions and reminder preferences enabled.
Existing users' saved preferences are preserved. `/settings` displays inline
buttons for each preference; using a button saves the change and returns a button
to reverse it. `/start` includes the current Gregorian date and, when the
confirmed calendar is valid, the corresponding Hijri date in that user's
timezone; the Hijri date follows the existing Maghrib transition.

### Worship reminders

Worship reminders use each user's IANA timezone (defaulting to
`TIMEZONE`, or `Africa/Lagos`). Use `/worship_on` to enable all of them, or
enable categories independently with `/fasting_on`, `/prayer_on`, and
`/duha_tahajjud_on`; their matching `_off` commands disable them. Set the local
timezone with `/timezone Africa/Lagos`.

Prayer/Nawafil reminders are sent at 05:40 (Subh), 13:00 (Zuhr), 15:40 (Asr),
18:30 (Maghrib), and 19:40 (Isha). Solatul Duha is reminded at 09:00 and 11:00.
Surah Al-Mulk (Tabaraka) is reminded at 21:10 and Tahajjud preparation at 21:30.
Sunnah fasting preparation is sent at 19:00 on Sunday and Wednesday for Monday
and Thursday respectively. The Islamic date changes at the scheduled 18:30
Maghrib time, and daily Hijri subscribers receive the new date at 18:45. Every
reminder includes a Qur'an reading confirmation button. `WORSHIP_REMINDER_GRACE_SECONDS`
defaults to 900, allowing a recent missed tick after restart without sending old
notifications. Each delivery uses a durable per-user, local-date key, preventing duplicates.
Message copy can be overridden with `WORSHIP_REMINDER_<ID>_MESSAGE` (for example
`WORSHIP_REMINDER_SUBH_MESSAGE`); see `worship_reminders.py` for IDs and defaults.
Surah Al-Kahf (Khaf) reminders run on Thursday at 19:30 and Friday at 17:20 in
each user's configured timezone. These are local clock times, as selected for
this deployment; the project does not currently calculate prayer times. The
Maghrib boundary follows the existing fixed 18:30 local schedule, not an
astronomical prayer-time calculation.
Duha and Khaf reminders include an "I've done it" button. Completions are stored
per Telegram user, reminder, and local date.

### Admin notification dashboard

Set `ADMIN_DASHBOARD_TOKEN` to a long, unique secret, then open
`https://<your-service-host>/admin/reminders` and authenticate with username
`admin` and that token as the password. The dashboard refreshes every 15 seconds
and uses `TIMEZONE` for its daily boundary; worship reminder times remain in each
recipient's configured timezone. Scheduled, in-progress, sent, failed, and
skipped states are read from the same durable delivery ledger used for
idempotency and retries. “Sent” means Telegram accepted the message; the Telegram
Bot API does not expose recipient delivery or read receipts. Keep the dashboard
behind HTTPS and do not reuse the Telegram webhook secret.

Bot messages use Telegram HTML parse mode. Plain text is escaped before sending,
and heading lines are bolded to keep dynamic content safe and readable.

Administrators only: `/admin_help` (or `/admin_manual`) displays the administrator manual; `/admin_status`, `/admin_monitor_on`, `/admin_monitor_off`, `/admin_fetch`, `/admin_test`, `/admin_date`, `/admin_calendarhistory`, and the calendar correction commands are also available. The browser notification dashboard is at `/admin/reminders`. Calendar corrections are prepared as pending actions and require `/admin_confirm` or can be discarded with `/admin_cancel`.

It starts checking after 22:00 Africa/Lagos on Hijri day 29. Admin monitoring does not bypass the day-29 restriction. White Days reminders run on anchor-derived Hijri days 13 and 14. SQLite delivery keys prevent duplicates after restarts.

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

Use `journalctl -u moon-monitor -f` for logs and restart with `sudo systemctl restart moon-monitor`. The web service exposes `/health` and `/telegram/webhook`. Set `RUN_SCHEDULER_IN_WEB=true` to run scheduled jobs in-process; otherwise, configure the external jobs below.

### Scheduled jobs

The notification times are dynamic: the schedule job stores per-user occurrences in the
database, and the notification job checks that queue against the current UTC time. Cron
expressions stay fixed; the command they start reads the current queue and preferences.

For Render Free, `render.yaml` enables `RUN_SCHEDULER_IN_WEB=true` on the web service. Its
background thread queries the next delivery time, sleeps until that delivery, and refreshes
the upcoming queue every 30 minutes by default (`NOTIFICATION_QUEUE_REFRESH_SECONDS`). It
refreshes the queue immediately after the hourly schedule projection and runs the other
maintenance jobs at their existing intervals. This avoids separate Render Cron
services, which are billed separately (Render currently lists a $1/month minimum per
[cron job](https://render.com/docs/cronjobs)). A Free web service sleeps after 15 minutes without inbound traffic, so use an external
health poll at an interval shorter than that if you need the process to remain awake. If it
sleeps or restarts, due notifications can only be delivered within the configured grace
period after the service wakes.

For a local Windows development run, set `RUN_SCHEDULER_IN_WEB=true` in `.env`. For a
Linux/VPS or paid deployment with an external cron, leave it unset or false and run these
commands on the host. All jobs use database-backed leases and delivery rows to prevent
overlapping runs from sending duplicates.

On Linux cron, use the project virtualenv/Python path and set `CRON_TZ=Africa/Lagos`:

```cron
CRON_TZ=Africa/Lagos
* * * * * cd /opt/moon-sighting-monitor && /usr/bin/python3 main.py --job notifications
5 * * * * cd /opt/moon-sighting-monitor && /usr/bin/python3 main.py --job schedule
*/5 * * * * cd /opt/moon-sighting-monitor && /usr/bin/python3 main.py --job month-end
*/15 * * * * cd /opt/moon-sighting-monitor && /usr/bin/python3 main.py --job calendar
*/15 18-23 * * * cd /opt/moon-sighting-monitor && /usr/bin/python3 main.py --job declarations
```

`notifications` runs once per minute to support users in different IANA timezones and the
existing grace/recovery window. It does not poll RSS or rebuild the dashboard. The declaration
job is bounded by its existing day-29, retry-count, and retry-time checks. Missed invocations
recover on the next run within each job's existing grace/retry policy; no catch-up loop sends
stale notifications. For Render Free, use the single web service in `render.yaml`; do not
create the separate paid Cron services.

### CloudSync

`DATABASE_PROVIDER=cloudsync` uses a durable local SQLite replica and synchronizes
it to a CloudSync managed database. It requires the officially supplied CloudSync
SQLite extension:

1. Obtain `CLOUDSYNC_DATABASE_ID`, `CLOUDSYNC_API_KEY`, and the supported SQLite extension
   module from CloudSync.
2. Set `CLOUDSYNC_EXTENSION_PATH` to the extension file available to the Render process.
3. In the CloudSync dashboard's Database Setup, create and deploy the application
   tables with the same schema as `storage.py`: `state`, `users`, `posts`,
   `declarations`, `deliveries`, `processed_updates`, `activity`,
   `calendar_audit`, `calendar_initializations`, `workflow_events`, and
   `scheduler_locks`. The `users`
   table must also include the additive `worship_reminders`, `sunnah_fasting_reminders`,
   `prayer_reminders`, `duha_tahajjud_reminders`, `khaf_thursday_reminders`, and
   `khaf_friday_reminders` integer columns. Enable
   CloudSync for each table. The `deliveries` table must also contain the
   additive columns `scheduled_at TEXT NOT NULL DEFAULT ''`,
   `attempted_at TEXT NOT NULL DEFAULT ''`,
   `status TEXT NOT NULL DEFAULT 'sent'`,
   `attempt_count INTEGER NOT NULL DEFAULT 1`, `error_code TEXT`, and
   `recipient TEXT NOT NULL DEFAULT ''`; add these columns to an existing
   CloudSync deployment before upgrading the application.
4. Set a writable `DATABASE_PATH` for the local replica (for example
   `data/monitor.sqlite3`) and add all environment values to Render; never commit
   the API key. A persistent disk is recommended for the replica, although the
   cloud database remains the recovery source after a restart.
5. On startup the application creates the local schema, calls `cloudsync_init(...)`
   for every application table, configures network authentication, and runs
   `cloudsync_network_sync()`. Each committed write is synchronized and startup
   fails if the first remote synchronization cannot complete.

The current schema uses Telegram IDs and local audit integers as keys. Run only
one writer instance of this service against this database; multiple independent
writers would require a UUID-key schema migration.

No public Python CloudSync SDK or endpoint could be verified for this database ID, and the
generic package named `cloudsync` on PyPI is unrelated file synchronization software. Therefore
the application intentionally does not invent a REST protocol or silently use local SQLite in
production. A local SQLite database is used only when `APP_ENV` is not `production` and
`DATABASE_PROVIDER=local`.

### PostgreSQL (recommended)

For a server-hosted bot, PostgreSQL is the recommended production store. It is
the single durable source of truth and does not require a CloudSync extension,
local replica, or schema-hash setup. Set these deployment variables:

```text
DATABASE_PROVIDER=postgres
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require
```

The application creates and migrates its tables at startup. Use the complete
connection URL from your PostgreSQL provider and keep it secret. The SQLite and
CloudSync adapters remain available only for existing development deployments.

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

Deploy the single web service in `render.yaml`. The in-process scheduler is enabled for its
free-tier setup; continue polling `/health` often enough to keep the service awake. If you have
already created Render Cron services from an older blueprint, remove them to avoid charges.
Scheduled jobs use database leases and delivery keys to prevent duplicate Telegram notifications.

### State-read cache

Each process keeps an on-demand in-memory cache for `state` values. Calendar anchors,
calendar metadata, and dashboard timestamps remain cached until this process writes or
explicitly invalidates them. Coordination keys (`monitoring`, `telegram_offset`, pending
actions, and `declaration_rss:*`) use the bounded
`STATE_CACHE_VOLATILE_TTL_SECONDS` refresh interval (default: 5 seconds). Code that requires
the latest committed value can call `get_state(key, fresh=True)`; the Telegram offset and
scheduler monitoring flag do so. No state is loaded at startup solely to populate this cache.

State caching remains process-local. Scheduler coordination is durable through the job-lease and
delivery tables; configuration changes are observed by the next one-shot process/job.
`db.state_cache_stats()` and `db.log_state_cache_stats()` expose local lookup, hit, miss,
query, invalidation, and fresh-read counters.

## Important limits

Hijri observation cannot safely be inferred from Gregorian dates: this app requires an explicit, auditable anchor and updates it only after verification. RSS, Telegram, and OpenRouter errors are logged; the next tick retries. Confirm the configured source account is authoritative. Never commit credentials; rotate any credential that was pasted into a chat or prompt.
