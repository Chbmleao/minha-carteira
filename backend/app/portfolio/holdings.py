"""Daily holdings rebuilt from the Negociação trades and the Movimentação rows.

Pure and DB-only: :func:`load_inputs` reads the stored rows (and the stored
yfinance splits, never the network) and :func:`rebuild` turns them into, per
in-scope asset, the quantity and remaining cost after every day something
happened, plus the money that went in or out, the income received and the
quantity changes that are neither (mergers, matured bonds, reconciliation fixes).

Only imported trades count. A manual trade usually shows up in a later
Negociação export too, and counting both would double it.

Movimentação rules (see :func:`app.ingestion.movements.classify`):

- income events are booked on their payment date, the only date B3 gives;
- ``Desdobro``/``Bonificação em Ativos`` add ``Quantidade`` and ``Grupamento``
  sets the quantity to it. B3 credits those shares 1 to 3 business days after
  the ex-date, while yfinance prices them on the ex-date, so the row takes effect
  on the nearest yfinance split of the same ticker in the 10 days before it;
- a yfinance split with no B3 row in the 10 days after it is applied on its own
  date, rounding the added shares down (B3 auctions the fractions);
- ``Fração em Ativos`` removes the fraction, whose cash arrives later as income;
- an exercised subscription right is a buy of the held ticker with the same
  4-letter root (``XPML12`` -> ``XPML11``);
- a ``Resgate`` of a stock or fund closes the position neutrally on its last
  ``Atualização`` up to the Resgate, which is the merger date; its value is
  income on the Resgate date;
- Tesouro moves by direction: ``Compra`` credits are buys and any valued debit
  is a sale. A bond still held at maturity closes on that day.

``rebuild(..., calendar=...)`` dates everything as the custodian sees it instead,
for the comparison with the Posição: trades on their T+2 settlement, B3 split
rows on their own credit date and yfinance-only splits 3 business days late.
"""

from __future__ import annotations

import bisect
import itertools
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as _date, timedelta
from decimal import ROUND_FLOOR, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion import movements as rules
from app.models import Movement, Transaction
from app.series import store, tesouro, yahoo
from app.series.store import BusinessDays

_ZERO = Decimal("0")
_SPLIT_WINDOW = timedelta(days=10)
_QTY_EPSILON = Decimal("0.000001")

# Order of events that share a date: corporate actions apply to the shares held
# before the day's trades, and closes see everything else that happened that day.
_CORPORATE, _RENAME, _TRADE, _ADJUST, _CLOSE = range(5)


@dataclass(frozen=True)
class Step:
    """An asset's state at the end of a day on which it changed."""

    date: _date
    quantity: Decimal
    cost: Decimal
    # Last price paid; values a Tesouro bond the price source does not list.
    last_price: Decimal | None


@dataclass(frozen=True)
class Flow:
    """Money in (positive) or out (negative) of the wallet."""

    date: _date
    asset: str
    amount: Decimal


@dataclass(frozen=True)
class Neutral:
    """A quantity change valued at that day's price: it moves value, not return."""

    date: _date
    asset: str
    quantity: Decimal
    cost: Decimal


@dataclass(frozen=True)
class Income:
    date: _date
    asset: str
    amount: Decimal


@dataclass(frozen=True)
class SplitEvent:
    """A yfinance split with no B3 row, applied by the rebuild."""

    ticker: str
    date: _date
    added: Decimal


@dataclass(frozen=True)
class Rename:
    old: str
    new: str
    date: _date
    quantity: Decimal


@dataclass(frozen=True)
class Adjustment:
    asset: str
    date: _date
    quantity: Decimal


@dataclass
class Inputs:
    trades: list
    movements: list
    splits: dict[str, dict[_date, Decimal]]
    maturities: dict[str, _date]

    @property
    def tesouro(self) -> set[str]:
        return {m.product.strip() for m in self.movements if rules.is_tesouro(m.product)}

    @property
    def tickers(self) -> set[str]:
        tickers = {t.ticker for t in self.trades}
        for m in self.movements:
            if m.ticker and not rules.is_out_of_scope(m.product):
                tickers.add(m.ticker)
        return tickers

    def last_atualizacao(self, asset: str, upto: _date) -> _date:
        """Date of the asset's last ``Atualização`` up to ``upto``, else ``upto``."""
        return max(
            (
                m.date
                for m in self.movements
                if m.date <= upto
                and _asset(m) == asset
                and rules.fold(m.kind) == "atualizacao"
            ),
            default=upto,
        )

    def merger_date(self, asset: str, resgate: _date) -> _date:
        """Close date for a Resgate: the last ``Atualização`` before it (the merger
        date), or the Resgate date when the asset traded after that update."""
        hint = self.last_atualizacao(asset, resgate)
        if any(t.ticker == asset and hint < t.trade_date <= resgate for t in self.trades):
            return resgate
        return hint

    def first_seen(self, asset: str) -> _date | None:
        days = [t.trade_date for t in self.trades if t.ticker == asset]
        days += [m.date for m in self.movements if _asset(m) == asset]
        return min(days) if days else None


