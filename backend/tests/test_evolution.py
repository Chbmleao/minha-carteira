"""Daily valuation of the rebuilt holdings and the return math over it.

Synthetic exports and stored closes only; the endpoint and the providers are
covered in ``test_returns_api.py``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ingestion import service
from app.models import Base, DailySeries, SeriesMeta
from app.portfolio import evolution, holdings
from app.portfolio.evolution import DailyValue, downsample, forward_filled_prices, value_holdings
from app.portfolio.returns import (
    absolute_gain,
    period_base,
    period_returns,
    simple_return,
    time_weighted_return,
    xirr,
)
from app.series import Providers, b3, store
from app.series.store import BusinessDays
from tests.b3_files import movement, movimentacao, negociacao, posicao, trade

WEEKDAYS = BusinessDays(set(), None, None)
STOCK = "WXYZ3 - EMPRESA TESTE S.A."
NOW = datetime(2030, 1, 1)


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


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _rebuild(db, trades=(), moves=(), splits=None):
    if trades:
        service.import_file(db, "transactions", negociacao(list(trades)), "negociacao.xlsx")
    if moves:
        service.import_file(db, "movimentacao", movimentacao(list(moves)), "movimentacao.xlsx")
    for ticker, rows in (splits or {}).items():
        store.save(db, f"SPLIT:{ticker}", rows, today=date(2030, 1, 1), now=NOW)
    return holdings.rebuild(holdings.load_inputs(db))


def _split_closes(before, after, split_day=date(2024, 3, 11)):
    days = _days(date(2024, 3, 4), date(2024, 3, 15))
    return {d: Decimal(before) if d < split_day else Decimal(after) for d in days}


def _values(valuation, start, end):
    return {d.date: d.value for d in valuation.days if start <= d.date <= end}


def test_forward_fill_carries_last_close_over_gaps():
    rows = {
        date(2024, 1, 2): Decimal("10.00"),
        date(2024, 1, 5): Decimal("11.00"),
    }
    dense = forward_filled_prices(rows, date(2024, 1, 1), date(2024, 1, 7))
    assert date(2024, 1, 1) not in dense
    assert dense[date(2024, 1, 3)] == Decimal("10.00")
    assert dense[date(2024, 1, 5)] == Decimal("11.00")
    assert dense[date(2024, 1, 7)] == Decimal("11.00")


def test_a_b3_split_credited_two_business_days_late_keeps_the_value_flat(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 20.0)],
        [movement("13/03/2024", "Desdobro", STOCK, 100)],
        splits={"WXYZ3": {date(2024, 3, 11): 2}},
    )
    valuation = value_holdings(result, {"WXYZ3": _split_closes("20", "10")}, date(2024, 3, 3), date(2024, 3, 15))
    assert set(_values(valuation, date(2024, 3, 4), date(2024, 3, 15)).values()) == {Decimal("2000")}


def test_a_b3_grupamento_credited_late_keeps_the_value_flat(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 1.0)],
        [movement("13/03/2024", "Grupamento", STOCK, 10)],
        splits={"WXYZ3": {date(2024, 3, 11): Decimal("0.1")}},
    )
    valuation = value_holdings(result, {"WXYZ3": _split_closes("1", "10")}, date(2024, 3, 3), date(2024, 3, 15))
    assert set(_values(valuation, date(2024, 3, 4), date(2024, 3, 15)).values()) == {Decimal("100")}


def test_before_its_first_close_an_asset_is_valued_at_that_close(db):
    result = _rebuild(db, [trade("04/03/2024", "WXYZ3", 10, 10.0)])
    closes = {date(2024, 3, 8): Decimal("12"), date(2024, 3, 11): Decimal("13")}
    valuation = value_holdings(result, {"WXYZ3": closes}, date(2024, 3, 3), date(2024, 3, 11))
    values = _values(valuation, date(2024, 3, 4), date(2024, 3, 11))
    assert values[date(2024, 3, 4)] == values[date(2024, 3, 8)] == Decimal("120")
    assert values[date(2024, 3, 11)] == Decimal("130")
    assert valuation.unpriced == {}


@pytest.mark.parametrize(("first_close", "listed"), [(11, False), (12, True)])
def test_a_first_close_over_a_week_after_being_held_lists_the_asset(db, first_close, listed):
    result = _rebuild(db, [trade("04/03/2024", "WXYZ3", 10, 10.0)])
    closes = {date(2024, 3, first_close): Decimal("12")}
    valuation = value_holdings(result, {"WXYZ3": closes}, date(2024, 3, 3), date(2024, 3, 14))
    before = (date(2024, 3, 4), date(2024, 3, first_close - 1))
    assert valuation.unpriced == ({"WXYZ3": before} if listed else {})
    if listed:
        assert valuation.unpriced_between(date(2024, 3, 11), date(2024, 3, 14)) == []
        assert valuation.unpriced_between(date(2024, 3, 3), date(2024, 3, 14)) == ["WXYZ3"]


def test_a_bond_first_priced_days_after_the_purchase_is_still_listed(db):
    bond = "Tesouro Prefixado 2027"
    result = _rebuild(db, moves=[movement("04/03/2024", "Compra", bond, 2, 400.0, 800.0)])
    closes = {bond: {date(2024, 3, 6): Decimal("401")}}
    valuation = value_holdings(result, closes, date(2024, 3, 3), date(2024, 3, 8))
    assert valuation.unpriced == {bond: (date(2024, 3, 4), date(2024, 3, 5))}


def test_an_asset_with_no_close_is_valued_at_remaining_cost_flat_across_a_split(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "WXYZ3", 10, 10.0), trade("20/03/2024", "WXYZ3", 5, 30.0, sell=True)],
        [movement("11/03/2024", "Desdobro", STOCK, 10)],
    )
    valuation = value_holdings(result, {}, date(2024, 3, 3), date(2024, 3, 21))
    values = _values(valuation, date(2024, 3, 4), date(2024, 3, 21))
    assert values[date(2024, 3, 4)] == values[date(2024, 3, 19)] == Decimal("100.00")
    assert values[date(2024, 3, 20)] == Decimal("75")
    assert "WXYZ3" in valuation.unpriced


def test_a_bond_missing_from_the_csv_is_valued_at_the_last_purchase_price(db):
    bond = "Tesouro Prefixado 2027"
    result = _rebuild(db, moves=[movement("04/03/2024", "Compra", bond, 2, 400.0, 800.0)])
    valuation = value_holdings(result, {}, date(2024, 3, 3), date(2024, 3, 5))
    assert valuation.days[-1].value == Decimal("800")
    assert bond in valuation.unpriced


class Offline:
    """Every provider down: only what a test stored is read."""

    def _fail(self, *args):
        raise RuntimeError("offline")

    daily = prices = cdi = closes = _fail


SETTLED = movement("02/02/2024", "Transferência - Liquidação", STOCK, 1)
FEB, MAR, APR, MAY, JUN = (date(2024, m, 1) for m in range(2, 7))


def _load(db, trades, moves=(SETTLED,), position=None):
    """Import and value the wallet as of 2024-06-11, a Tuesday."""
    service.import_file(db, "transactions", negociacao(list(trades)), "negociacao.xlsx")
    service.import_file(db, "movimentacao", movimentacao(list(moves)), "movimentacao.xlsx")
    if position is not None:
        service.import_file(db, "posicao", position, "posicao-2024-06-07-10-00-00.xlsx")
    offline = Offline()
    providers = Providers(yahoo=offline, tesouro=offline, bcb=offline, b3=offline)
    return evolution.load(
        db, providers=providers, today=date(2024, 6, 12), now=datetime(2024, 6, 12, 12, 0)
    )


def _official(db, ticker, months, closes):
    for month in months:
        db.add(SeriesMeta(key=b3.month_key(ticker, month), covered_from=month, covered_to=month))
    for day, close in closes.items():
        db.add(DailySeries(key=b3.price_key(ticker), date=day, value=Decimal(close)))
    db.commit()


def _yahoo(db, ticker, closes):
    store.save(db, f"PX:{ticker}", closes, today=date(2030, 1, 1), now=NOW)


def _prices(loaded, *days):
    """The wallet's value on each day, its price when one share is held."""
    values = {d.date: d.value for d in loaded.valuation.days}
    return [float(values[day]) for day in days]


