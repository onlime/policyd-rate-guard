# CHANGELOG

## [v1.1.1](https://github.com/onlime/policyd-rate-guard/releases/tag/v1.1.1) (2026-12-27)

For large mail servers, tested with 50 million messages, 500,000 senders and up to 300 mails per second: with a slow disk, the alert on many networks and the nightly purge could keep the database so busy that mails had to wait, and after 8 seconds were answered with `FAIL_ACTION` without being counted. Includes a database migration, see "Upgrading from 1.1.0" and "Large databases" in the README.

**Fixed:**

- **Alert on many networks** (`NETWORKS_ALERT_THRESHOLD`, new in 1.1.0): only one message at a time reads its sender's last 24 hours. 1.1.0 allowed one per sender, so several busy senders could occupy all workers. The index `messages_ratelimit_id_created_at_index` now has all columns of that query (`client_address` and `blocked` added), so the rows don't have to be read from the table any more. An upgrade from 1.0 builds it only once, because the first migration of 1.1.0 already builds the new one now.
- **Nightly purge** (`MESSAGE_RETENTION`): 1,000 instead of 10,000 messages per batch, and a pause after each one. With a slow disk, the purge slowed down the counting, or failed every night, because a batch took longer than the read timeout of 10 seconds. It also stops after 20 hours and goes on the next night, as the counters aren't reset while a cleanup is still running.
- **Nightly reset of the counters:** in batches of 1,000 senders. Before, all senders were locked at once: with hundreds of thousands of them, mails had to wait for a second, or several with a slow disk.

**Changed:**

- The index `messages_ratelimit_id_foreign` is dropped, as the foreign key can use the new one. 1.0 and 1.1.0 work with the new schema too.

## [v1.1.0](https://github.com/onlime/policyd-rate-guard/releases/tag/v1.1.0) (2026-12-27)

Reports abuse: a stolen password used by a botnet now shows in the log and in the webhook. Includes database migrations, see "Upgrading from 1.0" in the README. Use the Ansible role [`onlime.policyd_rate_guard`](https://github.com/onlime/ansible-role-policyd-rate-guard) v1.1.0.

**Added:**

- **Summary when a sender reaches the quota:** the number of messages, blocked messages, different client IPs and different networks (IPv4 `/16`, IPv6 `/32`) of the last 24 hours, in the log line of the message that reached the quota and in the webhook payload (`messages_24h`, `blocked_24h`, `client_ips_24h`, `networks_24h`). The last 24 hours, because the counters are reset at midnight, and a sender blocked shortly afterwards would look harmless.
- **Alert on many networks, also below the quota:** with the new setting `NETWORKS_ALERT_THRESHOLD` (off by default), a sender that has sent from this many different networks within 24 hours is logged as a WARNING (`status=ACCEPTED (MANY_NETWORKS)`, with the same numbers) and reported to the webhook, at most once in 24 hours. It doesn't block anything.
- New key `event` in the webhook payload: `quota_reached` or `many_networks`. **Before you set `NETWORKS_ALERT_THRESHOLD`, make sure that the receiving side looks at it**, otherwise it takes the alert for a reached quota. All new keys can be used as placeholders in `WEBHOOK_URL`.
- The `messages` table has the client's HELO name and the SASL method (`helo`, `sasl_method`), which were only in the log.

**Removed:**

- The columns `cc_addr`, `bcc_addr` and `subject` of the `messages` table. They have always been empty, and there is no way to fill them: Postfix only passes the data of the SMTP session and the envelope to a policy service. `Cc` and `Subject` are message headers, which aren't part of the [policy protocol](https://www.postfix.org/SMTPD_POLICY_README.html), and Postfix asks at the `DATA` command, before the client has sent the message (so they aren't in the queue yet either). `Bcc` recipients can't be told apart from others: they only show up as envelope recipients, included in `rcpt_count`. See "What can't be logged" in the README.

**Changed:**

- New index on `messages` (`ratelimit_id`, `created_at`) and new column `networks_alerted_at` in `ratelimits`. `check` covers the new statements, so a deployment stops if the migrations are missing.
- **The database should be `utf8mb4`.** The Ansible role creates it that way, and the setup in the README now does too. If you created yours by hand, check it with ``SHOW CREATE TABLE `messages` ``: with another charset, a message whose HELO name has an emoji is counted, but not stored. ``ALTER TABLE `messages` CONVERT TO CHARACTER SET utf8mb4`` fixes that. It blocks writes to the table while it runs, so do it at a quiet time.
- **Log format:** the line of a message that is reported (reached quota or many networks) has the numbers of the last 24 hours before `status=`, which stays at the end of the line. The brackets after the status can have several reasons, separated by a comma, e.g. `status=BLOCKED (QUOTA_LIMIT_REACHED, MANY_NETWORKS)`. The lines of all other messages are unchanged.
- The existing keys of the webhook payload are unchanged. 1.0 works with the new schema too, so there is no need to undo the migrations for a way back.

