"""Relatório Consolidado Mensal importer (posição na custódia).

Unlike the other exports, this one is a workbook of independent sheets, one per
product family, each with its own column layout. What they share is a product
label, a quantity and an updated value, so each sheet gets a small adapter and the
rest of the pipeline sees a single row shape.

Two quirks of the real file drive the defensive parsing here:

- every sheet ends with blank spacer rows and a ``Total`` trailer that must not
  become a position;
- ``Posição - Renda Fixa`` writes its value under whichever of the MTM/CURVA
  column pairs applies to the product, spilling into unnamed columns when the
  header row is narrower than the data. The value is therefore taken as the last
  usable number in the row rather than from a fixed column.
"""

from __future__ import annotations

import re
from datetime import date as _date

import pandas as pd

from app.ingestion.normalize import canonical_ticker, clean_str, parse_br_number

# Sheet -> category stored on PositionReport. Sheets absent from the workbook are
# skipped: a portfolio without BDRs simply has no such tab.
SHEETS = {
    "Posição - Ações": "acao",
    "Posição - BDR": "bdr",
    "Posição - ETF": "etf",
    "Posição - Fundos": "fundo",
    "Posição - Empréstimos": "emprestimo",
    "Posição - Renda Fixa": "renda_fixa",
    "Posição - Tesouro Direto": "tesouro",
}

_MONTHS = {
    "janeiro": 1, "fevereiro": 2, "março": 3, "marco": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8, "setembro": 9,
    "outubro": 10, "novembro": 11, "dezembro": 12,
}


def reference_date_from_filename(filename: str | None) -> _date | None:
    """Last day of the month named in ``relatorio-consolidado-mensal-2026-junho``."""
    if not filename:
        return None
    match = re.search(r"(\d{4})-([a-zç]+)", filename.lower())
    if not match:
        return None
    year, month = int(match.group(1)), _MONTHS.get(match.group(2))
    if not month:
        return None
    if month == 12:
        return _date(year, 12, 31)
    return _date(year, month + 1, 1) - pd.Timedelta(days=1).to_pytimedelta()


def _ticker_from_product(product: str) -> str | None:
    """``"M1TA34 - META PLATFORMS, INC."`` -> ``M1TA34``; ``None`` for fixed income."""
    head = product.split(" - ")[0].strip().upper()
    return canonical_ticker(head) if re.fullmatch(r"[A-Z0-9]{4,6}", head) else None


def _row_value(row, columns: list[str]) -> float | None:
    """Last usable number across ``columns`` (Renda Fixa spills across them)."""
    for column in reversed(columns):
        value = parse_br_number(row.get(column))
        if value is not None and value != 0:
            return value
    return None


def parse_position_report(file_or_path, filename: str | None = None):
    """Return ``(rows, warnings)`` where each row is ``PositionReport`` kwargs."""
    reference = reference_date_from_filename(filename)
    if reference is None:
        raise ValueError(
            "Não foi possível identificar o mês do relatório pelo nome do arquivo. "
            "Envie o arquivo com o nome original da B3 "
            "(ex.: relatorio-consolidado-mensal-2026-junho.xlsx)."
        )

    book = pd.ExcelFile(file_or_path)
    present = [s for s in SHEETS if s in book.sheet_names]
    if not present:
        raise ValueError(
            "Nenhuma aba de posição encontrada. Baixe o Relatório Consolidado "
            "Mensal em Excel (Relatórios > Relatório Consolidado)."
        )

    rows: list[dict] = []
    skipped = 0
    for sheet in present:
        frame = book.parse(sheet)
        value_columns = [c for c in frame.columns if str(c).startswith(("Valor", "Unnamed"))]
        for _, row in frame.iterrows():
            product = clean_str(row.get("Produto"))
            # Blank spacer and "Total" trailer rows carry no product.
            if not product:
                skipped += 1
                continue
            value = _row_value(row, value_columns)
            if value is None:
                skipped += 1
                continue
            rows.append(
                {
                    "reference_date": reference,
                    "category": SHEETS[sheet],
                    "ticker": _ticker_from_product(product),
                    "product": product,
                    "institution": clean_str(row.get("Instituição")),
                    "quantity": parse_br_number(row.get("Quantidade")),
                    "price": parse_br_number(row.get("Preço de Fechamento")),
                    "value": round(value, 2),
                    "cost": parse_br_number(row.get("Valor Aplicado")),
                }
            )

    warnings: list[str] = []
    missing = [s for s in SHEETS if s not in book.sheet_names]
    if missing:
        warnings.append(f"{len(missing)} aba(s) de posição ausente(s) no arquivo.")
    if skipped:
        warnings.append(f"{skipped} linha(s) de total/em branco ignorada(s).")
    return rows, warnings
