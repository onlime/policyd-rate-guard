import logging
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from policyd_rate_guard.config import Settings, WebhookSettings
from policyd_rate_guard.log import ContextFilter
from policyd_rate_guard.protocol import Action, parse_request
from policyd_rate_guard.ratelimit import Activity, Decision
from policyd_rate_guard.service import Handover, Outcome, PolicyService

from .helpers import SECRET, postfix_request

# Written out, not imported: such requests must never pass as DUNNO
INVALID_REQUEST = Outcome(Action.DEFER_IF_PERMIT, 'Invalid policy request')


def service(settings: Settings, db: Any = None) -> PolicyService:
    return PolicyService(settings, db, logging.getLogger('policyd-rate-guard'))


@pytest.mark.parametrize(
    ('data', 'expected'),
    [
        (postfix_request(None), Outcome(Action.DUNNO)),  # incoming mail on port 25
        (postfix_request('u@example.com', request='other'), Outcome(Action.DUNNO)),
        (postfix_request('u@example.com', protocol_state='RCPT'), Outcome(Action.DUNNO)),
        (postfix_request('u@example.com', recipient_count=-1000), INVALID_REQUEST),
        (postfix_request('u@example.com', recipient_count='abc'), INVALID_REQUEST),
        (postfix_request('u@example.com', recipient_count=10**9), INVALID_REQUEST),
        (postfix_request('x' * 256 + '@example.com'), INVALID_REQUEST),
        (postfix_request('u@example.com'), None),  # needs the DB
        (postfix_request('u@example.com', protocol_state='END-OF-MESSAGE'), None),
        (postfix_request('u@example.com', protocol_state='BDAT'), None),
        # not a state Postfix sends: never DUNNO
        (postfix_request('u@example.com', protocol_state='nonsense'), INVALID_REQUEST),
        (postfix_request('u@example.com', protocol_state=''), INVALID_REQUEST),
        # more digits than int() accepts: invalid, not an internal error
        (postfix_request('u@example.com', recipient_count='9' * 5000), INVALID_REQUEST),
    ],
)
def test_precheck(data: bytes, expected: Outcome | None, make_settings: Callable[..., Settings]) -> None:
    assert service(make_settings()).precheck(parse_request(data)) == expected


