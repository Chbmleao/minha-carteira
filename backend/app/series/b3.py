"""Official B3 closes from the monthly COTAHIST files.

Each file lists every trade day of one finished month for the whole market, so
only the lines of the wanted tickers are kept. Closes are the raw prices traded
that day, never adjusted for later splits. The file of a month that is still open
does not exist yet and answers 404.

A month is covered per ticker once its file was parsed, even when the ticker did
not trade in it, and is never downloaded again for that ticker. A failed month is
tried again after six hours. :func:`start_fill` downloads what is due in a
background thread, one fill at a time, so a request never waits for B3.
"""

from __future__ import annotations

import logging
import tempfile
import threading
import zipfile
from collections import defaultdict
from datetime import date as _date, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import DailySeries, SeriesMeta
from app.series import store

logger = logging.getLogger(__name__)

BASE_URL = "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

_QUOTE_LINE = b"01"
_CASH_MARKET = b"010"

# Two months failing in a row means B3 is down rather than one file missing.
_MAX_FAILURES = 2

Closes = dict[str, dict[_date, Decimal]]

# Held from before a request computes what is due until its fill ends.
_FILL_LOCK = threading.Lock()
# Goes up when a fill ends, so a request can tell that one ended while it was reading.
_fills_finished = 0
# Set when a fill could not even record its failures, which leaves its months due.
_halted_at: datetime | None = None


def price_key(ticker: str) -> str:
    return f"B3:{ticker}"


def month_key(ticker: str, month: _date) -> str:
    return f"B3:{ticker}:{month:%Y-%m}"


def month_of(day: _date) -> _date:
    """First day of the month, which is how months are passed around here."""
    return day.replace(day=1)


def _next_month(month: _date) -> _date:
    return month_of(month + timedelta(days=31))


def months_between(start: _date, end: _date) -> set[_date]:
    months = set()
    month = month_of(start)
    while month <= end:
        months.add(month)
        month = _next_month(month)
    return months


class B3Client:
    def __init__(self, *, timeout: float = 60.0, transport=None):
        self.timeout = timeout
        # Injectable for tests (httpx.MockTransport).
        self._transport = transport

    def closes(self, month: _date, tickers: set[str]) -> Closes:
        """Every close of ``tickers`` in the month ``month`` falls in."""
        url = f"{BASE_URL}COTAHIST_M{month:%m%Y}.ZIP"
        with tempfile.TemporaryFile() as file:
            with (
                httpx.Client(
                    timeout=self.timeout,
                    headers=_HEADERS,
                    follow_redirects=True,
                    transport=self._transport,
                ) as client,
                client.stream("GET", url) as response,
            ):
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    file.write(chunk)
            return read_closes(file, tickers)


def read_closes(file, tickers: set[str]) -> Closes:
    """Cash market closes of ``tickers`` in a zipped COTAHIST file.

    The text is fixed-width. It is read to the end, which is when zipfile checks the
    CRC, so a damaged file raises instead of returning part of the month.
    """
    wanted = {ticker.encode(): ticker for ticker in tickers}
    closes: Closes = defaultdict(dict)
    with zipfile.ZipFile(file) as archive:
        (name,) = archive.namelist()
        with archive.open(name) as lines:
            for line in lines:
                if line[:2] != _QUOTE_LINE or line[24:27] != _CASH_MARKET:
                    continue
                ticker = wanted.get(line[12:24].strip())
                if ticker is None:
                    continue
                day = datetime.strptime(line[2:10].decode(), "%Y%m%d").date()
                # The price has two implied decimals and is quoted per FATCOT shares.
                price = Decimal(int(line[108:121])) / 100
                closes[ticker][day] = price / int(line[210:217])
    return dict(closes)


def _month_rows(db: Session):
    """``(ticker, month, covered_from, attempted_at)`` of every month tried so far."""
    rows = db.execute(
        select(SeriesMeta.key, SeriesMeta.covered_from, SeriesMeta.attempted_at).where(
            SeriesMeta.key.like("B3:%")
        )
    ).all()
    for key, covered_from, attempted_at in rows:
        _, ticker, month = key.split(":")
        yield ticker, _date.fromisoformat(f"{month}-01"), covered_from, attempted_at


