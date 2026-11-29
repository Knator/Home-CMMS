"""Reminders: which ones are due, who they go to, and sending them.

The rules, all of which the tests pin:

  * **Only work that is still to be done reminds.** Open and in-progress work
    with a due date; *on hold* pauses reminders (putting a job on hold is the
    natural way to snooze it), and closing or archiving stops them.
  * **The plan decides when**: the work order's own, else the default
    (models/reminder.py). A PM's plan is copied onto the work orders it makes.
  * **Overdue means what the red row means** — `overdue_from`, grace included —
    so the email and the screen never disagree.
  * **One reminder per job per run, the latest due.** After a week offline a job
    is reminded once, not seven times; a heads-up whose moment has given way to
    overdue is not sent late.
  * **Switching reminders on counts everything earlier as already notified**:
    nothing dated before `reminders_enabled_on` is sent.
  * **"Once" means once**: each reminder to each person over each channel is
    recorded, so a restart or an extra scheduler tick cannot repeat it. A failed
    one is retried on every run for RETRY_FOR (a week) from its first attempt —
    but only while it is still the current one, so when the server comes back
    each job sends its latest reminder and nothing an outage left behind.
  * **One message per person per run**, listing everything due for them, so a
    morning with nine overdue jobs is one email and not nine.

Sent from the scheduler, never inside a request: the app runs one worker, and a
slow mail server must not hold a page up for everyone.
"""
import logging
from collections import defaultdict, namedtuple
from datetime import date, datetime, timedelta, timezone

from flask import current_app, url_for
from sqlalchemy.orm import joinedload

from app import settings as app_settings
from app.channels import CHANNELS, ChannelError, configured_channels
from app.extensions import db
from app.models.reminder import (
    KIND_DUE_SOON, KIND_OVERDUE, MAX_BEFORE_DAYS, OVERDUE_ONCE, OVERDUE_REPEAT,
    STATUS_FAILED, STATUS_SENT, ReminderDelivery, ReminderPlan,
)
from app.models.user import ADMIN_ROLES, User
from app.models.work_order import WorkOrder

log = logging.getLogger(__name__)

REMINDABLE_STATUSES = ('open', 'in_progress')

UNASSIGNED_RULES = {
    'nobody': 'Nobody',
    'admins': 'Admins',
    'everyone': 'Everyone',
}

Slot = namedtuple('Slot', 'kind due_date sequence on')


# ── when ───────────────────────────────────────────────────────────────────

def effective_plan(record, default=None):
    """The plan that applies to a work order or PM: its own, else the default."""
    if record.reminder_plan is not None:
        return record.reminder_plan
    return default if default is not None else ReminderPlan.default()


def _repeat_days(plan):
    return max(1, plan.repeat_days or 1)


def current_slot(wo, plan, today):
    """The reminder due as of `today` — the latest whose date has come — or None.

    Earlier ones it supersedes are never sent late: a job that was offline for
    a week is reminded once, at its current point in the plan.
    """
    if wo.due_date is None or plan is None or not plan.sends_anything:
        return None
    overdue_from = wo.overdue_from
    if today >= overdue_from:
        # Overdue: a heads-up would now be stale, so only overdue reminders apply.
        if plan.overdue == OVERDUE_ONCE:
            return Slot(KIND_OVERDUE, wo.due_date, 0, overdue_from)
        if plan.overdue == OVERDUE_REPEAT:
            every = _repeat_days(plan)
            n = (today - overdue_from).days // every
            if plan.max_overdue:
                n = min(n, plan.max_overdue - 1)
            return Slot(KIND_OVERDUE, wo.due_date, n, overdue_from + timedelta(days=n * every))
        return None
    if plan.before_days is not None:
        on = wo.due_date - timedelta(days=plan.before_days)
        if today >= on:
            return Slot(KIND_DUE_SOON, wo.due_date, 0, on)
    return None


def next_slot(wo, plan, today):
    """The first reminder dated after `today`, or None if there are no more."""
    if wo.due_date is None or plan is None or not plan.sends_anything:
        return None
    overdue_from = wo.overdue_from
    if plan.before_days is not None:
        on = wo.due_date - timedelta(days=plan.before_days)
        if on > today:
            return Slot(KIND_DUE_SOON, wo.due_date, 0, on)
    if plan.overdue in (OVERDUE_ONCE, OVERDUE_REPEAT) and overdue_from > today:
        return Slot(KIND_OVERDUE, wo.due_date, 0, overdue_from)
    if plan.overdue == OVERDUE_REPEAT:
        every = _repeat_days(plan)
        n = (today - overdue_from).days // every + 1
        if plan.max_overdue and n >= plan.max_overdue:
            return None
        return Slot(KIND_OVERDUE, wo.due_date, n, overdue_from + timedelta(days=n * every))
    return None


