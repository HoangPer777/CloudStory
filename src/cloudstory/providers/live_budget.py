"""Owner-approved stop-between-calls policy, explicitly NOT a hard cost bound."""
from decimal import Decimal, InvalidOperation

POLICY = 'live-stop-v1'
MODE = 'stop-between-calls'
MAX_STOP_USD = Decimal('0.50')


def amount(value):
    if value is None or isinstance(value, bool):
        raise ValueError('Missing or invalid USD amount')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('Invalid USD amount') from None
    if not result.is_finite() or result < 0:
        raise ValueError('Invalid USD amount')
    return result


def stop_threshold(value, mode):
    result = amount(value)
    if mode != MODE or not 0 < result <= MAX_STOP_USD:
        raise ValueError('Explicit stop-between-calls policy of at most $0.50 required')
    return result


def remaining_reservation(spent, threshold, *, unresolved=False):
    """Reserve remaining allowance; the current call may exceed it with owner consent."""
    if unresolved:
        raise ValueError('Unresolved attempt; no further paid request allowed')
    remaining = amount(threshold) - amount(spent)
    if remaining <= 0:
        raise ValueError('Stop threshold reached; no further paid request allowed')
    return remaining
