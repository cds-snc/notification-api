from datetime import date, datetime, timedelta, timezone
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
from redis.exceptions import RedisError

from app import annual_limit_client, notify_celery, redis_store
from app.config import QueueNames
from app.dao.fact_notification_status_dao import (
    fetch_daily_notification_counts_and_billable_units_for_service,
    fetch_fiscal_year_totals_for_service,
)
from app.utils import (
    get_fiscal_year,
    prepare_daily_counts_for_seeding,
)
from celery.exceptions import SoftTimeLimitExceeded

LAST_NIGHTLY_ROLLUP_KEY = "annual-limit:last-nightly-rollup"


def record_nightly_rollup_completed(rollup_date: date) -> None:
    """Record the date for which the nightly ft_notification_status rollup has completed.

    Only advances the marker monotonically so a delayed or backfill run never regresses it.
    """
    existing = _get_last_nightly_rollup_date()
    if existing is not None:
        try:
            if rollup_date <= date.fromisoformat(existing):
                return
        except ValueError:
            current_app.logger.warning(
                f"[alimit-error] Invalid nightly rollup marker {existing!r}; overwriting with {rollup_date.isoformat()}."
            )
    redis_store.set(LAST_NIGHTLY_ROLLUP_KEY, rollup_date.strftime("%Y-%m-%d"))


def _get_last_nightly_rollup_date() -> Optional[str]:
    try:
        raw = redis_store.get(LAST_NIGHTLY_ROLLUP_KEY)
    except RedisError as e:
        current_app.logger.warning(f"[alimit-debug] Failed to read {LAST_NIGHTLY_ROLLUP_KEY}: {e}")
        return None
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def _is_service_seeded_for_current_period(service_id: UUID) -> bool:
    """Check whether a service has been seeded since the last nightly rollup.

    Aligning invalidation with the nightly rollup (05:30 UTC / 00:30 EST) avoids re-seeding
    every service at 00:00 UTC before ft_notification_status has been updated with yesterday's
    totals. Falls back to was_seeded_today() if no nightly rollup marker is present or if the
    marker is stale (older than yesterday). Also forces a re-seed across the April 1 fiscal-year
    rollover so last year's fiscal totals are never enforced in the new fiscal year.
    """
    last_rollup = _get_last_nightly_rollup_date()
    if last_rollup is None:
        return annual_limit_client.was_seeded_today(service_id)

    today_utc = datetime.now(timezone.utc).date()
    try:
        last_rollup_date = date.fromisoformat(last_rollup)
    except ValueError:
        current_app.logger.warning(
            f"[alimit-error] Invalid nightly rollup marker {last_rollup!r} for service {service_id}; falling back to was_seeded_today."
        )
        return annual_limit_client.was_seeded_today(service_id)

    if last_rollup_date < today_utc - timedelta(days=1):
        current_app.logger.warning(
            f"[alimit-error] Nightly rollup marker {last_rollup} is stale for service {service_id}; falling back to was_seeded_today."
        )
        return annual_limit_client.was_seeded_today(service_id)

    seeded_at = annual_limit_client.get_seeded_at(service_id)
    if not seeded_at:
        return False

    try:
        seeded_at_date = date.fromisoformat(seeded_at)
    except ValueError:
        return False

    if get_fiscal_year(seeded_at_date) != get_fiscal_year(today_utc):
        return False

    return seeded_at_date >= last_rollup_date


def seed_data_in_redis(service_id: UUID) -> dict:
    """
    Seed the annual limit notification counts for a service in redis.
    """
    today = datetime.now(timezone.utc)
    fiscal_totals = fetch_fiscal_year_totals_for_service(service_id, get_fiscal_year(today))
    data = prepare_daily_counts_for_seeding(
        fetch_daily_notification_counts_and_billable_units_for_service(today, service_id=service_id)
    )
    data[TOTAL_SMS_FISCAL_YEAR_TO_YESTERDAY] = fiscal_totals["sms_count"]
    data[TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY] = fiscal_totals["email_count"]
    data[TOTAL_SMS_BILLABLE_UNITS_FISCAL_YEAR_TO_YESTERDAY] = fiscal_totals["sms_billable_units"]

    current_app.logger.info(f"[seed-debug] Service {service_id} - Seeded annual limit data: fiscal={fiscal_totals}, today={data}")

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


def _clear_seed_queued(service_id: UUID) -> None:
    try:
        annual_limit_client.clear_seed_queued(service_id)
    except RedisError as e:
        current_app.logger.warning(f"[alimit-error] Failed to clear seed-queued marker for service {service_id}: {e}")


