"""Policy decision for one request. Runs in a worker thread (blocking DB access)."""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime

from .config import Settings
from .db import Database
from .log import queue_id_context
from .protocol import COUNTING_STATES, POSTFIX_STATES, Action, PolicyRequest, sanitize
from .ratelimit import (
    SENDER_MAX,
    Activity,
    Decision,
    MessageRecord,
    claim_alert,
    count_message,
    recent_activity,
    store_message,
)
from .webhook import Event, WebhookPayload

MAX_RECIPIENT_COUNT = 1_000_000


@dataclass(frozen=True, slots=True)
class Outcome:
    action: Action
    text: str = ''  # for the client, with DEFER_IF_PERMIT
    notify: tuple[WebhookPayload, ...] = ()  # only in the result of ``decide()``, not handed over with the decision


# For requests that are applicable but carry invalid data. Postfix never sends such values, so they come from something
# else talking to the socket: never let them pass as DUNNO.
INVALID_REQUEST = Outcome(Action.DEFER_IF_PERMIT, 'Invalid policy request')


class Handover:
    """Hands the decision from the worker to the event loop, which answers FAIL_ACTION after DECIDE_TIMEOUT.

    Once the event loop has given up, the worker must not count a message it hasn't counted yet, and must log, store
    and notify what Postfix actually got for one it has. ``on_decision`` lets the event loop answer as soon as the
    message is counted, without waiting for the worker to store and log it.
    """

    def __init__(self, on_decision: Callable[[Outcome], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._on_decision = on_decision
        self.abandoned = False
        self.outcome: Outcome | None = None

    def give_up(self) -> Outcome | None:
        """Event loop, on timeout: the decision if the message is counted already, else None (FAIL_ACTION)."""
        with self._lock:
            if self.outcome is None:
                self.abandoned = True
            return self.outcome

    def hand_over(self, outcome: Outcome) -> bool:
        """Worker, right after counting: False if it took too long and the event loop has sent FAIL_ACTION already."""
        with self._lock:
            if self.abandoned:
                return False
            self.outcome = outcome
        if self._on_decision is not None:
            self._on_decision(outcome)
        return True


class PolicyService:
    def __init__(self, settings: Settings, db: Database, logger: logging.Logger) -> None:
        self.settings = settings
        self.db = db
        self.logger = logger
        self._warned_states: set[str] = set()
        self._checking: set[int] = set()  # senders whose networks are being checked (ratelimit_id)
        self._checking_lock = threading.Lock()

    def precheck(self, request: PolicyRequest) -> Outcome | None:
        """Decide without the DB where possible (cheap, runs in the event loop). None means: needs ``decide()``."""
        with queue_id_context(request.queue_id):
            try:
                return self._precheck(request)
            except Exception:
                self.logger.exception('Unhandled exception, answering %s', self.settings.fail_action)
                return Outcome(self.settings.fail_action)

    def decide(self, request: PolicyRequest, handover: Handover | None = None) -> Outcome:
        """Add the message to the sender's counters and decide (blocking DB access, runs in a worker thread)."""
        with queue_id_context(request.queue_id):
            if handover is not None and handover.abandoned:
                self.logger.warning('Already answered %s, not counting', self.settings.fail_action)
                return Outcome(self.settings.fail_action)
            try:
                return self._decide(request, handover)
            except Exception:
                if handover is not None and handover.abandoned:
                    # the event loop answered FAIL_ACTION already, and logged that at ERROR
                    self.logger.warning('Failed after the answer was given', exc_info=True)
                else:
                    self.logger.exception('Unhandled exception, answering %s', self.settings.fail_action)
                return Outcome(self.settings.fail_action)

    def _precheck(self, request: PolicyRequest) -> Outcome | None:
        if request.request_type != 'smtpd_access_policy':
            self.logger.warning('Ignoring request of type %s', sanitize(request.request_type, 64))
            return Outcome(Action.DUNNO)

        sender = request.sasl_username
        if not sender:
            # e.g. incoming mail on port 25
            self.logger.debug('sasl_username is empty, accepting message and reply with DUNNO')
            return Outcome(Action.DUNNO)

        state = request.protocol_state or ''
        if state not in COUNTING_STATES:
            if state not in POSTFIX_STATES:
                # not from Postfix: never let it pass as DUNNO (and don't remember arbitrary values)
                self.logger.warning('Invalid request: protocol_state=%s', sanitize(state, 32))
                return INVALID_REQUEST
            if state not in self._warned_states:
                self._warned_states.add(state)
                # every authenticated mail passes uncounted: an ERROR, which Zabbix alerts on
                self.logger.error(
                    'Not counting in protocol state %s: use check_policy_service in smtpd_data_restrictions '
                    '(or smtpd_end_of_data_restrictions)',
                    state,
                )
            return Outcome(Action.DUNNO)

        rcpt_count = request.recipient_count(MAX_RECIPIENT_COUNT)
        if rcpt_count is None or len(sender) > SENDER_MAX:
            self.logger.warning(
                'Invalid request: sasl_username=%s recipient_count=%s',
                sanitize(sender, 300),
                sanitize(request.get('recipient_count'), 32),
            )
            return INVALID_REQUEST
        return None

    def _decide(self, request: PolicyRequest, handover: Handover | None) -> Outcome:
        """Add the message and its recipients to the sender's counters, and block it if they exceed the quota.

        Postfix gets its answer right after that. Then the message is stored and logged, and the outcome says which
        webhooks to call (reached quota, many networks).
        """
        sender = request.sasl_username
        rcpt_count = request.recipient_count(MAX_RECIPIENT_COUNT)
        if sender is None or rcpt_count is None:  # pragma: no cover (rejected by _precheck)
            raise ValueError('decide() called for a request that failed the pre-check')

        record = MessageRecord(
            queue_id=request.queue_id,
            sender=sender,
            rcpt_count=rcpt_count,
            from_addr=request.get('sender'),
            to_addr=request.get('recipient'),
            client_address=request.get('client_address'),
            client_name=request.get('client_name'),
            helo=request.get('helo_name'),
            sasl_method=request.get('sasl_method'),
            created_at=datetime.now().astimezone(),
        )

        threshold = self.settings.networks_alert_threshold  # 0: off
        activity: Activity | None = None
        many_networks = False
        with self.db.connection() as conn:
            decision = count_message(conn, sender, rcpt_count, self.settings.quota)
            quota_reached = decision.crossed
            # Postfix gets this answer now, and nothing below can change it
            if decision.blocked:
                outcome = Outcome(Action.DEFER_IF_PERMIT, self.settings.action_text_blocked)
            else:
                outcome = Outcome(Action.OK)
            timed_out = handover is not None and not handover.hand_over(outcome)
            if timed_out:
                # Too late, the server has sent FAIL_ACTION instead: store and log the message accordingly
                decision = replace(decision, blocked=self.settings.fail_action != Action.DUNNO)
            try:
                store_message(conn, decision, record)
                with self._one_check_at_a_time(decision.ratelimit_id) as may_check:
                    if quota_reached or (threshold and may_check):
                        activity = recent_activity(conn, decision.ratelimit_id)
                        if threshold and activity.networks_24h >= threshold:
                            many_networks = claim_alert(conn, decision.ratelimit_id)
            except Exception:
                # One ERROR per message: the server has already logged the timeout
                level = logging.WARNING if timed_out else logging.ERROR
                self.logger.log(level, "Failed to store message or to read the sender's last 24 hours", exc_info=True)

        reasons: list[str] = []  # in the log line
        events: list[Event] = []  # one webhook call each
        if timed_out:
            reasons.append('DECIDE_TIMEOUT')
        if quota_reached:
            reasons.append('QUOTA_LIMIT_REACHED')
            events.append(Event.QUOTA_REACHED)
        if many_networks:
            reasons.append('MANY_NETWORKS')
            events.append(Event.MANY_NETWORKS)

        self._log_decision(record, decision, ', '.join(reasons), activity if events else None)
        if self.settings.webhook.enabled:
            payloads = tuple(self._payload(record, decision, event, activity) for event in events)
            outcome = replace(outcome, notify=payloads)
        return outcome

    @contextmanager
    def _one_check_at_a_time(self, ratelimit_id: int) -> Iterator[bool]:
        """Whether this message may check the sender's networks: not while another message of the sender does.

        The check reads all messages of the sender's last 24 hours. If all of its messages did that at the same time, a
        single sender could occupy all workers, and other messages would get FAIL_ACTION without being counted. Nothing
        is missed: the next check includes the messages that were skipped here.
        """
        with self._checking_lock:
            may_check = ratelimit_id not in self._checking
            self._checking.add(ratelimit_id)
        try:
            yield may_check
        finally:
            if may_check:
                with self._checking_lock:
                    self._checking.discard(ratelimit_id)

    def _log_decision(
        self, record: MessageRecord, decision: Decision, reason: str = '', activity: Activity | None = None
    ) -> None:
        # Detailed log line, format kept from 0.x (parsed by operations scripts):
        # client=unknown[8.8.8.8], helo=myCLIENTPC, sasl_method=PLAIN, sasl_username=test@example.com, from=…,
        # to=…, recipient_count=1, curr_count=2/1000, status=ACCEPTED
        # With the sender's last 24 hours before the status if there is something to report
        last_24h = ''.join(f'{key}={value}, ' for key, value in asdict(activity).items()) if activity else ''
        line = (
            f'client={sanitize(record.client_name)}[{sanitize(record.client_address)}], '
            f'helo={sanitize(record.helo)}, sasl_method={sanitize(record.sasl_method)}, '
            f'sasl_username={sanitize(record.sender)}, from={sanitize(record.from_addr)}, '
            f'to={sanitize(record.to_addr)}, recipient_count={record.rcpt_count}, '
            f'curr_count={decision.rcpt_counter}/{decision.quota}, {last_24h}'
            f'status={"BLOCKED" if decision.blocked else "ACCEPTED"}{f" ({reason})" if reason else ""}'
        )
        if decision.blocked:
            self.logger.warning(
                'Message BLOCKED: sender=%s rcpt_count=%s from_addr=%s client_address=%s client_name=%s',
                sanitize(record.sender),
                record.rcpt_count,
                sanitize(record.from_addr),
                sanitize(record.client_address),
                sanitize(record.client_name),
            )
            self.logger.warning('%s', line)
        else:
            self.logger.log(logging.WARNING if activity else logging.INFO, '%s', line)

    @staticmethod
    def _payload(record: MessageRecord, decision: Decision, event: Event, activity: Activity | None) -> WebhookPayload:
        return WebhookPayload(
            msgid=record.queue_id,
            sender=record.sender,
            client_address=record.client_address,
            client_name=record.client_name,
            rcpt_count=record.rcpt_count,
            from_addr=record.from_addr,
            to_addr=record.to_addr,
            timestamp=record.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            quota=decision.quota,
            quota_reset=decision.quota_reset,
            used=decision.rcpt_counter,
            event=event,
            **(asdict(activity) if activity else {}),
        )