@dataclass
class Holdings:
    steps: dict[str, list[Step]] = field(default_factory=dict)
    flows: list[Flow] = field(default_factory=list)
    neutral: list[Neutral] = field(default_factory=list)
    income: list[Income] = field(default_factory=list)
    unmatched_splits: list[SplitEvent] = field(default_factory=list)
    openings: list[Neutral] = field(default_factory=list)
    tesouro: set[str] = field(default_factory=set)

    def state(self, asset: str, day: _date) -> Step | None:
        """The asset's state at the end of ``day`` (``None`` before its first event)."""
        steps = self.steps.get(asset, [])
        index = bisect.bisect_right(steps, day, key=lambda s: s.date)
        return steps[index - 1] if index else None

    def quantity(self, asset: str, day: _date) -> Decimal:
        step = self.state(asset, day)
        return step.quantity if step else _ZERO

    def quantities_on(self, day: _date) -> dict[str, Decimal]:
        out = {}
        for asset in self.steps:
            qty = self.quantity(asset, day)
            if abs(qty) > _QTY_EPSILON:
                out[asset] = qty
        return out

    def held_from(self, asset: str) -> _date | None:
        for step in self.steps.get(asset, []):
            if step.quantity > _QTY_EPSILON:
                return step.date
        return None


def _asset(movement) -> str | None:
    """Ticker for stocks and funds, product name for Tesouro, ``None`` otherwise."""
    if rules.is_out_of_scope(movement.product):
        return None
    if rules.is_tesouro(movement.product):
        return movement.product.strip()
    return movement.ticker


def _dec(value) -> Decimal:
    if value is None:
        return _ZERO
    return value if isinstance(value, Decimal) else Decimal(str(value))


def load_inputs(db: Session) -> Inputs:
    trades = list(
        db.scalars(
            select(Transaction)
            .where(Transaction.origin == "import")
            .order_by(Transaction.trade_date, Transaction.id)
        ).all()
    )
    movements = list(db.scalars(select(Movement).order_by(Movement.date, Movement.id)).all())
    inputs = Inputs(trades, movements, {}, {})
    inputs.splits = {t: store.load(db, yahoo.split_key(t)) for t in sorted(inputs.tickers)}
    for product in inputs.tesouro:
        key = tesouro.stored_key(db, product)
        if key:
            inputs.maturities[product] = tesouro.maturity_of(key)
    return inputs


def _events(inputs: Inputs, renames, adjustments, calendar: BusinessDays | None):
    custody = calendar is not None
    seq = itertools.count()
    events: list[tuple] = []

    def add(day, order, *action):
        events.append((day, order, next(seq), action))

    b3_split_days: dict[str, list[_date]] = defaultdict(list)
    for m in inputs.movements:
        if _asset(m) and rules.classify(m.direction, m.kind, m.product, m.value) in (
            rules.SPLIT_ADD,
            rules.SPLIT_SET,
        ):
            b3_split_days[m.ticker].append(m.date)

    for t in inputs.trades:
        if t.side not in ("buy", "sell"):
            continue
        day = calendar.add(t.trade_date, 2) if custody else t.trade_date
        add(day, _TRADE, t.side, t.ticker, _dec(t.quantity), _dec(t.value), _dec(t.price))

    sold_after: dict[str, _date] = {}
    for m in inputs.movements:
        asset = _asset(m)
        if asset is None:
            continue
        rule = rules.classify(m.direction, m.kind, m.product, m.value)
        qty, value = _dec(m.quantity), _dec(m.value)
        if rule == rules.INCOME and value:
            add(m.date, _TRADE, "income", asset, value)
        elif rule in (rules.SPLIT_ADD, rules.SPLIT_SET):
            day = m.date
            if not custody:
                near = [s for s in inputs.splits.get(asset, {}) if day - _SPLIT_WINDOW <= s <= day]
                if near:
                    day = max(near)
            add(day, _CORPORATE, rule, asset, qty)
        elif rule == rules.FRACTION_OUT:
            add(m.date, _TRADE, "remove", asset, qty)
        elif rule == rules.SUBSCRIPTION:
            add(m.date, _TRADE, "subscribe", asset, qty, value)
        elif rule == rules.REDEMPTION:
            add(inputs.merger_date(asset, m.date), _CLOSE, "close", asset)
            if value:
                add(m.date, _TRADE, "income", asset, value)
        elif rule == rules.TESOURO_BUY:
            add(m.date, _TRADE, "buy", asset, qty, value, _dec(m.unit_price))
        elif rule == rules.TESOURO_SELL:
            add(m.date, _TRADE, "sell", asset, qty, value, _dec(m.unit_price))
            sold_after[asset] = max(sold_after.get(asset, m.date), m.date)

    for ticker, splits in inputs.splits.items():
        for split_day, ratio in splits.items():
            b3_rows = b3_split_days.get(ticker, ())
            if any(split_day <= d <= split_day + _SPLIT_WINDOW for d in b3_rows):
                continue
            day = calendar.add(split_day, 3) if custody else split_day
            add(day, _CORPORATE, "yf_split", ticker, _dec(ratio), split_day)

    for product, maturity in inputs.maturities.items():
        if sold_after.get(product, _date.min) < maturity:
            add(maturity, _CLOSE, "close", product)

    for r in renames:
        add(r.date, _RENAME, "move", r.old, r.new, _dec(r.quantity))
    for a in adjustments:
        add(a.date, _ADJUST, "adjust", a.asset, _dec(a.quantity))

    events.sort(key=lambda e: e[:3])
    return events