def _renamed(db):
    return _load(
        db,
        [trade("15/02/2024", "OLDA3", 1, 20.0)],
        [
            movement("16/02/2024", "Transferência - Liquidação", "OLDA3 - EMPRESA ANTIGA S/A", 1),
            movement("20/05/2024", "Transferência", "NEWB3 - EMPRESA ANTIGA S.A.", 1),
        ],
        posicao([("NEWB3 - EMPRESA NOVA S.A.", 1, 20)]),
    )


def test_prices_are_needed_for_the_months_held_and_not_for_the_gap_between(db):
    loaded = _load(
        db,
        [
            trade("15/12/2023", "WXYZ3", 1, 10.0),
            trade("10/02/2024", "WXYZ3", 1, 10.0, sell=True),
            trade("20/05/2024", "WXYZ3", 1, 10.0),
        ],
    )
    assert loaded.price_months == {
        "WXYZ3": {date(2023, 12, 1), date(2024, 1, 1), FEB, MAY, JUN}
    }


def test_a_sale_with_no_buy_needs_the_month_of_the_sale(db):
    loaded = _load(db, [trade("15/03/2024", "WXYZ3", 1, 10.0, sell=True)])
    assert loaded.price_months == {"WXYZ3": {MAR}}


def test_both_codes_of_a_renamed_pair_need_the_same_months(db):
    held = {FEB, MAR, APR, MAY, JUN}
    assert _renamed(db).price_months == {"OLDA3": held, "NEWB3": held}


