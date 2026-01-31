#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Daily snapshots puller (fail-fast) for Compound V2 + Aave V2 (Ethereum),
based on YOUR saved schema JSONs.

- NO hourly
- Per-month CSV parts + resume (progress.json)
- End-of-run concat (*.csv) per snapshot root
- Pull reference tables: markets, tokens, protocols

Inputs:
  api_key.txt (one line)
  full_schema_compound.json
  full_schema_aave.json

Expected subgraphs (your probe):
  Compound V2: 4TbqVA8...
  Aave V2:     C2zniP...

Run:
  python fetch_snapshots.py --out data_out_snapshots

"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests


# -----------------------------
# Config / Platforms
# -----------------------------
PLATFORMS: Dict[str, Dict[str, Any]] = {
    "compound_v2": {
        "label": "Compound V2 (Ethereum)",
        "subgraph_id": "4TbqVA8p2DoBd5qDbPMwmDZv3CsJjWtxo8nVSqF2tA9a",
        "schema_json": "full_schema_compound.json",
        "snapshot_roots": [
            "marketDailySnapshots",
            "financialsDailySnapshots",
            "usageMetricsDailySnapshots",
        ],
        "reference_roots": ["markets", "tokens", "protocols"],
    },
    "aave_v2": {
        "label": "Aave V2 (Ethereum)",
        "subgraph_id": "C2zniPn45RnLDGzVeGZCx2Sw3GXrbc9gL4ZfL8B8Em2j",
        "schema_json": "full_schema_aave.json",
        "snapshot_roots": [
            "marketDailySnapshots",
            "financialsDailySnapshots",
            "usageMetricsDailySnapshots",
        ],
        "reference_roots": ["markets", "tokens", "protocols"],
    },
}

UTC = dt.timezone.utc


# -----------------------------
# GraphQL Client (retries)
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


# -----------------------------
# Helpers
# -----------------------------
def ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)

def ts(dtobj: dt.datetime) -> int:
    return int(dtobj.replace(tzinfo=UTC).timestamp())

def month_start_end_utc(year: int, month: int) -> Tuple[int, int]:
    start = dt.datetime(year, month, 1, tzinfo=UTC)
    if month == 12:
        end = dt.datetime(year + 1, 1, 1, tzinfo=UTC)
    else:
        end = dt.datetime(year, month + 1, 1, tzinfo=UTC)
    return int(start.timestamp()), int(end.timestamp())

def iter_months(start_ts: int, end_ts: int) -> List[str]:
    start_dt = dt.datetime.fromtimestamp(start_ts, tz=UTC)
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

def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))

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
# Schema parsing (from your saved introspection)
# -----------------------------
def build_type_field_set(schema_json_path: Path) -> Dict[str, set]:
    data = load_json(schema_json_path)
    types = data["data"]["__schema"]["types"]
    out: Dict[str, set] = {}
    for t in types:
        name = t.get("name")
        fields = t.get("fields") or []
        if name and fields:
            out[name] = set(f["name"] for f in fields if "name" in f)
    return out

def require_fields(type_fields: Dict[str, set], type_name: str, fields: List[str]) -> None:
    have = type_fields.get(type_name)
    if not have:
        raise RuntimeError(f"Schema missing type: {type_name}")
    missing = [f for f in fields if f not in have]
    if missing:
        raise RuntimeError(f"Schema type {type_name} missing fields: {missing}")

def validate_query_selection_or_crash(g: GraphClient, root: str, selection: str) -> None:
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
        raise RuntimeError(f"Endpoint validation failed for root={root}: {msg}")


# -----------------------------
# _meta + earliest timestamp
# -----------------------------
def get_meta_head_ts(g: GraphClient) -> int:
    q = "query { _meta { block { number timestamp } } }"
    r = g.post(q)
    if "errors" in r and r["errors"]:
        msg = r["errors"][0].get("message", "")[:240]
        raise RuntimeError(f"_meta query failed: {msg}")
    return int(r["data"]["_meta"]["block"]["timestamp"])

