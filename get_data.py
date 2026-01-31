#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Strict CSV puller (fail-fast) for:
- Compound V2 (Ethereum): borrows, deposits, withdraws, repays, liquidates
- Aave V2 (Ethereum): borrows, deposits, withdraws, repays, liquidates, flashloans

Key properties:
- FULL history: earliest event timestamp -> _meta head timestamp
- Per-month CSV parts (stable, manageable)
- Resume-safe: stores progress in JSON, uses id_gt cursor + timestamp window
- End-of-run concat: merges all monthly parts into one CSV per event type
- FAIL-FAST: validates each root+selection against the subgraph schema before fetching.

Requires: requests (pip install requests)
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests


# -----------------------------
# Subgraphs (from probe output)
# -----------------------------
PLATFORMS: Dict[str, Dict[str, Any]] = {
    "compound_v2": {
        "label": "Compound V2 (Ethereum)",
        "subgraph_id": "4TbqVA8p2DoBd5qDbPMwmDZv3CsJjWtxo8nVSqF2tA9a",
        "event_roots": ["borrows", "deposits", "withdraws", "repays", "liquidates"],
    },
    "aave_v2": {
        "label": "Aave V2 (Ethereum)",
        "subgraph_id": "C2zniPn45RnLDGzVeGZCx2Sw3GXrbc9gL4ZfL8B8Em2j",
        "event_roots": ["borrows", "deposits", "withdraws", "repays", "liquidates", "flashloans"],
    },
}

# -----------------------------
# Selections (MATCH the schema; strict)
# -----------------------------
SELECTION_ACCOUNT_EVENT = """
id
timestamp
blockNumber
logIndex
amount
amountUSD
account { id }
asset { id symbol decimals }
market { id }
""".strip()

SELECTION_LIQUIDATE = """
id
timestamp
blockNumber
logIndex
amount
amountUSD
profitUSD
liquidator { id }
liquidatee { id }
asset { id symbol decimals }
market { id }
""".strip()

EVENT_SELECTION_BY_ROOT: Dict[str, str] = {
    "borrows": SELECTION_ACCOUNT_EVENT,
    "deposits": SELECTION_ACCOUNT_EVENT,
    "withdraws": SELECTION_ACCOUNT_EVENT,
    "repays": SELECTION_ACCOUNT_EVENT,
    "flashloans": SELECTION_ACCOUNT_EVENT,  # exists in Aave v2 schema, not in Compound
    "liquidates": SELECTION_LIQUIDATE,
}


# -----------------------------
# Utilities
# -----------------------------
def ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)

def utc_ts_now() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp())

def month_start_end_utc(year: int, month: int) -> Tuple[int, int]:
    start = dt.datetime(year, month, 1, tzinfo=dt.timezone.utc)
    if month == 12:
        end = dt.datetime(year + 1, 1, 1, tzinfo=dt.timezone.utc)
    else:
        end = dt.datetime(year, month + 1, 1, tzinfo=dt.timezone.utc)
    return int(start.timestamp()), int(end.timestamp())

def ts_to_yyyy_mm(ts: int) -> str:
    d = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
    return f"{d.year:04d}-{d.month:02d}"

def iter_months(start_ts: int, end_ts: int) -> List[str]:
    start_dt = dt.datetime.fromtimestamp(start_ts, tz=dt.timezone.utc)
    y, m = start_dt.year, start_dt.month
    out: List[str] = []
    while True:
        s, _e = month_start_end_utc(y, m)
        if s >= end_ts:
            break
        out.append(f"{y:04d}-{m:02d}")
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return out


# -----------------------------
# GraphQL Client (with retries)
# -----------------------------
class GraphClient:
    def __init__(self, endpoint: str, timeout_s: int = 60, max_retries: int = 6):
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.sess = requests.Session()

    def post(self, query: str, variables: Optional[dict] = None) -> dict:
        payload = {"query": query}
        if variables is not None:
            payload["variables"] = variables

        backoff = 1.0
        last_err: Optional[Exception] = None
        for _ in range(self.max_retries):
            try:
                r = self.sess.post(self.endpoint, json=payload, timeout=self.timeout_s)
                if r.status_code >= 500:
                    raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                return r.json()
            except Exception as e:
                last_err = e
                time.sleep(backoff)
                backoff = min(backoff * 1.8, 20.0)
        raise RuntimeError(f"GraphQL request failed after retries: {last_err}")

def get_meta_head_ts(g: GraphClient) -> int:
    q = "query { _meta { block { number timestamp } } }"
    r = g.post(q)
    if "errors" in r and r["errors"]:
        msg = r["errors"][0].get("message", "")[:240]
        raise RuntimeError(f"_meta query failed: {msg}")
    try:
        return int(r["data"]["_meta"]["block"]["timestamp"])
    except Exception as e:
        raise RuntimeError(f"Could not parse _meta timestamp: {e}")

