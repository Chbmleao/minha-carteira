"""``GET /api/portfolio/returns`` end to end, with every provider stubbed."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api import returns as returns_api
from app.db import get_db
from app.ingestion import service
from app.main import app
from app.models import Base
from app.portfolio import reconciliation
from app.series import Providers, b3
from tests.b3_files import movement, movimentacao, negociacao, posicao, trade

TODAY = date(2024, 6, 12)  # Wednesday
NOW = datetime(2024, 6, 12, 12, 0)
STOCK = "WXYZ3 - EMPRESA TESTE S.A."


def _weekdays(start: date, end: date) -> list[date]:
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    return [d for d in days if d.weekday() < 5]


class FakeYahoo:
    def __init__(self, closes=None):
        self.closes: dict[str, dict[date, float]] = closes or {}
        self.fail = False
        self.calls = 0

    def daily(self, symbol, start, end):
        self.calls += 1
        if self.fail:
            raise RuntimeError("yfinance down")
        series = self.closes.get(symbol, {})
        return {d: v for d, v in series.items() if start <= d <= end}, {}


class FakeTesouro:
    def __init__(self):
        self.fail = False

    def prices(self):
        if self.fail:
            raise RuntimeError("Tesouro Transparente down")
        return {}


class FakeBcb:
    def __init__(self, rates=None):
        self.rates = rates or {}
        self.fail = False

    def cdi(self, start, end):
        if self.fail:
            raise RuntimeError("SGS down")
        return {d: v for d, v in self.rates.items() if start <= d <= end}


class FakeB3:
    """Down by default: an empty file would mark its months as covered.

    With ``price`` set, every ticker closes at it on each weekday. A download waits
    while ``gate`` is cleared.
    """

    def __init__(self):
        self.price = None
        self.calls = []
        self.gate = threading.Event()
        self.gate.set()

    def closes(self, month, tickers):
        self.calls.append(month)
        assert self.gate.wait(5)
        if self.price is None:
            raise RuntimeError("B3 down")
        days = [d for d in _weekdays(month, month + timedelta(days=30)) if d.month == month.month]
        return {t: {d: Decimal(self.price) for d in days} for t in tickers}


def _wait_for_fill():
    assert b3._FILL_LOCK.acquire(timeout=5), "the fill never released its lock"
    b3._FILL_LOCK.release()


def _market(end=TODAY - timedelta(days=1)):
    days = _weekdays(date(2023, 1, 2), end)
    yahoo = FakeYahoo(
        {
            "^BVSP": {d: 100000.0 + 10 * i for i, d in enumerate(days)},
            "WXYZ3.SA": {d: 10.0 + 0.01 * i for i, d in enumerate(days)},
        }
    )
    return Providers(
        yahoo=yahoo, tesouro=FakeTesouro(), bcb=FakeBcb({d: 0.04 for d in days}), b3=FakeB3()
    )


@pytest.fixture()
def engine(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'returns.db'}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def db(engine):
    session: Session = sessionmaker(bind=engine, future=True)()
    try:
        yield session
    finally:
        session.close()


class Clock:
    def __init__(self):
        self.today, self.now = TODAY, NOW

    def advance(self, days):
        self.today += timedelta(days=days)
        self.now += timedelta(days=days)


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def providers():
    return _market()


@pytest.fixture()
def client(engine, providers, clock, monkeypatch):
    monkeypatch.setattr(b3, "_halted_at", None)
    factory = sessionmaker(bind=engine, future=True)

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override
    app.dependency_overrides[returns_api.get_session_factory] = lambda: factory
    app.dependency_overrides[returns_api.get_providers] = lambda: providers
    app.dependency_overrides[returns_api.get_today] = lambda: clock.today
    app.dependency_overrides[returns_api.get_now] = lambda: clock.now
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        providers.b3.gate.set()
        _wait_for_fill()


def _import(db, trades=(), moves=(), position=None, name="posicao-2024-06-07-10-00-00.xlsx"):
    if trades:
        service.import_file(db, "transactions", negociacao(list(trades)), "negociacao.xlsx")
    if moves:
        service.import_file(db, "movimentacao", movimentacao(list(moves)), "movimentacao.xlsx")
    if position is not None:
        service.import_file(db, "posicao", position, name)


BUY = trade("01/02/2024", "WXYZ3", 100, 10.0)
DIVIDEND = movement("15/04/2024", "Dividendo", STOCK, 100, 0.5, 50.0)


def _get(client, period="12m"):
    response = client.get("/api/portfolio/returns", params={"period": period})
    assert response.status_code == 200, response.text
    return response.json()


def test_not_ready_until_both_exports_are_imported(client, db):
    _import(db, [BUY])
    body = _get(client)
    assert body["ready"] is False
    assert body["history_loading"] is False
    assert body["points"] == []
    assert body["metrics"] is None


def test_shape_without_a_posicao(client, db):
    _import(db, [BUY], [DIVIDEND])
    body = _get(client)
    assert set(body) == {
        "ready", "as_of", "base_date", "points", "metrics", "excluded",
        "unpriced", "adjustments", "reconciled_with", "history_loading",
    }
    assert body["ready"] is True
    assert body["as_of"] == "2024-06-11"
    # History shorter than 12 months: every line starts the day before the first buy.
    assert body["base_date"] == "2024-01-31"
    assert body["points"][0] == {
        "date": "2024-01-31", "wallet_pct": 0.0, "cdi_pct": 0.0, "ibov_pct": 0.0
    }
    assert set(body["metrics"]) == {"twr", "cdi", "pct_of_cdi", "ibov", "gain"}
    assert body["metrics"]["twr"] > 0
    assert body["metrics"]["cdi"] > 0
    assert body["reconciled_with"] is None
    assert body["adjustments"] == []
    assert body["excluded"] == {"value": 0.0, "pct": 0.0}
    assert body["unpriced"] == []


def test_adjustments_and_excluded_fixed_income_with_a_posicao(client, db):
    _import(
        db,
        [BUY],
        [DIVIDEND],
        posicao([(STOCK, 110, 1210)], renda_fixa=[("CDB - BANCO TESTE S/A", 1, 500)]),
    )
    body = _get(client)
    assert body["reconciled_with"] == "2024-06-06"
    assert body["adjustments"] == [
        {
            "ticker": "WXYZ3",
            "date": "2024-06-06",
            "quantity": 10.0,
            "reason": "diferença com a Posição da B3",
        }
    ]
    assert body["excluded"]["value"] == 500.0
    assert 0 < body["excluded"]["pct"] < 1


def test_failing_providers_still_answer_with_nulls_and_unpriced(client, db, providers):
    for source in (providers.yahoo, providers.tesouro, providers.bcb):
        source.fail = True
    _import(
        db,
        [BUY],
        [DIVIDEND, movement("05/02/2024", "Compra", "Tesouro IPCA+ 2035", 0.5, 2000.0, 1000.0)],
    )
    body = _get(client)
    assert body["metrics"]["cdi"] is None
    assert body["metrics"]["ibov"] is None
    assert body["metrics"]["pct_of_cdi"] is None
    assert body["points"][-1]["cdi_pct"] is None and body["points"][-1]["ibov_pct"] is None
    assert body["unpriced"] == ["Tesouro IPCA+ 2035", "WXYZ3"]
    assert len(body["points"]) > 1


def test_the_chart_advances_when_the_clock_moves(client, db, clock, providers):
    _import(db, [BUY], [DIVIDEND])
    assert _get(client)["as_of"] == "2024-06-11"
    calls = providers.yahoo.calls

    clock.advance(7)  # Wednesday 2024-06-19
    fresh = _market(end=clock.today - timedelta(days=1))
    providers.yahoo.closes, providers.bcb.rates = fresh.yahoo.closes, fresh.bcb.rates
    body = _get(client)
    assert providers.yahoo.calls > calls
    assert body["as_of"] == "2024-06-18"
    assert body["points"][-1]["ibov_pct"] is not None


def test_since_inception_is_monthly_and_keeps_the_base_point(client, db):
    _import(db, [trade("15/03/2023", "WXYZ3", 100, 10.0)], [DIVIDEND])
    points = _get(client, "all")["points"]
    assert points[0] == {"date": "2023-03-14", "wallet_pct": 0.0, "cdi_pct": 0.0, "ibov_pct": 0.0}
    assert points[1]["date"] == "2023-03-31"
    assert points[-1]["date"] == "2024-06-11"
    assert len(points) == 17


def test_a_merger_closes_the_old_fund_and_opens_the_new_one_with_no_return(client, db, providers):
    old, new = "OLDF11 - FUNDO ANTIGO FII", "NEWF11 - FUNDO NOVO FII"
    merger = date(2024, 3, 6)
    providers.yahoo.closes["NEWF11.SA"] = {d: 10.0 for d in _weekdays(date(2024, 1, 1), TODAY)}
    _import(
        db,
        [trade("01/02/2024", "OLDF11", 100, 10.0)],
        [
            movement("06/03/2024", "Atualização", old, 100),
            movement("06/03/2024", "Atualização", new, 100),
            movement("12/03/2024", "Resgate", old, 100, 0.05, 5.0),
        ],
        posicao([(new, 100, 1000)]),
    )
    body = _get(client)
    wallet = {p["date"]: p["wallet_pct"] for p in body["points"]}
    assert wallet["2024-03-06"] == wallet["2024-03-05"] == 0.0
    assert wallet["2024-03-12"] == pytest.approx(0.005)

    rebuilt = reconciliation.reconcile(db).holdings
    for day in (merger - timedelta(days=1), merger):
        quantities = rebuilt.quantities_on(day)
        assert len(quantities) == 1  # never both funds on the same day
    assert rebuilt.quantities_on(merger) == {"NEWF11": Decimal("100")}
    assert body["unpriced"] == ["OLDF11"]


def test_a_renamed_ticker_is_priced_from_the_new_symbol_when_the_old_has_none(client, db, providers):
    days = _weekdays(date(2024, 1, 1), TODAY)
    providers.yahoo.closes["NEWB3.SA"] = {d: 10.0 + 0.1 * i for i, d in enumerate(days)}
    _import(
        db,
        [trade("01/02/2024", "OLDA3", 100, 13.0)],
        [
            movement("02/02/2024", "Transferência - Liquidação", "OLDA3 - EMPRESA ANTIGA S/A", 100),
            movement("20/05/2024", "Transferência", "NEWB3 - EMPRESA ANTIGA S.A.", 100),
        ],
        posicao([("NEWB3 - EMPRESA NOVA S.A.", 100, 2000)]),
    )
    body = _get(client)
    assert body["adjustments"] == [
        {"ticker": "OLDA3", "date": "2024-05-20", "quantity": 100.0, "reason": "renomeado para NEWB3"}
    ]
    assert body["unpriced"] == []
    wallet = {p["date"]: p["wallet_pct"] for p in body["points"]}
    # The old code had no closes of its own, yet March moves with the new code's price.
    assert wallet["2024-03-29"] > wallet["2024-03-01"]


def test_with_series_stored_since_inception_is_fast_even_when_providers_fail(client, db, providers):
    tickers = [f"T{i:03d}3" for i in range(25)]
    days = _weekdays(date(2020, 1, 1), TODAY)
    for ticker in tickers:
        providers.yahoo.closes[f"{ticker}.SA"] = {d: 10.0 + 0.001 * i for i, d in enumerate(days)}
    providers.yahoo.closes["^BVSP"] = {d: 100000.0 + i for i, d in enumerate(days)}
    providers.bcb.rates = {d: 0.04 for d in days}
    _import(
        db,
        [trade("02/01/2020", t, 100, 10.0) for t in tickers],
        [movement("15/04/2024", "Dividendo", f"{tickers[0]} - EMPRESA", 1, 1, 1.0)],
    )
    providers.b3.price = 10
    _get(client, "all")
    _wait_for_fill()
    for source in (providers.yahoo, providers.tesouro, providers.bcb):
        source.fail = True
    started = time.perf_counter()
    body = _get(client, "all")
    assert time.perf_counter() - started < 2
    assert body["history_loading"] is False
    assert body["metrics"]["twr"] > 0


def test_a_first_trade_after_as_of_answers_with_an_empty_chart(client, db, clock):
    clock.today, clock.now = date(2024, 6, 17), datetime(2024, 6, 17, 12, 0)  # Monday
    _import(
        db,
        [trade("17/06/2024", "WXYZ3", 100, 10.0)],
        [movement("17/06/2024", "Transferência - Liquidação", STOCK, 100)],
    )
    body = _get(client)
    assert body["ready"] is True
    assert body["as_of"] == "2024-06-14"
    assert body["points"] == []


def test_not_ready_with_only_the_movimentacao(client, db):
    _import(db, moves=[DIVIDEND])
    assert _get(client)["ready"] is False


def test_cdi_is_null_when_its_stored_rows_start_after_the_base(client, db, providers):
    from app.series import store

    providers.bcb.fail = True
    rates = {d: 0.04 for d in _weekdays(date(2024, 3, 1), TODAY - timedelta(days=1))}
    store.save(db, "CDI", rates, today=TODAY, now=NOW - timedelta(days=1))
    _import(db, [BUY], [DIVIDEND])
    body = _get(client, "all")
    assert body["metrics"]["cdi"] is None
    assert body["metrics"]["pct_of_cdi"] is None
    assert body["metrics"]["ibov"] is not None


def test_a_bond_is_valued_from_its_stored_pu(client, db, providers):
    days = _weekdays(date(2023, 1, 2), TODAY - timedelta(days=1))
    table = {("Tesouro IPCA+", date(2035, 5, 15)): {d: 2000.0 + i for i, d in enumerate(days)}}
    providers.tesouro.prices = lambda: table
    bond = movement("01/02/2024", "Compra", "Tesouro IPCA+ 2035", 1, 2000.0, 2000.0)
    _import(db, [BUY], [bond])
    body = _get(client, "all")
    assert body["unpriced"] == []
    assert body["metrics"]["twr"] > 0


def test_selling_unpriced_shares_with_no_buy_adds_no_gain(client, db):
    _import(db, [BUY, trade("15/03/2024", "ABCD11", 100, 50.0, sell=True)], [DIVIDEND])
    body = _get(client, "all")
    assert body["metrics"]["gain"] < 1000


def test_a_sale_with_no_buy_is_valued_at_its_own_close_when_the_ticker_is_bought_later(
    client, db, providers
):
    providers.yahoo.closes["WXYZ3.SA"] = {
        d: 10.0 if d < date(2024, 4, 1) else 20.0 for d in _weekdays(date(2023, 1, 2), TODAY)
    }
    _import(
        db,
        [
            trade("01/02/2024", "WXYZ3", 100, 10.0, sell=True),
            trade("02/05/2024", "WXYZ3", 100, 20.0),
        ],
        [movement("20/05/2024", "Dividendo", STOCK, 100, 0.5, 50.0)],
    )
    metrics = _get(client, "all")["metrics"]
    assert abs(metrics["gain"] - 50) < 1
    assert metrics["twr"] > 0


def test_the_first_answer_does_not_wait_for_b3_and_the_next_ones_use_its_prices(
    client, db, providers
):
    providers.b3.price = 50
    providers.b3.gate.clear()
    _import(db, [BUY], [DIVIDEND])
    first = _get(client, "all")
    assert first["history_loading"] is True
    second = _get(client, "month")
    assert second["history_loading"] is True

    providers.b3.gate.set()
    _wait_for_fill()
    # The second request started no fill of its own.
    assert providers.b3.calls == [date(2024, m, 1) for m in range(2, 6)]
    last = _get(client, "all")
    assert last["history_loading"] is False
    assert last["metrics"]["twr"] != first["metrics"]["twr"]
    assert _get(client, "all") == last
    assert len(providers.b3.calls) == 4


def test_a_fill_that_ends_after_the_valuation_still_asks_for_one_more_request(
    client, db, providers, monkeypatch
):
    providers.b3.price = 50
    providers.b3.gate.clear()
    _import(db, [BUY], [DIVIDEND])
    first = _get(client, "all")

    load = returns_api.evolution.load

    def load_then_finish_the_fill(*args, **kwargs):
        loaded = load(*args, **kwargs)
        providers.b3.gate.set()
        _wait_for_fill()
        return loaded

    with monkeypatch.context() as patch:
        patch.setattr(returns_api.evolution, "load", load_then_finish_the_fill)
        during = _get(client, "all")
    assert during["history_loading"] is True
    assert during["metrics"] == first["metrics"]

    after = _get(client, "all")
    assert after["history_loading"] is False
    assert after["metrics"] != first["metrics"]


def test_a_fill_that_starts_and_ends_during_a_request_still_asks_for_one_more(
    client, db, providers, monkeypatch
):
    providers.b3.price = 50
    _import(db, [BUY], [DIVIDEND])
    load = returns_api.evolution.load

    def load_then_let_another_request_fill(*args, **kwargs):
        loaded = load(*args, **kwargs)
        monkeypatch.setattr(returns_api.evolution, "load", load)
        assert _get(client, "12m")["history_loading"] is True
        _wait_for_fill()
        return loaded

    monkeypatch.setattr(returns_api.evolution, "load", load_then_let_another_request_fill)
    during = _get(client, "all")
    after = _get(client, "all")
    assert during["metrics"] != after["metrics"]
    assert during["history_loading"] is True
    assert after["history_loading"] is False


def test_b3_down_keeps_the_yahoo_curve_and_waits_six_hours(client, db, providers, clock):
    _import(db, [BUY], [DIVIDEND])
    first = _get(client, "all")
    _wait_for_fill()
    assert len(providers.b3.calls) == 2

    clock.now += timedelta(hours=5)
    again = _get(client, "all")
    assert again["history_loading"] is False
    assert again["metrics"] == first["metrics"]
    assert again["metrics"]["twr"] > 0
    assert len(providers.b3.calls) == 2

    clock.now += timedelta(hours=1)
    assert _get(client, "all")["history_loading"] is True
    _wait_for_fill()
    assert len(providers.b3.calls) == 4


def test_an_import_during_a_fill_gets_its_own_fill_afterwards(client, db, providers):
    providers.b3.price = 50
    providers.b3.gate.clear()
    _import(db, [BUY], [DIVIDEND])
    _get(client)
    _import(db, [BUY, trade("15/03/2024", "ABCD11", 10, 50.0)])
    assert _get(client)["history_loading"] is True
    providers.b3.gate.set()
    _wait_for_fill()
    assert len(providers.b3.calls) == 4

    assert _get(client)["history_loading"] is True
    _wait_for_fill()
    assert providers.b3.calls[4:] == [date(2024, m, 1) for m in range(3, 6)]
    assert _get(client)["history_loading"] is False
