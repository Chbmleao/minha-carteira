"""Tests for the Relatório Consolidado Mensal importer and the reconciliation view.

Built from synthetic workbooks rather than a sample file so they exercise the two
shapes that broke against the real export: the ``Total`` trailer rows that end
every sheet, and the Renda Fixa sheet writing its value under a different column
per product.
"""

from __future__ import annotations

import io
from datetime import date

import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.ingestion import service
from app.ingestion.position_report import (
    parse_position_report,
    reference_date_from_filename,
)
from app.models import Base, PositionReport

FILENAME = "relatorio-consolidado-mensal-2026-junho.xlsx"


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session: Session = sessionmaker(bind=engine, future=True)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _workbook(sheets: dict[str, pd.DataFrame]) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer) as writer:
        for name, frame in sheets.items():
            frame.to_excel(writer, sheet_name=name, index=False)
    return buffer.getvalue()


def _acoes(rows: list[dict]) -> pd.DataFrame:
    # The real sheet always closes with a blank spacer and a "Total" trailer.
    return pd.DataFrame(
        rows
        + [
            {"Produto": None, "Quantidade": None, "Valor Atualizado": None},
            {"Produto": None, "Quantidade": None, "Valor Atualizado": "Total"},
        ]
    )


def test_reference_date_is_the_last_day_of_the_reported_month():
    assert reference_date_from_filename(FILENAME) == date(2026, 6, 30)
    assert reference_date_from_filename(
        "relatorio-consolidado-mensal-2025-dezembro.xlsx"
    ) == date(2025, 12, 31)


def test_filename_without_a_month_is_rejected():
    content = _workbook({"Posição - Ações": _acoes([])})
    with pytest.raises(ValueError) as exc:
        parse_position_report(io.BytesIO(content), "sem-data.xlsx")
    assert "nome do arquivo" in str(exc.value)


def test_total_and_blank_trailer_rows_are_not_positions():
    content = _workbook(
        {
            "Posição - Ações": _acoes(
                [
                    {
                        "Produto": "VALE3 - VALE S.A.",
                        "Quantidade": 14,
                        "Valor Atualizado": 1090.32,
                    }
                ]
            )
        }
    )
    rows, _ = parse_position_report(io.BytesIO(content), FILENAME)

    assert len(rows) == 1
    assert rows[0]["ticker"] == "VALE3"
    assert rows[0]["value"] == 1090.32


def test_fixed_income_value_is_read_from_whichever_column_carries_it():
    """CDB reports under CURVA, CRI spills into the unnamed trailing column."""
    renda_fixa = pd.DataFrame(
        [
            {
                "Produto": "CDB - BANCO INTER S/A",
                "Quantidade": 215158,
                "Valor Atualizado MTM": "-",
                "Valor Atualizado CURVA": 2511.65,
                "Unnamed: 18": "-",
            },
            {
                "Produto": "CRI - RIZA SECURITIZADORA S.A.",
                "Quantidade": 1,
                "Valor Atualizado MTM": "-",
                "Valor Atualizado CURVA": "-",
                "Unnamed: 18": 569.23,
            },
        ]
    )
    rows, _ = parse_position_report(
        io.BytesIO(_workbook({"Posição - Renda Fixa": renda_fixa})), FILENAME
    )

    by_product = {row["product"]: row for row in rows}
    assert by_product["CDB - BANCO INTER S/A"]["value"] == 2511.65
    assert by_product["CRI - RIZA SECURITIZADORA S.A."]["value"] == 569.23
    # Fixed income has no negotiation code, so it must never match a ticker.
    assert all(row["ticker"] is None for row in rows)


def test_reimporting_a_month_replaces_only_that_month(db):
    june = _workbook(
        {
            "Posição - Ações": _acoes(
                [{"Produto": "VALE3 - VALE", "Quantidade": 10, "Valor Atualizado": 100}]
            )
        }
    )
    july = _workbook(
        {
            "Posição - Ações": _acoes(
                [{"Produto": "VALE3 - VALE", "Quantidade": 20, "Valor Atualizado": 200}]
            )
        }
    )
    service.import_file(db, "posicao", june, FILENAME)
    service.import_file(
        db, "posicao", july, "relatorio-consolidado-mensal-2026-julho.xlsx"
    )

    months = sorted(
        db.execute(select(PositionReport.reference_date)).scalars().all()
    )
    assert months == [date(2026, 6, 30), date(2026, 7, 31)]

    # Same month again: replaced, not duplicated.
    service.import_file(db, "posicao", june, FILENAME)
    assert len(db.execute(select(PositionReport)).scalars().all()) == 2


