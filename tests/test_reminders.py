"""Reminder plans and the reminders they send.

The plan decides *when*; the assignee, or the Preferences rule for unassigned
work, decides *who*. Sending is exercised against the real SMTP conversation
in tests/smtp_server.py, at a fixed "now", so every date rule can be pinned
exactly: heads-ups, overdue repeats and their limit, grace, the switch-on date,
the send hour, and that "once" survives a second run.
"""
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta

import pytest
from werkzeug.datastructures import MultiDict

from app import settings as app_settings
from app.extensions import db as _db
from app.models.pm import PM
from app.models.reminder import (
    KIND_DUE_SOON, KIND_OVERDUE, RETRY_FOR, ReminderDelivery, ReminderPlan, chosen_plan_id,
)
from app.models.work_order import WorkOrder
from app.reminders import current_slot, next_slot, overview, send_due_reminders
from app.utils import utcnow
from app.services import archive_work_order, create_work_order, generate_work_order_for_pm
from tests.conftest import CSRF, make_user, prime_csrf
from tests.smtp_server import SMTPTestServer

NOW = datetime(2026, 10, 20, 9, 0)          # a Tuesday, after the 07:00 send hour
TODAY = NOW.date()


def days(n):
    return TODAY + timedelta(days=n)


# ── fixtures ───────────────────────────────────────────────────────────────

PRESETS = [
    # As migration e4b8a1c6d2f7 seeds them.
    dict(name='Off', position=0, overdue='never', is_off=True),
    dict(name='Gentle', position=1, overdue='once'),
    dict(name='Standard', position=2, before_days=3, overdue='repeat', repeat_days=3,
         max_overdue=3, is_default=True),
    dict(name='Persistent', position=3, before_days=7, overdue='repeat', repeat_days=1),
]


@pytest.fixture
def plans(db):
    made = {}
    for fields in PRESETS:
        plan = ReminderPlan(**fields)
        _db.session.add(plan)
        made[fields['name']] = plan
    _db.session.commit()
    return made


@pytest.fixture
def smtp():
    with SMTPTestServer(mode='plain') as server:
        yield server


def configure(**overrides):
    values = dict(reminders_enabled=True, reminders_enabled_on='2026-01-01',
                  reminder_send_hour=7, reminder_unassigned='admins')
    values.update(overrides)
    for key, value in values.items():
        app_settings.set_value(key, value)
    _db.session.commit()
    app_settings.begin_request()


@pytest.fixture
def mailing(app, db, plans, smtp):
    """Email pointed at the test server, reminders on since January."""
    for key, value in dict(smtp_host='127.0.0.1', smtp_port=smtp.port, smtp_security='none',
                           smtp_from_address='cmms@example.com',
                           instance_url='https://cmms.example.com').items():
        app_settings.set_value(key, value)
    configure()
    return smtp


@pytest.fixture
def kevin(db):
    return make_user('kevin')


def job(title='Replace filter', due=None, assignee=None, plan=None, **fields):
    return create_work_order(title=title, status=fields.pop('status', 'open'),
                             due_date=due, assigned_to=assignee.id if assignee else None,
                             reminder_plan_id=plan.id if plan else None, **fields)


def run(now=NOW):
    app_settings.begin_request()
    return send_due_reminders(now)


def inbox(smtp, address=None):
    return [m for m in smtp.messages if address is None or m['to'] == [address]]


def deliveries(wo=None):
    query = ReminderDelivery.query
    if wo is not None:
        query = query.filter_by(work_order_id=wo.id)
    return query.order_by(ReminderDelivery.id).all()


# ── when: the plan, worked out by date ─────────────────────────────────────

def plan(**fields):
    fields.setdefault('overdue', 'never')
    return ReminderPlan(name='p', **fields)


def wo(due, grace=0):
    return WorkOrder(due_date=due, overdue_grace_days=grace)


def test_a_heads_up_comes_on_its_day_and_not_before():
    p, w = plan(before_days=3), wo(days(5))
    assert current_slot(w, p, days(1)) is None
    slot = current_slot(w, p, days(2))
    assert (slot.kind, slot.on, slot.sequence) == (KIND_DUE_SOON, days(2), 0)
    assert current_slot(w, p, days(5)).kind == KIND_DUE_SOON      # still current on the day


def test_a_heads_up_is_never_sent_once_it_is_overdue():
    p, w = plan(before_days=3), wo(days(-1))
    assert current_slot(w, p, TODAY) is None


def test_once_means_one_overdue_reminder():
    p, w = plan(overdue='once'), wo(days(-10))
    slot = current_slot(w, p, TODAY)
    assert (slot.kind, slot.sequence, slot.on) == (KIND_OVERDUE, 0, days(-9))
    assert next_slot(w, p, TODAY) is None


