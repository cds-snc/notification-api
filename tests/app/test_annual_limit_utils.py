from datetime import date

import pytest
from freezegun import freeze_time
from notifications_utils.clients.redis.annual_limit import (
    BILLABLE_UNITS_FIELDS,
    NOTIFICATION_FIELDS_V2,
    TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY,
)
from redis.exceptions import RedisError

from app.annual_limit_utils import (
    LAST_NIGHTLY_ROLLUP_KEY,
    enqueue_annual_limit_seed,
    get_annual_limit_notifications_v2,
    get_annual_limit_notifications_v3,
    record_nightly_rollup_completed,
    run_annual_limit_seed,
    seed_data_in_redis,
)
from app.celery.tasks import seed_annual_limit_in_redis
from app.config import QueueNames
from celery.exceptions import SoftTimeLimitExceeded
from tests.conftest import set_config


class TestAnnualLimitUtils:
    @pytest.mark.parametrize(
        "redis_value, db_value_year, db_value_day",
        [
            (
                None,
                {"sms_count": 5, "email_count": 5, "sms_billable_units": 0},
                [(None, "email", "sent", 1, 0), (None, "sms", "sent", 2, 0)],
            )
        ],
    )
    def test_get_annual_limit_notifications_v2(self, client, mocker, sample_service, redis_value, db_value_year, db_value_day):
        mocker.patch("app.annual_limit_utils._get_last_nightly_rollup_date", return_value=None)
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.set_seeded_at")
        mocker.patch("app.annual_limit_utils.fetch_fiscal_year_totals_for_service", return_value=db_value_year)
        mocker.patch(
            "app.annual_limit_utils.fetch_daily_notification_counts_and_billable_units_for_service",
            return_value=db_value_day,
        )

        with set_config(client.application, "REDIS_ENABLED", True):
            result = get_annual_limit_notifications_v2(sample_service.id)

        expected = {
            "email_delivered_today": 1,
            "email_failed_today": 0,
            "sms_failed_today": 0,
            "sms_delivered_today": 2,
            "total_sms_fiscal_year_to_yesterday": 5,
            "total_email_fiscal_year_to_yesterday": 5,
            "total_sms_billable_units_fiscal_year_to_yesterday": 0,
            "sms_billable_units_failed_today": 0,
            "sms_billable_units_delivered_today": 0,
        }

        assert result == expected

    def test_seed_data_in_redis_sets_seeded_at_when_all_counts_are_zero(self, client, mocker, sample_service):
        """When all notification counts are zero, seed_annual_limit_notifications short-circuits
        and never calls set_seeded_at(). seed_data_in_redis must catch this and call set_seeded_at()
        itself to prevent an infinite re-seeding loop on every API request.
        """
        mocker.patch(
            "app.annual_limit_utils.fetch_fiscal_year_totals_for_service",
            return_value={"sms_count": 0, "email_count": 0, "sms_billable_units": 0},
        )
        mocker.patch("app.annual_limit_utils.fetch_daily_notification_counts_and_billable_units_for_service", return_value=[])

        mock_seed = mocker.patch("app.annual_limit_client.seed_annual_limit_notifications")
        mock_set_seeded_at = mocker.patch("app.annual_limit_client.set_seeded_at")

        with set_config(client.application, "REDIS_ENABLED", True):
            result = seed_data_in_redis(sample_service.id)

        # All counts should be zero
        assert all(v == 0 for v in result.values())

        # seed_annual_limit_notifications was called (it will short-circuit internally)
        mock_seed.assert_called_once()

        # set_seeded_at must be called to prevent the re-seeding loop
        mock_set_seeded_at.assert_called_once_with(sample_service.id)

    def test_seed_data_in_redis_does_not_double_set_seeded_at_when_counts_nonzero(self, client, mocker, sample_service):
        """When notification counts are non-zero, seed_annual_limit_notifications handles
        set_seeded_at() itself — seed_data_in_redis should NOT call it again.
        """
        mocker.patch(
            "app.annual_limit_utils.fetch_fiscal_year_totals_for_service",
            return_value={"sms_count": 5, "email_count": 5, "sms_billable_units": 0},
        )
        mocker.patch(
            "app.annual_limit_utils.fetch_daily_notification_counts_and_billable_units_for_service",
            return_value=[(None, "email", "sent", 1, 0), (None, "sms", "sent", 2, 0)],
        )

        mock_seed = mocker.patch("app.annual_limit_client.seed_annual_limit_notifications")
        mock_set_seeded_at = mocker.patch("app.annual_limit_client.set_seeded_at")

        with set_config(client.application, "REDIS_ENABLED", True):
            result = seed_data_in_redis(sample_service.id)

        # Some counts are non-zero
        assert not all(v == 0 for v in result.values())

        # seed_annual_limit_notifications was called
        mock_seed.assert_called_once()

        # set_seeded_at should NOT be called by seed_data_in_redis (it's handled inside seed_annual_limit_notifications)
        mock_set_seeded_at.assert_not_called()

    @freeze_time("2026-12-15T00:05:00")
    def test_service_stays_seeded_across_midnight_utc_before_nightly_rollup(self, client, mocker, sample_service):
        """At 00:05 UTC, before the 05:30 UTC nightly rollup advances the marker, a service seeded
        for the previous rollup should NOT re-seed."""
        existing_counts = {field: 10 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_utils.redis_store.get", return_value=b"2026-12-14")
        mocker.patch("app.annual_limit_client.get_seeded_at", return_value="2026-12-14")
        mocker.patch("app.annual_limit_client.has_fiscal_year_counts", return_value=True)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is False
        mock_enqueue.assert_not_called()

    @freeze_time("2026-12-15T05:35:00")
    def test_service_reseeds_after_nightly_rollup_advances(self, client, mocker, sample_service):
        """Once the nightly rollup advances the marker to 2026-12-15, a service seeded on 2026-12-14
        triggers an async re-seed."""
        existing_counts = {field: 10 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_utils.redis_store.get", return_value=b"2026-12-15")
        mocker.patch("app.annual_limit_client.get_seeded_at", return_value="2026-12-14")
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=True)

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is True
        mock_enqueue.assert_called_once_with(sample_service.id)

    def test_record_nightly_rollup_completed_writes_marker_in_redis(self, client, mocker):
        mocker.patch("app.annual_limit_utils.redis_store.get", return_value=None)
        mock_set = mocker.patch("app.annual_limit_utils.redis_store.set")
        record_nightly_rollup_completed(date(2026, 12, 15))
        mock_set.assert_called_once_with(LAST_NIGHTLY_ROLLUP_KEY, "2026-12-15")

    def test_record_nightly_rollup_completed_does_not_move_marker_backwards(self, client, mocker):
        mocker.patch("app.annual_limit_utils.redis_store.get", return_value=b"2026-12-16")
        mock_set = mocker.patch("app.annual_limit_utils.redis_store.set")
        record_nightly_rollup_completed(date(2026, 12, 15))
        mock_set.assert_not_called()

    @freeze_time("2026-04-01T00:05:00")
    def test_service_reseeds_at_fiscal_year_rollover_before_nightly_rollup(self, client, mocker, sample_service):
        """On April 1 between 00:00 and 05:30 UTC, a service seeded on March 31 (prior fiscal year)
        must re-seed so last year's fiscal totals are not enforced in the new fiscal year."""
        existing_counts = {field: 10 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_utils.redis_store.get", return_value=b"2026-03-31")
        mocker.patch("app.annual_limit_client.get_seeded_at", return_value="2026-03-31")
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=True)

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is True
        mock_enqueue.assert_called_once_with(sample_service.id)

    @freeze_time("2026-12-15T12:00:00")
    def test_stale_nightly_rollup_marker_falls_back_to_was_seeded_today(self, client, mocker, sample_service):
        """If the nightly rollup marker is older than yesterday, log a warning and fall back
        to was_seeded_today() so seeding never freezes permanently."""
        existing_counts = {field: 10 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_utils.redis_store.get", return_value=b"2026-12-13")
        mock_was_seeded = mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=True)
        mock_log_warning = mocker.patch("app.annual_limit_utils.current_app.logger.warning")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is True
        mock_was_seeded.assert_called_once_with(sample_service.id)
        mock_enqueue.assert_called_once_with(sample_service.id)
        mock_log_warning.assert_called_once()
        assert str(sample_service.id) in mock_log_warning.call_args[0][0]

    def test_get_annual_limit_notifications_v3_enqueues_async_seed_when_not_seeded(self, client, mocker, sample_service):
        existing_counts = {field: 3 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=True)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is True
        mock_enqueue.assert_called_once_with(sample_service.id)
        mock_seed.assert_not_called()

    def test_get_annual_limit_notifications_v3_returns_false_when_enqueue_fails(self, client, mocker, sample_service):
        existing_counts = {field: 3 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=False)

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is False

    def test_enqueue_annual_limit_seed_deduplicates_per_service(self, client, mocker, sample_service):
        mock_mark = mocker.patch("app.annual_limit_client.mark_seed_queued", side_effect=[True, False])
        mock_send_task = mocker.patch("app.annual_limit_utils.notify_celery.send_task")

        # Both calls return True (seed is pending: first enqueued, second already queued)
        assert enqueue_annual_limit_seed(sample_service.id) is True
        assert enqueue_annual_limit_seed(sample_service.id) is True

        mock_mark.assert_called_with(sample_service.id, ttl=300)
        mock_send_task.assert_called_once_with(
            "seed-annual-limit-in-redis",
            args=[str(sample_service.id)],
            queue=QueueNames.PERIODIC,
            soft_time_limit=240,
            time_limit=270,
        )

    def test_enqueue_annual_limit_seed_clears_dedupe_key_on_broker_failure(self, client, mocker, sample_service):
        mocker.patch("app.annual_limit_client.mark_seed_queued", return_value=True)
        mocker.patch("app.annual_limit_utils.notify_celery.send_task", side_effect=RuntimeError("broker down"))
        mock_clear = mocker.patch("app.annual_limit_client.clear_seed_queued")
        mock_log_error = mocker.patch("app.annual_limit_utils.current_app.logger.error")

        assert enqueue_annual_limit_seed(sample_service.id) is False

        mock_clear.assert_called_once_with(sample_service.id)
        mock_log_error.assert_called_once()
        assert str(sample_service.id) in mock_log_error.call_args[0][0]

    def test_seed_annual_limit_in_redis_task_acquires_releases_lock_and_clears_queued_key(self, client, mocker, sample_service):
        fake_lock = mocker.Mock()
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mock_acquire = mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=fake_lock)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock", return_value=True)
        mock_clear = mocker.patch("app.annual_limit_client.clear_seed_queued")
        seeded_data = {field: 1 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis", return_value=seeded_data)

        seed_annual_limit_in_redis(str(sample_service.id))

        mock_acquire.assert_called_once_with(sample_service.id, ttl=300, blocking_timeout=None)
        mock_seed.assert_called_once_with(sample_service.id)
        mock_release.assert_called_once_with(fake_lock)
        mock_clear.assert_called_once_with(sample_service.id)

    def test_run_annual_limit_seed_logs_error_and_keeps_cooldown_on_soft_time_limit(self, client, mocker, sample_service):
        fake_lock = mocker.Mock()
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=fake_lock)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock", return_value=True)
        mock_clear = mocker.patch("app.annual_limit_client.clear_seed_queued")
        mocker.patch("app.annual_limit_utils.seed_data_in_redis", side_effect=SoftTimeLimitExceeded())
        mock_log_error = mocker.patch("app.annual_limit_utils.current_app.logger.error")

        with pytest.raises(SoftTimeLimitExceeded):
            run_annual_limit_seed(sample_service.id)

        mock_release.assert_called_once_with(fake_lock)
        mock_clear.assert_not_called()
        mock_log_error.assert_called_once()
        assert str(sample_service.id) in mock_log_error.call_args[0][0]

    def test_run_annual_limit_seed_skips_when_lock_held(self, client, mocker, sample_service):
        existing_counts = {field: 3 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=None)
        mocker.patch("app.annual_limit_client.has_fiscal_year_counts", return_value=True)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock")
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data, did_we_seed = run_annual_limit_seed(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is False
        mock_seed.assert_not_called()
        mock_release.assert_not_called()

    def test_get_annual_limit_notifications_v2_enqueues_async_when_fiscal_counts_present(self, client, mocker, sample_service):
        existing_counts = {field: 9 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.has_fiscal_year_counts", return_value=True)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=True)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data = get_annual_limit_notifications_v2(sample_service.id)

        assert data == existing_counts
        mock_enqueue.assert_called_once_with(sample_service.id)
        mock_seed.assert_not_called()

    def test_get_annual_limit_notifications_v2_seeds_inline_when_lock_held_and_fiscal_counts_missing(
        self, client, mocker, sample_service
    ):
        seeded_data = {field: 5 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mock_acquire = mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=None)
        mocker.patch("app.annual_limit_client.has_fiscal_year_counts", return_value=False)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis", return_value=seeded_data)

        data = get_annual_limit_notifications_v2(sample_service.id)

        assert data == seeded_data
        mock_acquire.assert_called_once_with(sample_service.id, ttl=300, blocking_timeout=5)
        mock_seed.assert_called_once_with(sample_service.id)

    def test_get_annual_limit_notifications_v3_fills_missing_fields_when_redis_partial(self, client, mocker, sample_service):
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value={"email_delivered_today": 4})
        mock_enqueue = mocker.patch("app.annual_limit_utils.enqueue_annual_limit_seed", return_value=True)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert did_we_seed is True
        assert data["email_delivered_today"] == 4
        assert data[TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY] == 0
        assert set(data.keys()) == set(NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS)
        mock_enqueue.assert_called_once_with(sample_service.id)
        mock_seed.assert_not_called()

    def test_run_annual_limit_seed_handles_redis_error_on_lock_acquire(self, client, mocker, sample_service):
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", side_effect=RedisError("connection refused"))
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock")
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")
        mock_log_error = mocker.patch("app.annual_limit_utils.current_app.logger.error")

        data, did_we_seed = run_annual_limit_seed(sample_service.id)

        assert did_we_seed is False
        assert set(data.keys()) == set(NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS)
        assert all(v == 0 for v in data.values())
        mock_seed.assert_not_called()
        mock_release.assert_not_called()
        mock_log_error.assert_called_once()
        assert str(sample_service.id) in mock_log_error.call_args[0][0]

    def test_run_annual_limit_seed_double_checks_seeded_after_acquiring_lock(self, client, mocker, sample_service):
        fake_lock = mocker.Mock()
        existing_counts = {field: 7 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=True)
        mocker.patch("app.annual_limit_client.has_fiscal_year_counts", return_value=True)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=fake_lock)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock", return_value=True)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data, did_we_seed = run_annual_limit_seed(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is False
        mock_seed.assert_not_called()
        mock_release.assert_called_once_with(fake_lock)

    def test_seeding_lock_is_released_when_seed_raises(self, client, mocker, sample_service):
        fake_lock = mocker.Mock()
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=fake_lock)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock", return_value=True)
        mocker.patch("app.annual_limit_utils.seed_data_in_redis", side_effect=RuntimeError("db timeout"))

        with pytest.raises(RuntimeError, match="db timeout"):
            run_annual_limit_seed(sample_service.id)

        mock_release.assert_called_once_with(fake_lock)
