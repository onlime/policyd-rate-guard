"""Rate limit logic. Tests marked ``db`` run against a real MySQL/MariaDB server."""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pymysql
import pytest

from policyd_rate_guard import ratelimit as ratelimit_module
from policyd_rate_guard.config import DbSettings, Settings, TcpAddress, WebhookSettings
from policyd_rate_guard.db import Database, mysql_errno
from policyd_rate_guard.protocol import parse_request
from policyd_rate_guard.ratelimit import (
    ACTIVITY_SQL,
    PURGE_SELECT_SQL,
    Decision,
    check_writes,
    count_message,
    is_over_quota,
    network,
    purge_messages,
    reset_counters,
)
from policyd_rate_guard.server import PolicyServer, bind_listen_socket
from policyd_rate_guard.service import PolicyService

from .helpers import SECRET, postfix_request

WEBHOOK = WebhookSettings(enabled=True, url='https://example.com/{sender}', secret=SECRET)


def test_is_over_quota() -> None:
    assert not is_over_quota(10, 10, 10)
    assert is_over_quota(11, 10, 10)
    assert is_over_quota(1, 11, 10)


def test_crossed() -> None:
    assert Decision(1, 5, 5, 6, 6, blocked=True, was_blocked=False).crossed
    assert not Decision(1, 5, 5, 7, 7, blocked=True, was_blocked=True).crossed
    assert not Decision(1, 5, 5, 5, 5, blocked=False, was_blocked=False).crossed


def test_deadlock_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, 'sleep', lambda _: None)
    deadlock = pymysql.err.OperationalError(1213, 'Deadlock found when trying to get lock')
    cursor = MagicMock()
    cursor.execute.side_effect = [deadlock, deadlock, 1, 1]
    cursor.fetchone.return_value = {'id': 7, 'quota': 10, 'quota_reset': 10, 'msg_counter': 1, 'rcpt_counter': 2}
    conn = MagicMock()
    conn.cursor.return_value = cursor
    decision = count_message(conn, 'u@example.com', 2, 10)
    assert decision == Decision(7, 10, 10, 1, 2, blocked=False, was_blocked=False)
    assert conn.rollback.call_count == 2


def test_other_errors_are_not_retried() -> None:
    cursor = MagicMock()
    cursor.execute.side_effect = pymysql.err.OperationalError(1205, 'Lock wait timeout exceeded')
    conn = MagicMock()
    conn.cursor.return_value = cursor
    with pytest.raises(pymysql.err.OperationalError) as info:
        count_message(conn, 'u@example.com', 1, 10)
    assert mysql_errno(info.value) == 1205
    assert cursor.execute.call_count == 1
    assert mysql_errno(ValueError('x')) is None


@pytest.mark.parametrize(
    ('address', 'expected'),
    [
        ('192.0.2.1', '192.0.0.0/16'),
        ('192.0.255.254', '192.0.0.0/16'),
        ('2001:db8:ffff::2', '2001:db8::/32'),
        ('unknown', None),
        ('192.0.2.256', None),
        (None, None),
    ],
)
def test_network(address: str | None, expected: str | None) -> None:
    assert network(address) == expected


# --- against a real database -------------------------------------------------------------------------------------


def counters(raw_db: Any, sender: str) -> dict[str, Any]:
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT * FROM `ratelimits` WHERE `sender` = %s', (sender,))
        row: dict[str, Any] = cursor.fetchone()
        return row


def decide(svc: PolicyService, sasl_username: str, rcpt: int = 1, **kwargs: Any) -> Any:
    request = parse_request(postfix_request(sasl_username, recipient_count=rcpt, **kwargs))
    return svc.precheck(request) or svc.decide(request)


@pytest.mark.db
def test_new_sender_gets_default_quota(db: Database, raw_db: Any, sender: str) -> None:
    with db.connection() as conn:
        decision = count_message(conn, sender, 3, 1000)
    assert decision.quota == 1000
    assert (decision.msg_counter, decision.rcpt_counter, decision.blocked) == (1, 3, False)
    row = counters(raw_db, sender)
    assert (row['quota'], row['quota_reset'], row['msg_total'], row['rcpt_total']) == (1000, 1000, 1, 3)


