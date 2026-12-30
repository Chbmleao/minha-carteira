# Minha Carteira

A personal dashboard for a Brazilian investment portfolio held at B3. You import the position file
from the B3 investor area, set how you want the money split, and the app tells you where this
month's contribution should go.

Everything runs locally. Your data stays in a SQLite file on your machine.

## What works today

**Import (Importar)**
Upload the daily position export from the B3 investor area
(`posicao-AAAA-MM-DD-HH-MM-SS.xlsx`). The app reads the Acoes, BDR, ETF, Fundo de Investimento,
Empréstimos, Renda Fixa and Tesouro Direto tabs. Shares you have lent out (Empréstimos) still count
as yours and are added to the right asset. The file counts as the position of the weekday before
the download, since that is the closing price it carries (holidays are not skipped).

**Dashboard (Painel)**
Total value, allocation by asset class, a positions table with live quotes and P/L, and your fixed
income as reported by B3.

**Targets (Metas)**
Four groups: Renda Fixa, FII, Exterior and Ações Brasil. You set a target % for each group and a
target % for each asset inside its group. Fixed income is grouped by indexer (IPCA+, Prefixado,
Pós-fixado) instead of by individual bond.

Assets get a default group (BDRs and international ETFs go to Exterior, funds to FII, the rest to
Ações Brasil) and you can move any stock to another group. New assets start at 0% with a
"Sem meta" badge.

**Contribution (Aporte)**
For each group and asset: current value, current %, target % and how much is missing to reach the
target. Type the amount you are about to invest and the app splits it:

- the amount is divided between the groups first, then between the assets inside each group
- groups and assets further below their target get proportionally more; one above its target gets
  nothing, and neither does an asset below target in a group above target
- only whole shares are suggested; if a group's or an asset's part would not buy a single unit, its
  money goes to the others
- no group or asset is given more than it is missing, except for a last share that may go slightly
  over
- what is left after rounding buys one more share at a time (never Renda Fixa): first inside each
  group, then across groups, always starting with the one furthest below target
- anything that still cannot be used shows as "Sobra"
- it never suggests selling

**Quotes**
Prices come from brapi, with yfinance as a fallback, and are cached in SQLite. Refresh them with the
"Atualizar cotações" button or let the built-in scheduler do it every 12 hours.

**Returns (Rentabilidade)**
Upload the Negociação and Movimentação exports as well and the app rebuilds your holdings day by day,
then charts the time-weighted return (método de cotas) against CDI and Ibovespa for the month, the
year, the last 12 months or since the first trade. Daily prices, Tesouro Direto prices, CDI and
Ibovespa are fetched automatically and stored in SQLite.

Past closes of stocks, funds, BDRs and ETFs are the official ones, from B3's public monthly price
files. The first visit to the page downloads the months you held something in the background (about
470 MB and a minute for six years) and keeps only the prices of your tickers. Until that is done,
and for the days B3 has not published yet, prices come from yfinance and the page updates by itself
when the download ends. After that, opening the page downloads only what is missing: a month B3 just
published, or the months of a newly imported ticker. A failed download is tried again when the page
is opened at least six hours later. Splits and Ibovespa always come from yfinance.

Renames, splits and quantity differences found against the latest Posição are applied automatically
and listed under "Ajustes automáticos".

Bens e Direitos (income tax report) and the other B3 imports exist in the code but are hidden from
the app until they are finished.

## Known limitations

What the return chart does not handle yet:

- CDB, CRI, LCI, LCA and debêntures are left out of the curve. Their purchase history in the B3
  exports is incomplete and they have no public price; the page shows their value and share instead.
- An asset with no price history at B3 or yfinance is valued at its remaining cost and listed under
  "Sem cotação". It adds no price return while held.
- An asset received before its first trade (a new listing) is valued at that first close until then,
  so the gap to the price paid lands on the day it was received. It is listed under "Sem cotação"
  only when that takes more than 7 days.
- A suspended ticker keeps its last close until it trades again or leaves the wallet.
- B3 credits split shares 1 to 3 business days after the price adjusts. The yfinance split date
  closes that gap, so a split yfinance does not have (BCFF11 in November 2023) shows as a dip for
  those days in the daily views. "Desde o início" plots month-ends only, so it shows there only
  when a month ends inside those days.
- Income is booked on the payment date, not the ex-date.
- Tesouro Direto buys are paid at the purchase PU and valued at the "PU Base Manha", so each
  purchase shows a small spread loss.
- On days that still come from yfinance, a bad close is ignored only when it is more than 5x off
  the good closes on both sides, for at most five closes in a row, with no split within 10 days. A
  smaller or longer glitch goes into the curve.
- Gaps between uploaded Negociação or Movimentação periods are not detected.
- Returns are gross of taxes. Only assets in B3 custody are covered, and nothing before the
  earliest exported date. Shares sold with no recorded buy (bought before that date) are brought
  in on the sale day at that day's close, or at the sale price when there is none, and listed
  under "Ajustes automáticos", so what they earned before the sale is not counted.
- A "Resgate" closes the position at its market value and books its cash as income, which fits
  mergers (the cash is only for fractions). A fund liquidated fully for cash would count that
  cash twice.
- A rename is found only when the old code's surplus matches the new code's shortfall exactly.
  It is missed when a sale under the new code settled by the Posição date, or when the old code
  had shares from before the earliest exported date. Quantities on the Posição date are still
  right, but the old code is removed by its own adjustment, on its last Atualização or else on
  the Posição date, and until then it stays in the curve at its own price. Value and return in
  that window are off.
- An adjustment dated before a split that only yfinance reports (no B3 row) is scaled by that
  split too, so the curve ends above the Posição.
- Any Tesouro Direto debit with a value is read as a sale or redemption. The sample export has
  none, so a fee or tax row on a bond would be misread.
- Tesouro Educa+ and Renda+ are not priced: their names carry the year payments start, not the
  maturity. They are valued at the last purchase PU and listed under "Sem cotação".

Planned next: CDB and CRI in the curve (needs the missing application dates), one line per Metas
group, a monthly returns table, a Patrimônio vs investido chart, and income booked on the ex-date
from yfinance dividends.

## Running locally

You need Python 3.12 and Node.js.

```bash
# backend dependencies (a virtualenv in backend/.venv is recommended)
cd backend && python -m venv .venv && source .venv/bin/activate && cd ..
make install

# config
cp .env.example .env
cp frontend/.env.example frontend/.env
```

Then start each side in its own terminal:

```bash
make backend    # API on http://localhost:8000
make frontend   # app on http://localhost:5173
```

Open http://localhost:5173 and start at Importar.

If you run on other ports, keep the two config files in sync: `CORS_ORIGINS` in `.env` must list
the frontend URL, and `VITE_API_BASE_URL` in `frontend/.env` must point at the backend. A mismatch
shows up in the browser as `ERR_CONNECTION_REFUSED` or a CORS error.

`BRAPI_TOKEN` in `.env` is optional. Without it the app uses the tokenless brapi tier and yfinance.

## Tests

```bash
make test       # backend tests (pytest)
cd frontend && npm run build   # frontend type check and build
```

## Project layout

```
backend/     FastAPI API, SQLite models, B3 importers, quote service, allocation logic
frontend/    React + Vite + Tailwind app
data/        b3_enterprises.xlsx, the ticker/CNPJ catalog
tasks/       original planning notes
app.py, calculator.py, core.py   the original Streamlit/CLI income tax helper this project grew from
```