def test_repeats_follow_the_interval_and_stop_at_the_limit():
    p = plan(overdue='repeat', repeat_days=3, max_overdue=3)
    w = wo(days(-1))                          # overdue from today
    assert [current_slot(w, p, days(n)).sequence for n in (0, 2, 3, 5, 6, 30)] \
        == [0, 0, 1, 1, 2, 2]
    assert next_slot(w, p, days(0)).on == days(3)
    assert next_slot(w, p, days(6)) is None


def test_repeating_until_closed_has_no_end():
    p, w = plan(overdue='repeat', repeat_days=1), wo(days(-1))
    assert current_slot(w, p, days(400)).sequence == 400
    assert next_slot(w, p, days(400)).sequence == 401


def test_grace_moves_overdue_to_where_the_red_row_starts():
    p, w = plan(overdue='once'), wo(days(-2), grace=5)
    assert current_slot(w, p, TODAY) is None
    assert current_slot(w, p, days(4)).on == days(4)              # due + grace + 1


def test_after_a_long_gap_only_the_latest_reminder_is_due():
    p, w = plan(before_days=7, overdue='repeat', repeat_days=2), wo(days(-20))
    slot = current_slot(w, p, TODAY)
    assert slot.kind == KIND_OVERDUE and slot.sequence == 9      # not ten backlogged


def test_nothing_without_a_due_date_or_with_off():
    assert current_slot(wo(None), plan(overdue='once'), TODAY) is None
    assert current_slot(wo(days(-3)), plan(overdue='once', is_off=True), TODAY) is None


def test_the_next_reminder_after_a_heads_up_is_the_overdue_one():
    p, w = plan(before_days=3, overdue='once'), wo(days(5))
    assert next_slot(w, p, TODAY).on == days(2)
    assert next_slot(w, p, days(2)).on == days(6)


@pytest.mark.parametrize('fields, sentence', [
    (dict(overdue='never', is_off=True), 'Sends no reminders.'),
    (dict(overdue='once'), 'One reminder when it becomes overdue.'),
    (dict(before_days=0, overdue='never'), 'A heads-up on the due date.'),
    (dict(before_days=3, overdue='repeat', repeat_days=3, max_overdue=3),
     'A heads-up 3 days before it is due; a reminder when it becomes overdue, '
     'then every 3 days, 3 in all.'),
    (dict(before_days=1, overdue='repeat', repeat_days=1),
     'A heads-up 1 day before it is due; a reminder when it becomes overdue, '
     'then every day until it is closed.'),
])
def test_each_plan_says_what_it_does(fields, sentence):
    assert ReminderPlan(name='p', **fields).summary == sentence


# ── sending ────────────────────────────────────────────────────────────────

def test_a_heads_up_reaches_the_assignee(mailing, kevin, plans):
    w = job(due=days(3), assignee=kevin)
    assert run() == 1
    [mail] = inbox(mailing)
    assert mail['to'] == ['kevin@example.com']
    message = mail['message']
    assert message['Subject'] == 'Due in 3 days: Replace filter'
    body = message.get_content()
    assert w.wo_number in body and 'due in 3 days' in body
    assert f'https://cmms.example.com/work-orders/{w.id}' in body
    [record] = deliveries(w)
    assert (record.kind, record.status, record.user_id) == (KIND_DUE_SOON, 'sent', kevin.id)


def test_once_survives_a_second_run_and_the_next_day(mailing, kevin):
    job(due=days(3), assignee=kevin)
    run()
    assert run() == 0
    assert run(NOW + timedelta(days=1)) == 0
    assert len(inbox(mailing)) == 1


def test_overdue_reminders_repeat_then_stop(mailing, kevin, plans):
    job(due=days(-1), assignee=kevin, plan=plans['Standard'])    # overdue from today
    sent_on = [n for n in range(0, 12) if run(NOW + timedelta(days=n))]
    assert sent_on == [0, 3, 6]                                  # 3 in all, every 3 days
    assert [m['message']['Subject'] for m in inbox(mailing)] == ['Overdue: Replace filter'] * 3


def test_one_email_per_person_listing_everything(mailing, kevin):
    job('Gutters', due=days(3), assignee=kevin)
    job('Smoke alarm', due=days(-1), assignee=kevin)
    job('Fridge coils', due=days(-1), assignee=kevin)
    assert run() == 3
    [mail] = inbox(mailing)
    assert mail['message']['Subject'] == 'Home CMMS: 2 overdue, 1 due soon'
    body = mail['message'].get_content()
    assert body.index('Overdue') < body.index('Smoke alarm') < body.index('Coming up') \
        < body.index('Gutters')


def test_each_person_gets_their_own(mailing, kevin):
    sam = make_user('sam')
    job('Mine', due=days(3), assignee=kevin)
    job('Theirs', due=days(3), assignee=sam)
    run()
    assert {m['to'][0] for m in inbox(mailing)} == {'kevin@example.com', 'sam@example.com'}