def test_b3_prices_replace_yahoo_in_covered_months_only(db):
    _official(db, "WXYZ3", [MAR], {date(2024, 3, 4): 10, date(2024, 3, 6): 12})
    _yahoo(
        db,
        "WXYZ3",
        {
            date(2024, 3, 4): 9,
            date(2024, 3, 5): 9,  # no trade that day according to B3
            date(2024, 3, 6): 9,
            date(2024, 4, 1): 13,
        },
    )
    loaded = _load(db, [trade("04/03/2024", "WXYZ3", 1, 10.0)])
    days = (date(2024, 3, 4), date(2024, 3, 5), date(2024, 3, 6), date(2024, 3, 28), date(2024, 4, 1))
    assert _prices(loaded, *days) == [10, 10, 12, 12, 13]


def test_a_b3_price_wins_over_yahoo_in_a_month_not_marked_as_covered(db):
    _official(db, "WXYZ3", [APR, MAY], {date(2024, 3, 5): 12})
    _yahoo(db, "WXYZ3", {date(2024, 3, 4): 10, date(2024, 3, 5): 9})
    loaded = _load(db, [trade("04/03/2024", "WXYZ3", 1, 10.0)])
    assert _prices(loaded, date(2024, 3, 4), date(2024, 3, 5)) == [10, 12]


def test_a_bad_yahoo_close_right_after_the_b3_months_is_dropped(db):
    _official(db, "WXYZ3", [MAR], {date(2024, 3, 4): 100, date(2024, 3, 28): 101})
    _yahoo(db, "WXYZ3", {date(2024, 4, 1): 1.01, date(2024, 4, 2): 102})
    loaded = _load(db, [trade("04/03/2024", "WXYZ3", 1, 100.0)])
    assert _prices(loaded, date(2024, 4, 1), date(2024, 4, 2)) == [101, 102]


def test_an_official_close_is_kept_however_far_off_it_is(db):
    closes = {date(2024, 3, 4): 100, date(2024, 3, 5): 1, date(2024, 3, 6): 100}
    _official(db, "WXYZ3", [MAR, APR, MAY], closes)
    loaded = _load(db, [trade("04/03/2024", "WXYZ3", 1, 100.0)])
    assert _prices(loaded, date(2024, 3, 5), date(2024, 3, 6)) == [1, 100]


def test_a_bad_first_yahoo_close_of_a_new_code_is_dropped_thanks_to_the_old_one(db):
    _official(db, "OLDA3", [FEB, MAR, APR], {date(2024, 2, 15): 20, date(2024, 4, 30): 21})
    _official(db, "NEWB3", [FEB, MAR, APR], {})
    _yahoo(db, "NEWB3", {date(2024, 5, 20): 0.2, date(2024, 5, 21): 22})
    loaded = _renamed(db)
    assert _prices(loaded, date(2024, 5, 17), date(2024, 5, 20), date(2024, 5, 21)) == [21, 21, 22]


def test_a_far_off_yahoo_close_near_a_split_of_the_other_code_is_kept(db):
    days = date(2024, 2, 15), date(2024, 2, 16), date(2024, 2, 19)
    _yahoo(db, "OLDA3", dict(zip(days, (100, 10, 100))))
    store.save(db, "SPLIT:NEWB3", {days[1]: 10}, today=date(2030, 1, 1), now=NOW)
    assert _prices(_renamed(db), *days) == [100, 10, 100]


