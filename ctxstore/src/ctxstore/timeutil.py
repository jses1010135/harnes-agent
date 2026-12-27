"""UTC timestamps as YYYY-MM-DDTHH:MM:SS.sssZ, so string order equals time order."""

from datetime import datetime, timedelta, timezone


def _format(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def now_iso() -> str:
    return _format(datetime.now(timezone.utc))


def days_ago_iso(n: float) -> str:
    return _format(datetime.now(timezone.utc) - timedelta(days=n))


def seconds_from_now_iso(n: float) -> str:
    return _format(datetime.now(timezone.utc) + timedelta(seconds=n))
