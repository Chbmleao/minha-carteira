"""Small synthetic B3 exports for tests.

Each builder returns xlsx bytes shaped like the real download (same sheet name and
headers) from a handful of made-up rows, so no test depends on a real account.
"""

from __future__ import annotations

import io
from datetime import date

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

