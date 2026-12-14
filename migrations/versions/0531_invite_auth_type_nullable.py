"""Make invited_users.auth_type nullable ahead of dropping it.

The column is no longer read or written by the app. Making it nullable without a
server default lets new invites be created without it while older pods are still
running, so it can be dropped in a follow-up migration.

Revision ID: 0531_invite_auth_type_nullable
Revises: 0530_backfill_email_branding
"""

import sqlalchemy as sa
from alembic import op

revision = "0531_invite_auth_type_nullable"
down_revision = "0530_backfill_email_branding"


def upgrade():
    op.alter_column("invited_users", "auth_type", existing_type=sa.String(), nullable=True, server_default=None)


def downgrade():
    op.execute("UPDATE invited_users SET auth_type = 'email_auth' WHERE auth_type IS NULL")
    op.alter_column("invited_users", "auth_type", existing_type=sa.String(), nullable=False, server_default="email_auth")