@pytest.mark.parametrize('rule, expected', [
    ('nobody', set()),
    ('admins', {'boss@example.com', 'owner@example.com'}),
    ('everyone', {'boss@example.com', 'owner@example.com', 'kevin@example.com'}),
])
def test_unassigned_work_follows_the_rule(mailing, kevin, rule, expected):
    make_user('boss', role='admin')
    make_user('owner', role='super_admin')
    make_user('gone', role='admin', active=False)
    configure(reminder_unassigned=rule)
    job(due=days(3))
    run()
    assert {m['to'][0] for m in inbox(mailing)} == expected


def test_a_deactivated_assignee_counts_as_unassigned(mailing, kevin):
    make_user('boss', role='admin')
    kevin.is_active = False
    _db.session.commit()
    job(due=days(3), assignee=kevin)
    run()
    assert [m['to'] for m in inbox(mailing)] == [['boss@example.com']]


@pytest.mark.parametrize('status', ['on_hold', 'completed', 'cancelled'])
def test_only_work_still_to_be_done_reminds(mailing, kevin, status):
    job(due=days(-1), assignee=kevin, status=status)
    assert run() == 0


def test_archived_work_does_not_remind(mailing, kevin):
    w = job(due=days(-1), assignee=kevin, status='completed', completed_date=TODAY)
    archive_work_order(w)
    w.status = 'open'               # cannot happen through the app; proves the filter
    _db.session.commit()
    assert run() == 0


def test_putting_a_job_on_hold_pauses_and_resuming_carries_on(mailing, kevin, plans):
    w = job(due=days(-1), assignee=kevin, plan=plans['Standard'])
    run()
    w.status = 'on_hold'
    _db.session.commit()
    assert run(NOW + timedelta(days=3)) == 0
    w.status = 'in_progress'
    _db.session.commit()
    assert run(NOW + timedelta(days=4)) == 1                     # the current one, once
    assert [d.sequence for d in deliveries(w)] == [0, 1]


def test_the_records_own_plan_beats_the_default(mailing, kevin, plans):
    job('Off', due=days(-1), assignee=kevin, plan=plans['Off'])
    job('Default', due=days(-1), assignee=kevin)
    run()
    assert [m['message']['Subject'] for m in inbox(mailing)] == ['Overdue: Default']


def test_a_default_of_off_sends_nothing(mailing, kevin, plans):
    for p in plans.values():
        p.is_default = p.name == 'Off'
    _db.session.commit()
    job(due=days(-1), assignee=kevin)
    assert run() == 0


def test_nothing_before_the_send_hour(mailing, kevin):
    job(due=days(3), assignee=kevin)
    assert run(NOW.replace(hour=6, minute=59)) == 0
    assert run(NOW.replace(hour=7, minute=0)) == 1


def test_nothing_while_switched_off(mailing, kevin):
    configure(reminders_enabled=False)
    job(due=days(-1), assignee=kevin)
    assert run() == 0
    assert deliveries() == []


def test_switching_on_counts_everything_earlier_as_notified(mailing, kevin, plans):
    """Overdue since a week ago, switched on today: the overdue reminder and the
    repeats before today are taken as sent; the next repeat still comes."""
    configure(reminders_enabled_on=TODAY.isoformat())
    job('Old', due=days(-8), assignee=kevin, plan=plans['Persistent'])  # daily repeats
    job('Long gone', due=days(-8), assignee=kevin, plan=plans['Gentle'])
    job('Heads-up passed', due=days(2), assignee=kevin, plan=plans['Persistent'])
    assert run(NOW - timedelta(days=1)) == 0                     # yesterday: before switch-on
    assert run() == 1                                            # today's daily repeat only
    assert inbox(mailing)[0]['message']['Subject'] == 'Overdue: Old'


def test_nothing_is_sent_without_email(app, db, plans, kevin):
    configure()
    job(due=days(-1), assignee=kevin)
    assert run() == 0
    assert deliveries() == []


def smtp_port(port):
    app_settings.set_value('smtp_port', port)
    _db.session.commit()


def test_a_failure_is_retried_for_a_week_then_given_up(mailing, kevin, plans):
    w = job(due=days(-1), assignee=kevin, plan=plans['Gentle'])
    smtp_port(1)                                                 # nothing listens there
    for later in (timedelta(0), timedelta(hours=1), timedelta(days=3),
                  RETRY_FOR - timedelta(hours=1)):
        run(NOW + later)
    [record] = deliveries(w)                                     # one row, however many tries
    assert (record.status, record.attempts) == ('failed', 4)
    assert 'refused the connection' in record.error

    run(NOW + RETRY_FOR)                                         # a week on: no fifth try
    assert deliveries(w)[0].attempts == 4
    smtp_port(mailing.port)
    assert run(NOW + RETRY_FOR + timedelta(hours=1)) == 0        # given up on, as promised
    assert inbox(mailing) == []


