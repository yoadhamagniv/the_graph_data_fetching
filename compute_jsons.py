#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Compute LaTeX-ready numbers for BOTH:
- Compound V2 (compound_v2)
- Aave V2 (aave_v2)

From your local CSVs:
- Events (concat/<platform>_<kind>_all.csv)
- Daily snapshots (concat/<platform>_financialsDailySnapshots_all.csv, usageMetricsDailySnapshots_all.csv)

Outputs per platform (in --out/<platform>/):
- numbers_compound_v2.json
- latex_snippets.tex
- timeseries_monthly.csv

Paper window default:
- start=2019-05-01 UTC
- end_exclusive=2024-02-01 UTC (includes all of Jan 2024)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List, Tuple, Optional
import numpy as np

import pandas as pd


# -----------------------------
# Date helpers
# -----------------------------
def month_start_ts_utc(yyyy_mm: str) -> pd.Timestamp:
    return pd.Timestamp(f"{yyyy_mm}-01", tz="UTC")

def next_month_start_ts_utc(yyyy_mm: str) -> pd.Timestamp:
    t = month_start_ts_utc(yyyy_mm)
    return (t + pd.offsets.MonthBegin(1)).normalize()

def filter_by_ts(df: pd.DataFrame, ts_col: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    s = df[ts_col]
    return df[(s >= start) & (s < end)].copy()

def ensure_float(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").fillna(0.0)


# -----------------------------
# Binning helpers (match paper bins)
# -----------------------------
LOANS_USER_BINS_ORDER = ["1-5","6-10","11-20","21-40","41-100","101-200","201-1000"]
VALUE_USER_BINS_ORDER = ["0-100","100-1k","1k-10k","10k-100k","100k-1M","1M-10M","10M-100M","100M-1B","1B-10B"]

def bin_count_loans(n: int) -> str:
    if 1 <= n <= 5: return "1-5"
    if 6 <= n <= 10: return "6-10"
    if 11 <= n <= 20: return "11-20"
    if 21 <= n <= 40: return "21-40"
    if 41 <= n <= 100: return "41-100"
    if 101 <= n <= 200: return "101-200"
    if 201 <= n <= 1000: return "201-1000"
    return "1001+"

def bin_value_usd(v: float) -> str:
    if v < 100: return "0-100"
    if v < 1_000: return "100-1k"
    if v < 10_000: return "1k-10k"
    if v < 100_000: return "10k-100k"
    if v < 1_000_000: return "100k-1M"
    if v < 10_000_000: return "1M-10M"
    if v < 100_000_000: return "10M-100M"
    if v < 1_000_000_000: return "100M-1B"
    if v < 10_000_000_000: return "1B-10B"
    return "10B+"

def tikz_addplot_coords(order: List[str], counts: Dict[str, int]) -> str:
    return " ".join([f"({b},{counts.get(b,0)})" for b in order])


# -----------------------------
# Pie helpers
# -----------------------------
def pie_top_percentages(df: pd.DataFrame, key_col: str, value_col: str, top_n: int, other_label: str = "other coins") -> List[Tuple[float, str]]:
    d = df.groupby(key_col, dropna=False)[value_col].sum().reset_index()
    d[value_col] = ensure_float(d[value_col])
    d = d.sort_values(value_col, ascending=False)
    total = float(d[value_col].sum())
    if total <= 0:
        return []
    d["pct"] = 100.0 * d[value_col] / total
    top = d.head(top_n).copy()
    rest_sum = float(d.iloc[top_n:][value_col].sum()) if len(d) > top_n else 0.0

    out = [(round(float(r["pct"]), 1), str(r[key_col])) for _, r in top.iterrows() if float(r["pct"]) > 0]
    if rest_sum > 0:
        out.append((round(100.0 * rest_sum / total, 1), other_label))
    return out

def pie_to_latex(pairs: List[Tuple[float, str]]) -> str:
    inside = ",\n".join([f"    {p}/{s}" for p, s in pairs])
    return "\\pie{\n" + inside + "\n}"


# -----------------------------
# Loaders
# -----------------------------
def load_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    if "timestamp" not in df.columns:
        raise RuntimeError(f"{path.name} missing 'timestamp'")
    df["ts"] = pd.to_datetime(df["timestamp"], unit="s", utc=True, errors="coerce")
    return df

def load_events_concat(events_dir: Path, platform: str, kind: str) -> Optional[pd.DataFrame]:
    fp = events_dir / "concat" / platform / f"{platform}_{kind}_all.csv"
    if not fp.exists():
        return None
    df = load_csv(fp)

    # normalize columns we might need
    if "amountUSD" in df.columns:
        df["amountUSD_f"] = ensure_float(df["amountUSD"])
    else:
        df["amountUSD_f"] = 0.0

    if "asset_symbol" in df.columns:
        df["asset_symbol"] = df["asset_symbol"].fillna("").astype(str)
    else:
        df["asset_symbol"] = ""

    for c in ["id", "account_id", "liquidator_id", "liquidatee_id"]:
        if c in df.columns:
            df[c] = df[c].fillna("").astype(str)

    return df

def load_snapshots_concat(snapshots_dir: Path, platform: str, root: str) -> Optional[pd.DataFrame]:
    fp = snapshots_dir / "concat" / f"{platform}_{root}_all.csv"
    if not fp.exists():
        return None
    return load_csv(fp)


# -----------------------------
# Computations
# -----------------------------
def event_stats(df: Optional[pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, float]:
    if df is None:
        return {"count": 0, "value_usd": 0.0, "value_billion": 0.0}
    d = filter_by_ts(df, "ts", start, end)
    usd = float(d["amountUSD_f"].sum())
    return {"count": int(len(d)), "value_usd": usd, "value_billion": usd / 1e9}

def compute_histograms_from_borrows(borrows: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[Dict[str,int], str, Dict[str,int], str]:
    d = filter_by_ts(borrows, "ts", start, end)
    if "account_id" not in d.columns:
        raise RuntimeError("borrows missing account_id")

    per_user_count = d.groupby("account_id")["id"].count() if "id" in d.columns else d.groupby("account_id").size()
    count_bins = per_user_count.apply(lambda x: bin_count_loans(int(x)))
    count_hist = {k: int(v) for k, v in count_bins.value_counts().to_dict().items()}
    count_coords = tikz_addplot_coords(LOANS_USER_BINS_ORDER, count_hist)

    per_user_value = d.groupby("account_id")["amountUSD_f"].sum()
    value_bins = per_user_value.apply(lambda x: bin_value_usd(float(x)))
    value_hist = {k: int(v) for k, v in value_bins.value_counts().to_dict().items()}
    value_coords = tikz_addplot_coords(VALUE_USER_BINS_ORDER, value_hist)

    return count_hist, count_coords, value_hist, value_coords

def compute_pies_from_events(borrows: pd.DataFrame, deposits: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, str]:
    b = filter_by_ts(borrows, "ts", start, end).copy()
    d = filter_by_ts(deposits, "ts", start, end).copy()
    b["cnt"] = 1
    d["cnt"] = 1

    loan_by_req = pie_top_percentages(b, "asset_symbol", "cnt", top_n=8)
    loan_by_val = pie_top_percentages(b, "asset_symbol", "amountUSD_f", top_n=8)
    col_by_req  = pie_top_percentages(d, "asset_symbol", "cnt", top_n=10)
    col_by_val  = pie_top_percentages(d, "asset_symbol", "amountUSD_f", top_n=8)

    return {
        "pie_loans_requests": pie_to_latex(loan_by_req),
        "pie_loans_value": pie_to_latex(loan_by_val),
        "pie_collateral_requests": pie_to_latex(col_by_req),
        "pie_collateral_value": pie_to_latex(col_by_val),
    }

def compute_liquidation_stats(borrows: pd.DataFrame, liquidates: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, float]:
    b = filter_by_ts(borrows, "ts", start, end)
    l = filter_by_ts(liquidates, "ts", start, end)

    borrowers = set(b["account_id"].astype(str)) if "account_id" in b.columns else set()
    liquidated = set(l["liquidatee_id"].astype(str)) if "liquidatee_id" in l.columns else set()

    liq_events = int(len(l))
    bor_events = int(len(b))
    liq_counts = l.groupby("liquidatee_id")["id"].count() if ("liquidatee_id" in l.columns and "id" in l.columns and len(l)) else pd.Series(dtype=int)
    liq_more_than_once = int((liq_counts > 1).sum()) if len(liq_counts) else 0

    return {
        "borrowers": int(len(borrowers)),
        "liquidated_borrowers": int(len(liquidated)),
        "liquidated_borrowers_pct": (100.0 * len(liquidated) / len(borrowers)) if borrowers else 0.0,
        "liquidation_events": liq_events,
        "liquidated_more_than_once": liq_more_than_once,
        "liquidation_events_pct_of_borrows": (100.0 * liq_events / bor_events) if bor_events else 0.0,
    }

def compute_begin_month_collateral_to_debt(financials: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, float]:
    f = filter_by_ts(financials, "ts", start, end).copy()

    # month label
    f["month"] = f["ts"].dt.tz_convert("UTC").dt.strftime("%Y-%m")
    f = f.sort_values("ts")
    first = f.groupby("month", as_index=False).first()

    dep = ensure_float(first.get("totalDepositBalanceUSD", pd.Series([0.0] * len(first))))
    bor = ensure_float(first.get("totalBorrowBalanceUSD", pd.Series([0.0] * len(first))))

    # avoid division by zero -> NaN (not pd.NA)
    bor = bor.replace(0.0, np.nan)

    ratio_pct = 100.0 * (dep / bor)
    ratio_pct = pd.to_numeric(ratio_pct, errors="coerce")
    ratio_pct = ratio_pct.replace([np.inf, -np.inf], np.nan).dropna()

    return {
        "months_count": int(len(first)),
        "avg_collateral_to_debt_pct": float(ratio_pct.mean()) if len(ratio_pct) else 0.0,
    }
def compute_timeseries_monthly(financials: pd.DataFrame, usage: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    f = filter_by_ts(financials, "ts", start, end).copy()
    u = filter_by_ts(usage, "ts", start, end).copy()

    f["month"] = f["ts"].dt.tz_convert("UTC").dt.strftime("%Y-%m")
    f = f.sort_values("ts")
    f_m = f.groupby("month", as_index=False).first()

    u["month"] = u["ts"].dt.tz_convert("UTC").dt.strftime("%Y-%m")
    sum_cols = [c for c in [
        "dailyDepositCount","dailyWithdrawCount","dailyBorrowCount","dailyRepayCount","dailyLiquidateCount",
        "dailyTransactionCount","dailyFlashloanCount"
    ] if c in u.columns]
    mean_cols = [c for c in ["dailyActiveUsers","dailyActiveTxSigners"] if c in u.columns]

    agg = {"month": "first"}
    for c in sum_cols: agg[c] = "sum"
    for c in mean_cols: agg[c] = "mean"

    u_m = u.groupby("month", as_index=False).agg(agg)
    out = f_m.merge(u_m, on="month", how="left")

    if "totalDepositBalanceUSD" in out.columns and "totalBorrowBalanceUSD" in out.columns:
        dep = ensure_float(out["totalDepositBalanceUSD"])
        bor = ensure_float(out["totalBorrowBalanceUSD"]).replace(0.0, np.nan)

        ratio = 100.0 * (dep / bor)
        ratio = pd.to_numeric(ratio, errors="coerce")
        ratio = ratio.replace([np.inf, -np.inf], np.nan)

        out["collateral_to_debt_pct"] = ratio
    else:
        out["collateral_to_debt_pct"] = np.nan

    return out.sort_values("month").reset_index(drop=True)


# -----------------------------
# LaTeX writer
# -----------------------------
def fmt_billion(x: float) -> str:
    if x == 0:
        return "0"
    return f"{x:.3g}"

def write_latex(out_tex: Path, platform: str, results: dict) -> None:
    t = results["event_table"]
    ls = results["liquidation_stats"]
    cm = results.get("collateral_to_debt", {"avg_collateral_to_debt_pct": 0.0, "months_count": 0})

    lines = []
    lines.append(f"% Auto-generated snippets for {platform}\n\n")

    lines.append("% --- Table rows (May 2019 - Jan 2024) ---\n")
    lines.append("%% Paste into tabular:\n")
    lines.append(f"Borrow & {t['Borrow']['count']} & {fmt_billion(t['Borrow']['value_billion'])} \\\\\n")
    lines.append(f"RepayBorrow (Reimbursements) & {t['Repay']['count']} & {fmt_billion(t['Repay']['value_billion'])} \\\\\n")
    lines.append(f"Mint (Collateral Supply) & {t['Deposit']['count']} & {fmt_billion(t['Deposit']['value_billion'])} \\\\\n")
    lines.append(f"Withdraw (Collateral Withdrawal) & {t['Withdraw']['count']} & {fmt_billion(t['Withdraw']['value_billion'])} \\\\\n")
    lines.append(f"LiquidateBorrow (Liquidation) & {t['Liquidate']['count']} & -- \\\\\n")
    if t.get("Flashloan") is not None:
        lines.append(f"Flashloan & {t['Flashloan']['count']} & {fmt_billion(t['Flashloan']['value_billion'])} \\\\\n")
    lines.append("\n")

    lines.append("% --- TikZ addplot coordinates ---\n")
    lines.append("\\def\\LoansPerUserCoords{" + results["hist_loans_per_user_coords"] + "}\n")
    lines.append("\\def\\LoanValuePerUserCoords{" + results["hist_loan_value_per_user_coords"] + "}\n\n")

    lines.append("% --- Pies ---\n")
    lines.append("% Loans by requests:\n" + results["pies"]["pie_loans_requests"] + "\n\n")
    lines.append("% Loans by value:\n" + results["pies"]["pie_loans_value"] + "\n\n")
    lines.append("% Collateral by requests:\n" + results["pies"]["pie_collateral_requests"] + "\n\n")
    lines.append("% Collateral by value:\n" + results["pies"]["pie_collateral_value"] + "\n\n")

    lines.append("% --- Text stats ---\n")
    lines.append(f"% borrowers: {ls['borrowers']}\n")
    lines.append(f"% liquidated borrowers: {ls['liquidated_borrowers']} ({ls['liquidated_borrowers_pct']:.2f}%)\n")
    lines.append(f"% liquidation events: {ls['liquidation_events']}\n")
    lines.append(f"% liquidated >1: {ls['liquidated_more_than_once']}\n")
    lines.append(f"% liq events % of borrows: {ls['liquidation_events_pct_of_borrows']:.2f}%\n")
    lines.append(f"% avg collateral-to-debt at beginning of each month: {cm['avg_collateral_to_debt_pct']:.2f}% (months={cm['months_count']})\n")

    out_tex.write_text("".join(lines), encoding="utf-8")


# -----------------------------
# Pipeline per platform
# -----------------------------
def run_for_platform(events_dir: Path, snapshots_dir: Path, platform: str, start: pd.Timestamp, end_excl: pd.Timestamp, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    # events
    borrows = load_events_concat(events_dir, platform, "borrows")
    deposits = load_events_concat(events_dir, platform, "deposits")
    repays = load_events_concat(events_dir, platform, "repays")
    liquidates = load_events_concat(events_dir, platform, "liquidates")
    withdraws = load_events_concat(events_dir, platform, "withdraws")
    flashloans = load_events_concat(events_dir, platform, "flashloans")  # may be None for compound

    # must-have for the section
    if borrows is None or deposits is None or repays is None or liquidates is None:
        raise RuntimeError(f"{platform}: missing one of required event files (borrows/deposits/repays/liquidates)")

    # snapshots
    financials = load_snapshots_concat(snapshots_dir, platform, "financialsDailySnapshots")
    usage = load_snapshots_concat(snapshots_dir, platform, "usageMetricsDailySnapshots")
    if financials is None or usage is None:
        raise RuntimeError(f"{platform}: missing financialsDailySnapshots or usageMetricsDailySnapshots")

    # table
    event_table = {
        "Borrow": event_stats(borrows, start, end_excl),
        "Repay": event_stats(repays, start, end_excl),
        "Deposit": event_stats(deposits, start, end_excl),
        "Withdraw": event_stats(withdraws, start, end_excl),
        "Liquidate": event_stats(liquidates, start, end_excl),
        "Flashloan": event_stats(flashloans, start, end_excl) if flashloans is not None else None,
    }

    # histograms + pies
    h1_counts, h1_coords, h2_counts, h2_coords = compute_histograms_from_borrows(borrows, start, end_excl)
    pies = compute_pies_from_events(borrows, deposits, start, end_excl)
    liquidation_stats = compute_liquidation_stats(borrows, liquidates, start, end_excl)

    # snapshots-driven metrics
    collateral_to_debt = compute_begin_month_collateral_to_debt(financials, start, end_excl)
    ts_monthly = compute_timeseries_monthly(financials, usage, start, end_excl)
    ts_monthly_path = out_dir / "timeseries_monthly.csv"
    ts_monthly.to_csv(ts_monthly_path, index=False)

    results = {
        "platform": platform,
        "date_window": {
            "start_inclusive": str(start),
            "end_exclusive": str(end_excl),
        },
        "event_table": event_table,
        "hist_loans_per_user_counts": h1_counts,
        "hist_loans_per_user_coords": h1_coords,
        "hist_loan_value_per_user_counts": h2_counts,
        "hist_loan_value_per_user_coords": h2_coords,
        "pies": pies,
        "liquidation_stats": liquidation_stats,
        "collateral_to_debt": collateral_to_debt,
        "timeseries_monthly_csv": str(ts_monthly_path),
    }

    (out_dir / "numbers_compound_v2.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    write_latex(out_dir / "latex_snippets.tex", platform, results)


# -----------------------------
# CLI
# -----------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--events-dir", default="data_out_actions", help="Path to events output dir (contains concat/)")
    ap.add_argument("--snapshots-dir", default="data_out_snapshots",
                    help="Path to snapshots output dir (contains concat/)")
    ap.add_argument("--start-month", default="2019-05")
    ap.add_argument("--end-month-inclusive", default="2024-01")
    ap.add_argument("--out", default="report_numbers_out")
    ap.add_argument("--platforms", default="compound_v2,aave_v2", help="comma-separated")
    args = ap.parse_args()

    events_dir = Path(args.events_dir)
    snapshots_dir = Path(args.snapshots_dir)
    base_out = Path(args.out)

    start = month_start_ts_utc(args.start_month)
    end_excl = next_month_start_ts_utc(args.end_month_inclusive)

    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    for p in platforms:
        run_for_platform(events_dir, snapshots_dir, p, start, end_excl, base_out / p)

    print("Done. Wrote per platform under:", base_out.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
