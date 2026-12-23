"""Compare the portfolio against the custodian's own position report.

Positions derived from the Resumo de Negociação record only buys and sells.
Bonificações, grupamentos, amortizações and conversões never appear in it, so its
net quantity drifts away from what is actually held. The Posição is the
custodian's own count, so the difference between the two is the accumulated
effect of everything trading alone cannot see.

Once both the Negociação and the Movimentação exports are loaded, the holdings
rebuild (:mod:`app.portfolio.holdings`) sees splits and mergers too, and what is
still different after that is explained in two steps:

1. **Renames.** One ticker short by N and another over by N are the same company
   under a new code when any name seen for one equals any name seen for the
   other. The old position moves to the new ticker, neutrally, on the new
   ticker's first appearance in the exports.
2. **Neutral adjustments.** Anything left is booked as a quantity change at that
   day's value, dated on the asset's last ``Atualização`` up to the Posição (the
   merger date when there was one), so it moves value but never return.

The comparison is on the custodian's basis: B3 custody is settled, so a trade
counts from T+2, and split rows count from their own credit date.

For the Painel card the divergence is reported rather than applied: overwriting
quantities would change the acquisition cost that feeds the Bens e Direitos
ficha, and that is a decision for whoever signs the declaration. Fixed income
other than Tesouro has no negotiation code and is returned as its own block.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ingestion.movements import fold
from app.models import Movement, PositionReport, Transaction
from app.portfolio import holdings as rebuild_holdings
from app.portfolio.holdings import Adjustment, Holdings, Inputs, Rename
from app.portfolio.positions import traded_quantities
from app.series import store, yahoo

_ZERO = Decimal("0")
_EPSILON = Decimal("0.000001")

# Categories whose rows carry a negotiation code and so can be matched to trades.
_EQUITY_CATEGORIES = ("acao", "bdr", "etf", "fundo", "emprestimo")

RENAME_REASON = "renomeado para {new}"
ADJUSTMENT_REASON = "diferença com a Posição da B3"
SPLIT_REASON = "evento sem registro na B3"
OPENING_REASON = "venda sem compra registrada"


@dataclass
class Reconciled:
    """The curve's holdings plus every automatic change made to reach them."""

    holdings: Holdings
    inputs: Inputs
    reference_date: _date | None
    renames: list[Rename] = field(default_factory=list)
    adjustments: list[Adjustment] = field(default_factory=list)
    # Rebuilt (after renames and splits) vs reported, per asset still different.
    differences: list[dict] = field(default_factory=list)

    def changes(self) -> list[dict]:
        """Renames, adjustments, yfinance-only splits and sales with no buy, oldest first."""
        items = [
            {
                "ticker": r.old,
                "date": r.date,
                "quantity": float(r.quantity),
                "reason": RENAME_REASON.format(new=r.new),
            }
            for r in self.renames
        ]
        items += [
            {
                "ticker": a.asset,
                "date": a.date,
                "quantity": float(a.quantity),
                "reason": ADJUSTMENT_REASON,
            }
            for a in self.adjustments
        ]
        items += [
            {
                "ticker": s.ticker,
                "date": s.date,
                "quantity": float(s.added),
                "reason": SPLIT_REASON,
            }
            for s in self.holdings.unmatched_splits
        ]
        items += [
            {
                "ticker": n.asset,
                "date": n.date,
                "quantity": float(n.quantity),
                "reason": OPENING_REASON,
            }
            for n in self.holdings.openings
        ]
        return sorted(items, key=lambda item: (item["date"], item["ticker"]))


def latest_reference_date(db: Session):
    """Most recent month present in the position report, or ``None``."""
    return db.execute(select(func.max(PositionReport.reference_date))).scalar_one()


def _position_rows(db: Session, reference: _date) -> list[PositionReport]:
    return db.scalars(
        select(PositionReport).where(PositionReport.reference_date == reference)
    ).all()


def _company(product: str | None) -> str:
    """Company part of a product label, folded and without punctuation."""
    if not product or " - " not in product:
        return ""
    name = fold(product.split(" - ", 1)[1])
    return " ".join(re.sub(r"[^\w\s]", "", name).split())


def _names(db: Session, inputs: Inputs) -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    labels = [(m.ticker, m.product) for m in inputs.movements]
    labels += db.execute(
        select(PositionReport.ticker, PositionReport.product).where(
            PositionReport.ticker.is_not(None)
        )
    ).all()
    for ticker, product in labels:
        name = _company(product)
        if ticker and name:
            names.setdefault(ticker, set()).add(name)
    return names


def _reported(rows: list[PositionReport], *, tesouro: bool = True) -> dict[str, dict]:
    """Quantity, value and lent quantity per ticker, and per Tesouro product."""
    reported: dict[str, dict] = {}
    for row in rows:
        if row.category in _EQUITY_CATEGORIES and row.ticker:
            key = row.ticker
        elif row.category == "tesouro" and tesouro:
            key = row.product.strip()
        else:
            continue
        entry = reported.setdefault(key, {"quantity": _ZERO, "value": _ZERO, "on_loan": _ZERO})
        entry["quantity"] += row.quantity or _ZERO
        entry["value"] += row.value
        if row.category == "emprestimo":
            entry["on_loan"] += row.quantity or _ZERO
    return reported


def _opened(traded: Holdings, calendar, asset: str, start: _date, reference: _date) -> Decimal:
    """What the trade-date rebuild opened for ``asset`` from ``start`` on, counting
    only sales settled by ``reference``, since only those are in the Posição."""
    total = _ZERO
    for o in traded.openings:
        if o.asset != asset or o.date < start:
            continue
        settles = o.date if asset in traded.tesouro else calendar.add(o.date, 2)
        if settles <= reference:
            total += o.quantity
    return total


