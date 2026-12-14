"""Drop invited_users.auth_type.

The column has been unused since 0531_invite_auth_type_nullable.

Revision ID: 0532_drop_invite_auth_type
Revises: 0531_invite_auth_type_nullable
"""

import sqlalchemy as sa
from alembic import op

revision = "0532_drop_invite_auth_type"
down_revision = "0531_invite_auth_type_nullable"


def upgrade():
    op.drop_index("ix_invited_users_auth_type", table_name="invited_users")
    op.drop_constraint("invited_users_auth_type_fkey", "invited_users", type_="foreignkey")
    op.drop_column("invited_users", "auth_type")


def downgrade():
    op.add_column("invited_users", sa.Column("auth_type", sa.String(), nullable=True))
    op.create_foreign_key("invited_users_auth_type_fkey", "invited_users", "auth_type", ["auth_type"], ["name"])
    op.create_index("ix_invited_users_auth_type", "invited_users", ["auth_type"], unique=False)
