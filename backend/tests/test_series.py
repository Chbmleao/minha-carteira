"""Daily series store: freshness, raw price storage and the three providers."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base
from app.series import bcb, store, tesouro, yahoo

NOW = datetime(2024, 3, 20, 12, 0)
TODAY = date(2024, 3, 20)  # a Wednesday


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _weekdays(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


class FakeYahoo:
    """Serves whatever closes/splits a test sets, the way yfinance adjusts them."""

    def __init__(self):
        self.closes: dict[str, dict[date, float]] = {}
        self.splits: dict[str, dict[date, float]] = {}
        self.calls: list[tuple[str, date, date]] = []
        self.fail = False

    def daily(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        if self.fail:
            raise RuntimeError("provider down")
        closes = {d: v for d, v in self.closes.get(symbol, {}).items() if start <= d <= end}
        splits = {d: v for d, v in self.splits.get(symbol, {}).items() if start <= d <= end}
        return closes, splits


def _refresh(db, client, start, *, today=TODAY, now=NOW, ticker="ABCD3"):
    yahoo.refresh_ticker(db, ticker, start, client=client, today=today, now=now)


def test_target_end_is_the_last_weekday_before_today():
    assert store.target_end(date(2024, 3, 20)) == date(2024, 3, 19)
    assert store.target_end(date(2024, 3, 18)) == date(2024, 3, 15)  # Monday -> Friday


def test_a_row_dated_today_is_never_stored(db):
    store.save(db, "IBOV", {date(2024, 3, 19): 100, TODAY: 101}, today=TODAY, now=NOW)
    assert store.load(db, "IBOV") == {date(2024, 3, 19): Decimal("100")}
    assert store.meta(db, "IBOV").covered_to == date(2024, 3, 19)


def test_an_older_needed_start_triggers_a_fetch_of_the_missing_head(db):
    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 1, 1), TODAY)}
    _refresh(db, client, date(2024, 3, 1))
    _refresh(db, client, date(2024, 2, 1), now=NOW + timedelta(hours=7))
    assert client.calls[-1] == ("ABCD3.SA", date(2024, 2, 1), date(2024, 2, 29))
    assert store.meta(db, "PX:ABCD3").covered_from == date(2024, 2, 1)


def test_an_empty_fetch_is_not_retried_within_six_hours(db):
    client = FakeYahoo()
    _refresh(db, client, date(2024, 3, 1))
    _refresh(db, client, date(2024, 3, 1), now=NOW + timedelta(hours=5))
    assert len(client.calls) == 1
    _refresh(db, client, date(2024, 3, 1), now=NOW + timedelta(hours=7))
    assert len(client.calls) == 2


def test_a_failed_fetch_keeps_stored_prices_and_splits(db):
    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 3, 1), TODAY)}
    client.splits["ABCD3.SA"] = {date(2024, 3, 11): 2.0}
    _refresh(db, client, date(2024, 3, 1))
    client.fail = True
    _refresh(db, client, date(2024, 3, 1), today=date(2024, 3, 22), now=NOW + timedelta(days=2))
    assert store.load(db, "SPLIT:ABCD3") == {date(2024, 3, 11): Decimal("2")}
    assert len(store.load(db, "PX:ABCD3")) == len(_weekdays(date(2024, 3, 1), date(2024, 3, 19)))
    assert store.meta(db, "PX:ABCD3").attempted_at == NOW + timedelta(days=2)


def test_covered_to_is_the_last_date_received_so_a_late_day_is_fetched_again(db):
    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 3, 1), date(2024, 3, 18))}
    _refresh(db, client, date(2024, 3, 1))
    assert store.meta(db, "PX:ABCD3").covered_to == date(2024, 3, 18)

    client.closes["ABCD3.SA"][date(2024, 3, 19)] = 11.0
    _refresh(db, client, date(2024, 3, 1), now=NOW + timedelta(hours=7))
    assert client.calls[-1] == ("ABCD3.SA", date(2024, 3, 19), date(2024, 3, 20))
    assert store.load(db, "PX:ABCD3")[date(2024, 3, 19)] == Decimal("11")


def test_a_split_after_the_cached_range_refetches_and_stored_values_stay_raw(db):
    client = FakeYahoo()
    before = _weekdays(date(2024, 3, 1), date(2024, 3, 8))
    client.closes["ABCD3.SA"] = {d: 20.0 for d in before}
    _refresh(db, client, date(2024, 3, 1), today=date(2024, 3, 11), now=NOW)

    # A 1:2 split on 03-11: yfinance now reports the earlier closes halved.
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 3, 1), TODAY)}
    client.splits["ABCD3.SA"] = {date(2024, 3, 11): 2.0}
    _refresh(db, client, date(2024, 3, 1), now=NOW + timedelta(days=1))

    assert client.calls[-1] == ("ABCD3.SA", date(2024, 3, 1), date(2024, 3, 20))
    stored = store.load(db, "PX:ABCD3")
    assert {stored[d] for d in before} == {Decimal("20")}
    assert stored[date(2024, 3, 11)] == Decimal("10")


def test_a_cached_row_is_never_multiplied_twice(db):
    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 3, 1), date(2024, 4, 5))}
    client.splits["ABCD3.SA"] = {date(2024, 3, 11): 2.0}
    _refresh(db, client, date(2024, 3, 1))
    first = store.load(db, "PX:ABCD3")
    _refresh(db, client, date(2024, 3, 1), today=date(2024, 4, 3), now=NOW + timedelta(days=14))
    later = store.load(db, "PX:ABCD3")
    assert client.calls[-1][1] == date(2024, 3, 20)  # only the tail was asked for
    assert all(later[d] == value for d, value in first.items())
    assert first[date(2024, 3, 8)] == Decimal("20")


def test_business_days_skip_holidays_missing_from_ibov_then_fall_back_to_weekdays(db):
    days = [d for d in _weekdays(date(2024, 3, 25), date(2024, 4, 5)) if d != date(2024, 3, 29)]
    store.save(db, "IBOV", {d: 100 for d in days}, today=TODAY + timedelta(days=30), now=NOW)
    calendar = store.business_days(db)
    assert calendar.add(date(2024, 3, 27), 2) == date(2024, 4, 1)
    assert calendar.previous(date(2024, 4, 1)) == date(2024, 3, 28)
    # Past the last stored date only weekends are skipped.
    assert calendar.add(date(2024, 4, 5), 1) == date(2024, 4, 8)
    assert store.business_days(db).is_business_day(date(2024, 4, 9))


def test_ibov_is_fetched_with_the_raw_symbol(db):
    client = FakeYahoo()
    client.closes["^BVSP"] = {date(2024, 3, 19): 125000.0}
    yahoo.refresh_ibov(db, date(2024, 3, 1), client=client, today=TODAY, now=NOW)
    assert client.calls == [("^BVSP", date(2024, 3, 1), date(2024, 3, 19))]
    assert store.load(db, "IBOV") == {date(2024, 3, 19): Decimal("125000")}


def test_yahoo_client_reads_closes_and_splits_and_drops_nan_rows():
    index = pd.DatetimeIndex(
        ["2024-03-18", "2024-03-19", "2024-03-20"], tz="America/Sao_Paulo"
    )
    frame = pd.DataFrame(
        {"Close": [10.0, 10.5, float("nan")], "Stock Splits": [0.0, 1.05, 0.0]}, index=index
    )

    class FakeTicker:
        def history(self, **kwargs):
            assert kwargs["auto_adjust"] is False
            return frame

    client = yahoo.YahooClient(ticker_factory=lambda symbol: FakeTicker())
    closes, splits = client.daily("ABCD3.SA", date(2024, 3, 18), date(2024, 3, 20))
    assert closes == {date(2024, 3, 18): 10.0, date(2024, 3, 19): 10.5}
    assert splits == {date(2024, 3, 19): 1.05}


_CSV = (
    "Tipo Titulo;Data Vencimento;Data Base;Taxa Compra Manha;Taxa Venda Manha;"
    "PU Compra Manha;PU Venda Manha;PU Base Manha\n"
    "Tesouro IPCA+;15/05/2035;18/03/2024;6,1;6,2;2000,10;1990,20;1990,20\n"
    "Tesouro IPCA+;15/05/2035;19/03/2024;6,1;6,2;2001,10;1991,25;1991,25\n"
    "Tesouro IPCA+ com Juros Semestrais;15/05/2035;19/03/2024;6,0;6,1;4000;3990;3990,50\n"
    "Tesouro Prefixado com Juros Semestrais;01/01/2033;19/03/2024;11;11,1;900;899;899,40\n"
    "Tesouro Selic;01/03/2029;19/03/2024;0,1;0,2;14000;13990;13990,00\n"
)


class FakeTesouro:
    def __init__(self):
        self.downloads = 0

    def prices(self):
        self.downloads += 1
        return tesouro.TesouroClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=_CSV))
        ).prices()


def test_tesouro_names_resolve_to_one_csv_bond_including_semiannual_coupons():
    table = FakeTesouro().prices()
    assert table[("Tesouro IPCA+", date(2035, 5, 15))][date(2024, 3, 19)] == 1991.25
    assert tesouro.resolve("Tesouro IPCA+ 2035", table) == ("Tesouro IPCA+", date(2035, 5, 15))
    assert tesouro.resolve("Tesouro Prefixado com Juros Semestrais 2033", table) == (
        "Tesouro Prefixado com Juros Semestrais",
        date(2033, 1, 1),
    )
    assert tesouro.resolve("Tesouro Selic 2031", table) is None


def test_only_held_bonds_are_stored_and_an_unknown_one_does_not_redownload(db):
    client = FakeTesouro()
    bonds = {"Tesouro IPCA+ 2035": date(2024, 3, 1), "Tesouro Selic 2031": date(2024, 3, 1)}
    keys = tesouro.refresh_bonds(db, bonds, client=client, today=TODAY, now=NOW)
    assert keys == {"Tesouro IPCA+ 2035": "TD:Tesouro IPCA+:2035-05-15", "Tesouro Selic 2031": None}
    assert store.load(db, "TD:Tesouro IPCA+:2035-05-15")[date(2024, 3, 19)] == Decimal("1991.25")
    assert store.meta(db, "TD:Tesouro Selic:2029-03-01") is None

    again = tesouro.refresh_bonds(db, bonds, client=client, today=TODAY, now=NOW + timedelta(hours=1))
    assert again == keys  # the stored key is found without the CSV
    assert client.downloads == 1


def test_cdi_is_asked_for_one_calendar_year_at_a_time_and_404_means_empty():
    requested = []

    def handler(request: httpx.Request):
        start, end = request.url.params["dataInicial"], request.url.params["dataFinal"]
        requested.append((start, end))
        if start.endswith("2023"):
            return httpx.Response(404, json={"erro": {"detail": "Value(s) not found"}})
        return httpx.Response(200, text=json.dumps([{"data": "02/01/2024", "valor": "0.043739"}]))

    client = bcb.BcbClient(transport=httpx.MockTransport(handler))
    rates = client.cdi(date(2023, 12, 30), date(2024, 1, 5))
    assert requested == [("30/12/2023", "31/12/2023"), ("01/01/2024", "05/01/2024")]
    assert rates == {date(2024, 1, 2): 0.043739}


def test_cdi_failure_keeps_stored_rates(db):
    class Down:
        def cdi(self, start, end):
            raise httpx.ConnectError("offline")

    store.save(db, "CDI", {date(2024, 3, 1): 0.04}, today=TODAY, now=NOW - timedelta(days=1))
    bcb.refresh_cdi(db, date(2024, 3, 1), client=Down(), today=TODAY, now=NOW)
    assert store.load(db, "CDI") == {date(2024, 3, 1): Decimal("0.04")}
    assert store.meta(db, "CDI").attempted_at == NOW


def test_an_empty_full_refetch_after_a_new_split_keeps_the_stored_history(db):
    client = FakeYahoo()
    before = _weekdays(date(2024, 3, 1), date(2024, 3, 8))
    client.closes["ABCD3.SA"] = {d: 20.0 for d in before}
    _refresh(db, client, date(2024, 3, 1), today=date(2024, 3, 11), now=NOW)

    replies = iter([({date(2024, 3, 11): 10.0}, {date(2024, 3, 11): 2.0}), ({}, {})])
    client.daily = lambda symbol, start, end: next(replies)
    _refresh(db, client, date(2024, 3, 1), now=NOW + timedelta(days=1))

    assert set(store.load(db, "PX:ABCD3")) == set(before)
    assert store.load(db, "SPLIT:ABCD3") == {}


def test_an_import_after_the_last_attempt_lifts_the_wait_for_an_older_range(db):
    from app.ingestion import service
    from tests.b3_files import movement, movimentacao

    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 1, 1), TODAY)}
    _refresh(db, client, date(2024, 3, 1))
    later = NOW + timedelta(hours=1)
    assert store.fetch_window(db, "PX:ABCD3", date(2024, 2, 1), today=TODAY, now=later) is None
    assert store.fetch_window(db, "PX:ABCD3", date(2024, 3, 1), today=TODAY, now=later) is None

    rows = [movement("01/02/2024", "Rendimento", "ABCD3 - EMPRESA S.A.", 1, 1.0, 1.0)]
    service.import_file(db, "movimentacao", movimentacao(rows), "movimentacao.xlsx")
    window = store.fetch_window(db, "PX:ABCD3", date(2024, 2, 1), today=TODAY, now=later)
    assert window == (date(2024, 2, 1), date(2024, 2, 29))
    # Only a newly needed older range skips the wait, not the tail.
    assert store.fetch_window(db, "PX:ABCD3", date(2024, 3, 1), today=TODAY, now=later) is None


def test_an_import_lets_a_newly_held_bond_download_without_waiting(db):
    from app.ingestion import service
    from tests.b3_files import movement, movimentacao

    client = FakeTesouro()
    tesouro.refresh_bonds(db, {"Tesouro Selic 2031": date(2024, 3, 1)}, client=client, today=TODAY, now=NOW)
    rows = [movement("01/03/2024", "Compra", "Tesouro IPCA+ 2035", 1, 1990.0, 1990.0)]
    service.import_file(db, "movimentacao", movimentacao(rows), "movimentacao.xlsx")

    bonds = {"Tesouro IPCA+ 2035": date(2024, 3, 1)}
    keys = tesouro.refresh_bonds(db, bonds, client=client, today=TODAY, now=NOW + timedelta(hours=1))
    assert keys == {"Tesouro IPCA+ 2035": "TD:Tesouro IPCA+:2035-05-15"}
    assert client.downloads == 2


def test_a_start_with_no_data_point_is_not_fetched_again_every_day(db):
    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 1, 1), TODAY)}
    _refresh(db, client, date(2024, 3, 2), today=date(2024, 3, 12), now=NOW)  # a Saturday
    _refresh(db, client, date(2024, 3, 2), now=NOW + timedelta(days=1))
    assert client.calls[-1] == ("ABCD3.SA", date(2024, 3, 12), date(2024, 3, 20))


def test_educa_and_renda_names_do_not_resolve_by_year():
    bonds = [("Tesouro Educa+", date(2030, 12, 15)), ("Tesouro Renda+ Aposentadoria Extra", date(2049, 12, 15))]
    assert tesouro.resolve("Tesouro Educa+ 2030", bonds) is None
    assert tesouro.resolve("Tesouro Renda+ Aposentadoria Extra 2030", bonds) is None


def test_a_split_dated_today_is_undone_in_the_closes_stored_today(db):
    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 3, 11), TODAY)}
    client.splits["ABCD3.SA"] = {TODAY: 2.0}
    _refresh(db, client, date(2024, 3, 11))
    assert store.load(db, "PX:ABCD3")[date(2024, 3, 19)] == Decimal("20")


def _closes_from(*values):
    days = _weekdays(date(2024, 3, 1), date(2024, 3, 29))
    return {day: Decimal(value) for day, value in zip(days, values)}


def test_a_three_day_run_of_closes_100x_too_low_is_dropped():
    closes = _closes_from("110", "110.13", "1.07", "1.07", "1.06", "109.58")
    good = yahoo.drop_bad_closes(closes, {})
    assert sorted(good.values()) == [Decimal("109.58"), Decimal("110"), Decimal("110.13")]


def test_a_close_far_off_next_to_a_split_is_kept():
    closes = _closes_from("100", "100", "10", "100")
    split_day = sorted(closes)[2]
    assert yahoo.drop_bad_closes(closes, {split_day: Decimal("10")}) == closes
    assert len(yahoo.drop_bad_closes(closes, {})) == 3


def test_a_permanent_level_change_is_kept():
    closes = _closes_from("100", "100", "10", "11", "10", "12", "11", "10", "11")
    assert yahoo.drop_bad_closes(closes, {}) == closes


def test_the_first_and_last_closes_are_kept_without_a_neighbour_on_both_sides():
    for closes in (_closes_from("1", "100", "100"), _closes_from("100", "100", "1")):
        assert yahoo.drop_bad_closes(closes, {}) == closes


def test_a_position_import_lifts_the_wait_for_an_older_range(db):
    from app.ingestion import service
    from tests.b3_files import posicao

    client = FakeYahoo()
    client.closes["ABCD3.SA"] = {d: 10.0 for d in _weekdays(date(2024, 1, 1), TODAY)}
    _refresh(db, client, date(2024, 3, 1))
    later = NOW + timedelta(hours=1)

    content = posicao([("ABCD3", 1, 10.0)])
    service.import_file(db, "posicao", content, "posicao-2024-03-19.xlsx")
    window = store.fetch_window(db, "PX:ABCD3", date(2024, 2, 1), today=TODAY, now=later)
    assert window == (date(2024, 2, 1), date(2024, 2, 29))
