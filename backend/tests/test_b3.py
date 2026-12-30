"""B3 monthly price files: parsing, download and background fill, synthetic files only."""

from __future__ import annotations

import io
import sqlite3
import threading
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base
from app.series import b3, store
from tests.b3_files import cotahist, quote_line

DAY = date(2024, 3, 4)
TODAY = date(2024, 4, 10)
NOW = datetime(2024, 4, 10, 12, 0)
JAN, FEB, MAR, APR = (date(2024, m, 1) for m in range(1, 5))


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


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'b3.db'}",
        connect_args={"check_same_thread": False, "timeout": 0.2},
        future=True,
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, future=True)
    _wait()
    engine.dispose()


@pytest.fixture()
def db(factory):
    with factory() as session:
        yield session


@pytest.fixture(autouse=True)
def not_halted(monkeypatch):
    monkeypatch.setattr(b3, "_halted_at", None)


class FakeB3:
    """One close of 10 on the first of the month for each ticker in ``traded``."""

    def __init__(self, *traded, failing=()):
        self.traded = traded
        self.failing = set(failing)
        self.calls: list[tuple[date, set[str]]] = []

    def closes(self, month, tickers):
        self.calls.append((month, set(tickers)))
        if month in self.failing:
            raise RuntimeError("404")
        return {t: {month: Decimal("10")} for t in self.traded if t in tickers}

    @property
    def months(self):
        return [month for month, _ in self.calls]


def _wait():
    assert b3._FILL_LOCK.acquire(timeout=5), "the fill never released its lock"
    b3._FILL_LOCK.release()


def _start(db, factory, client, needed, *, now=NOW):
    return b3.start_fill(
        db, needed, client=client, session_factory=factory, today=TODAY, now=now
    )


def _fill(db, factory, client, needed, *, now=NOW):
    started = _start(db, factory, client, needed, now=now)
    _wait()
    return started


def test_months_between_crosses_a_year():
    assert b3.months_between(date(2023, 12, 31), date(2024, 2, 1)) == {date(2023, 12, 1), JAN, FEB}


def test_the_current_month_is_never_due(db):
    assert b3.due_months(db, {"WXYZ3": {MAR, APR}}, today=TODAY, now=NOW) == {MAR: {"WXYZ3"}}


def test_a_month_is_downloaded_once_for_all_its_tickers_oldest_first(db, factory):
    client = FakeB3("WXYZ3", "ABCD11")
    assert _fill(db, factory, client, {"WXYZ3": {MAR, FEB}, "ABCD11": {MAR}})
    assert client.calls == [(FEB, {"WXYZ3"}), (MAR, {"WXYZ3", "ABCD11"})]
    assert store.load(db, "B3:WXYZ3") == {FEB: Decimal("10"), MAR: Decimal("10")}
    assert store.load(db, "B3:ABCD11") == {MAR: Decimal("10")}


def test_a_month_with_no_trades_is_covered_and_never_downloaded_again(db, factory):
    client = FakeB3()
    _fill(db, factory, client, {"WXYZ3": {FEB}})
    info = store.meta(db, "B3:WXYZ3:2024-02")
    assert (info.covered_from, info.covered_to) == (FEB, date(2024, 2, 29))
    assert b3.covered_months(db) == {"WXYZ3": {FEB}}
    assert not _fill(db, factory, client, {"WXYZ3": {FEB}}, now=NOW + timedelta(days=30))
    assert client.months == [FEB]


def test_a_new_ticker_makes_only_its_own_months_due(db, factory):
    _fill(db, factory, FakeB3(), {"WXYZ3": {JAN, FEB, MAR}})
    needed = {"WXYZ3": {JAN, FEB, MAR}, "ABCD11": {FEB}}
    assert b3.due_months(db, needed, today=TODAY, now=NOW) == {FEB: {"ABCD11"}}


