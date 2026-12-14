"""Backfill service defaults and existing email-template branding.

Revision ID: 0530_backfill_email_branding
Revises: 0529_template_email_branding

Invalidate API template caches after this migration and before enabling the
template-email-branding feature flag.

Unbranded templates receive no header or footer, except the legacy
canada.ca-fr branding, which retains its French header and wordmark.
Templates created with the API's default no-branding header and wordmark footer
are corrected as well.
"""

from alembic import op

revision = "0530_backfill_email_branding"
down_revision = "0529_template_email_branding"


_CREATE_BACKFILL_PROCEDURE = """
CREATE OR REPLACE PROCEDURE backfill_email_branding()
LANGUAGE plpgsql
AS $$
DECLARE
    rows_selected integer;
    rows_updated integer;
    total_updated bigint;
    last_id uuid;
    last_version integer;
BEGIN
    last_id := NULL;
    total_updated := 0;
    LOOP
        WITH batch AS (
            SELECT s.id, seb.email_branding_id, s.default_branding_is_french
            FROM services s
            LEFT JOIN service_email_branding seb ON seb.service_id = s.id
            WHERE s.default_header_type IS NULL
              AND (last_id IS NULL OR s.id > last_id)
            ORDER BY s.id
            LIMIT 5000
        ),
        updated AS (
            UPDATE services s
            SET default_header_type = CASE
                    WHEN batch.email_branding_id IS NOT NULL THEN 'custom'
                    WHEN COALESCE(
                        batch.default_branding_is_french, false
                    ) THEN 'gc_fr'
                    ELSE 'gc_en'
                END,
                default_header_email_branding_id = batch.email_branding_id
            FROM batch
            WHERE s.id = batch.id
              AND s.default_header_type IS NULL
            RETURNING s.id
        )
        SELECT
            (SELECT COUNT(*) FROM batch),
            COUNT(*),
            (SELECT id FROM batch
             ORDER BY id DESC
             LIMIT 1)
        INTO rows_selected, rows_updated, last_id
        FROM updated;

        total_updated := total_updated + rows_updated;
        EXIT WHEN rows_selected = 0;
        COMMIT;
    END LOOP;
    RAISE NOTICE 'Backfilled % service rows', total_updated;

    last_id := NULL;
    last_version := NULL;
    total_updated := 0;
    LOOP
        WITH batch AS (
            SELECT sh.ctid AS row_id, sh.id, sh.version, seb.email_branding_id,
                   sh.default_branding_is_french
            FROM services_history sh
            LEFT JOIN service_email_branding seb
                ON seb.service_id = sh.id
            WHERE sh.default_header_type IS NULL
              AND (
                  last_id IS NULL
                  OR (sh.id, sh.version) > (last_id, last_version)
              )
            ORDER BY sh.id, sh.version
            LIMIT 5000
        ),
        updated AS (
            UPDATE services_history sh
            SET default_header_type = CASE
                    WHEN batch.email_branding_id IS NOT NULL THEN 'custom'
                    WHEN COALESCE(
                        batch.default_branding_is_french, false
                    ) THEN 'gc_fr'
                    ELSE 'gc_en'
                END,
                default_header_email_branding_id = batch.email_branding_id
            FROM batch
            WHERE sh.ctid = batch.row_id
              AND sh.default_header_type IS NULL
            RETURNING sh.id, sh.version
        )
        SELECT
            (SELECT COUNT(*) FROM batch),
            COUNT(*),
            (SELECT id FROM batch
             ORDER BY id DESC, version DESC
             LIMIT 1),
            (SELECT version FROM batch
             ORDER BY id DESC, version DESC
             LIMIT 1)
        INTO rows_selected, rows_updated, last_id, last_version
        FROM updated;

        total_updated := total_updated + rows_updated;
        EXIT WHEN rows_selected = 0;
        COMMIT;
    END LOOP;
    RAISE NOTICE 'Backfilled % service history rows', total_updated;

    last_id := NULL;
    total_updated := 0;
    LOOP
        WITH batch AS (
            SELECT
                t.ctid AS row_id, t.id,
                CASE
                    WHEN eb.brand_type = 'no_branding'
                      AND eb.name != 'canada.ca-fr' THEN 'none'
                    WHEN seb.email_branding_id IS NOT NULL THEN 'custom'
                    WHEN COALESCE(
                        s.default_branding_is_french, false
                    ) THEN 'gc_fr'
                    ELSE 'gc_en'
                END AS header_type,
                CASE
                    WHEN eb.brand_type = 'no_branding'
                      AND eb.name != 'canada.ca-fr' THEN NULL
                    ELSE seb.email_branding_id
                END AS header_email_branding_id,
                CASE
                    WHEN seb.email_branding_id IS NULL
                      OR eb.brand_type IN (
                          'fip_english', 'fip_french',
                          'both_english', 'both_french'
                      )
                      OR eb.name = 'canada.ca-fr'
                        THEN 'wordmark'
                    ELSE 'none'
                END AS footer_type,
                (
                    t.header_type = 'custom'
                    AND t.header_email_branding_id = seb.email_branding_id
                    AND eb.brand_type = 'no_branding'
                    AND eb.name != 'canada.ca-fr'
                    AND t.footer_type = 'wordmark'
                ) AS fix_no_branding_defaults
            FROM templates t
            JOIN services s ON s.id = t.service_id
            LEFT JOIN service_email_branding seb ON seb.service_id = s.id
            LEFT JOIN email_branding eb ON eb.id = seb.email_branding_id
            WHERE t.template_type = 'email'
              AND (
                  t.header_type IS NULL
                  OR t.footer_type IS NULL
                  OR (
                      t.header_type = 'custom'
                      AND t.header_email_branding_id = seb.email_branding_id
                      AND eb.brand_type = 'no_branding'
                      AND eb.name != 'canada.ca-fr'
                      AND t.footer_type = 'wordmark'
                  )
              )
              AND (last_id IS NULL OR t.id > last_id)
            ORDER BY t.id, t.version
            LIMIT 5000
        ),
        updated AS (
            UPDATE templates t
            SET header_type = CASE
                    WHEN batch.fix_no_branding_defaults THEN 'none'
                    ELSE COALESCE(t.header_type, batch.header_type)
                END,
                header_email_branding_id = CASE
                    WHEN batch.fix_no_branding_defaults THEN NULL
                    WHEN t.header_type IS NULL THEN COALESCE(
                        t.header_email_branding_id,
                        batch.header_email_branding_id
                    )
                    ELSE t.header_email_branding_id
                END,
                footer_type = CASE
                    WHEN batch.fix_no_branding_defaults THEN 'none'
                    ELSE COALESCE(t.footer_type, batch.footer_type)
                END
            FROM batch
            WHERE t.ctid = batch.row_id
              AND t.template_type = 'email'
              AND (
                  t.header_type IS NULL
                  OR t.footer_type IS NULL
                  OR batch.fix_no_branding_defaults
              )
            RETURNING t.id
        )
        SELECT
            (SELECT COUNT(*) FROM batch),
            COUNT(*),
            (SELECT id FROM batch
             ORDER BY id DESC
             LIMIT 1)
        INTO rows_selected, rows_updated, last_id
        FROM updated;

        total_updated := total_updated + rows_updated;
        EXIT WHEN rows_selected = 0;
        COMMIT;
    END LOOP;
    RAISE NOTICE 'Backfilled % template rows', total_updated;

    last_id := NULL;
    last_version := NULL;
    total_updated := 0;
    LOOP
        WITH batch AS (
            SELECT
                t.ctid AS row_id, t.id, t.version,
                CASE
                    WHEN eb.brand_type = 'no_branding'
                      AND eb.name != 'canada.ca-fr' THEN 'none'
                    WHEN seb.email_branding_id IS NOT NULL THEN 'custom'
                    WHEN COALESCE(
                        s.default_branding_is_french, false
                    ) THEN 'gc_fr'
                    ELSE 'gc_en'
                END AS header_type,
                CASE
                    WHEN eb.brand_type = 'no_branding'
                      AND eb.name != 'canada.ca-fr' THEN NULL
                    ELSE seb.email_branding_id
                END AS header_email_branding_id,
                CASE
                    WHEN seb.email_branding_id IS NULL
                      OR eb.brand_type IN (
                          'fip_english', 'fip_french',
                          'both_english', 'both_french'
                      )
                      OR eb.name = 'canada.ca-fr'
                        THEN 'wordmark'
                    ELSE 'none'
                END AS footer_type,
                (
                    t.header_type = 'custom'
                    AND t.header_email_branding_id = seb.email_branding_id
                    AND eb.brand_type = 'no_branding'
                    AND eb.name != 'canada.ca-fr'
                    AND t.footer_type = 'wordmark'
                ) AS fix_no_branding_defaults
            FROM templates_history t
            JOIN services s ON s.id = t.service_id
            LEFT JOIN service_email_branding seb ON seb.service_id = s.id
            LEFT JOIN email_branding eb ON eb.id = seb.email_branding_id
            WHERE t.template_type = 'email'
              AND (
                  t.header_type IS NULL
                  OR t.footer_type IS NULL
                  OR (
                      t.header_type = 'custom'
                      AND t.header_email_branding_id = seb.email_branding_id
                      AND eb.brand_type = 'no_branding'
                      AND eb.name != 'canada.ca-fr'
                      AND t.footer_type = 'wordmark'
                  )
              )
              AND (
                  last_id IS NULL
                  OR (t.id, t.version) > (last_id, last_version)
              )
            ORDER BY t.id, t.version
            LIMIT 5000
        ),
        updated AS (
            UPDATE templates_history t
            SET header_type = CASE
                    WHEN batch.fix_no_branding_defaults THEN 'none'
                    ELSE COALESCE(t.header_type, batch.header_type)
                END,
                header_email_branding_id = CASE
                    WHEN batch.fix_no_branding_defaults THEN NULL
                    WHEN t.header_type IS NULL THEN COALESCE(
                        t.header_email_branding_id,
                        batch.header_email_branding_id
                    )
                    ELSE t.header_email_branding_id
                END,
                footer_type = CASE
                    WHEN batch.fix_no_branding_defaults THEN 'none'
                    ELSE COALESCE(t.footer_type, batch.footer_type)
                END
            FROM batch
            WHERE t.ctid = batch.row_id
              AND t.template_type = 'email'
              AND (
                  t.header_type IS NULL
                  OR t.footer_type IS NULL
                  OR batch.fix_no_branding_defaults
              )
            RETURNING t.id, t.version
        )
        SELECT
            (SELECT COUNT(*) FROM batch),
            COUNT(*),
            (SELECT id FROM batch
             ORDER BY id DESC, version DESC
             LIMIT 1),
            (SELECT version FROM batch
             ORDER BY id DESC, version DESC
             LIMIT 1)
        INTO rows_selected, rows_updated, last_id, last_version
        FROM updated;

        total_updated := total_updated + rows_updated;
        EXIT WHEN rows_selected = 0;
        COMMIT;
    END LOOP;
    RAISE NOTICE 'Backfilled % template history rows', total_updated;
END;
$$
"""


def upgrade():
    # The procedure commits batches, so it must run outside Alembic's
    # transaction.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        connection.exec_driver_sql(
            _CREATE_BACKFILL_PROCEDURE,
            execution_options={"no_parameters": True},
        )
        connection.exec_driver_sql("CALL backfill_email_branding()")
        connection.exec_driver_sql("DROP PROCEDURE backfill_email_branding()")


def downgrade():
    # Backfilled values cannot be distinguished from explicit selections.
    pass