def rebuild(
    inputs: Inputs,
    *,
    renames: list[Rename] = (),
    adjustments: list[Adjustment] = (),
    calendar: BusinessDays | None = None,
) -> Holdings:
    """Replay every event in date order; see the module docstring for the rules."""
    out = Holdings(tesouro=inputs.tesouro)
    qty: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    cost: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    last_price: dict[str, Decimal | None] = {}

    def neutral(day, asset, delta):
        held = qty[asset]
        moved = cost[asset] * delta / held if held > 0 else _ZERO
        if delta < 0 and -delta >= held:
            moved = -cost[asset]
        qty[asset] += delta
        cost[asset] += moved
        out.neutral.append(Neutral(day, asset, delta, moved))

    events = _events(inputs, renames, adjustments, calendar)
    for day, group in itertools.groupby(events, key=lambda e: e[0]):
        touched: set[str] = set()
        regrouped: set[str] = set()
        sale_price: dict[str, Decimal] = {}
        for _, _, _, action in group:
            kind, asset = action[0], action[1]
            if kind not in ("income", "subscribe"):
                touched.add(asset)
            if kind == "buy":
                amount, value, price = action[2], action[3], action[4]
                qty[asset] += amount
                cost[asset] += value
                last_price[asset] = price or last_price.get(asset)
                out.flows.append(Flow(day, asset, value))
            elif kind == "sell":
                amount, value = action[2], action[3]
                if amount:
                    sale_price[asset] = value / amount
                if qty[asset] > 0:
                    cost[asset] -= cost[asset] * min(amount, qty[asset]) / qty[asset]
                qty[asset] -= amount
                out.flows.append(Flow(day, asset, -value))
            elif kind == "income":
                out.income.append(Income(day, asset, action[2]))
            elif kind == rules.SPLIT_ADD:
                qty[asset] += action[2]
            elif kind == rules.SPLIT_SET:
                # One row per broker: the rows of the same day add up to the new total.
                qty[asset] = action[2] + (qty[asset] if asset in regrouped else _ZERO)
                regrouped.add(asset)
            elif kind == "yf_split":
                ratio, split_day = action[2], action[3]
                before = qty[asset]
                if ratio >= 1:
                    added = (before * (ratio - 1)).to_integral_value(rounding=ROUND_FLOOR)
                else:
                    added = (before * ratio).to_integral_value(rounding=ROUND_FLOOR) - before
                if added:
                    qty[asset] += added
                    out.unmatched_splits.append(SplitEvent(asset, split_day, added))
            elif kind == "remove":
                qty[asset] -= action[2]
            elif kind == "subscribe":
                underlying = _underlying(asset, qty)
                if underlying is None:
                    continue
                touched.add(underlying)
                qty[underlying] += action[2]
                cost[underlying] += action[3]
                out.flows.append(Flow(day, underlying, action[3]))
            elif kind == "close":
                if qty[asset] > _QTY_EPSILON:
                    neutral(day, asset, -qty[asset])
            elif kind == "move":
                new, amount = action[2], action[3]
                touched.add(new)
                held = qty[asset]
                moved = cost[asset] * amount / held if held > 0 else _ZERO
                qty[asset] -= amount
                cost[asset] -= moved
                qty[new] += amount
                cost[new] += moved
                last_price.setdefault(new, last_price.get(asset))
            elif kind == "adjust":
                neutral(day, asset, action[2])
        for asset, price in sale_price.items():
            if qty[asset] < -_QTY_EPSILON:
                # Shares bought before the exports start: the day's net shortfall comes
                # in neutrally, at the sale price when there is no close, so the sale
                # is not booked as pure gain.
                opening = Neutral(day, asset, -qty[asset], -qty[asset] * price)
                qty[asset] = _ZERO
                out.neutral.append(opening)
                out.openings.append(opening)
        for asset in touched:
            out.steps.setdefault(asset, []).append(
                Step(day, qty[asset], cost[asset], last_price.get(asset))
            )
    return out


def _underlying(right: str, qty: dict[str, Decimal]) -> str | None:
    """The held ticker sharing the right's 4-letter root, largest position first."""
    candidates = [
        (held, ticker)
        for ticker, held in qty.items()
        if ticker != right and ticker[:4] == right[:4] and held > _QTY_EPSILON
    ]
    return max(candidates)[1] if candidates else None
