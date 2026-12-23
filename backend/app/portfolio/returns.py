"""Return metrics for the Rentabilidade chart.

Pure functions over the daily values produced by :mod:`app.portfolio.evolution`
(no DB, no network), so they are unit-testable with a synthetic series.

The headline is the **time-weighted return** (método de cotas). Each day's return
removes that day's money in and out, so a new contribution never looks like gain:

    r_d = (V_d + I_d + Out_d) / (V_{d-1} + In_d) - 1

``V`` is the close value, ``I`` cash income paid that day, ``In`` money put in
(treated as arriving at the start of the day, so a buy larger than the wallet does
not inflate that day) and ``Out`` money taken out (at the end of the day). A day
with nothing invested at its start contributes no return.

A period runs over the days in ``(base, end]``. The base is the last business day
before the period starts, or the day before the first event when the history is
shorter, and it is the same for the wallet, CDI and Ibovespa so they always cover
the same days. A CDI row dated ``d`` accrues from ``d`` to the next business day,
so CDI uses the rows dated in ``[base, end)``.

Income is booked on its payment date: B3 gives no ex-date, so a dividend can land
in the month after its price drop. Longer periods are unaffected.

Money stays in :class:`~decimal.Decimal`; unitless ratios are returned as ``float``
rounded to 6 dp.
"""

from __future__ import annotations

import bisect
from datetime import date as _date, timedelta
from decimal import Decimal

from app.quotes.base import to_money

_ZERO = Decimal("0")
_RATIO_DP = 6
_ONE = Decimal("1")

PERIODS = ("month", "ytd", "12m", "all")


def _round_ratio(value: float) -> float:
    return round(value, _RATIO_DP)


def simple_return(
    market_value: Decimal, cumulative_proventos: Decimal, contributions: Decimal
) -> float | None:
    """``(V + proventos - contributions) / contributions``; ``None`` if no money in."""
    if contributions <= _ZERO:
        return None
    gain = Decimal(market_value) + Decimal(cumulative_proventos) - Decimal(contributions)
    return _round_ratio(float(gain / Decimal(contributions)))


def absolute_gain(
    market_value: Decimal, cumulative_proventos: Decimal, contributions: Decimal
) -> Decimal:
    """Money made in absolute terms: ``V + proventos - contributions`` (2dp)."""
    return to_money(
        Decimal(market_value) + Decimal(cumulative_proventos) - Decimal(contributions)
    )


def daily_returns(days) -> list[Decimal]:
    """Cumulative growth factor after each day; the first day is the base (factor 1).

    ``days`` are objects with ``value``, ``inflow``, ``outflow`` and ``income``.
    """
    factors: list[Decimal] = []
    factor = _ONE
    previous = None
    for day in days:
        if previous is not None:
            start = previous + day.inflow
            if start > _ZERO:
                factor *= (day.value + day.income + day.outflow) / start
        factors.append(factor)
        previous = day.value
    return factors


def time_weighted_return(days) -> float | None:
    """``prod(1 + r_d) - 1`` over every day after the first; ``None`` if empty."""
    if not days:
        return None
    return _round_ratio(float(daily_returns(days)[-1] - _ONE))


def xirr(cashflows: list[tuple[_date, Decimal]], *, guess: float = 0.1) -> float | None:
    """Annualized money-weighted return of dated cash flows via Newton's method.

    Returns ``None`` when the problem is degenerate (fewer than two flows, all one
    sign) or the solver fails to converge to a residual-zero rate.
    """
    if len(cashflows) < 2:
        return None
    if len({d for d, _ in cashflows}) < 2:
        # Degenerate: all flows on a single date (e.g. the first trade viewed the same
        # day). Zero time span makes the Newton step break with the untouched guess and
        # a ~0 residual, which would fabricate a return — bail out instead.
        return None
    t0 = min(d for d, _ in cashflows)
    amounts = [((d - t0).days / 365.0, float(a)) for d, a in cashflows]
    if not (any(a > 0 for _, a in amounts) and any(a < 0 for _, a in amounts)):
        return None

    rate = guess
    for _ in range(200):
        try:
            f = sum(a / (1.0 + rate) ** t for t, a in amounts)
            df = sum(-t * a / (1.0 + rate) ** (t + 1.0) for t, a in amounts)
        except (OverflowError, ZeroDivisionError, ValueError):
            return None
        if abs(df) < 1e-12:
            break
        new_rate = rate - f / df
        if new_rate <= -0.999999:  # keep (1 + rate) strictly positive
            new_rate = (rate - 0.999999) / 2.0
        if abs(new_rate - rate) < 1e-9:
            rate = new_rate
            break
        rate = new_rate

    try:
        residual = sum(a / (1.0 + rate) ** t for t, a in amounts)
    except (OverflowError, ZeroDivisionError, ValueError):
        return None
    scale = max(1.0, sum(abs(a) for _, a in amounts))
    if abs(residual) > 1e-4 * scale:
        return None
    return _round_ratio(rate)


