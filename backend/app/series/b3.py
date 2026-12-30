"""Official B3 closes from the monthly COTAHIST files.

Each file lists every trade day of one finished month for the whole market, so
only the lines of the wanted tickers are kept. Closes are the raw prices traded
that day, never adjusted for later splits. The file of a month that is still open
does not exist yet and answers 404.
"""

from __future__ import annotations

import tempfile
import zipfile
from collections import defaultdict
from datetime import date as _date, datetime
from decimal import Decimal

import httpx

BASE_URL = "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

_QUOTE_LINE = b"01"
_CASH_MARKET = b"010"

Closes = dict[str, dict[_date, Decimal]]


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
