"""SQLAlchemy 2.0 ORM models — the persistence contract for tasks 02-13.

Field names here are load-bearing: later layers (ingestion, quotes, positions,
evolution, rebalancing, accounting) read/write these exact columns. Conventions:
canonical ticker = uppercase, no trailing `F`; dates stored ISO (`DATE`); money in
`Numeric` (2dp at the domain layer per README §7).

CNPJ overrides intentionally do NOT live here — they stay in the legacy xlsx via
`core.save_overrides` for accounting compatibility (see task 01, step 4 note).
"""

from datetime import date as _date, datetime as _datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    Date,
    DateTime,
    Numeric,
    String,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> _datetime:
    return _datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Transaction(Base):
    """One row per trade — from the *histórico* export or manual entry (task 02b).

    `origin` distinguishes imported vs. manual rows so a re-import can replace only
    `origin='import'` rows while preserving manual ones.
    """

    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_date: Mapped[_date] = mapped_column(Date, nullable=False, index=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False, index=True)
    market: Mapped[str] = mapped_column(String, nullable=False)  # 'a_vista' | 'fracionario'
    side: Mapped[str] = mapped_column(String, nullable=False)  # 'buy' | 'sell'
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    institution: Mapped[str | None] = mapped_column(String, nullable=True)
    origin: Mapped[str] = mapped_column(
        String, nullable=False, default="import", server_default="import"
    )  # 'import' | 'manual'
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    source_file: Mapped[str | None] = mapped_column(String, nullable=True)
    imported_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )


class PositionSummary(Base):
    """One row per ticker — from the *Negociação - Resumo* export."""

    __tablename__ = "position_summary"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False, index=True)
    institution: Mapped[str | None] = mapped_column(String, nullable=True)
    qty_buy: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=True)
    qty_sell: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=True)
    qty_net: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=True)
    avg_price_buy: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=True)
    avg_price_sell: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=True)
    period_start: Mapped[_date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[_date | None] = mapped_column(Date, nullable=True)
    imported_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )


class Provento(Base):
    """Income event — from the *Proventos Recebidos* export."""

    __tablename__ = "proventos"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False, index=True)
    pay_date: Mapped[_date | None] = mapped_column(Date, nullable=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    institution: Mapped[str | None] = mapped_column(String, nullable=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=True)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=True)
    net_value: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=True)
    source_file: Mapped[str | None] = mapped_column(String, nullable=True)
    imported_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )


class Movement(Base):
    """One row of the B3 *Movimentação* export, stored as exported.

    The export mixes events the return curve needs (income, splits, mergers,
    Tesouro purchases) with settlement and lending noise. Rows are kept raw and the
    holdings rebuild decides what each one means, so a rule change never needs a
    re-import.
    """

    __tablename__ = "movements"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[_date] = mapped_column(Date, nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String, nullable=False)  # 'credit' | 'debit'
    kind: Mapped[str] = mapped_column(String, nullable=False)
    product: Mapped[str] = mapped_column(String, nullable=False)
    # Absent for Tesouro and fixed income, which have no negotiation code.
    ticker: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    institution: Mapped[str | None] = mapped_column(String, nullable=True)
    source_file: Mapped[str | None] = mapped_column(String, nullable=True)
    imported_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )


class PositionReport(Base):
    """One position line from the B3 monthly report or daily position export.

    The Resumo de Negociação only records buys and sells, so conversions,
    grupamentos and incorporações never reach it and its net quantity drifts from
    reality. This report is the custodian's own view of what is held, including
    lent shares and fixed income, so it is what reconciles the portfolio.
    """

    __tablename__ = "position_report"

    id: Mapped[int] = mapped_column(primary_key=True)
    reference_date: Mapped[_date] = mapped_column(Date, nullable=False, index=True)
    # 'acao' | 'bdr' | 'etf' | 'fundo' | 'emprestimo' | 'renda_fixa' | 'tesouro'
    category: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # Absent for fixed income, which has no negotiation code.
    ticker: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    product: Mapped[str] = mapped_column(String, nullable=False)
    institution: Mapped[str | None] = mapped_column(String, nullable=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    price: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    value: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    # "Valor Aplicado", present only on the Tesouro Direto sheet.
    cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    # Indexador for fixed income, Tipo for ETFs ("Internacional"); NULL otherwise
    # and on rows imported before the column existed.
    subtype: Mapped[str | None] = mapped_column(String, nullable=True)
    source_file: Mapped[str | None] = mapped_column(String, nullable=True)
    imported_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )


class AllocationGroupTarget(Base):
    """Share of the whole portfolio one allocation group should hold."""

    __tablename__ = "allocation_group_targets"

    group: Mapped[str] = mapped_column(String, primary_key=True)
    target_pct: Mapped[Decimal] = mapped_column(Numeric(9, 4), nullable=False)


class AllocationAssetTarget(Base):
    """Share of its group one asset should hold.

    ``key`` is a ticker or a fixed-income bucket (``RF:IPCA``). The group is stored
    rather than derived on read so it cannot move once the user has balanced it.
    """

    __tablename__ = "allocation_asset_targets"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    group: Mapped[str] = mapped_column(String, nullable=False)
    target_pct: Mapped[Decimal] = mapped_column(Numeric(9, 4), nullable=False)


class QuoteCache(Base):
    """Daily closes cached from the quote providers (task 03). PK = (ticker, date)."""

    __tablename__ = "quote_cache"

    ticker: Mapped[str] = mapped_column(String, primary_key=True)
    date: Mapped[_date] = mapped_column(Date, primary_key=True)
    close: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    source: Mapped[str | None] = mapped_column(String, nullable=True)  # 'brapi' | 'yfinance'
    fetched_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )


class DailySeries(Base):
    """One value of an external daily series. PK = (key, date).

    Keys: ``B3:<TICKER>`` official close from the B3 monthly files, ``PX:<TICKER>``
    yfinance close, both as traded (not split-adjusted), ``TD:<Tipo>:<maturity>``
    Tesouro PU, ``CDI`` daily rate in %, ``IBOV`` close and ``SPLIT:<TICKER>`` the
    yfinance split ratio on its ex-date.
    """

    __tablename__ = "daily_series"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    date: Mapped[_date] = mapped_column(Date, primary_key=True)
    value: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)


class SeriesMeta(Base):
    """What has been fetched for one ``daily_series`` key, and when it was tried.

    ``covered_from``/``covered_to`` are the first and last dates actually received,
    so a day the provider had not published yet is asked for again later.

    B3 prices have one row per ticker and month, ``B3:<TICKER>:<YYYY-MM>``. There,
    coverage is the whole month and means its file was parsed, even when it had no
    close for the ticker.
    """

    __tablename__ = "series_meta"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    covered_from: Mapped[_date | None] = mapped_column(Date, nullable=True)
    covered_to: Mapped[_date | None] = mapped_column(Date, nullable=True)
    attempted_at: Mapped[_datetime | None] = mapped_column(DateTime, nullable=True)


class Snapshot(Base):
    """Cached equity-curve point per day (tasks 05/13). PK = date."""

    __tablename__ = "snapshots"

    date: Mapped[_date] = mapped_column(Date, primary_key=True)
    total_value: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=True)
    total_cost: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=True)
    contributions_to_date: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=True)
    cumulative_proventos: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=True)
    computed_at: Mapped[_datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )
