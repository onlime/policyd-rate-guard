"""Migrations on a database that's in use, with the statements of the release before them."""

import threading
from typing import Any

import pymysql
import pytest

from policyd_rate_guard.config import DbSettings
from policyd_rate_guard.db import Database
from policyd_rate_guard.ratelimit import check_writes

from .conftest import MIGRATIONS, apply_migrations, fresh_database

FIRST_OF_1_1 = '20261227_01'

# What the 1.0.0 daemon runs: it keeps running while the migrations are applied, and after going back to 1.0.0
INSERT_MESSAGE_1_0 = """
INSERT INTO `messages` (`ratelimit_id`, `msgid`, `sender`, `rcpt_count`, `blocked`, `from_addr`, `to_addr`,
    `client_address`, `client_name`)
VALUES (1, %s, 'u@example.com', 1, 0, 'u@example.com', NULL, '192.0.2.10', 'client.example.net')
"""
COUNT_1_0 = """
INSERT INTO `ratelimits` (`sender`, `quota`, `quota_reset`, `msg_counter`, `rcpt_counter`, `msg_total`, `rcpt_total`)
VALUES ('u@example.com', 1000, 1000, 1, 1, 1, 1)
ON DUPLICATE KEY UPDATE `msg_counter` = `msg_counter` + 1, `rcpt_counter` = `rcpt_counter` + 1
"""


def connect(settings: DbSettings) -> Any:
    return pymysql.connect(
        host=settings.host, port=settings.port, user=settings.user, password=settings.password,
        database=settings.database, autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )  # fmt: skip


@pytest.mark.db
def test_upgrade_from_1_0_under_load() -> None:
    with fresh_database() as settings:
        apply_migrations(settings, before=FIRST_OF_1_1)
        conn, other = connect(settings), connect(settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(COUNT_1_0)
                cursor.executemany(INSERT_MESSAGE_1_0, [(f'OLD{i}',) for i in range(500)])

            migrated = threading.Event()
            sent = 500

            def send() -> None:
                nonlocal sent
                with other.cursor() as cursor:
                    while True:
                        last = migrated.is_set()  # at least one message after the migrations
                        cursor.execute(COUNT_1_0)
                        cursor.execute(INSERT_MESSAGE_1_0, (f'NEW{sent}',))
                        sent += 1
                        if last:
                            return

            daemon = threading.Thread(target=send)
            daemon.start()
            try:
                apply_migrations(settings)
            finally:
                migrated.set()
                daemon.join(30)
            assert not daemon.is_alive()

            with conn.cursor() as cursor:
                cursor.execute('SELECT COUNT(*) AS n, COUNT(DISTINCT `msgid`) AS ids FROM `messages`')
                assert cursor.fetchone() == {'n': sent, 'ids': sent}
                cursor.execute('SELECT `msg_counter` FROM `ratelimits`')
                assert cursor.fetchone() == {'msg_counter': sent - 499}
                cursor.execute('SELECT * FROM `messages` ORDER BY `id` LIMIT 1')
                row = cursor.fetchone()
            assert (row['msgid'], row['client_name']) == ('OLD0', 'client.example.net')
            assert (row['helo'], row['sasl_method']) == (None, None)
            assert not {'cc_addr', 'bcc_addr', 'subject'} & row.keys()
            with conn.cursor() as cursor:
                cursor.execute('SHOW INDEX FROM `messages`')
                assert [(i['Key_name'], i['Column_name']) for i in cursor.fetchall()] == [
                    ('PRIMARY', 'id'),
                    ('messages_created_at_index', 'created_at'),
                    *[
                        ('messages_ratelimit_id_created_at_index', column)
                        for column in ('ratelimit_id', 'created_at', 'client_address', 'blocked')
                    ],
                ]
                # the foreign key still works with the new index
                cursor.execute('DELETE FROM `ratelimits`')
                cursor.execute('SELECT COUNT(*) AS n FROM `messages` WHERE `ratelimit_id` IS NOT NULL')
                assert cursor.fetchone() == {'n': 0}
        finally:
            conn.close()
            other.close()
        database = Database(settings)
        check_writes(database, 1000)
        database.close()


@pytest.mark.db
def test_the_index_of_1_1_0_is_replaced() -> None:
    """The first migration of 1.1.0 built it with fewer columns. Now it builds the final one, so that an upgrade from
    1.0 doesn't build two indexes on a table that can be huge."""
    name = 'messages_ratelimit_id_created_at_index'

    def columns() -> list[str]:
        with conn.cursor() as cursor:
            cursor.execute('SHOW INDEX FROM `messages` WHERE `Key_name` = %s', (name,))
            return [row['Column_name'] for row in cursor.fetchall()]

    with fresh_database() as settings:
        apply_migrations(settings, before='20261227_02')
        conn = connect(settings)
        try:
            assert columns() == ['ratelimit_id', 'created_at', 'client_address', 'blocked']
            with conn.cursor() as cursor:
                cursor.execute(
                    f'ALTER TABLE `messages` DROP INDEX `{name}`, ADD INDEX `{name}` (`ratelimit_id`, `created_at`)'
                )
            apply_migrations(settings)
            assert columns() == ['ratelimit_id', 'created_at', 'client_address', 'blocked']
        finally:
            conn.close()


@pytest.mark.db
def test_a_migration_gives_up_on_a_locked_table() -> None:
    """The daemon's statements queue up behind an ALTER that waits for its lock, e.g. for a dump of the table. After a
    failed try the same migration can simply be applied again."""
    with fresh_database() as settings:
        apply_migrations(settings, before=FIRST_OF_1_1)
        dump = connect(settings)
        try:
            with dump.cursor() as cursor:
                cursor.execute('START TRANSACTION')
                cursor.execute('SELECT COUNT(*) FROM `messages`')
                with pytest.raises(pymysql.err.OperationalError) as info:
                    apply_migrations(settings)
                cursor.execute('ROLLBACK')
        finally:
            dump.close()
        # yoyo's own rollback fails too (DDL ends its transaction): its error "SAVEPOINT … does not exist" comes last
        assert 'Lock wait timeout exceeded' in str(info.value.__context__ or info.value)
        apply_migrations(settings)


def test_all_migrations_since_1_1_give_up_on_a_locked_table() -> None:
    """Each one runs in a session of its own if the others were applied before. The default would be a year."""
    migrations = [path for path in sorted(MIGRATIONS.glob('*.sql')) if path.name >= FIRST_OF_1_1]
    assert len(migrations) >= 3
    for path in migrations:
        assert path.read_text().partition('ALTER TABLE')[0].count('\nSET SESSION lock_wait_timeout = 10;\n') == 1, path
