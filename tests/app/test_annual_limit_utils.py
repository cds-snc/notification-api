import pytest
from notifications_utils.clients.redis.annual_limit import (
    BILLABLE_UNITS_FIELDS,
    NOTIFICATION_FIELDS_V2,
    TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY,
)
from redis.exceptions import RedisError

from app.annual_limit_utils import (
    get_annual_limit_notifications_v2,
    get_annual_limit_notifications_v3,
    seed_data_in_redis,
)
from tests.conftest import set_config


class TestAnnualLimitUtils:
    @pytest.mark.parametrize(
        "redis_value, db_value_year, db_value_day", [(None, 5, [(None, "email", "sent", 1), (None, "sms", "sent", 2)])]
    )
    def test_get_annual_limit_notifications_v2(self, client, mocker, sample_service, redis_value, db_value_year, db_value_day):
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.set_seeded_at")
        mocker.patch(
            "app.annual_limit_utils.fetch_notification_status_totals_for_service_by_fiscal_year", return_value=db_value_year
        )
        mocker.patch("app.annual_limit_utils.fetch_notification_status_for_service_for_day", return_value=db_value_day)
        mocker.patch("app.annual_limit_utils.fetch_billable_units_totals_for_service_by_fiscal_year", return_value=0)
        mocker.patch("app.annual_limit_utils.fetch_billable_units_for_service_for_day", return_value=[])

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
        mocker.patch("app.annual_limit_utils.fetch_notification_status_totals_for_service_by_fiscal_year", return_value=0)
        mocker.patch("app.annual_limit_utils.fetch_notification_status_for_service_for_day", return_value=[])
        mocker.patch("app.annual_limit_utils.fetch_billable_units_totals_for_service_by_fiscal_year", return_value=0)
        mocker.patch("app.annual_limit_utils.fetch_billable_units_for_service_for_day", return_value=[])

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
        mocker.patch("app.annual_limit_utils.fetch_notification_status_totals_for_service_by_fiscal_year", return_value=5)
        mocker.patch(
            "app.annual_limit_utils.fetch_notification_status_for_service_for_day",
            return_value=[(None, "email", "sent", 1), (None, "sms", "sent", 2)],
        )
        mocker.patch("app.annual_limit_utils.fetch_billable_units_totals_for_service_by_fiscal_year", return_value=0)
        mocker.patch("app.annual_limit_utils.fetch_billable_units_for_service_for_day", return_value=[])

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

    def test_get_annual_limit_notifications_v3_acquires_and_releases_seeding_lock(self, client, mocker, sample_service):
        fake_lock = mocker.Mock()
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mock_acquire = mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=fake_lock)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock", return_value=True)
        seeded_data = {field: 1 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis", return_value=seeded_data)
        mock_statsd = mocker.patch("app.annual_limit_utils.statsd_client.incr")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == seeded_data
        assert did_we_seed is True
        mock_acquire.assert_called_once_with(sample_service.id)
        mock_seed.assert_called_once_with(sample_service.id)
        mock_release.assert_called_once_with(fake_lock)
        mock_statsd.assert_called_once_with("annual_limit.seed.started")

    def test_get_annual_limit_notifications_v3_skips_seed_when_lock_held(self, client, mocker, sample_service):
        existing_counts = {field: 3 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=None)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock")
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")
        mock_statsd = mocker.patch("app.annual_limit_utils.statsd_client.incr")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert data == existing_counts
        assert did_we_seed is False
        mock_seed.assert_not_called()
        mock_release.assert_not_called()
        mock_statsd.assert_called_once_with("annual_limit.seed.lock_contention")

    def test_get_annual_limit_notifications_v2_returns_existing_counts_when_lock_held(self, client, mocker, sample_service):
        existing_counts = {field: 9 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=None)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")
        mock_statsd = mocker.patch("app.annual_limit_utils.statsd_client.incr")

        data = get_annual_limit_notifications_v2(sample_service.id)

        assert data == existing_counts
        mock_seed.assert_not_called()
        mock_statsd.assert_called_once_with("annual_limit.seed.lock_contention")

    def test_get_annual_limit_notifications_v2_seeds_inline_when_lock_held_and_redis_empty(self, client, mocker, sample_service):
        seeded_data = {field: 5 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=None)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value={})
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis", return_value=seeded_data)
        mock_statsd = mocker.patch("app.annual_limit_utils.statsd_client.incr")

        data = get_annual_limit_notifications_v2(sample_service.id)

        assert data == seeded_data
        mock_seed.assert_called_once_with(sample_service.id)
        mock_statsd.assert_any_call("annual_limit.seed.lock_contention")
        mock_statsd.assert_any_call("annual_limit.seed.started")

    def test_get_annual_limit_notifications_v2_fills_missing_fields_when_lock_held_and_redis_partial(
        self, client, mocker, sample_service
    ):
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=None)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value={"email_delivered_today": 4})
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data = get_annual_limit_notifications_v2(sample_service.id)

        assert data["email_delivered_today"] == 4
        assert data[TOTAL_EMAIL_FISCAL_YEAR_TO_YESTERDAY] == 0
        assert set(data.keys()) == set(NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS)
        mock_seed.assert_not_called()

    def test_get_annual_limit_notifications_v3_handles_redis_error_on_lock_acquire(self, client, mocker, sample_service):
        mocker.patch("app.annual_limit_client.was_seeded_today", return_value=False)
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", side_effect=RedisError("connection refused"))
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock")
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")
        mock_statsd = mocker.patch("app.annual_limit_utils.statsd_client.incr")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

        assert did_we_seed is False
        assert set(data.keys()) == set(NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS)
        assert all(v == 0 for v in data.values())
        mock_seed.assert_not_called()
        mock_release.assert_not_called()
        mock_statsd.assert_called_once_with("annual_limit.seed.lock_error")

    def test_get_annual_limit_notifications_v3_double_checks_seeded_after_acquiring_lock(self, client, mocker, sample_service):
        fake_lock = mocker.Mock()
        existing_counts = {field: 7 for field in NOTIFICATION_FIELDS_V2 + BILLABLE_UNITS_FIELDS}
        # First check (outer): False; second check (under lock): True
        mocker.patch("app.annual_limit_client.was_seeded_today", side_effect=[False, True])
        mocker.patch("app.annual_limit_client.acquire_seeding_lock", return_value=fake_lock)
        mock_release = mocker.patch("app.annual_limit_client.release_seeding_lock", return_value=True)
        mocker.patch("app.annual_limit_client.get_all_notification_counts", return_value=existing_counts)
        mock_seed = mocker.patch("app.annual_limit_utils.seed_data_in_redis")

        data, did_we_seed = get_annual_limit_notifications_v3(sample_service.id)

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
            get_annual_limit_notifications_v3(sample_service.id)

        mock_release.assert_called_once_with(fake_lock)
