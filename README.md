# Nigerian Moon-Sighting Monitor

An always-running Python service that checks the configured official FxTwitter RSS feed, verifies likely Nigerian moon-month declarations with optional OpenRouter, and sends opt-in Telegram notifications. PostgreSQL stores users, calendar anchors, posts, declarations, reminder completions, activity, and per-recipient notification delivery state.

## Public website (GitHub Pages)

The static landing page is in [`docs/`](docs/). To publish it:

1. Push this repository to GitHub.
2. Open the repository's **Settings → Pages**.
3. Under **Build and deployment**, choose **Deploy from a branch**.
4. Select the `master` branch and the `/docs` folder, then save.
5. Wait for the Pages deployment to finish. The site will be available at
   <https://codarbind.github.io/moon-sighting-monitor-hjra/>.

The landing page links to the Telegram bot at <https://t.me/HJRAbot>. GitHub
Pages hosts only the static website; the Telegram bot still needs its separate
application hosting and database/cache services described below. Search engine
indexing can take time and is not guaranteed. The page includes a sitemap and
robots file to help crawlers find it.

## Setup

1. Copy `.env.example` to `.env`. Set `DATABASE_URL` to a PostgreSQL connection URL and `REDIS_URL` to your Redis connection URL. Create a bot with Telegram's **@BotFather** and set `TELEGRAM_BOT_TOKEN`. Set `TELEGRAM_ADMIN_IDS` to your numeric Telegram user ID (comma-separated for more admins).
2. Optionally add OpenRouter credentials. Automatic broadcasting deliberately requires OpenRouter verification; without it, candidates are stored but never treated as official declarations.
3. Set a trusted local Hijri anchor: the Gregorian date corresponding to Hijri day 1, taken from an authoritative Nigerian declaration or calendar:

   `py main.py --set-anchor Shaban 2026-02-17`

4. Start the web process: `py main.py`. `RUN_SCHEDULER_IN_WEB=true` runs periodic jobs in the same process. For a recovery run use `py main.py --once`; `py main.py --check-now` requests an RSS check, which still runs only on Hijri day 29.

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

On a new user's first `/start`, the bot explains why the time zone matters and
asks whether they are in Nigeria. Users can choose Yes, No, or Skip. A Yes
answer asks for their city and uses `Africa/Lagos`; a No answer asks for their
city and country, then provides a Google search for the IANA time zone. Users
should enter the exact identifier shown in Google's response so reminders arrive
at the right local time. Skip keeps the current time zone. Users can also set it
later with `/timezone`.

### Worship reminders

Recurring reminder times are evaluated in each recipient's saved IANA timezone,
not the server's timezone. Users can set theirs with `/timezone Europe/London`;
`TIMEZONE` is the fallback for users without a saved timezone. Scheduled
instants are persisted in UTC, so changing the host timezone does not shift
delivery. DST gaps are skipped (a wall-clock time that does not exist), and a
repeated wall-clock time is sent once at its first occurrence.

Administrators manage reminder definitions in [`reminders.yaml`](reminders.yaml)
without changing Python code. Set `WORSHIP_REMINDER_CONFIG` to a mounted YAML
file path if the deployment needs a persistent external config. Each reminder
has an ID, name, category/preference, message, and one or more local time groups.
For example:

```yaml
reminders:
  - id: zuhr
    name: Zuhr reminder
    category: prayer
    preference: prayer_reminders
    message: "A reminder before Zuhr."
    schedules:
      - time: "12:10"
        timezones: [Africa/Lagos]
      - time: "11:40"
        timezones: [Europe/London]
```

Add a schedule group for every supported timezone; a user's saved timezone
must match a configured IANA name to receive that reminder. The default file
only defines the existing `Africa/Lagos` schedules. The application does not
calculate astronomical prayer times, so administrators must choose each
timezone's reminder time (for example, a few minutes before that location's
prayer time). The YAML is reloaded during schedule reconciliation, which runs
hourly by default; edits are reflected on its next run. Schedules support
optional `weekdays` (`0` is Monday through `6` Sunday) and `every_n_days` with
an `interval_anchor`. Delivery keys include reminder ID, local date, timezone,
and scheduled time to prevent duplicates while allowing multiple daily
occurrences.

The default Lagos times are Subh 05:40, Zuhr 13:00, Asr 15:40, Maghrib 18:30,
Isha 19:40, Duha 09:00 and 11:00, Tabaraka 21:10, Tahajjud preparation 21:30,
and Baqarah 20:15 every three days. Sunnah fasting reminders run at 19:00 on
Sunday and Wednesday; Surah Al-Kahf reminders run at 19:30 Thursday and 17:20
Friday. Mosque attendance reminders run each Friday at 12:30 and 15:00
Africa/Lagos: the first asks users to arrive before the imam starts the sermon;
the second records whether they entered before the imam came in. These times are
examples for the configured timezone, not calculated prayer times.

The new-Islamic-day reminder is managed in the same YAML file and uses the
recipient's configured timezone. The separate daily Hijri date broadcast also
runs at the recipient's local `DAILY_HIJRI_HOUR` (default 06:00). White Days
reminders are evaluated against the recipient's local Hijri date and sent at
the configured Maghrib clock time (currently 18:30). These calendar-based
notifications retain their existing content and preferences. Use `/worship_on`
to enable all worship reminders, or enable categories independently with
`/fasting_on`, `/prayer_on`, and `/duha_tahajjud_on`; matching `_off` commands
disable them. Duha and Khaf reminders include an "I've done it" button.
`WORSHIP_REMINDER_GRACE_SECONDS` defaults to 900, allowing a recent missed tick
after restart without sending old notifications. Message copy can be overridden
with `WORSHIP_REMINDER_<ID>_MESSAGE` (for example
`WORSHIP_REMINDER_SUBH_MESSAGE`).

