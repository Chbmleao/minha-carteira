"""Target allocation by group and the contribution split (Metas and Aporte pages).

The portfolio is cut into four fixed groups (Renda Fixa, FII, Exterior, Ações
Brasil). Each group gets a share of the whole portfolio and each asset a share of
its group, so an asset's share of the portfolio is the product of the two. Fixed
income has no ticker, so it is targeted as indexer buckets (IPCA+, Prefixado,
Pós-fixado) rather than bond by bond.

A ticker without a saved target sits in a group derived from the report sheets it
appears in. Once its row is saved the group is stored with it and never derived
again: the derivation depends on which sheets the latest report happens to carry
(an ETF lent out in full only shows up under Empréstimos), and a group changing
under the user's feet would break sums they already balanced.

The split hands an amount out in proportion to each group's gap to its target, then
inside each group in proportion to each asset's gap, in whole shares for tickers and
to the cent for buckets. A group above its target gets nothing, even if one of its
assets is below its own. A part too small for a whole share goes to the others, and
what is still unspent after that is returned as leftover instead of being pushed into
fixed income.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.ingestion import catalog
from app.models import AllocationAssetTarget, AllocationGroupTarget, PositionReport
from app.portfolio.positions import _FIXED_INCOME_CATEGORIES, build_positions
from app.portfolio.reconciliation import latest_reference_date
from app.quotes import cache
from app.quotes.base import canonical_ticker, to_money
from app.schemas import APIModel

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_CENT = Decimal("0.01")
_SHARE_STEP = Decimal("1e-10")
# Far below where the cent quantize overflows the decimal context (about 1e26).
_MAX_AMOUNT = Decimal("1e15")

# Display order is the dict order.
GROUPS = {
    "renda_fixa": "Renda Fixa",
    "fii": "FII",
    "exterior": "Exterior",
    "acoes_br": "Ações Brasil",
}
# Renda Fixa holds only the indexer buckets, never a ticker.
TICKER_GROUPS = ("fii", "exterior", "acoes_br")
BUCKETS = {
    "RF:IPCA": "IPCA+",
    "RF:PRE": "Prefixado",
    "RF:POS": "Pós-fixado",
    "RF:OUTROS": "Outros",
}
# Listed even when nothing maps to them, so a target can be set before buying.
_FIXED_BUCKETS = ("RF:IPCA", "RF:PRE", "RF:POS")
_OTHER_BUCKET = "RF:OUTROS"
_TICKER_KEY = re.compile(r"[A-Z0-9]{4,6}")
_BDR_SUFFIXES = ("31", "32", "33", "34", "35", "39")


# --------------------------------------------------------------------------- #
# Schemas                                                                      #
# --------------------------------------------------------------------------- #
class GroupTargetView(APIModel):
    group: str
    label: str
    target_pct: float


class AssetTargetView(APIModel):
    key: str
    label: str
    kind: str  # 'ticker' | 'bucket'
    group: str
    target_pct: float
    current_value: float
    held: bool
    # False until a target row is saved for the asset ("Sem meta").
    saved: bool


class TargetsView(APIModel):
    """Payload for ``GET/PUT /api/allocation/targets``."""

    groups: list[GroupTargetView]
    assets: list[AssetTargetView]
    # Held assets with no saved row, buckets included.
    unset_count: int
    warnings: list[str] = Field(default_factory=list)


class GroupTargetInput(BaseModel):
    group: str
    target_pct: float


class AssetTargetInput(BaseModel):
    key: str
    group: str
    target_pct: float


class TargetsUpdate(BaseModel):
    """Body of ``PUT /api/allocation/targets``; replaces every stored target."""

    groups: list[GroupTargetInput]
    assets: list[AssetTargetInput] = Field(default_factory=list)


class PlanAsset(APIModel):
    key: str
    label: str
    kind: str  # 'ticker' | 'bucket'
    held: bool
    current_value: float
    current_pct: float
    # Share of the whole portfolio: group target x asset target / 100.
    target_pct: float
    # Negative when the asset is above its target.
    missing: float
    # Both None when no amount was given.
    amount: float | None
    quantity: int | None
    price: float | None
    price_date: _date | None
    stale: bool


class PlanGroup(APIModel):
    group: str
    label: str
    target_pct: float
    current_value: float
    current_pct: float
    missing: float
    amount: float | None
    assets: list[PlanAsset]


class AllocationPlan(APIModel):
    """Payload for ``GET /api/allocation/plan``."""

    reference_date: _date | None
    total_value: float
    leftover: float
    groups: list[PlanGroup]
    warnings: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Current state                                                                #
# --------------------------------------------------------------------------- #
@dataclass
class _Asset:
    key: str
    kind: str
    group: str
    held: bool
    value: Decimal
    saved_pct: Decimal | None
    price: Decimal | None = None
    price_date: _date | None = None
    stale: bool = False

    @property
    def label(self) -> str:
        return BUCKETS.get(self.key, self.key)


@dataclass
class _State:
    assets: list[_Asset]
    group_pcts: dict[str, Decimal]
    reference: _date | None
    report_rows: dict[str, list[PositionReport]]
    warnings: list[str] = field(default_factory=list)
    _catalog: dict | None = None

    def default_group(self, key: str) -> str:
        if key in BUCKETS:
            return "renda_fixa"
        return _derived_group(key, self.report_rows.get(key, []), self._catalog_tipo)

    def _catalog_tipo(self, ticker: str) -> str | None:
        if self._catalog is None:
            self._catalog = _load_catalog()
        record = self._catalog.get(ticker) or self._catalog.get(canonical_ticker(ticker))
        return record.get("Tipo") if record else None


def _load_catalog() -> dict:
    return catalog.load_catalog()


def _plain(text: str | None) -> str:
    """Upper case with accents and spaces stripped, for matching B3 labels."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c) and not c.isspace()).upper()


