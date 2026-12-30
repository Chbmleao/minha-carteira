"""Small synthetic B3 exports and price files for tests.

Each builder returns bytes shaped like the real download (same sheet name and
headers, or same column positions) from a handful of made-up rows, so no test
depends on a real account.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal

import pandas as pd

MOVEMENT_COLUMNS = [
    "Entrada/Saída",
    "Data",
    "Movimentação",
    "Produto",
    "Instituição",
    "Quantidade",
    "Preço unitário",
    "Valor da Operação",
]
TRADE_COLUMNS = [
    "Data do Negócio",
    "Tipo de Movimentação",
    "Mercado",
    "Prazo/Vencimento",
    "Instituição",
    "Código de Negociação",
    "Quantidade",
    "Preço",
    "Valor",
]
BROKER = "CORRETORA TESTE S.A."


def _br(day: date | str) -> str:
    return day if isinstance(day, str) else day.strftime("%d/%m/%Y")


def _cell(value):
    return "-" if value is None else value


def workbook(sheets: dict[str, pd.DataFrame]) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer) as writer:
        for name, frame in sheets.items():
            frame.to_excel(writer, sheet_name=name, index=False)
    return buffer.getvalue()


def movement(day, kind, product, quantity=None, price=None, value=None, *, debit=False):
    """One Movimentação row as a dict; ``None`` cells are written as ``-``."""
    return {
        "Entrada/Saída": "Debito" if debit else "Credito",
        "Data": _br(day),
        "Movimentação": kind,
        "Produto": product,
        "Instituição": BROKER,
        "Quantidade": _cell(quantity),
        "Preço unitário": _cell(price),
        "Valor da Operação": _cell(value),
    }


def movimentacao(rows: list[dict]) -> bytes:
    return workbook({"Movimentação": pd.DataFrame(rows, columns=MOVEMENT_COLUMNS)})


def trade(day, ticker, quantity, price, *, sell=False):
    """One Negociação row as a dict."""
    return {
        "Data do Negócio": _br(day),
        "Tipo de Movimentação": "Venda" if sell else "Compra",
        "Mercado": "Mercado à Vista",
        "Prazo/Vencimento": "-",
        "Instituição": BROKER,
        "Código de Negociação": ticker,
        "Quantidade": quantity,
        "Preço": price,
        "Valor": round(quantity * price, 2),
    }


def negociacao(rows: list[dict]) -> bytes:
    return workbook({"Negociação": pd.DataFrame(rows, columns=TRADE_COLUMNS)})


def posicao(equities: list[tuple[str, float, float]], tesouro=(), renda_fixa=()) -> bytes:
    """Daily position export: ``(product, quantity, value)`` per line.

    Equities go to the ``Acoes`` sheet; ``tesouro`` and ``renda_fixa`` lines to
    their own sheets.
    """
    sheets = {
        "Acoes": pd.DataFrame(
            [
                {"Produto": p, "Instituição": BROKER, "Quantidade": q, "Valor Atualizado": v}
                for p, q, v in equities
            ]
            or [{"Produto": None, "Instituição": None, "Quantidade": None, "Valor Atualizado": None}]
        )
    }
    if tesouro:
        sheets["Tesouro Direto"] = pd.DataFrame(
            [
                {
                    "Produto": p,
                    "Instituição": BROKER,
                    "Indexador": "IPCA",
                    "Quantidade": q,
                    "Valor Aplicado": v,
                    "Valor Atualizado": v,
                }
                for p, q, v in tesouro
            ]
        )
    if renda_fixa:
        sheets["Renda Fixa"] = pd.DataFrame(
            [
                {
                    "Produto": p,
                    "Instituição": BROKER,
                    "Indexador": "CDI",
                    "Quantidade": q,
                    "Valor Atualizado CURVA": v,
                }
                for p, q, v in renda_fixa
            ]
        )
    return workbook(sheets)


def quote_line(day: date, ticker: str, close, *, market="010", factor=1, bdi="02") -> str:
    """One price line of a COTAHIST file; columns no reader uses are left blank."""
    line = [" "] * 245
    for column, text in (
        (1, "01"),
        (3, day.strftime("%Y%m%d")),
        (11, bdi),
        (13, ticker.ljust(12)),
        (25, market),
        (109, f"{int(Decimal(str(close)) * 100):013d}"),
        (211, f"{factor:07d}"),
    ):
        line[column - 1 : column - 1 + len(text)] = text
    return "".join(line)


def cotahist(lines: list[str], *, compression=zipfile.ZIP_DEFLATED) -> bytes:
    """Zipped COTAHIST file with its header and trailer around ``lines``."""
    header, trailer = "00COTAHIST.2024BOVESPA".ljust(245), "99COTAHIST.2024BOVESPA".ljust(245)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr("COTAHIST_M032024.TXT", "\r\n".join([header, *lines, trailer, ""]))
    return buffer.getvalue()