def test_b3_prices_wait_until_no_older_month_lacks_a_price(db):
    trades = [trade("15/01/2024", "WXYZ3", 10, 80.0)]
    split = movement("11/03/2024", "Desdobro", "WXYZ3 - EMPRESA", 70)
    jan = date(2024, 1, 1)
    _official(db, "WXYZ3", [jan], {date(2024, 1, 15): 80})

    # The January price must not be carried over the split.
    halfway = _load(db, trades, [SETTLED, split])
    assert _prices(halfway, date(2024, 3, 11)) == [800]
    assert "WXYZ3" in halfway.valuation.unpriced

    _official(db, "WXYZ3", [FEB, MAR, APR], {date(2024, 2, 15): 88, date(2024, 3, 11): 12})
    done = _load(db, trades, [SETTLED, split])
    assert _prices(done, date(2024, 3, 11)) == [960]


def test_a_month_saved_while_prices_are_read_still_has_prices(db, monkeypatch):
    _yahoo(db, "WXYZ3", {date(2024, 3, 4): 10, date(2024, 3, 5): 11})
    load = store.load

    def load_then_save_the_month(session, key):
        rows = load(session, key)
        if key == "B3:WXYZ3":
            _official(db, "WXYZ3", [MAR], {date(2024, 3, 4): 10, date(2024, 3, 5): 12})
        return rows

    monkeypatch.setattr(store, "load", load_then_save_the_month)
    loaded = _load(db, [trade("04/03/2024", "WXYZ3", 1, 10.0)])
    assert _prices(loaded, date(2024, 3, 4), date(2024, 3, 5)) == [10, 11]


def _day(day, value, inflow=0, outflow=0, income=0):
    return DailyValue(day, Decimal(value), Decimal(inflow), Decimal(outflow), Decimal(income))


D0 = date(2024, 3, 4)


def _worked_example():
    return [
        _day(D0, 1000),
        _day(D0 + timedelta(days=1), 1100),
        _day(D0 + timedelta(days=2), 2200, inflow=1100),
        _day(D0 + timedelta(days=3), 2090),
    ]


def test_twr_worked_example():
    days = _worked_example()
    assert time_weighted_return(days) == pytest.approx(0.045)
    result = period_returns(days, base=D0, end=days[-1].date, cdi=None, ibov=None, calendar=WEEKDAYS)
    assert result["metrics"]["twr"] == pytest.approx(0.045)
    assert result["metrics"]["gain"] == pytest.approx(-10.0)
    assert [p["wallet_pct"] for p in result["points"]] == pytest.approx([0, 0.1, 0.1, 0.045])


def test_income_counts_as_return():
    days = [_day(D0, 1000), _day(D0 + timedelta(days=1), 990, income=20)]
    assert time_weighted_return(days) == pytest.approx(0.01)


def test_a_buy_larger_than_the_wallet_does_not_inflate_that_day():
    flat = [_day(D0, 100), _day(D0 + timedelta(days=1), 10100, inflow=10000)]
    assert time_weighted_return(flat) == 0
    rising = [_day(D0, 100), _day(D0 + timedelta(days=1), 10201, inflow=10000)]
    assert time_weighted_return(rising) == pytest.approx(0.01)


def test_a_day_with_nothing_invested_adds_no_return():
    days = [_day(D0, 0), _day(D0 + timedelta(days=1), 0, income=5), _day(D0 + timedelta(days=2), 0)]
    result = period_returns(days, base=D0, end=days[-1].date, cdi=None, ibov=None, calendar=WEEKDAYS)
    assert result["metrics"]["twr"] == 0
    assert result["metrics"]["gain"] == 5.0


# Growth of 0.1% per calendar day from 2023-01-01, CDI 0.04% and Ibovespa +1 point
# per weekday, so each period's expected value follows from its day count.
START = date(2023, 1, 1)
TODAY = date(2024, 6, 12)  # Wednesday
END = date(2024, 6, 11)


def _wallet(first=START):
    days = _days(first - timedelta(days=1), END)
    return [_day(d, Decimal("1000") * Decimal("1.001") ** (d - days[0]).days) for d in days]


def _benchmarks():
    weekdays = [d for d in _days(date(2022, 12, 1), END) if d.weekday() < 5]
    return {d: Decimal("0.04") for d in weekdays}, {d: Decimal(1000 + i) for i, d in enumerate(weekdays)}


def _weekdays_in(start, end):
    return len([d for d in _days(start, end) if d.weekday() < 5])


