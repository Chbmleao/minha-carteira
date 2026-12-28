"""Movimentação importer (sheet ``Movimentação``).

Every row is stored as exported, normalized but not interpreted. The only reading
done here is :func:`classify`, which the holdings rebuild also uses, so the import
can warn about event names no rule covers before they silently drop out of the
return curve.

Names are matched folded (case, accents and the spaces around ``/`` ignored) since
B3 spells the same event several ways (``COMPRA / VENDA`` and ``COMPRA/VENDA``).
Fixed-income products other than Tesouro are out of scope whatever their event,
and that check runs first so their many uppercase event names never warn.
"""

from __future__ import annotations

import re

import pandas as pd

from app.accounting import core  # activates repo-root core import + paths
from app.ingestion.normalize import (
    clean_str,
    parse_br_date,
    parse_br_number,
    round_money,
)
from app.ingestion.position_report import _fold, _ticker_from_product

SHEET_NAME = "Movimentação"
REQUIRED_COLUMNS = [
    "Entrada/Saída",
    "Data",
    "Movimentação",
    "Produto",
    "Instituição",
    "Quantidade",
    "Preço unitário",
    "Valor da Operação",
]
_DIRECTION_MAP = {"credito": "credit", "debito": "debit"}

# What a row does to the rebuilt holdings.
IGNORE = "ignore"
INCOME = "income"
SPLIT_ADD = "split_add"
SPLIT_SET = "split_set"
FRACTION_OUT = "fraction_out"
SUBSCRIPTION = "subscription"
REDEMPTION = "redemption"
TESOURO_BUY = "tesouro_buy"
TESOURO_SELL = "tesouro_sell"
HINT = "hint"
UNKNOWN = "unknown"

_OUT_OF_SCOPE_PRODUCTS = {"cdb", "cri", "lci", "lca", "debenture", "debentures"}
_KIND_RULES = {
    "transferencia - liquidacao": IGNORE,
    "transferencia": IGNORE,
    "rendimento": INCOME,
    "dividendo": INCOME,
    "juros sobre capital proprio": INCOME,
    "juros": INCOME,
    "reembolso": INCOME,
    "leilao de fracao": INCOME,
    "desdobro": SPLIT_ADD,
    "bonificacao em ativos": SPLIT_ADD,
    "grupamento": SPLIT_SET,
    "direitos de subscricao - exercido": SUBSCRIPTION,
    "direito de subscricao": IGNORE,
    "direito sobras de subscricao": IGNORE,
    "cessao de direitos": IGNORE,
    "cessao de direitos - solicitada": IGNORE,
    "recibo de subscricao": IGNORE,
    "solicitacao de subscricao": IGNORE,
    "evento em dinheiro - excluido": IGNORE,
    "atualizacao": HINT,
}


def fold(text: str | None) -> str:
    """Lowercase, accents stripped, spaces collapsed and trimmed around ``/``."""
    if not text:
        return ""
    return re.sub(r"\s*/\s*", "/", _fold(text))


def is_tesouro(product: str | None) -> bool:
    return fold(product).startswith("tesouro ")


def is_out_of_scope(product: str | None) -> bool:
    """CDB, CRI, LCI, LCA and debêntures: no public price and no full history."""
    words = re.split(r"[\s-]+", fold(product), maxsplit=1)
    return words[0] in _OUT_OF_SCOPE_PRODUCTS


def classify(direction: str, kind: str, product: str | None, value) -> str:
    """The rule a stored row falls under (one of the module-level constants)."""
    if is_out_of_scope(product):
        return IGNORE
    name = fold(kind)
    if _KIND_RULES.get(name) == IGNORE:
        return IGNORE
    if is_tesouro(product):
        if name == "compra" and direction == "credit":
            return TESOURO_BUY
        # No sale or redemption appears in the sample, so these are matched by
        # direction rather than by a name that might be spelled differently.
        if direction == "debit" and value is not None and value != 0:
            return TESOURO_SELL
    if name == "emprestimo":
        return INCOME if value is not None and value > 0 else IGNORE
    if name == "fracao em ativos":
        return FRACTION_OUT if direction == "debit" else UNKNOWN
    if name == "resgate" and direction == "credit" and not is_tesouro(product):
        return REDEMPTION
    if name.endswith(" - nao exercido"):
        return IGNORE
    return _KIND_RULES.get(name, UNKNOWN)


def _read(file_or_path, filename: str | None = None):
    try:
        df = pd.read_excel(file_or_path, sheet_name=SHEET_NAME)
    except ValueError:
        # Sheet name absent (older/renamed export) -> fall back to the first sheet.
        if hasattr(file_or_path, "seek"):
            file_or_path.seek(0)
        df = pd.read_excel(file_or_path)
    core._check_columns(df, REQUIRED_COLUMNS, filename or "movimentacao.xlsx")
    return df


def parse_movements(
    file_or_path, filename: str | None = None
) -> tuple[list[dict], list[str]]:
    """Return ``(rows, warnings)`` where each row is ``Movement`` kwargs."""
    df = _read(file_or_path, filename)  # raises ValueError on bad columns
    rows: list[dict] = []
    skipped = 0
    unknown_kinds: set[str] = set()
    for _, row in df.iterrows():
        day = parse_br_date(row.get("Data"))
        direction = _DIRECTION_MAP.get(fold(clean_str(row.get("Entrada/Saída"))))
        kind = clean_str(row.get("Movimentação"))
        product = clean_str(row.get("Produto"))
        if day is None or direction is None or not kind or not product:
            skipped += 1
            continue

        value = round_money(parse_br_number(row.get("Valor da Operação")))
        if classify(direction, kind, product, value) == UNKNOWN:
            unknown_kinds.add(kind)

        rows.append(
            {
                "date": day,
                "direction": direction,
                "kind": kind,
                "product": product,
                "ticker": _ticker_from_product(product),
                "quantity": parse_br_number(row.get("Quantidade")),
                "unit_price": parse_br_number(row.get("Preço unitário")),
                "value": value,
                "institution": clean_str(row.get("Instituição")),
            }
        )

    warnings: list[str] = []
    if skipped:
        warnings.append(f"{skipped} linha(s) ignorada(s) (sem data/tipo/produto).")
    if unknown_kinds:
        warnings.append(
            f"Movimentação(ões) não reconhecida(s), ignorada(s): {', '.join(sorted(unknown_kinds))}."
        )
    return rows, warnings
