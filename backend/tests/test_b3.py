"""B3 monthly price files: parsing and download, with synthetic files only."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.series import b3
from tests.b3_files import cotahist, quote_line

DAY = date(2024, 3, 4)


def _read(lines, *tickers):
    return b3.read_closes(io.BytesIO(cotahist(lines)), set(tickers))


def test_only_cash_market_lines_of_the_wanted_tickers_are_read():
    closes = _read(
        [
            quote_line(DAY, "WXYZ3", "12.34"),
            quote_line(date(2024, 3, 5), "WXYZ3", "12.50"),
            quote_line(DAY, "WXYZ3T", "99.00", market="030"),
            quote_line(DAY, "WXYZ3", "77.00", market="020"),
            quote_line(DAY, "WXYZ3F", "12.40", market="020"),
            quote_line(DAY, "OTHR4", "5.00"),
            quote_line(DAY, "ABCD11", "101.01", bdi="08"),
        ],
        "WXYZ3",
        "ABCD11",
        "NONE3",
    )
    assert closes == {
        "WXYZ3": {DAY: Decimal("12.34"), date(2024, 3, 5): Decimal("12.50")},
        "ABCD11": {DAY: Decimal("101.01")},
    }


def test_a_price_quoted_per_thousand_shares_is_divided():
    closes = _read([quote_line(DAY, "WXYZ3", "12.34", factor=1000)], "WXYZ3")
    assert closes == {"WXYZ3": {DAY: Decimal("0.01234")}}


def test_a_damaged_file_raises():
    content = cotahist([quote_line(DAY, "WXYZ3", "12.34")] * 200, compression=zipfile.ZIP_STORED)
    with pytest.raises(zipfile.BadZipFile):
        b3.read_closes(io.BytesIO(content[: len(content) // 2]), {"WXYZ3"})
    # Same size, one character changed: only the CRC can tell.
    at = content.rindex(b"WXYZ3")
    flipped = content[:at] + b"WXYZ4" + content[at + 5 :]
    with pytest.raises(zipfile.BadZipFile):
        b3.read_closes(io.BytesIO(flipped), {"WXYZ3"})


def test_the_client_asks_for_one_monthly_file_and_no_ticker():
    urls = []

    def handler(request: httpx.Request):
        urls.append(str(request.url))
        assert request.headers["User-Agent"].startswith("Mozilla/")
        return httpx.Response(200, content=cotahist([quote_line(DAY, "WXYZ3", "12.34")]))

    client = b3.B3Client(transport=httpx.MockTransport(handler))
    assert client.closes(date(2024, 3, 1), {"WXYZ3"}) == {"WXYZ3": {DAY: Decimal("12.34")}}
    assert urls == [f"{b3.BASE_URL}COTAHIST_M032024.ZIP"]


def test_a_month_not_published_yet_raises():
    transport = httpx.MockTransport(lambda request: httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        b3.B3Client(transport=transport).closes(date(2024, 3, 1), {"WXYZ3"})