@pytest.mark.db
def test_blocking_semantics(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = PolicyService(make_settings(quota=3, webhook=WEBHOOK), db, logger)
    outcomes = [decide(svc, sender) for _ in range(5)]
    assert [o.action for o in outcomes] == ['OK', 'OK', 'OK', 'DEFER_IF_PERMIT', 'DEFER_IF_PERMIT']
    assert [bool(o.notify) for o in outcomes] == [False, False, False, True, False]  # webhook once
    row = counters(raw_db, sender)
    # Blocked messages are still counted (as in 0.x), so retries keep raising the counters
    assert (row['msg_counter'], row['rcpt_counter'], row['msg_total']) == (5, 5, 5)
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT COUNT(*) AS n, SUM(`blocked`) AS blocked FROM `messages` WHERE `sender` = %s', (sender,))
        assert cursor.fetchone() == {'n': 5, 'blocked': 2}


@pytest.mark.db
def test_message_counter_blocks_too(
    db: Database, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = PolicyService(make_settings(quota=2), db, logger)
    assert [decide(svc, sender, rcpt=0).action for _ in range(3)] == ['OK', 'OK', 'DEFER_IF_PERMIT']


@pytest.mark.db
def test_quota_changes_by_others_are_never_overwritten(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """0.x wrote the stale quota back, undoing a concurrent change by Airpane/support."""
    svc = PolicyService(make_settings(quota=2), db, logger)
    decide(svc, sender)
    decide(svc, sender)
    with raw_db.cursor() as cursor:
        cursor.execute('UPDATE `ratelimits` SET `quota` = 100 WHERE `sender` = %s', (sender,))
    assert decide(svc, sender).action == 'OK'
    assert counters(raw_db, sender)['quota'] == 100


@pytest.mark.db
def test_long_values_are_clamped(db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings],
                                 logger: logging.Logger) -> None:  # fmt: skip
    """A From over 255 characters failed with 'Data too long' under strict sql_mode, after counting."""
    svc = PolicyService(make_settings(quota=0), db, logger)
    outcome = decide(
        svc,
        sender,
        sender='z' * 300 + '@example.com',
        client_name='c' * 300,
        helo_name='h' * 300,
        sasl_method='m' * 300,
    )
    assert outcome.action == 'DEFER_IF_PERMIT'
    with raw_db.cursor() as cursor:
        cursor.execute(
            'SELECT `from_addr`, `client_name`, `helo`, `sasl_method` FROM `messages` WHERE `sender` = %s', (sender,)
        )
        row = cursor.fetchone()
    assert row == {'from_addr': 'z' * 255, 'client_name': 'c' * 255, 'helo': 'h' * 255, 'sasl_method': 'm' * 32}


@pytest.mark.db
def test_helo_and_sasl_method_are_stored(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = PolicyService(make_settings(), db, logger)
    decide(svc, sender, helo_name='[192.0.2.10]')
    decide(svc, sender, helo_name='')
    decide(svc, sender, helo_name='b🤖t.example.net')  # the client chooses it freely, also to hide from the reports
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT `helo`, `sasl_method` FROM `messages` WHERE `sender` = %s ORDER BY `id`', (sender,))
        assert cursor.fetchall() == [
            {'helo': '[192.0.2.10]', 'sasl_method': 'PLAIN'},
            {'helo': None, 'sasl_method': 'PLAIN'},
            {'helo': 'b🤖t.example.net', 'sasl_method': 'PLAIN'},
        ]


@pytest.mark.db
def test_concurrent_first_mails_are_all_counted(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """In 0.x, 30 parallel first mails of a new sender were counted as 4, and 2 got DUNNO."""
    svc = PolicyService(make_settings(quota=10, webhook=WEBHOOK), db, logger)
    barrier = threading.Barrier(50)

    def one(_: int) -> Any:
        barrier.wait()
        return decide(svc, sender)

    with ThreadPoolExecutor(50) as pool:
        outcomes = list(pool.map(one, range(50)))
    actions = [o.action for o in outcomes]
    assert actions.count('OK') == 10
    assert actions.count('DEFER_IF_PERMIT') == 40
    assert 'DUNNO' not in actions
    assert sum(len(o.notify) for o in outcomes) == 1
    row = counters(raw_db, sender)
    assert (row['msg_counter'], row['rcpt_counter'], row['msg_total'], row['rcpt_total']) == (50, 50, 50, 50)


@pytest.mark.db
def test_lock_wait_timeout_answers_fail_action_quickly(
    db_settings: DbSettings, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """Without timeouts, a locked row (e.g. a migration) made requests pile up indefinitely."""
    database = Database(replace(db_settings, lock_wait_timeout=1))
    svc = PolicyService(make_settings(), database, logger)
    decide(svc, sender)
    other = pymysql.connect(host=db_settings.host, port=db_settings.port, user=db_settings.user,
                            password=db_settings.password, database=db_settings.database)  # fmt: skip
    try:
        with other.cursor() as cursor:
            cursor.execute('SELECT * FROM `ratelimits` WHERE `sender` = %s FOR UPDATE', (sender,))
        started = time.monotonic()
        assert decide(svc, sender).action == 'DUNNO'
        assert time.monotonic() - started < 2  # once the lock wait timeout (1 s), not retried
    finally:
        other.rollback()
        other.close()
        database.close()


@pytest.mark.db
def test_reset_counters(db: Database, raw_db: Any, sender: str) -> None:
    locked, unlocked = f'locked-{sender}', f'unlocked-{sender}'
    with raw_db.cursor() as cursor:
        cursor.executemany(
            'INSERT INTO `ratelimits` (`sender`, `quota`, `quota_reset`, `quota_locked`, `msg_counter`, '
            '`rcpt_counter`, `msg_total`, `rcpt_total`, `updated_at`) VALUES (%s, 3000, 1000, %s, 60, 70, 460, 470, '
            "'2026-01-01 00:00:00')",
            [(locked, 1), (unlocked, 0)],
        )
    assert reset_counters(db) >= 2
    rows = {s: counters(raw_db, s) for s in (locked, unlocked)}
    assert (rows[locked]['quota'], rows[locked]['msg_counter'], rows[locked]['rcpt_counter']) == (3000, 0, 0)
    assert (rows[unlocked]['quota'], rows[unlocked]['msg_counter'], rows[unlocked]['rcpt_counter']) == (1000, 0, 0)
    assert rows[unlocked]['msg_total'] == 460
    assert str(rows[unlocked]['updated_at']) == '2026-01-01 00:00:00'


@pytest.mark.db
def test_reset_in_batches(db_settings: DbSettings, raw_db: Any, sender: str) -> None:
    """Every batch has its own transaction: a message only has to wait for the batch of its sender."""
    names = [f'{i}-{sender}' for i in range(5)]
    with raw_db.cursor() as cursor:
        cursor.execute('DELETE FROM `ratelimits`')
        cursor.executemany('INSERT INTO `ratelimits` (`sender`, `msg_counter`) VALUES (%s, 5)', [(n,) for n in names])
    database = Database(replace(db_settings, lock_wait_timeout=1))
    try:
        with raw_db.cursor() as cursor:
            cursor.execute('START TRANSACTION')
            cursor.execute('SELECT * FROM `ratelimits` WHERE `sender` = %s FOR UPDATE', (names[4],))
            with pytest.raises(pymysql.err.OperationalError, match='Lock wait timeout'):
                reset_counters(database, batch_size=2)
            cursor.execute('ROLLBACK')
        assert [counters(raw_db, name)['msg_counter'] for name in names] == [0, 0, 0, 0, 5]
        assert reset_counters(database, batch_size=2) == 1
        assert counters(raw_db, names[4])['msg_counter'] == 0
    finally:
        database.close()


@pytest.mark.db
def test_purge_in_batches(db: Database, raw_db: Any, sender: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(time, 'sleep', pauses.append)
    with raw_db.cursor() as cursor:
        cursor.execute('DELETE FROM `messages`')
        rows = [(sender, 400) for _ in range(25)] + [(sender, 10) for _ in range(5)]
        cursor.executemany(
            'INSERT INTO `messages` (`sender`, `rcpt_count`, `blocked`, `created_at`) '
            'VALUES (%s, 1, 0, DATE_SUB(NOW(), INTERVAL %s DAY))',
            rows,
        )
    started = time.monotonic()
    assert purge_messages(db, days=365, batch_size=10) == 25
    # most of the time is left for the messages that are being counted
    assert len(pauses) == 2
    assert 0 < sum(pauses) < 4 * (time.monotonic() - started)
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT COUNT(*) AS n FROM `messages`')
        assert cursor.fetchone() == {'n': 5}


@pytest.mark.db
def test_a_long_purge_stops_and_goes_on_the_next_night(
    db: Database, raw_db: Any, sender: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next cleanup isn't started while one is running, and the counters wouldn't be reset."""
    with raw_db.cursor() as cursor:
        cursor.execute('DELETE FROM `messages`')
        cursor.executemany(
            "INSERT INTO `messages` (`sender`, `rcpt_count`, `blocked`, `created_at`) VALUES (%s, 1, 0, '2020-01-01')",
            [(sender,)] * 25,
        )
    monkeypatch.setattr(ratelimit_module, 'PURGE_MAX_SECONDS', 0)
    assert [purge_messages(db, days=365, batch_size=10) for _ in range(4)] == [10, 10, 5, 0]


@pytest.mark.db
def test_purge_reads_old_messages_in_index_order(raw_db: Any) -> None:
    """No sort of all old rows per batch, whatever the optimizer prefers (a first purge of years of messages)."""
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT VERSION() AS version')
        if 'mariadb' not in cursor.fetchone()['version'].lower():
            cursor.execute("SET SESSION explain_format = 'TRADITIONAL'")  # MySQL 9.x defaults to TREE
        cursor.execute('EXPLAIN ' + PURGE_SELECT_SQL, {'days': 365, 'batch': 10000})
        plan = cursor.fetchall()
    assert len(plan) == 1
    assert plan[0]['key'] == 'messages_created_at_index'
    assert 'filesort' not in (plan[0]['Extra'] or '')
    # the plan above is what the optimizer picks for small tables anyway: the hint is what keeps it for large ones
    assert 'FORCE INDEX (`messages_created_at_index`)' in PURGE_SELECT_SQL


@pytest.mark.db
def test_check_runs_the_cleanups_statements(db: Database, raw_db: Any) -> None:
    """A database the purge can't run on (here: without the index it forces) fails `check`, i.e. the deployment,
    instead of every nightly cleanup."""
    with raw_db.cursor() as cursor:
        cursor.execute('ALTER TABLE `messages` DROP INDEX `messages_created_at_index`')
    try:
        with pytest.raises(pymysql.err.OperationalError, match='messages_created_at_index'):
            check_writes(db, 1000)
    finally:
        with raw_db.cursor() as cursor:
            cursor.execute('ALTER TABLE `messages` ADD INDEX `messages_created_at_index` (`created_at`)')
    check_writes(db, 1000)


@pytest.mark.db
async def test_a_message_counted_after_the_timeout_is_recorded_as_answered(
    db: Database,
    raw_db: Any,
    db_settings: DbSettings,
    sender: str,
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sender's row is locked longer than DECIDE_TIMEOUT: Postfix gets DUNNO in time, and the message counted
    afterwards (the one that reaches the quota) is stored and logged as accepted, and still notified."""
    from policyd_rate_guard import server as server_module

    monkeypatch.setattr(server_module, 'DECIDE_TIMEOUT', 0.5)
    settings = make_settings(quota=1, listen=TcpAddress('127.0.0.1', 0), webhook=WEBHOOK)
    calls: list[Any] = []
    webhook = type('Hook', (), {'call': lambda self, payload: calls.append(payload) or True})()
    server = PolicyServer(settings, PolicyService(settings, db, logger), webhook, logger)  # type: ignore[arg-type]
    sock = bind_listen_socket(settings)
    await server.start([sock])
    reader, writer = await asyncio.open_connection('127.0.0.1', sock.getsockname()[1])

    async def ask(queue_id: str) -> bytes:
        writer.write(postfix_request(sender, queue_id=queue_id))
        await writer.drain()
        return await asyncio.wait_for(reader.readuntil(b'\n\n'), 10)

    assert await ask('LATE1') == b'action=OK\n\n'
    locker = pymysql.connect(
        host=db_settings.host,
        port=db_settings.port,
        user=db_settings.user,
        password=db_settings.password,
        database=db_settings.database,
    )
    with locker.cursor() as cursor:
        cursor.execute('SELECT * FROM `ratelimits` WHERE `sender` = %s FOR UPDATE', (sender,))
    loop = asyncio.get_running_loop()
    loop.call_later(1.5, locker.rollback)
    started = time.monotonic()
    assert await ask('LATE2') == b'action=DUNNO\n\n'
    assert time.monotonic() - started < 1.0
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.05)
    writer.close()
    await server.shutdown()
    locker.close()
    assert [(p.msgid, p.used) for p in calls] == [('LATE2', 2)]
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT `msgid`, `blocked` FROM `messages` WHERE `sender` = %s ORDER BY `id`', (sender,))
        assert [(r['msgid'], r['blocked']) for r in cursor.fetchall()] == [('LATE1', 0), ('LATE2', 0)]
    assert 'status=ACCEPTED (DECIDE_TIMEOUT, QUOTA_LIMIT_REACHED)' in caplog.text


@pytest.mark.db
async def test_server_with_real_database(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    settings = make_settings(quota=20, listen=TcpAddress('127.0.0.1', 0))
    server = PolicyServer(settings, PolicyService(settings, db, logger), None, logger)
    sock = bind_listen_socket(settings)
    await server.start([sock])
    port = sock.getsockname()[1]

    async def client(i: int) -> list[bytes]:
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        answers = []
        for j in range(2):
            writer.write(postfix_request(sender, queue_id=f'S{i:02d}{j}'))
            await writer.drain()
            answers.append(await asyncio.wait_for(reader.readuntil(b'\n\n'), 10))
        writer.close()
        return answers

    results = [a for answers in await asyncio.gather(*(client(i) for i in range(30))) for a in answers]
    await server.shutdown()
    assert results.count(b'action=OK\n\n') == 20
    assert len(results) == 60
    row = counters(raw_db, sender)
    assert (row['msg_counter'], row['rcpt_counter']) == (60, 60)


@pytest.mark.db
def test_counters_stop_at_the_column_maximum(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """The totals are never reset: under strict sql_mode an overflow failed every request of that sender."""
    with raw_db.cursor() as cursor:
        cursor.execute(
            'INSERT INTO `ratelimits` (`sender`, `quota`, `quota_reset`, `msg_total`, `rcpt_total`) '
            'VALUES (%s, 1000, 1000, 4294967295, 4294967290)',
            (sender,),
        )
    svc = PolicyService(make_settings(), db, logger)
    assert decide(svc, sender, rcpt=10).action == 'OK'
    row = counters(raw_db, sender)
    assert (row['msg_total'], row['rcpt_total']) == (4294967295, 4294967295)


# --- the last 24 hours of a sender, and the alert on many networks


def add_messages(raw_db: Any, sender: str, addresses: list[str | None], hours_ago: float, blocked: int = 0) -> None:
    """Earlier messages of a sender that has sent at least one already (which creates its `ratelimits` row)."""
    with raw_db.cursor() as cursor:
        cursor.executemany(
            'INSERT INTO `messages` (`ratelimit_id`, `sender`, `rcpt_count`, `blocked`, `client_address`, '
            '`created_at`) SELECT `id`, `sender`, 1, %s, %s, DATE_SUB(NOW(), INTERVAL %s MINUTE) '
            'FROM `ratelimits` WHERE `sender` = %s',
            [(blocked, address, round(hours_ago * 60), sender) for address in addresses],
        )


def alert_service(
    db: Database, make_settings: Callable[..., Settings], logger: logging.Logger, **overrides: Any
) -> PolicyService:
    settings = {'webhook': WEBHOOK, 'networks_alert_threshold': 3} | overrides
    return PolicyService(make_settings(**settings), db, logger)


def events(outcomes: list[Any]) -> list[str]:
    return [payload.event for outcome in outcomes for payload in outcome.notify]


@pytest.mark.db
def test_quota_report_covers_24_hours_of_this_sender(
    db: Database,
    raw_db: Any,
    sender: str,
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Also across the nightly reset of the counters, which would hide what happened just before midnight."""
    svc = PolicyService(make_settings(quota=1, webhook=WEBHOOK), db, logger)
    other = f'other-{sender}'
    decide(svc, other, client_address='203.0.113.99')
    add_messages(raw_db, other, ['198.18.0.1', '198.19.0.1'], hours_ago=1)
    decide(svc, sender, client_address='192.0.2.10')
    add_messages(raw_db, sender, ['198.51.100.1', '198.51.100.2', '2001:db8::1', None, 'unknown'], hours_ago=23)
    add_messages(raw_db, sender, ['203.0.113.1', '203.0.113.1'], hours_ago=2, blocked=1)
    add_messages(raw_db, sender, ['198.18.0.1', '198.19.0.1'], hours_ago=25)
    reset_counters(db)
    decide(svc, sender, client_address='192.0.2.10')
    (payload,) = decide(svc, sender, client_address='192.0.2.11').notify
    assert (payload.event, payload.used) == ('quota_reached', 2)
    assert (payload.messages_24h, payload.blocked_24h) == (10, 3)
    assert (payload.client_ips_24h, payload.networks_24h) == (6, 4)
    assert 'messages_24h=10, blocked_24h=3, client_ips_24h=6, networks_24h=4' in caplog.text


@pytest.mark.db
def test_many_networks_alert_once_in_24_hours(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = alert_service(db, make_settings, logger)
    outcomes = [
        decide(svc, sender, client_address=address)
        # two networks with four addresses, the third network, then one more
        for address in ('192.0.2.1', '192.0.77.1', '198.51.100.1', '198.51.100.2', '203.0.113.1', '2001:db8::1')
    ]
    assert {o.action for o in outcomes} == {'OK'}  # an alert never blocks
    assert [[p.event for p in o.notify] for o in outcomes] == [[], [], [], [], ['many_networks'], []]
    (payload,) = outcomes[4].notify
    assert (payload.messages_24h, payload.client_ips_24h, payload.networks_24h) == (5, 5, 3)
    assert (payload.used, payload.quota) == (5, 1000)

    # a restarted daemon doesn't repeat it either
    svc = alert_service(db, make_settings, logger)
    assert not decide(svc, sender, client_address='198.18.0.1').notify

    def alerted(minutes_ago: int) -> None:
        with raw_db.cursor() as cursor:
            cursor.execute(
                'UPDATE `ratelimits` SET `networks_alerted_at` = DATE_SUB(NOW(), INTERVAL %s MINUTE) '
                'WHERE `sender` = %s',
                (minutes_ago, sender),
            )

    # 24 hours later: again
    alerted(24 * 60 - 1)
    assert not decide(svc, sender).notify
    alerted(24 * 60 + 1)
    assert events([decide(svc, sender) for _ in range(3)]) == ['many_networks']


@pytest.mark.db
def test_networks_older_than_24_hours_dont_count(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = alert_service(db, make_settings, logger)
    decide(svc, sender, client_address='192.0.2.1')
    add_messages(raw_db, sender, ['198.51.100.1', '203.0.113.1', '2001:db8::1'], hours_ago=25)
    assert not decide(svc, sender, client_address='198.51.100.1').notify
    assert events([decide(svc, sender, client_address='203.0.113.1')]) == ['many_networks']


@pytest.mark.db
def test_no_alert_by_default(
    db: Database, raw_db: Any, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = PolicyService(make_settings(webhook=WEBHOOK), db, logger)
    assert not events([decide(svc, sender, client_address=f'10.{i}.0.1') for i in range(20)])
    assert counters(raw_db, sender)['networks_alerted_at'] is None


@pytest.mark.db
def test_a_message_can_reach_both_limits(
    db: Database, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = alert_service(db, make_settings, logger, quota=2)
    outcomes = [decide(svc, sender, client_address=f'10.{i}.0.1') for i in range(4)]
    assert [[p.event for p in o.notify] for o in outcomes] == [[], [], ['quota_reached', 'many_networks'], []]


@pytest.mark.db
@pytest.mark.parametrize('threshold', [2, 10, 25])
def test_parallel_messages_alert_exactly_once(
    threshold: int, db: Database, sender: str, make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """50 messages from 25 networks at the same time: not several alerts, and at the latest the next message alerts
    (the last of the 50 may have been skipped, while another one was still checking)."""
    svc = alert_service(db, make_settings, logger, networks_alert_threshold=threshold)
    barrier = threading.Barrier(50)

    def one(i: int) -> Any:
        barrier.wait()
        return decide(svc, sender, client_address=f'10.{i // 2}.0.1')

    with ThreadPoolExecutor(50) as pool:
        outcomes = list(pool.map(one, range(50)))
    outcomes.append(decide(svc, sender))
    assert {o.action for o in outcomes} == {'OK'}
    assert events(outcomes) == ['many_networks']


@pytest.mark.db
def test_the_last_24_hours_are_read_through_the_index(raw_db: Any) -> None:
    with raw_db.cursor() as cursor:
        cursor.execute('SELECT VERSION() AS version')
        if 'mariadb' not in cursor.fetchone()['version'].lower():
            cursor.execute("SET SESSION explain_format = 'TRADITIONAL'")  # MySQL 9.x defaults to TREE
        cursor.execute('EXPLAIN ' + ACTIVITY_SQL, {'ratelimit_id': 1})
        (plan,) = cursor.fetchall()
    assert (plan['key'], plan['type']) == ('messages_ratelimit_id_created_at_index', 'range')
    assert 'Using index' in plan['Extra']  # not a single row from the table


@pytest.mark.db
@pytest.mark.parametrize(
    ('undo', 'redo', 'error'),
    [
        (
            'ALTER TABLE `ratelimits` DROP `networks_alerted_at`',
            'ALTER TABLE `ratelimits` ADD `networks_alerted_at` timestamp NULL DEFAULT NULL',
            'networks_alerted_at',
        ),
        (
            'ALTER TABLE `messages` RENAME INDEX `messages_ratelimit_id_created_at_index` TO `x`',
            'ALTER TABLE `messages` RENAME INDEX `x` TO `messages_ratelimit_id_created_at_index`',
            'messages_ratelimit_id_created_at_index',
        ),
        (
            'ALTER TABLE `ratelimits` RENAME COLUMN `quota_locked` TO `x`',  # only the nightly reset reads it
            'ALTER TABLE `ratelimits` RENAME COLUMN `x` TO `quota_locked`',
            'quota_locked',
        ),
        (
            'ALTER TABLE `messages` RENAME COLUMN `helo` TO `x`',
            'ALTER TABLE `messages` RENAME COLUMN `x` TO `helo`',
            'helo',
        ),
    ],
)
def test_check_fails_without_the_migrations(undo: str, redo: str, error: str, db: Database, raw_db: Any) -> None:
    """Also with the alert turned off: the deployment stops, before the new daemon is started."""
    with raw_db.cursor() as cursor:
        cursor.execute(undo)
    try:
        with pytest.raises(pymysql.err.OperationalError, match=error):
            check_writes(db, 1000)
    finally:
        with raw_db.cursor() as cursor:
            cursor.execute(redo)
    check_writes(db, 1000)