def test_one_failed_month_does_not_stop_the_rest_and_waits_six_hours(db, factory):
    client = FakeB3("WXYZ3", failing=[FEB])
    needed = {"WXYZ3": {JAN, FEB, MAR}}
    _fill(db, factory, client, needed)
    assert client.months == [JAN, FEB, MAR]
    assert b3.covered_months(db) == {"WXYZ3": {JAN, MAR}}
    early, late = NOW + timedelta(hours=5), NOW + timedelta(hours=6)
    assert b3.due_months(db, needed, today=TODAY, now=early) == {}
    assert b3.due_months(db, needed, today=TODAY, now=late) == {FEB: {"WXYZ3"}}


def test_two_failures_in_a_row_stop_the_fill_and_mark_what_is_left(db, factory):
    december = date(2023, 12, 1)
    client = FakeB3("WXYZ3", failing=[JAN, FEB])
    needed = {"WXYZ3": {december, JAN, FEB, MAR}}
    _fill(db, factory, client, needed)
    assert client.months == [december, JAN, FEB]
    assert store.load(db, "B3:WXYZ3") == {december: Decimal("10")}
    assert b3.due_months(db, needed, today=TODAY, now=NOW) == {}
    assert store.meta(db, "B3:WXYZ3:2024-03").covered_from is None


def test_a_month_that_fails_to_save_is_rolled_back_and_marked(db, factory):
    class BadPrice(FakeB3):
        def closes(self, month, tickers):
            super().closes(month, tickers)
            return {"ABCD11": {month: Decimal("1")}, "WXYZ3": {month: "not a price"}}

    _fill(db, factory, BadPrice(), {"WXYZ3": {FEB}, "ABCD11": {FEB}})
    assert store.load(db, "B3:ABCD11") == {}
    assert b3.covered_months(db) == {}
    assert store.meta(db, "B3:ABCD11:2024-02").attempted_at == NOW
    assert not b3._FILL_LOCK.locked()


def test_a_failure_that_cannot_be_saved_halts_new_fills_for_six_hours(db, factory, tmp_path):
    blocker = sqlite3.connect(tmp_path / "b3.db", isolation_level=None)
    client = FakeB3("WXYZ3")
    needed = {"WXYZ3": {FEB}}
    blocker.execute("BEGIN IMMEDIATE")
    assert _fill(db, factory, client, needed)
    blocker.execute("ROLLBACK")
    blocker.close()
    assert b3.due_months(db, needed, today=TODAY, now=NOW) == {FEB: {"WXYZ3"}}
    assert not _fill(db, factory, client, needed, now=NOW + timedelta(hours=5))
    assert client.months == [FEB]
    assert _fill(db, factory, client, needed, now=NOW + timedelta(hours=6))
    assert b3.covered_months(db) == {"WXYZ3": {FEB}}


def test_only_one_fill_runs_and_no_transaction_is_open_while_downloading(db, factory):
    entered, release = threading.Event(), threading.Event()

    class Slow(FakeB3):
        def closes(self, month, tickers):
            entered.set()
            assert release.wait(5)
            return super().closes(month, tickers)

    client, second = Slow("WXYZ3"), FakeB3("ABCD11")
    try:
        assert _start(db, factory, client, {"WXYZ3": {FEB, MAR}})
        assert entered.wait(5)
        assert b3._FILL_LOCK.locked()
        assert _start(db, factory, second, {"ABCD11": {FEB}})
        # Would hit the 0.2 s lock timeout if the fill held a write transaction.
        store.save(db, "IBOV", {DAY: 100}, today=TODAY, now=NOW)
    finally:
        release.set()
    _wait()
    assert second.calls == []
    assert client.months == [FEB, MAR]


def test_a_thread_that_cannot_start_frees_the_lock(db, factory, monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    assert not _start(db, factory, FakeB3(), {"WXYZ3": {FEB}})
    assert not b3._FILL_LOCK.locked()
