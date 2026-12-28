"""Storage and freshness rules for the external daily series.

Every series ends at the last weekday before today: a row dated today is never
stored, because yfinance serves a partial intraday row while the market is open.
A key is fetched again when the range a caller needs starts before what is stored
(an older export was imported later) or when that target end is past the last
date received. Each key is tried at most once every six hours, failed and empty
fetches included, so a delisted ticker is not asked for on every page load. An
export imported since the last attempt lifts that wait once for an older range,
and for the Tesouro download when a bond is due.

Business days come from the stored ``IBOV`` dates, which skip B3 holidays, up to
the last date received; past that, and when ``IBOV`` was never fetched, weekdays
stand in.
"""

from __future__ import annotations

from datetime import date as _date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import (
    DailySeries,
    Movement,
    PositionReport,
    SeriesMeta,
    Transaction,
)

RETRY_AFTER = timedelta(hours=6)
_ONE_DAY = timedelta(days=1)
_VALUE_DP = 8


def utcnow() -> datetime:
    """Current UTC as a naive datetime (SQLite stores/returns naive UTC)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def target_end(today: _date) -> _date:
    """Last weekday before ``today``: the newest day any series should reach."""
    day = today - _ONE_DAY
    while day.weekday() >= 5:
        day -= _ONE_DAY
    return day


def meta(db: Session, key: str) -> SeriesMeta | None:
    return db.get(SeriesMeta, key)


def load(db: Session, key: str) -> dict[_date, Decimal]:
    rows = db.execute(
        select(DailySeries.date, DailySeries.value).where(DailySeries.key == key)
    ).all()
    return {day: value for day, value in rows}


def tried_recently(db: Session, key: str, now: datetime, *, since_import: bool = False) -> bool:
    """Tried within six hours; with ``since_import``, also after the latest export import."""
    info = meta(db, key)
    if info is None or info.attempted_at is None:
        return False
    if now - info.attempted_at >= RETRY_AFTER:
        return False
    return not (since_import and _imported_since(db, info.attempted_at))


def _imported_since(db: Session, when: datetime) -> bool:
    latest = [
        db.scalar(select(func.max(m.imported_at)))
        for m in (Transaction, Movement, PositionReport)
    ]
    return any(day is not None and day > when for day in latest)


def fetch_window(
    db: Session, key: str, start: _date, *, today: _date, now: datetime
) -> tuple[_date, _date] | None:
    """Date range to ask the provider for, or ``None`` when nothing is due."""
    end = target_end(today)
    if start > end:
        return None
    info = meta(db, key)
    if info is None or info.covered_from is None:
        return None if tried_recently(db, key, now) else (start, end)
    before = start < info.covered_from
    after = end > info.covered_to
    if tried_recently(db, key, now, since_import=before):
        return None
    if before and after:
        return start, end
    if before:
        return start, info.covered_from - _ONE_DAY
    if after:
        return info.covered_to + _ONE_DAY, end
    return None


def save(
    db: Session,
    key: str,
    rows: dict[_date, float | Decimal],
    *,
    today: _date,
    now: datetime,
    replace: bool = False,
    start: _date | None = None,
) -> None:
    """Store received rows (never today's) and record coverage and the attempt.

    ``replace`` drops every stored row of the key first, for a full re-fetch.
    ``start`` is the first day asked for: once the key holds data, nothing before
    what came back exists (a weekend, or the provider's first close), so coverage
    starts there and that head is not asked for again.
    """
    rows = {day: value for day, value in rows.items() if day < today}
    info = meta(db, key) or SeriesMeta(key=key)
    if replace:
        db.execute(delete(DailySeries).where(DailySeries.key == key))
        info.covered_from = info.covered_to = None
    if rows:
        first, last = min(rows), max(rows)
        db.execute(
            delete(DailySeries)
            .where(DailySeries.key == key)
            .where(DailySeries.date.between(first, last))
        )
        db.add_all(
            [
                DailySeries(key=key, date=day, value=_to_decimal(value))
                for day, value in rows.items()
            ]
        )
        info.covered_from = first if info.covered_from is None else min(info.covered_from, first)
        info.covered_to = last if info.covered_to is None else max(info.covered_to, last)
    if start is not None and info.covered_from is not None and start < info.covered_from:
        info.covered_from = start
    info.attempted_at = now
    db.add(info)
    db.commit()


def mark_attempt(db: Session, key: str, now: datetime) -> None:
    """Record a failed fetch: stored rows and coverage stay as they are."""
    info = meta(db, key) or SeriesMeta(key=key)
    info.attempted_at = now
    db.add(info)
    db.commit()


def _to_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(round(float(value), _VALUE_DP)))


class BusinessDays:
    """B3 business days: stored ``IBOV`` dates where known, weekdays elsewhere."""

    def __init__(self, known: set[_date], covered_from: _date | None, covered_to: _date | None):
        self._known = known
        self._from = covered_from
        self._to = covered_to

    def is_business_day(self, day: _date) -> bool:
        if self._from is not None and self._from <= day <= self._to:
            return day in self._known
        return day.weekday() < 5

    def add(self, day: _date, count: int) -> _date:
        """The ``count``-th business day after ``day``."""
        while count > 0:
            day += _ONE_DAY
            if self.is_business_day(day):
                count -= 1
        return day

    def previous(self, day: _date) -> _date:
        """Last business day strictly before ``day``."""
        day -= _ONE_DAY
        while not self.is_business_day(day):
            day -= _ONE_DAY
        return day


def business_days(db: Session) -> BusinessDays:
    info = meta(db, "IBOV")
    if info is None or info.covered_to is None:
        return BusinessDays(set(), None, None)
    return BusinessDays(set(load(db, "IBOV")), info.covered_from, info.covered_to)
