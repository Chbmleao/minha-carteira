"""Tesouro Direto unit prices (PU) from the Tesouro Transparente CSV.

One public CSV carries the daily price of every bond ever issued, so a single
download serves all held bonds. Only held bonds are stored, under
``TD:<Tipo Titulo>:<maturity>``. A B3 product name carries the type and the
maturity year (``Tesouro IPCA+ 2032``); the year resolves to the one maturity the
CSV lists for that type and year.

Because a product that is not in the CSV never gets a key of its own, the download
itself is throttled under the ``TD`` meta key, otherwise such a product would
trigger the 15 MB download on every request.
"""

from __future__ import annotations

import io
import logging
import re
from datetime import date as _date, datetime

import httpx
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.movements import fold
from app.models import SeriesMeta
from app.series import store

logger = logging.getLogger(__name__)

CSV_URL = (
    "https://www.tesourotransparente.gov.br/ckan/dataset/"
    "df56aa42-484a-4a59-8184-7676580c81e3/resource/"
    "796d2059-14e9-44e3-80c9-2d9e30b405c1/download/PrecoTaxaTesouroDireto.csv"
)
SOURCE_KEY = "TD"

Bond = tuple[str, _date]  # (Tipo Titulo, maturity)


class TesouroClient:
    def __init__(self, *, timeout: float = 120.0, transport=None):
        self.timeout = timeout
        # Injectable for tests (httpx.MockTransport).
        self._transport = transport

    def prices(self) -> dict[Bond, dict[_date, float]]:
        """Every bond's ``PU Base Manha`` per ``Data Base``."""
        with httpx.Client(
            timeout=self.timeout, follow_redirects=True, transport=self._transport
        ) as client:
            response = client.get(CSV_URL)
            response.raise_for_status()
        frame = pd.read_csv(io.BytesIO(response.content), sep=";", decimal=",")
        frame["maturity"] = pd.to_datetime(frame["Data Vencimento"], format="%d/%m/%Y").dt.date
        frame["day"] = pd.to_datetime(frame["Data Base"], format="%d/%m/%Y").dt.date
        table: dict[Bond, dict[_date, float]] = {}
        for (tipo, maturity), group in frame.groupby(["Tipo Titulo", "maturity"]):
            table[(tipo, maturity)] = dict(zip(group["day"], group["PU Base Manha"]))
        return table


def _name_parts(product: str) -> tuple[str, int] | None:
    match = re.fullmatch(r"(.+?)\s+(\d{4})", product.strip())
    if not match:
        return None
    return fold(match.group(1)), int(match.group(2))


def resolve(product: str, bonds) -> Bond | None:
    """The CSV bond a B3 product name refers to, when exactly one matches."""
    parts = _name_parts(product)
    if parts is None:
        return None
    tipo, year = parts
    if tipo.startswith(("tesouro educa+", "tesouro renda+")):
        # Their year is when payments start, not the maturity, so it would pick another bond.
        return None
    matches = [b for b in bonds if fold(b[0]) == tipo and b[1].year == year]
    return matches[0] if len(matches) == 1 else None


def bond_key(bond: Bond) -> str:
    return f"TD:{bond[0]}:{bond[1].isoformat()}"


def maturity_of(key: str) -> _date:
    return _date.fromisoformat(key.rsplit(":", 1)[1])


def stored_key(db: Session, product: str) -> str | None:
    """The key a product was stored under by an earlier download, if any."""
    parts = _name_parts(product)
    if parts is None:
        return None
    keys = db.scalars(select(SeriesMeta.key).where(SeriesMeta.key.like("TD:%:%"))).all()
    bonds = [(k.split(":")[1], maturity_of(k)) for k in keys]
    found = resolve(product, bonds)
    return bond_key(found) if found else None


def refresh_bonds(
    db: Session,
    bonds: dict[str, _date],
    *,
    client: TesouroClient,
    today: _date,
    now: datetime,
) -> dict[str, str | None]:
    """Fetch held bonds when due; return each product's key (``None`` if unknown).

    ``bonds`` maps a B3 product name to the first day it is held.
    """
    keys = {product: stored_key(db, product) for product in bonds}
    due = any(
        keys[product] is None
        or store.fetch_window(db, keys[product], start, today=today, now=now)
        for product, start in bonds.items()
    )
    if not due or store.tried_recently(db, SOURCE_KEY, now, since_import=True):
        return keys
    try:
        table = client.prices()
    except Exception as exc:  # noqa: BLE001 - any failure keeps what is stored
        logger.warning("Tesouro price download failed: %s", exc)
        store.mark_attempt(db, SOURCE_KEY, now)
        return keys
    store.mark_attempt(db, SOURCE_KEY, now)
    for product in bonds:
        bond = resolve(product, table)
        if bond is None:
            continue
        keys[product] = bond_key(bond)
        store.save(db, keys[product], table[bond], today=today, now=now)
    return keys
