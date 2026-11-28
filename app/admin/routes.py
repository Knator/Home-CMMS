import os
import tempfile
from urllib.parse import urlsplit

from flask import (
    render_template, redirect, url_for, flash, request, send_file, abort, current_app,
    session,
)
from flask_login import login_required, current_user, logout_user
from sqlalchemy import func

from app.admin import bp
from app.extensions import db
from app.models.user import ADMIN_ROLES, ROLE_SUPER_ADMIN, ROLES, ROLE_USER, User
from app.models.api_token import ApiToken
from app.models.pm import PM
from app.models.reminder import (
    MAX_BEFORE_DAYS, MAX_OVERDUE_REMINDERS, MAX_REPEAT_DAYS, OVERDUE_MODES, OVERDUE_NEVER,
    OVERDUE_REPEAT, ReminderPlan,
)
from app.models.work_order import WorkOrder
from datetime import date, timedelta

from app.utils import (
    validate_csrf, admin_required, super_admin_required, parse_date, parse_int, utcnow,
    allow_large_upload, local_day_start_utc,
)
from app.navigation import carried_list_args, empty_page, page_number, paginate_list
from app.search import (SearchTooSlow, compile_pattern, like_clause, regex_filter,
                        too_slow_message)
from app.sorting import SortKey, apply_sort, chosen_sort, rank
from app import mail
from app import reminders
from app import maintenance
from app import security
from app import settings as app_settings
from app import updates
from app.passwords import password_problems
from app.services import (
    UserInUse, auto_archive_closed_work_orders, delete_user as remove_user,
    user_delete_blockers,
)


def _other_active_admins(user_id):
    """Active admins of either kind besides `user_id`."""
    return User.query.filter(
        User.role.in_(ADMIN_ROLES), User.is_active.is_(True), User.id != user_id
    ).count()


def _other_active_super_admins(user_id):
    return User.query.filter(
        User.role == ROLE_SUPER_ADMIN, User.is_active.is_(True), User.id != user_id
    ).count()


def _refuse_if_outranked(user, back=None):
    """A redirect when the signed-in admin may not touch `user`, else None.

    An admin cannot edit, deactivate or issue tokens for a super admin: each is
    a way into that account — set its password, or hold a token that acts as
    it — and so into Maintenance, which is what the role exists to keep them
    out of. The controls are hidden too; this is what makes hiding them true.
    """
    if not current_user.outranks(user):
        return None
    flash('Only a super admin can change a super admin account.', 'error')
    return redirect(back or url_for('admin.users', **carried_list_args(request.args)))


def _read_role(fallback):
    """The posted role, or `fallback` for one that does not exist. A real role
    above the signed-in user's own is returned as is, for the caller to refuse:
    quietly substituting another would save something they did not ask for."""
    role = request.form.get('role', fallback)
    return role if role in ROLES else fallback


USER_ROLES = ROLES
USER_STATUSES = ('active', 'inactive')


def _user_regex_texts(user):
    return (user.username, user.display_name, user.email)


def _user_label():
    """User.label in SQL: the display name, or the username when there is none.
    NULLIF as well as COALESCE, so an empty display name falls back the way
    the property's `or` does."""
    return func.lower(func.coalesce(func.nullif(User.display_name, ''), User.username))


# Sortable headings; see app/sorting.py.
USER_SORTS = {
    'name':       SortKey(_user_label),
    'email':      SortKey(lambda: func.lower(User.email)),
    'role':       SortKey(lambda: rank(User.role, ROLES)),          # super admins first
    'status':     SortKey(lambda: User.is_active, 'desc'),          # active first
    'last_login': SortKey(lambda: User.last_login, 'desc'),         # most recent first
}
# By what the list shows — ordering by username looks arbitrary once display
# names differ from it.
USER_DEFAULT_ORDER = (_user_label(), User.id)


def _filtered_user_page(args):
    """One page of the user list, and any problem worth reporting.

    The search looks at the username, the display name and the email — "name"
    means both names, since the list shows the display name and people sign in
    with the username.

    The login range takes local calendar dates, the way the sign-in log does:
    `last_login` is stored UTC, so each bound is converted at the edge with
    local_day_start_utc() rather than compared directly, which would be wrong
    by the UTC offset. The "to" date is inclusive — up to the start of the next
    local day. Anyone who has never signed in has no `last_login`, so a range
    leaves them out; that is the answer to "who signed in between these dates".
    """
    search = args.get('q', '').strip()
    use_regex = bool(args.get('regex'))
    role = args.get('role', '')
    status = args.get('status', '')
    date_from = parse_date(args.get('from', '').strip())
    date_to = parse_date(args.get('to', '').strip())

    query = User.query
    if role in USER_ROLES:
        query = query.filter(User.role == role)
    if status == 'active':
        query = query.filter(User.is_active.is_(True))
    elif status == 'inactive':
        query = query.filter(User.is_active.is_(False))
    if date_from:
        query = query.filter(User.last_login >= local_day_start_utc(date_from))
    if date_to:
        query = query.filter(
            User.last_login < local_day_start_utc(date_to + timedelta(days=1)))

    pattern = None
    if search and use_regex:
        pattern, regex_error = compile_pattern(search)
        if regex_error:
            return empty_page(page_number(args)), ('invalid', regex_error)
    elif search:
        query = query.filter(like_clause(search, User.username, User.display_name,
                                         User.email))

    query = apply_sort(query, chosen_sort(args, USER_SORTS), USER_SORTS, USER_DEFAULT_ORDER)
    rows = query.all()
    if pattern is not None:
        try:
            rows = regex_filter(pattern, rows, _user_regex_texts)
        except SearchTooSlow:
            return empty_page(page_number(args)), ('slow', None)
    return paginate_list(rows, page_number(args)), None