def enabled_since():
    """The local date reminders were switched on; nothing before it is sent."""
    raw = app_settings.get('reminders_enabled_on')
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return date.today()


# ── who ────────────────────────────────────────────────────────────────────

def _rule_recipients(rule):
    query = User.query.filter(User.is_active.is_(True))
    if rule == 'admins':
        return query.filter(User.role.in_(ADMIN_ROLES)).all()
    if rule == 'everyone':
        return query.all()
    return []


def recipients(wo, unassigned=None):
    """The assignee; for unassigned work, whoever the Preferences rule names.

    An assignee who has been deactivated cannot act on it, so their work is
    treated as unassigned rather than reminding nobody.
    """
    if wo.assignee is not None and wo.assignee.is_active:
        return [wo.assignee]
    if unassigned is None:
        unassigned = _rule_recipients(app_settings.get('reminder_unassigned'))
    return list(unassigned)


# ── sending ────────────────────────────────────────────────────────────────

def _history(work_order_ids):
    """The record of each reminder already attempted for these work orders,
    keyed as a reminder is identified. A sent one wins over a failed one."""
    out = {}
    if not work_order_ids:
        return out
    for row in (ReminderDelivery.query
                .filter(ReminderDelivery.work_order_id.in_(work_order_ids))
                .order_by(ReminderDelivery.id)):
        key = (*row.slot, row.user_id, row.channel)
        if key not in out or out[key].status != STATUS_SENT:
            out[key] = row
    return out


def _remindable_work(today):
    return (WorkOrder.query
            .options(joinedload(WorkOrder.assignee), joinedload(WorkOrder.reminder_plan),
                     joinedload(WorkOrder.asset), joinedload(WorkOrder.location))
            .filter(WorkOrder.status.in_(REMINDABLE_STATUSES),
                    WorkOrder.due_date.isnot(None),
                    WorkOrder.archived_at.is_(None),
                    WorkOrder.due_date <= today + timedelta(days=MAX_BEFORE_DAYS))
            .order_by(WorkOrder.due_date, WorkOrder.id)
            .all())


def send_due_reminders(now=None, any_hour=False):
    """Send every reminder that is due. Returns how many reminders went out.

    `any_hour` is for the "Send due reminders now" button: an explicit
    instruction from an admin, so the send hour does not hold it back. Every
    other rule — the switch, the switch-on date, sent once — still applies.
    """
    now = now or datetime.now()          # local time: the send hour is local
    if not app_settings.get('reminders_enabled'):
        return 0
    if not any_hour and now.hour < app_settings.get('reminder_send_hour'):
        return 0
    channels = configured_channels()
    if not channels:
        log.info('Reminders are on, but no way of sending them is set up.')
        return 0

    today = now.date()
    # Records are stamped UTC, like every timestamp; from this run's clock rather
    # than the wall's, so the retry window follows the same `now` as the rest.
    attempted = now.astimezone(timezone.utc).replace(tzinfo=None)
    since = enabled_since()
    default = ReminderPlan.default()

    due = []
    for wo in _remindable_work(today):
        slot = current_slot(wo, effective_plan(wo, default), today)
        if slot is not None and slot.on >= since:
            due.append((wo, slot))
    if not due:
        return 0

    history = _history([wo.id for wo, _slot in due])
    unassigned = _rule_recipients(app_settings.get('reminder_unassigned'))
    # (channel, user id) -> [(wo, slot, the record of earlier attempts or None)]
    batches = defaultdict(list)
    people = {}
    for wo, slot in due:
        for user in recipients(wo, unassigned):
            for channel in channels:
                address = channel.address_for(user)
                if not address:
                    continue
                record = history.get((wo.id, *slot[:3], user.id, channel.key))
                if record is not None and (record.status == STATUS_SENT
                                           or record.gave_up(attempted)):
                    continue
                batches[(channel.key, user.id)].append((wo, slot, record))
                people[user.id] = (user, address)

    sent = 0
    for (channel_key, user_id), items in batches.items():
        user, address = people[user_id]
        subject, body = compose(user, [(wo, slot) for wo, slot, _record in items], today)
        try:
            CHANNELS[channel_key].send(address, subject, body)
            status, error = STATUS_SENT, None
            sent += len(items)
        except ChannelError as failure:
            status, error = STATUS_FAILED, str(failure)
            log.warning('Reminder to %s over %s failed: %s', address, channel_key, failure)
        for wo, slot, record in items:
            if record is None:
                record = ReminderDelivery(
                    work_order_id=wo.id, kind=slot.kind, due_date=slot.due_date,
                    sequence=slot.sequence, user_id=user.id, channel=channel_key,
                    attempts=0, created_at=attempted)
                db.session.add(record)
            record.attempts += 1
            record.attempted_at = attempted
            record.address, record.status, record.error = address, status, error
        # Per person, so one failure cannot undo the record of what did go.
        db.session.commit()

    if sent:
        log.info('Sent %d reminder(s).', sent)
    return sent