def test_an_outage_shorter_than_a_week_still_delivers(mailing, kevin, plans):
    """What the week is for: a mail server down over a long weekend. Three
    hourly attempts used to give up on a "remind once" job for good."""
    w = job(due=days(-1), assignee=kevin, plan=plans['Gentle'])
    smtp_port(1)
    for hour in range(4):
        run(NOW + timedelta(hours=hour))
    run(NOW + timedelta(days=2))
    smtp_port(mailing.port)
    assert run(NOW + timedelta(days=6)) == 1
    [record] = deliveries(w)
    assert (record.status, record.attempts, record.error) == ('sent', 6, None)
    assert len(inbox(mailing)) == 1


def test_after_an_outage_only_the_latest_reminder_is_sent(mailing, kevin):
    """Whatever an outage superseded stays unsent: a heads-up whose job has
    since gone overdue, and an overdue reminder a later one replaced."""
    w = job(due=days(1), assignee=kevin)          # Standard: heads-up 3 days before, then every 3
    smtp_port(1)
    for day in range(6):                          # heads-up current days 0-1, overdue #1 days 2-4,
        run(NOW + timedelta(days=day))            # overdue #2 from day 5
    smtp_port(mailing.port)
    assert run(NOW + timedelta(days=5, hours=1)) == 1

    [message] = inbox(mailing)
    assert message['message']['Subject'] == 'Overdue: Replace filter'
    assert [(d.kind, d.sequence, d.status, d.attempts) for d in deliveries(w)] == [
        (KIND_DUE_SOON, 0, 'failed', 2),
        (KIND_OVERDUE, 0, 'failed', 3),
        (KIND_OVERDUE, 1, 'sent', 2),
    ]
    # Still inside their week, but no longer current, so never picked up again.
    assert run(NOW + timedelta(days=6)) == 0


def test_a_retry_that_works_is_sent_once(mailing, kevin, plans):
    w = job(due=days(-1), assignee=kevin, plan=plans['Gentle'])
    smtp_port(1)
    run()
    smtp_port(mailing.port)
    assert run(NOW + timedelta(hours=1)) == 1
    assert run(NOW + timedelta(hours=2)) == 0
    assert [(d.status, d.attempts) for d in deliveries(w)] == [('sent', 2)]


def test_moving_the_due_date_earns_a_fresh_heads_up(mailing, kevin):
    w = job(due=days(3), assignee=kevin)
    run()
    w.due_date = days(30)
    _db.session.commit()
    assert run(NOW + timedelta(days=27)) == 1
    assert [d.due_date for d in deliveries(w)] == [days(3), days(30)]


def test_a_new_assignee_gets_the_current_reminder(mailing, kevin):
    sam = make_user('sam')
    w = job(due=days(3), assignee=kevin)
    run()
    w.assigned_to = sam.id
    _db.session.commit()
    assert run(NOW + timedelta(hours=1)) == 1
    assert [m['to'][0] for m in inbox(mailing)] == ['kevin@example.com', 'sam@example.com']


def test_without_an_instance_address_there_are_no_links(mailing, kevin):
    app_settings.set_value('instance_url', '')
    _db.session.commit()
    job(due=days(3), assignee=kevin)
    run()
    body = inbox(mailing)[0]['message'].get_content()
    assert 'http' not in body and '/work-orders/' not in body


def test_deleting_a_work_order_takes_its_reminders(mailing, kevin):
    w = job(due=days(3), assignee=kevin)
    run()
    _db.session.delete(w)
    _db.session.commit()
    assert deliveries() == []


# ── where plans come from ─────────────────────────────────────────────────

def test_a_pm_hands_its_plan_to_the_work_order_it_generates(db, plans):
    pm = PM(name='Filter', interval_days=30, next_due_date=TODAY,
            reminder_plan_id=plans['Persistent'].id)
    following = PM(name='Gutters', interval_days=30, next_due_date=TODAY)
    _db.session.add_all([pm, following])
    _db.session.commit()
    assert generate_work_order_for_pm(pm).reminder_plan_id == plans['Persistent'].id
    assert generate_work_order_for_pm(following).reminder_plan_id is None   # follows default


def test_deleting_a_plan_returns_its_records_to_the_default(db, plans):
    w = job(due=days(3), plan=plans['Persistent'])
    pm = PM(name='Filter', interval_days=30, next_due_date=TODAY,
            reminder_plan_id=plans['Persistent'].id)
    _db.session.add(pm)
    _db.session.commit()
    _db.session.delete(plans['Persistent'])
    _db.session.commit()
    _db.session.expire_all()
    assert _db.session.get(WorkOrder, w.id).reminder_plan_id is None
    assert _db.session.get(PM, pm.id).reminder_plan_id is None


def test_a_posted_plan_must_exist(db, plans):
    assert chosen_plan_id(str(plans['Gentle'].id)) == plans['Gentle'].id
    assert chosen_plan_id('') is None
    assert chosen_plan_id('9999') is None
    assert chosen_plan_id('drop table') is None


# ── the pages ──────────────────────────────────────────────────────────────

@pytest.fixture
def admin(client, db, login, plans):
    make_user('boss', role='admin', password='Password123!')
    login('boss', 'Password123!')
    prime_csrf(client)
    return client


