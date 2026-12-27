"""full name beside the preferred name

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-27 18:00:00

people.full_name: the sign-in provider's `name` claim, kept so someone shown by their nickname can still be found by
their full name. Filled in at each person's next sign-in.
"""
from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('people', sa.Column('full_name', sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column('people', 'full_name')
