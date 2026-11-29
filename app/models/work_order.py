from datetime import date, timedelta

from sqlalchemy import String, and_, cast, func, literal
from sqlalchemy.orm import validates

from app.utils import to_local, utcnow
from app.extensions import db

WO_STATUSES = ['open', 'in_progress', 'on_hold', 'completed', 'cancelled']

# How far ahead "going overdue soon" looks — the dashboard card and the work
# order list's Due filter both read this, so the two cannot drift.
OVERDUE_SOON_DAYS = 7

# The work order list's Due filter: '' (any) / overdue now / going overdue
# within OVERDUE_SOON_DAYS.
DUE_FILTERS = ('', 'overdue', 'soon')
WO_PRIORITIES = ['low', 'medium', 'high', 'critical']
WO_TYPES = ['planned', 'unplanned']

STATUS_COLORS = {
    'open': 'status-open',
    'in_progress': 'status-in-progress',
    'on_hold': 'status-on-hold',
    'completed': 'status-completed',
    'cancelled': 'status-cancelled',
}

PRIORITY_COLORS = {
    'low': 'priority-low',
    'medium': 'priority-medium',
    'high': 'priority-high',
    'critical': 'priority-critical',
}


class WorkOrder(db.Model):
    __tablename__ = 'work_orders'

    id = db.Column(db.Integer, primary_key=True)
    wo_number = db.Column(db.String(20), unique=True, nullable=False)
    title = db.Column(db.String(200), nullable=False)
    wo_type = db.Column(db.String(20), nullable=False, default='unplanned')
    status = db.Column(db.String(20), nullable=False, default='open')
    priority = db.Column(db.String(20), nullable=False, default='medium')
    asset_id = db.Column(db.Integer, db.ForeignKey('assets.id'), nullable=True)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=True)
    job_plan_id = db.Column(db.Integer, db.ForeignKey('job_plans.id'), nullable=True)
    pm_id = db.Column(db.Integer, db.ForeignKey('pms.id'), nullable=True)
    assigned_to = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    due_date = db.Column(db.Date, nullable=True)
    # Days past the due date before this counts as overdue. Copied from the PM
    # when the work order is generated from one.
    overdue_grace_days = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    completed_date = db.Column(db.Date, nullable=True)
    description = db.Column(db.Text)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'))

    # Set when the work order is archived. The foreign keys above are kept, so
    # the asset is still reachable and still protected from deletion — but
    # everything this record *displays* comes from the snapshot, so renaming an
    # asset or a location later cannot rewrite history. Same reasoning as
    # WorkOrderItem being a copy rather than a live view of the job plan.
    # When the status last changed — Maximo's statusdate. Needed because a
    # cancelled work order otherwise carries no date at all: completed_date is
    # only set on completion, and updated_at moves whenever anything is edited,
    # so adding a note would reset an auto-archive clock built on it.
    status_changed_at = db.Column(db.DateTime)
    archived_at = db.Column(db.DateTime)
    archived_snapshot = db.Column(db.JSON)
    # Which reminder plan applies; NULL follows the default. Copied from the PM
    # when generated from one. SET NULL, so deleting a plan returns its work
    # orders to the default rather than leaving them pointing at nothing.
    reminder_plan_id = db.Column(db.Integer, db.ForeignKey('reminder_plans.id',
                                                           ondelete='SET NULL'))

    @validates('status')
    def _stamp_status_change(self, _key, value):
        """Stamp every status change, wherever it is made.

        A validator rather than a line in each route: status is set from the
        create and edit forms, the API, the PM generator and the tests, and one
        of those would eventually be missed.
        """
        if value != self.status:
            self.status_changed_at = utcnow()
        return value

    items = db.relationship(
        'WorkOrderItem', backref='work_order', lazy='dynamic',
        cascade='all, delete-orphan', order_by='WorkOrderItem.sequence',
    )
    assignee = db.relationship('User', foreign_keys=[assigned_to], backref='assigned_work_orders')
    reminder_plan = db.relationship('ReminderPlan')
    creator = db.relationship('User', foreign_keys=[created_by], backref='created_work_orders')

    @staticmethod
    def generate_wo_number():
        """Next WO-YYYY-NNNNN for the current year.

        This is a read-then-write, so two concurrent creates can pick the same
        number. The unique constraint catches that; create_work_order() in
        app/services.py retries. Do not insert a work order without it.
        """
        year = date.today().year
        prefix = f"WO-{year}-"
        last = (
            WorkOrder.query
            .filter(WorkOrder.wo_number.like(f"{prefix}%"))
            .order_by(WorkOrder.wo_number.desc())
            .first()
        )
        seq = 1
        if last:
            try:
                seq = int(last.wo_number.rsplit('-', 1)[-1]) + 1
            except ValueError:
                seq = 1
        return f"{prefix}{seq:05d}"

    @property
    def materials(self):
        from app.models.mixins import ITEM_MATERIAL
        return self.items.filter_by(kind=ITEM_MATERIAL).all()

    @property
    def tools(self):
        from app.models.mixins import ITEM_TOOL
        return self.items.filter_by(kind=ITEM_TOOL).all()

    # ── overdue, as SQL ─────────────────────────────────────────────────────
    #
    # The same rule as `overdue_from` / `is_overdue` below, expressed so a query
    # can filter and count by it. Both exist because the dashboard counts and the
    # work order list filters by it, and those have to agree with each other and
    # with the red rows — the dashboard once counted only open and in-progress
    # work while every row on the list counted on hold too, so clicking a card
    # showed a different number of rows than the card said.
    #
    # Grace is per record, which is why this is not a plain date comparison:
    # SQLite's date() adds each row's own grace to its own due date.

    UNFINISHED_EXCLUDES = ('completed', 'cancelled')

    @classmethod
    def _last_day_of_grace(cls):
        """SQL for due_date + grace: the final day before it goes overdue.

        Comparable with an ISO date string, which is how SQLite stores and
        returns dates."""
        offset = literal('+').concat(
            cast(func.coalesce(cls.overdue_grace_days, 0), String)).concat(' days')
        return func.date(cls.due_date, offset)

    @classmethod
    def overdue_clause(cls, today):
        """Overdue now — `is_overdue`, in SQL."""
        return and_(
            cls.due_date.isnot(None),
            cls.status.notin_(cls.UNFINISHED_EXCLUDES),
            cls._last_day_of_grace() < today.isoformat(),
        )

    @classmethod
    def overdue_soon_clause(cls, today, days=OVERDUE_SOON_DAYS):
        """Not overdue yet, but will be within `days`.

        `overdue_from` falls on one of the next `days` days: tomorrow at the
        earliest, since anything going overdue today already is. In terms of the
        last day of grace that is today through today + days - 1."""
        last = cls._last_day_of_grace()
        return and_(
            cls.due_date.isnot(None),
            cls.status.notin_(cls.UNFINISHED_EXCLUDES),
            last >= today.isoformat(),
            last <= (today + timedelta(days=days - 1)).isoformat(),
        )

    @property
    def overdue_from(self):
        """First day this work order counts as overdue, or None if never."""
        if self.due_date is None:
            return None
        return self.due_date + timedelta(days=(self.overdue_grace_days or 0) + 1)

    def is_overdue_soon(self, today=None, days=OVERDUE_SOON_DAYS):
        """`overdue_soon_clause`, for one record already in hand."""
        today = today or date.today()
        return (
            self.overdue_from is not None and
            self.status not in self.UNFINISHED_EXCLUDES and
            today < self.overdue_from <= today + timedelta(days=days)
        )

    @property
    def is_overdue(self):
        return (
            self.overdue_from is not None and
            self.status not in self.UNFINISHED_EXCLUDES and
            date.today() >= self.overdue_from
        )

    @property
    def closed_on(self):
        """The local calendar date this work order stopped being live.

        completed_date first: it is the date the work was actually done, is
        user-editable, and is what someone means by "completed on". Cancelled
        work has no such field, so it falls back to when the status changed.
        """
        if self.completed_date:
            return self.completed_date
        if self.status_changed_at:
            # Stored UTC, compared against a local calendar date like every
            # other Date in the schema.
            return to_local(self.status_changed_at).date()
        return None

    @property
    def is_archived(self):
        """Archiving is a flag, not a status — the Maximo history flag, not a
        sixth value in the status list.

        Keeping them separate is what preserves the outcome: an archived work
        order still says whether it was completed or cancelled, which a status
        of 'archived' would have overwritten. archived_at is the flag and the
        timestamp at once, so there is one source of truth rather than a boolean
        that can disagree with a date.
        """
        return self.archived_at is not None

    # Work that is finished with, one way or the other. An open or on-hold work
    # order still has changes coming, so archiving it would freeze a record
    # mid-flight.
    ARCHIVABLE_FROM = ('completed', 'cancelled')

    @property
    def can_be_archived(self):
        return self.status in self.ARCHIVABLE_FROM

    def snapshot_value(self, key, default=None):
        """A frozen display value, or None when this is not archived."""
        return (self.archived_snapshot or {}).get(key, default)

    @property
    def status_class(self):
        return STATUS_COLORS.get(self.status, '')

    @property
    def priority_class(self):
        return PRIORITY_COLORS.get(self.priority, '')

    def __repr__(self):
        return f'<WorkOrder {self.wo_number}>'
