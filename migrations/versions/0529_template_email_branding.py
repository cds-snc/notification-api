"""Add nullable service defaults and versioned template email branding.

Revision ID: 0529_template_email_branding
Revises: 0528_sched_notifs_created_by
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0529_template_email_branding"
down_revision = "0528_sched_notifs_created_by"


def upgrade():
    for table in ("services", "services_history", "templates", "templates_history"):
        service = table.startswith("services")
        header = "default_header_type" if service else "header_type"
        branding = "default_header_email_branding_id" if service else "header_email_branding_id"
        values = "'gc_en', 'gc_fr', 'custom'" if service else "'gc_en', 'gc_fr', 'custom', 'none', 'inherit'"
        op.add_column(table, sa.Column(header, sa.String(7), nullable=True))
        op.add_column(table, sa.Column(branding, postgresql.UUID(as_uuid=True), nullable=True))
        op.create_foreign_key(f"{table}_{branding}_fkey", table, "email_branding", [branding], ["id"])
        op.create_check_constraint(f"{table}_header_type_check", table, f"{header} IN ({values})")
        op.create_check_constraint(
            f"{table}_header_branding_check",
            table,
            f"({header} = 'custom' AND {branding} IS NOT NULL) OR "
            f"(({header} IS NULL OR {header} != 'custom') AND {branding} IS NULL)",
        )
        if not service:
            op.add_column(table, sa.Column("footer_type", sa.String(8), nullable=True))
            op.create_check_constraint(f"{table}_footer_type_check", table, "footer_type IN ('wordmark', 'none')")


def downgrade():
    for table in ("templates_history", "templates", "services_history", "services"):
        service = table.startswith("services")
        header = "default_header_type" if service else "header_type"
        branding = "default_header_email_branding_id" if service else "header_email_branding_id"
        if not service:
            op.drop_constraint(f"{table}_footer_type_check", table, type_="check")
            op.drop_column(table, "footer_type")
        op.drop_constraint(f"{table}_header_branding_check", table, type_="check")
        op.drop_constraint(f"{table}_header_type_check", table, type_="check")
        op.drop_constraint(f"{table}_{branding}_fkey", table, type_="foreignkey")
        op.drop_column(table, branding)
        op.drop_column(table, header)