### Admin notification dashboard

Set `ADMIN_DASHBOARD_TOKEN` to a long, unique secret, then open
`https://<your-service-host>/admin/reminders` and authenticate with username
`admin` and that token as the password. The dashboard refreshes every 15 seconds
and uses Africa/Lagos for its daily report boundary; each delivery time is
displayed with that recipient's timezone. Scheduled, in-progress, sent, failed, skipped,
and cancelled states are read from the durable delivery ledger used for
idempotency and retries, with attempt timing and status details. Failed
deliveries show the latest captured error and retry time; skipped and cancelled
occurrences show the recorded reason when available. “Sent” means Telegram
accepted the message; the Bot API does not provide recipient delivery/read
receipts. Keep the dashboard
behind HTTPS and do not reuse the Telegram webhook secret.
The dashboard also lists time zones with users but without schedules for one or
more configured reminders, so administrators can add the missing schedules.

Bot messages use Telegram HTML parse mode. Plain text is escaped before sending,
and heading lines are bolded to keep dynamic content safe and readable.

Administrators only: `/admin_help` (or `/admin_manual`) displays the administrator manual; `/admin_status`, `/admin_monitor_on`, `/admin_monitor_off`, `/admin_fetch`, `/admin_test`, `/admin_test REMINDER_ID`, `/admin_date`, `/admin_calendarhistory`, and the calendar correction commands are also available. `/admin_test REMINDER_ID` sends a configured reminder immediately using a unique test delivery ID, so it can be repeated at any time without consuming the scheduled occurrence. Use IDs such as `duha_early`; invalid IDs return the available list. The browser notification dashboard is at `/admin/reminders`. Calendar corrections are prepared as pending actions and require `/admin_confirm` or can be discarded with `/admin_cancel`.
The authenticated dashboard shows each notification's stored JSON payload for both upcoming deliveries and delivery history.

It starts checking after 22:00 Africa/Lagos on Hijri day 29. Admin monitoring does not bypass the day-29 restriction. White Days reminders run on anchor-derived Hijri days 13 and 14. PostgreSQL delivery keys prevent duplicates after restarts.

## Tests

Set `TEST_DATABASE_URL` to a disposable PostgreSQL database whose name contains
`test`, then run `py -m unittest discover -s tests -v`. Tests clear that
database's application tables and never send Telegram messages.

## VPS / systemd

Copy the project and `.env` to `/opt/moon-sighting-monitor`; install the supplied unit:

```sh
sudo cp moon-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now moon-monitor
sudo systemctl status moon-monitor
```

Use `journalctl -u moon-monitor -f` for logs and restart with `sudo systemctl restart moon-monitor`. The web service exposes `/health` and `/telegram/webhook`. Set `RUN_SCHEDULER_IN_WEB=true` to run scheduled jobs in-process; otherwise, configure the external jobs below.

The authenticated reminders dashboard shows whether `RUN_SCHEDULER_IN_WEB` is set,
its value, and whether the in-process web scheduler thread is running. It cannot track
external cron processes, which start and exit for each job.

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

`notifications` runs once per minute to support the existing grace/recovery
window. Reminder wall-clock times use the recipient's configured timezone;
scheduled instants are converted to UTC before dispatch, so the server and cron
timezone do not change delivery times. `CRON_TZ` only controls when cron invokes
the jobs. It does not poll RSS or rebuild the dashboard. The declaration
job is bounded by its existing day-29, retry-count, and retry-time checks. Missed invocations
recover on the next run within each job's existing grace/retry policy; no catch-up loop sends
stale notifications. For Render Free, use the single web service in `render.yaml`; do not
create the separate paid Cron services.

### PostgreSQL

PostgreSQL is the only supported database in development and production. Set
the connection URL:

```text
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require
```

The application creates and migrates its tables at startup. Use the complete
connection URL from your PostgreSQL provider and keep it secret. Tests use a
separate disposable PostgreSQL database through `TEST_DATABASE_URL`; its name
must include `test`, because each test clears its application tables.

### Redis

Set `REDIS_URL` to the complete connection URL from your Redis provider and keep it
secret. Redis is used for the shared `state` read cache; PostgreSQL remains the
source of truth. If Redis is temporarily unavailable, state reads fall back to
PostgreSQL and log the cache failure.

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

The application uses Redis as an on-demand shared cache for `state` values. Entries expire
after `STATE_CACHE_TTL_SECONDS` (default: 300 seconds); application writes update Redis
immediately. Coordination keys (`monitoring`, `telegram_offset`, pending actions, and
`declaration_rss:*`) use the shorter `STATE_CACHE_VOLATILE_TTL_SECONDS` (default: 5 seconds).
Code that requires the latest committed value can call `get_state(key, fresh=True)`; the
Telegram offset and scheduler monitoring flag do so. No state is loaded at startup solely
to populate this cache.

Scheduler coordination is durable through the job-lease and delivery tables. Direct changes
to PostgreSQL state are visible after the cache expires or when explicitly invalidated.
`db.state_cache_stats()` and
`db.log_state_cache_stats()` expose per-process lookup, hit, miss, query, invalidation, and
fresh-read counters.

## Important limits

Hijri observation cannot safely be inferred from Gregorian dates: this app requires an explicit, auditable anchor and updates it only after verification. RSS, Telegram, and OpenRouter errors are logged; the next tick retries. Confirm the configured source account is authoritative. Never commit credentials; rotate any credential that was pasted into a chat or prompt.