def _bucket(row: PositionReport) -> str:
    """Indexer bucket of a fixed-income row."""
    subtype = _plain(row.subtype)
    if subtype:
        if "IPCA" in subtype:
            return "RF:IPCA"
        if subtype.startswith("PRE"):
            return "RF:PRE"
        if subtype in ("SELIC", "DI", "CDI"):
            return "RF:POS"
        return _OTHER_BUCKET
    # Rows imported from a monthly report carry no Indexador, but Tesouro titles
    # name their indexer.
    name = _plain(row.product)
    if name.startswith("TESOURO"):
        if any(marker in name for marker in ("IPCA", "RENDA+", "EDUCA+")):
            return "RF:IPCA"
        if "PREFIXADO" in name:
            return "RF:PRE"
        if "SELIC" in name:
            return "RF:POS"
    return _OTHER_BUCKET


def _derived_group(ticker: str, rows: list[PositionReport], catalog_tipo) -> str:
    """Group of a ticker that has no saved target row.

    The ``11`` suffix is shared by FIIs, units and ETFs, so the report sheet the
    ticker came from decides, and the catalog only for tickers the report lacks.
    """
    categories = {row.category for row in rows}
    if "bdr" in categories or (len(ticker) == 6 and ticker.endswith(_BDR_SUFFIXES)):
        return "exterior"
    if any(row.category == "etf" and _plain(row.subtype) == "INTERNACIONAL" for row in rows):
        return "exterior"
    if "fundo" in categories:
        return "fii"
    if rows:
        return "acoes_br"
    return "fii" if catalog_tipo(ticker) == "FII" else "acoes_br"