def covered_months(db: Session) -> dict[str, set[_date]]:
    """Months per ticker whose file was parsed, with or without closes in it."""
    covered: dict[str, set[_date]] = defaultdict(set)
    for ticker, month, covered_from, _ in _month_rows(db):
        if covered_from is not None:
            covered[ticker].add(month)
    return covered


def due_months(
    db: Session, needed: dict[str, set[_date]], *, today: _date, now: datetime
) -> dict[_date, set[str]]:
    """Finished months to download, each with the tickers that still need it."""
    settled = {
        (ticker, month)
        for ticker, month, covered_from, attempted_at in _month_rows(db)
        if covered_from is not None
        or (attempted_at is not None and now - attempted_at < store.RETRY_AFTER)
    }
    due: dict[_date, set[str]] = defaultdict(set)
    for ticker, months in needed.items():
        for month in months:
            if month < month_of(today) and (ticker, month) not in settled:
                due[month].add(ticker)
    return dict(due)


def fills_finished() -> int:
    return _fills_finished


def start_fill(
    db: Session,
    needed: dict[str, set[_date]],
    *,
    client: B3Client,
    session_factory,
    today: _date,
    now: datetime,
) -> bool:
    """Download what is due in the background; true while any fill is running."""
    if not _FILL_LOCK.acquire(blocking=False):
        return True
    started = False
    try:
        if _halted_at is not None and now - _halted_at < store.RETRY_AFTER:
            return False
        due = due_months(db, needed, today=today, now=now)
        if due:
            thread = threading.Thread(
                target=_fill, args=(due, client, session_factory, now), name="b3-fill", daemon=True
            )
            try:
                thread.start()
                started = True
            except RuntimeError as exc:
                logger.warning("B3 price fill could not start: %s", exc)
        return started
    finally:
        if not started:
            _FILL_LOCK.release()


def _fill(due: dict[_date, set[str]], client: B3Client, session_factory, now: datetime) -> None:
    """Thread body: every due month, oldest first, each saved on its own."""
    global _fills_finished, _halted_at
    try:
        with session_factory() as db:
            months = sorted(due)
            failures = 0
            for index, month in enumerate(months):
                try:
                    _save_month(db, month, due[month], client.closes(month, due[month]), now)
                    failures = 0
                except Exception as exc:  # noqa: BLE001 - one bad month must not stop the rest
                    db.rollback()
                    logger.warning("B3 prices for %s failed: %s", f"{month:%Y-%m}", exc)
                    failures += 1
                    down = failures == _MAX_FAILURES
                    _mark_attempts(db, months[index:] if down else [month], due, now)
                    if down:
                        break
    except Exception:  # noqa: BLE001 - nothing above the thread can handle it
        logger.exception("B3 price fill stopped")
        _halted_at = now
    finally:
        _fills_finished += 1
        _FILL_LOCK.release()


def _month_meta(db: Session, ticker: str, month: _date, now: datetime) -> SeriesMeta:
    key = month_key(ticker, month)
    info = store.meta(db, key) or SeriesMeta(key=key)
    info.attempted_at = now
    db.add(info)
    return info


def _save_month(
    db: Session, month: _date, tickers: set[str], closes: Closes, now: datetime
) -> None:
    last_day = _next_month(month) - timedelta(days=1)
    for ticker in tickers:
        key = price_key(ticker)
        db.execute(
            delete(DailySeries)
            .where(DailySeries.key == key)
            .where(DailySeries.date.between(month, last_day))
        )
        db.add_all(
            [
                DailySeries(key=key, date=day, value=close)
                for day, close in closes.get(ticker, {}).items()
            ]
        )
        info = _month_meta(db, ticker, month, now)
        info.covered_from, info.covered_to = month, last_day
    db.commit()


def _mark_attempts(
    db: Session, months: list[_date], due: dict[_date, set[str]], now: datetime
) -> None:
    for month in months:
        for ticker in due[month]:
            _month_meta(db, ticker, month, now)
    db.commit()