**Fixed:**

- A restart waits up to 2 s for a message that is still being counted after its answer (`FAIL_ACTION` after 8 s, with a slow database). 1.0 didn't, so the webhook of a sender that reached the quota with this message was lost (logged at ERROR).
- A webhook call that can't be started because the system has no more threads is logged at ERROR.

## [v1.0.0](https://github.com/onlime/policyd-rate-guard/releases/tag/v1.0.0) (2026-11-08)

A rewrite for Debian 13 (Python 3.13+, Postfix 3.10, systemd 257) with several security fixes. **Upgrade the Ansible role [`onlime.policyd_rate_guard`](https://github.com/onlime/ansible-role-policyd-rate-guard) to v1.0.0 together with this release**: the layout, the service user and the units changed, and role 0.x can't deploy it (see "Upgrading from 0.7.x" in the README).

**Security:**

- **Rate limit bypass by padding:** 0.x read only the first 2048 bytes of a policy request. Postfix sends `helo_name`, `sender`, `client_name` and `reverse_client_name` before `sasl_username`, so an authenticated sender could push `sasl_username` out of the request (e.g. with a 1900-character MAIL FROM local part, which Postfix accepts) and was answered with `DUNNO` without being counted. Requests are now read completely (up to 64 KiB, beyond that `DEFER_IF_PERMIT`), invalid UTF-8 no longer raises.
- **Rate limit bypass by concurrency:** counters were read, incremented in Python and written back as absolute values. Parallel mails of one sender lost updates (30 parallel first mails were counted as 4) and the first mails of a new sender ran into a duplicate key error, answered with `DUNNO`. Counting is now a single atomic upsert; the daemon never writes `quota`, so quota changes made meanwhile (e.g. by an admin tool) are kept.
- A blocked sender's mail was accepted (`DUNNO`) whenever anything failed after the decision, e.g. storing a `From` address longer than 255 characters under strict SQL mode. Values are clamped to the column sizes and the decision is always sent.
- **Counter overflow:** `msg_counter`, `rcpt_counter`, `msg_total` and `rcpt_total` stop at 4294967295, the maximum of their `int unsigned` columns (`LEAST(… + n, 4294967295)` in the upsert). The totals are never reset, and blocked retries keep adding up to 1000 recipients each: once a total overflowed, every request of that sender failed under strict SQL mode (the MySQL default) and was answered with `FAIL_ACTION` (`DUNNO`), so its mail passed uncounted for good; under non-strict SQL mode the value was silently capped. The totals are statistics only: blocking uses the daily `msg_counter` and `rcpt_counter` (reset every night), so a total at the cap just stops growing and has no effect on the decision.
- `recipient_count` is validated: a negative value (anyone who can connect to the policy port can send one) reset a sender's counter under non-strict SQL mode.
- Sentry no longer receives local variables of stack frames, which included the webhook secret and the database password; events are scrubbed of email addresses, secrets and tokens, and carry no HTTP breadcrumbs (the webhook URL contains the mailbox). No Sentry trace headers on the webhook calls (their `baggage` carried the DSN's public key).
- Database connect, read, write and lock wait timeouts, and a decision within 8 s: a request that can't be decided in time gets `FAIL_ACTION` before Postfix's timeout, and one still waiting for a worker is dropped. A slow or locked database can no longer make requests pile up, or get a message counted twice when Postfix retries.
- The configuration is read from an explicit file only (`load_dotenv()` searched parent directories) and lives in `/etc/policyd-rate-guard/` instead of the code directory.
- The systemd units run as a dedicated user `policyd-rate-guard` (instead of `postfix`, the mail owner) with full sandboxing (`systemd-analyze security`: 1.1 instead of 9.0).
- Dependencies are installed as binary wheels only, so none of their build scripts run at install time (setuptools, itself a wheel, only builds PolicydRateGuard from the checkout).

**Changed (breaking):**

- Requires Python 3.13+ (Debian 13). Only PyMySQL is supported (`DB_DRIVER=sqlite3` is gone, the SQL is MySQL-specific); tested with MySQL 8.4 and 9.7 and MariaDB 12.3.
- Package layout `src/policyd_rate_guard/`; run with the console script `venv/bin/policyd-rate-guard [serve|cleanup|check]`. `run.py`, `cleanup.py`, `setup.py` and `app/` are removed.
- New systemd socket unit `policyd-rate-guard.socket`; the service needs it (`--require-socket-activation`), `Type=notify`.
- `SOCKET` only takes `host,port` (used without socket activation). A unix socket is set up in the socket unit (`ListenStream=/path`, in a directory only root can write to, not Postfix's `private/`), see the README.
- Configuration file `/etc/policyd-rate-guard/policyd-rate-guard.env` (or `--env-file`/`POLICYD_ENV_FILE`). The variable names are unchanged, but invalid values now stop the daemon at startup with a list of all errors.
- `LOG_MSG_PREFIX` is removed. The log line format is unchanged (as with `LOG_MSG_PREFIX=False`, which the Ansible role sets since 0.5.1); the queue ID prefix stays.
- Webhook: `https://` is required unless `WEBHOOK_ALLOW_HTTP=True`; placeholders in `WEBHOOK_URL` are URL-encoded and checked at startup (names only, no format spec); `rcpt_count` in the payload is an integer.
- Webhook: the simple token (`sha256(secret + sender)` in the `{token}` placeholder, static and replayable) is removed. The webhook always sends a JWT in the `Authorization: Bearer` header, with the same claims as before; `WEBHOOK_USE_JWT=False` and `{token}` are rejected at startup. `WEBHOOK_SECRET` must be base64 encoded and decode to at least 32 bytes, the minimum for HS256 (a shorter key fails on the receiving side, e.g. lcobucci/jwt 5).
- `DB_POOL_MAXSHARED` and `DB_POOL_MAXUSAGE` are ignored (PyMySQL connections can't be shared, and DBUtils doesn't recycle connections inside transactions), and so is `DB_POOL_MINCACHED` (connections are opened when needed, so a database that's down at startup doesn't stop the daemon).
- `DB_LOCK_WAIT_TIMEOUT` is limited to 1–7 s, so a lock wait ends before the 8 s decision limit (and Postfix's `timeout=10s`).
- An invalid `SENTRY_DSN` is a configuration error.

**Improved:**

- asyncio server with persistent connections, as Postfix's policy protocol expects (0.x closed the connection after each request), idle timeout and graceful shutdown on `SIGTERM`; database work runs in a bounded thread pool, requests without `sasl_username` (inbound mail) are answered without the database.
- systemd socket activation: the listening socket survives restarts, Postfix's connections wait instead of falling back to `DUNNO`.
- The webhook is called after the reply to Postfix, in its own thread, with timeouts.
- Correct queue IDs in the log under concurrency (0.x shared them across threads); control characters (also C1, and the Unicode line separators) are escaped in every logged value. The log line format is unchanged.
- The log file is reopened after rotation, logrotate no longer restarts the daemon.
- The webhook payload's `timestamp` is the time of the message (0.x always sent the daemon's start time).
- Daily cleanup resets counters in one statement and purges old messages in batches. Each batch reads the oldest messages through the `created_at` index and deletes them by id, so the first purge of years of messages (0.x kept them forever) takes about as long per batch as any later one, whatever plan the optimizer would choose for a `DELETE … ORDER BY … LIMIT`.
- An ERROR (once per stage) if the daemon is used outside the DATA, BDAT or END-OF-MESSAGE stage, where the recipient count is final; a request with a protocol state that Postfix never sends is answered as invalid.
- The nightly cleanup is retried by systemd every minute for about an hour if resetting the counters fails (e.g. a row locked at midnight); a failed purge is logged and continued the next night.
- `check` runs the statements of a policy request and of the cleanup (reset and purge) in a transaction that is rolled back, so a missing privilege, index or an unsuitable binlog format fails the check (and the Ansible deployment) instead of every request or every nightly cleanup.
- Webhook failures are logged at ERROR, with the queue ID of the message. A restart waits for a webhook call in flight for 2 s at most: a hanging call (e.g. DNS) kept the old process alive, and Postfix's requests waited in the socket until it gave up and retried them, which counted those messages twice. The same goes for a client that never reads its replies: it is disconnected after 5 s, and a shutdown no longer waits for it. A shutdown also waits briefly for workers still storing a decision; a webhook they would start afterwards is logged at ERROR instead of being lost silently.
- A message counted after Postfix already got `FAIL_ACTION` (decision timeout) is logged and stored with the answer Postfix actually got (`status=ACCEPTED (DECIDE_TIMEOUT)` for `DUNNO`), and its webhook still fires; one counted just before the timeout gets its decision instead of `FAIL_ACTION`.
- Postfix gets the decision as soon as the message is counted; the `messages` row, the log line and then the webhook follow (a receiver that looks the message up finds it). A slow insert into `messages` (e.g. a lock) no longer delays the mail. An error after the timeout answer (also a failed insert) is logged as a WARNING, not as a second ERROR.
- A failing Sentry initialization no longer stops the daemon, and its `fqdn` tag is looked up in the background (DNS could otherwise delay the start while Postfix waits).
- Logs of libraries (urllib3, Sentry, yoyo) no longer end up in the policy log.

**Added:**

- `DB_UNIX_SOCKET`, `DB_POOL_MAXCONNECTIONS`, `DB_LOCK_WAIT_TIMEOUT`, `FAIL_ACTION`, `WEBHOOK_ALLOW_HTTP`.
- `check` command to validate the configuration and the database connection (used by the Ansible role before restarting).

**Development:**

- pyproject.toml with the dependencies pinned to minor versions, installed with plain pip (also in production, `pip install .`). ruff (also as pre-commit hook) and mypy, pytest (unit, concurrency, database and end-to-end tests through a real Postfix), GitHub Actions for MySQL 8.4, MySQL 9.7 and MariaDB 12.3 on Python 3.13 (and 3.14) and for the end-to-end tests, pip-audit and Dependabot.

## [v0.7.4](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.7.4) (2026-02-24)

**Improved:**

- Updated docker-compose `policyd` service Docker image from `python:3.11` to `python:3.13`
- Updated docker-compose `db` service Docker image from `mysql:8.0` to `mysql:8.4`
- Removed legacy `distutils` dependency and replaced `strtobool` implementation with a custom one
- Upgraded packages: DBUtils 3.1.2, cryptography 46.0.5, PyMySQL 1.1.2, python-dotenv 1.0.2, requests 2.32.5, sentry-sdk 2.53.0

## [v0.7.3](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.7.3) (2024-05-21)

**Improved:**

- Improved PEP8 Python code style: Added configuration for [YAPF](https://github.com/google/yapf) and applied yapf formatting rules.
- Upgraded packages: DBUtils 3.1.0, cryptography 42.0.7, PyMySQL 1.1.1, python-dotenv 1.0.1, requests 2.32.2, sentry-sdk 2.2.1

**Security:**

- **It is strongly recommended to upgrade all pip packages, as [PyMySQL 1.1.1](https://github.com/PyMySQL/PyMySQL/releases/tag/v1.1.1) fixes a SQL Injection vulnerability ([CVE-2024-36039](https://github.com/advisories/GHSA-v9hf-5j83-6xpp)).**


## [v0.7.2](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.7.2) (2023-09-11)

**Improved:**

- Webhook authentication token type (Simple hashed token vs. JWT token) can now be configured with new env var `WEBHOOK_USE_JWT` and no longer depends on whether you pass the token as query param (not recommended for JWT tokens) or `Authorization: Bearer` header.
- Webhook JWT token now contains all necessary claims for strict verification: `sub` (Subject), `iss` (Issuer), `iat` (Issued At), `nbf` (Not Before), `exp` (Expiration Time).

**Fixed:**

- Webhook JWT token is now correctly encoded using base64 decoded secret (`WEBHOOK_SECRET`) as key. Previously, we forgot to decode it, but always recommended (and still do!) to use a base64 encoded secret.

## [v0.7.1](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.7.1) (2023-09-11)

**Improved:**

- You can now use any key of the passed JSON object (payload of the POST request) in your `WEBHOOK_URL` as a placeholder. All placeholders are optional.
- Added `Accept: application/json` header to webhook POST requests.

## [v0.7.0](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.7.0) (2023-09-08)

**Improved:**

- Updated docker-compose `policyd` service Docker image from `python:3.8` to `python:3.11`
- Improved Python code style by fixing all Flake8 linting warnings.

**Added:**

- Added configurable webhook API call to trigger sender notification when reaching his quota limit (on first block). For authentication, it supports both simple token (passed as query param) and JWT token (passed as `Authorization: Bearer` header).
- Added new environment variables for external webhook API: `WEBHOOK_ENABLED`, `WEBHOOK_URL`, `WEBHOOK_SECRET`

**Fixed:**

- Prevent multiple logger instances by accessing a static `logger` variable. This fixes `ResourceWarning: unclosed file` exceptions which could have occurred in testing.

## [v0.6.1](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.6.1) (2023-09-06)

**Improved:**

- Code cleanup: Using relative imports.
- Code cleanup: Simplified parsing of data using dict comprehension in `Handler`.
- Refactoring: moved `PrefixedLogger` class into its own file.

**Added:**

- Database cleanup job now also purges old messages, if enabled through `MESSAGE_RETENTION` env var.
- Introduced new environment variable `MESSAGE_RETENTION` to control number of days to keep messages in the database. Defaults to `0` (keep forever).

## [v0.6.0](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.6.0) (2023-09-01)

**Improved:**

- Improved performance and stability by introducing database connection pooling, using [DBUtils PooledDB (pooled_db)](https://webwareforpython.github.io/DBUtils/main.html#pooleddb-pooled-db)
- Moved logger and db cleanup code into destructor of `Handler`.
- Refactored `database.db` to `app.db` to simplify project structure.

**Added:**

- Added environment variables `DB_POOL_MINCACHED`, `DB_POOL_MAXCACHED`, `DB_POOL_MAXSHARED`, `DB_POOL_MAXUSAGE` for db connection pooling fine-tuning.

**Fixed:**

- Fix `Lost connection to MySQL server during query ` and ``AttributeError: 'NoneType' object has no attribute 'read'` (on db cursor) connectivity issues by introducing connection pooling.

## [v0.5.1](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.5.1) (2023-08-30)

**Added:**

- Added `LOG_MSG_PREFIX` (boolean) environment variable which is enabled by default. Prefix all log messages with a prefix containing information about the calling filename, class, and function name, e.g. `ratelimit.py Ratelimit.update() - `.
- Always prepend log messages with message ID (Postfix `queue_id`) if available, independent from `LOG_MSG_PREFIX` feature being enabled/disabled.

**Fixed:**

- Fix edge case where `sasl_username` was set in Postfix DATA but empty. We now bail out early if `sasl_username` either does not exist or is empty.

## [v0.5.0](https://github.com/onlime/policyd-rate-guard/releases/tag/v0.5.0) (2023-08-29)

Initial release with the following feature set:

- **Super easy Postfix integration** using `check_policy_service` in `smtpd_data_restrictions`
- Set **individual sender (SASL username) quotas**
- Limit senders to **number of recipients** per time period
- Automatically fills `ratelimits` table with new senders (SASL username) upon first email sent
- Set your own time period (usually 24hrs) by resetting the counters via Systemd cleanup timer (or cronjob)
- Continues to raise counters (`msg_counter`, `rcpt_counter`) even in over quota state, so you know if a sender keeps retrying/spamming.
- Keeps totals of all messages/recipients sent for each sender (SASL username)
- Stores both **message and recipient counters** in database (`ratelimits` table)
- Stores **detailed information for all sent messages** (`msgid, sender, rcpt_count, blocked, from_addr, client ip, client hostname`) in database (`messages` table)
- **Logs detailed message information to Syslog** (using `LOG_MAIL` facility, so the logs end up in `mail.log`)
- **Maximum failure safety:** On any unexpected exception, the daemon still replies with a `DUNNO` action, so that the mail is not getting rejected by Postfix. This is done both on Postfix integration side and application exception handling side.
- **Block action message** `"Rate limit reached, retry later."` can be configured.
- Lots of configuration params via a simple `.env`
- **Tuned for high performance**, using network or unix sockets, and threading.
- **Secure setup**, nothing running under `root`, only on `postfix` user.
- A super slick minimal codebase with **only a few dependencies** ([PyMySQL](https://pypi.org/project/pymysql/), [python-dotenv](https://pypi.org/project/python-dotenv/), [yoyo-migrations](https://pypi.org/project/yoyo-migrations/)), using Python virtual environment for easy `pip` install. PyMySQL is a pure-Python MySQL client library, so you won't have any trouble on any future major system upgrades.
- Provides an Ansible Galaxy role [`onlime.policyd_rate_guard`](https://galaxy.ansible.com/onlime/policyd_rate_guard) for easy installation on a Debian mailserver.
- A **well maintained** project, as it is in active use at [Onlime GmbH](https://www.onlime.ch/), a Swiss webhoster with a rock-solid mailserver architecture.
