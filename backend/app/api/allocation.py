"""Target allocation endpoints, auto-mounted under ``/api``.

- ``GET /api/allocation/targets`` -> group and asset targets with current values.
- ``PUT /api/allocation/targets`` -> replace every target; an invalid set is a 422
  whose message names what to fix.
- ``GET /api/allocation/plan?amount=`` -> the portfolio against its targets and,
  for a positive amount, how to split it.

Auto-discovered by ``app.api.register_routers``; edits no shared wiring.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db import get_db
from app.portfolio.allocation import (
    AllocationPlan,
    TargetsUpdate,
    TargetsView,
    build_plan,
    build_targets,
    parse_amount,
    save_targets,
)

router = APIRouter(tags=["allocation"])


@router.get("/allocation/targets", response_model=TargetsView)
def get_targets(db: Session = Depends(get_db)) -> TargetsView:
    return build_targets(db)


@router.put("/allocation/targets", response_model=TargetsView)
def put_targets(payload: TargetsUpdate, db: Session = Depends(get_db)) -> TargetsView:
    return save_targets(db, payload)


@router.get("/allocation/plan", response_model=AllocationPlan)
def get_plan(
    amount: str | None = Query(None, description="Amount about to be invested."),
    db: Session = Depends(get_db),
) -> AllocationPlan:
    return build_plan(db, parse_amount(amount))