def enqueue_annual_limit_seed(service_id: UUID) -> bool:
    """Enqueue an async annual-limit seed task, deduplicated per service via Redis SET NX EX.

    Returns True if a seed is pending (either newly enqueued or already queued by another worker),
    or False if marking/enqueueing failed.
    """
    queued_ttl = current_app.config["ANNUAL_LIMIT_SEED_QUEUED_TTL_SECONDS"]
    try:
        marked = annual_limit_client.mark_seed_queued(service_id, ttl=queued_ttl)
    except RedisError as e:
        current_app.logger.error(f"[alimit-error] Failed to set seed-queued marker for service {service_id}: {e}")
        return False

    if not marked:
        current_app.logger.info(f"[alimit-debug] Annual limit seed already queued for service {service_id}; skipping enqueue.")
        return True

    soft_time_limit = current_app.config["ANNUAL_LIMIT_SEED_SOFT_TIME_LIMIT_SECONDS"]
    time_limit = current_app.config["ANNUAL_LIMIT_SEED_TIME_LIMIT_SECONDS"]
    try:
        notify_celery.send_task(
            "seed-annual-limit-in-redis",
            args=[str(service_id)],
            queue=QueueNames.PERIODIC,
            soft_time_limit=soft_time_limit,
            time_limit=time_limit,
        )
        current_app.logger.info(f"[alimit-debug] Enqueued async annual limit seed for service {service_id}.")
        return True
    except Exception as e:
        _clear_seed_queued(service_id)
        current_app.logger.error(f"[alimit-error] Failed to enqueue annual limit seed for service {service_id}: {e}")
        return False


def run_annual_limit_seed(service_id: UUID) -> Tuple[dict, bool]:
    """Execute annual-limit seeding under the per-service Redis lock (called by the async Celery task)."""
    timed_out = False
    try:
        data, did_seed = _seed_data_with_lock(
            service_id,
            lambda: _is_service_seeded_for_current_period(service_id) and annual_limit_client.has_fiscal_year_counts(service_id),
        )
        if data is not None:
            return (data, did_seed)
        existing = annual_limit_client.get_all_notification_counts(service_id)
        return (_overlay_default_counts(existing), False)
    except RedisError:
        return (_overlay_default_counts(None), False)
    except SoftTimeLimitExceeded as e:
        timed_out = True
        current_app.logger.error(f"[alimit-error] Annual limit seeding timed out for service {service_id}: {e}")
        raise
    finally:
        # Leave seed-queued intact on timeout so its TTL acts as a cooldown instead of
        # immediately re-enqueueing a persistently slow service on the next receipt.
        if not timed_out:
            _clear_seed_queued(service_id)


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


def get_annual_limit_notifications_v2(service_id: UUID) -> dict:
    if _is_service_seeded_for_current_period(service_id) and annual_limit_client.has_fiscal_year_counts(service_id):
        return annual_limit_client.get_all_notification_counts(service_id)

    if annual_limit_client.has_fiscal_year_counts(service_id):
        # Serve existing (slightly stale) fiscal counts immediately and refresh asynchronously off the HTTP path.
        enqueue_annual_limit_seed(service_id)
        existing = annual_limit_client.get_all_notification_counts(service_id)
        return _overlay_default_counts(existing)

    # Fiscal counts are missing from Redis (e.g. after the 05:30 UTC wipe, partial hash, or first-ever request);
    # wait briefly for any in-flight seed, then seed inline if still missing so annual-limit enforcement never
    # evaluates against zero fiscal totals.
    data, _ = _seed_or_fallback_for_v2(
        service_id,
        lambda: _is_service_seeded_for_current_period(service_id) and annual_limit_client.has_fiscal_year_counts(service_id),
    )
    return data


def get_annual_limit_notifications_v3(service_id: UUID) -> Tuple[dict, bool]:
    if _is_service_seeded_for_current_period(service_id) and annual_limit_client.has_fiscal_year_counts(service_id):
        annual_data = annual_limit_client.get_all_notification_counts(service_id)
        current_app.logger.info(f"[alimit-debug] service {service_id} was seeded. annual_data: {annual_data}")
        return (annual_data, False)

    # Receipt callers already committed the notification's status to Postgres before calling this helper.
    # Enqueue the seed asynchronously and return did_we_seed=True when a seed is pending (enqueued or already
    # queued) so the receipt skips HINCRBY. If enqueueing fails, return False so the receipt still increments
    # Redis rather than dropping the count. Any receipts committing during the seed's query-to-write window
    # before seeded_at is written will not be incremented, which is bounded and reconciled at 05:30 UTC.
    seed_pending = enqueue_annual_limit_seed(service_id)
    existing = annual_limit_client.get_all_notification_counts(service_id)
    return (_overlay_default_counts(existing), seed_pending)
