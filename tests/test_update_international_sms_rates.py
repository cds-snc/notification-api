import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "sms_pricing"))

import update_international_sms_rates as updater  # noqa: E402


def _prices(**overrides):
    countries = {f"Z{i}": {"transactional": [{"domesticPrice": 0.01, "carrierFee": 0.0}]} for i in range(200)}
    countries["CA"] = {"transactional": [{"domesticPrice": 0.01, "carrierFee": 0.005}]}
    for iso, entry in overrides.items():
        countries[iso] = {"transactional": [entry]}
    return {"SMS": {"countryPrices": countries}}


@pytest.fixture
def repo(tmp_path):
    snapshot = tmp_path / "international_sms_rates.csv"
    snapshot.write_text(
        "prefix,multiplier,iso_codes,countries\n1,1,CA US,Canada; United States\n7,2,KZ RU,Kazakhstan; Russia\n44,3,GB,United Kingdom\n"
    )
    migrations = tmp_path / "versions"
    migrations.mkdir()
    (migrations / "0531_international_sms_rates.py").write_text('revision = "0531_international_sms_rates"\n')
    return snapshot, migrations


def _run(repo, tmp_path, prices):
    snapshot, migrations = repo
    (tmp_path / "prices.json").write_text(json.dumps(prices))
    summary = tmp_path / "summary.md"
    args = ["--prices-file", str(tmp_path / "prices.json"), "--valid-from", "2027-02-01", "--summary-file", str(summary)]
    assert updater.main(args + ["--snapshot", str(snapshot), "--migrations", str(migrations)]) == 0
    return summary


def test_load_prices_prefers_international_price_and_adds_carrier_fee():
    india, mexico = {"domesticPrice": 0.004, "internationalPrice": 0.071}, {"domesticPrice": 0.01, "carrierFee": 0.002}
    prices = updater.load_prices(_prices(IN=india, MX=mexico))
    assert prices["IN"] == Decimal("0.071")
    assert prices["MX"] == Decimal("0.012")


def test_load_prices_rejects_a_suspiciously_small_file():
    with pytest.raises(ValueError, match="looks wrong"):
        updater.load_prices({"SMS": {"countryPrices": {"CA": {"transactional": [{"domesticPrice": 0.01}]}}}})


@pytest.mark.parametrize(
    "prefix, iso_codes, expected",
    [
        ("1", ["CA", "BS"], 1),
        ("44", ["GB"], 2),  # exactly 2x the base rate must not round up to 3
        ("7", ["KZ", "RU"], 4),  # shared prefixes use the most expensive country
        ("999", ["XX"], None),
    ],
)
def test_calculate_multiplier(prefix, iso_codes, expected):
    prices = {"GB": Decimal("0.03"), "KZ": Decimal("0.0451"), "RU": Decimal("0.02"), "CA": Decimal("0.015")}
    assert updater.calculate_multiplier(prefix, iso_codes, prices, Decimal("0.015")) == expected


def test_main_writes_snapshot_migration_and_summary_when_multipliers_change(repo, tmp_path):
    snapshot, migrations = repo
    summary = _run(repo, tmp_path, _prices(GB={"domesticPrice": 0.06}, KZ={"domesticPrice": 0.02}, RU={"domesticPrice": 0.03}))

    assert snapshot.read_text().splitlines()[1:] == [
        "1,1,CA US,Canada; United States",
        "7,2,KZ RU,Kazakhstan; Russia",
        "44,4,GB,United Kingdom",
    ]
    migration = (migrations / "0532_intl_sms_rates_20270201.py").read_text()
    compile(migration, "migration", "exec")
    assert 'down_revision = "0531_international_sms_rates"' in migration
    assert "VALID_FROM = datetime(2027, 2, 1)" in migration
    assert '    "44": 4,\n}' in migration
    assert "| +44 | United Kingdom | 3 | 4 | +1 |" in summary.read_text()
    assert "1 multipliers changed: 1 increased, 0 decreased." in summary.read_text()


def test_main_does_nothing_when_no_multipliers_change(repo, tmp_path):
    snapshot, migrations = repo
    before = snapshot.read_text()
    summary = _run(repo, tmp_path, _prices(GB={"domesticPrice": 0.045}, KZ={"domesticPrice": 0.03}))

    assert snapshot.read_text() == before
    assert [p.name for p in migrations.iterdir()] == ["0531_international_sms_rates.py"]
    assert not summary.exists()


@pytest.mark.parametrize("today, expected", [(date(2026, 12, 15), date(2027, 1, 1)), (date(2027, 1, 31), date(2027, 2, 1))])
def test_first_of_next_month(today, expected):
    assert updater.first_of_next_month(today) == expected
