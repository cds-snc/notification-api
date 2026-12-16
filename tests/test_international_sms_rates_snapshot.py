import csv
import importlib.util
from pathlib import Path

from notifications_utils.international_billing_rates import INTERNATIONAL_BILLING_RATES

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = REPO_ROOT / "scripts" / "sms_pricing" / "international_sms_rates.csv"
MIGRATIONS_PATH = REPO_ROOT / "migrations" / "versions"


def _load_snapshot():
    with SNAPSHOT_PATH.open(newline="") as f:
        return list(csv.DictReader(f))


def _rate_migrations():
    """Every migration that inserts international SMS multipliers, oldest valid_from first."""
    modules = []
    for path in sorted(MIGRATIONS_PATH.glob("[0-9][0-9][0-9][0-9]_*.py")):
        if "international_sms_rates" not in path.read_text():
            continue
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if hasattr(module, "MULTIPLIERS"):
            modules.append(module)
    return sorted(modules, key=lambda module: module.VALID_FROM)


def _multipliers_from_migrations():
    multipliers = {}
    for module in _rate_migrations():
        multipliers.update(module.MULTIPLIERS)
    return multipliers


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


def test_snapshot_matches_the_multipliers_inserted_by_migrations():
    # The CSV is what people review; the migrations are what the database gets. They must agree.
    # If this fails, a multiplier was changed in one place but not the other.
    snapshot = {row["prefix"]: int(row["multiplier"]) for row in _load_snapshot()}
    migrations = _multipliers_from_migrations()
    mismatches = {
        prefix: {"csv": snapshot.get(prefix), "migrations": migrations.get(prefix)}
        for prefix in snapshot.keys() | migrations.keys()
        if snapshot.get(prefix) != migrations.get(prefix)
    }
    assert mismatches == {}
