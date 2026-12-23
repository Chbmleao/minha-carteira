"""Reconciliation of the rebuilt holdings with the Posição: renames, neutral
adjustments, the settlement basis and the Painel card switch."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ingestion import service
from app.models import Base
from app.portfolio import reconciliation
from app.portfolio.holdings import Rename
from app.series import store
from tests.b3_files import movement, movimentacao, negociacao, posicao, trade

NOW = datetime(2030, 1, 1)
STOCK = "WXYZ3 - EMPRESA TESTE S.A."
POSITION_FILE = "posicao-2024-04-05-10-00-00.xlsx"  # Thursday 2024-04-04's close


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


def _load(db, trades=(), moves=(), position=None, position_file=POSITION_FILE):
    if trades:
        service.import_file(db, "transactions", negociacao(list(trades)), "negociacao.xlsx")
    if moves:
        service.import_file(db, "movimentacao", movimentacao(list(moves)), "movimentacao.xlsx")
    if position is not None:
        service.import_file(db, "posicao", position, position_file)


def _ibov(db, start, end, holidays=()):
    days, day = {}, start
    while day <= end:
        if day.weekday() < 5 and day not in holidays:
            days[day] = 100
        day += timedelta(days=1)
    store.save(db, "IBOV", days, today=end + timedelta(days=1), now=NOW)


def test_a_rename_is_found_through_a_historical_name_and_moves_neutrally(db):
    _load(
        db,
        [trade("04/03/2024", "OLDA3", 100, 10.0)],
        [
            movement(
                "06/03/2024", "Transferência - Liquidação", "OLDA3 - EMPRESA ANTIGA S/A", 100
            ),
            # The only link: an old row of the new code under the old company name.
            movement("15/03/2024", "Atualização", "NEWB3 - EMPRESA ANTIGA S.A.", 100),
        ],
        posicao([("NEWB3 - EMPRESA NOVA S.A.", 100, 1200)]),
    )
    result = reconciliation.reconcile(db)
    assert result.reference_date == date(2024, 4, 4)
    assert result.renames == [Rename("OLDA3", "NEWB3", date(2024, 3, 15), Decimal("100"))]
    assert result.adjustments == []
    assert result.holdings.quantity("NEWB3", date(2024, 3, 15)) == 100
    assert result.holdings.quantity("OLDA3", date(2024, 3, 15)) == 0
    assert result.holdings.neutral == []
    assert [f.amount for f in result.holdings.flows] == [Decimal("1000.00")]
    assert result.changes() == [
        {
            "ticker": "OLDA3",
            "date": date(2024, 3, 15),
            "quantity": 100.0,
            "reason": "renomeado para NEWB3",
        }
    ]


def test_other_differences_become_adjustments_dated_on_the_last_update(db):
    _load(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 10.0), trade("04/03/2024", "ABCD11", 10, 100.0)],
        [
            movement("12/03/2024", "Atualização", STOCK, 100),
            movement("20/03/2024", "Atualização", STOCK, 100),
            movement("10/04/2024", "Atualização", STOCK, 100),
        ],
        posicao([(STOCK, 105, 1100), ("ABCD11 - FUNDO TESTE FII", 8, 800)]),
    )
    result = reconciliation.reconcile(db)
    assert [(a.asset, a.date, a.quantity) for a in result.adjustments] == [
        ("ABCD11", date(2024, 4, 4), Decimal("-2")),
        ("WXYZ3", date(2024, 3, 20), Decimal("5")),
    ]
    assert result.holdings.quantity("WXYZ3", date(2024, 3, 20)) == 105
    assert [d["difference"] for d in result.differences] == [2.0, -5.0]
    reasons = {c["reason"] for c in result.changes()}
    assert reasons == {"diferença com a Posição da B3"}


def test_tesouro_is_compared_by_product_and_matches_without_adjustment(db):
    _load(
        db,
        moves=[movement("04/03/2024", "Compra", "Tesouro IPCA+ 2035", 0.5, 2000.0, 1000.0)],
        position=posicao([], tesouro=[("Tesouro IPCA+ 2035", 0.5, 1010)]),
    )
    assert reconciliation.reconcile(db).adjustments == []


def test_only_trades_settled_by_the_reference_date_count(db):
    # Posição of Thursday 2024-04-04; Wednesday 04-03 is a holiday missing from IBOV.
    _ibov(db, date(2024, 3, 1), date(2024, 4, 12), holidays={date(2024, 4, 3)})
    _load(
        db,
        [trade("01/04/2024", "WXYZ3", 100, 10.0), trade("02/04/2024", "WXYZ3", 50, 10.0)],
        [movement("01/03/2024", "Transferência", STOCK, 1)],
        posicao([(STOCK, 100, 1000)]),
    )
    assert reconciliation.reconcile(db).adjustments == []


def test_a_posicao_between_the_ex_date_and_the_b3_credit_gives_no_adjustment(db):
    store.save(db, "SPLIT:WXYZ3", {date(2024, 3, 11): 2}, today=date(2030, 1, 1), now=NOW)
    _load(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 10.0)],
        [movement("13/03/2024", "Desdobro", STOCK, 100)],
        posicao([(STOCK, 100, 1000)]),
        position_file="posicao-2024-03-13-10-00-00.xlsx",
    )
    result = reconciliation.reconcile(db)
    assert result.reference_date == date(2024, 3, 12)
    assert result.adjustments == []
    assert result.holdings.quantity("WXYZ3", date(2024, 3, 11)) == 200


def test_without_a_posicao_nothing_is_reconciled(db):
    _load(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 10.0)],
        [movement("05/03/2024", "Transferência", STOCK, 1)],
    )
    result = reconciliation.reconcile(db)
    assert result.reference_date is None
    assert result.changes() == []
    assert result.holdings.quantity("WXYZ3", date(2024, 3, 5)) == 100


def test_painel_card_switches_to_the_rebuild_once_splits_were_fetched(db):
    _load(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 10.0)],
        [movement("13/03/2024", "Desdobro", STOCK, 100)],
        posicao([(STOCK, 200, 2000)]),
    )
    before = reconciliation.build_reconciliation(db)
    # No Resumo is loaded, so the trade-only comparison sees nothing traded.
    assert [(d["ticker"], d["traded_quantity"]) for d in before["divergences"]] == [("WXYZ3", 0.0)]

    store.mark_attempt(db, "SPLIT:WXYZ3", NOW)
    after = reconciliation.build_reconciliation(db)
    assert after["divergences"] == []


def test_a_negative_adjustment_is_not_dated_before_the_shares_were_held(db):
    _load(
        db,
        [trade("04/03/2024", "WXYZ3", 100, 10.0)],
        [movement("04/09/2023", "Atualização", STOCK, 100)],
        posicao([(STOCK, 80, 800)]),
    )
    result = reconciliation.reconcile(db)
    assert [(a.asset, a.date, a.quantity) for a in result.adjustments] == [
        ("WXYZ3", date(2024, 4, 4), Decimal("-20"))
    ]


def test_a_rename_is_dated_no_later_than_the_reference_date(db):
    _load(
        db,
        [trade("04/03/2024", "OLDA3", 100, 10.0)],
        [
            movement("15/03/2024", "Atualização", "OLDA3 - EMPRESA ANTIGA S.A.", 100),
            movement("20/05/2024", "Dividendo", "NEWB3 - EMPRESA ANTIGA S.A.", 100, 0.1, 10.0),
        ],
        posicao([("NEWB3 - EMPRESA NOVA S.A.", 100, 1200)]),
    )
    result = reconciliation.reconcile(db)
    assert result.renames == [Rename("OLDA3", "NEWB3", date(2024, 4, 4), Decimal("100"))]
    assert result.adjustments == []
    assert result.holdings.quantity("NEWB3", date(2024, 6, 1)) == 100


def test_a_rename_seen_only_in_the_posicao_moves_on_the_reference_date(db):
    _load(
        db,
        [trade("04/03/2024", "OLDA3", 100, 10.0), trade("11/03/2024", "OLDA3", 50, 10.0)],
        [movement("15/03/2024", "Atualização", "OLDA3 - EMPRESA ANTIGA S.A.", 150)],
        posicao([("NEWB3 - EMPRESA ANTIGA S.A.", 150, 1800)]),
    )
    result = reconciliation.reconcile(db)
    assert result.renames == [Rename("OLDA3", "NEWB3", date(2024, 4, 4), Decimal("150"))]


def test_a_yfinance_only_split_and_a_sale_with_no_buy_reach_the_automatic_list(db):
    store.save(db, "SPLIT:WXYZ3", {date(2024, 3, 11): Decimal("1.02")}, today=date(2030, 1, 1), now=NOW)
    _load(
        db,
        [
            trade("04/03/2024", "WXYZ3", 233, 10.0),
            trade("12/03/2024", "ABCD11", 5, 100.0, sell=True),
        ],
        [movement("01/03/2024", "Transferência", STOCK, 1)],
    )
    changes = reconciliation.reconcile(db).changes()
    assert {"ticker": "WXYZ3", "date": date(2024, 3, 11), "quantity": 4.0,
            "reason": "evento sem registro na B3"} in changes
    assert {"ticker": "ABCD11", "date": date(2024, 3, 12), "quantity": 5.0,
            "reason": reconciliation.OPENING_REASON} in changes


def test_shares_from_a_merger_cover_a_later_partial_sale(db):
    _load(
        db,
        [
            trade("04/03/2024", "OLDF11", 200, 10.0),
            trade("20/03/2024", "NEWF11", 100, 10.0, sell=True),
        ],
        [
            movement("13/03/2024", "Atualização", "OLDF11 - FUNDO ANTIGO FII", 200),
            movement("13/03/2024", "Atualização", "NEWF11 - FUNDO NOVO FII", 266),
            movement("19/03/2024", "Resgate", "OLDF11 - FUNDO ANTIGO FII", 200, 0.1, 2.0),
        ],
        posicao([("NEWF11 - FUNDO NOVO FII", 166, 1660)]),
    )
    result = reconciliation.reconcile(db)
    assert [(a.asset, a.date, a.quantity) for a in result.adjustments] == [
        ("NEWF11", date(2024, 3, 13), Decimal("266"))
    ]
    assert result.holdings.quantity("NEWF11", date(2024, 4, 4)) == 166
    assert result.holdings.openings == []


@pytest.mark.parametrize("sold, kept", [(30, 70), (100, 0)])
def test_a_rename_missed_after_a_sale_under_the_new_code_still_ends_on_the_posicao(
    db, sold, kept
):
    _load(
        db,
        [
            trade("04/03/2024", "OLDA3", 100, 10.0),
            trade("20/03/2024", "NEWB3", sold, 12.0, sell=True),
        ],
        [
            movement(
                "06/03/2024", "Transferência - Liquidação", "OLDA3 - EMPRESA ANTIGA S.A.", 100
            ),
            movement("15/03/2024", "Atualização", "NEWB3 - EMPRESA ANTIGA S.A.", 100),
        ],
        posicao(
            [("NEWB3 - EMPRESA ANTIGA S.A.", kept, kept * 12)] if kept else [(STOCK, 1, 10)]
        ),
    )
    result = reconciliation.reconcile(db)
    # Known gap: the sale hides the shortfall, so no rename is found (see README).
    assert result.renames == []
    assert result.holdings.quantity("NEWB3", date(2024, 4, 4)) == kept
    assert result.holdings.quantity("OLDA3", date(2024, 4, 4)) == 0


def test_an_adjustment_dated_before_a_sale_with_no_buy_also_covers_that_sale(db):
    _load(
        db,
        [trade("20/03/2024", "WXYZ3", 40, 10.0, sell=True)],
        [movement("12/03/2024", "Atualização", STOCK, 100)],
        posicao([(STOCK, 60, 600)]),
    )
    result = reconciliation.reconcile(db)
    assert [(a.asset, a.date, a.quantity) for a in result.adjustments] == [
        ("WXYZ3", date(2024, 3, 12), Decimal("100"))
    ]
    assert result.holdings.quantity("WXYZ3", date(2024, 4, 4)) == 60
    assert result.holdings.openings == []


@pytest.mark.parametrize(
    "sale, update, adjusted_on",
    [
        # Settles on the reference date itself.
        ("02/04/2024", None, date(2024, 4, 4)),
        # Traded the day before the update, settled after it.
        ("11/03/2024", "12/03/2024", date(2024, 3, 12)),
    ],
)
def test_a_sale_traded_before_the_adjustment_day_is_not_covered_twice(
    db, sale, update, adjusted_on
):
    _ibov(db, date(2024, 2, 1), date(2024, 4, 12))
    moves = [movement(update, "Atualização", STOCK, 100)] if update else [
        movement("01/03/2024", "Dividendo", STOCK, 100, 0.1, 10.0)
    ]
    _load(db, [trade(sale, "WXYZ3", 40, 10.0, sell=True)], moves, posicao([(STOCK, 60, 600)]))
    result = reconciliation.reconcile(db)
    assert [(a.asset, a.date, a.quantity) for a in result.adjustments] == [
        ("WXYZ3", adjusted_on, Decimal("60"))
    ]
    assert result.holdings.quantity("WXYZ3", date(2024, 4, 4)) == 60


def test_a_sale_not_yet_settled_on_the_reference_date_is_not_covered(db):
    _ibov(db, date(2024, 2, 1), date(2024, 4, 12))
    _load(
        db,
        [trade("04/04/2024", "WXYZ3", 40, 10.0, sell=True)],
        [movement("01/03/2024", "Dividendo", STOCK, 100, 0.1, 10.0)],
        posicao([(STOCK, 100, 1000)]),
    )
    result = reconciliation.reconcile(db)
    assert [(a.asset, a.date, a.quantity) for a in result.adjustments] == [
        ("WXYZ3", date(2024, 4, 4), Decimal("100"))
    ]
    assert result.holdings.quantity("WXYZ3", date(2024, 4, 4)) == 60


@pytest.mark.parametrize("sale", ["26/02/2024", "01/03/2024"])  # the second settles after
def test_a_sale_opened_before_the_old_ticker_appears_is_not_a_rename(db, sale):
    _load(
        db,
        [
            trade(sale, "ABCD4", 100, 12.0, sell=True),
            trade("04/03/2024", "ABCD3", 100, 10.0),
        ],
        [
            movement("20/02/2024", "Dividendo", "ABCD4 - EMPRESA ABCD S.A.", 100, 0.1, 10.0),
            movement(
                "06/03/2024", "Transferência - Liquidação", "ABCD3 - EMPRESA ABCD S.A.", 100
            ),
        ],
        posicao([(STOCK, 1, 10)]),
    )
    result = reconciliation.reconcile(db)
    assert result.renames == []
    assert [o.asset for o in result.holdings.openings] == ["ABCD4"]


def test_a_rename_is_found_when_the_new_code_also_sells_older_shares(db):
    # ABCD3 was held before the exports; ABCD4 converted into it.
    _load(
        db,
        [
            trade("04/03/2024", "ABCD4", 100, 10.0),
            trade("08/03/2024", "ABCD3", 50, 10.0, sell=True),
        ],
        [
            movement("01/03/2024", "Dividendo", "ABCD3 - EMPRESA ABCD S.A.", 50, 0.1, 5.0),
            movement(
                "06/03/2024", "Transferência - Liquidação", "ABCD4 - EMPRESA ABCD S.A.", 100
            ),
        ],
        posicao([("ABCD3 - EMPRESA ABCD S.A.", 100, 1000)]),
    )
    result = reconciliation.reconcile(db)
    assert result.renames == [Rename("ABCD4", "ABCD3", date(2024, 3, 4), Decimal("100"))]
    assert result.holdings.quantity("ABCD3", date(2024, 4, 4)) == 100
    assert result.holdings.quantity("ABCD4", date(2024, 4, 4)) == 0


def test_a_rename_is_found_when_the_old_code_had_older_shares_too(db):
    _load(
        db,
        [
            trade("04/03/2024", "OLDA3", 100, 10.0),
            trade("20/03/2024", "NEWB3", 50, 12.0, sell=True),
        ],
        [
            movement(
                "06/03/2024", "Transferência - Liquidação", "OLDA3 - EMPRESA ANTIGA S.A.", 100
            ),
            movement("15/03/2024", "Atualização", "NEWB3 - EMPRESA ANTIGA S.A.", 150),
        ],
        posicao([("NEWB3 - EMPRESA ANTIGA S.A.", 100, 1200)]),
    )
    result = reconciliation.reconcile(db)
    assert result.renames == [Rename("OLDA3", "NEWB3", date(2024, 3, 15), Decimal("100"))]
    assert result.holdings.quantity("NEWB3", date(2024, 3, 18)) == 150
    assert result.holdings.quantity("OLDA3", date(2024, 3, 18)) == 0
    assert result.holdings.quantity("NEWB3", date(2024, 4, 4)) == 100