def _load_state(db: Session, quote_service) -> _State:
    reference = latest_reference_date(db)
    report: list[PositionReport] = []
    if reference is not None:
        report = list(
            db.scalars(
                select(PositionReport).where(PositionReport.reference_date == reference)
            ).all()
        )
    view = build_positions(db, quote_service=quote_service)
    saved = {row.key: row for row in db.scalars(select(AllocationAssetTarget)).all()}
    group_pcts = {group: _ZERO for group in GROUPS}
    for row in db.scalars(select(AllocationGroupTarget)).all():
        if row.group in group_pcts:
            group_pcts[row.group] = Decimal(row.target_pct)

    report_rows: dict[str, list[PositionReport]] = {}
    bucket_values: dict[str, Decimal] = {}
    unrecognized = 0
    for row in report:
        if row.category in _FIXED_INCOME_CATEGORIES:
            bucket = _bucket(row)
            bucket_values[bucket] = bucket_values.get(bucket, _ZERO) + Decimal(row.value)
            unrecognized += bucket == _OTHER_BUCKET
        elif row.ticker:
            report_rows.setdefault(canonical_ticker(row.ticker), []).append(row)

    state = _State(
        assets=[], group_pcts=group_pcts, reference=reference, report_rows=report_rows
    )
    if unrecognized:
        state.warnings.append(
            f"{unrecognized} títulos de renda fixa sem indexador reconhecido; importe a "
            "posição diária (posicao-AAAA-MM-DD) para classificá-los."
        )

    held = {p.ticker: p for p in view.positions if p.quantity > 0}
    tickers = sorted(set(held) | {key for key in saved if key not in BUCKETS})
    for ticker in tickers:
        row = saved.get(ticker)
        position = held.get(ticker)
        asset = _Asset(
            key=ticker,
            kind="ticker",
            group=row.group if row else state.default_group(ticker),
            held=position is not None,
            value=Decimal(str(position.market_value)) if position else _ZERO,
            saved_pct=Decimal(row.target_pct) if row else None,
        )
        if position is not None and position.price is not None:
            asset.price = Decimal(str(position.price))
            asset.price_date = position.price_date
            asset.stale = position.stale
        state.assets.append(asset)

    buckets = list(_FIXED_BUCKETS)
    if _OTHER_BUCKET in bucket_values or _OTHER_BUCKET in saved:
        buckets.append(_OTHER_BUCKET)
    for key in buckets:
        row = saved.get(key)
        state.assets.append(
            _Asset(
                key=key,
                kind="bucket",
                group="renda_fixa",
                held=key in bucket_values,
                value=bucket_values.get(key, _ZERO),
                saved_pct=Decimal(row.target_pct) if row else None,
            )
        )

    order = list(GROUPS)
    bucket_order = list(BUCKETS)
    state.assets.sort(
        key=lambda a: (
            order.index(a.group),
            bucket_order.index(a.key) if a.kind == "bucket" else len(bucket_order),
            a.key,
        )
    )
    return state


def _price_unheld(db: Session, quote_service, assets: list[_Asset]) -> None:
    """Price targeted tickers that are no longer held; ``build_positions`` skips them."""
    unheld = [a for a in assets if a.kind == "ticker" and not a.held]
    if not unheld:
        return
    quotes = quote_service.latest([a.key for a in unheld])
    for asset in unheld:
        quote = quotes.get(asset.key)
        if quote is not None:
            asset.price, asset.price_date = Decimal(quote.price), quote.date
            continue
        cached = cache.get_latest_cached(db, asset.key)
        if cached is not None:
            asset.price, asset.price_date = Decimal(cached.close), cached.date
            asset.stale = True


def _quote_service(db: Session, quote_service):
    if quote_service is not None:
        return quote_service
    from app.quotes.service import QuoteService  # lazy: avoids heavy import in unit tests

    return QuoteService(db)


# --------------------------------------------------------------------------- #
# Targets                                                                      #
# --------------------------------------------------------------------------- #
def build_targets(db: Session, quote_service=None) -> TargetsView:
    state = _load_state(db, _quote_service(db, quote_service))
    return TargetsView(
        groups=[
            GroupTargetView(group=g, label=label, target_pct=float(state.group_pcts[g]))
            for g, label in GROUPS.items()
        ],
        assets=[
            AssetTargetView(
                key=a.key,
                label=a.label,
                kind=a.kind,
                group=a.group,
                target_pct=float(a.saved_pct or _ZERO),
                current_value=float(to_money(a.value)),
                held=a.held,
                saved=a.saved_pct is not None,
            )
            for a in state.assets
        ],
        unset_count=sum(1 for a in state.assets if a.held and a.saved_pct is None),
        warnings=state.warnings,
    )


def _invalid(message: str) -> HTTPException:
    return HTTPException(status_code=422, detail=message)


def _hundredths(pct: Decimal) -> int:
    return int(pct * 100)


def _is_full(hundredths: int) -> bool:
    """Sums are compared in hundredths, so 33,33 x 3 = 99,99 passes."""
    return abs(hundredths - 10000) <= 1


def _fmt_pct(hundredths: int) -> str:
    return f"{Decimal(hundredths) / 100:.2f}".replace(".", ",") + "%"


