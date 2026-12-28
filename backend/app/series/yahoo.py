"""Daily closes and splits from yfinance, stored as raw B3 prices.

yfinance adjusts every past close for the splits it knows about at fetch time, so
an adjusted series cached today would be wrong after the next split. Each close is
converted back to the price that actually traded on its day before it is stored:

    raw(d) = Close(d) * product of split ratios dated in (d, fetch date]

Stored rows are therefore never touched again by a later split. When a fetch
reveals a split that is not stored yet, the ticker's whole history is fetched
again in one go, so the stored series and the stored splits always come from the
same view of the provider.

The curve reads history from here only; brapi is never used for it (its free plan
serves three months and has no split series).
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date as _date, datetime, timedelta

from sqlalchemy.orm import Session

from app.series import store

logger = logging.getLogger(__name__)

IBOV_KEY = "IBOV"
IBOV_SYMBOL = "^BVSP"

# A close this many times off both neighbours is a provider glitch, not a price.
_OUTLIER_FACTOR = 5
_OUTLIER_MAX_RUN = 5
_SPLIT_MARGIN = timedelta(days=10)


def price_key(ticker: str) -> str:
    return f"PX:{ticker}"


def split_key(ticker: str) -> str:
    return f"SPLIT:{ticker}"


class YahooClient:
    """The network side: one ``history`` call per request, retried once."""

    def __init__(self, *, retries: int = 1, backoff: float = 0.5, ticker_factory=None):
        self.retries = retries
        self.backoff = backoff
        # Injectable for tests; defaults to a real yfinance.Ticker (imported lazily).
        self._ticker_factory = ticker_factory

    def _make_ticker(self, symbol: str):
        if self._ticker_factory is not None:
            return self._ticker_factory(symbol)
        import yfinance  # lazy: heavy import only when actually fetching

        return yfinance.Ticker(symbol)

    def daily(
        self, symbol: str, start: _date, end: _date
    ) -> tuple[dict[_date, float], dict[_date, float]]:
        """``(closes, splits)`` within ``[start, end]``, closes as yfinance adjusts them."""
        attempts = self.retries + 1
        for attempt in range(attempts):
            try:
                frame = self._make_ticker(symbol).history(
                    start=start.isoformat(),
                    # yfinance treats ``end`` as exclusive.
                    end=(end + timedelta(days=1)).isoformat(),
                    interval="1d",
                    auto_adjust=False,
                )
                break
            except Exception:  # noqa: BLE001 - yfinance raises broad errors
                if attempt == attempts - 1:
                    raise
                time.sleep(self.backoff * (attempt + 1))

        closes: dict[_date, float] = {}
        splits: dict[_date, float] = {}
        if frame is None or getattr(frame, "empty", True):
            return closes, splits
        for index, row in frame.iterrows():
            day = index.date() if hasattr(index, "date") else index
            if not start <= day <= end:
                continue
            close = row.get("Close")
            # yfinance emits NaN closes for gaps and for the session in progress.
            if close is not None and not math.isnan(close):
                closes[day] = float(close)
            ratio = row.get("Stock Splits")
            if ratio and not math.isnan(ratio):
                splits[day] = float(ratio)
        return closes, splits


def to_raw(closes: dict[_date, float], splits: dict, today: _date) -> dict[_date, float]:
    """Undo yfinance's split adjustment for every split dated in (d, today]."""
    raw: dict[_date, float] = {}
    for day, close in closes.items():
        factor = 1.0
        for split_day, ratio in splits.items():
            if day < split_day <= today:
                factor *= float(ratio)
        raw[day] = close * factor
    return raw


def _far_apart(a, b) -> bool:
    return a * _OUTLIER_FACTOR < b or b * _OUTLIER_FACTOR < a


def drop_bad_closes(closes: dict, splits: dict) -> dict:
    """``closes`` without short runs far off the good closes on both sides.

    A run near a split is kept, and so is a new level that never comes back.
    """
    days = sorted(closes)
    good = dict(closes)
    previous = None
    i = 0
    while i < len(days):
        close = closes[days[i]]
        if previous is not None and _far_apart(close, previous):
            end = next(
                (
                    j
                    for j in range(i + 1, min(i + _OUTLIER_MAX_RUN + 1, len(days)))
                    if not _far_apart(closes[days[j]], previous)
                ),
                None,
            )
            run = days[i:end] if end is not None else []
            if run and all(
                _far_apart(closes[day], closes[days[end]])
                and not any(abs(day - split) <= _SPLIT_MARGIN for split in splits)
                for day in run
            ):
                for day in run:
                    del good[day]
                i = end
                continue
        previous = close
        i += 1
    return good


def load_closes(db: Session, ticker: str) -> dict:
    """Stored raw closes of ``ticker``, provider glitches left out."""
    return drop_bad_closes(
        store.load(db, price_key(ticker)), store.load(db, split_key(ticker))
    )


def refresh_ticker(
    db: Session,
    ticker: str,
    start: _date,
    *,
    client: YahooClient,
    today: _date,
    now: datetime,
) -> None:
    """Bring ``PX:<ticker>`` and ``SPLIT:<ticker>`` up to date when due."""
    key, splits_key = price_key(ticker), split_key(ticker)
    window = store.fetch_window(db, key, start, today=today, now=now)
    if window is None:
        return
    symbol = f"{ticker}.SA"
    known = store.load(db, splits_key)
    replace = False
    if window[1] == store.target_end(today):
        # A split dated today already scales the past closes yfinance returns, so it
        # is needed to undo them; today's own row is still never stored.
        window = (window[0], today)
    try:
        closes, splits = client.daily(symbol, *window)
        info = store.meta(db, key)
        if any(day not in known for day in splits) and info and info.covered_from:
            window = (min(window[0], info.covered_from), today)
            closes, splits = client.daily(symbol, *window)
            if not closes:
                raise ValueError("empty response to the full re-fetch")
            replace = True
    except Exception as exc:  # noqa: BLE001 - any provider failure keeps what is stored
        logger.warning("price history fetch failed for %s: %s", symbol, exc)
        store.mark_attempt(db, key, now)
        store.mark_attempt(db, splits_key, now)
        return

    all_splits = splits if replace else {**known, **splits}
    store.save(db, splits_key, splits, today=today, now=now, replace=replace)
    raw = to_raw(closes, all_splits, today)
    store.save(db, key, raw, today=today, now=now, replace=replace, start=window[0])


def refresh_ibov(
    db: Session, start: _date, *, client: YahooClient, today: _date, now: datetime
) -> None:
    window = store.fetch_window(db, IBOV_KEY, start, today=today, now=now)
    if window is None:
        return
    try:
        closes, _ = client.daily(IBOV_SYMBOL, *window)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Ibovespa fetch failed: %s", exc)
        store.mark_attempt(db, IBOV_KEY, now)
        return
    store.save(db, IBOV_KEY, closes, today=today, now=now, start=window[0])