def run_reminders(app, now=None):
    """The scheduler's entry point."""
    with app.app_context():
        try:
            return send_due_reminders(now)
        except Exception:
            db.session.rollback()
            log.exception('Reminder pass failed')
            return 0


# ── the message ────────────────────────────────────────────────────────────

def _day(d):
    return f'{d:%a} {d.day} {d:%b}'


def _relative(days):
    if days == 0:
        return 'today'
    if days == 1:
        return 'tomorrow'
    return f'in {days} days'


def describe(wo, slot, today):
    """The line a reminder gives one work order."""
    if slot.kind == KIND_OVERDUE:
        return f'overdue since {_day(wo.overdue_from)} (due {_day(wo.due_date)})'
    return f'due {_relative((wo.due_date - today).days)}, {_day(wo.due_date)}'


def compose(user, items, today):
    """Subject and plain-text body for one person's reminders."""
    base_url = (app_settings.get('instance_url') or '').rstrip('/')
    overdue = [(wo, s) for wo, s in items if s.kind == KIND_OVERDUE]
    soon = [(wo, s) for wo, s in items if s.kind == KIND_DUE_SOON]

    if len(items) == 1:
        wo, slot = items[0]
        subject = (f'Overdue: {wo.title}' if slot.kind == KIND_OVERDUE
                   else f'Due {_relative((wo.due_date - today).days)}: {wo.title}')
    else:
        counts = []
        if overdue:
            counts.append(f'{len(overdue)} overdue')
        if soon:
            counts.append(f'{len(soon)} due soon')
        subject = f"Home CMMS: {', '.join(counts)}"

    lines = [f'Hi {user.label},', '']
    with current_app.test_request_context():
        for heading, group in (('Overdue', overdue), ('Coming up', soon)):
            if not group:
                continue
            lines.append(heading)
            for wo, slot in group:
                lines.append(f'  - {wo.wo_number}  {wo.title}')
                lines.append(f'    {describe(wo, slot, today)}')
                where = ' / '.join(p for p in (wo.asset.name if wo.asset else None,
                                               wo.location.name if wo.location else None) if p)
                if where:
                    lines.append(f'    {where}')
                if base_url:
                    lines.append(f"    {base_url}{url_for('work_orders.detail', id=wo.id)}")
            lines.append('')

    lines.append('You get these for work assigned to you, and for unassigned work '
                 'if reminders for it are sent to you. Each work order\'s reminder '
                 'plan decides when it reminds; admins manage the plans under '
                 'Preferences.')
    return subject, '\n'.join(lines) + '\n'


# ── what the work order page says ──────────────────────────────────────────

def overview(wo, today=None):
    """Everything the work order page shows about its reminders."""
    today = today or date.today()
    default = ReminderPlan.default()
    plan = effective_plan(wo, default)
    info = {
        'plan': plan,
        'inherited': wo.reminder_plan is None,
        'note': None,
        'next': None,
        'recipients': [],
        'history': (ReminderDelivery.query.filter_by(work_order_id=wo.id)
                    .order_by(ReminderDelivery.attempted_at.desc(),
                              ReminderDelivery.id.desc()).limit(10).all()),
    }
    if plan is None or not plan.sends_anything:
        info['note'] = 'This plan sends no reminders.'
    elif not app_settings.get('reminders_enabled'):
        info['note'] = 'Reminders are switched off in Preferences.'
    elif wo.status not in REMINDABLE_STATUSES or wo.is_archived:
        info['note'] = ('Paused while it is on hold.' if wo.status == 'on_hold'
                        else 'None: the work is closed.')
    elif wo.due_date is None:
        info['note'] = 'None until it has a due date.'
    else:
        since = enabled_since()
        pending = current_slot(wo, plan, today)
        # Given up on counts as settled too, or the page would keep promising
        # a reminder the scheduler has stopped trying to send.
        settled = {d.slot for d in info['history']
                   if d.status == STATUS_SENT or d.gave_up()}
        if pending and pending.on >= since and (wo.id, *pending[:3]) not in settled:
            info['next'] = pending
        else:
            info['next'] = next_slot(wo, plan, today)
        if info['next'] is None:
            info['note'] = 'No more reminders under this plan.'
        info['recipients'] = recipients(wo)
    return info
