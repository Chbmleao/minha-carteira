"""Position reconciliation endpoint, auto-mounted under ``/api``.

- ``GET /api/portfolio/reconciliation`` -> the latest Relatório Consolidado Mensal
  compared against the trade-derived positions, plus the fixed income that only
  that report carries. Returns empty fields (never a 500) when no report has been
  imported yet.

This module is auto-discovered by ``app.api.register_routers``; it never edits any
shared wiring.
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db
from app.portfolio.reconciliation import build_reconciliation

router = APIRouter(tags=["portfolio"])


class FixedIncomeItem(BaseModel):
    product: str
    category: str
    value: float


class Divergence(BaseModel):
    ticker: str
    traded_quantity: float
    reported_quantity: float
    difference: float
    reported_value: float
    on_loan: float


class ReconciliationView(BaseModel):
    reference_date: date | None = None
    reported_total: float
    fixed_income_total: float
    fixed_income: list[FixedIncomeItem]
    divergences: list[Divergence]


@router.get("/portfolio/reconciliation", response_model=ReconciliationView)
def portfolio_reconciliation(db: Session = Depends(get_db)) -> dict:
    return build_reconciliation(db)
