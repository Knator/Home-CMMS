"""reminder retries

A reminder that will not send is now retried for a week rather than three
times, and in one row rather than a row per attempt — hourly for a week would
otherwise be up to 168 rows per reminder per person. `attempts` counts them and
`attempted_at` is the latest; `created_at` stays the first, which is what the
week runs from. Every existing row was a single attempt, so each gets 1 and its
own time.

attempted_at is added nullable, backfilled, then made NOT NULL, which rebuilds
the table. No column changes type, so the copy is an uncast INSERT ... SELECT
and the SQLite DATE gotcha described in CLAUDE.md does not arise.

Revision ID: b02e2157f30d
Revises: e4b8a1c6d2f7
Create Date: 2026-11-28 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'b02e2157f30d'
down_revision = 'e4b8a1c6d2f7'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('reminder_deliveries') as batch_op:
        batch_op.add_column(sa.Column('attempts', sa.Integer(), nullable=False,
                                      server_default='1'))
        batch_op.add_column(sa.Column('attempted_at', sa.DateTime(), nullable=True))
    op.execute('UPDATE reminder_deliveries SET attempted_at = created_at')
    with op.batch_alter_table('reminder_deliveries') as batch_op:
        batch_op.alter_column('attempted_at', existing_type=sa.DateTime(), nullable=False)


def downgrade():
    with op.batch_alter_table('reminder_deliveries') as batch_op:
        batch_op.drop_column('attempted_at')
        batch_op.drop_column('attempts')
