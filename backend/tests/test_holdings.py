"""Holdings rebuild: one test per Movimentação rule, split dating and the custody basis."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ingestion import service
from app.models import Base, Transaction
from app.portfolio import holdings
from app.portfolio.holdings import Adjustment, Rename
from app.series import store
from app.series.store import BusinessDays
from tests.b3_files import movement, movimentacao, negociacao, trade

NOW = datetime(2030, 1, 1)
STOCK = "WXYZ3 - EMPRESA TESTE S.A."
FUND = "ABCD11 - FUNDO TESTE FII"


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


def _rebuild(db, trades=(), moves=(), splits=None, **kwargs):
    if trades:
        service.import_file(db, "transactions", negociacao(list(trades)), "negociacao.xlsx")
    if moves:
        service.import_file(db, "movimentacao", movimentacao(list(moves)), "movimentacao.xlsx")
    for ticker, rows in (splits or {}).items():
        store.save(db, f"SPLIT:{ticker}", rows, today=date(2030, 1, 1), now=NOW)
    inputs = holdings.load_inputs(db)
    inputs.maturities.update(kwargs.pop("maturities", {}))
    return holdings.rebuild(inputs, **kwargs)


BUY = trade("04/03/2024", "WXYZ3", 100, 10.0)


def test_settlement_rows_are_ignored_even_with_a_price_and_value(db):
    result = _rebuild(
        db,
        [BUY],
        [
            movement("06/03/2024", "Transferência - Liquidação", STOCK, 100, 10.0, 1000.0),
            movement("07/03/2024", "Transferência", STOCK, 100, debit=True),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 31)) == 100
    assert [f.amount for f in result.flows] == [Decimal("1000.00")]
    assert result.income == []


def test_lending_rows_are_income_only_with_a_positive_value(db):
    result = _rebuild(
        db,
        [BUY],
        [
            movement("08/03/2024", "Empréstimo", STOCK, 0, None, 0.42),
            movement("08/03/2024", "Empréstimo", STOCK, 55),
        ],
    )
    assert [(i.date, i.amount) for i in result.income] == [(date(2024, 3, 8), Decimal("0.42"))]
    assert result.quantity("WXYZ3", date(2024, 3, 31)) == 100


@pytest.mark.parametrize(
    "kind",
    ["Rendimento", "Dividendo", "Juros Sobre Capital Próprio", "Juros", "Reembolso", "Leilão de Fração"],
)
def test_income_kinds_are_booked_on_their_payment_date(db, kind):
    result = _rebuild(db, [BUY], [movement("15/03/2024", kind, STOCK, 100, 0.1, 10.0)])
    assert result.income == [holdings.Income(date(2024, 3, 15), "WXYZ3", Decimal("10.00"))]
    assert result.quantity("WXYZ3", date(2024, 3, 31)) == 100


def test_desdobro_and_bonus_add_shares_on_the_b3_date_when_yfinance_has_no_split(db):
    result = _rebuild(
        db,
        [BUY],
        [
            movement("11/03/2024", "Desdobro", STOCK, 100),
            movement("18/03/2024", "Bonificação em Ativos", STOCK, 10),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 10)) == 100
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 200
    assert result.quantity("WXYZ3", date(2024, 3, 18)) == 210


def test_grupamento_sets_the_quantity(db):
    result = _rebuild(db, [BUY], [movement("11/03/2024", "Grupamento", STOCK, 10)])
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 10


def test_fraction_debit_removes_the_fraction(db):
    result = _rebuild(
        db,
        [BUY],
        [
            movement("11/03/2024", "Bonificação em Ativos", STOCK, 2.5),
            movement("12/03/2024", "Fração em Ativos", STOCK, 0.5, debit=True),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 12)) == 102


def test_an_exercised_right_buys_the_held_ticker_with_the_same_root(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "ABCD11", 10, 100.0)],
        [
            movement("05/03/2024", "Direito de Subscrição", "ABCD12 - FUNDO TESTE FII", 2),
            movement(
                "20/03/2024", "Direitos de Subscrição - Exercido", "ABCD12 - FUNDO TESTE FII",
                2, 95.0, 190.0, debit=True,
            ),
            movement(
                "20/03/2024", "Direitos de Subscrição - Não Exercido", "ABCD12 - FUNDO TESTE FII",
                1, debit=True,
            ),
            movement("21/03/2024", "Recibo de Subscrição", "ABCD13 - FUNDO TESTE FII", 2),
        ],
    )
    assert result.quantity("ABCD11", date(2024, 3, 20)) == 12
    assert result.quantity("ABCD12", date(2024, 3, 31)) == 0
    assert result.quantity("ABCD13", date(2024, 3, 31)) == 0
    assert [(f.date, f.asset, f.amount) for f in result.flows][-1] == (
        date(2024, 3, 20),
        "ABCD11",
        Decimal("190.00"),
    )


def test_resgate_closes_on_the_merger_date_and_its_value_is_income(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "ABCD11", 10, 100.0)],
        [
            movement("04/04/2024", "Atualização", FUND, 10),
            movement("10/04/2024", "Resgate", FUND, 10, 0.5, 5.0),
        ],
    )
    assert result.quantity("ABCD11", date(2024, 4, 3)) == 10
    assert result.quantity("ABCD11", date(2024, 4, 4)) == 0
    assert result.neutral == [
        holdings.Neutral(date(2024, 4, 4), "ABCD11", Decimal("-10"), Decimal("-1000.00"))
    ]
    assert result.income == [holdings.Income(date(2024, 4, 10), "ABCD11", Decimal("5.00"))]


def test_tesouro_buys_and_valued_debits_move_quantity_and_money(db):
    bond = "Tesouro Prefixado 2027"
    result = _rebuild(
        db,
        moves=[
            movement("04/03/2024", "Compra", bond, 2.5, 400.0, 1000.0),
            movement("05/03/2024", "Transferência", bond, 2.5),
            movement("10/06/2024", "Venda", bond, 1, 420.0, 420.0, debit=True),
        ],
    )
    assert bond in result.tesouro
    assert result.quantity(bond, date(2024, 6, 10)) == Decimal("1.5")
    assert [f.amount for f in result.flows] == [Decimal("1000.00"), Decimal("-420.00")]
    assert result.state(bond, date(2024, 3, 4)).last_price == Decimal("400")
    assert result.state(bond, date(2024, 6, 10)).cost == Decimal("600")


def test_a_bond_still_held_at_maturity_closes_that_day(db):
    bond = "Tesouro Prefixado 2027"
    result = _rebuild(
        db,
        moves=[movement("04/03/2024", "Compra", bond, 2, 400.0, 800.0)],
        maturities={bond: date(2027, 1, 1)},
    )
    assert result.quantity(bond, date(2026, 12, 31)) == 2
    assert result.quantity(bond, date(2027, 1, 1)) == 0
    assert result.neutral[0].date == date(2027, 1, 1)


def test_updates_unknown_kinds_and_out_of_scope_products_change_nothing(db):
    result = _rebuild(
        db,
        [BUY],
        [
            movement("05/03/2024", "Atualização", STOCK, 100),
            movement("06/03/2024", "Evento em Dinheiro - Excluído", STOCK, 100, debit=True),
            movement("07/03/2024", "Dividendo", "CDB - CDB000TESTE - BANCO TESTE S/A", 1, 1, 50.0),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 31)) == 100
    assert result.income == []
    assert set(result.steps) == {"WXYZ3"}


def test_a_b3_split_row_takes_effect_on_the_yfinance_ex_date(db):
    result = _rebuild(
        db,
        [BUY],
        [movement("13/03/2024", "Desdobro", STOCK, 100)],
        splits={"WXYZ3": {date(2024, 3, 11): 2}},
    )
    assert result.quantity("WXYZ3", date(2024, 3, 8)) == 100
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 200
    assert result.unmatched_splits == []


def test_a_b3_grupamento_takes_effect_on_the_yfinance_ex_date(db):
    result = _rebuild(
        db,
        [BUY],
        [movement("13/03/2024", "Grupamento", STOCK, 10)],
        splits={"WXYZ3": {date(2024, 3, 11): Decimal("0.1")}},
    )
    assert result.quantity("WXYZ3", date(2024, 3, 8)) == 100
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 10


def test_a_yfinance_split_with_no_b3_row_is_applied_rounded_down_and_listed(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "WXYZ3", 233, 10.0)],
        splits={"WXYZ3": {date(2024, 3, 11): Decimal("1.02")}},
    )
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 237
    assert result.unmatched_splits == [
        holdings.SplitEvent("WXYZ3", date(2024, 3, 11), Decimal("4"))
    ]


def test_manual_trades_are_ignored(db):
    db.add(
        Transaction(
            trade_date=date(2024, 3, 5), ticker="WXYZ3", market="a_vista", side="buy",
            quantity=50, price=10, value=500, origin="manual",
        )
    )
    db.commit()
    result = _rebuild(db, [BUY])
    assert result.quantity("WXYZ3", date(2024, 3, 31)) == 100


def test_cost_follows_buys_and_proportional_sales_and_ignores_splits(db):
    result = _rebuild(
        db,
        [BUY, trade("20/03/2024", "WXYZ3", 50, 8.0, sell=True)],
        [movement("11/03/2024", "Desdobro", STOCK, 100)],
    )
    assert result.state("WXYZ3", date(2024, 3, 11)).cost == Decimal("1000.00")
    assert result.state("WXYZ3", date(2024, 3, 20)).cost == Decimal("750")
    assert result.flows[-1].amount == Decimal("-400.00")


def test_renames_and_adjustments_move_quantity(db):
    result = _rebuild(
        db,
        [BUY],
        renames=[Rename("WXYZ3", "WXYZ4", date(2024, 4, 1), Decimal("100"))],
        adjustments=[Adjustment("WXYZ4", date(2024, 4, 2), Decimal("5"))],
    )
    assert result.quantity("WXYZ3", date(2024, 4, 1)) == 0
    assert result.quantity("WXYZ4", date(2024, 4, 1)) == 100
    assert result.state("WXYZ4", date(2024, 4, 1)).cost == Decimal("1000.00")
    assert result.quantity("WXYZ4", date(2024, 4, 2)) == 105
    assert result.neutral[-1].quantity == Decimal("5")
    assert result.flows == [holdings.Flow(date(2024, 3, 4), "WXYZ3", Decimal("1000.00"))]


def test_custody_basis_uses_settlement_and_b3_credit_dates(db):
    calendar = BusinessDays(set(), None, None)
    result = _rebuild(
        db,
        [trade("07/03/2024", "WXYZ3", 100, 10.0)],
        [movement("13/03/2024", "Desdobro", STOCK, 100)],
        splits={"WXYZ3": {date(2024, 3, 11): 2}},
        calendar=calendar,
    )
    assert result.quantity("WXYZ3", date(2024, 3, 8)) == 0
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 100  # settled T+2
    assert result.quantity("WXYZ3", date(2024, 3, 12)) == 100
    assert result.quantity("WXYZ3", date(2024, 3, 13)) == 200


def test_lookups_by_day(db):
    service.import_file(
        db,
        "transactions",
        negociacao([BUY, trade("20/03/2024", "WXYZ3", 100, 9.0, sell=True)]),
        "negociacao.xlsx",
    )
    service.import_file(
        db, "movimentacao", movimentacao([movement("01/03/2024", "Transferência", STOCK, 1)]), "m.xlsx"
    )
    inputs = holdings.load_inputs(db)
    result = holdings.rebuild(inputs)
    assert inputs.first_seen("WXYZ3") == date(2024, 3, 1)
    assert result.held_from("WXYZ3") == date(2024, 3, 4)
    assert result.quantities_on(date(2024, 3, 10)) == {"WXYZ3": Decimal("100")}
    assert result.quantities_on(date(2024, 3, 20)) == {}


def test_an_update_older_than_a_later_buy_does_not_date_the_resgate(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "ABCD11", 10, 100.0)],
        [
            movement("04/09/2023", "Atualização", FUND, 10),
            movement("10/04/2024", "Resgate", FUND, 10, 0.5, 5.0),
        ],
    )
    assert result.quantity("ABCD11", date(2024, 4, 9)) == 10
    assert result.quantity("ABCD11", date(2024, 4, 10)) == 0
    assert [(n.date, n.quantity) for n in result.neutral] == [(date(2024, 4, 10), Decimal("-10"))]


def test_a_sale_larger_than_the_rebuilt_position_opens_the_shortfall_neutrally(db):
    result = _rebuild(
        db,
        [
            trade("04/03/2024", "WXYZ3", 30, 10.0),
            trade("11/03/2024", "WXYZ3", 100, 10.0, sell=True),
            trade("18/03/2024", "WXYZ3", 50, 10.0),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 0
    assert result.quantity("WXYZ3", date(2024, 3, 18)) == 50
    assert [(n.date, n.quantity) for n in result.neutral] == [(date(2024, 3, 11), Decimal("70"))]
    assert result.openings == result.neutral


def test_grupamento_rows_from_two_brokers_on_one_day_add_up(db):
    result = _rebuild(
        db,
        [trade("04/03/2024", "WXYZ3", 1000, 10.0)],
        [
            movement("11/03/2024", "Grupamento", STOCK, 60),
            movement("11/03/2024", "Grupamento", STOCK, 40),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 100


def test_a_sell_listed_before_a_same_day_buy_opens_nothing(db):
    result = _rebuild(
        db,
        [
            trade("11/03/2024", "WXYZ3", 100, 10.0, sell=True),
            trade("11/03/2024", "WXYZ3", 100, 10.0),
        ],
    )
    assert result.quantity("WXYZ3", date(2024, 3, 11)) == 0
    assert result.openings == []