@bp.route('/users')
@login_required
@admin_required
def users():
    page, problem = _filtered_user_page(request.args)
    if problem:
        kind, detail_text = problem
        if kind == 'slow':
            flash(too_slow_message().capitalize(), 'error')
        else:
            flash(f'That is not a valid regular expression: {detail_text}', 'error')

    role = request.args.get('role', '')
    status = request.args.get('status', '')
    return render_template(
        'admin/users.html', users=page.items, page=page,
        sorting=chosen_sort(request.args, USER_SORTS),
        search=request.args.get('q', '').strip(),
        use_regex=bool(request.args.get('regex')),
        roles=USER_ROLES, selected_role=role if role in USER_ROLES else '',
        statuses=USER_STATUSES, selected_status=status if status in USER_STATUSES else '',
        date_from=request.args.get('from', '').strip(),
        date_to=request.args.get('to', '').strip(),
        any_records=bool(page.items) or User.query.first() is not None,
    )


@bp.route('/users/new', methods=['GET', 'POST'])
@login_required
@admin_required
def create_user():
    if request.method == 'POST':
        validate_csrf()
        username = request.form.get('username', '').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        role = _read_role(ROLE_USER)

        errors = []
        if role not in current_user.assignable_roles:
            errors.append('Only a super admin can make another super admin.')
        if not username:
            errors.append('Username is required.')
        if '@' not in email:
            errors.append('A valid email address is required.')
        errors.extend(password_problems(password))
        if username and User.query.filter_by(username=username).first():
            errors.append('Username already taken.')
        if email and User.query.filter_by(email=email).first():
            errors.append('Email already in use.')

        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('admin/user_form.html', user=None)

        user = User(username=username, email=email, role=role,
                    display_name=request.form.get('display_name', '').strip() or None)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        flash('User created.', 'success')
        return redirect(url_for('admin.users', **carried_list_args(request.args)))

    return render_template('admin/user_form.html', user=None)


def _user_form(user):
    """The edit page, with what it needs to offer Delete or explain why not."""
    return render_template('admin/user_form.html', user=user,
                           delete_blockers=user_delete_blockers(user))