def stored(key):
    _db.session.expire_all()
    app_settings.begin_request()
    return app_settings.get(key)


def save_preferences(client, **fields):
    data = {'csrf_token': CSRF, 'default_grace_days': '10', 'auto_archive_days': '90',
            'reminder_send_hour': '7', 'reminder_unassigned': 'admins',
            'reminder_default_plan': str(ReminderPlan.default().id)}
    data.update(fields)
    return client.post('/admin/preferences',
                       data=MultiDict({k: v for k, v in data.items() if v is not None}))


def test_preferences_has_a_reminders_card(admin):
    body = admin.get('/admin/preferences').get_data(as_text=True)
    assert 'name="reminders_enabled"' in body
    assert '/admin/reminder-plans' in body
    assert 'Email is not set up yet' in body
    assert 'data-description="A heads-up 3 days before it is due' in body


def test_switching_on_stamps_today_once(admin, monkeypatch):
    save_preferences(admin, reminders_enabled='1')
    assert stored('reminders_enabled') is True
    assert stored('reminders_enabled_on') == date.today().isoformat()

    app_settings.set_value('reminders_enabled_on', '2026-01-01')     # as if long ago
    _db.session.commit()
    save_preferences(admin, reminders_enabled='1')                   # re-save, still on
    assert stored('reminders_enabled_on') == '2026-01-01'

    save_preferences(admin)                                          # off
    save_preferences(admin, reminders_enabled='1')                   # on again
    assert stored('reminders_enabled_on') == date.today().isoformat()


def test_the_reminder_preferences_save(admin, plans):
    save_preferences(admin, reminder_send_hour='18', reminder_unassigned='everyone',
                     reminder_default_plan=str(plans['Gentle'].id))
    assert stored('reminder_send_hour') == 18
    assert stored('reminder_unassigned') == 'everyone'
    assert ReminderPlan.default().name == 'Gentle'
    assert ReminderPlan.query.filter_by(is_default=True).count() == 1


@pytest.mark.parametrize('fields, complaint', [
    ({'reminder_send_hour': '24'}, 'hour reminders are sent'),
    ({'reminder_unassigned': 'the-dog'}, 'unassigned work'),
    ({'reminder_default_plan': '9999'}, 'no longer exists'),
])
def test_bad_reminder_preferences_are_refused(admin, fields, complaint):
    response = save_preferences(admin, reminders_enabled='1', **fields)
    assert complaint in response.get_data(as_text=True)
    assert stored('reminders_enabled') is False


def test_a_partial_preferences_post_leaves_reminders_alone(admin, plans):
    save_preferences(admin, reminder_send_hour='18')
    admin.post('/admin/preferences', data={'csrf_token': CSRF, 'default_grace_days': '4'})
    assert stored('reminder_send_hour') == 18
    assert ReminderPlan.default().name == 'Standard'


def test_plans_list(admin, plans):
    job(due=days(3), plan=plans['Persistent'])
    body = admin.get('/admin/reminder-plans').get_data(as_text=True)
    for name in ('Off', 'Gentle', 'Standard', 'Persistent'):
        assert name in body
    assert 'Built in' in body
    assert f"/admin/reminder-plans/{plans['Off'].id}/edit" not in body
    assert '1 work order, 0 PMs' in body


def plan_form(**fields):
    data = {'csrf_token': CSRF, 'name': 'Weekly nag', 'before_days': '2',
            'overdue': 'repeat', 'repeat_days': '7', 'max_overdue': ''}
    data.update(fields)
    return data


def test_a_plan_can_be_created(admin):
    response = admin.post('/admin/reminder-plans/new', data=plan_form())
    assert response.status_code == 302
    made = ReminderPlan.query.filter_by(name='Weekly nag').one()
    assert (made.before_days, made.overdue, made.repeat_days, made.max_overdue) \
        == (2, 'repeat', 7, None)
    assert made.position == 4 and not made.is_default


@pytest.mark.parametrize('fields, complaint', [
    ({'name': ''}, 'Give the plan a name'),
    ({'name': 'standard'}, 'already a plan called'),
    ({'before_days': '400'}, 'between 0 and 365'),
    ({'repeat_days': ''}, 'Repeat every 1 to 365 days'),
    ({'max_overdue': '0'}, 'Stop after 1 to 100'),
    ({'before_days': '', 'overdue': 'never'}, 'would never send anything'),
    ({'overdue': 'sometimes'}, 'what happens when the work is overdue'),
])
def test_a_bad_plan_is_refused(admin, fields, complaint):
    response = admin.post('/admin/reminder-plans/new', data=plan_form(**fields))
    body = response.get_data(as_text=True)
    assert response.status_code == 200 and complaint in body
    assert ReminderPlan.query.count() == 4
    if fields.get('name', 'x'):
        assert f'value="{fields.get("name", "Weekly nag")}"' in body       # kept for retyping


