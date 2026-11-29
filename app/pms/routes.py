from datetime import date

from flask import render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user

from app.pms import bp
from app import settings as app_settings
from app.extensions import db
from app.models.asset import Asset
from app.models.pm import PM
from app.models.job_plan import JobPlan
from app.models.reminder import ReminderPlan, chosen_plan_id
from app.reminders import effective_plan
from app.models.work_order import WorkOrder, WO_PRIORITIES
from app.models.attachment import Attachment
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.navigation import (carried_list_args, PAGE_SIZE, empty_page, neighbours,
                            page_number, paginate_list)
from app.search import (
    SearchTooSlow, compile_pattern, like_clause, regex_filter, too_slow_message,
)
from app.sorting import SortKey, apply_sort, chosen_sort

from app.scheduler import MAX_LEAD_DAYS
from app.services import generate_work_order_for_pm, selectable_assets, selectable_locations
from app.utils import (
    choice, validate_csrf, purge_entity_attachments, store_uploads, named_uploads,
    parse_date, parse_int,
)

ENTITY = 'pm'


def _form_options(pm=None):
    """Active assets and locations only, plus whatever this PM already points at."""
    return dict(
        assets=selectable_assets(include_id=pm.asset_id if pm else None),
        locations=selectable_locations(include_id=pm.location_id if pm else None),
        job_plans=JobPlan.query.order_by(JobPlan.name).all(),
        priorities=WO_PRIORITIES,
        reminder_plans=ReminderPlan.ordered(), default_reminder_plan=ReminderPlan.default(),
    )


def _read_form():
    """Pull and validate the PM fields shared by create and edit."""
    name = request.form.get('name', '').strip()
    interval = parse_int(request.form.get('interval_days', '').strip(), minimum=1)
    next_due = parse_date(request.form.get('next_due_date', '').strip())
    from_completion = bool(request.form.get('schedule_from_completion'))
    lead = parse_int(request.form.get('generate_lead_days', '').strip() or '0', minimum=0)
    grace = parse_int(request.form.get('overdue_grace_days', '').strip() or '0', minimum=0)
    priority = choice(request.form.get('wo_priority'), WO_PRIORITIES, 'medium')

    errors = []
    if not name:
        errors.append('Name is required.')
    if interval is None:
        errors.append('Interval must be a positive number of days.')
    if not next_due:
        errors.append('Next due date is required.')
    if lead is None or lead > MAX_LEAD_DAYS:
        errors.append(f'Generate-ahead days must be between 0 and {MAX_LEAD_DAYS}.')
    elif interval is not None and lead >= interval:
        # Otherwise the next occurrence would already be inside its own lead
        # window the moment it is scheduled, and generate again the next day.
        errors.append('Generate-ahead days must be less than the interval.')
    if grace is None or grace > MAX_LEAD_DAYS:
        errors.append(f'Overdue grace days must be between 0 and {MAX_LEAD_DAYS}.')
    return name, interval, next_due, from_completion, lead, grace, priority, errors


# Sortable headings; see app/sorting.py.
SORTS = {
    'name':           SortKey(lambda: func.lower(PM.name)),
    'asset':          SortKey(lambda: func.lower(Asset.name),
                              join=lambda q: q.outerjoin(Asset, PM.asset_id == Asset.id)),
    'interval':       SortKey(lambda: PM.interval_days),
    # False first: "Fixed interval" before "Last completion", as the labels read.
    'basis':          SortKey(lambda: PM.schedule_from_completion),
    'next_due':       SortKey(lambda: PM.next_due_date),                 # soonest first
    'last_generated': SortKey(lambda: PM.last_generated_date, 'desc'),   # most recent first
    'status':         SortKey(lambda: PM.is_active, 'desc'),             # active first
}
# Soonest due first: the list's normal order, and every sort's tiebreak.
DEFAULT_ORDER = (PM.next_due_date, PM.id)


def _pm_query(args):
    """The filtered query, and the regex pattern if one applies."""
    active_only = args.get('show', 'active') != 'all'
    search = args.get('q', '').strip()
    use_regex = bool(args.get('regex'))

    q = PM.query
    if active_only:
        q = q.filter_by(is_active=True)

    pattern = None
    if search and use_regex:
        pattern, regex_error = compile_pattern(search)
        if regex_error:
            return None, None, ('invalid', regex_error)
    elif search:
        q = q.filter(like_clause(search, PM.name, PM.notes))

    return apply_sort(q, chosen_sort(args, SORTS), SORTS, DEFAULT_ORDER), pattern, None