@bp.route('/users/<int:id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_user(id):
    user = db.get_or_404(User, id)
    refused = _refuse_if_outranked(user)
    if refused:
        return refused
    if request.method == 'POST':
        validate_csrf()
        email = request.form.get('email', '').strip()
        role = _read_role(user.role)
        new_password = request.form.get('new_password', '')

        # Their own role included: an admin cannot promote themselves.
        if role != user.role and role not in current_user.assignable_roles:
            flash('Only a super admin can make another super admin.', 'error')
            return _user_form(user)

        if '@' not in email:
            flash('A valid email address is required.', 'error')
            return _user_form(user)

        existing = User.query.filter_by(email=email).first()
        if existing and existing.id != id:
            flash('Email already in use.', 'error')
            return _user_form(user)

        # Losing the last super admin would leave Maintenance — and with it
        # backups and restore — reachable only from a shell.
        if (user.is_super_admin and role != ROLE_SUPER_ADMIN
                and _other_active_super_admins(id) == 0):
            flash('This is the only super admin; make someone else a super admin first.',
                  'error')
            return _user_form(user)

        # Losing the last admin would leave user management unreachable.
        if user.is_admin and role not in ADMIN_ROLES and _other_active_admins(id) == 0:
            flash('This is the only administrator; assign another admin first.', 'error')
            return _user_form(user)

        # Blank means "leave it alone"; anything else must meet the policy.
        if new_password:
            problems = password_problems(new_password)
            if problems:
                for problem in problems:
                    flash(f'Password: {problem.lower()}.', 'error')
                return _user_form(user)

        user.email = email
        user.role = role
        # Blank clears it, which puts the username back on screen.
        user.display_name = request.form.get('display_name', '').strip() or None
        if new_password:
            user.set_password(new_password)

        db.session.commit()
        flash('User updated.', 'success')
        return redirect(url_for('admin.users', **carried_list_args(request.args)))

    return _user_form(user)


@bp.route('/users/<int:id>/api-token', methods=['POST'])
@login_required
@admin_required
def issue_api_token(id):
    """Create a named token. The plaintext is shown once and never stored."""
    validate_csrf()
    user = db.get_or_404(User, id)
    refused = _refuse_if_outranked(user)
    if refused:
        return refused

    name = request.form.get('token_name', '').strip()
    if not name:
        flash('Give the token a name so you can tell your integrations apart.', 'error')
        return redirect(url_for('admin.edit_user', id=id))

    token, plaintext = ApiToken.issue(user, name)
    db.session.commit()
    # Handed to the template separately from any prose, so it can be copied on
    # its own rather than selected out of a sentence.
    flash(plaintext, 'token')
    flash(f"Token '{token.name}' created for {user.username}.", 'success')
    return redirect(url_for('admin.edit_user', id=id))


@bp.route('/users/<int:id>/api-token/<int:token_id>/revoke', methods=['POST'])
@login_required
@admin_required
def revoke_api_token(id, token_id):
    validate_csrf()
    user = db.get_or_404(User, id)
    refused = _refuse_if_outranked(user)
    if refused:
        return refused
    token = db.session.get(ApiToken, token_id)
    if token is None or token.user_id != user.id:
        flash('That token could not be found.', 'error')
        return redirect(url_for('admin.edit_user', id=id))

    name = token.name
    db.session.delete(token)
    db.session.commit()
    flash(f"Token '{name}' revoked. Anything using it will stop working immediately.",
          'success')
    return redirect(url_for('admin.edit_user', id=id))


@bp.route('/users/<int:id>/toggle', methods=['POST'])
@login_required
@admin_required
def toggle_user(id):
    validate_csrf()
    user = db.get_or_404(User, id)

    refused = _refuse_if_outranked(user)
    if refused:
        return refused
    if user.id == current_user.id:
        flash('You cannot deactivate your own account.', 'error')
        return redirect(url_for('admin.users', **carried_list_args(request.args)))
    if user.is_active and user.is_admin and _other_active_admins(id) == 0:
        flash('This is the only active administrator; assign another admin first.', 'error')
        return redirect(url_for('admin.users', **carried_list_args(request.args)))

    user.is_active = not user.is_active
    db.session.commit()
    state = 'activated' if user.is_active else 'deactivated'
    flash(f'User {state}.', 'success')
    return redirect(url_for('admin.users', **carried_list_args(request.args)))


@bp.route('/users/<int:id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_user(id):
    """Delete an account that has no history; anyone else is deactivated.

    No last-admin check is needed here, unlike demotion: you cannot delete
    yourself, and an admin cannot delete a super admin, so whoever is deleting
    is an active admin of at least the target's rank and remains one after.
    """
    validate_csrf()
    user = db.get_or_404(User, id)
    back = url_for('admin.edit_user', id=id, **carried_list_args(request.args))

    refused = _refuse_if_outranked(user)
    if refused:
        return refused
    if user.id == current_user.id:
        flash('You cannot delete your own account.', 'error')
        return redirect(back)

    username = user.username
    try:
        remove_user(user)
    except UserInUse as in_use:
        flash(f"'{username}' cannot be deleted: this account {', '.join(in_use.blockers)}. "
              'Deactivate it instead.', 'error')
        return redirect(back)

    flash(f"User '{username}' deleted.", 'success')
    return redirect(url_for('admin.users', **carried_list_args(request.args)))


# ── Maintenance ────────────────────────────────────────────────────────────

def _wants_async():
    """True when the maintenance page fetched this rather than navigating to it."""
    return request.headers.get('X-Requested-With') == 'fetch'


def _render_maintenance(scan=False):
    return render_template(
        'admin/maintenance.html',
        status=maintenance.system_status(),
        scheduler=maintenance.scheduler_status(),
        backups=maintenance.list_backups(),
        scan=maintenance.scan_storage() if scan else None,
        failures=security.recent_failures(),
        failure_count=security.count_failures(),
        now=utcnow(),
        update=updates.check(),
    )


def _maintenance_result(scan=False):
    """Re-render in place for a fetch; redirect as usual for a plain form post.

    The server stays the only thing that renders this page — the browser just
    swaps in the new markup, so there is no duplicate rendering logic in JS.
    """
    if _wants_async():
        return _render_maintenance(scan=scan)
    return redirect(url_for('admin.maintenance_page', **({'scan': 1} if scan else {})))


@bp.route('/preferences', methods=['GET', 'POST'])
@login_required
@admin_required
def preferences_page():
    """How the application behaves for the people using it — work orders and
    PMs. Admins. Server performance and security live in Settings instead.

    Saves only its own fields. The two pages share one settings table, and an
    unticked checkbox is simply absent from a form, so a handler that wrote
    every preference would switch off whatever the other page owns.
    """
    if request.method == 'POST':
        validate_csrf()

        archive_on = bool(request.form.get('auto_archive_enabled'))
        days = parse_int(request.form.get('auto_archive_days'), minimum=0)
        # A field that was not submitted at all means "not offered", not
        # "left blank": rejecting its absence would make the whole page
        # unsaveable for any form that does not carry it, taking every
        # unrelated preference down with one field.
        raw_grace = request.form.get('default_grace_days')
        grace = parse_int(raw_grace, minimum=0)
        reminders_on = bool(request.form.get('reminders_enabled'))
        raw_hour = request.form.get('reminder_send_hour')
        send_hour = parse_int(raw_hour, minimum=0)
        unassigned = request.form.get('reminder_unassigned')
        raw_default = request.form.get('reminder_default_plan')
        default_plan = (db.session.get(ReminderPlan, parse_int(raw_default) or 0)
                        if raw_default is not None else None)

        # Everything is checked before anything is written. Staging a value and
        # then bailing out leaves it pending in the session, where it reads back
        # as though it had been saved — and might be committed by whatever runs
        # next.
        errors = []
        if archive_on and days is None:
            errors.append('Enter how many days a closed work order should wait '
                          'before archiving, or switch auto-archiving off.')
        if raw_grace is not None and grace is None:
            errors.append('Enter a default overdue grace of 0 days or more.')
        if raw_hour is not None and (send_hour is None or send_hour > 23):
            errors.append('Choose the hour reminders are sent.')
        if unassigned is not None and unassigned not in reminders.UNASSIGNED_RULES:
            errors.append('Choose who hears about unassigned work.')
        if raw_default is not None and default_plan is None:
            errors.append('That reminder plan no longer exists; choose another default.')
        if errors:
            for message in errors:
                flash(message, 'error')
            return _render_preferences()

        for key in ('allow_archived_deletion', 'pm_stall_on_open',
                    'pm_cancel_restarts_clock'):
            app_settings.set_value(key, bool(request.form.get(key)), current_user.id)
        app_settings.set_value('auto_archive_enabled', archive_on, current_user.id)
        if days is not None:
            app_settings.set_value('auto_archive_days', days, current_user.id)
        if grace is not None:
            app_settings.set_value('default_grace_days', grace, current_user.id)

        # Switching reminders on stamps today: everything that fell due before
        # it counts as already notified, so turning them on for an instance
        # with forty overdue jobs does not send forty reminders. Only on the
        # transition — re-saving with them on must not move the date.
        if reminders_on and not app_settings.get('reminders_enabled'):
            app_settings.set_value('reminders_enabled_on', date.today().isoformat(),
                                   current_user.id)
        app_settings.set_value('reminders_enabled', reminders_on, current_user.id)
        if send_hour is not None:
            app_settings.set_value('reminder_send_hour', send_hour, current_user.id)
        if unassigned is not None:
            app_settings.set_value('reminder_unassigned', unassigned, current_user.id)
        if default_plan is not None:
            _make_default(default_plan)

        db.session.commit()
        flash('Preferences saved.', 'success')
        return redirect(url_for('admin.preferences_page'))

    return _render_preferences()


def _render_preferences():
    return render_template(
        'admin/preferences.html', settings=app_settings.all_settings(),
        reminder_plans=ReminderPlan.ordered(), default_plan=ReminderPlan.default(),
        unassigned_rules=reminders.UNASSIGNED_RULES,
        email_ready=mail.MailConfig.from_settings().is_configured,
    )


def _make_default(plan):
    """Exactly one default: setting it here unsets it everywhere else."""
    for other in ReminderPlan.query.filter(ReminderPlan.is_default.is_(True),
                                           ReminderPlan.id != plan.id):
        other.is_default = False
    plan.is_default = True


@bp.route('/preferences/reminders/run', methods=['POST'])
@login_required
@admin_required
def send_reminders_now():
    """Send whatever is due now rather than waiting for the hourly check —
    so a plan can be tried and seen to work. Ignores the send hour, nothing else."""
    validate_csrf()
    if not app_settings.get('reminders_enabled'):
        flash('Reminders are switched off.', 'error')
    elif not mail.MailConfig.from_settings().is_configured:
        flash('Email is not set up, so no reminders can be sent.', 'error')
    else:
        sent = reminders.send_due_reminders(any_hour=True)
        if sent:
            flash(f"Sent {sent} reminder{'' if sent == 1 else 's'}.", 'success')
        else:
            flash('Nothing was due. Each reminder is sent once, and anything due '
                  'before reminders were switched on counts as already sent.', 'info')
    return redirect(url_for('admin.preferences_page') + '#reminders')


@bp.route('/preferences/auto-archive/run', methods=['POST'])
@login_required
@admin_required
def run_auto_archive_now():
    """Run the auto-archive pass immediately, rather than waiting for the hour.

    Mostly so the setting can be tried out and seen to work — a rule whose
    effect you cannot observe until some time tonight is hard to trust.
    """
    validate_csrf()
    if app_settings.auto_archive_after_days() is None:
        flash('Auto-archiving is switched off.', 'error')
        return redirect(url_for('admin.preferences_page'))

    count = auto_archive_closed_work_orders()
    if count:
        flash(f'Archived {count} work order(s).', 'success')
    else:
        flash('Nothing was old enough to archive.', 'info')
    return redirect(url_for('admin.preferences_page'))


# ── Reminder plans ────────────────────────────────────────────────────────
#
# Admins, like the rest of Preferences: when work reminds is how the application
# behaves, not what the server reaches out to. Off is fixed and the default
# cannot be deleted; see models/reminder.py.

def _plan_usage(plan):
    """How many records name this plan, for the list and the delete warning."""
    return (WorkOrder.query.filter_by(reminder_plan_id=plan.id).count(),
            PM.query.filter_by(reminder_plan_id=plan.id).count())


def _read_plan_form(plan=None):
    """The plan form's fields, validated. Returns (values, errors)."""
    form = request.form
    name = form.get('name', '').strip()
    raw_before = form.get('before_days', '').strip()
    overdue = form.get('overdue', OVERDUE_NEVER)
    raw_every = form.get('repeat_days', '').strip()
    raw_most = form.get('max_overdue', '').strip()

    errors = []
    if not name:
        errors.append('Give the plan a name.')
    elif len(name) > 60:
        errors.append('Keep the name to 60 characters.')
    else:
        clash = ReminderPlan.query.filter(func.lower(ReminderPlan.name) == name.lower())
        if plan is not None:
            clash = clash.filter(ReminderPlan.id != plan.id)
        if clash.first():
            errors.append(f"There is already a plan called '{name}'.")

    before = None
    if raw_before:
        before = parse_int(raw_before, minimum=0)
        if before is None or before > MAX_BEFORE_DAYS:
            errors.append(f'Days before must be between 0 and {MAX_BEFORE_DAYS}, '
                          'or blank for no heads-up.')
    if overdue not in OVERDUE_MODES:
        errors.append('Choose what happens when the work is overdue.')

    every = most = None
    if overdue == OVERDUE_REPEAT:
        every = parse_int(raw_every, minimum=1)
        if every is None or every > MAX_REPEAT_DAYS:
            errors.append(f'Repeat every 1 to {MAX_REPEAT_DAYS} days.')
        if raw_most:
            most = parse_int(raw_most, minimum=1)
            if most is None or most > MAX_OVERDUE_REMINDERS:
                errors.append(f'Stop after 1 to {MAX_OVERDUE_REMINDERS} reminders, '
                              'or leave it blank to keep going until the work is closed.')

    if not errors and raw_before == '' and overdue == OVERDUE_NEVER:
        errors.append('That plan would never send anything. Use Off for that.')

    return dict(name=name, before_days=before, overdue=overdue,
                repeat_days=every, max_overdue=most), errors


@bp.route('/reminder-plans')
@login_required
@admin_required
def reminder_plans():
    plans = ReminderPlan.ordered()
    return render_template('admin/reminder_plans.html', plans=plans,
                           usage={plan.id: _plan_usage(plan) for plan in plans})


@bp.route('/reminder-plans/new', methods=['GET', 'POST'])
@login_required
@admin_required
def create_reminder_plan():
    if request.method == 'POST':
        validate_csrf()
        values, errors = _read_plan_form()
        if errors:
            for message in errors:
                flash(message, 'error')
            return render_template('admin/reminder_plan_form.html', plan=None,
                                   overdue_modes=OVERDUE_MODES)
        last = db.session.query(func.max(ReminderPlan.position)).scalar() or 0
        db.session.add(ReminderPlan(position=last + 1, **values))
        db.session.commit()
        flash(f"Reminder plan '{values['name']}' created.", 'success')
        return redirect(url_for('admin.reminder_plans'))
    return render_template('admin/reminder_plan_form.html', plan=None,
                           overdue_modes=OVERDUE_MODES)


def _refuse_if_off(plan):
    if not plan.is_off:
        return None
    flash('Off is built in and always sends nothing, so it cannot be changed or deleted.',
          'error')
    return redirect(url_for('admin.reminder_plans'))


@bp.route('/reminder-plans/<int:id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_reminder_plan(id):
    plan = db.get_or_404(ReminderPlan, id)
    refused = _refuse_if_off(plan)
    if refused:
        return refused
    if request.method == 'POST':
        validate_csrf()
        values, errors = _read_plan_form(plan)
        if errors:
            for message in errors:
                flash(message, 'error')
            return render_template('admin/reminder_plan_form.html', plan=plan,
                                   overdue_modes=OVERDUE_MODES, usage=_plan_usage(plan))
        for key, value in values.items():
            setattr(plan, key, value)
        db.session.commit()
        flash(f"Reminder plan '{plan.name}' saved.", 'success')
        return redirect(url_for('admin.reminder_plans'))
    return render_template('admin/reminder_plan_form.html', plan=plan,
                           overdue_modes=OVERDUE_MODES, usage=_plan_usage(plan))


@bp.route('/reminder-plans/<int:id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_reminder_plan(id):
    """Records that named the plan go back to the default (ON DELETE SET NULL)."""
    validate_csrf()
    plan = db.get_or_404(ReminderPlan, id)
    refused = _refuse_if_off(plan)
    if refused:
        return refused
    if plan.is_default:
        flash(f"'{plan.name}' is the default. Make another plan the default in "
              'Preferences first.', 'error')
        return redirect(url_for('admin.edit_reminder_plan', id=id))
    name = plan.name
    db.session.delete(plan)
    db.session.commit()
    flash(f"Reminder plan '{name}' deleted. Anything that used it now follows the default.",
          'success')
    return redirect(url_for('admin.reminder_plans'))


def _read_smtp_form(errors):
    """The SMTP card's fields, validated. Appends to `errors`; returns the
    values to store, or None for the password when it should be left alone."""
    form = request.form
    host = form.get('smtp_host', '').strip()
    port = parse_int(form.get('smtp_port'), minimum=1)
    security = form.get('smtp_security', mail.SECURITY_STARTTLS)
    username = form.get('smtp_username', '').strip()
    from_address = form.get('smtp_from_address', '').strip()
    from_name = form.get('smtp_from_name', '').strip()
    instance_url = form.get('instance_url', '').strip().rstrip('/')

    if instance_url and not _looks_like_site(instance_url):
        errors.append('The instance address should look like https://cmms.example.com.')
    if host and (any(c.isspace() for c in host) or len(host) > 255):
        errors.append('The SMTP server should be a name like smtp.example.com, with no spaces.')
    if security not in mail.SECURITY_MODES:
        errors.append('Choose how the SMTP connection is secured.')
    # Required only once a server is named: a blank host means email is off,
    # and someone switching it off should not have to fill in the rest first.
    if host:
        if port is None or port > 65535:
            errors.append('Enter an SMTP port between 1 and 65535.')
        if not _looks_like_address(from_address):
            errors.append('Enter the address email should come from, like cmms@example.com.')
    elif from_address and not _looks_like_address(from_address):
        errors.append('The "From" address does not look like an email address.')
    if '\r' in from_name or '\n' in from_name or len(from_name) > 100:
        errors.append('The "From" name must be a single line of up to 100 characters.')

    # Blank keeps the saved password: it is never sent back to the page, so an
    # empty box is the normal state, not a request to clear it. No username
    # means no login at all, so the password goes with it.
    password = form.get('smtp_password', '')
    if not username:
        password = ''
    elif not password:
        password = None

    return {
        'smtp_host': host,
        'smtp_port': port if port is not None else app_settings.get('smtp_port'),
        'smtp_security': security,
        'smtp_username': username,
        'smtp_password': password,
        'smtp_from_address': from_address,
        'smtp_from_name': from_name,
        'smtp_verify_tls': bool(form.get('smtp_verify_tls')),
        # Not posted by a form that does not carry it, so None leaves it alone.
        'instance_url': instance_url if 'instance_url' in form else None,
    }


def _looks_like_site(value):
    """An http(s) address with a host — what every emailed link is built on."""
    parts = urlsplit(value)
    return (parts.scheme in ('http', 'https') and bool(parts.hostname)
            and len(value) <= 255 and not any(c.isspace() for c in value))


def _looks_like_address(value):
    """Enough to catch a typo, not an RFC 5322 parser: one @, something either
    side, nothing that could split a header."""
    local, at, domain = value.partition('@')
    return bool(at and local and '.' in domain and not any(c.isspace() for c in value))


@bp.route('/settings', methods=['GET', 'POST'])
@login_required
@super_admin_required
def settings_page():
    """Server performance and security — the attachment size limit and the
    update check. Super admins.

    The line between this and Preferences: anything that bears on what the
    server accepts, what it reaches out to, or how hard it can be made to work
    belongs here; how work orders and PMs behave belongs in Preferences.
    Deliberately separate from Maintenance too, which is about keeping the
    instance running — backups, storage, the database, the scheduler.

    Saves only its own fields, for the reason preferences_page() gives.
    """
    if request.method == 'POST':
        validate_csrf()

        limit_on = bool(request.form.get('upload_limit_enabled'))
        limit = parse_int(request.form.get('max_upload_mb'), minimum=1)

        # A setting the environment governs renders disabled, so the browser
        # does not submit it — absent here means "not yours to set", not "left
        # blank". Validating it anyway made the page impossible to save while
        # MAX_UPLOAD_MB was set, and took every unrelated setting on it down
        # with the one field.
        limit_locked = app_settings.env_override('max_upload_mb') is not None

        errors = []
        if limit_on and limit is None and not limit_locked:
            errors.append('Enter a maximum attachment size of at least 1 MB, '
                          'or switch the limit off.')
        smtp = _read_smtp_form(errors)
        send_test = bool(request.form.get('send_test'))
        test_to = request.form.get('test_to', '').strip()
        if send_test and not _looks_like_address(test_to):
            errors.append('Enter the address to send the test email to.')
        # Everything is checked before anything is written; see preferences_page.
        if errors:
            for message in errors:
                flash(message, 'error')
            return render_template('admin/settings.html',
                                   settings=app_settings.all_settings(),
                                   mail_security=mail.SECURITY_MODES,
                                   mail_timeout=mail.SEND_TIMEOUT)

        app_settings.set_value('upload_limit_enabled', limit_on, current_user.id)
        app_settings.set_value('update_check_enabled',
                               bool(request.form.get('update_check_enabled')),
                               current_user.id)
        # Not written while locked: a stored value would sit there looking
        # authoritative and take effect the day the variable is removed.
        if limit is not None and not limit_locked:
            app_settings.set_value('max_upload_mb', limit, current_user.id)
        for key, value in smtp.items():
            if value is not None:
                app_settings.set_value(key, value, current_user.id)

        db.session.commit()
        flash('Settings saved.', 'success')

        # After saving, so the test proves exactly what notifications will use.
        if send_test:
            try:
                mail.send_test_email(test_to, sent_by=current_user.label)
            except mail.MailError as failure:
                flash(f'The test email was not sent. {failure}', 'error')
            else:
                flash(f'Test email sent to {test_to}. If it does not arrive, '
                      'check the spam folder.', 'success')
        return redirect(url_for('admin.settings_page'))

    return render_template('admin/settings.html',
                           settings=app_settings.all_settings(),
                           mail_security=mail.SECURITY_MODES,
                                   mail_timeout=mail.SEND_TIMEOUT)


@bp.route('/maintenance')
@login_required
@super_admin_required
def maintenance_page():
    return _render_maintenance(scan=bool(request.args.get('scan')))


@bp.route('/maintenance/backup', methods=['POST'])
@login_required
@super_admin_required
def create_backup():
    validate_csrf()
    try:
        result = maintenance.create_backup()
    except Exception:
        current_app.logger.exception('Backup failed')
        flash('Backup failed. Check the application log for details.', 'error')
        return _maintenance_result()

    flash(f"Backup {result['name']} created "
          f"({result['size'] // 1024} KB in {result['seconds']}s).", 'success')

    # Check it against the rules that govern restoring, now rather than on the
    # day it is needed. A guard that quietly rejects this instance's own backups
    # would be worse than having no guard, and this is the only way to find out.
    blockers = maintenance.restore_blockers(result['name'])
    for blocker in blockers:
        current_app.logger.warning('Backup %s would be refused on restore: %s',
                                   result['name'], blocker)
        flash(f'Warning — this backup could not be restored as things stand: '
              f'{blocker}', 'error')

    keep = parse_int(request.form.get('keep'), minimum=1)
    if keep:
        pruned = maintenance.prune_backups(keep)
        if pruned:
            flash(f"Removed {pruned} older backup{'' if pruned == 1 else 's'}.", 'info')
    return _maintenance_result()


@bp.route('/maintenance/backup/<path:name>/download')
@login_required
@super_admin_required
def download_backup(name):
    # Validated rather than joined blindly: this path comes from the URL.
    if not maintenance.is_backup_name(name):
        abort(404)
    path = os.path.join(maintenance.backup_dir(), name)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=name)


@bp.route('/maintenance/backup/<path:name>/delete', methods=['POST'])
@login_required
@super_admin_required
def delete_backup(name):
    validate_csrf()
    if maintenance.delete_backup(name):
        flash(f'Backup {name} deleted.', 'success')
    else:
        flash('That backup could not be found.', 'error')
    return _maintenance_result()


def _perform_restore(source_path, label):
    """Shared by both restore entry points. Returns a redirect."""
    from app.maintenance import RestoreError

    try:
        summary = maintenance.restore_backup(source_path)
    except RestoreError as error:
        flash(f'Restore refused: {error}', 'error')
        return _maintenance_result()
    except Exception as error:
        current_app.logger.exception('Restore failed')
        flash(f'The restore failed part-way: {error.__class__.__name__}: {error}. '
              'A safety copy of the previous state is in the backups list.', 'error')
        return _maintenance_result()

    # Session cookies carry a user id, and the restored database may map that id
    # to a different account, so every existing session has to stop being valid.
    # logout_user() also drops the separate remember-me cookie, which the
    # session cookie's own expiry would not touch.
    rotated = maintenance.rotate_secret_key()
    logout_user()
    session.clear()

    # Flashes are stored in the session, so they are added after it is cleared,
    # not before. The response cookie is signed with the new key.
    counts = summary.get('counts', {})
    detail = ', '.join(f'{value} {name}' for name, value in counts.items())
    flash(f'Restored from {label}: {detail}.', 'success')
    if summary.get('safety_copy'):
        flash(f"The previous state was saved as {summary['safety_copy']} in case this "
              'was a mistake.', 'info')
    elif summary.get('safety_error'):
        flash('The previous state could not be archived first '
              f"({summary['safety_error']}), so this restore cannot be undone.",
              'error')
    if rotated:
        flash('Everyone has been signed out; please sign in again.', 'info')
    else:
        flash('SECRET_KEY is set in the environment, so existing sessions remain '
              'valid. Change it and restart if that matters to you.', 'error')

    return redirect(url_for('auth.login'))


@bp.route('/maintenance/restore', methods=['POST'])
@login_required
@super_admin_required
def restore_backup():
    """Restore over the live instance. Destroys whatever is there now."""
    allow_large_upload()   # before any request.form access, which parses the body
    validate_csrf()

    if not request.form.get('confirm'):
        flash('Tick the confirmation box: restoring replaces all current data.', 'error')
        return _maintenance_result()

    name = request.form.get('name', '').strip()
    upload = request.files.get('archive')

    if name:
        if not maintenance.is_backup_name(name):
            flash('That backup could not be found.', 'error')
            return _maintenance_result()
        source = os.path.join(maintenance.backup_dir(), name)
        if not os.path.isfile(source):
            flash('That backup could not be found.', 'error')
            return _maintenance_result()
        return _perform_restore(source, name)

    if upload and upload.filename:
        with tempfile.TemporaryDirectory() as scratch:
            staged = os.path.join(scratch, 'uploaded-backup.tar.gz')
            upload.save(staged)
            return _perform_restore(staged, upload.filename)

    flash('Choose a backup to restore, or upload one.', 'error')
    return _maintenance_result()


@bp.route('/maintenance/clean-storage', methods=['POST'])
@login_required
@super_admin_required
def clean_storage():
    validate_csrf()
    removed = maintenance.clean_storage()
    if removed['rows'] or removed['files'] or removed['thumbnails']:
        flash(
            f"Removed {removed['rows']} attachment record(s), {removed['files']} orphaned "
            f"file(s) and {removed['thumbnails']} stale thumbnail(s), "
            f"freeing {removed['bytes'] // 1024} KB.", 'success')
    else:
        flash('Nothing to clean up.', 'info')
    return _maintenance_result(scan=True)


@bp.route('/maintenance/clear-thumbnails', methods=['POST'])
@login_required
@super_admin_required
def clear_thumbnails():
    validate_csrf()
    result = maintenance.clear_thumbnail_cache()
    flash(f"Cleared {result['removed']} thumbnail(s), freeing {result['bytes'] // 1024} KB. "
          "They rebuild automatically when next viewed.", 'success')
    return _maintenance_result()


@bp.route('/maintenance/check-database', methods=['POST'])
@login_required
@super_admin_required
def check_database():
    validate_csrf()
    result = maintenance.check_database()
    if result['ok']:
        flash('Database integrity check passed.', 'success')
    else:
        flash(f"Integrity check reported problems: {'; '.join(result['integrity'])} "
              f"({result['foreign_key_violations']} foreign key violation(s)).", 'error')
    return _maintenance_result()


@bp.route('/maintenance/vacuum', methods=['POST'])
@login_required
@super_admin_required
def vacuum_database():
    validate_csrf()
    result = maintenance.vacuum_database()
    flash(f"Database rebuilt. Reclaimed {result['reclaimed'] // 1024} KB "
          f"({result['before'] // 1024} KB to {result['after'] // 1024} KB).", 'success')
    return _maintenance_result()


@bp.route('/maintenance/checkpoint', methods=['POST'])
@login_required
@super_admin_required
def checkpoint_wal():
    validate_csrf()
    result = maintenance.checkpoint_wal()
    flash(f"Write-ahead log folded in ({result['checkpointed']} pages).", 'success')
    return _maintenance_result()


@bp.route('/sign-in-attempts')
@login_required
@super_admin_required
def sign_in_attempts():
    """The full attempt log, paginated, so the maintenance page stays usable."""
    outcome = request.args.get('outcome', 'failed')
    if outcome not in security.OUTCOMES:
        outcome = 'failed'
    ip = request.args.get('ip', '').strip()
    # Local calendar dates; attempt_page converts them to the UTC the column
    # holds. parse_date returns None on junk rather than raising.
    date_from = parse_date(request.args.get('from', '').strip())
    date_to = parse_date(request.args.get('to', '').strip())
    page = parse_int(request.args.get('page'), minimum=1) or 1
    sorting = chosen_sort(request.args, security.ATTEMPT_SORTS)

    return render_template(
        'admin/sign_in_attempts.html',
        attempts=security.attempt_page(page=page, outcome=outcome, ip=ip,
                                       date_from=date_from, date_to=date_to,
                                       sorting=sorting),
        sorting=sorting,
        outcome=outcome, outcomes=security.OUTCOMES,
        ip=ip,
        date_from=request.args.get('from', '').strip(),
        date_to=request.args.get('to', '').strip(),
        failure_count=security.count_failures(),
    )


@bp.route('/maintenance/check-updates', methods=['POST'])
@login_required
@super_admin_required
def check_updates():
    """Ask now rather than waiting for the cache to lapse."""
    validate_csrf()
    result = updates.check(force=True)
    if not result['enabled']:
        flash('Update checking is switched off in Settings.', 'error')
    elif result['error']:
        flash(f"Could not reach GitHub: {result['error']}", 'error')
    elif result['state'] == 'behind':
        flash(f"Version {result['latest']} is available.", 'info')
    else:
        flash('This is the latest release.', 'success')
    return _maintenance_result()


@bp.route('/maintenance/clear-lockouts', methods=['POST'])
@login_required
@super_admin_required
def clear_lockouts():
    """Release every lockout. The escape hatch for locking yourself out."""
    validate_csrf()
    removed = security.clear_lockouts()
    flash(f'Cleared {removed} failed attempt(s); any lockouts are lifted.', 'success')
    return _maintenance_result()


@bp.route('/maintenance/run-pm-check', methods=['POST'])
@login_required
@super_admin_required
def run_pm_check_now():
    validate_csrf()
    from flask import current_app
    from app.scheduler import run_pm_check

    generated = run_pm_check(current_app._get_current_object())
    if generated:
        flash(f"PM check generated {generated} work order(s).", 'success')
    else:
        flash('PM check ran; nothing was due.', 'info')
    return _maintenance_result()