@pytest.mark.parametrize(
    ("period", "base"),
    [
        ("month", date(2024, 5, 31)),
        ("ytd", date(2023, 12, 29)),
        ("12m", date(2023, 6, 9)),
        ("all", date(2022, 12, 31)),
    ],
)
def test_period_math(period, base):
    assert period_base(period, today=TODAY, end=END, first_event=START, calendar=WEEKDAYS) == base
    cdi, ibov = _benchmarks()
    result = period_returns(_wallet(), base=base, end=END, cdi=cdi, ibov=ibov, calendar=WEEKDAYS)
    metrics = result["metrics"]
    assert metrics["twr"] == pytest.approx(1.001 ** (END - base).days - 1, abs=1e-6)
    # CDI rows dated in [base, end): the row dated on the end day is not counted.
    rows = _weekdays_in(base, END - timedelta(days=1))
    assert metrics["cdi"] == pytest.approx(1.0004**rows - 1, abs=1e-6)
    assert metrics["pct_of_cdi"] == pytest.approx(metrics["twr"] / metrics["cdi"], abs=1e-4)
    base_close = ibov[base] if base in ibov else ibov[max(d for d in ibov if d <= base)]
    assert metrics["ibov"] == pytest.approx(float(ibov[END] / base_close - 1), abs=1e-6)
    first = result["points"][0]
    assert first == {"date": base, "wallet_pct": 0.0, "cdi_pct": 0.0, "ibov_pct": 0.0}
    assert all(p["date"].weekday() < 5 for p in result["points"][1:])


def test_a_short_history_starts_every_line_the_day_before_the_first_event():
    first = date(2024, 5, 1)
    base = period_base("12m", today=TODAY, end=END, first_event=first, calendar=WEEKDAYS)
    assert base == date(2024, 4, 30)
    cdi, ibov = _benchmarks()
    result = period_returns(_wallet(first), base=base, end=END, cdi=cdi, ibov=ibov, calendar=WEEKDAYS)
    assert result["metrics"]["twr"] == pytest.approx(1.001 ** (END - base).days - 1, abs=1e-6)
    rows = _weekdays_in(base, END - timedelta(days=1))
    assert result["metrics"]["cdi"] == pytest.approx(1.0004**rows - 1, abs=1e-6)


def test_month_on_its_first_day_is_an_empty_period():
    today = date(2024, 7, 1)  # Monday
    end = WEEKDAYS.previous(today)
    base = period_base("month", today=today, end=end, first_event=START, calendar=WEEKDAYS)
    assert base == end == date(2024, 6, 28)
    cdi, ibov = _benchmarks()
    result = period_returns(_wallet(), base=base, end=end, cdi=cdi, ibov=ibov, calendar=WEEKDAYS)
    assert len(result["points"]) == 1
    assert result["metrics"] == {"twr": 0.0, "cdi": 0.0, "pct_of_cdi": None, "ibov": 0.0, "gain": 0.0}


def test_unavailable_benchmarks_are_null_and_pct_of_cdi_needs_positive_cdi():
    result = period_returns(_wallet(), base=date(2024, 5, 31), end=END, cdi={}, ibov={}, calendar=WEEKDAYS)
    assert result["metrics"]["cdi"] is None
    assert result["metrics"]["ibov"] is None
    assert result["metrics"]["pct_of_cdi"] is None
    assert result["points"][-1]["cdi_pct"] is None


def test_simple_return_and_absolute_gain():
    mv, prov, contrib = Decimal("1200"), Decimal("50"), Decimal("1000")
    assert simple_return(mv, prov, contrib) == 0.25
    assert absolute_gain(mv, prov, contrib) == Decimal("250.00")
    assert simple_return(Decimal("100"), Decimal("0"), Decimal("0")) is None


def test_xirr_recovers_known_rate():
    flows = [(date(2024, 1, 1), Decimal("-1000")), (date(2025, 1, 1), Decimal("1100"))]
    assert xirr(flows) == pytest.approx(0.10, abs=1e-3)


def test_xirr_none_when_degenerate():
    assert xirr([(date(2024, 1, 1), Decimal("-1000"))]) is None
    assert xirr([(date(2024, 1, 1), Decimal("-1000")), (date(2025, 1, 1), Decimal("-5"))]) is None


def test_downsample_weekly_and_monthly():
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(40)]  # Jan 1 .. Feb 9
    points = [_day(d, 1) for d in days]
    assert downsample(points, "daily") == points
    weekly = downsample(points, "weekly")
    for i, p in enumerate(weekly):
        assert p.date.isoweekday() == 7 or i == len(weekly) - 1
    monthly = downsample(points, "monthly")
    assert [p.date for p in monthly] == [date(2024, 1, 31), days[-1]]
