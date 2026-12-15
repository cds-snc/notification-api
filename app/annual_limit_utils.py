from datetime import datetime, timezone
from typing import Callable, Tuple
from uuid import UUID

from flask import current_app
from notifications_utils.clients.redis.annual_limit import (
    BILLABLE_UNITS_FIELDS,
    NOTIFICATION_FIELDS_V2,
    TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY,
    TOTAL_SMS_BILLABLE_UNITS_FISCAL_YEAR_TO_YESTERDAY,
    TOTAL_SMS_FISCAL_YEAR_TO_YESTERDAY,
    annual_limit_notifications_v2_key,
)
from notifications_utils.decorators import requires_feature

from app import annual_limit_client, statsd_client
from app.dao.fact_notification_status_dao import (
    fetch_billable_units_for_service_for_day,
    fetch_billable_units_totals_for_service_by_fiscal_year,
    fetch_notification_status_for_service_for_day,
    fetch_notification_status_totals_for_service_by_fiscal_year,
)
from app.models import EMAIL_TYPE, SMS_TYPE
from app.utils import (
    get_fiscal_year,
    prepare_billable_units_counts_for_seeding,
    prepare_notification_counts_for_seeding,
)


def seed_data_in_redis(service_id: UUID) -> dict:
    """
    Seed the annual limit notification counts for a service in redis.
    """
    today = datetime.now(timezone.utc)
    annual_data_sms = fetch_notification_status_totals_for_service_by_fiscal_year(
        service_id, get_fiscal_year(today), notification_type=SMS_TYPE
    )
    annual_data_email = fetch_notification_status_totals_for_service_by_fiscal_year(
        service_id, get_fiscal_year(today), notification_type=EMAIL_TYPE
    )
    data = prepare_notification_counts_for_seeding(
        fetch_notification_status_for_service_for_day(
            datetime.now(timezone.utc),
            service_id=service_id,
        )
    )
    data[TOTAL_SMS_FISCAL_YEAR_TO_YESTERDAY] = annual_data_sms
    data[TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY] = annual_data_email

    annual_billable_units_sms = fetch_billable_units_totals_for_service_by_fiscal_year(
        service_id, get_fiscal_year(today), notification_type=SMS_TYPE
    )
    billable_units_data = prepare_billable_units_counts_for_seeding(
        fetch_billable_units_for_service_for_day(
            datetime.now(timezone.utc),
            service_id=service_id,
        )
    )
    data[TOTAL_SMS_BILLABLE_UNITS_FISCAL_YEAR_TO_YESTERDAY] = annual_billable_units_sms
    data.update(billable_units_data)
    current_app.logger.info(
        f"[seed-debug] Service {service_id} - Seeded billable units data: annual={annual_billable_units_sms}, today={billable_units_data}"
    )

    # The below function will also set the SEEDED_AT key for notifications_v2 in redis
    # — but only when at least one count is non-zero. When all counts are zero it
    # short-circuits and never calls set_seeded_at(), which causes an infinite
    # re-seeding loop (every API call re-runs the expensive Postgres queries).
    annual_limit_client.seed_annual_limit_notifications(service_id, data)

    # Guard: if the mapping was all zeros, seed_annual_limit_notifications
    # skipped set_seeded_at(). Set it here so was_seeded_today() returns True
    # on subsequent calls and we don't re-query Postgres.
    if not data or all(v == 0 for v in data.values()):
        current_app.logger.info(
            f"Service {service_id} has zero notification counts — setting seeded_at to prevent re-seeding loop."
        )
        annual_limit_client.set_seeded_at(service_id)

    return data


def _get_existing_or_default_counts(service_id: UUID) -> dict:
    existing = annual_limit_client.get_all_notification_counts(service_id)
    if existing:
        return existing
    return {field: 0 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}


def _seed_data_with_lock(service_id: UUID, is_seeded_fn: Callable[[], bool]) -> Tuple[dict, bool]:
    """Acquire a per-service seeding lock, re-check if already seeded, and seed once.

    Returns (data, did_seed):
      - (seeded_data, True) if this worker acquired the lock and ran the seed.
      - (existing_or_default_data, False) if another worker already seeded or holds the lock.
    """
    lock_token = annual_limit_client.acquire_seeding_lock(service_id)
    if not lock_token:
        current_app.logger.info(
            f"[alimit-debug] Service {service_id} seeding lock already held by another worker; skipping seed."
        )
        statsd_client.incr("annual_limit.seed.lock_contention")
        return (_get_existing_or_default_counts(service_id), False)

    try:
        if is_seeded_fn():
            current_app.logger.info(
                f"[alimit-debug] Service {service_id} was already seeded before lock acquisition; skipping seed."
            )
            return (_get_existing_or_default_counts(service_id), False)

        statsd_client.incr("annual_limit.seed.started")
        data = seed_data_in_redis(service_id)
        return (data, True)
    finally:
        annual_limit_client.release_seeding_lock(service_id, lock_token)


@requires_feature("REDIS_ENABLED")
def get_annual_limit_notifications_v2(service_id: UUID) -> dict:
    if not annual_limit_client.was_seeded_today(service_id):
        data, _ = _seed_data_with_lock(service_id, lambda: annual_limit_client.was_seeded_today(service_id))
        return data
    else:
        annual_data = annual_limit_client.get_all_notification_counts(service_id)
        if TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY in annual_data:
            return annual_data
        else:
            data, did_seed = _seed_data_with_lock(
                service_id,
                lambda: TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY in annual_limit_client.get_all_notification_counts(service_id),
            )
            if did_seed:
                current_app.logger.info(
                    f"Service {service_id} missing seed data. "
                    f"Original Data in redis: {annual_data}. "
                    f"New Data in redis: {data}."
                )
            return data


@requires_feature("REDIS_ENABLED")
def get_annual_limit_notifications_v3(service_id: UUID) -> Tuple[dict, bool]:
    if not annual_limit_client.was_seeded_today(service_id):
        current_app.logger.info(f"[alimit-debug] Service {service_id} was not seeded.")
        return _seed_data_with_lock(service_id, lambda: annual_limit_client.was_seeded_today(service_id))
    else:
        annual_data = annual_limit_client.get_all_notification_counts(service_id)
        email_fiscal = annual_limit_client._redis_client.get_hash_field(
            annual_limit_notifications_v2_key(service_id), TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY
        )
        sms_fiscal = annual_limit_client._redis_client.get_hash_field(
            annual_limit_notifications_v2_key(service_id), TOTAL_SMS_FISCAL_YEAR_TO_YESTERDAY
        )

        current_app.logger.info(f"[alimit-debug] service_id: {service_id} email_fiscal: {email_fiscal}")
        if email_fiscal is not None and sms_fiscal is not None:
            current_app.logger.info(f"[alimit-debug] service {service_id} was seeded. annual_data: {annual_data}")
            return (annual_data, False)
        else:

            def _has_fiscal_fields() -> bool:
                return (
                    annual_limit_client._redis_client.get_hash_field(
                        annual_limit_notifications_v2_key(service_id), TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY
                    )
                    is not None
                    and annual_limit_client._redis_client.get_hash_field(
                        annual_limit_notifications_v2_key(service_id), TOTAL_SMS_FISCAL_YEAR_TO_YESTERDAY
                    )
                    is not None
                )

            data, did_seed = _seed_data_with_lock(service_id, _has_fiscal_fields)
            if did_seed:
                current_app.logger.info(
                    f"[alimit-debug] Service {service_id} missing seed data. "
                    f"Original Data in redis: {annual_data}. "
                    f"New Data in redis: {data}."
                )
            return (data, did_seed)
