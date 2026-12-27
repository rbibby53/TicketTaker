"""sign-out from the provider

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-27 12:00:00

people.signed_out_at: when the sign-in provider last said this person signed out (back-channel logout).
"""
from alembic import op
import sqlalchemy as sa


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('people', sa.Column('signed_out_at', sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column('people', 'signed_out_at')
