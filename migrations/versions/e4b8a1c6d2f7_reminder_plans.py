"""reminder plans

Adds the reminder plans admins choose between, the record of every reminder
sent, and a plan on each work order and PM (NULL follows the default).

Four plans are seeded, written out here rather than imported from the app so
the migration means the same thing whenever it runs: Off (fixed, cannot be
edited or deleted), Gentle, Standard (the default) and Persistent. Existing
work orders and PMs follow the default. Reminders themselves stay switched off
until an admin turns them on in Preferences, and switching on counts everything
earlier as already notified — so upgrading sends nothing.

The plan columns are added with batch_alter_table, which rebuilds work_orders
and pms. No column changes type, so the copy is an uncast INSERT ... SELECT
and the SQLite DATE gotcha described in CLAUDE.md does not arise.

Revision ID: e4b8a1c6d2f7
Revises: c7a2e4f19b38
Create Date: 2026-10-23 12:00:00.000000

"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa


revision = 'e4b8a1c6d2f7'
down_revision = 'c7a2e4f19b38'
branch_labels = None
depends_on = None


PRESETS = [
    # name, position, before_days, overdue, repeat_days, max_overdue, default, off
    ('Off', 0, None, 'never', None, None, False, True),
    ('Gentle', 1, None, 'once', None, None, False, False),
    ('Standard', 2, 3, 'repeat', 3, 3, True, False),
    ('Persistent', 3, 7, 'repeat', 1, None, False, False),
]


def upgrade():
    plans = op.create_table(
        'reminder_plans',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=60), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('before_days', sa.Integer(), nullable=True),
        sa.Column('overdue', sa.String(length=10), nullable=False),
        sa.Column('repeat_days', sa.Integer(), nullable=True),
        sa.Column('max_overdue', sa.Integer(), nullable=True),
        sa.Column('is_default', sa.Boolean(), nullable=False),
        sa.Column('is_off', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('name'),
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    op.bulk_insert(plans, [
        {'name': name, 'position': position, 'before_days': before,
         'overdue': overdue, 'repeat_days': every, 'max_overdue': most,
         'is_default': default, 'is_off': off, 'created_at': now}
        for name, position, before, overdue, every, most, default, off in PRESETS
    ])

    op.create_table(
        'reminder_deliveries',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_order_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('due_date', sa.Date(), nullable=False),
        sa.Column('sequence', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('address', sa.String(length=255), nullable=False),
        sa.Column('channel', sa.String(length=20), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['work_order_id'], ['work_orders.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('reminder_deliveries') as batch_op:
        batch_op.create_index('ix_reminder_deliveries_work_order_id', ['work_order_id'])

    for table in ('work_orders', 'pms'):
        with op.batch_alter_table(table) as batch_op:
            batch_op.add_column(sa.Column('reminder_plan_id', sa.Integer(), nullable=True))
            batch_op.create_foreign_key(f'fk_{table}_reminder_plan_id', 'reminder_plans',
                                        ['reminder_plan_id'], ['id'], ondelete='SET NULL')


def downgrade():
    for table in ('pms', 'work_orders'):
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_constraint(f'fk_{table}_reminder_plan_id', type_='foreignkey')
            batch_op.drop_column('reminder_plan_id')
    with op.batch_alter_table('reminder_deliveries') as batch_op:
        batch_op.drop_index('ix_reminder_deliveries_work_order_id')
    op.drop_table('reminder_deliveries')
    op.drop_table('reminder_plans')
    op.execute("DELETE FROM settings WHERE key IN ('reminders_enabled', "
               "'reminders_enabled_on', 'reminder_send_hour', 'reminder_unassigned')")
