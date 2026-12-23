"""Pydantic response models for the data-ingestion API (task 02).

Subclasses the shared :class:`app.schemas.APIModel` so responses read cleanly from
either dicts or ORM objects.
"""

from __future__ import annotations

from datetime import date, datetime

from app.schemas import APIModel


class ImportSummary(APIModel):
    """Result of a single ``POST /api/import/{kind}`` upload."""

    kind: str
    rows_imported: int
    tickers: list[str]
    warnings: list[str]


class TableStatus(APIModel):
    """Row count, latest import timestamp and covered period for one table."""

    rows: int
    last_imported_at: datetime | None = None
    # Oldest and newest event date currently stored. Since imports replace only the
    # window they cover, this is what tells the user how much history is loaded.
    coverage_start: date | None = None
    coverage_end: date | None = None


class ImportStatus(APIModel):
    """What data is currently loaded (``GET /api/imports/status``)."""

    transactions: TableStatus
    position_summary: TableStatus
    proventos: TableStatus
    position_report: TableStatus
    movements: TableStatus
