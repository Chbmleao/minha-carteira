"""External daily series used by the return curve, kept in ``daily_series``.

``refresh`` is the entry point for everything fetched while a request waits: given
what the holdings need and since when, it brings every series up to date under the
freshness rules in :mod:`app.series.store` and never raises, so a provider outage
only leaves older data in place. The B3 price files are too large for that and are
filled in the background by :func:`app.series.b3.start_fill`. Readers then use
:func:`app.series.store.load`, which never touches the network.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import date as _date, datetime

from sqlalchemy.orm import Session

from app.series import b3, bcb, store, tesouro, yahoo

# Two first loads at once would fetch the same keys and both insert their series_meta rows.
_REFRESH_LOCK = threading.Lock()


@dataclass
class Providers:
    """Network clients, injectable so tests never reach a real provider."""

    yahoo: object = field(default_factory=yahoo.YahooClient)
    tesouro: object = field(default_factory=tesouro.TesouroClient)
    bcb: object = field(default_factory=bcb.BcbClient)
    b3: object = field(default_factory=b3.B3Client)


def refresh(
    db: Session,
    *,
    tickers: dict[str, _date],
    bonds: dict[str, _date],
    benchmarks_from: _date | None,
    providers: Providers,
    today: _date,
    now: datetime | None = None,
) -> dict[str, str | None]:
    """Fetch what is due; return the ``TD:`` key of each bond (``None`` if unknown).

    ``tickers`` and ``bonds`` map each asset to the first day it is needed.
    """
    now = now or store.utcnow()
    with _REFRESH_LOCK:
        if benchmarks_from is not None:
            yahoo.refresh_ibov(db, benchmarks_from, client=providers.yahoo, today=today, now=now)
            bcb.refresh_cdi(db, benchmarks_from, client=providers.bcb, today=today, now=now)
        for ticker, start in sorted(tickers.items()):
            yahoo.refresh_ticker(db, ticker, start, client=providers.yahoo, today=today, now=now)
        if not bonds:
            return {}
        return tesouro.refresh_bonds(db, bonds, client=providers.tesouro, today=today, now=now)