def _differences(custody: Holdings, reported: dict, reference: _date) -> dict[str, Decimal]:
    rebuilt = custody.quantities_on(reference)
    out = {}
    for asset in set(rebuilt) | set(reported):
        diff = rebuilt.get(asset, _ZERO) - reported.get(asset, {}).get("quantity", _ZERO)
        if abs(diff) > _EPSILON:
            out[asset] = diff
    return out


def _find_renames(db, inputs, diffs: dict[str, Decimal], reference: _date) -> list[Rename]:
    names = _names(db, inputs)
    renames = []
    taken: set[str] = set()
    for old, extra in sorted(diffs.items()):
        if extra <= 0:
            continue
        for new, missing in sorted(diffs.items()):
            if new in taken or missing >= 0 or abs(extra + missing) > _EPSILON:
                continue
            if names.get(old, set()) & names.get(new, set()):
                day = min(inputs.first_seen(new) or reference, reference)
                day = max(day, inputs.first_seen(old) or day)
                renames.append(Rename(old, new, day, extra))
                taken.add(new)
                break
    return renames


def reconcile(db: Session) -> Reconciled:
    """Rebuild the holdings and reconcile them with the latest Posição, if any."""
    inputs = rebuild_holdings.load_inputs(db)
    reference = latest_reference_date(db)
    if reference is None:
        return Reconciled(rebuild_holdings.rebuild(inputs), inputs, None)

    reported = _reported(_position_rows(db, reference))
    calendar = store.business_days(db)

    custody = rebuild_holdings.rebuild(inputs, calendar=calendar)
    renames = _find_renames(db, inputs, _differences(custody, reported, reference), reference)
    if renames:
        custody = rebuild_holdings.rebuild(inputs, renames=renames, calendar=calendar)
    remaining = _differences(custody, reported, reference)
    # The curve runs on trade dates, so its openings are dated by trade, not settlement.
    traded = rebuild_holdings.rebuild(inputs, renames=renames)

    adjustments = []
    for asset, diff in sorted(remaining.items()):
        day = inputs.last_atualizacao(asset, reference)
        if custody.quantity(asset, day) - diff < 0:
            # An update from before the shares were held cannot absorb a removal.
            day = reference
        quantity = -diff
        if quantity > 0:
            # Booked from that day on, the missing shares also cover the sales the
            # curve opens after it for lack of a buy, so those openings will not happen.
            quantity += _opened(traded, calendar, asset, day, reference)
        adjustments.append(Adjustment(asset, day, quantity))

    differences = [
        _divergence(
            asset, float(custody.quantity(asset, reference)), float(diff), reported.get(asset)
        )
        for asset, diff in sorted(remaining.items())
    ]

    curve = rebuild_holdings.rebuild(inputs, renames=renames, adjustments=adjustments)
    return Reconciled(curve, inputs, reference, renames, adjustments, differences)


def exports_imported(db: Session) -> bool:
    """Both the Negociação and the Movimentação exports have been imported."""
    has_trades = db.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.origin == "import")
    )
    return bool(has_trades) and bool(db.scalar(select(func.count()).select_from(Movement)))


def splits_fetched(db: Session, reconciled: Reconciled) -> bool:
    """Every ticker the rebuild ever holds has had its splits fetched at least once.

    Until then the rebuild would flag every split as a divergence, so the Painel
    card keeps comparing against the trades alone.
    """
    for ticker in reconciled.inputs.tickers:
        if reconciled.holdings.held_from(ticker) is None:
            continue
        info = store.meta(db, yahoo.split_key(ticker))
        if info is None or info.attempted_at is None:
            return False
    return True


def build_reconciliation(db: Session, quote_service=None) -> dict:
    """Positions vs the latest position report, plus its fixed income."""
    reference = latest_reference_date(db)
    if reference is None:
        return {
            "reference_date": None,
            "reported_total": 0.0,
            "fixed_income_total": 0.0,
            "fixed_income": [],
            "divergences": [],
        }

    rows = _position_rows(db, reference)

    fixed_income = [
        {"product": row.product, "category": row.category, "value": float(row.value)}
        for row in rows
        if row.category in ("renda_fixa", "tesouro")
    ]

    divergences = None
    if exports_imported(db):
        reconciled = reconcile(db)
        if splits_fetched(db, reconciled):
            divergences = reconciled.differences
    if divergences is None:
        divergences = _traded_divergences(
            traded_quantities(db), _reported(rows, tesouro=False)
        )

    return {
        "reference_date": reference,
        "reported_total": float(sum(row.value for row in rows)),
        "fixed_income_total": float(sum(item["value"] for item in fixed_income)),
        "fixed_income": sorted(fixed_income, key=lambda i: -i["value"]),
        "divergences": divergences,
    }


def _traded_divergences(traded: dict[str, Decimal], reported: dict[str, dict]) -> list[dict]:
    divergences = []
    for ticker in sorted(set(traded) | set(reported)):
        entry = reported.get(ticker)
        traded_qty = float(traded.get(ticker, _ZERO))
        reported_qty = float(entry["quantity"]) if entry else 0.0
        if abs(traded_qty - reported_qty) < 1e-6:
            continue
        divergences.append(
            _divergence(ticker, traded_qty, traded_qty - reported_qty, entry)
        )
    return divergences


def _divergence(ticker: str, traded_qty: float, difference: float, entry: dict | None) -> dict:
    return {
        "ticker": ticker,
        "traded_quantity": traded_qty,
        "reported_quantity": float(entry["quantity"]) if entry else 0.0,
        "difference": round(difference, 8),
        "reported_value": float(entry["value"]) if entry else 0.0,
        "on_loan": float(entry["on_loan"]) if entry else 0.0,
    }
