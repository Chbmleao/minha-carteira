"""Tests for group targets and the contribution split (app.portfolio.allocation).

Positions are seeded as ``position_report`` rows rather than workbooks: the parser
has its own tests, and here what matters is which sheet a row came from. Quotes come
from a stub so nothing reaches the network.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.main import app
from app.models import (
    AllocationAssetTarget,
    Base,
    PositionReport,
    PositionSummary,
    QuoteCache,
    Transaction,
)
from app.portfolio import allocation
from app.portfolio.allocation import (
    SplitSlot,
    TargetsUpdate,
    build_plan,
    build_targets,
    parse_amount,
    save_targets,
    split_amount,
    split_by_group,
)
from app.quotes.base import Quote

REF = date(2026, 12, 2)
_ZERO = Decimal("0")


@pytest.fixture()
def engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def db(engine, monkeypatch):
    monkeypatch.setattr(
        allocation,
        "_load_catalog",
        lambda: {"HGLG11": {"Tipo": "FII"}, "KLBN11": {"Tipo": "Ação"}},
    )
    session: Session = sessionmaker(bind=engine, future=True)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(engine, db):
    factory = sessionmaker(bind=engine, future=True)

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


class FakeQuotes:
    def __init__(self, prices: dict[str, str] | None = None):
        self.prices = prices or {}

    def latest(self, tickers):
        return {
            t: Quote(price=Decimal(self.prices[t]), date=date(2026, 12, 3), source="test")
            for t in tickers
            if t in self.prices
        }


def _row(category, product, value, *, quantity=None, price=None, subtype=None):
    head = product.split(" - ")[0]
    ticker = head if category not in ("renda_fixa", "tesouro") else None
    return PositionReport(
        reference_date=REF,
        category=category,
        ticker=ticker,
        product=product,
        quantity=quantity,
        price=price,
        value=value,
        subtype=subtype,
    )


def _buy(ticker, quantity, price):
    return Transaction(
        trade_date=date(2026, 12, 3),
        ticker=ticker,
        market="a_vista",
        side="buy",
        quantity=quantity,
        price=price,
        value=quantity * price,
        origin="manual",
    )


def _payload(groups: dict[str, float], assets: list[tuple[str, str, float]]) -> TargetsUpdate:
    return TargetsUpdate.model_validate(
        {
            "groups": [{"group": g, "target_pct": p} for g, p in groups.items()],
            "assets": [{"key": k, "group": g, "target_pct": p} for k, g, p in assets],
        }
    )


def _groups(rf=0, fii=0, exterior=0, acoes=0) -> dict[str, float]:
    return {"renda_fixa": rf, "fii": fii, "exterior": exterior, "acoes_br": acoes}


def _assets_by_key(view):
    return {a.key: a for a in view.assets}


def _plan_rows(plan):
    return {a.key: a for g in plan.groups for a in g.assets}


# --------------------------------------------------------------------------- #
# Groups and buckets                                                           #
# --------------------------------------------------------------------------- #
def test_default_group_follows_the_report_sheet(db):
    db.add_all(
        [
            _row("emprestimo", "AAPL34 - APPLE INC.", 200, quantity=2, price=100),
            _row("bdr", "NVDC4 - NVIDIA", 100, quantity=1, price=100),
            _row("etf", "IVVB11 - ISHARES S&P 500", 400, quantity=1, price=400, subtype="internacional"),
            _row("etf", "BOVA11 - ISHARES BOVESPA", 120, quantity=1, price=120, subtype="Índice"),
            _row("etf", "SMAL11 - ISHARES SMALL", 100, quantity=1, price=100),
            _row("fundo", "XPML11 - XP MALLS", 100, quantity=1, price=100),
            _row("emprestimo", "TAEE11 - TAESA", 40, quantity=1, price=40),
            _buy("HGLG11", 1, 160),
            _buy("KLBN11", 1, 20),
        ]
    )
    db.commit()

    groups = {a.key: a.group for a in build_targets(db, FakeQuotes()).assets}

    assert groups == {
        "AAPL34": "exterior",
        "NVDC4": "exterior",
        "IVVB11": "exterior",
        "BOVA11": "acoes_br",
        "SMAL11": "acoes_br",
        "XPML11": "fii",
        "TAEE11": "acoes_br",
        "HGLG11": "fii",
        "KLBN11": "acoes_br",
        "RF:IPCA": "renda_fixa",
        "RF:PRE": "renda_fixa",
        "RF:POS": "renda_fixa",
    }


def test_saved_group_wins_over_derivation(db):
    db.add(_row("etf", "IVVB11 - ISHARES S&P 500", 400, quantity=1, price=400, subtype="Internacional"))
    db.commit()
    save_targets(
        db,
        _payload(_groups(acoes=100), [("IVVB11", "acoes_br", 100)]),
        FakeQuotes(),
    )

    ivvb = _assets_by_key(build_targets(db, FakeQuotes()))["IVVB11"]
    assert ivvb.group == "acoes_br"
    assert ivvb.saved is True


def test_fixed_income_is_bucketed_by_indexer(db):
    db.add_all(
        [
            _row("tesouro", "Tesouro IPCA+ 2029", 100, subtype="IPCA"),
            _row("tesouro", "Tesouro Prefixado 2028", 200, subtype="prefixado"),
            _row("tesouro", "Tesouro Selic 2031", 300, subtype="SELIC"),
            _row("renda_fixa", "CDB - BANCO INTER S/A", 400, subtype="DI"),
            # Monthly report rows carry no Indexador: Tesouro names still tell.
            _row("tesouro", "Tesouro IPCA+ 2035", 10),
            _row("tesouro", "Tesouro Renda+ Aposentadoria Extra 2049", 20),
            _row("tesouro", "Tesouro Prefixado 2031", 30),
            _row("tesouro", "Tesouro Selic 2029", 40),
            _row("renda_fixa", "CRI - RIZA SECURITIZADORA S.A.", 50),
            _row("renda_fixa", "CDB - OUTRO BANCO", 60, subtype="IGP-M"),
        ]
    )
    db.commit()

    view = build_targets(db, FakeQuotes())
    values = {a.key: a.current_value for a in view.assets}

    assert values == {"RF:IPCA": 130, "RF:PRE": 230, "RF:POS": 740, "RF:OUTROS": 110}
    assert len(view.warnings) == 1
    assert view.warnings[0].startswith("2 títulos de renda fixa sem indexador")


def test_outros_bucket_is_listed_only_when_something_maps_to_it(db):
    db.add(_row("tesouro", "Tesouro Selic 2031", 300, subtype="SELIC"))
    db.commit()

    view = build_targets(db, FakeQuotes())

    assert [a.key for a in view.assets] == ["RF:IPCA", "RF:PRE", "RF:POS"]
    assert view.warnings == []
    # Only the bucket that has a title counts as held and so as missing a target.
    assert view.unset_count == 1


# --------------------------------------------------------------------------- #
# Targets                                                                      #
# --------------------------------------------------------------------------- #
def _seed_portfolio(db):
    db.add_all(
        [
            _row("acao", "VALE3 - VALE S.A.", 1000, quantity=20, price=50),
            _row("fundo", "XPML11 - XP MALLS", 1000, quantity=10, price=100),
            _row("etf", "IVVB11 - ISHARES S&P 500", 1000, quantity=2, price=500, subtype="Internacional"),
            _row("tesouro", "Tesouro IPCA+ 2029", 1000, subtype="IPCA"),
        ]
    )
    db.commit()


VALID_ASSETS = [
    ("RF:IPCA", "renda_fixa", 50),
    ("RF:PRE", "renda_fixa", 50),
    ("RF:POS", "renda_fixa", 0),
    ("XPML11", "fii", 100),
    ("IVVB11", "exterior", 100),
    ("VALE3", "acoes_br", 100),
]


def test_targets_round_trip(db):
    _seed_portfolio(db)
    before = build_targets(db, FakeQuotes())
    assert before.unset_count == 4  # three tickers and the IPCA+ bucket
    assert all(g.target_pct == 0 for g in before.groups)
    assert not any(a.saved for a in before.assets)

    save_targets(db, _payload(_groups(40, 20, 20, 20), VALID_ASSETS), FakeQuotes())
    after = build_targets(db, FakeQuotes())

    assert {g.group: g.target_pct for g in after.groups} == _groups(40, 20, 20, 20)
    assets = _assets_by_key(after)
    assert assets["RF:IPCA"].target_pct == 50
    assert assets["RF:PRE"].target_pct == 50
    assert assets["VALE3"].target_pct == 100
    assert assets["VALE3"].current_value == 1000
    assert after.unset_count == 0


def test_zero_target_group_may_keep_a_full_split(db):
    _seed_portfolio(db)
    save_targets(
        db,
        _payload(
            _groups(rf=50, fii=0, exterior=25, acoes=25),
            VALID_ASSETS,
        ),
        FakeQuotes(),
    )
    view = build_targets(db, FakeQuotes())
    assert {g.group: g.target_pct for g in view.groups}["fii"] == 0
    assert _assets_by_key(view)["XPML11"].target_pct == 100


def test_thirds_rounded_to_two_decimals_add_up(db):
    db.add_all(
        [
            _row("acao", "VALE3 - VALE S.A.", 100, quantity=1, price=100),
            _row("acao", "ITSA4 - ITAUSA", 100, quantity=10, price=10),
            _row("acao", "BBSE3 - BB SEGURIDADE", 100, quantity=3, price=33),
        ]
    )
    db.commit()
    save_targets(
        db,
        _payload(
            _groups(rf=0, fii=33.33, exterior=33.33, acoes=33.34),
            [
                ("VALE3", "acoes_br", 33.33),
                ("ITSA4", "acoes_br", 33.33),
                ("BBSE3", "acoes_br", 33.33),
                # Not held: kept because it was moved out of its default group.
                ("HGLG11", "exterior", 100),
                ("KLBN11", "fii", 100),
            ],
        ),
        FakeQuotes(),
    )
    assert _assets_by_key(build_targets(db, FakeQuotes()))["ITSA4"].target_pct == 33.33


@pytest.mark.parametrize(
    ("groups", "assets", "message"),
    [
        (_groups(30, 20, 20, 20), VALID_ASSETS, "grupos é 90,00%"),
        (
            _groups(40, 20, 20, 20),
            [a if a[0] != "VALE3" else ("VALE3", "acoes_br", 80) for a in VALID_ASSETS],
            "Ações Brasil é 80,00%",
        ),
        (
            _groups(60, 0, 20, 20),
            [a if a[0] != "XPML11" else ("XPML11", "fii", 40) for a in VALID_ASSETS],
            "FII é 40,00%",
        ),
        (
            _groups(40, 20, 20, 20),
            [a if a[0] != "VALE3" else ("VALE3", "acoes_br", 110) for a in VALID_ASSETS],
            "entre 0 e 100",
        ),
        (
            _groups(40, 20, 20, 20),
            VALID_ASSETS + [("ITSA4", "acoes_br", -10)],
            "entre 0 e 100",
        ),
        (
            _groups(40, 20, 20, 20),
            VALID_ASSETS + [("ITSA4", "acoes_br", 0.001)],
            "duas casas decimais",
        ),
        (_groups(40, 20, 20, 20), VALID_ASSETS + [("VALE-3", "acoes_br", 0)], "Ativo inválido"),
        (
            _groups(40, 20, 20, 20),
            VALID_ASSETS + [("RF:OUTROS", "fii", 0)],
            "só pode ficar em Renda Fixa",
        ),
        (
            _groups(40, 20, 20, 20),
            VALID_ASSETS + [("ITSA4", "renda_fixa", 0)],
            "não pode ficar no grupo Renda Fixa",
        ),
        ({"renda_fixa": 50, "fii": 50}, VALID_ASSETS, "quatro grupos"),
        (_groups(40, 20, 20, 19.98), VALID_ASSETS, "99,98%"),
        (_groups(33.333, 33.333, 33.334, 0), VALID_ASSETS, "duas casas decimais"),
    ],
)
def test_invalid_targets_are_rejected(db, groups, assets, message):
    _seed_portfolio(db)
    with pytest.raises(HTTPException) as exc:
        save_targets(db, _payload(groups, assets), FakeQuotes())
    assert exc.value.status_code == 422
    assert message in exc.value.detail
    assert db.execute(select(AllocationAssetTarget)).first() is None


def test_a_held_ticker_outside_the_key_pattern_can_still_be_saved(db):
    # Options and hand-typed manual trades reach build_positions unfiltered, and
    # Metas sends back every listed asset, so the save must accept them.
    _seed_portfolio(db)
    db.add(_buy("PETRL380", 100, 1))
    db.commit()
    assert "PETRL380" in {a.key for a in build_targets(db, FakeQuotes()).assets}

    save_targets(
        db,
        _payload(_groups(40, 20, 20, 20), VALID_ASSETS + [("PETRL380", "acoes_br", 0)]),
        FakeQuotes(),
    )

    stored = set(db.execute(select(AllocationAssetTarget.key)).scalars())
    assert "PETRL380" in stored


def test_untargeted_assets_that_are_gone_are_not_persisted(db):
    _seed_portfolio(db)
    save_targets(
        db,
        _payload(
            _groups(40, 20, 20, 20),
            VALID_ASSETS
            + [
                ("KLBN11", "acoes_br", 0),  # not held, default group: dropped
                ("HGLG11", "acoes_br", 0),  # not held, moved out of FII: kept
                ("RF:OUTROS", "renda_fixa", 0),
            ],
        ),
        FakeQuotes(),
    )

    stored = set(db.execute(select(AllocationAssetTarget.key)).scalars())
    assert stored == {"RF:IPCA", "RF:PRE", "XPML11", "IVVB11", "VALE3", "HGLG11"}
    listed = [a.key for a in build_targets(db, FakeQuotes()).assets]
    # RF:POS has no row either, but the three indexer buckets are always listed.
    assert "RF:POS" in listed
    assert "RF:OUTROS" not in listed
    assert "KLBN11" not in listed


def test_invalid_targets_answer_422_with_a_readable_error(client):
    resp = client.put(
        "/api/allocation/targets",
        json={
            "groups": [{"group": g, "target_pct": 10} for g in _groups()],
            "assets": [],
        },
    )
    assert resp.status_code == 422
    assert resp.json() == {"error": "A soma das metas dos grupos é 40,00%; deve ser 100%."}


def test_old_rebalance_endpoints_are_gone(client):
    assert client.get("/api/targets").status_code == 404
    assert client.put("/api/targets", json={}).status_code == 404
    assert client.get("/api/portfolio/rebalance").status_code == 404


# --------------------------------------------------------------------------- #
# Split                                                                        #
# --------------------------------------------------------------------------- #
def _slot(key, missing, price=None, *, bucket=False, eligible=True):
    return SplitSlot(
        key=key,
        missing=Decimal(str(missing)),
        price=Decimal(str(price)) if price is not None else None,
        bucket=bucket,
        eligible=eligible,
    )


def _split(amount, slots, split=split_amount):
    amount = Decimal(str(amount))
    spent, quantities, leftover = split(amount, slots)
    assert _ZERO <= leftover <= amount
    assert sum(spent.values(), _ZERO) + leftover == amount
    return spent, quantities, leftover


def test_split_worked_example_proportional_then_leftover():
    _, quantities, leftover = _split(
        1000, [_slot("VALE3", 600, 57), _slot("TAEE11", 300, 40), _slot("AAPL34", 100, 98)]
    )
    assert quantities == {"VALE3": 10, "TAEE11": 8, "AAPL34": 1}
    assert leftover == 12


def test_split_worked_example_drops_what_cannot_buy_a_share():
    _, quantities, leftover = _split(
        100, [_slot("A1", 60, 57), _slot("B1", 30, 40), _slot("C1", 10, 98)]
    )
    assert quantities == {"A1": 1, "B1": 1, "C1": 0}
    assert leftover == 3


def test_split_worked_example_bucket_and_ticker():
    spent, quantities, leftover = _split(
        1000,
        [
            _slot("RF:IPCA", 600, bucket=True),
            _slot("VALE3", 600, 57),
            _slot("ITSA4", -200, 10),
        ],
    )
    assert quantities == {"VALE3": 8, "ITSA4": 0}
    assert spent["RF:IPCA"] == Decimal("500.00")
    assert spent["ITSA4"] == 0
    assert leftover == 44


def test_split_worked_example_all_dropped_leftover_still_buys():
    _, quantities, leftover = _split(100, [_slot("X", 90, 200), _slot("Y", 10, 50)])
    assert quantities == {"X": 0, "Y": 1}
    assert leftover == 50


def test_split_truncates_buckets_to_the_cent():
    spent, _, leftover = _split(
        Decimal("100.01"),
        [_slot("RF:IPCA", 50, bucket=True), _slot("RF:PRE", 50, bucket=True)],
    )
    assert spent == {"RF:IPCA": Decimal("50.00"), "RF:PRE": Decimal("50.00")}
    assert leftover == Decimal("0.01")


def test_split_drop_tie_removes_the_alphabetically_last():
    # Both shares are 50 against a price of 60: Q goes, P takes the 100.
    _, quantities, leftover = _split(100, [_slot("P", 50, 60), _slot("Q", 50, 60)])
    assert quantities == {"P": 1, "Q": 0}
    assert leftover == 40


def test_split_leftover_tie_buys_the_alphabetically_first():
    _, quantities, leftover = _split(100, [_slot("P", 50, 30), _slot("Q", 50, 30)])
    assert quantities == {"P": 2, "Q": 1}
    assert leftover == 10


def test_split_drops_the_lowest_share_to_price_ratio_first():
    # A gets 30 for a price of 50 (0.6), B gets 70 for 80 (0.875): A goes, not B.
    _, quantities, leftover = _split(100, [_slot("A", 30, 50), _slot("B", 70, 80)])
    assert quantities == {"A": 0, "B": 1}
    assert leftover == 20


def test_split_leftover_goes_to_the_largest_remaining_gap():
    # After 2 shares each, P still misses 10 and Q nothing, so P takes the last 25.
    _, quantities, leftover = _split(100, [_slot("P", 60, 25), _slot("Q", 40, 25)])
    assert quantities == {"P": 2, "Q": 2}
    assert leftover == 0


def test_split_without_candidates_keeps_the_amount():
    _, quantities, leftover = _split(
        100, [_slot("VALE3", 300, 50, eligible=False), _slot("ITSA4", -50, 10)]
    )
    assert quantities == {"VALE3": 0, "ITSA4": 0}
    assert leftover == 100


# --------------------------------------------------------------------------- #
# Split by group                                                               #
# --------------------------------------------------------------------------- #
def _split_groups(amount, groups):
    return _split(amount, groups, split=split_by_group)


def test_group_split_skips_a_group_above_its_target():
    spent, quantities, leftover = _split_groups(
        1000,
        {
            "renda_fixa": [_slot("RF:IPCA", 300, bucket=True), _slot("RF:POS", -400, bucket=True)],
            "acoes_br": [_slot("V", 600, 10)],
            "fii": [_slot("H", 400, 20)],
        },
    )
    assert spent["RF:IPCA"] == spent["RF:POS"] == 0
    assert quantities == {"V": 60, "H": 20}
    assert leftover == 0


@pytest.mark.parametrize("eligible", [True, False])
def test_group_split_overweight_asset_lowers_its_group_part(eligible):
    _, quantities, leftover = _split_groups(
        600,
        {
            "acoes_br": [_slot("A", 500, 10), _slot("B", -200, 10, eligible=eligible)],
            "fii": [_slot("C", 300, 10)],
        },
    )
    assert quantities == {"A": 30, "B": 0, "C": 30}
    assert leftover == 0


def test_group_split_drops_a_group_that_cannot_buy_a_share():
    spent, quantities, leftover = _split_groups(
        500,
        {"renda_fixa": [_slot("RF:IPCA", 900, bucket=True)], "exterior": [_slot("X", 100, 200)]},
    )
    assert spent["RF:IPCA"] == 500
    assert quantities == {"X": 0}
    assert leftover == 0


def test_group_split_keeps_a_group_that_can_buy_its_cheapest_share():
    # exterior gets 27, short of A's 50 but enough for B.
    spent, quantities, leftover = _split_groups(
        30,
        {
            "exterior": [_slot("A", 90, 50), _slot("B", 90, 20)],
            "renda_fixa": [_slot("RF:IPCA", 20, bucket=True)],
        },
    )
    assert quantities == {"A": 0, "B": 1}
    assert spent["RF:IPCA"] == 3
    assert leftover == 7


def test_group_split_cheapest_share_ignores_overweight_assets():
    # fii gets 34, enough for B, which is above its target, but not for A.
    spent, quantities, _ = _split_groups(
        60,
        {
            "fii": [_slot("A", 100, 40), _slot("B", -20, 20)],
            "renda_fixa": [_slot("RF:IPCA", 60, bucket=True)],
        },
    )
    assert quantities == {"A": 0, "B": 0}
    assert spent["RF:IPCA"] == 60


def test_group_split_leftover_crosses_groups():
    _, quantities, leftover = _split_groups(
        200, {"fii": [_slot("P", 100, 12)], "acoes_br": [_slot("Q", 100, 45)]}
    )
    assert quantities == {"P": 9, "Q": 2}
    assert leftover == 2


def test_group_split_leftover_picks_the_group_before_the_asset():
    # C misses more than A or B alone, but their group is the one furthest from its target.
    _, quantities, leftover = _split_groups(
        285,
        {"acoes_br": [_slot("A", 90, 60), _slot("B", 85, 60)], "fii": [_slot("C", 110, 60)]},
    )
    assert quantities == {"A": 2, "B": 1, "C": 1}
    assert leftover == 45


def test_group_split_rounding_loses_no_money():
    _, quantities, leftover = _split_groups(
        100,
        {
            "acoes_br": [_slot("A", 40, 30)],
            "exterior": [_slot("B", 40, 30)],
            "fii": [_slot("C", 40, 10)],
        },
    )
    assert quantities == {"A": 1, "B": 1, "C": 4}
    assert leftover == 0


def test_group_split_skips_a_group_exactly_on_target():
    _, quantities, leftover = _split_groups(
        50, {"acoes_br": [_slot("A", 50, 20), _slot("B", -50, 20)], "fii": [_slot("C", 50, 30)]}
    )
    assert quantities == {"A": 0, "B": 0, "C": 1}
    assert leftover == 20


def test_group_split_drops_the_lowest_part_to_price_ratio_first():
    # A's group gets 20 for a price of 30 (0.67), B's gets 30 for 50 (0.6): B's goes.
    _, quantities, leftover = _split_groups(
        50, {"acoes_br": [_slot("A", 40, 30)], "fii": [_slot("B", 60, 50)]}
    )
    assert quantities == {"A": 1, "B": 0}
    assert leftover == 20


def test_group_split_never_gives_a_group_more_than_it_is_missing():
    spent, quantities, leftover = _split_groups(
        1000,
        {"renda_fixa": [_slot("RF:IPCA", 100, bucket=True)], "exterior": [_slot("X", 900, 1200)]},
    )
    assert spent["RF:IPCA"] == 100
    assert quantities == {"X": 0}
    assert leftover == 900


def test_group_split_limits_a_group_below_the_gap_of_its_asset():
    # A still misses 20, but its group is missing 70 and has it all.
    _, quantities, leftover = _split_groups(
        80, {"acoes_br": [_slot("A", 90, 10), _slot("B", -20, 10)]}
    )
    assert quantities == {"A": 7, "B": 0}
    assert leftover == 10


def test_group_split_leftover_stops_once_the_group_reaches_its_target():
    # The second share takes the group from 10 missing to 10 over, so A gets no third.
    _, quantities, leftover = _split_groups(
        150, {"exterior": [_slot("A", 50, 20), _slot("B", -20, 20)]}
    )
    assert quantities == {"A": 2, "B": 0}
    assert leftover == 110


def test_group_split_truncates_buckets_to_the_cent():
    # B's part is 30.769...
    spent, quantities, leftover = _split_groups(
        100,
        {"acoes_br": [_slot("A", 90, 50)], "renda_fixa": [_slot("B", 40, bucket=True)]},
    )
    assert quantities == {"A": 1}
    assert spent["B"] == Decimal("30.76")
    assert leftover == Decimal("19.24")


def test_group_split_unpriced_asset_does_not_push_money_to_its_siblings():
    _, quantities, leftover = _split_groups(
        1000,
        {
            "acoes_br": [_slot("A", 50, 10), _slot("Z", 950, eligible=False)],
            "fii": [_slot("C", 1000, 10)],
        },
    )
    assert quantities == {"A": 4, "Z": 0, "C": 96}
    assert leftover == 0


def test_group_split_never_gives_an_asset_more_than_it_is_missing():
    _, quantities, leftover = _split_groups(
        1000, {"acoes_br": [_slot("X", 900, 1200), _slot("Y", 100, 10)]}
    )
    assert quantities == {"X": 0, "Y": 10}
    assert leftover == 900


def test_group_split_keeps_an_asset_whose_part_is_exactly_one_share():
    # acoes_br gets 1000 / 3, of which 30% is exactly the 100 that A costs.
    _, quantities, leftover = _split_groups(
        1000,
        {"acoes_br": [_slot("A", 300, 100), _slot("B", 700, 10)], "fii": [_slot("C", 2000, 10)]},
    )
    assert quantities == {"A": 1, "B": 23, "C": 67}
    assert leftover == 0


def test_group_split_levels_groups_with_equal_targets():
    # 25k, 25k, 25k and 24k plus 11k is 110k, so every group ends at 27.5k.
    held = {"renda_fixa": 25000, "fii": 25000, "exterior": 25000, "acoes_br": 24000}
    spent, _, leftover = _split_groups(
        11000,
        {group: [_slot(group, 27500 - value, bucket=True)] for group, value in held.items()},
    )
    assert spent == {"renda_fixa": 2500, "fii": 2500, "exterior": 2500, "acoes_br": 3500}
    assert leftover == 0


def test_group_split_levels_assets_with_equal_targets():
    _, quantities, leftover = _split_groups(
        11000,
        {
            "acoes_br": [
                _slot("A", 2500, 10),
                _slot("B", 2500, 10),
                _slot("C", 2500, 10),
                _slot("D", 3500, 10),
            ]
        },
    )
    assert quantities == {"A": 250, "B": 250, "C": 250, "D": 350}
    assert leftover == 0


def test_group_split_drop_tie_removes_the_alphabetically_last_group():
    # Both parts are 50 against a price of 90: fii goes, acoes_br takes the 100.
    _, quantities, leftover = _split_groups(
        100, {"fii": [_slot("A", 100, 90)], "acoes_br": [_slot("B", 100, 90)]}
    )
    assert quantities == {"A": 0, "B": 1}
    assert leftover == 10


def test_group_split_drop_tie_holds_when_the_parts_do_not_divide_evenly():
    # Parts of 40 / 3 for a price of 20 and 80 / 3 for 40: both buy 2/3 of a share.
    _, quantities, leftover = _split_groups(40, {"fii": [_slot("A", 20, 20), _slot("B", 40, 40)]})
    assert quantities == {"A": 1, "B": 0}
    assert leftover == 20


def test_group_split_leftover_group_tie_buys_the_alphabetically_first():
    _, quantities, leftover = _split_groups(
        100, {"fii": [_slot("A", 50, 30)], "acoes_br": [_slot("B", 50, 30)]}
    )
    assert quantities == {"A": 1, "B": 2}
    assert leftover == 10


def test_group_split_leftover_asset_tie_buys_the_alphabetically_first():
    # The groups get 110 and 36 and leave 30 and 16 unspent, enough together for one
    # more share of P or Q, which both still miss 70.
    _, quantities, leftover = _split_groups(
        146,
        {"acoes_br": [_slot("Q", 110, 40), _slot("P", 110, 40)], "fii": [_slot("C", 72, 20)]},
    )
    assert quantities == {"Q": 1, "P": 2, "C": 1}
    assert leftover == 6


def test_group_split_all_groups_dropped_leftover_still_buys():
    _, quantities, leftover = _split_groups(
        100, {"acoes_br": [_slot("X", 90, 200)], "fii": [_slot("Y", 10, 50)]}
    )
    assert quantities == {"X": 0, "Y": 1}
    assert leftover == 50


def test_group_split_without_a_group_to_fund_keeps_the_amount():
    spent, _, leftover = _split_groups(
        100,
        {
            "renda_fixa": [_slot("RF:IPCA", 50, bucket=True), _slot("RF:POS", -80, bucket=True)],
            "acoes_br": [_slot("VALE3", -50, 10)],
            "fii": [],
        },
    )
    assert set(spent.values()) == {_ZERO}
    assert leftover == 100


def test_group_split_leaves_out_a_group_with_only_unpriced_assets():
    _, quantities, leftover = _split_groups(
        100, {"acoes_br": [_slot("Z", 900, eligible=False)], "fii": [_slot("C", 100, 10)]}
    )
    assert quantities == {"Z": 0, "C": 10}
    assert leftover == 0


# --------------------------------------------------------------------------- #
# Plan                                                                         #
# --------------------------------------------------------------------------- #
def _target_portfolio(db, groups, assets):
    save_targets(db, _payload(groups, assets), FakeQuotes())


def test_plan_before_any_target_is_saved(db):
    _seed_portfolio(db)
    plan = build_plan(db, quote_service=FakeQuotes())
    assert [g.target_pct for g in plan.groups] == [0, 0, 0, 0]
    assert plan.reference_date == REF
    assert plan.total_value == 4000


def test_plan_without_amount_shows_only_what_is_missing(db):
    _seed_portfolio(db)
    _target_portfolio(db, _groups(40, 20, 20, 20), VALID_ASSETS)

    plan = build_plan(db, quote_service=FakeQuotes())
    rows = _plan_rows(plan)

    assert plan.leftover == 0
    assert all(r.amount is None and r.quantity is None for r in rows.values())
    # 4000 x 40% x 50% = 800 wanted in IPCA+, 1000 held.
    assert rows["RF:IPCA"].target_pct == 20
    assert rows["RF:IPCA"].missing == -200
    assert rows["RF:PRE"].missing == 800
    assert rows["VALE3"].missing == -200
    assert rows["VALE3"].current_pct == 25


def test_plan_group_rows_add_up_their_assets(db):
    _seed_portfolio(db)
    _target_portfolio(db, _groups(40, 20, 20, 20), VALID_ASSETS)

    plan = build_plan(db, Decimal("1000"), quote_service=FakeQuotes())

    for group in plan.groups:
        assert group.current_value == pytest.approx(sum(a.current_value for a in group.assets))
        assert group.missing == pytest.approx(sum(a.missing for a in group.assets))
        assert group.amount == pytest.approx(sum(a.amount for a in group.assets))
    total = sum(g.amount for g in plan.groups) + plan.leftover
    assert total == pytest.approx(1000)


def test_plan_overweight_asset_gets_nothing(db):
    _seed_portfolio(db)
    _target_portfolio(db, _groups(40, 20, 20, 20), VALID_ASSETS)

    rows = _plan_rows(build_plan(db, Decimal("500"), quote_service=FakeQuotes()))

    # Base 4500: VALE3 wants 900 and holds 1000.
    assert rows["VALE3"].missing == -100
    assert rows["VALE3"].amount == 0
    assert rows["VALE3"].quantity == 0


def test_plan_group_above_target_gets_nothing(db):
    _seed_portfolio(db)
    _target_portfolio(db, _groups(20, 20, 40, 20), VALID_ASSETS)

    plan = build_plan(db, Decimal("500"), quote_service=FakeQuotes())
    group = next(g for g in plan.groups if g.group == "renda_fixa")

    assert group.missing < 0
    assert any(a.missing > 0 for a in group.assets)
    assert all(a.amount == 0 for a in group.assets)
    assert group.amount == 0


def test_plan_amount_far_above_what_is_missing_still_splits_proportionally(db):
    _seed_portfolio(db)
    _target_portfolio(db, _groups(40, 20, 20, 20), VALID_ASSETS)
    missing_at_zero = sum(
        max(r.missing, 0) for r in _plan_rows(build_plan(db, quote_service=FakeQuotes())).values()
    )
    amount = Decimal("40000")
    assert amount > 10 * Decimal(str(missing_at_zero))

    plan = build_plan(db, amount, quote_service=FakeQuotes())
    base = plan.total_value + float(amount)

    for row in _plan_rows(plan).values():
        if row.target_pct == 0:
            continue
        reached = row.current_value + row.amount
        wanted = base * row.target_pct / 100
        tolerance = row.price if row.price is not None else 0.01
        assert abs(reached - wanted) <= tolerance, row.key
    assert plan.leftover < 500


def test_plan_unpriced_ticker_is_valued_at_cost_and_left_out(db):
    db.add_all(
        [
            _row("acao", "VALE3 - VALE S.A.", 500, quantity=10, price=50),
            _row("emprestimo", "ZZZZ3 - SEM COTACAO", 100, quantity=5),
            PositionSummary(ticker="ZZZZ3", qty_net=5, avg_price_buy=30, period_end=REF),
        ]
    )
    db.commit()
    _target_portfolio(
        db, _groups(acoes=100), [("VALE3", "acoes_br", 0), ("ZZZZ3", "acoes_br", 100)]
    )

    plan = build_plan(db, Decimal("100"), quote_service=FakeQuotes())
    rows = _plan_rows(plan)

    assert rows["ZZZZ3"].price is None
    # The cost, not the report's own value of 100.
    assert rows["ZZZZ3"].current_value == 150
    assert rows["ZZZZ3"].missing == 600
    assert rows["ZZZZ3"].amount == 0
    assert plan.leftover == 100
    assert "1 ativos sem cotação ficaram fora do aporte." in plan.warnings


def test_plan_prices_a_sold_target_through_the_quote_service(db):
    db.add(_row("acao", "VALE3 - VALE S.A.", 1000, quantity=20, price=50))
    db.add(QuoteCache(ticker="VALE3", date=date(2026, 11, 28), close=Decimal("49")))
    db.commit()
    _target_portfolio(
        db, _groups(acoes=100), [("VALE3", "acoes_br", 50), ("SOLD3", "acoes_br", 50)]
    )

    plan = build_plan(db, Decimal("1000"), quote_service=FakeQuotes({"SOLD3": "25"}))
    rows = _plan_rows(plan)

    sold = rows["SOLD3"]
    assert sold.held is False
    assert sold.current_value == 0
    assert sold.price == 25
    assert sold.stale is False
    # VALE3 sits within one share of its target, so the amount goes to SOLD3.
    assert sold.quantity == 40
    vale = rows["VALE3"]
    assert vale.stale is True
    assert vale.price == 49
    assert vale.price_date == date(2026, 11, 28)


def test_plan_never_funds_an_unheld_other_bucket(db):
    _seed_portfolio(db)
    _target_portfolio(
        db,
        _groups(40, 20, 20, 20),
        [a if a[0] != "RF:PRE" else ("RF:OUTROS", "renda_fixa", 50) for a in VALID_ASSETS],
    )

    other = _plan_rows(build_plan(db, Decimal("1000"), quote_service=FakeQuotes()))["RF:OUTROS"]

    assert other.held is False
    assert other.missing > 0
    assert other.amount == 0


def test_plan_prices_a_sold_target_from_the_cache_when_quotes_fail(db):
    db.add(_row("acao", "VALE3 - VALE S.A.", 1000, quantity=20, price=50))
    db.add(QuoteCache(ticker="SOLD3", date=date(2026, 11, 28), close=Decimal("25")))
    db.commit()
    _target_portfolio(
        db,
        _groups(acoes=100),
        [("VALE3", "acoes_br", 50), ("SOLD3", "acoes_br", 30), ("GONE3", "acoes_br", 20)],
    )

    plan = build_plan(db, Decimal("1000"), quote_service=FakeQuotes())
    rows = _plan_rows(plan)

    assert rows["SOLD3"].price == 25
    assert rows["SOLD3"].stale is True
    assert rows["SOLD3"].price_date == date(2026, 11, 28)
    assert rows["GONE3"].price is None
    assert rows["GONE3"].amount == 0
    assert "1 ativos sem cotação ficaram fora do aporte." in plan.warnings


def test_targets_and_plan_round_trip_over_http(client, db, monkeypatch):
    _seed_portfolio(db)
    monkeypatch.setattr(allocation, "_quote_service", lambda db, qs: FakeQuotes())
    body = {
        "groups": [{"group": g, "target_pct": p} for g, p in _groups(40, 20, 20, 20).items()],
        "assets": [{"key": k, "group": g, "target_pct": p} for k, g, p in VALID_ASSETS],
    }

    assert client.put("/api/allocation/targets", json=body).status_code == 200
    assert client.get("/api/allocation/targets").json()["unset_count"] == 0
    assert client.get("/api/allocation/plan").json()["groups"][0]["amount"] is None
    plan = client.get("/api/allocation/plan", params={"amount": "1000"}).json()
    spent = sum(g["amount"] for g in plan["groups"])
    assert spent + plan["leftover"] == pytest.approx(1000)


def test_amount_is_cut_to_cents_and_capped():
    assert parse_amount("0.019") == Decimal("0.01")
    with pytest.raises(HTTPException):
        parse_amount("1e30")


def test_plan_rejects_a_bad_amount(client):
    assert client.get("/api/allocation/plan", params={"amount": "-1"}).status_code == 422
    resp = client.get("/api/allocation/plan", params={"amount": "abc"})
    assert resp.status_code == 422
    assert resp.json() == {"error": "Valor a investir inválido."}
