"""Movimentação importer: parsing, rule classification and window replacement."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.ingestion import movements, service
from app.models import Base, Movement
from tests.b3_files import movement, movimentacao, workbook


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _parse(rows):
    return movements.parse_movements(io.BytesIO(movimentacao(rows)))


def _stored(db):
    return db.scalars(select(Movement).order_by(Movement.date, Movement.id)).all()


def test_parses_columns_and_dash_cells_as_null():
    rows, warnings = _parse(
        [
            movement("05/03/2024", "Rendimento", "ABCD11 - FUNDO TESTE FII", 10, 0.5, 5),
            movement("06/03/2024", "Transferência", "WXYZ3 - EMPRESA TESTE S.A.", 3),
        ]
    )
    assert warnings == []
    first, second = rows
    assert first == {
        "date": date(2024, 3, 5),
        "direction": "credit",
        "kind": "Rendimento",
        "product": "ABCD11 - FUNDO TESTE FII",
        "ticker": "ABCD11",
        "quantity": 10.0,
        "unit_price": 0.5,
        "value": 5.0,
        "institution": "CORRETORA TESTE S.A.",
    }
    assert second["ticker"] == "WXYZ3"
    assert second["unit_price"] is None
    assert second["value"] is None


def test_brazilian_formatted_numbers_and_debit_direction():
    rows, _ = _parse(
        [
            movement(
                "10/04/2024",
                "Compra",
                "Tesouro IPCA+ 2032",
                "0,25",
                "3.210,40",
                "802,60",
            ),
            movement("11/04/2024", "Fração em Ativos", "WXYZ3 - EMPRESA", "0,5", debit=True),
        ]
    )
    bond, fraction = rows
    assert bond["ticker"] is None
    assert bond["quantity"] == 0.25
    assert bond["unit_price"] == 3210.40
    assert bond["value"] == 802.60
    assert fraction["direction"] == "debit"


def test_kinds_match_ignoring_case_accents_and_slash_spacing():
    product = "WXYZ3 - EMPRESA TESTE S.A."
    assert movements.classify("credit", "JUROS SOBRE CAPITAL PROPRIO", product, 1) == movements.INCOME
    assert movements.classify("credit", "  bonificacao em ativos ", product, None) == movements.SPLIT_ADD
    assert movements.fold("COMPRA / VENDA") == movements.fold("Compra/Venda")
    assert movements.classify("debit", "Direitos de Subscrição - Não Exercido", product, None) == movements.IGNORE


def test_a_cancelled_cash_event_is_ignored_without_a_warning():
    rows, warnings = _parse(
        [movement("01/02/2024", "Evento em Dinheiro - Excluído", "WXYZ3 - EMPRESA", 1, debit=True)]
    )
    assert len(rows) == 1
    assert warnings == []


def test_unknown_kind_is_listed_once_in_the_warnings():
    rows, warnings = _parse(
        [
            movement("01/02/2024", "Evento Inventado", "WXYZ3 - EMPRESA", 1, debit=True),
            movement("02/02/2024", "Evento Inventado", "WXYZ3 - EMPRESA", 1, debit=True),
        ]
    )
    assert len(rows) == 2
    assert warnings == [
        "Movimentação(ões) não reconhecida(s), ignorada(s): Evento Inventado."
    ]


def test_out_of_scope_product_is_checked_before_the_unknown_kind_warning():
    rows, warnings = _parse(
        [
            movement("01/02/2024", "PAGAMENTO DE JUROS", "CRI - 99X0000001 - SECURITIZADORA TESTE", 1, 1, 10),
            movement("01/02/2024", "RESGATE ANTECIPADO/", "CDB - CDB000TESTE - BANCO TESTE S/A", 1, 1, 10, debit=True),
        ]
    )
    assert warnings == []
    assert all(row["ticker"] is None for row in rows)
    assert movements.classify("credit", "Rendimento", "CRI - X - Y", 10) == movements.IGNORE


def test_lending_fee_is_income_only_with_a_positive_value():
    product = "WXYZ3 - EMPRESA"
    assert movements.classify("credit", "Empréstimo", product, 0.14) == movements.INCOME
    assert movements.classify("credit", "Empréstimo", product, None) == movements.IGNORE


def test_tesouro_debit_with_a_value_is_a_sale_whatever_its_name():
    assert movements.classify("debit", "Venda Antecipada", "Tesouro Selic 2031", 900) == movements.TESOURO_SELL
    assert movements.classify("credit", "Compra", "Tesouro Selic 2031", 900) == movements.TESOURO_BUY
    assert movements.classify("credit", "Juros", "Tesouro Prefixado com Juros Semestrais 2035", 30) == movements.INCOME


def test_wrong_file_is_rejected_with_the_missing_columns_message(db):
    content = workbook({"Planilha": pd.DataFrame([{"Produto": "X", "Data": "01/01/2024"}])})
    with pytest.raises(ValueError) as exc:
        service.import_file(db, "movimentacao", content, "outro.xlsx")
    assert str(exc.value).startswith("outro.xlsx: faltando coluna(s)")
    assert _stored(db) == []


def _upload(db, rows, name="movimentacao.xlsx"):
    return service.import_file(db, "movimentacao", movimentacao(rows), name)


def _income(day, value):
    return movement(day, "Dividendo", "WXYZ3 - EMPRESA", 10, 0.1, value)


def test_overlapping_later_file_replaces_the_overlap_and_adds_the_rest(db):
    _upload(db, [_income("10/01/2026", 1), _income("10/12/2026", 2)])
    _upload(db, [_income("10/01/2026", 3), _income("10/06/2027", 4), _income("10/12/2027", 5)])
    stored = [(m.date, m.value) for m in _stored(db)]
    assert stored == [
        (date(2026, 1, 10), Decimal("3.00")),
        (date(2027, 6, 10), Decimal("4.00")),
        (date(2027, 12, 10), Decimal("5.00")),
    ]


def test_older_file_adds_rows_and_leaves_newer_ones_untouched(db):
    _upload(db, [_income("10/01/2026", 1), _income("10/12/2026", 2)])
    _upload(db, [_income("10/01/2023", 7), _income("10/12/2023", 8)])
    assert [m.date.year for m in _stored(db)] == [2023, 2023, 2026, 2026]


def test_same_file_twice_changes_nothing_and_keeps_duplicate_rows(db):
    rows = [_income("10/01/2026", 1), _income("10/01/2026", 1)]
    _upload(db, rows)
    _upload(db, rows)
    assert len(_stored(db)) == 2


def test_file_with_no_dated_rows_deletes_nothing(db):
    _upload(db, [_income("10/01/2026", 1)])
    summary = _upload(db, [movement("-", "Dividendo", "WXYZ3 - EMPRESA", 1, 1, 1)])
    assert summary["rows_imported"] == 0
    assert len(_stored(db)) == 1


def test_import_status_reports_movements(db):
    _upload(db, [_income("10/01/2026", 1), _income("10/03/2026", 1)])
    status = service.import_status(db)["movements"]
    assert status["rows"] == 2
    assert status["coverage_start"] == date(2026, 1, 10)
    assert status["coverage_end"] == date(2026, 3, 10)
    assert status["last_imported_at"] is not None


def test_a_valued_tesouro_transfer_is_ignored_not_sold():
    bond = "Tesouro Selic 2029"
    for kind in ("Transferência - Liquidação", "Transferência"):
        assert movements.classify("debit", kind, bond, 1000.0) == movements.IGNORE
