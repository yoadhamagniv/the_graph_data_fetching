# DeFi Data Pullers — Aave V2 + Compound V2 (Ethereum) via The Graph

Python scripts to fetch **public** historical DeFi data from **Aave V2** and **Compound V2** Ethereum subgraphs using **The Graph Gateway**, store it as CSV (monthly parts + concatenated files), and generate report-ready artifacts (JSON + LaTeX snippets + monthly time series).

> ✅ Read-only: this repo performs GraphQL queries and writes local files.  
> 🔐 Sensitive: your **The Graph API key** (never commit it).

---

## What this repo can (and cannot) do

### Can do
- Fetch **events/actions** (borrows, deposits, repays, withdraws, liquidations — and Aave flashloans if available in the subgraph).
- Fetch **daily snapshots** and reference tables (tokens/markets/protocols).
- Generate **aggregates** for reports: summary JSONs, LaTeX snippets, and monthly time series CSVs.

### Cannot do
- Sign transactions, move funds, interact with wallets, or change anything on-chain.

---

## Repository contents

- `get_data.py` — fetches **events/actions** and saves:
  - monthly CSV parts
  - concatenated “all” CSVs
  - resume/progress state
- `fetch_snapshots.py` — fetches **daily snapshots** + reference tables and saves:
  - monthly CSV parts
  - concatenated “all” CSVs
  - reference CSVs: `tokens.csv`, `markets.csv`, `protocols.csv`
  - resume/progress state
- `compute_jsons.py` — reads generated CSVs and outputs:
  - `numbers_<platform>.json`
  - `latex_snippets.tex`
  - `timeseries_monthly.csv`
- `full_schema_aave.json`, `full_schema_compound.json` — stored GraphQL introspection schemas used for validation

---

## Requirements

- Python 3.10+ recommended
- Packages:
  - `requests`
  - `pandas`
  - `numpy`

Install:
```bash
pip install requests pandas numpy
```

---

## Setup (IMPORTANT): The Graph API Key

Create a file named `api_key.txt` in the repository root containing **one line**: your The Graph API key.

The scripts build gateway endpoints like:
```
https://gateway.thegraph.com/api/<KEY>/subgraphs/id/<SUBGRAPH_ID>
```

### Never commit secrets
Add the following to `.gitignore`:
```
# secrets
api_key.txt

# outputs (recommended)
data_out_actions/
data_out_snapshots/
report_numbers_out/

# python
__pycache__/
*.pyc
.venv/
.env
```

If you accidentally pushed your key, rotate/revoke it immediately in The Graph dashboard.

---

## Quick start

### 1) Fetch events/actions
```bash
python get_data.py --out data_out_actions
```

Common outputs:
- `data_out_actions/concat/<platform>_<root>_all.csv`
- `data_out_actions/<platform>/events_parts/` (monthly CSV parts)
- `data_out_actions/<platform>/progress/` (resume state)

---

### 2) Fetch daily snapshots + reference tables
```bash
python fetch_snapshots.py --out data_out_snapshots
```

Common outputs:
- `data_out_snapshots/concat/<platform>_<snapshot_root>_all.csv`
- `data_out_snapshots/<platform>/reference/tokens.csv`
- `data_out_snapshots/<platform>/reference/markets.csv`
- `data_out_snapshots/<platform>/reference/protocols.csv`
- `data_out_snapshots/<platform>/progress.json`

---

### 3) Generate report artifacts (JSON + LaTeX + time series)
```bash
python compute_jsons.py \
  --events-dir data_out_actions \
  --snapshots-dir data_out_snapshots \
  --start-month 2019-05 \
  --end-month-inclusive 2024-01 \
  --out report_numbers_out
```

Typical outputs (per platform):
- `report_numbers_out/<platform>/numbers_<platform>.json`
- `report_numbers_out/<platform>/latex_snippets.tex`
- `report_numbers_out/<platform>/timeseries_monthly.csv`

Default analysis window as coded:
- start: `2019-05-01` (UTC)
- end (exclusive): `2024-02-01` (UTC) → includes January 2024

---

## Reproducible pipeline

1. Ensure `api_key.txt` exists (local only).
2. Run:
   - `python get_data.py --out data_out_actions`
   - `python fetch_snapshots.py --out data_out_snapshots`
3. Run:
   - `python compute_jsons.py --events-dir data_out_actions --snapshots-dir data_out_snapshots --out report_numbers_out`

---

## Troubleshooting

- **Schema mismatch / missing fields**: the scripts validate queries against stored schemas. If the subgraph schema changed, refresh the schema files or adjust queries.
- **Rate limits / quota**: reduce date range, add delays, or use a higher-tier key/quota.
- **Interrupted runs**: progress files are written so you can resume without restarting from scratch.

---

## Security notes

- The dataset is public; the API key is not.
- Treat `api_key.txt` as a secret and keep it out of version control.
- For public repositories, consider using an environment variable instead of a plaintext file.