def get_earliest_ts(g: GraphClient, root: str) -> Optional[int]:
    q = f"""
    query {{
      {root}(first: 1, orderBy: timestamp, orderDirection: asc) {{ timestamp }}
    }}
    """
    r = g.post(q)
    if "errors" in r and r["errors"]:
        # strict: this means schema mismatch (root doesn't exist, or timestamp missing)
        msg = r["errors"][0].get("message", "")[:240]
        raise RuntimeError(f"Earliest-ts query failed for root={root}: {msg}")
    arr = r.get("data", {}).get(root, [])
    if not arr:
        return None
    return int(arr[0]["timestamp"])

def validate_root_selection_or_crash(g: GraphClient, root: str, selection: str) -> None:
    """
    FAIL-FAST schema validation:
    Run a tiny query (first:1) with the exact selection we will use.
    If any field is missing -> GraphQL errors -> crash now (not mid-run).
    """
    q = f"""
    query {{
      {root}(first: 1, orderBy: id, orderDirection: asc) {{
        {selection}
      }}
    }}
    """
    r = g.post(q)
    if "errors" in r and r["errors"]:
        msg = r["errors"][0].get("message", "")[:500]
        raise RuntimeError(f"Schema validation failed for root={root}: {msg}")


# -----------------------------
# Resume state
# -----------------------------
def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"version": 1, "progress": {}}

def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)

def prog_key(root: str, month: str) -> str:
    return f"{root}|{month}"


# -----------------------------
# CSV helpers
# -----------------------------
def ensure_csv_header(path: Path, header: List[str]) -> None:
    if path.exists() and path.stat().st_size > 0:
        return
    ensure_dir(path.parent)
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(header)

def append_rows(path: Path, rows: List[List[Any]]) -> None:
    with path.open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


# -----------------------------
# Fetch per-month (resume via id_gt)
# -----------------------------
def event_header_for_root(root: str) -> List[str]:
    # Use a stable superset header so concat is trivial.
    # For non-liquidate: liquidator/liquidatee/profitUSD will be empty.
    return [
        "id",
        "timestamp",
        "blockNumber",
        "logIndex",
        "amount",
        "amountUSD",
        "profitUSD",
        "account_id",
        "liquidator_id",
        "liquidatee_id",
        "market_id",
        "asset_id",
        "asset_symbol",
        "asset_decimals",
    ]

def row_from_event(root: str, ev: dict) -> List[Any]:
    asset = ev.get("asset") or {}
    market = ev.get("market") or {}

    acc = ev.get("account") or {}
    liqor = ev.get("liquidator") or {}
    liqee = ev.get("liquidatee") or {}

    return [
        ev.get("id", ""),
        ev.get("timestamp", ""),
        ev.get("blockNumber", ""),
        ev.get("logIndex", ""),
        ev.get("amount", ""),
        ev.get("amountUSD", ""),
        ev.get("profitUSD", ""),
        acc.get("id", ""),
        liqor.get("id", ""),
        liqee.get("id", ""),
        market.get("id", ""),
        asset.get("id", ""),
        asset.get("symbol", ""),
        asset.get("decimals", ""),
    ]

def fetch_events_month(
    g: GraphClient,
    root: str,
    month: str,
    start_ts: int,
    end_ts: int,
    out_csv: Path,
    state_path: Path,
    quiet: bool,
) -> None:
    selection = EVENT_SELECTION_BY_ROOT.get(root)
    if not selection:
        raise RuntimeError(f"No selection configured for root={root}")

    header = event_header_for_root(root)
    ensure_csv_header(out_csv, header)

    state = load_state(state_path)
    k = prog_key(root, month)
    prog = state["progress"].get(k, {"last_id": "", "done": False})

    if prog.get("done"):
        if not quiet:
            print(f"  - {root} {month}: already done.")
        return

    last_id = prog.get("last_id", "") or ""
    pages = 0
    rows_total = 0

    q = f"""
    query Fetch($first: Int!, $cursor: ID!, $gte: BigInt!, $lt: BigInt!) {{
      {root}(
        first: $first,
        orderBy: id,
        orderDirection: asc,
        where: {{
          id_gt: $cursor,
          timestamp_gte: $gte,
          timestamp_lt: $lt
        }}
      ) {{
        {selection}
      }}
    }}
    """

    while True:
        r = g.post(q, {"first": 1000, "cursor": last_id, "gte": start_ts, "lt": end_ts})
        if "errors" in r and r["errors"]:
            msg = r["errors"][0].get("message", "")[:300]
            raise RuntimeError(f"GraphQL error while fetching {root} {month}: {msg}")

        arr = r.get("data", {}).get(root, [])
        if not arr:
            state["progress"][k] = {"last_id": last_id, "done": True}
            save_state(state_path, state)
            if not quiet:
                print(f"  - {root} {month}: done pages={pages} rows={rows_total}")
            return

        rows_out = [row_from_event(root, ev) for ev in arr]
        append_rows(out_csv, rows_out)
        rows_total += len(rows_out)

        last_id = arr[-1].get("id", last_id)
        pages += 1

        # Save progress frequently so resume is robust
        state["progress"][k] = {"last_id": last_id, "done": False}
        save_state(state_path, state)

        if not quiet and pages % 10 == 0:
            print(f"  - {root} {month}: pages={pages} rows={rows_total} (last_id={str(last_id)[:18]}...)")


