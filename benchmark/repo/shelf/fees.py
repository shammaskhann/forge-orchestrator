"""What a late return costs."""

from datetime import date

from . import config


def late_fee(due_on: date, returned_on: date) -> int:
    """The fee in cents. After the grace period every late day counts, the grace days included."""
    days = (returned_on - due_on).days
    if days <= config.GRACE_DAYS:
        return 0
    return min(days * config.DAILY_FEE_CENTS, config.MAX_FEE_CENTS)
