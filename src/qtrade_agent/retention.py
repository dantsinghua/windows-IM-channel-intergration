"""Message lifetime: scoped overrides followed by independent upper caps."""

DAY_MS = 86_400_000


def retention_upper_cap(critical_cap=None, cleanup_cap=None):
    return min(30, critical_cap if critical_cap is not None else 30,
               cleanup_cap if cleanup_cap is not None else 30)


def effective_message_days(global_days, account_days=None, session_days=None, critical_cap=None):
    days = session_days if session_days is not None else account_days
    if days is None:
        days = global_days
    return min(days, retention_upper_cap(critical_cap))


def shared_deadline_seconds(last_live_ms):
    """Adapt strict millisecond expiry to the shared API's inclusive seconds."""
    return (last_live_ms + 1) / 1000


# The same precedence for bounded SQL batches; aliases s/a are session/account.
# Parameters are the ordinary global default, then the independent critical cap.
MESSAGE_DAYS_SQL = "MIN(COALESCE(s.retention_days,a.retention_days,?),30,?)"