def test_once_ignores_the_repeat_fields(admin):
    admin.post('/admin/reminder-plans/new',
               data=plan_form(overdue='once', repeat_days='', max_overdue='nonsense'))
    made = ReminderPlan.query.filter_by(name='Weekly nag').one()
    assert (made.repeat_days, made.max_overdue) == (None, None)


def test_a_plan_can_be_edited(admin, plans):
    admin.post(f"/admin/reminder-plans/{plans['Gentle'].id}/edit",
               data=plan_form(name='Gentle', before_days='1', overdue='once'))
    _db.session.expire_all()
    assert _db.session.get(ReminderPlan, plans['Gentle'].id).before_days == 1


def test_off_cannot_be_changed(admin, plans):
    off = plans['Off']
    assert admin.get(f'/admin/reminder-plans/{off.id}/edit').status_code == 302
    admin.post(f'/admin/reminder-plans/{off.id}/edit', data=plan_form(name='Off'))
    admin.post(f'/admin/reminder-plans/{off.id}/delete', data={'csrf_token': CSRF})
    _db.session.expire_all()
    off = _db.session.get(ReminderPlan, off.id)
    assert off is not None and not off.sends_anything


def test_the_default_cannot_be_deleted(admin, plans):
    admin.post(f"/admin/reminder-plans/{plans['Standard'].id}/delete", data={'csrf_token': CSRF})
    assert _db.session.get(ReminderPlan, plans['Standard'].id) is not None


def test_deleting_a_plan_from_the_page(admin, plans):
    w = job(due=days(3), plan=plans['Persistent'])
    page = admin.get(f"/admin/reminder-plans/{plans['Persistent'].id}/edit").get_data(as_text=True)
    assert '1 work order and 0 PMs' in page
    admin.post(f"/admin/reminder-plans/{plans['Persistent'].id}/delete", data={'csrf_token': CSRF})
    _db.session.expire_all()
    assert _db.session.get(ReminderPlan, plans['Persistent'].id) is None
    assert _db.session.get(WorkOrder, w.id).reminder_plan_id is None


def test_plain_users_cannot_manage_plans(client, db, login, plans):
    make_user('member', password='Password123!')
    login('member', 'Password123!')
    prime_csrf(client)
    assert client.get('/admin/reminder-plans').status_code == 302
    client.post('/admin/reminder-plans/new', data=plan_form())
    assert ReminderPlan.query.count() == 4


# ── the record forms and pages ────────────────────────────────────────────

def test_the_work_order_form_offers_the_plans(admin, plans):
    body = admin.get('/work-orders/new').get_data(as_text=True)
    assert 'Use default (Standard)' in body
    assert 'id="reminder-plan-summary">A heads-up 3 days before it is due' in body
    assert f'<option value="{plans["Gentle"].id}" data-description="One reminder' in body


def test_an_edit_form_describes_the_plan_already_chosen(admin, plans):
    w = job(due=days(3), plan=plans['Gentle'])
    body = ' '.join(admin.get(f'/work-orders/{w.id}/edit').get_data(as_text=True).split())
    assert 'id="reminder-plan-summary">One reminder when it becomes overdue.' in body
    assert f'<option value="{plans["Gentle"].id}" data-description="One reminder when it ' \
           f'becomes overdue." selected>' in body


def wo_form(**fields):
    data = {'csrf_token': CSRF, 'title': 'Leak', 'status': 'open', 'priority': 'medium',
            'wo_type': 'unplanned', 'due_date': days(3).isoformat()}
    data.update(fields)
    return MultiDict(data)


def test_a_work_order_saves_its_plan(admin, plans):
    admin.post('/work-orders/new', data=wo_form(reminder_plan_id=str(plans['Off'].id)))
    w = WorkOrder.query.one()
    assert w.reminder_plan_id == plans['Off'].id
    admin.post(f'/work-orders/{w.id}/edit', data=wo_form(reminder_plan_id=''))
    _db.session.expire_all()
    assert _db.session.get(WorkOrder, w.id).reminder_plan_id is None


def test_an_edit_without_the_field_leaves_the_plan(admin, plans):
    w = job(due=days(3), plan=plans['Gentle'])
    admin.post(f'/work-orders/{w.id}/edit', data=wo_form())
    _db.session.expire_all()
    assert _db.session.get(WorkOrder, w.id).reminder_plan_id == plans['Gentle'].id


def test_a_pm_saves_its_plan(admin, plans):
    admin.post('/pms/new', data=MultiDict({
        'csrf_token': CSRF, 'name': 'Filter', 'interval_days': '30',
        'next_due_date': days(10).isoformat(), 'reminder_plan_id': str(plans['Gentle'].id)}))
    pm = PM.query.one()
    assert pm.reminder_plan_id == plans['Gentle'].id
    body = admin.get(f'/pms/{pm.id}').get_data(as_text=True)
    assert 'Gentle' in body and 'Copied onto each work order this PM generates.' in body


