"""Return chart endpoint, auto-mounted under ``/api``.

``GET /api/portfolio/returns?period=month|ytd|12m|all`` -> the wallet's
time-weighted return against CDI and Ibovespa for the period, plus what the page
has to explain: fixed income left out of the curve, assets valued without a
close and every automatic change made to the rebuilt holdings.

Ratios are fractions (0.1234 = 12.34%). It answers 200 even when a provider is
down: a benchmark with nothing stored comes back as ``null`` and the wallet line
is drawn from what is stored. ``ready`` is false until both the Negociação and the
Movimentação exports have been imported.

Missing B3 price files are downloaded in the background after the wallet is
valued. ``history_loading`` tells the page to ask again: the answer may still be
missing prices that the running download brings.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import SessionLocal, get_db
from app.models import PositionReport
from app.portfolio import evolution
from app.portfolio.returns import period_base, period_returns
from app.schemas import APIModel
from app.series import Providers, b3, bcb, store, yahoo

router = APIRouter(tags=["returns"])


class ReturnPoint(APIModel):
    date: date
    wallet_pct: float
    cdi_pct: float | None
    ibov_pct: float | None


class ReturnMetrics(APIModel):
    twr: float
    cdi: float | None
    pct_of_cdi: float | None
    ibov: float | None
    gain: float


class Excluded(APIModel):
    """Fixed income left out of the curve (CDB, CRI and the like)."""

    value: float
    pct: float


class AutomaticChange(APIModel):
    ticker: str
    date: date
    quantity: float
    reason: str


class ReturnsResponse(APIModel):
    ready: bool
    as_of: date
    base_date: date | None
    points: list[ReturnPoint]
    metrics: ReturnMetrics | None
    excluded: Excluded
    unpriced: list[str]
    adjustments: list[AutomaticChange]
    reconciled_with: date | None
    history_loading: bool


_NOTHING_EXCLUDED = Excluded(value=0.0, pct=0.0)


def get_providers() -> Providers:
    return Providers()


def get_session_factory():
    """Sessions for the B3 download, which outlives the request and its session."""
    return SessionLocal


def get_today() -> date:
    return date.today()


def get_now() -> datetime:
    return store.utcnow()


def _benchmark(db: Session, key: str, base: date) -> dict:
    """The stored series, or nothing when it starts after ``base`` (an older range
    whose fetch failed), so a partial series is not shown as the period's."""
    info = store.meta(db, key)
    if info is None or info.covered_from is None or info.covered_from > base:
        return {}
    return store.load(db, key)


def _excluded(db: Session, reference: date | None, wallet_value: Decimal) -> Excluded:
    if reference is None:
        return _NOTHING_EXCLUDED
    total = sum(
        db.scalars(
            select(PositionReport.value)
            .where(PositionReport.reference_date == reference)
            .where(PositionReport.category == "renda_fixa")
        ).all(),
        Decimal("0"),
    )
    if total <= 0:
        return _NOTHING_EXCLUDED
    return Excluded(value=float(total), pct=round(float(total / (total + wallet_value)), 6))


@router.get("/portfolio/returns", response_model=ReturnsResponse)
def portfolio_returns(
    period: Literal["month", "ytd", "12m", "all"] = "12m",
    db: Session = Depends(get_db),
    providers: Providers = Depends(get_providers),
    session_factory=Depends(get_session_factory),
    today: date = Depends(get_today),
    now: datetime = Depends(get_now),
) -> ReturnsResponse:
    # Read before anything else: a fill that ends while this request runs may have
    # saved prices too late to be in this answer.
    finished_before = b3.fills_finished()
    loaded = evolution.load(db, providers=providers, today=today, now=now)
    payload = {
        "ready": loaded.ready,
        "as_of": loaded.as_of,
        "base_date": None,
        "points": [],
        "metrics": None,
        "excluded": _NOTHING_EXCLUDED,
        "unpriced": [],
        "adjustments": [],
        "reconciled_with": None,
        "history_loading": False,
    }
    if not loaded.ready:
        return ReturnsResponse(**payload)

    is_filling = b3.start_fill(
        db,
        loaded.price_months,
        client=providers.b3,
        session_factory=session_factory,
        today=today,
        now=now,
    )
    payload["history_loading"] = is_filling or b3.fills_finished() != finished_before
    reconciled = loaded.reconciled
    payload["adjustments"] = [AutomaticChange(**item) for item in reconciled.changes()]
    payload["reconciled_with"] = reconciled.reference_date
    if loaded.valuation is None:
        return ReturnsResponse(**payload)

    base = period_base(
        period,
        today=today,
        end=loaded.as_of,
        first_event=loaded.first_event,
        calendar=loaded.calendar,
    )
    result = period_returns(
        loaded.valuation.days,
        base=base,
        end=loaded.as_of,
        cdi=_benchmark(db, bcb.CDI_KEY, base),
        ibov=_benchmark(db, yahoo.IBOV_KEY, base),
        calendar=loaded.calendar,
    )
    points = [ReturnPoint(**p) for p in result["points"]]
    if period == "all":
        # Month-end points; the 0% base point stays even if its month repeats.
        points = points[:1] + evolution.downsample(points[1:], "monthly")

    wallet_value = loaded.valuation.days[-1].value
    payload.update(
        base_date=base,
        points=points,
        metrics=ReturnMetrics(**result["metrics"]),
        excluded=_excluded(db, reconciled.reference_date, wallet_value),
        unpriced=loaded.valuation.unpriced_between(base, loaded.as_of),
    )
    return ReturnsResponse(**payload)