def get_earliest_ts_for_root(g: GraphClient, root: str) -> Optional[int]:
    q = f"query {{ {root}(first: 1, orderBy: timestamp, orderDirection: asc) {{ timestamp }} }}"
    r = g.post(q)
    if "errors" in r and r["errors"]:
        msg = r["errors"][0].get("message", "")[:240]
        raise RuntimeError(f"Earliest-ts query failed for root={root}: {msg}")
    arr = r.get("data", {}).get(root, [])
    if not arr:
        return None
    return int(arr[0]["timestamp"])


# -----------------------------
# Snapshot selections (minimal-but-useful; daily only)
# We build columns as a "superset" with blanks for missing fields (platform differences).
# -----------------------------
def snapshot_spec(type_fields: Dict[str, set], platform: str) -> Dict[str, Dict[str, Any]]:
    # base scalar fields we want if exist:
    common_market_fields = [
        "id", "timestamp",
        "totalValueLockedUSD",
        "totalDepositBalanceUSD",
        "totalBorrowBalanceUSD",
        "dailyDepositUSD",
        "dailyBorrowUSD",
        "dailyWithdrawUSD",
        "dailyRepayUSD",
        "dailyLiquidateUSD",
        "dailySupplySideRevenueUSD",
        "dailyProtocolSideRevenueUSD",
        "dailyTotalRevenueUSD",
    ]
    # Aave extras:
    aave_market_extra = [
        "dailyFlashloanUSD",
        "variableBorrowedTokenBalance",
        "stableBorrowedTokenBalance",
    ]

    common_fin_fields = [
        "id", "timestamp",
        "totalValueLockedUSD",
        "totalDepositBalanceUSD",
        "totalBorrowBalanceUSD",
        "dailyDepositUSD",
        "dailyBorrowUSD",
        "dailyWithdrawUSD",
        "dailyRepayUSD",
        "dailyLiquidateUSD",
        "dailySupplySideRevenueUSD",
        "dailyProtocolSideRevenueUSD",
        "dailyTotalRevenueUSD",
    ]
    aave_fin_extra = ["dailyFlashloanUSD"]

    common_usage_fields = [
        "id", "timestamp",
        "dailyActiveUsers",
        "dailyActiveTxSigners",
        "dailyTransactionCount",
        "dailyDepositCount",
        "dailyWithdrawCount",
        "dailyBorrowCount",
        "dailyRepayCount",
        "dailyLiquidateCount",
        "dailyActiveDepositors",
        "cumulativeUniqueDepositors",
        "dailyActiveBorrowers",
        "cumulativeUniqueBorrowers",
        "dailyActiveLiquidators",
        "dailyActiveLiquidatees",
        "totalPoolCount",
    ]
    aave_usage_extra = [
        "dailyFlashloanCount",
        "dailyTransferCount",
        "dailyActiveFlashloaners",
        "dailyActiveTransferrers",
        "dailyActivePositions",
    ]

    # Assert schema has at least the common core; extras only if exist.
    # Types:
    require_fields(type_fields, "MarketDailySnapshot", ["id", "timestamp", "market", "protocol"])
    require_fields(type_fields, "FinancialsDailySnapshot", ["id", "timestamp", "protocol"])
    require_fields(type_fields, "UsageMetricsDailySnapshot", ["id", "timestamp", "protocol"])

    market_fields = [f for f in common_market_fields if f in type_fields["MarketDailySnapshot"]]
    fin_fields    = [f for f in common_fin_fields if f in type_fields["FinancialsDailySnapshot"]]
    usage_fields  = [f for f in common_usage_fields if f in type_fields["UsageMetricsDailySnapshot"]]

    if platform == "aave_v2":
        market_fields += [f for f in aave_market_extra if f in type_fields["MarketDailySnapshot"]]
        fin_fields    += [f for f in aave_fin_extra if f in type_fields["FinancialsDailySnapshot"]]
        usage_fields  += [f for f in aave_usage_extra if f in type_fields["UsageMetricsDailySnapshot"]]

    # selections with nested ids
    market_sel = "\n".join([
        "id",
        "timestamp",
        "protocol { id }",
        "market { id }",
        *market_fields[2:],  # skip id,timestamp duplicates
    ]).strip()

    fin_sel = "\n".join([
        "id",
        "timestamp",
        "protocol { id }",
        *fin_fields[2:],
    ]).strip()

    usage_sel = "\n".join([
        "id",
        "timestamp",
        "protocol { id }",
        *usage_fields[2:],
    ]).strip()

    # headers (superset) - stable for your downstream processing
    market_header = [
        "id", "timestamp", "protocol_id", "market_id",
        "totalValueLockedUSD", "totalDepositBalanceUSD", "totalBorrowBalanceUSD",
        "dailyDepositUSD", "dailyBorrowUSD", "dailyWithdrawUSD", "dailyRepayUSD", "dailyLiquidateUSD",
        "dailySupplySideRevenueUSD", "dailyProtocolSideRevenueUSD", "dailyTotalRevenueUSD",
        # Aave extras (blank on Compound)
        "dailyFlashloanUSD", "variableBorrowedTokenBalance", "stableBorrowedTokenBalance",
    ]
    fin_header = [
        "id", "timestamp", "protocol_id",
        "totalValueLockedUSD", "totalDepositBalanceUSD", "totalBorrowBalanceUSD",
        "dailyDepositUSD", "dailyBorrowUSD", "dailyWithdrawUSD", "dailyRepayUSD", "dailyLiquidateUSD",
        "dailySupplySideRevenueUSD", "dailyProtocolSideRevenueUSD", "dailyTotalRevenueUSD",
        "dailyFlashloanUSD",
    ]
    usage_header = [
        "id", "timestamp", "protocol_id",
        "dailyActiveUsers", "dailyActiveTxSigners", "dailyTransactionCount",
        "dailyDepositCount", "dailyWithdrawCount", "dailyBorrowCount", "dailyRepayCount", "dailyLiquidateCount",
        "dailyActiveDepositors", "cumulativeUniqueDepositors",
        "dailyActiveBorrowers", "cumulativeUniqueBorrowers",
        "dailyActiveLiquidators", "dailyActiveLiquidatees",
        "totalPoolCount",
        # Aave extras
        "dailyFlashloanCount", "dailyTransferCount", "dailyActiveFlashloaners", "dailyActiveTransferrers", "dailyActivePositions",
    ]

    return {
        "marketDailySnapshots": {"selection": market_sel, "header": market_header},
        "financialsDailySnapshots": {"selection": fin_sel, "header": fin_header},
        "usageMetricsDailySnapshots": {"selection": usage_sel, "header": usage_header},
    }