def _parse_pct(value: float, what: str) -> Decimal:
    pct = Decimal(str(value))
    if not pct.is_finite() or pct < 0 or pct > _HUNDRED or pct != pct.quantize(_CENT):
        raise _invalid(
            f"Meta de {what} inválida: use um valor entre 0 e 100 com até duas casas decimais."
        )
    return pct


def _validate(
    payload: TargetsUpdate, listed: set[str]
) -> tuple[dict[str, Decimal], list[tuple[str, str, Decimal]]]:
    if sorted(g.group for g in payload.groups) != sorted(GROUPS):
        raise _invalid("Informe a meta de cada um dos quatro grupos exatamente uma vez.")
    group_pcts = {g.group: _parse_pct(g.target_pct, GROUPS[g.group]) for g in payload.groups}
    total = sum(_hundredths(p) for p in group_pcts.values())
    if not _is_full(total):
        raise _invalid(f"A soma das metas dos grupos é {_fmt_pct(total)}; deve ser 100%.")

    assets: list[tuple[str, str, Decimal]] = []
    seen: set[str] = set()
    sums = {group: 0 for group in GROUPS}
    for item in payload.assets:
        if item.key in BUCKETS:
            if item.group != "renda_fixa":
                raise _invalid(f"{BUCKETS[item.key]} só pode ficar em Renda Fixa.")
        # A listed ticker passes even off-pattern (an option, a hand-typed manual
        # trade): Metas sends every listed asset back, so rejecting it blocks saving.
        elif _TICKER_KEY.fullmatch(item.key) or item.key in listed:
            if item.group not in TICKER_GROUPS:
                label = GROUPS.get(item.group, item.group)
                raise _invalid(f"{item.key} não pode ficar no grupo {label}.")
        else:
            raise _invalid(f"Ativo inválido: {item.key}.")
        if item.key in seen:
            raise _invalid(f"{item.key} aparece mais de uma vez.")
        seen.add(item.key)
        pct = _parse_pct(item.target_pct, BUCKETS.get(item.key, item.key))
        sums[item.group] += _hundredths(pct)
        assets.append((item.key, item.group, pct))

    for group, label in GROUPS.items():
        # A group left at 0% may keep its assets at 0 or fully split.
        if sums[group] == 0 and group_pcts[group] == 0:
            continue
        if not _is_full(sums[group]):
            raise _invalid(
                f"A soma das metas dos ativos de {label} é {_fmt_pct(sums[group])}; deve ser 100%."
            )
    return group_pcts, assets


def save_targets(db: Session, payload: TargetsUpdate, quote_service=None) -> TargetsView:
    """Replace every stored target, then return the refreshed view."""
    quote_service = _quote_service(db, quote_service)
    state = _load_state(db, quote_service)
    group_pcts, assets = _validate(payload, {a.key for a in state.assets})
    held = {a.key for a in state.assets if a.held}

    db.execute(delete(AllocationGroupTarget))
    db.execute(delete(AllocationAssetTarget))
    db.add_all(
        AllocationGroupTarget(group=group, target_pct=pct) for group, pct in group_pcts.items()
    )
    for key, group, pct in assets:
        # Nothing to remember for an asset that is gone, untargeted and where it
        # would be placed anyway; keeping it would list it forever.
        if pct == 0 and key not in held and group == state.default_group(key):
            continue
        db.add(AllocationAssetTarget(key=key, group=group, target_pct=pct))
    db.commit()
    return build_targets(db, quote_service)


# --------------------------------------------------------------------------- #
# Contribution split                                                           #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SplitSlot:
    key: str
    missing: Decimal
    # None for buckets, which take any amount to the cent.
    price: Decimal | None
    bucket: bool
    # Has a target above 0 and something to buy with the money.
    eligible: bool


def _proportional(amount: Decimal, gaps: dict[str, Decimal]) -> dict[str, Decimal]:
    total = sum(gaps.values(), _ZERO)
    # An asset's share divides its group's, already rounded, share. Rounding both to
    # the same step far below a cent keeps one worth exactly a unit from landing just
    # under its price. The error is too small to overspend: prices are whole cents.
    return {key: (amount * gap / total).quantize(_SHARE_STEP) for key, gap in gaps.items()}


