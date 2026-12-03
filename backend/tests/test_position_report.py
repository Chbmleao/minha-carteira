"""Tests for the B3 position importers (monthly report and daily export) and the
reconciliation view.

Built from synthetic workbooks rather than a sample file so they exercise the
shapes that broke against the real exports: the ``Total`` trailer rows that end
every sheet, the Renda Fixa sheet writing its value under a different column per
product, and the daily export's one-row-per-contract Empréstimos sheet.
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
DAILY_FILENAME = "posicao-2026-12-03-09-58-37.xlsx"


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
    message = str(exc.value)
    assert "nome do arquivo" in message
    # Both accepted names are spelled out, so the fix is obvious from the error.
    assert "posicao-AAAA-MM-DD" in message
    assert "relatorio-consolidado-mensal-AAAA-mes" in message


def test_daily_export_is_dated_the_weekday_before_its_download():
    assert reference_date_from_filename(DAILY_FILENAME) == date(2026, 12, 2)
    # Downloaded on a Monday: the position is Friday's close.
    assert reference_date_from_filename(
        "posicao-2026-12-07-08-00-00.xlsx"
    ) == date(2026, 12, 4)


def test_daily_filename_with_an_impossible_date_gets_the_format_error():
    assert reference_date_from_filename("posicao-2026-02-30-10-00-00.xlsx") is None


def test_workbook_without_position_sheets_is_rejected():
    content = _workbook({"Planilha1": pd.DataFrame([{"Produto": "VALE3"}])})
    with pytest.raises(ValueError) as exc:
        parse_position_report(io.BytesIO(content), DAILY_FILENAME)
    assert "não reconhecida" in str(exc.value)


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


def _with_trailer(rows: list[dict], value_column: str) -> pd.DataFrame:
    """Daily sheets end with a blank row and a "Total" row, ``Produto`` empty."""
    return pd.DataFrame(
        rows
        + [
            {"Produto": ""},
            {"Produto": "", value_column: "Total"},
            {"Produto": "", value_column: 9999.99},
        ]
    )


def _daily_export() -> bytes:
    """Mirrors the layout of a real ``posicao-*.xlsx``: bare sheet names, one
    Empréstimos row per contract, Renda Fixa valued under CURVA or FECHAMENTO."""
    emprestimos = _with_trailer(
        [
            {
                "Produto": "IVVB11 - ISHARES S&P 500 FUNDO DE ÍNDICE",
                "Natureza": "Doador",
                "Quantidade": 60,
                "Preço de Fechamento": 410.5,
                "Valor Atualizado": 24630.0,
            },
            {
                "Produto": "IVVB11 - ISHARES S&P 500 FUNDO DE ÍNDICE",
                "Natureza": "Doador",
                "Quantidade": 43,
                "Preço de Fechamento": 410.5,
                "Valor Atualizado": 17651.5,
            },
            {
                "Produto": "VALE3 - VALE S.A.",
                "Natureza": "Tomador",
                "Quantidade": 100,
                "Preço de Fechamento": 57.0,
                "Valor Atualizado": 5700.0,
            },
            {
                "Produto": "TAEE11 - TRANSMISSORA ALIANÇA DE ENERGIA ELÉTRICA S.A.",
                "Natureza": None,
                "Quantidade": 40,
                "Preço de Fechamento": 40.0,
                "Valor Atualizado": 1600.0,
            },
        ],
        "Valor Atualizado",
    )
    etf = _with_trailer(
        [
            {
                "Produto": "IVVB11 - ISHARES S&P 500 FUNDO DE ÍNDICE   ",
                "Tipo": "Internacional",
                "Quantidade": 14,
                "Preço de Fechamento": 410.5,
                "Valor Atualizado": 5747,
            }
        ],
        "Valor Atualizado",
    )
    fundos = _with_trailer(
        [
            {
                "Produto": "XPML11 - XP MALLS FDO INV IMOB FII RESP LIM",
                "Tipo": "Cotas",
                "Quantidade": 10,
                "Preço de Fechamento": 105.0,
                "Valor Atualizado": 1050.0,
            }
        ],
        "Valor Atualizado",
    )
    renda_fixa = _with_trailer(
        [
            {
                "Produto": "CDB - BANCO INTER S/A",
                "Indexador": "DI",
                "Quantidade": 2000,
                "Valor Atualizado MTM": "-",
                "Valor Atualizado CURVA": 2511.65,
                "Valor Atualizado FECHAMENTO": "-",
            },
            {
                "Produto": "CRI - RIZA SECURITIZADORA S.A.",
                "Indexador": "DI",
                "Quantidade": 1,
                "Valor Atualizado MTM": "-",
                "Valor Atualizado CURVA": "-",
                "Valor Atualizado FECHAMENTO": 569.23,
            },
        ],
        "Valor Atualizado FECHAMENTO",
    )
    tesouro = _with_trailer(
        [
            {
                "Produto": "Tesouro Prefixado 2031",
                "Indexador": "prefixado",
                "Quantidade": 2.5,
                "Valor Aplicado": 1800.0,
                "Valor Atualizado": 2004.12,
            }
        ],
        "Valor Atualizado",
    )
    return _workbook(
        {
            "Empréstimos": emprestimos,
            "ETF": etf,
            "Fundo de Investimento": fundos,
            "Renda Fixa": renda_fixa,
            "Tesouro Direto": tesouro,
        }
    )


def test_daily_export_rows_and_warnings():
    rows, warnings = parse_position_report(io.BytesIO(_daily_export()), DAILY_FILENAME)

    assert {row["reference_date"] for row in rows} == {date(2026, 12, 2)}
    # Two contracts, one ETF line, TAEE11 with a blank Natureza, two fixed income
    # lines and one Tesouro; the Tomador contract and every trailer are gone.
    assert len(rows) == 8
    assert all(row["ticker"] != "VALE3" for row in rows)
    assert warnings == ["1 contrato(s) como tomador ignorado(s)."]

    by_category = {}
    for row in rows:
        by_category.setdefault(row["category"], []).append(row)
    assert {row["ticker"] for row in by_category["emprestimo"]} == {"IVVB11", "TAEE11"}
    (etf,) = by_category["etf"]
    assert etf["product"] == "IVVB11 - ISHARES S&P 500 FUNDO DE ÍNDICE"
    assert etf["subtype"] == "Internacional"
    assert by_category["fundo"][0]["subtype"] is None
    assert by_category["emprestimo"][0]["subtype"] is None
    assert by_category["tesouro"][0]["subtype"] == "prefixado"
    values = {row["product"]: row["value"] for row in by_category["renda_fixa"]}
    assert values == {
        "CDB - BANCO INTER S/A": 2511.65,
        "CRI - RIZA SECURITIZADORA S.A.": 569.23,
    }
    assert {row["subtype"] for row in by_category["renda_fixa"]} == {"DI"}


def test_daily_export_sums_lent_contracts_into_the_position(db):
    service.import_file(db, "posicao", _daily_export(), DAILY_FILENAME)

    from app.portfolio.positions import build_positions

    view = build_positions(db, quote_service=_NoQuotes())
    quantities = {p.ticker: p.quantity for p in view.positions}
    assert quantities["IVVB11"] == 117
    assert quantities["TAEE11"] == 40
    assert "VALE3" not in quantities
    stored = db.execute(
        select(PositionReport.subtype).where(PositionReport.category == "etf")
    ).scalar_one()
    assert stored == "Internacional"


def test_sheet_names_match_regardless_of_case_and_accents():
    content = _workbook(
        {
            "ACOES": _acoes(
                [{"Produto": "VALE3 - VALE S.A.", "Quantidade": 1, "Valor Atualizado": 57}]
            ),
            "Emprestimos": _acoes(
                [{"Produto": "SUZB3 - SUZANO", "Quantidade": 2, "Valor Atualizado": 80}]
            ),
        }
    )
    rows, _ = parse_position_report(io.BytesIO(content), DAILY_FILENAME)
    assert {(row["category"], row["ticker"]) for row in rows} == {
        ("acao", "VALE3"),
        ("emprestimo", "SUZB3"),
    }


def test_init_db_adds_subtype_to_an_existing_database(tmp_path, monkeypatch):
    from sqlalchemy import inspect

    from app import db as db_module

    legacy = create_engine(f"sqlite:///{tmp_path / 'old.db'}", future=True)
    with legacy.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE position_report ("
            "id INTEGER PRIMARY KEY, reference_date DATE NOT NULL, "
            "category VARCHAR NOT NULL, ticker VARCHAR, product VARCHAR NOT NULL, "
            "institution VARCHAR, quantity NUMERIC(18, 8), price NUMERIC(18, 6), "
            "value NUMERIC(18, 2) NOT NULL, cost NUMERIC(18, 2), source_file VARCHAR, "
            "imported_at DATETIME NOT NULL)"
        )
        conn.exec_driver_sql(
            "INSERT INTO position_report (reference_date, category, ticker, product, "
            "value, imported_at) VALUES ('2026-06-30', 'acao', 'VALE3', 'VALE3 - VALE', "
            "100, '2026-07-01 00:00:00')"
        )
    monkeypatch.setattr(db_module, "engine", legacy)

    db_module.init_db()
    db_module.init_db()

    columns = {c["name"] for c in inspect(legacy).get_columns("position_report")}
    assert "subtype" in columns
    with legacy.connect() as conn:
        subtypes = conn.exec_driver_sql("SELECT subtype FROM position_report").all()
    assert subtypes == [(None,)]
    legacy.dispose()


class _NoQuotes:
    """Quote service stub: forces the report's own close to be used."""

    def latest(self, tickers):
        return {}


def test_daily_export_warns_about_a_product_with_no_value():
    acoes = _with_trailer(
        [
            {
                "Produto": "VALE3 - VALE S.A.",
                "Quantidade": 10,
                "Preço de Fechamento": 57.0,
                "Valor Atualizado": 570.0,
            },
            {
                "Produto": "PETR4 - PETROBRAS",
                "Quantidade": 5,
                "Preço de Fechamento": "-",
                "Valor Atualizado": "-",
            },
        ],
        "Valor Atualizado",
    )
    rows, warnings = parse_position_report(io.BytesIO(_workbook({"Acoes": acoes})), DAILY_FILENAME)

    assert [row["ticker"] for row in rows] == ["VALE3"]
    assert warnings == ["1 linha(s) sem valor ignorada(s)."]