# -----------------------------
# Fetch snapshots per month with resume (id_gt + timestamp window)
# -----------------------------
def fetch_month(
    g: GraphClient,
    root: str,
    selection: str,
    header: List[str],
    month: str,
    start_ts: int,
    end_ts: int,
    out_csv: Path,
    state_path: Path,
    quiet: bool,
) -> None:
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

        rows: List[List[Any]] = []
        for ev in arr:
            # Flatten by header order (safe blanks)
            proto = (ev.get("protocol") or {}).get("id", "")
            market = (ev.get("market") or {}).get("id", "")

            row_map = {
                "id": ev.get("id", ""),
                "timestamp": ev.get("timestamp", ""),
                "protocol_id": proto,
                "market_id": market,
            }
            # copy scalar fields
            for key in header:
                if key in row_map:
                    continue
                row_map[key] = ev.get(key, "")

            rows.append([row_map[h] for h in header])

        append_rows(out_csv, rows)
        rows_total += len(rows)

        last_id = arr[-1].get("id", last_id)
        pages += 1

        state["progress"][k] = {"last_id": last_id, "done": False}
        save_state(state_path, state)

        if not quiet and pages % 10 == 0:
            print(f"  - {root} {month}: pages={pages} rows={rows_total} (last_id={str(last_id)[:18]}...)")