def _regex_texts(pm):
    return (pm.name, pm.notes)


def _eager(query):
    """The list shows each PM's asset and location, which was a query per row."""
    return query.options(joinedload(PM.asset), joinedload(PM.location))


def _filtered_page(args):
    query, pattern, problem = _pm_query(args)
    if problem:
        return empty_page(page_number(args)), problem

    page = page_number(args)
    if pattern is not None:
        try:
            rows = regex_filter(pattern, _eager(query).all(), _regex_texts)
        except SearchTooSlow:
            return empty_page(page), ('slow', None)
        return paginate_list(rows, page), None
    return _eager(query).paginate(page=page, per_page=PAGE_SIZE,
                                  error_out=False), None


def _sequence_ids(args):
    query, pattern, problem = _pm_query(args)
    if problem:
        return []
    if pattern is not None:
        try:
            return [pm.id for pm in regex_filter(pattern, query.all(), _regex_texts)]
        except SearchTooSlow:
            return []
    return [row[0] for row in query.with_entities(PM.id).all()]


@bp.route('/')
@login_required
def index():
    page, problem = _filtered_page(request.args)
    if problem:
        kind, detail_text = problem
        if kind == 'slow':
            flash(too_slow_message().capitalize(), 'error')
        else:
            flash(f'That is not a valid regular expression: {detail_text}', 'error')


    # Only when there is nothing to show: one cheap existence check tells the
    # empty state whether the list is genuinely empty or merely filtered.
    any_records = bool(page.items) or PM.query.first() is not None

    return render_template('pms/list.html', pms=page.items, page=page,
                           sorting=chosen_sort(request.args, SORTS),
                           today=date.today(),
                           active_only=request.args.get('show', 'active') != 'all',
                           search=request.args.get('q', '').strip(),
                           use_regex=bool(request.args.get('regex')), any_records=any_records)


@bp.route('/new', methods=['GET', 'POST'])
@login_required
def create():
    options = _form_options()

    if request.method == 'POST':
        validate_csrf()
        name, interval, next_due, from_completion, lead, grace, priority, errors = _read_form()
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('pms/form.html', pm=None, **options)

        pm = PM(
            name=name,
            asset_id=parse_int(request.form.get('asset_id')),
            location_id=parse_int(request.form.get('location_id')),
            job_plan_id=parse_int(request.form.get('job_plan_id')),
            interval_days=interval,
            next_due_date=next_due,
            schedule_from_completion=from_completion,
            generate_lead_days=lead,
            overdue_grace_days=grace,
            wo_priority=priority,
            reminder_plan_id=chosen_plan_id(request.form.get('reminder_plan_id')),
            is_active=True,
            notes=request.form.get('notes', '').strip() or None,
            created_by=current_user.id,
        )
        db.session.add(pm)
        db.session.commit()
        flash('PM schedule created.', 'success')
        # The create form posted to its own URL, so the list's filters
        # came with it; Back from the new record returns to that list.
        return redirect(url_for('pms.detail', id=pm.id,
                                **carried_list_args(request.args)))

    return render_template('pms/form.html', pm=None, **options)


@bp.route('/<int:id>')
@login_required
def detail(id):
    previous_id, next_id, position, total = neighbours(_sequence_ids(request.args), id)
    previous = db.session.get(PM, previous_id) if previous_id else None
    following = db.session.get(PM, next_id) if next_id else None
    pm = db.get_or_404(PM, id)
    generated_wos = pm.generated_work_orders.order_by(WorkOrder.created_at.desc()).limit(20).all()
    attachments = (
        Attachment.query
        .filter_by(entity_type=ENTITY, entity_id=id)
        .order_by(Attachment.uploaded_at.desc())
        .all()
    )
    # So the page can say why nothing is being generated, rather than
    # leaving an overdue PM looking broken.
    blocker = pm.blocking_work_order() if app_settings.get('pm_stall_on_open') else None
    return render_template('pms/detail.html', pm=pm, generated_wos=generated_wos,
                           previous_pm=previous, next_pm=following,
                           position=position, total=total,
                           stalled_by=blocker,
                           reminder_plan=effective_plan(pm),
                           attachments=attachments, today=date.today())