def period_base(
    period: str, *, today: _date, end: _date, first_event: _date, calendar
) -> _date:
    """Day the period's returns are measured from (its 0% point)."""
    if period == "month":
        base = calendar.previous(today.replace(day=1))
    elif period == "ytd":
        base = calendar.previous(_date(today.year, 1, 1))
    elif period == "12m":
        try:
            year_ago = end.replace(year=end.year - 1)
        except ValueError:  # 29 February
            year_ago = end.replace(year=end.year - 1, day=28)
        base = year_ago if calendar.is_business_day(year_ago) else calendar.previous(year_ago)
    elif period == "all":
        base = first_event - timedelta(days=1)
    else:
        raise ValueError(f"Período inválido: '{period}'. Use um de {list(PERIODS)}.")
    return max(base, first_event - timedelta(days=1))


def period_returns(days, *, base: _date, end: _date, cdi, ibov, calendar) -> dict:
    """Chart points and headline metrics for ``(base, end]``.

    ``days`` are the daily values (covering ``base`` and ``end``); ``cdi`` maps a
    date to its rate in % and ``ibov`` to its close, either ``None`` or empty when
    that series is unavailable. Points fall on business days, plus ``end``.
    """
    window = [d for d in days if base <= d.date <= end]
    if not window or window[0].date != base:
        window = [_EmptyDay(base)] + window
    growth = dict(zip((d.date for d in window), daily_returns(window)))

    # Running CDI factor: cdi_growth[i] covers the first i rows dated from base on.
    cdi_days = [d for d in sorted(cdi) if d >= base] if cdi else []
    cdi_growth = [_ONE]
    for rate_day in cdi_days:
        cdi_growth.append(cdi_growth[-1] * (_ONE + Decimal(cdi[rate_day]) / 100))
    ibov_days = sorted(ibov) if ibov else []
    ibov_base = _close_on(ibov, ibov_days, base)

    def cdi_pct(day):
        if not cdi:
            return None
        return _round_ratio(float(cdi_growth[bisect.bisect_left(cdi_days, day)] - _ONE))

    def ibov_pct(day):
        close = _close_on(ibov, ibov_days, day)
        if ibov_base is None or close is None:
            return None
        return _round_ratio(float(Decimal(close) / Decimal(ibov_base) - _ONE))

    dates = [base] + [
        d.date for d in window[1:] if d.date == end or calendar.is_business_day(d.date)
    ]
    points = [
        {
            "date": day,
            "wallet_pct": _round_ratio(float(growth[day] - _ONE)),
            "cdi_pct": cdi_pct(day),
            "ibov_pct": ibov_pct(day),
        }
        for day in dates
    ]

    last = points[-1]
    inflow = sum((d.inflow for d in window[1:]), _ZERO)
    outflow = sum((d.outflow for d in window[1:]), _ZERO)
    income = sum((d.income for d in window[1:]), _ZERO)
    gain = absolute_gain(window[-1].value, income, window[0].value + inflow - outflow)
    cdi_total = last["cdi_pct"]
    return {
        "points": points,
        "metrics": {
            "twr": last["wallet_pct"],
            "cdi": cdi_total,
            "pct_of_cdi": (
                _round_ratio(last["wallet_pct"] / cdi_total)
                if cdi_total is not None and cdi_total > 0
                else None
            ),
            "ibov": last["ibov_pct"],
            "gain": float(gain),
        },
    }


class _EmptyDay:
    """Stand-in for the base day when the wallet did not exist yet."""

    def __init__(self, day: _date):
        self.date = day
        self.value = self.inflow = self.outflow = self.income = _ZERO


def _close_on(series, days: list[_date], day: _date):
    """Last close on or before ``day``, or ``None``."""
    index = bisect.bisect_right(days, day)
    return series[days[index - 1]] if index else None