# -----------------------------
# Reference fetch (one-time, resume by id_gt)
# -----------------------------
def fetch_reference_all(
    g: GraphClient,
    root: str,
    selection: str,
    header: List[str],
    out_csv: Path,
    state_path: Path,
    quiet: bool,
) -> None:
    ensure_csv_header(out_csv, header)

    state = load_state(state_path)
    k = f"ref|{root}"
    prog = state["progress"].get(k, {"last_id": "", "done": False})
    if prog.get("done"):
        if not quiet:
            print(f"[ref] {root}: already done.")
        return

    last_id = prog.get("last_id", "") or ""
    pages = 0
    rows_total = 0

    q = f"""
    query Fetch($first: Int!, $cursor: ID!) {{
      {root}(
        first: $first,
        orderBy: id,
        orderDirection: asc,
        where: {{ id_gt: $cursor }}
      ) {{
        {selection}
      }}
    }}
    """

    while True:
        r = g.post(q, {"first": 1000, "cursor": last_id})
        if "errors" in r and r["errors"]:
            msg = r["errors"][0].get("message", "")[:300]
            raise RuntimeError(f"GraphQL error while fetching ref {root}: {msg}")

        arr = r.get("data", {}).get(root, [])
        if not arr:
            state["progress"][k] = {"last_id": last_id, "done": True}
            save_state(state_path, state)
            if not quiet:
                print(f"[ref] {root}: done pages={pages} rows={rows_total}")
            return

        rows: List[List[Any]] = []
        for ev in arr:
            row_map: Dict[str, Any] = {}
            # flatten common patterns
            for h in header:
                if h == "inputToken_id":
                    row_map[h] = ((ev.get("inputToken") or {}).get("id", "")) if isinstance(ev.get("inputToken"), dict) else ""
                elif h == "protocol_id":
                    row_map[h] = ((ev.get("protocol") or {}).get("id", "")) if isinstance(ev.get("protocol"), dict) else ""
                else:
                    row_map[h] = ev.get(h, "")
            rows.append([row_map[h] for h in header])

        append_rows(out_csv, rows)
        rows_total += len(rows)

        last_id = arr[-1].get("id", last_id)
        pages += 1

        state["progress"][k] = {"last_id": last_id, "done": False}
        save_state(state_path, state)

        if not quiet and pages % 10 == 0:
            print(f"[ref] {root}: pages={pages} rows={rows_total}")


