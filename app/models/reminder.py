"""Reminder plans, and the record of every reminder sent.

A plan is a named rule for *when* a work order reminds anyone: an optional
heads-up some days before it is due, and what happens once it is overdue —
nothing, one reminder, or a reminder every few days, optionally stopping after
so many. Admins keep a handful of them in Preferences; each work order and PM
picks one, or follows the default. Who gets told is a separate question,
answered per person, so a plan never names anybody.

Presets rather than fields on every record: one dropdown per form, and a
sentence beneath it saying what will happen, is what keeps this from becoming a
page of knobs.
"""
from datetime import timedelta

from app.extensions import db
from app.utils import utcnow

OVERDUE_NEVER = 'never'
OVERDUE_ONCE = 'once'
OVERDUE_REPEAT = 'repeat'
OVERDUE_MODES = {
    OVERDUE_NEVER: "Don't remind",
    OVERDUE_ONCE: 'Remind once',
    OVERDUE_REPEAT: 'Remind repeatedly',
}

MAX_BEFORE_DAYS = 365
MAX_REPEAT_DAYS = 365
MAX_OVERDUE_REMINDERS = 100


def _days(n):
    return f"{n} day{'' if n == 1 else 's'}"


class ReminderPlan(db.Model):
    __tablename__ = 'reminder_plans'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False, unique=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    # Days before the due date for a heads-up. None means no heads-up; 0 means
    # on the due date itself.
    before_days = db.Column(db.Integer)
    overdue = db.Column(db.String(10), nullable=False, default=OVERDUE_NEVER)
    # OVERDUE_REPEAT only: the gap between overdue reminders, and how many to
    # send in all (the first included). No limit means until the work is closed.
    repeat_days = db.Column(db.Integer)
    max_overdue = db.Column(db.Integer)
    # Exactly one plan is the default; records with no plan of their own use it.
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    # The built-in "Off". Fixed, so that choosing Off on a record means off
    # whatever anyone later does to the plans: if it could be edited, someone
    # could give it reminders; if it could be deleted, every record set to Off
    # would fall back to the default and start reminding.
    is_off = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)

    @classmethod
    def ordered(cls):
        return cls.query.order_by(cls.position, cls.name).all()

    @classmethod
    def default(cls):
        return cls.query.filter_by(is_default=True).first()

    @property
    def sends_anything(self):
        return not self.is_off and (self.before_days is not None
                                    or self.overdue != OVERDUE_NEVER)

    @property
    def summary(self):
        """What the plan does, as a sentence — shown under every picker."""
        if not self.sends_anything:
            return 'Sends no reminders.'
        parts = []
        if self.before_days is not None:
            parts.append('A heads-up on the due date' if self.before_days == 0
                         else f'A heads-up {_days(self.before_days)} before it is due')
        if self.overdue == OVERDUE_ONCE:
            parts.append('one reminder when it becomes overdue')
        elif self.overdue == OVERDUE_REPEAT:
            every = 'every day' if self.repeat_days == 1 else f'every {_days(self.repeat_days)}'
            limit = (f', {self.max_overdue} in all' if self.max_overdue
                     else ' until it is closed')
            parts.append(f'a reminder when it becomes overdue, then {every}{limit}')
        sentence = '; '.join(parts)
        return sentence[0].upper() + sentence[1:] + '.'

    def __repr__(self):
        return f'<ReminderPlan {self.name}>'


def chosen_plan_id(raw):
    """A posted plan id, or None for "use default" — including for an id that
    names no plan, which a hand-edited form could send and which the foreign key
    would otherwise reject with an error page."""
    try:
        plan_id = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return plan_id if db.session.get(ReminderPlan, plan_id) is not None else None


KIND_DUE_SOON = 'due_soon'
KIND_OVERDUE = 'overdue'

STATUS_SENT = 'sent'
STATUS_FAILED = 'failed'

# How long a reminder that will not send keeps being retried, counted from its
# first attempt. A week rides out a mail server that is down over a long
# weekend or a holiday; retrying every hour, the old three attempts gave up
# after an outage of three.
RETRY_FOR = timedelta(days=7)


class ReminderDelivery(db.Model):
    """One reminder to one person over one channel, sent or attempted.

    What makes "once" mean once — across restarts, and whichever hour the
    scheduler happens to run — and what the work order page reads to say what
    was sent. A reminder is identified by the work order, its kind, the due date
    it was about and its place in the sequence: keyed on the due date, so moving
    a job to next month earns it a fresh heads-up rather than counting the old
    one.

    One row per reminder however often it is retried — hourly for a week would
    otherwise be up to 168 rows each. `created_at` is the first attempt, which
    the retry window runs from; `attempted_at` the latest.
    """
    __tablename__ = 'reminder_deliveries'

    id = db.Column(db.Integer, primary_key=True)
    work_order_id = db.Column(db.Integer, db.ForeignKey('work_orders.id', ondelete='CASCADE'),
                              nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)
    due_date = db.Column(db.Date, nullable=False)
    sequence = db.Column(db.Integer, nullable=False, default=0)
    # SET NULL, so deleting an account keeps the record that it was told; the
    # address says who.
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    address = db.Column(db.String(255), nullable=False)
    channel = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(10), nullable=False)
    error = db.Column(db.Text)
    attempts = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    attempted_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    user = db.relationship('User')

    @property
    def slot(self):
        return (self.work_order_id, self.kind, self.due_date, self.sequence)

    def gave_up(self, now=None):
        """Whether this failed for so long that it will not be tried again."""
        return (self.status == STATUS_FAILED
                and (now or utcnow()) - self.created_at >= RETRY_FOR)

    def __repr__(self):
        return f'<ReminderDelivery {self.kind} wo={self.work_order_id} {self.status}>'