def _usable_shares(
    amount: Decimal, gaps: dict[str, Decimal], min_prices: dict[str, Decimal]
) -> dict[str, Decimal]:
    """Share of ``amount`` for each key that can use it, never above the key's gap.

    A key whose share is below its entry in ``min_prices`` is dropped (the worst-off
    first) and the rest re-split. Keys without an entry take any amount.
    """
    gaps = dict(gaps)
    while gaps:
        shares = _proportional(amount, gaps)
        # Ranks the same as share / price, without the rounding that hides a tie.
        short = {
            key: gaps[key] / min_prices[key]
            for key, share in shares.items()
            if key in min_prices and share < min_prices[key]
        }
        if not short:
            return {key: min(share, gaps[key]) for key, share in shares.items()}
        lowest = min(short.values())
        del gaps[max(key for key, ratio in short.items() if ratio == lowest)]
    return {}


def _buy_units(
    amount: Decimal,
    buyable: dict[str, list[SplitSlot]],
    gaps: dict[str, Decimal],
    spent: dict[str, Decimal],
    quantities: dict[str, int],
) -> Decimal:
    """Buy one unit at a time with what is unspent; return what no unit fits in.

    Each unit goes to the group with the largest gap left and, inside it, to the
    asset with the largest gap left. Updates ``gaps``, ``spent`` and ``quantities``.
    """
    leftover = amount - sum(spent.values(), _ZERO)
    while True:
        fits = [
            (-gap, group, spent[s.key] - s.missing, s.key, s.price)
            for group, gap in gaps.items()
            if gap > 0
            for s in buyable[group]
            if not s.bucket and s.missing - spent[s.key] > 0 and s.price <= leftover
        ]
        if not fits:
            return leftover
        _, group, _, key, price = min(fits)
        quantities[key] += 1
        spent[key] += price
        gaps[group] -= price
        leftover -= price


