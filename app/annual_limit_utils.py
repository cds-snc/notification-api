from datetime import datetime, timezone
from typing import Callable, Optional, Tuple
from uuid import UUID

from flask import current_app
from notifications_utils.clients.redis.annual_limit import (
    BILLABLE_UNITS_FIELDS,
    NOTIFICATION_FIELDS_V2,
    TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY,
    TOTAL_SMS_BILLABLE_UNITS_FISCAL_YEAR_TO_YESTERDAY,
    TOTAL_SMS_FISCAL_YEAR_TO_YESTERDAY,
)
from notifications_utils.decorators import requires_feature
from redis.exceptions import RedisError

from app import annual_limit_client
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


def _overlay_default_counts(existing: Optional[dict]) -> dict:
    defaults = {field: 0 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
    if existing:
        return {**defaults, **existing}
    return defaults


def _seed_data_with_lock(
    service_id: UUID,
    is_seeded_fn: Callable[[], bool],
    blocking_timeout: Optional[float] = None,
) -> Tuple[Optional[dict], bool]:
    """Acquire a per-service Redis seeding lock, re-check if already seeded, and seed once.

    Returns (data, did_seed):
      - (seeded_data, True) if this worker acquired the lock and ran seed_data_in_redis().
      - (None, False) if another worker holds the lock or already completed seeding.

    Raises:
      - RedisError if acquiring the seeding lock fails.
    """
    lock_ttl = current_app.config["ANNUAL_LIMIT_SEEDING_LOCK_TTL_SECONDS"]
    try:
        lock = annual_limit_client.acquire_seeding_lock(service_id, ttl=lock_ttl, blocking_timeout=blocking_timeout)
    except RedisError as e:
        current_app.logger.error(f"[alimit-error] Failed to acquire annual limit seeding lock for service {service_id}: {e}")
        raise

    if lock is None:
        current_app.logger.info(
            f"[alimit-debug] Service {service_id} seeding lock already held by another worker; skipping seed."
        )
        return (None, False)

    try:
        if is_seeded_fn():
            current_app.logger.info(
                f"[alimit-debug] Service {service_id} was already seeded before lock acquisition; skipping seed."
            )
            return (None, False)

        current_app.logger.info(f"[alimit-debug] Service {service_id} was not seeded; starting seed.")
        data = seed_data_in_redis(service_id)
        return (data, True)
    finally:
        try:
            annual_limit_client.release_seeding_lock(lock)
        except RedisError as e:
            current_app.logger.warning(
                f"[alimit-error] Failed to release annual limit seeding lock for service {service_id}: {e}"
            )


def _seed_or_fallback_for_v2(service_id: UUID, is_seeded_fn: Callable[[], bool]) -> Tuple[dict, bool]:
    """Run locked seeding for v2 callers, falling back to Redis counts or an inline seed if needed."""
    blocking_timeout = current_app.config["ANNUAL_LIMIT_SEEDING_LOCK_BLOCKING_TIMEOUT_SECONDS"]
    try:
        data, did_seed = _seed_data_with_lock(service_id, is_seeded_fn, blocking_timeout=blocking_timeout)
    except RedisError:
        return (_overlay_default_counts(None), False)

    if data is not None:
        return (data, did_seed)

    if annual_limit_client.has_fiscal_year_counts(service_id):
        existing = annual_limit_client.get_all_notification_counts(service_id)
        return (_overlay_default_counts(existing), False)

    # On the v2 annual-limit enforcement path, missing fiscal counts (e.g. after the 05:30 UTC
    # nightly wipe or a partial hash) would evaluate against zeros and let an over-limit service pass;
    # seed inline after the brief wait timed out.
    current_app.logger.warning(
        f"[alimit-debug] Service {service_id} missing fiscal year counts in Redis after waiting for seeding lock; seeding inline for v2."
    )
    return (seed_data_in_redis(service_id), True)


def _seed_or_fallback_for_v3(service_id: UUID, is_seeded_fn: Callable[[], bool]) -> Tuple[dict, bool]:
    """Run non-blocking locked seeding for v3 receipt callers, returning existing counts if skipped."""
    try:
        data, did_seed = _seed_data_with_lock(service_id, is_seeded_fn)
    except RedisError:
        return (_overlay_default_counts(None), False)

    if data is not None:
        return (data, did_seed)

    existing = annual_limit_client.get_all_notification_counts(service_id)
    # Return did_seed=False so receipt callers stay non-blocking; any drift during the
    # brief rollover seed window is bounded and reconciled by the nightly rollup.
    return (_overlay_default_counts(existing), False)


@requires_feature("REDIS_ENABLED")
def get_annual_limit_notifications_v2(service_id: UUID) -> dict:
    if not annual_limit_client.was_seeded_today(service_id):
        data, _ = _seed_or_fallback_for_v2(service_id, lambda: annual_limit_client.was_seeded_today(service_id))
        return data
    else:
        annual_data = annual_limit_client.get_all_notification_counts(service_id)
        if annual_limit_client.has_fiscal_year_counts(service_id):
            return annual_data
        else:
            data, did_seed = _seed_or_fallback_for_v2(
                service_id,
                lambda: annual_limit_client.has_fiscal_year_counts(service_id),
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
        return _seed_or_fallback_for_v3(service_id, lambda: annual_limit_client.was_seeded_today(service_id))
    else:
        annual_data = annual_limit_client.get_all_notification_counts(service_id)
        if annual_limit_client.has_fiscal_year_counts(service_id):
            current_app.logger.info(f"[alimit-debug] service {service_id} was seeded. annual_data: {annual_data}")
            return (annual_data, False)
        else:
            data, did_seed = _seed_or_fallback_for_v3(
                service_id,
                lambda: annual_limit_client.has_fiscal_year_counts(service_id),
            )
            if did_seed:
                current_app.logger.info(
                    f"[alimit-debug] Service {service_id} missing seed data. "
                    f"Original Data in redis: {annual_data}. "
                    f"New Data in redis: {data}."
                )
            return (data, did_seed)
