import csv
from pathlib import Path

from notifications_utils.international_billing_rates import INTERNATIONAL_BILLING_RATES

SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sms_pricing" / "international_sms_rates.csv"


def _load_snapshot():
    with SNAPSHOT_PATH.open(newline="") as f:
        return list(csv.DictReader(f))


def test_snapshot_has_a_multiplier_for_every_supported_prefix():
    # utils decides which prefixes we can send to; api owns what they cost.
    # If this fails, add the new prefix (and its ISO codes) to the snapshot.
    snapshot_prefixes = {row["prefix"] for row in _load_snapshot()}
    assert snapshot_prefixes == {str(prefix) for prefix in INTERNATIONAL_BILLING_RATES}


def test_snapshot_rows_are_well_formed():
    rows = _load_snapshot()
    assert len({row["prefix"] for row in rows}) == len(rows)
    for row in rows:
        assert row["prefix"].isdigit()
        assert int(row["multiplier"]) >= 1
        assert row["iso_codes"].split(), f"prefix {row['prefix']} has no ISO codes"
