"""B3 position importer (posição na custódia).

Two exports carry the same data: the monthly *Relatório Consolidado Mensal*
(``Posição - Ações`` and friends) and the daily position download
(``posicao-AAAA-MM-DD-...``, bare sheet names such as ``Acoes``). Either is a
workbook of independent sheets, one per product family, each with its own column
layout. What they share is a product label, a quantity and an updated value, so
each sheet gets a small adapter and the rest of the pipeline sees a single row
shape.

Two quirks of the real files drive the defensive parsing here:

- every sheet ends with blank spacer rows and a ``Total`` trailer that must not
  become a position;
- ``Posição - Renda Fixa`` writes its value under whichever of the MTM/CURVA
  column pairs applies to the product, spilling into unnamed columns when the
  header row is narrower than the data. The value is therefore taken as the last
  usable number in the row rather than from a fixed column.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date as _date, timedelta

import pandas as pd

from app.ingestion.normalize import canonical_ticker, clean_str, parse_br_number

# Folded sheet name -> category stored on PositionReport, one map per layout.
# Sheets absent from the workbook are skipped: a portfolio without BDRs simply has
# no such tab.
MONTHLY_SHEETS = {
    "posicao - acoes": "acao",
    "posicao - bdr": "bdr",
    "posicao - etf": "etf",
    "posicao - fundos": "fundo",
    "posicao - emprestimos": "emprestimo",
    "posicao - renda fixa": "renda_fixa",
    "posicao - tesouro direto": "tesouro",
}
DAILY_SHEETS = {
    "acoes": "acao",
    "bdr": "bdr",
    "etf": "etf",
    "fundo de investimento": "fundo",
    "emprestimos": "emprestimo",
    "renda fixa": "renda_fixa",
    "tesouro direto": "tesouro",
}

# Where each category keeps the detail allocation groups are derived from.
_SUBTYPE_COLUMN = {"renda_fixa": "Indexador", "tesouro": "Indexador", "etf": "Tipo"}

_MONTHS = {
    "janeiro": 1, "fevereiro": 2, "março": 3, "marco": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8, "setembro": 9,
    "outubro": 10, "novembro": 11, "dezembro": 12,
}


def _fold(text: str) -> str:
    """Lowercase, accents stripped and spaces collapsed, for name matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(plain.lower().split())


def reference_date_from_filename(filename: str | None) -> _date | None:
    """Position date encoded in the B3 filename.

    ``posicao-2026-12-03-09-58-37`` is stamped with the download time but carries
    the previous close, so it maps to the weekday before that date.
    ``relatorio-consolidado-mensal-2026-junho`` maps to the last day of the month.
    """
    if not filename:
        return None
    daily = re.search(r"(\d{4})-(\d{2})-(\d{2})", filename)
    if daily:
        try:
            day = _date(int(daily.group(1)), int(daily.group(2)), int(daily.group(3)))
        except ValueError:
            return None
        day -= timedelta(days=1)
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        return day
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
            "Não foi possível identificar a data da posição pelo nome do arquivo. "
            "Envie o arquivo com o nome original da B3 "
            "(posicao-AAAA-MM-DD-....xlsx ou relatorio-consolidado-mensal-AAAA-mes.xlsx)."
        )

    book = pd.ExcelFile(file_or_path)
    for layout in (MONTHLY_SHEETS, DAILY_SHEETS):
        present = {
            name: layout[_fold(name)]
            for name in book.sheet_names
            if _fold(name) in layout
        }
        if present:
            break
    else:
        raise ValueError("Planilha não reconhecida como posição da B3.")

    rows: list[dict] = []
    skipped = 0
    unvalued = 0
    borrowed = 0
    for sheet, category in present.items():
        frame = book.parse(sheet)
        value_columns = [c for c in frame.columns if str(c).startswith(("Valor", "Unnamed"))]
        subtype_column = _SUBTYPE_COLUMN.get(category)
        for _, row in frame.iterrows():
            product = clean_str(row.get("Produto"))
            # Blank spacer and "Total" trailer rows carry no product.
            if not product:
                skipped += 1
                continue
            # Borrowed shares belong to someone else; only lent ones are held.
            nature = clean_str(row.get("Natureza"))
            if category == "emprestimo" and nature and _fold(nature) == "tomador":
                borrowed += 1
                continue
            value = _row_value(row, value_columns)
            if value is None:
                unvalued += 1
                continue
            rows.append(
                {
                    "reference_date": reference,
                    "category": category,
                    "ticker": _ticker_from_product(product),
                    "product": product,
                    "institution": clean_str(row.get("Instituição")),
                    "quantity": parse_br_number(row.get("Quantidade")),
                    "price": parse_br_number(row.get("Preço de Fechamento")),
                    "value": round(value, 2),
                    "cost": parse_br_number(row.get("Valor Aplicado")),
                    "subtype": clean_str(row.get(subtype_column)) if subtype_column else None,
                }
            )

    warnings: list[str] = []
    if borrowed:
        warnings.append(f"{borrowed} contrato(s) como tomador ignorado(s).")
    # The daily export leaves out empty categories and ends every sheet with a
    # trailer, so both notices would fire on every import and mean nothing.
    if layout is MONTHLY_SHEETS:
        missing = len(MONTHLY_SHEETS) - len(present)
        if missing:
            warnings.append(f"{missing} aba(s) de posição ausente(s) no arquivo.")
        if skipped + unvalued:
            warnings.append(f"{skipped + unvalued} linha(s) de total/em branco ignorada(s).")
    elif unvalued:
        warnings.append(f"{unvalued} linha(s) sem valor ignorada(s).")
    return rows, warnings
