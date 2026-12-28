"""Daily valuation of the rebuilt holdings over the stored daily series.

Nothing is cached: the holdings rebuild and this valuation take milliseconds, so
every request starts from the stored exports and series. :func:`load` first asks
:mod:`app.series` to fetch whatever is due, then values every calendar day from
the day before the first event up to ``as_of``, the last completed business day.

Per day each in-scope asset is worth its quantity times a price:

- the stored raw close, carried forward over weekends, holidays, outages and
  closes rejected as provider glitches;
- before an asset's first stored close, that first close, so the first real
  close is not a fake jump (it moves the gap between the trade price and that
  close onto the buy day instead);
- a renamed pair shares one series: the old code's close, else the new one's;
- with no close ever, an equity is worth its remaining total cost, which adds no
  return while held, and a Tesouro bond its quantity times the last price paid.

Money flows come from the rebuild as they are. A neutral quantity change (merger,
matured bond, reconciliation fix) is valued at the same price the asset is valued
at that day, so it moves value without moving return.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as _date, datetime, timedelta
from decimal import Decimal

from app.portfolio.holdings import Holdings
from app.portfolio.reconciliation import Reconciled, exports_imported, reconcile
from app.series import Providers, refresh, store, yahoo
from app.series.store import BusinessDays

_ZERO = Decimal("0")
_ONE_DAY = timedelta(days=1)
# CDI and Ibovespa start a little before the first event so the base day, the day
# before it, always has an Ibovespa close to compare against.
_BENCHMARK_LEAD = timedelta(days=10)


@dataclass(frozen=True)
class DailyValue:
    """One calendar day of the wallet: close value and the day's flows."""

    date: _date
    value: Decimal
    inflow: Decimal
    outflow: Decimal
    income: Decimal


@dataclass
class Valuation:
    days: list[DailyValue]
    # Per asset, the first and last day it was held without any stored close.
    unpriced: dict[str, tuple[_date, _date]] = field(default_factory=dict)

    def unpriced_between(self, start: _date, end: _date) -> list[str]:
        """Assets valued without a close on some day in ``(start, end]``."""
        return sorted(
            asset
            for asset, (first, last) in self.unpriced.items()
            if first <= end and last > start
        )


def forward_filled_prices(closes: dict, start: _date, end: _date) -> dict[_date, Decimal]:
    """Dense {date: close} over ``[start, end]`` forward-filled from sparse closes.

    ``closes`` is the sparse {date: close}.
    Days before the first known close are omitted (no price yet).
    """
    dense: dict[_date, Decimal] = {}
    last: Decimal | None = None
    day = start
    while day <= end:
        if day in closes:
            last = _dec(closes[day])
        if last is not None:
            dense[day] = last
        day += _ONE_DAY
    return dense


def downsample(points: list, granularity: str) -> list:
    """Reduce a daily series to period-end points (weekly/monthly); daily = identity."""
    if granularity == "daily" or not points:
        return list(points)
    if granularity == "weekly":
        def key(d: _date):
            iso = d.isocalendar()
            return (iso[0], iso[1])
    elif granularity == "monthly":
        def key(d: _date):
            return (d.year, d.month)
    else:
        return list(points)

    out = []
    for i, p in enumerate(points):
        is_last = i == len(points) - 1
        if is_last or key(points[i + 1].date) != key(p.date):
            out.append(p)
    return out


def _dec(value) -> Decimal:
    if value is None:
        return _ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def first_event(holdings: Holdings) -> _date | None:
    days = [steps[0].date for steps in holdings.steps.values() if steps]
    days += [f.date for f in holdings.flows] + [i.date for i in holdings.income]
    return min(days) if days else None