def test_a_pm_edit_without_the_field_leaves_the_plan(admin, plans):
    pm = PM(name='Filter', interval_days=30, next_due_date=days(10),
            reminder_plan_id=plans['Gentle'].id)
    _db.session.add(pm)
    _db.session.commit()
    form = {'csrf_token': CSRF, 'name': 'Filter', 'interval_days': '30',
            'next_due_date': days(10).isoformat(), 'is_active': '1'}
    assert admin.post(f'/pms/{pm.id}/edit', data=MultiDict(form)).status_code == 302
    _db.session.expire_all()
    assert _db.session.get(PM, pm.id).reminder_plan_id == plans['Gentle'].id
    admin.post(f'/pms/{pm.id}/edit', data=MultiDict({**form, 'reminder_plan_id': ''}))
    _db.session.expire_all()
    assert _db.session.get(PM, pm.id).reminder_plan_id is None


def test_the_work_order_page_says_what_comes_next(admin, plans, mailing, kevin):
    w = job(due=date.today() + timedelta(days=10), assignee=kevin)
    body = ' '.join(admin.get(f'/work-orders/{w.id}').get_data(as_text=True).split())
    expected = (date.today() + timedelta(days=7)).strftime('%Y-%m-%d')
    assert f'Next: heads-up on {expected}, to kevin.' in body
    assert 'Standard <span class="text-muted">(default)</span>' in body


def test_the_work_order_page_shows_what_was_sent_and_what_failed(admin, plans, kevin):
    w = job(due=days(3), assignee=kevin)
    _db.session.add_all([
        ReminderDelivery(work_order_id=w.id, kind=KIND_DUE_SOON, due_date=w.due_date,
                         sequence=0, user_id=kevin.id, address='kevin@example.com',
                         channel='email', status='failed', error='server said no'),
    ])
    _db.session.commit()
    body = admin.get(f'/work-orders/{w.id}').get_data(as_text=True)
    assert 'heads-up to kevin' in body and 'failed — server said no' in body


def test_the_page_counts_attempts_and_stops_promising_one_given_up(admin, plans, mailing, kevin):
    """Otherwise "Next: overdue reminder today" would stand for good after the
    scheduler had stopped trying to send it."""
    w = job(due=date.today() - timedelta(days=10), assignee=kevin, plan=plans['Gentle'])
    week_ago = utcnow() - RETRY_FOR - timedelta(hours=1)
    _db.session.add(ReminderDelivery(
        work_order_id=w.id, kind=KIND_OVERDUE, due_date=w.due_date, sequence=0,
        user_id=kevin.id, address='kevin@example.com', channel='email', status='failed',
        error='server said no', attempts=168, created_at=week_ago, attempted_at=utcnow()))
    _db.session.commit()
    body = ' '.join(admin.get(f'/work-orders/{w.id}').get_data(as_text=True).split())
    assert 'failed 168 times, given up — server said no' in body
    assert 'Next:' not in body
    assert 'No more reminders under this plan.' in body


def test_the_page_says_when_a_reminder_took_more_than_one_try(admin, plans, mailing, kevin):
    w = job(due=days(3), assignee=kevin)
    _db.session.add(ReminderDelivery(
        work_order_id=w.id, kind=KIND_DUE_SOON, due_date=w.due_date, sequence=0,
        user_id=kevin.id, address='kevin@example.com', channel='email', status='sent',
        attempts=3))
    _db.session.commit()
    body = ' '.join(admin.get(f'/work-orders/{w.id}').get_data(as_text=True).split())
    assert 'heads-up to kevin <span class="text-muted">(after 3 attempts)</span>' in body


@pytest.mark.parametrize('status, note', [
    ('on_hold', 'Paused while it is on hold.'),
    ('completed', 'None: the work is closed.'),
])
def test_the_page_explains_when_nothing_will_come(app, plans, status, note):
    configure()
    w = job(due=days(3), status=status)
    assert overview(w, TODAY)['note'] == note


def test_the_page_says_when_reminders_are_off(app, plans):
    configure(reminders_enabled=False)
    assert overview(job(due=days(3)), TODAY)['note'] == 'Reminders are switched off in Preferences.'


def flashed(client):
    with client.session_transaction() as sess:
        return [message for _category, message in sess.get('_flashes', [])]


class _OneInTheMorning(datetime):
    """The clock the button reads, pinned before any send hour, so the test
    does not depend on what time of day the suite happens to run."""
    @classmethod
    def now(cls, tz=None):
        return datetime.combine(date.today(), datetime.min.time()).replace(hour=1)


def test_send_now_ignores_the_send_hour(admin, mailing, kevin, monkeypatch):
    import app.reminders
    monkeypatch.setattr(app.reminders, 'datetime', _OneInTheMorning)
    configure(reminder_send_hour=7)
    job(due=date.today() + timedelta(days=3), assignee=kevin)
    assert send_due_reminders() == 0                     # the scheduler would wait
    body = admin.get('/admin/preferences').get_data(as_text=True)
    assert 'form="send-reminders-now"' in body
    admin.post('/admin/preferences/reminders/run', data={'csrf_token': CSRF})
    assert len(inbox(mailing)) == 1
    assert 'Sent 1 reminder.' in flashed(admin)
    admin.post('/admin/preferences/reminders/run', data={'csrf_token': CSRF})
    assert len(inbox(mailing)) == 1                      # still once
    assert any(m.startswith('Nothing was due.') for m in flashed(admin))


