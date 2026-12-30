"""Daily valuation of the rebuilt holdings over the stored daily series.

Nothing is cached: the holdings rebuild and this valuation take milliseconds, so
every request starts from the stored exports and series. :func:`load` first asks
:mod:`app.series` to fetch whatever is due, then values every calendar day from
the day before the first event up to ``as_of``, the last completed business day.

Per day each in-scope asset is worth its quantity times a price:

- the official B3 close, or the yfinance one in months whose B3 file is not stored
  yet, carried forward over weekends, holidays, outages and yfinance closes
  rejected as glitches;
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
from app.series import Providers, b3, refresh, store, yahoo
from app.series.store import BusinessDays

_ZERO = Decimal("0")
_ONE_DAY = timedelta(days=1)
# CDI and Ibovespa start a little before the first event so the base day, the day
# before it, always has an Ibovespa close to compare against.
_BENCHMARK_LEAD = timedelta(days=10)
# Shares can arrive a few days before the first trade of a new listing.
_FIRST_CLOSE_GRACE = timedelta(days=7)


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
    # Per asset, the first and last day it was held without any stored close. An
    # equity whose first close comes within a week of being held is left out.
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

    def listed(asset, first_held):
        if asset in holdings.tesouro or asset not in first_close:
            return True
        return first_close[asset] - first_held > _FIRST_CLOSE_GRACE

    return Valuation(days, {a: (s[0], s[1]) for a, s in unpriced.items() if listed(a, s[0])})


def _price_months(reconciled: Reconciled, as_of: _date) -> dict[str, set[_date]]:
    """Months each equity needs prices for: held on some day, or with an event."""
    holdings = reconciled.holdings
    months: dict[str, set[_date]] = {}
    for asset, steps in holdings.steps.items():
        if asset in holdings.tesouro:
            continue
        months[asset] = {b3.month_of(step.date) for step in steps}
        ends = [step.date for step in steps[1:]] + [as_of]
        for step, end in zip(steps, ends):
            if step.quantity > 0:
                months[asset] |= b3.months_between(step.date, end)
    for rename in reconciled.renames:
        both = months.get(rename.old, set()) | months.get(rename.new, set())
        months[rename.old] = months[rename.new] = both
    return months


def _lacks_older_month(
    needed: set[_date], covered: set[_date], unofficial: dict, as_of: _date
) -> bool:
    """True while a needed month has no price from either source yet.

    The last finished month does not count: B3 may not have published it.
    """
    known = covered | {b3.month_of(day) for day in unofficial}
    last_finished = b3.month_of(b3.month_of(as_of) - _ONE_DAY)
    return any(month < last_finished for month in needed - known)


def _closes(
    db,
    reconciled: Reconciled,
    bond_keys: dict[str, str | None],
    price_months: dict[str, set[_date]],
    as_of: _date,
) -> dict:
    holdings = reconciled.holdings
    # Read before any price: a month the fill saves in between then shows up in both
    # sources instead of in neither.
    covered = b3.covered_months(db)
    closes, official, unofficial, splits = {}, {}, {}, {}
    for asset in holdings.steps:
        if asset in holdings.tesouro:
            key = bond_keys.get(asset)
            closes[asset] = store.load(db, key) if key else {}
            continue
        official[asset] = store.load(db, b3.price_key(asset))
        unofficial[asset] = store.load(db, yahoo.price_key(asset))
        splits[asset] = store.load(db, yahoo.split_key(asset))
    for rename in reconciled.renames:
        for source in (official, unofficial, splits):
            merged = {**source.get(rename.new, {}), **source.get(rename.old, {})}
            source[rename.old] = source[rename.new] = merged
        both = covered.get(rename.old, set()) & covered.get(rename.new, set())
        covered[rename.old] = covered[rename.new] = both
    for asset in official:
        parsed = covered.get(asset, set())
        if _lacks_older_month(price_months[asset], parsed, unofficial[asset], as_of):
            # A half-downloaded history would carry its last close over a later split.
            closes[asset] = yahoo.drop_bad_closes(unofficial[asset], splits[asset])
            continue
        # No B3 row in a covered month means no trade that day, whatever yfinance says.
        unofficial[asset] = {
            day: close
            for day, close in unofficial[asset].items()
            if b3.month_of(day) not in parsed
        }
        # Glitches are looked for across both, but only yfinance rows are ever dropped.
        merged = {**unofficial[asset], **official[asset]}
        closes[asset] = {**yahoo.drop_bad_closes(merged, splits[asset]), **official[asset]}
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
    # Months of B3 prices the valuation wants per equity, stored or not.
    price_months: dict[str, set[_date]] = field(default_factory=dict)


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
    price_months = _price_months(reconciled, as_of)
    closes = _closes(db, reconciled, bond_keys, price_months, as_of)
    valuation = value_holdings(reconciled.holdings, closes, first - _ONE_DAY, as_of)
    return Loaded(True, as_of, calendar, reconciled, valuation, first, price_months)