def value_holdings(
    holdings: Holdings,
    closes: dict[str, dict[_date, Decimal]],
    start: _date,
    end: _date,
) -> Valuation:
    """Value every day in ``[start, end]``; pure, ``closes`` are sparse raw closes."""
    dense: dict[str, dict[_date, Decimal]] = {}
    first_close: dict[str, _date] = {}
    for asset in holdings.steps:
        series = closes.get(asset) or {}
        if series:
            first_close[asset] = min(series)
            filled = forward_filled_prices(series, min(start, first_close[asset]), end)
            back = series[first_close[asset]]
            dense[asset] = defaultdict(lambda back=back: back, filled)

    flows_by_day: dict[_date, list] = defaultdict(list)
    for flow in holdings.flows:
        flows_by_day[flow.date].append(flow.amount)
    neutral_by_day: dict[_date, list] = defaultdict(list)
    for item in holdings.neutral:
        neutral_by_day[item.date].append(item)
    income_by_day: dict[_date, Decimal] = defaultdict(lambda: _ZERO)
    for item in holdings.income:
        income_by_day[item.date] += item.amount

    steps_by_day: dict[_date, list] = defaultdict(list)
    for asset, steps in holdings.steps.items():
        for step in steps:
            steps_by_day[step.date].append((asset, step))
    state = {}
    for asset in holdings.steps:
        before = holdings.state(asset, start - _ONE_DAY)
        if before is not None:
            state[asset] = before

    def unit_price(asset, step, day):
        if asset in dense:
            return dense[asset][day]
        if asset in holdings.tesouro and step is not None and step.last_price:
            return step.last_price
        return None

    days: list[DailyValue] = []
    unpriced: dict[str, list[_date]] = {}
    day = start
    while day <= end:
        inflow = sum((a for a in flows_by_day.get(day, ()) if a > 0), _ZERO)
        outflow = -sum((a for a in flows_by_day.get(day, ()) if a < 0), _ZERO)
        for item in neutral_by_day.get(day, ()):
            price = unit_price(item.asset, state.get(item.asset), day)
            amount = item.quantity * price if price is not None else item.cost
            if amount > 0:
                inflow += amount
            else:
                outflow -= amount

        for asset, step in steps_by_day.get(day, ()):
            state[asset] = step

        value = _ZERO
        for asset, step in state.items():
            if step.quantity <= 0:
                continue
            price = unit_price(asset, step, day)
            value += step.quantity * price if price is not None else step.cost
            if asset not in first_close or day < first_close[asset]:
                span = unpriced.setdefault(asset, [day, day])
                span[1] = day

        days.append(DailyValue(day, value, inflow, outflow, income_by_day.get(day, _ZERO)))
        day += _ONE_DAY

    return Valuation(days, {a: (s[0], s[1]) for a, s in unpriced.items()})


def _closes(db, reconciled: Reconciled, bond_keys: dict[str, str | None]) -> dict:
    holdings = reconciled.holdings
    closes = {}
    for asset in holdings.steps:
        if asset in holdings.tesouro:
            key = bond_keys.get(asset)
            closes[asset] = store.load(db, key) if key else {}
        else:
            closes[asset] = yahoo.load_closes(db, asset)
    for rename in reconciled.renames:
        merged = {**closes.get(rename.new, {}), **closes.get(rename.old, {})}
        closes[rename.old] = closes[rename.new] = merged
    return closes


@dataclass
class Loaded:
    """Everything the returns endpoint needs, read once per request."""

    ready: bool
    as_of: _date
    calendar: BusinessDays
    reconciled: Reconciled | None = None
    valuation: Valuation | None = None
    first_event: _date | None = None


def load(db, *, providers: Providers, today: _date, now: datetime | None = None) -> Loaded:
    """Fetch what is due, rebuild and value the wallet through ``as_of``."""
    if not exports_imported(db):
        calendar = store.business_days(db)
        return Loaded(False, calendar.previous(today), calendar)

    reconciled = reconcile(db)
    holdings = reconciled.holdings
    first = first_event(holdings)
    held = {
        asset: start
        for asset in holdings.steps
        if (start := holdings.held_from(asset)) is not None
    }
    tickers = {a: start for a, start in held.items() if a not in holdings.tesouro}
    # A sale with no buy is opened at its own day's close, which may come before
    # the asset is ever held.
    for opening in holdings.openings:
        if opening.asset not in holdings.tesouro:
            start = tickers.get(opening.asset, opening.date)
            tickers[opening.asset] = min(start, opening.date)
    # A renamed pair is priced from one merged series, so both codes are needed
    # from the day the old one was first held.
    for rename in reconciled.renames:
        starts = [tickers[t] for t in (rename.old, rename.new) if t in tickers]
        if starts:
            tickers[rename.old] = tickers[rename.new] = min(starts)
    bonds = {a: start for a, start in held.items() if a in holdings.tesouro}
    bond_keys = refresh(
        db,
        tickers=tickers,
        bonds=bonds,
        benchmarks_from=first - _BENCHMARK_LEAD if first else None,
        providers=providers,
        today=today,
        now=now,
    )

    # Splits and bond maturities may have just arrived, and both change the rebuild.
    reconciled = reconcile(db)
    calendar = store.business_days(db)
    as_of = calendar.previous(today)
    first = first_event(reconciled.holdings)
    if first is None or first > as_of:
        return Loaded(True, as_of, calendar, reconciled)
    valuation = value_holdings(
        reconciled.holdings, _closes(db, reconciled, bond_keys), first - _ONE_DAY, as_of
    )
    return Loaded(True, as_of, calendar, reconciled, valuation, first)