# -----------------------------
# Main
# -----------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-key-file", default="api_key.txt")
    ap.add_argument("--gateway-base", default="https://gateway.thegraph.com/api")
    ap.add_argument("--out", default="data_out_snapshots")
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
        schema_path = Path(cfg["schema_json"])
        if not schema_path.exists():
            raise FileNotFoundError(f"Missing schema json: {schema_path} (put it next to this script)")

        endpoint = f"{args.gateway_base.rstrip('/')}/{api_key}/subgraphs/id/{cfg['subgraph_id']}"
        g = GraphClient(endpoint)

        base = out_dir / plat
        parts_dir = base / "snapshots_parts"
        ref_dir = base / "reference"
        state_dir = base / "state"
        concat_dir = out_dir / "concat"
        ensure_dir(parts_dir)
        ensure_dir(ref_dir)
        ensure_dir(state_dir)
        ensure_dir(concat_dir)

        state_path = state_dir / "progress.json"

        if not quiet:
            print("\n" + "=" * 88)
            print(f"[platform] {plat} — {cfg['label']}")
            print(f"[endpoint] {endpoint}")

        type_fields = build_type_field_set(schema_path)
        specs = snapshot_spec(type_fields, plat)

        # FAIL-FAST endpoint validation for snapshot roots + selection
        for root in cfg["snapshot_roots"]:
            sel = specs[root]["selection"]
            validate_query_selection_or_crash(g, root, sel)
            if not quiet:
                print(f"[schema] OK snapshot root: {root}")

        head_ts = get_meta_head_ts(g)

        # earliest among snapshot roots
        earliest: List[int] = []
        for root in cfg["snapshot_roots"]:
            t = get_earliest_ts_for_root(g, root)
            if t is not None:
                earliest.append(t)
        if not earliest:
            raise RuntimeError(f"No snapshot data found for platform={plat}")

        start_ts = min(earliest)
        end_ts = head_ts
        months = iter_months(start_ts, end_ts)

        if not quiet:
            s_lab = dt.datetime.fromtimestamp(start_ts, tz=UTC).strftime("%Y-%m")
            e_lab = dt.datetime.fromtimestamp(end_ts, tz=UTC).strftime("%Y-%m")
            print(f"[range] start={start_ts} ({s_lab}), end={end_ts} ({e_lab}), months={len(months)}")

        # --- Fetch snapshots per month
        for month in months:
            y, m = map(int, month.split("-"))
            w_start, w_end = month_start_end_utc(y, m)
            for root in cfg["snapshot_roots"]:
                out_csv = parts_dir / f"{root}_{month}.csv"
                if not quiet:
                    print(f"[fetch] {month} {root} ...")
                fetch_month(
                    g=g,
                    root=root,
                    selection=specs[root]["selection"],
                    header=specs[root]["header"],
                    month=month,
                    start_ts=w_start,
                    end_ts=w_end,
                    out_csv=out_csv,
                    state_path=state_path,
                    quiet=quiet,
                )

        # --- Reference tables (one-time)
        # Build strict selections from schema (crash if something missing)
        # tokens
        tok_fields = type_fields.get("Token", set())
        token_sel = "id\nname\nsymbol"
        token_header = ["id", "name", "symbol"]
        if "decimals" in tok_fields:
            token_sel += "\ndecimals"
            token_header.append("decimals")
        if "lastPriceUSD" in tok_fields:
            token_sel += "\nlastPriceUSD"
            token_header.append("lastPriceUSD")

        # markets
        require_fields(type_fields, "Market", ["id", "name", "protocol", "inputToken"])
        market_sel_lines = [
            "id",
            "name",
            "protocol { id }",
            "inputToken { id }",
        ]
        market_header = ["id", "name", "protocol_id", "inputToken_id"]
        # add useful market risk / balances if exist
        for f in [
            "isActive",
            "maximumLTV",
            "liquidationThreshold",
            "liquidationPenalty",
            "totalValueLockedUSD",
            "totalDepositBalanceUSD",
            "totalBorrowBalanceUSD",
        ]:
            if f in type_fields["Market"]:
                market_sel_lines.append(f)
                market_header.append(f)
        market_sel = "\n".join(market_sel_lines)

        # protocols
        proto_fields = type_fields.get("Protocol", set())
        proto_sel_lines = ["id"]
        proto_header = ["id"]
        for f in ["name", "totalValueLockedUSD", "totalPoolCount"]:
            if f in proto_fields:
                proto_sel_lines.append(f)
                proto_header.append(f)
        proto_sel = "\n".join(proto_sel_lines)

        # validate + fetch
        validate_query_selection_or_crash(g, "tokens", token_sel)
        validate_query_selection_or_crash(g, "markets", market_sel)
        validate_query_selection_or_crash(g, "protocols", proto_sel)

        if not quiet:
            print("[ref] tokens/markets/protocols ...")

        fetch_reference_all(g, "tokens", token_sel, token_header, ref_dir / "tokens.csv", state_path, quiet)
        fetch_reference_all(g, "markets", market_sel, market_header, ref_dir / "markets.csv", state_path, quiet)
        fetch_reference_all(g, "protocols", proto_sel, proto_header, ref_dir / "protocols.csv", state_path, quiet)

        # --- Concat snapshots per root
        for root in cfg["snapshot_roots"]:
            files = sorted(parts_dir.glob(f"{root}_????-??.csv"))
            if not files:
                continue
            out_all = concat_dir / f"{plat}_{root}_all.csv"
            # concat
            with files[0].open("r", newline="", encoding="utf-8") as f0:
                hdr = next(csv.reader(f0))
            with out_all.open("w", newline="", encoding="utf-8") as out_f:
                w = csv.writer(out_f)
                w.writerow(hdr)
                for fp in files:
                    with fp.open("r", newline="", encoding="utf-8") as in_f:
                        r = csv.reader(in_f)
                        _ = next(r, None)
                        for row in r:
                            w.writerow(row)
            if not quiet:
                print(f"[concat] wrote: {out_all}")

    if not quiet:
        print("\nDone.")
        print(f"- Output: {out_dir}")
        print(f"- Concat: {out_dir / 'concat'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