def split_amount(
    amount: Decimal, slots: list[SplitSlot]
) -> tuple[dict[str, Decimal], dict[str, int], Decimal]:
    """Split ``amount`` over ``slots``; return ``(spent, quantities, leftover)``.

    Proportional to each gap first, and never above it. A ticker whose share
    cannot buy one unit is dropped (the worst-off first) and the rest re-split, so
    its money goes to assets that can use it. Shares are then floored, and the
    leftover buys one unit at a time for whichever ticker is still furthest from
    its target.
    """
    spent = {s.key: _ZERO for s in slots}
    quantities = {s.key: 0 for s in slots if not s.bucket}

    candidates = [s for s in slots if s.eligible and s.missing > 0]
    shares = _usable_shares(
        amount,
        {s.key: s.missing for s in candidates},
        {s.key: s.price for s in candidates if not s.bucket},
    )
    for slot in candidates:
        share = shares.get(slot.key, _ZERO)
        if slot.bucket:
            spent[slot.key] = share.quantize(_CENT, rounding=ROUND_DOWN)
        else:
            quantity = int(share // slot.price)
            quantities[slot.key] = quantity
            spent[slot.key] = quantity * slot.price

    # A lone group has no limit of its own.
    leftover = _buy_units(
        amount, {"": candidates}, {"": Decimal("Infinity")}, spent, quantities
    )
    return spent, quantities, leftover


def split_by_group(
    amount: Decimal, groups: dict[str, list[SplitSlot]]
) -> tuple[dict[str, Decimal], dict[str, int], Decimal]:
    """Split ``amount`` over ``groups``, then inside each; return as ``split_amount``.

    A group's gap is the sum of its assets' gaps, the negative ones included, so an
    overweight asset lowers what its group gets. What the groups cannot spend buys
    one unit at a time across all of them, the group furthest from its target first.
    """
    buyable = {
        group: [s for s in slots if s.eligible and s.missing > 0]
        for group, slots in groups.items()
    }
    gaps: dict[str, Decimal] = {}
    for group, slots in groups.items():
        # Capped so the gap of an asset that cannot be bought (no quote) is not
        # pushed onto the rest of its group.
        gap = min(
            sum((s.missing for s in slots), _ZERO),
            sum((s.missing for s in buyable[group]), _ZERO),
        )
        if gap > 0:
            gaps[group] = gap
    shares = _usable_shares(
        amount,
        gaps,
        {
            group: min(s.price for s in buyable[group])
            for group in gaps
            if not any(s.bucket for s in buyable[group])
        },
    )

    spent: dict[str, Decimal] = {}
    quantities: dict[str, int] = {}
    for group, slots in groups.items():
        group_spent, group_quantities, _ = split_amount(shares.get(group, _ZERO), slots)
        spent |= group_spent
        quantities |= group_quantities
        if group in gaps:
            gaps[group] -= sum(group_spent.values(), _ZERO)

    leftover = _buy_units(amount, buyable, gaps, spent, quantities)
    return spent, quantities, leftover


def parse_amount(raw: str | None) -> Decimal:
    """Amount from the query string; blank means no split."""
    if raw is None or not raw.strip():
        return _ZERO
    try:
        amount = Decimal(raw.strip())
    except InvalidOperation:
        raise _invalid("Valor a investir inválido.") from None
    if not amount.is_finite() or amount < 0 or amount > _MAX_AMOUNT:
        raise _invalid("Valor a investir inválido.")
    return amount.quantize(_CENT, rounding=ROUND_DOWN)


def _pct_of(value: Decimal, total: Decimal) -> float:
    return round(float(value / total * 100), 4) if total else 0.0


def build_plan(db: Session, amount: Decimal = _ZERO, quote_service=None) -> AllocationPlan:
    quote_service = _quote_service(db, quote_service)
    state = _load_state(db, quote_service)
    _price_unheld(db, quote_service, state.assets)

    total = sum((a.value for a in state.assets), _ZERO)
    base = total + amount
    meta: dict[str, Decimal] = {}
    missing: dict[str, Decimal] = {}
    slots: dict[str, list[SplitSlot]] = {group: [] for group in GROUPS}
    for asset in state.assets:
        meta[asset.key] = state.group_pcts[asset.group] * (asset.saved_pct or _ZERO) / _HUNDRED
        missing[asset.key] = base * meta[asset.key] / _HUNDRED - asset.value
        if asset.kind == "bucket":
            # An unheld Outros bucket has no product behind it to buy.
            can_buy = asset.key != _OTHER_BUCKET or asset.held
        else:
            can_buy = asset.price is not None and asset.price > 0
        slots[asset.group].append(
            SplitSlot(
                key=asset.key,
                missing=missing[asset.key],
                price=asset.price if asset.kind == "ticker" else None,
                bucket=asset.kind == "bucket",
                eligible=meta[asset.key] > 0 and can_buy,
            )
        )

    split = amount > 0
    spent: dict[str, Decimal] = {}
    quantities: dict[str, int] = {}
    leftover = _ZERO
    if split:
        spent, quantities, leftover = split_by_group(amount, slots)

    warnings = list(state.warnings)
    unpriced = sum(1 for a in state.assets if a.kind == "ticker" and a.price is None)
    if unpriced:
        warnings.append(f"{unpriced} ativos sem cotação ficaram fora do aporte.")

    groups: list[PlanGroup] = []
    for group, label in GROUPS.items():
        rows = [
            PlanAsset(
                key=a.key,
                label=a.label,
                kind=a.kind,
                held=a.held,
                current_value=float(to_money(a.value)),
                current_pct=_pct_of(a.value, total),
                target_pct=round(float(meta[a.key]), 4),
                missing=float(to_money(missing[a.key])),
                amount=float(to_money(spent[a.key])) if split else None,
                quantity=quantities.get(a.key) if split and a.kind == "ticker" else None,
                price=float(a.price) if a.price is not None else None,
                price_date=a.price_date,
                stale=a.stale,
            )
            for a in state.assets
            if a.group == group
        ]
        current = sum((to_money(a.value) for a in state.assets if a.group == group), _ZERO)
        groups.append(
            PlanGroup(
                group=group,
                label=label,
                target_pct=float(state.group_pcts[group]),
                current_value=float(to_money(current)),
                current_pct=_pct_of(current, total),
                missing=float(sum((to_money(r.missing) for r in rows), _ZERO)),
                amount=float(sum((to_money(r.amount) for r in rows), _ZERO)) if split else None,
                assets=rows,
            )
        )

    return AllocationPlan(
        reference_date=state.reference,
        total_value=float(to_money(total)),
        leftover=float(to_money(leftover)),
        groups=groups,
        warnings=warnings,
    )
