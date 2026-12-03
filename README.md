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

- assets further below their target get proportionally more
- only whole shares are suggested; if an asset's share would not buy a single unit, its money goes
  to the others
- what is left after rounding buys one more share at a time, starting with the asset furthest
  below target
- anything that still cannot be used shows as "Sobra"
- it never suggests selling

**Quotes**
Prices come from brapi, with yfinance as a fallback, and are cached in SQLite. Refresh them with the
"Atualizar cotações" button or let the built-in scheduler do it every 12 hours.

Evolution, Bens e Direitos (income tax report) and the other B3 imports exist in the code but are
hidden from the app until they are finished.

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