def test_wrong_protocol_state_is_warned_once(
    make_settings: Callable[..., Settings], logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    svc = service(make_settings())
    for _ in range(3):
        svc.precheck(parse_request(postfix_request('u@example.com', protocol_state='RCPT')))
    assert [r.levelname for r in caplog.records if 'Not counting' in r.getMessage()] == ['ERROR']


@pytest.mark.parametrize('fail_action', ['DUNNO', 'DEFER_IF_PERMIT'])
def test_db_failure_answers_fail_action(
    fail_action: str, make_settings: Callable[..., Settings], logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.handler.addFilter(ContextFilter())
    caplog.handler.setFormatter(logging.Formatter('%(queue_id_prefix)s%(message)s'))
    db = MagicMock()
    db.connection.side_effect = ConnectionError('MySQL server has gone away')
    svc = service(make_settings(fail_action=fail_action), db)
    assert svc.decide(parse_request(postfix_request('u@example.com', queue_id='QFAIL'))) == Outcome(fail_action)
    assert 'QFAIL: Unhandled exception, answering ' + fail_action in caplog.text


def test_precheck_failure_answers_fail_action(make_settings: Callable[..., Settings], logger: logging.Logger) -> None:
    svc = service(make_settings())
    request = MagicMock()
    request.queue_id = None
    type(request).request_type = property(lambda self: (_ for _ in ()).throw(RuntimeError('boom')))
    assert svc.precheck(request) == Outcome(Action.DUNNO)


def test_store_failure_keeps_the_decision(
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In 0.x an error after the decision (e.g. storing the message) turned a block into DUNNO."""
    from policyd_rate_guard import service as service_module

    @contextmanager
    def connection() -> Any:
        yield MagicMock()

    db = MagicMock()
    db.connection = connection
    blocked = Decision(1, 5, 5, 6, 6, blocked=True, was_blocked=False)
    monkeypatch.setattr(service_module, 'count_message', lambda *a: blocked)
    monkeypatch.setattr(service_module, 'store_message', MagicMock(side_effect=RuntimeError('Data too long')))
    settings = make_settings(
        webhook=WebhookSettings(enabled=True, url='https://x/{sender}', secret=SECRET),
        action_text_blocked='Slow down',
    )
    outcome = service(settings, db).decide(parse_request(postfix_request('u@example.com', recipient_count=6)))
    assert (outcome.action, outcome.text) == ('DEFER_IF_PERMIT', 'Slow down')
    (payload,) = outcome.notify
    assert (payload.event, payload.sender, payload.used) == ('quota_reached', 'u@example.com', 6)
    assert payload.networks_24h is None  # not read: the database has just failed
    assert 'Failed to store message' in caplog.text


def test_unknown_protocol_states_are_neither_remembered_nor_errors(
    make_settings: Callable[..., Settings], logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    """Any local client could send unique states: no memory growth, no ERROR (a Zabbix alarm) per request."""
    svc = PolicyService(make_settings(), None, logger)  # type: ignore[arg-type]
    for i in range(100):
        assert svc.precheck(parse_request(postfix_request('u@example.com', protocol_state=f'X{i}'))) == INVALID_REQUEST
    assert not svc._warned_states
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_an_error_after_the_answer_is_a_warning(
    make_settings: Callable[..., Settings], logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    """The event loop answered FAIL_ACTION and logged an ERROR already: no second ERROR (Zabbix, Sentry)."""
    handover = Handover()

    @contextmanager
    def connection() -> Any:
        handover.give_up()  # DECIDE_TIMEOUT passes while waiting for the database
        raise ConnectionError('Lock wait timeout exceeded')
        yield

    db = MagicMock()
    db.connection = connection
    svc = service(make_settings(), db)
    assert svc.decide(parse_request(postfix_request('u@example.com')), handover) == Outcome(Action.DUNNO)
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [('WARNING', 'Failed after the answer was given')]


def test_answered_before_a_worker_was_free_is_not_counted(
    make_settings: Callable[..., Settings], logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    handover = Handover()
    assert handover.give_up() is None
    db = MagicMock()
    outcome = service(make_settings(), db).decide(parse_request(postfix_request('u@example.com')), handover)
    assert outcome == Outcome(Action.DUNNO)
    db.connection.assert_not_called()
    assert 'Already answered DUNNO, not counting' in caplog.text


@pytest.mark.parametrize(
    ('fail_action', 'stored_blocked', 'status'), [('DUNNO', False, 'ACCEPTED'), ('DEFER_IF_PERMIT', True, 'BLOCKED')]
)
def test_counted_after_the_answer_records_what_postfix_got(
    fail_action: str,
    stored_blocked: bool,
    status: str,
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The event loop answered FAIL_ACTION while the worker was counting: the log line and the messages row show
    that answer, and the webhook payload is still returned for the crossing request."""
    from policyd_rate_guard import service as service_module

    @contextmanager
    def connection() -> Any:
        yield MagicMock()

    db = MagicMock()
    db.connection = connection
    handover = Handover()

    def count(*args: Any) -> Decision:
        assert handover.give_up() is None  # DECIDE_TIMEOUT passes while counting
        return Decision(1, 5, 5, 6, 6, blocked=True, was_blocked=False)

    monkeypatch.setattr(service_module, 'count_message', count)
    store = MagicMock()
    monkeypatch.setattr(service_module, 'store_message', store)
    settings = make_settings(
        webhook=WebhookSettings(enabled=True, url='https://x/{sender}', secret=SECRET), fail_action=fail_action
    )
    outcome = service(settings, db).decide(parse_request(postfix_request('u@example.com', recipient_count=6)), handover)
    assert [p.event for p in outcome.notify] == ['quota_reached']
    assert handover.abandoned
    assert store.call_args.args[1].blocked is stored_blocked
    assert f'status={status} (DECIDE_TIMEOUT, QUOTA_LIMIT_REACHED)' in caplog.text


def test_a_failed_store_after_the_timeout_answer_is_a_warning(
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One ERROR per timeout: the event loop logged it already."""
    from policyd_rate_guard import service as service_module

    @contextmanager
    def connection() -> Any:
        yield MagicMock()

    db = MagicMock()
    db.connection = connection
    handover = Handover()

    def count(*args: Any) -> Decision:
        handover.give_up()
        return Decision(1, 5, 5, 1, 1, blocked=False, was_blocked=False)

    monkeypatch.setattr(service_module, 'count_message', count)
    monkeypatch.setattr(service_module, 'store_message', MagicMock(side_effect=RuntimeError('Lock wait timeout')))
    service(make_settings(), db).decide(parse_request(postfix_request('u@example.com')), handover)
    assert [r.levelname for r in caplog.records if 'Failed to store message' in r.getMessage()] == ['WARNING']


# --- Reports: a reached quota and many networks. Everything runs after Postfix got its answer.


@pytest.fixture
def stub_db(monkeypatch: pytest.MonkeyPatch) -> Callable[..., MagicMock]:
    """Stubs the database functions of the service, and returns a pool for it."""
    from policyd_rate_guard import service as service_module

    def stub(decision: Decision, **functions: Any) -> MagicMock:
        defaults = {
            'count_message': MagicMock(return_value=decision),
            'store_message': MagicMock(),
            'recent_activity': MagicMock(return_value=ACTIVITY),
            'claim_alert': MagicMock(return_value=True),
        }
        for name, function in (defaults | functions).items():
            monkeypatch.setattr(service_module, name, function)
        return MagicMock()

    return stub


ACTIVITY = Activity(messages_24h=151, blocked_24h=31, client_ips_24h=118, networks_24h=104)
ACCEPTED = Decision(1, 1000, 1000, 10, 10, blocked=False, was_blocked=False)
CROSSED = Decision(1, 100, 100, 101, 101, blocked=True, was_blocked=False)
BLOCKED = Decision(1, 100, 100, 102, 102, blocked=True, was_blocked=True)
WEBHOOK = WebhookSettings(enabled=True, url='https://x/{sender}', secret=SECRET)
SUMMARY = 'messages_24h=151, blocked_24h=31, client_ips_24h=118, networks_24h=104'


def messages(caplog: pytest.LogCaptureFixture, level: str = 'WARNING') -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == level]


def test_a_reached_quota_is_reported_with_the_last_24_hours(
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    svc = service(make_settings(webhook=WEBHOOK), stub_db(CROSSED))
    (payload,) = svc.decide(parse_request(postfix_request('u@example.com'))).notify
    assert payload.event == 'quota_reached'
    assert (payload.messages_24h, payload.blocked_24h) == (151, 31)
    assert (payload.client_ips_24h, payload.networks_24h) == (118, 104)
    # all in the decision's line, with the status at its end as always: scripts rely on it
    _, line = messages(caplog)
    assert line.startswith('client=client.example.net[192.0.2.10], helo=client.example.net, sasl_method=PLAIN, ')
    assert line.endswith(f', curr_count=101/100, {SUMMARY}, status=BLOCKED (QUOTA_LIMIT_REACHED)')


@pytest.mark.parametrize(
    ('threshold', 'claimed', 'expected'),
    [
        (104, True, ['many_networks']),
        (105, True, []),  # not reached
        (104, False, []),  # reported in the last 24 hours already
    ],
)
def test_many_networks_are_reported_below_the_quota(
    threshold: int,
    claimed: bool,
    expected: list[str],
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = stub_db(ACCEPTED, claim_alert=MagicMock(return_value=claimed))
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=threshold), db)
    outcome = svc.decide(parse_request(postfix_request('u@example.com')))
    assert outcome.action == 'OK'
    assert [p.event for p in outcome.notify] == expected
    assert [(p.used, p.quota, p.networks_24h) for p in outcome.notify] == [(10, 1000, 104)] * len(expected)
    end = f', curr_count=10/1000, {SUMMARY}, status=ACCEPTED (MANY_NETWORKS)'
    assert [line.endswith(end) for line in messages(caplog)] == [True] * len(expected)
    # without a report it's the plain line, although the last 24 hours were read
    assert [line.endswith(', curr_count=10/1000, status=ACCEPTED') for line in messages(caplog, 'INFO')] == (
        [] if expected else [True]
    )


def test_both_reports_for_one_message(
    stub_db: Callable[..., MagicMock], make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=10), stub_db(CROSSED))
    outcome = svc.decide(parse_request(postfix_request('u@example.com')))
    assert [p.event for p in outcome.notify] == ['quota_reached', 'many_networks']


@pytest.mark.parametrize('decision', [ACCEPTED, BLOCKED])
def test_no_further_query_without_anything_to_report(
    decision: Decision,
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
) -> None:
    recent_activity = MagicMock()
    db = stub_db(decision, recent_activity=recent_activity)
    assert service(make_settings(webhook=WEBHOOK), db).decide(parse_request(postfix_request('u@x.ch'))).notify == ()
    recent_activity.assert_not_called()


def test_many_networks_of_a_sender_over_the_quota(
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The quota was reached before, by fewer networks: the message stays blocked, and only the alert is new."""
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=10), stub_db(BLOCKED))
    outcome = svc.decide(parse_request(postfix_request('u@example.com')))
    assert outcome.action == 'DEFER_IF_PERMIT'
    assert [p.event for p in outcome.notify] == ['many_networks']
    assert messages(caplog)[-1].endswith(f', curr_count=102/100, {SUMMARY}, status=BLOCKED (MANY_NETWORKS)')


@pytest.mark.parametrize(
    ('decision', 'events', 'end'),
    [
        (CROSSED, ['quota_reached'], f', {SUMMARY}, status=BLOCKED (QUOTA_LIMIT_REACHED)'),
        (ACCEPTED, [], ', curr_count=10/1000, status=ACCEPTED'),  # the next message tries again
    ],
)
def test_no_alert_if_it_cannot_be_claimed(
    decision: Decision,
    events: list[str],
    end: str,
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Otherwise every message would alert while the database refuses to write. A reached quota keeps its numbers."""
    db = stub_db(decision, claim_alert=MagicMock(side_effect=ConnectionError('Lock wait timeout exceeded')))
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=10), db)
    outcome = svc.decide(parse_request(postfix_request('u@example.com')))
    assert [p.event for p in outcome.notify] == events
    assert [p.networks_24h for p in outcome.notify] == [104] * len(events)
    assert len(messages(caplog, 'ERROR')) == 1
    assert caplog.records[-1].getMessage().endswith(end)


def test_reports_are_logged_without_a_webhook(
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = stub_db(CROSSED)
    outcome = service(make_settings(networks_alert_threshold=10), db).decide(parse_request(postfix_request('u@x.ch')))
    assert outcome.notify == ()
    assert messages(caplog)[-1].endswith(f', {SUMMARY}, status=BLOCKED (QUOTA_LIMIT_REACHED, MANY_NETWORKS)')


@pytest.mark.parametrize(
    ('decision', 'action', 'events'), [(CROSSED, 'DEFER_IF_PERMIT', ['quota_reached']), (ACCEPTED, 'OK', [])]
)
@pytest.mark.parametrize('late', [False, True])
def test_a_failed_report_changes_neither_the_decision_nor_the_notification(
    late: bool,
    decision: Decision,
    action: str,
    events: list[str],
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = MagicMock(side_effect=ConnectionError('MySQL server has gone away'))
    handover = Handover()

    def count(*args: Any) -> Decision:
        if late:
            handover.give_up()
        return decision

    db = stub_db(decision, count_message=count, recent_activity=broken)
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=10), db)
    outcome = svc.decide(parse_request(postfix_request('u@example.com')), handover)
    assert outcome.action == action
    assert [p.event for p in outcome.notify] == events
    assert all(p.networks_24h is None for p in outcome.notify)
    # after a timeout the event loop has logged an ERROR already: one per message
    level = 'WARNING' if late else 'ERROR'
    assert "Failed to store message or to read the sender's last 24 hours" in messages(caplog, level)
    assert not late or not messages(caplog, 'ERROR')
    # the message is logged all the same, without the numbers
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith('client=')]
    assert f'curr_count={decision.rcpt_counter}/{decision.quota}, status=' in line


def test_the_reports_run_after_the_answer(
    stub_db: Callable[..., MagicMock], make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    answers: list[Outcome] = []

    def recent_activity(*args: Any) -> Activity:
        assert [a.action for a in answers] == ['OK']
        return ACTIVITY

    db = stub_db(ACCEPTED, recent_activity=recent_activity)
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=10), db)
    outcome = svc.decide(parse_request(postfix_request('u@example.com')), Handover(answers.append))
    assert [p.event for p in outcome.notify] == ['many_networks']


def test_only_one_message_at_a_time_checks_networks(
    stub_db: Callable[..., MagicMock], make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """Of all senders: otherwise a few busy ones could occupy all workers, and other messages would pass uncounted."""
    checked: list[int] = []
    decisions = {
        'a@example.com': ACCEPTED,
        'b@example.com': replace(ACCEPTED, ratelimit_id=2),
        'c@example.com': replace(CROSSED, ratelimit_id=3),
    }

    def send(sender: str) -> Outcome:
        return svc.decide(parse_request(postfix_request(sender)))

    def recent_activity(conn: Any, ratelimit_id: int) -> Activity:
        checked.append(ratelimit_id)
        if len(checked) == 1:  # more messages while the first one is still reading
            assert send('a@example.com').action == send('b@example.com').action == 'OK'
            assert checked == [1]
            assert [p.networks_24h for p in send('c@example.com').notify] == [104]  # a reached quota has its numbers
            assert checked == [1, 3]
            send('b@example.com')  # still the first one's turn
            assert checked == [1, 3]
        if len(checked) == 4:
            raise ConnectionError('MySQL server has gone away')
        return ACTIVITY

    db = stub_db(
        ACCEPTED,
        count_message=lambda conn, sender, *args: decisions[sender],
        recent_activity=recent_activity,
        claim_alert=MagicMock(return_value=False),
    )
    svc = service(make_settings(webhook=WEBHOOK, networks_alert_threshold=10), db)
    started = time.monotonic()
    send('a@example.com')
    assert checked == [1, 3]
    assert time.monotonic() - started < 1  # skipped, not waiting for its turn: that would keep the workers busy too
    for sender in ('b@example.com', 'a@example.com', 'b@example.com'):  # and again afterwards, also if one failed
        send(sender)
    assert checked == [1, 3, 2, 1, 2]


@pytest.mark.parametrize(('fail_action', 'status'), [('DUNNO', 'ACCEPTED'), ('DEFER_IF_PERMIT', 'BLOCKED')])
def test_many_networks_are_reported_after_a_timeout_too(
    fail_action: str,
    status: str,
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    handover = Handover()

    def count(*args: Any) -> Decision:
        handover.give_up()
        return ACCEPTED

    settings = make_settings(webhook=WEBHOOK, networks_alert_threshold=10, fail_action=Action(fail_action))
    svc = service(settings, stub_db(ACCEPTED, count_message=count))
    outcome = svc.decide(parse_request(postfix_request('u@example.com')), handover)
    assert [p.event for p in outcome.notify] == ['many_networks']
    assert messages(caplog)[-1].endswith(f', {SUMMARY}, status={status} (DECIDE_TIMEOUT, MANY_NETWORKS)')


def test_the_whole_webhook_payload(
    stub_db: Callable[..., MagicMock], make_settings: Callable[..., Settings], logger: logging.Logger
) -> None:
    """Every key with a value of its own: receivers rely on them."""
    db = stub_db(Decision(1, 100, 50, 7, 101, blocked=True, was_blocked=False))
    request = postfix_request(
        'user@example.com', queue_id='Q1', recipient_count=20, sender='from@example.com', recipient='to@example.org',
        client_address='192.0.2.10', client_name='client.example.net', helo_name='helo.example.net',
    )  # fmt: skip
    (payload,) = service(make_settings(webhook=WEBHOOK), db).decide(parse_request(request)).notify
    sent = datetime.strptime(payload.timestamp, '%Y-%m-%d %H:%M:%S')  # local time
    assert abs(datetime.now() - sent) < timedelta(seconds=10)
    assert asdict(payload) == {
        'msgid': 'Q1', 'sender': 'user@example.com', 'client_address': '192.0.2.10',
        'client_name': 'client.example.net', 'rcpt_count': 20, 'from_addr': 'from@example.com',
        'to_addr': 'to@example.org', 'timestamp': payload.timestamp, 'quota': 100, 'quota_reset': 50, 'used': 101,
        'event': 'quota_reached', 'messages_24h': 151, 'blocked_24h': 31, 'client_ips_24h': 118, 'networks_24h': 104,
    }  # fmt: skip


def test_client_values_are_escaped_in_the_log(
    stub_db: Callable[..., MagicMock],
    make_settings: Callable[..., Settings],
    logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    keys = ('client_name', 'client_address', 'helo_name', 'sasl_method', 'sender', 'recipient')
    request = postfix_request('user\x1b', **{key: f'{key}\x1b' for key in keys})
    service(make_settings(), stub_db(CROSSED)).decide(parse_request(request))
    blocked, line = messages(caplog)
    assert blocked == (
        'Message BLOCKED: sender=user\\x1b rcpt_count=1 from_addr=sender\\x1b '
        'client_address=client_address\\x1b client_name=client_name\\x1b'
    )
    assert line.startswith(
        'client=client_name\\x1b[client_address\\x1b], helo=helo_name\\x1b, sasl_method=sasl_method\\x1b, '
        'sasl_username=user\\x1b, from=sender\\x1b, to=recipient\\x1b, '
    )
