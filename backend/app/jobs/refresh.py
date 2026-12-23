"""Quote refresh job (task 13).

- :func:`refresh_quotes` forces a network refresh of every held ticker's latest
  price via the task-03 quote service (``refresh_latest``), populating
  ``quote_cache`` for the Painel.
- :func:`run_daily` is the scheduled job body and currently does only that.

The return chart needs no job: it fetches its own daily series on request and
keeps them in ``daily_series``.

Both are invoked from ``POST /api/jobs/run-daily`` (cron-style) and from the
APScheduler job in ``app.jobs.scheduler``.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.quotes.base import Quote
from app.quotes.service import QuoteService, get_portfolio_tickers


@dataclass
class RunResult:
    """Outcome of a :func:`run_daily` pass."""

    quotes_updated: int


def refresh_quotes(db: Session, *, quote_service: object | None = None) -> dict[str, Quote]:
    """Force-refresh the latest price of every held ticker (task 03).

    Delegates to ``QuoteService.refresh_latest`` so the cache is written with fresh
    ``fetched_at`` stamps (which drives the ``last_quote_refresh`` surfaced by the
    status endpoint). ``quote_service`` is injectable for tests.
    """
    service = quote_service or QuoteService(db)
    tickers = get_portfolio_tickers(db)
    return service.refresh_latest(tickers)


def run_daily(db: Session, *, quote_service: object | None = None) -> RunResult:
    """Refresh the latest quotes (the daily job body)."""
    quotes = refresh_quotes(db, quote_service=quote_service)
    return RunResult(quotes_updated=len(quotes))
