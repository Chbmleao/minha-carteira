"""CDI daily rate from the Banco Central SGS API (series 12).

Each row is the rate in % for one business day, accruing from that day to the
next. SGS caps the range a single request may cover, so history is asked for one
calendar year at a time. A range with no business day in it comes back as HTTP
404 ("Value(s) not found"), which is an empty answer rather than a failure.
"""

from __future__ import annotations

import logging
from datetime import date as _date, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from app.series import store

logger = logging.getLogger(__name__)

CDI_KEY = "CDI"
SGS_URL = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.12/dados"


class BcbClient:
    def __init__(self, *, timeout: float = 30.0, transport=None):
        self.timeout = timeout
        # Injectable for tests (httpx.MockTransport).
        self._transport = transport

    def cdi(self, start: _date, end: _date) -> dict[_date, float]:
        rates: dict[_date, float] = {}
        with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
            chunk_start = start
            while chunk_start <= end:
                chunk_end = min(end, _date(chunk_start.year, 12, 31))
                response = client.get(
                    SGS_URL,
                    params={
                        "formato": "json",
                        "dataInicial": chunk_start.strftime("%d/%m/%Y"),
                        "dataFinal": chunk_end.strftime("%d/%m/%Y"),
                    },
                )
                if response.status_code != 404:
                    response.raise_for_status()
                    for item in response.json():
                        day = datetime.strptime(item["data"], "%d/%m/%Y").date()
                        rates[day] = float(item["valor"])
                chunk_start = chunk_end + timedelta(days=1)
        return rates


def refresh_cdi(
    db: Session, start: _date, *, client: BcbClient, today: _date, now: datetime
) -> None:
    window = store.fetch_window(db, CDI_KEY, start, today=today, now=now)
    if window is None:
        return
    try:
        rates = client.cdi(*window)
    except Exception as exc:  # noqa: BLE001 - any failure keeps what is stored
        logger.warning("CDI fetch failed: %s", exc)
        store.mark_attempt(db, CDI_KEY, now)
        return
    store.save(db, CDI_KEY, rates, today=today, now=now, start=window[0])
