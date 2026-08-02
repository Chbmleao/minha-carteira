"""Compare the traded portfolio against the custodian's own position report.

Positions here are derived from the Resumo de Negociação, which records only buys
and sells. Bonificações, grupamentos, amortizações and conversões never appear in
it, so its net quantity drifts away from what is actually held. The Relatório
Consolidado Mensal is the custodian's own count, so the difference between the two
is the accumulated effect of everything trading alone cannot see.

The divergence is reported rather than applied: overwriting quantities would change
the acquisition cost that feeds the Bens e Direitos ficha, and that is a decision
for whoever signs the declaration.

Fixed income (Tesouro, CDB, CRI) has no negotiation code and never reaches the
trade-derived side at all, so it is returned as its own block rather than as a
divergence.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PositionReport
from app.portfolio.positions import build_positions

_ZERO = Decimal("0")

# Categories whose rows carry a negotiation code and so can be matched to trades.
_EQUITY_CATEGORIES = ("acao", "bdr", "etf", "fundo", "emprestimo")


def latest_reference_date(db: Session):
    """Most recent month present in the position report, or ``None``."""
    return db.execute(select(func.max(PositionReport.reference_date))).scalar_one()


def build_reconciliation(db: Session, quote_service=None) -> dict:
    """Traded positions vs the latest position report, plus its fixed income."""
    reference = latest_reference_date(db)
    if reference is None:
        return {
            "reference_date": None,
            "reported_total": 0.0,
            "fixed_income_total": 0.0,
            "fixed_income": [],
            "divergences": [],
        }

    rows = (
        db.execute(
            select(PositionReport).where(PositionReport.reference_date == reference)
        )
        .scalars()
        .all()
    )

    reported: dict[str, dict] = {}
    fixed_income: list[dict] = []
    for row in rows:
        if row.category in _EQUITY_CATEGORIES and row.ticker:
            entry = reported.setdefault(
                row.ticker, {"quantity": _ZERO, "value": _ZERO, "on_loan": _ZERO}
            )
            entry["quantity"] += row.quantity or _ZERO
            entry["value"] += row.value
            if row.category == "emprestimo":
                entry["on_loan"] += row.quantity or _ZERO
        elif row.category in ("renda_fixa", "tesouro"):
            fixed_income.append(
                {
                    "product": row.product,
                    "category": row.category,
                    "value": float(row.value),
                }
            )

    traded = {p.ticker: p for p in build_positions(db, quote_service).positions}

    divergences = []
    for ticker in sorted(set(traded) | set(reported)):
        position = traded.get(ticker)
        entry = reported.get(ticker)
        traded_qty = float(position.quantity) if position else 0.0
        reported_qty = float(entry["quantity"]) if entry else 0.0
        if abs(traded_qty - reported_qty) < 1e-6:
            continue
        divergences.append(
            {
                "ticker": ticker,
                "traded_quantity": traded_qty,
                "reported_quantity": reported_qty,
                "difference": round(traded_qty - reported_qty, 8),
                "reported_value": float(entry["value"]) if entry else 0.0,
                "on_loan": float(entry["on_loan"]) if entry else 0.0,
            }
        )

    return {
        "reference_date": reference,
        "reported_total": float(sum(row.value for row in rows)),
        "fixed_income_total": float(sum(item["value"] for item in fixed_income)),
        "fixed_income": sorted(fixed_income, key=lambda i: -i["value"]),
        "divergences": divergences,
    }