def test_lent_shares_count_towards_the_reported_quantity(db):
    content = _workbook(
        {
            "Posição - Ações": _acoes(
                [{"Produto": "SUZB3 - SUZANO", "Quantidade": 20, "Valor Atualizado": 795}]
            ),
            "Posição - Empréstimos": _acoes(
                [{"Produto": "SUZB3 - SUZANO", "Quantidade": 68, "Valor Atualizado": 2703}]
            ),
        }
    )
    service.import_file(db, "posicao", content, FILENAME)

    from app.portfolio.reconciliation import build_reconciliation

    result = build_reconciliation(db)
    suzb3 = next(d for d in result["divergences"] if d["ticker"] == "SUZB3")
    assert suzb3["reported_quantity"] == 88
    assert suzb3["on_loan"] == 68
    # Nothing was traded into the app, so the whole reported amount is the gap.
    assert suzb3["traded_quantity"] == 0


def _summary_row(ticker: str, qty: float, avg: float):
    from app.models import PositionSummary

    return PositionSummary(
        ticker=ticker,
        qty_net=qty,
        avg_price_buy=avg,
        period_end=date(2026, 6, 30),
    )


def test_report_quantity_supersedes_the_traded_one_keeping_the_cost_paid(db):
    """A bonificação adds shares without cost, so the average price must drop."""
    db.add(_summary_row("SOJA3", 100, 10))  # R$ 1000 actually paid
    db.commit()
    content = _workbook(
        {
            "Posição - Ações": _acoes(
                [{"Produto": "SOJA3 - BOA SAFRA", "Quantidade": 125, "Valor Atualizado": 1500}]
            )
        }
    )
    service.import_file(db, "posicao", content, FILENAME)

    from app.portfolio.positions import build_positions

    view = build_positions(db, quote_service=_NoQuotes())
    soja = next(p for p in view.positions if p.ticker == "SOJA3")
    assert soja.quantity == 125
    assert soja.invested == 1000.0
    assert soja.avg_price == pytest.approx(8.0)
    assert soja.cost_basis_missing is False


def test_ticker_only_in_the_report_is_flagged_as_missing_cost(db):
    content = _workbook(
        {
            "Posição - BDR": _acoes(
                [{"Produto": "M1TA34 - META", "Quantidade": 4, "Valor Atualizado": 413.92}]
            )
        }
    )
    service.import_file(db, "posicao", content, FILENAME)

    from app.portfolio.positions import build_positions

    view = build_positions(db, quote_service=_NoQuotes())
    meta = next(p for p in view.positions if p.ticker == "M1TA34")
    assert meta.cost_basis_missing is True
    assert meta.invested == 0.0


def test_fixed_income_lands_in_the_totals_and_its_own_class(db):
    tesouro = pd.DataFrame(
        [
            {
                "Produto": "Tesouro Selic 2031",
                "Quantidade": 0.25,
                "Valor Aplicado": 4000,
                "Valor Atualizado": 4814.71,
            }
        ]
    )
    service.import_file(
        db, "posicao", _workbook({"Posição - Tesouro Direto": tesouro}), FILENAME
    )

    from app.portfolio.positions import build_positions

    view = build_positions(db, quote_service=_NoQuotes())
    assert view.totals.market_value == pytest.approx(4814.71)
    # Valor Aplicado is the real cost, so the gain is not invented.
    assert view.totals.invested == pytest.approx(4000)
    assert [a.asset_class for a in view.allocation_by_class] == ["Tesouro Direto"]
    # Fixed income has no ticker, so it never becomes a position row.
    assert view.positions == []


class _NoQuotes:
    """Quote service stub: forces the report's own close to be used."""

    def latest(self, tickers):
        return {}
