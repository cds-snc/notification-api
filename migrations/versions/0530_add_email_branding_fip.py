"""Add the 'fip' branding type, used for logos built with the admin's FIP signature generator.

Revision ID: 0530_add_email_branding_fip
Revises: 0529_template_email_branding
Create Date: 2026-12-04

"""

from alembic import op

revision = "0530_add_email_branding_fip"
down_revision = "0529_template_email_branding"


def upgrade():
    op.execute("INSERT INTO branding_type (name) VALUES ('fip')")


def downgrade():
    op.execute("UPDATE email_branding SET brand_type = 'custom_logo' WHERE brand_type = 'fip'")
    op.execute("DELETE FROM branding_type WHERE name = 'fip'")