def test_send_now_respects_the_switch(admin, mailing, kevin):
    configure(reminders_enabled=False)
    job(due=date.today() + timedelta(days=3), assignee=kevin)
    assert 'send-reminders-now' not in admin.get('/admin/preferences').get_data(as_text=True)
    admin.post('/admin/preferences/reminders/run', data={'csrf_token': CSRF})
    assert inbox(mailing) == []
    assert 'Reminders are switched off.' in flashed(admin)


def test_send_now_says_when_email_is_missing(admin, kevin):
    configure()
    admin.post('/admin/preferences/reminders/run', data={'csrf_token': CSRF})
    assert 'Email is not set up, so no reminders can be sent.' in flashed(admin)


def test_send_now_is_for_admins(client, db, login, plans, mailing, kevin):
    make_user('member', password='Password123!')
    login('member', 'Password123!')
    prime_csrf(client)
    job(due=date.today() + timedelta(days=3), assignee=kevin)
    client.post('/admin/preferences/reminders/run', data={'csrf_token': CSRF})
    assert inbox(mailing) == []


# ── settings, scheduler, migration ────────────────────────────────────────

@pytest.fixture
def owner(client, db, login, plans):
    make_user('owner', role='super_admin', password='Password123!')
    login('owner', 'Password123!')
    prime_csrf(client)
    return client


def save_settings(client, **fields):
    data = {'csrf_token': CSRF, 'upload_limit_enabled': '1', 'max_upload_mb': '100',
            'smtp_host': '', 'smtp_port': '587', 'smtp_security': 'starttls',
            'smtp_from_address': '', 'smtp_from_name': 'Home CMMS', 'instance_url': ''}
    data.update(fields)
    return client.post('/admin/settings', data=data)


def test_the_instance_address_is_saved_without_a_trailing_slash(owner):
    save_settings(owner, instance_url='https://cmms.example.com/')
    assert stored('instance_url') == 'https://cmms.example.com'


@pytest.mark.parametrize('bad', ['cmms.example.com', 'ftp://cmms.example.com',
                                 'https://', 'https://cmms example.com'])
def test_a_bad_instance_address_is_refused(owner, bad):
    response = save_settings(owner, instance_url=bad)
    assert 'should look like https://cmms.example.com' in response.get_data(as_text=True)
    assert stored('instance_url') == ''


def test_the_scheduler_runs_reminders(app, monkeypatch):
    from app import scheduler
    jobs = {}

    class Recorder:
        def __init__(self, **_kwargs):
            pass

        def add_job(self, func, _trigger, id, **_kwargs):
            jobs[id] = func

        def start(self):
            pass

    monkeypatch.setattr(scheduler, 'BackgroundScheduler', Recorder)
    monkeypatch.setattr(scheduler.atexit, 'register', lambda f: None)
    scheduler.start_scheduler(app)
    assert jobs['reminders'] is scheduler.run_reminders


def flask_db(db_path, *args):
    environment = {**os.environ, 'SCHEDULER_ENABLED': '0', 'SECRET_KEY': 'test-secret',
                   'DATABASE_URL': f'sqlite:///{db_path}', 'FLASK_APP': 'run.py'}
    result = subprocess.run([sys.executable, '-m', 'flask', 'db', *args],
                            capture_output=True, text=True, env=environment, timeout=120)
    assert result.returncode == 0, result.stderr


def test_the_migration_seeds_the_presets_and_keeps_the_data(tmp_path):
    db_path = tmp_path / 'old.db'
    flask_db(db_path, 'upgrade', 'c7a2e4f19b38')
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "insert into work_orders (wo_number, title, wo_type, status, priority, due_date, "
            "overdue_grace_days) values ('WO-2026-00001', 'Leak', 'planned', 'open', "
            "'medium', '2026-10-20', 2)")
    flask_db(db_path, 'upgrade')
    with sqlite3.connect(db_path) as connection:
        assert connection.execute(
            'select name, is_default, is_off from reminder_plans order by position').fetchall() \
            == [('Off', 0, 1), ('Gentle', 0, 0), ('Standard', 1, 0), ('Persistent', 0, 0)]
        assert connection.execute(
            'select due_date, overdue_grace_days, reminder_plan_id from work_orders').fetchone() \
            == ('2026-10-20', 2, None)
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
    flask_db(db_path, 'downgrade', 'c7a2e4f19b38')
    with sqlite3.connect(db_path) as connection:
        tables = {row[0] for row in connection.execute(
            "select name from sqlite_master where type = 'table'")}
        assert 'reminder_plans' not in tables
        assert connection.execute('select due_date from work_orders').fetchone() == ('2026-10-20',)
