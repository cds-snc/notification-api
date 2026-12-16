from datetime import datetime, timedelta

from freezegun import freeze_time

from tests.app.db import create_international_sms_rate


@freeze_time("2027-01-15 12:00:00")
def test_get_current_international_sms_rates_returns_latest_rate_in_effect_per_prefix(admin_request, notify_db_session):
    create_international_sms_rate(prefix="44", multiplier=3, valid_from=datetime(2026, 12, 1))
    create_international_sms_rate(prefix="44", multiplier=4, valid_from=datetime(2027, 1, 1))
    create_international_sms_rate(prefix="44", multiplier=9, valid_from=datetime(2027, 1, 15, 12) + timedelta(seconds=1))
    create_international_sms_rate(prefix="33", multiplier=5, valid_from=datetime(2026, 12, 1))

    response = admin_request.get("international_sms_rates.get_current_international_sms_rates")

    assert response["data"] == [
        {"prefix": "33", "multiplier": 5, "valid_from": "2026-12-01T00:00:00"},
        {"prefix": "44", "multiplier": 4, "valid_from": "2027-01-01T00:00:00"},
    ]


def test_get_current_international_sms_rates_requires_admin_auth(client):
    response = client.get("/international-sms-rates")
    assert response.status_code == 401
