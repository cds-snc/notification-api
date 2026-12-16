from datetime import datetime

from app.models import InternationalSmsRate


def dao_get_current_international_sms_rates(at: datetime | None = None) -> list[InternationalSmsRate]:
    """Return the latest multiplier for each prefix that is in effect at `at` (default: now)."""
    at = at or datetime.utcnow()
    return (
        InternationalSmsRate.query.filter(InternationalSmsRate.valid_from <= at)
        .distinct(InternationalSmsRate.prefix)
        .order_by(InternationalSmsRate.prefix, InternationalSmsRate.valid_from.desc())
        .all()
    )
