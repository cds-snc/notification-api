"""Store the FIP signature generator settings on email branding.

The existing ``text`` column holds the English text; this adds the French text,
symbol and language order so a generated logo can be edited later.

Revision ID: 0531_email_branding_fip_fields
Revises: 0530_add_email_branding_fip
Create Date: 2026-12-10

"""

import sqlalchemy as sa
from alembic import op

revision = "0531_email_branding_fip_fields"
down_revision = "0530_add_email_branding_fip"


def upgrade():
    op.add_column("email_branding", sa.Column("text_fr", sa.String(255), nullable=True))
    op.add_column("email_branding", sa.Column("fip_symbol", sa.String(11), nullable=True))
    op.add_column("email_branding", sa.Column("fip_lang_order", sa.String(2), nullable=True))
    op.create_check_constraint(
        "email_branding_fip_symbol",
        "email_branding",
        "fip_symbol IN ('flag', 'arms', 'arms-center')",
    )
    op.create_check_constraint(
        "email_branding_fip_lang_order",
        "email_branding",
        "fip_lang_order IN ('en', 'fr')",
    )


def downgrade():
    op.drop_constraint("email_branding_fip_lang_order", "email_branding", type_="check")
    op.drop_constraint("email_branding_fip_symbol", "email_branding", type_="check")
    op.drop_column("email_branding", "fip_lang_order")
    op.drop_column("email_branding", "fip_symbol")
    op.drop_column("email_branding", "text_fr")