# -----------------------------
# Concat all months (per platform+root)
# -----------------------------
def concat_months_for_root(parts_dir: Path, root: str, out_csv: Path) -> None:
    files = sorted(parts_dir.glob(f"{root}_????-??.csv"))
    if not files:
        return

    ensure_dir(out_csv.parent)

    # Header from first file
    with files[0].open("r", newline="", encoding="utf-8") as f0:
        hdr = next(csv.reader(f0))

    with out_csv.open("w", newline="", encoding="utf-8") as out_f:
        w = csv.writer(out_f)
        w.writerow(hdr)
        for fp in files:
            with fp.open("r", newline="", encoding="utf-8") as in_f:
                r = csv.reader(in_f)
                _ = next(r, None)  # skip header
                for row in r:
                    w.writerow(row)


# -----------------------------
# Main
# -----------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-key-file", default="api_key.txt")
    ap.add_argument("--gateway-base", default="https://gateway.thegraph.com/api")
    ap.add_argument("--out", default="data_out_actions")
    ap.add_argument("--platforms", default="compound_v2,aave_v2")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    quiet = args.quiet

    api_key_path = Path(args.api_key_file)
    if not api_key_path.exists():
        print(f"Missing {api_key_path}. Put your The Graph API key there (one line).", file=sys.stderr)
        return 2
    api_key = api_key_path.read_text(encoding="utf-8").strip()
    if not api_key:
        print("API key file is empty.", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    ensure_dir(out_dir)

    chosen = [p.strip() for p in args.platforms.split(",") if p.strip()]
    for plat in chosen:
        if plat not in PLATFORMS:
            print(f"Unknown platform: {plat}. Options: {list(PLATFORMS.keys())}", file=sys.stderr)
            return 3

    for plat in chosen:
        cfg = PLATFORMS[plat]
        endpoint = f"{args.gateway_base.rstrip('/')}/{api_key}/subgraphs/id/{cfg['subgraph_id']}"
        g = GraphClient(endpoint)

        base = out_dir / plat
        parts_dir = base / "events_parts"
        state_dir = base / "state"
        concat_dir = out_dir / "concat"
        ensure_dir(parts_dir)
        ensure_dir(state_dir)
        ensure_dir(concat_dir)

        state_path = state_dir / "progress.json"

        if not quiet:
            print("\n" + "=" * 88)
            print(f"[platform] {plat} — {cfg['label']}")
            print(f"[endpoint] {endpoint}")

        # FAIL-FAST schema validation for each root we will use
        for root in cfg["event_roots"]:
            if root not in EVENT_SELECTION_BY_ROOT:
                raise RuntimeError(f"No selection configured for root={root}")
            validate_root_selection_or_crash(g, root, EVENT_SELECTION_BY_ROOT[root])
            if not quiet:
                print(f"[schema] OK: {root}")

        head_ts = get_meta_head_ts(g)

        # Find earliest across ALL event roots (full history)
        earliest: List[int] = []
        for root in cfg["event_roots"]:
            t = get_earliest_ts(g, root)
            if t is not None:
                earliest.append(t)
        if not earliest:
            raise RuntimeError(f"No events found for platform={plat} (all roots empty?)")

        start_ts = min(earliest)
        end_ts = head_ts
        months = iter_months(start_ts, end_ts)

        if not quiet:
            print(f"[range] start={start_ts} ({ts_to_yyyy_mm(start_ts)}), end={end_ts} ({ts_to_yyyy_mm(end_ts)}), months={len(months)}")

        # Fetch per-month per-root
        for month in months:
            y, m = map(int, month.split("-"))
            w_start, w_end = month_start_end_utc(y, m)

            for root in cfg["event_roots"]:
                out_csv = parts_dir / f"{root}_{month}.csv"
                if not quiet:
                    print(f"[fetch] {month} {root} ...")
                fetch_events_month(g, root, month, w_start, w_end, out_csv, state_path, quiet)

        # Concat: per root
        for root in cfg["event_roots"]:
            out_csv = concat_dir / f"{plat}_{root}_all.csv"
            concat_months_for_root(parts_dir, root, out_csv)
            if not quiet:
                print(f"[concat] wrote: {out_csv}")

    if not quiet:
        print("\nDone.")
        print(f"- Output: {out_dir}")
        print(f"- Concat: {out_dir / 'concat'}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
