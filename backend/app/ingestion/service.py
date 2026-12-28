"""Import orchestration: parse a B3 export and persist it idempotently.

``import_file`` dispatches on ``kind`` to the right parser, then replaces the prior
rows of that kind. Parsing happens *before* any delete, so a malformed file raises
``ValueError`` (-> HTTP 400) and leaves the database untouched.

The date-keyed exports (``transactions``, ``proventos``) replace only the window
they cover: the delete is scoped to the min/max date of the incoming rows. The B3
portal caps the Proventos export at 12 months, so a full history has to arrive as
one file per period; a table-wide delete would make each upload discard the last.
Re-uploading the same period stays idempotent because the window is identical, and
a file with no usable dates deletes nothing rather than wiping the table.

``positions`` is the exception and still replaces everything: it is a snapshot, not
a series. Its ``Preço Médio (Compra)`` is cumulative over the exported window, so
summaries from different periods cannot be merged and the newest file has to win
outright.

``transactions`` carries a second scope on top of the window, ``origin='import'``,
so manually-entered trades (task 02b, ``origin='manual'``) survive re-imports.

``posicao`` (Relatório Consolidado Mensal) is keyed by the month it reports, so a
re-upload replaces that month alone and months accumulate into a history.

``movimentacao`` follows the same window rule as ``transactions``: an upload
replaces the stored rows dated within its own first..last date and keeps the rest.
"""

from __future__ import annotations

from datetime import date as _date
from io import BytesIO

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.ingestion import movements, position_report, positions, proventos, transactions
from app.models import Movement, PositionReport, PositionSummary, Provento, Transaction

VALID_KINDS = ("positions", "transactions", "proventos", "posicao", "movimentacao")


def import_file(
    db: Session, kind: str, file_bytes: bytes, filename: str | None = None
) -> dict:
    """Parse and persist one uploaded export; return an import summary dict."""
    if kind not in VALID_KINDS:
        raise ValueError(
            f"Tipo de importação inválido: '{kind}'. Use um de {list(VALID_KINDS)}."
        )

    buffer = BytesIO(file_bytes)
    if kind == "positions":
        rows, warnings = positions.parse_summary(buffer)
        _replace_positions(db, rows)
    elif kind == "transactions":
        rows, warnings = transactions.parse_transactions(buffer, filename)
        _replace_transactions(db, rows, filename)
    elif kind == "posicao":
        rows, warnings = position_report.parse_position_report(buffer, filename)
        _replace_position_report(db, rows, filename)
    elif kind == "movimentacao":
        rows, warnings = movements.parse_movements(buffer, filename)
        _replace_movements(db, rows, filename)
    else:  # proventos
        rows, warnings = proventos.parse_proventos(buffer)
        _replace_proventos(db, rows, filename)

    db.commit()
    tickers = sorted({r["ticker"] for r in rows if r.get("ticker")})
    return {
        "kind": kind,
        "rows_imported": len(rows),
        "tickers": tickers,
        "warnings": warnings,
    }


def import_status(db: Session) -> dict:
    """Row counts, latest ``imported_at`` and covered period per ingested table."""
    return {
        "transactions": _table_status(
            db,
            Transaction,
            Transaction.imported_at,
            Transaction.trade_date,
            Transaction.trade_date,
        ),
        "position_summary": _table_status(
            db,
            PositionSummary,
            PositionSummary.imported_at,
            PositionSummary.period_start,
            PositionSummary.period_end,
        ),
        "proventos": _table_status(
            db, Provento, Provento.imported_at, Provento.pay_date, Provento.pay_date
        ),
        "position_report": _table_status(
            db,
            PositionReport,
            PositionReport.imported_at,
            PositionReport.reference_date,
            PositionReport.reference_date,
        ),
        "movements": _table_status(
            db, Movement, Movement.imported_at, Movement.date, Movement.date
        ),
    }


# --- persistence helpers -------------------------------------------------------


def _replace_positions(db: Session, rows: list[dict]) -> None:
    db.execute(delete(PositionSummary))
    db.add_all([PositionSummary(**row) for row in rows])


def _replace_transactions(
    db: Session, rows: list[dict], filename: str | None
) -> None:
    window = _date_window(rows, "trade_date")
    if window:
        start, end = window
        # The origin scope keeps manual entries (task 02b) out of the delete.
        db.execute(
            delete(Transaction)
            .where(Transaction.origin == "import")
            .where(Transaction.trade_date.between(start, end))
        )
    db.add_all(
        [Transaction(origin="import", source_file=filename, **row) for row in rows]
    )


def _replace_proventos(db: Session, rows: list[dict], filename: str | None) -> None:
    window = _date_window(rows, "pay_date")
    if window:
        start, end = window
        covered = Provento.pay_date.between(start, end)
        # Undated rows belong to no window, so a scoped delete would never reach
        # them and they would pile up across uploads. Clear them with the first
        # window that brings undated rows of its own.
        if any(row.get("pay_date") is None for row in rows):
            covered = or_(covered, Provento.pay_date.is_(None))
        db.execute(delete(Provento).where(covered))
    db.add_all([Provento(source_file=filename, **row) for row in rows])


def _replace_movements(db: Session, rows: list[dict], filename: str | None) -> None:
    window = _date_window(rows, "date")
    if window:
        start, end = window
        db.execute(delete(Movement).where(Movement.date.between(start, end)))
    db.add_all([Movement(source_file=filename, **row) for row in rows])


def _replace_position_report(
    db: Session, rows: list[dict], filename: str | None
) -> None:
    """Replace the reported month; other months stay so history accumulates."""
    months = {row["reference_date"] for row in rows}
    if months:
        db.execute(
            delete(PositionReport).where(PositionReport.reference_date.in_(months))
        )
    db.add_all([PositionReport(source_file=filename, **row) for row in rows])


def _date_window(rows: list[dict], field: str) -> tuple[_date, _date] | None:
    """Min/max of ``field`` across ``rows``, or ``None`` when nothing is dated."""
    dates = [row[field] for row in rows if row.get(field) is not None]
    if not dates:
        return None
    return min(dates), max(dates)


def _table_status(db: Session, model, imported_at_col, start_col, end_col) -> dict:
    count = db.execute(select(func.count()).select_from(model)).scalar_one()
    last = db.execute(select(func.max(imported_at_col))).scalar_one()
    start, end = db.execute(select(func.min(start_col), func.max(end_col))).one()
    return {
        "rows": int(count or 0),
        "last_imported_at": last,
        "coverage_start": start,
        "coverage_end": end,
    }