@bp.route('/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def edit(id):
    pm = db.get_or_404(PM, id)
    options = _form_options(pm)

    if request.method == 'POST':
        validate_csrf()
        name, interval, next_due, from_completion, lead, grace, priority, errors = _read_form()
        if errors:
            for e in errors:
                flash(e, 'error')
            return render_template('pms/form.html', pm=pm, **options)

        pm.name = name
        pm.asset_id = parse_int(request.form.get('asset_id'))
        pm.location_id = parse_int(request.form.get('location_id'))
        pm.job_plan_id = parse_int(request.form.get('job_plan_id'))
        pm.interval_days = interval
        pm.next_due_date = next_due
        pm.schedule_from_completion = from_completion
        pm.generate_lead_days = lead
        pm.overdue_grace_days = grace
        pm.wo_priority = priority
        if 'reminder_plan_id' in request.form:
            pm.reminder_plan_id = chosen_plan_id(request.form.get('reminder_plan_id'))
        pm.is_active = bool(request.form.get('is_active'))
        pm.notes = request.form.get('notes', '').strip() or None
        # Switching to a floating schedule re-anchors straight away, so the
        # change is visible rather than waiting for the next completion.
        pm.reschedule_from_completion()
        db.session.commit()
        flash('PM schedule updated.', 'success')
        # Back to the record with the list's filters still attached — the edit
        # form posted to its own URL, query string and all, so they are here.
        return redirect(url_for('pms.detail', id=id,
                                **carried_list_args(request.args)))

    return render_template('pms/form.html', pm=pm, **options)


@bp.route('/<int:id>/delete', methods=['POST'])
@login_required
def delete(id):
    validate_csrf()
    pm = db.get_or_404(PM, id)
    purge_entity_attachments(ENTITY, id)
    db.session.delete(pm)
    db.session.commit()
    flash('PM schedule deleted.', 'success')
    return redirect(url_for('pms.index', **carried_list_args(request.args)))


@bp.route('/<int:id>/generate', methods=['POST'])
@login_required
def generate_now(id):
    validate_csrf()
    pm = db.get_or_404(PM, id)
    if not pm.is_active:
        flash('This PM schedule is inactive. Activate it before generating a work order.', 'error')
        return redirect(url_for('pms.detail', id=id))

    # The stall setting holds back *automatic* generation. This button is an
    # explicit instruction from an administrator who can see the open work order
    # on this very page, so it proceeds — refusing would make the button a lie —
    # but it says what it noticed.
    blocker = pm.blocking_work_order() if app_settings.get('pm_stall_on_open') else None

    wo = generate_work_order_for_pm(
        pm,
        created_by=current_user.id,
        description=f"Manually generated from PM schedule: {pm.name}",
    )
    flash(f'Work order {wo.wo_number} generated.', 'success')
    if blocker is not None:
        flash(f'Note: {blocker.wo_number} was already open for this PM. '
              'Automatic generation was waiting on it.', 'info')
    return redirect(url_for('pms.detail', id=id))


@bp.route('/<int:id>/toggle', methods=['POST'])
@login_required
def toggle_active(id):
    validate_csrf()
    pm = db.get_or_404(PM, id)
    pm.is_active = not pm.is_active
    db.session.commit()
    state = 'activated' if pm.is_active else 'deactivated'
    flash(f'PM schedule {state}.', 'success')
    return redirect(url_for('pms.detail', id=id))


@bp.route('/<int:id>/attachments', methods=['POST'])
@login_required
def upload_attachment(id):
    validate_csrf()
    db.get_or_404(PM, id)
    rows = named_uploads(request.files.getlist('file'),
                         request.form.get('display_name', '').strip() or None)
    if not rows:
        flash('No file selected.', 'error')
        return redirect(url_for('pms.detail', id=id))

    saved, errors = store_uploads(ENTITY, id, rows, current_user.id)
    for message in errors:
        flash(message, 'error')
    if saved:
        db.session.commit()
        count = len(saved)
        flash(f"{count} file{'' if count == 1 else 's'} uploaded.", 'success')
    return redirect(url_for('pms.detail', id=id))
