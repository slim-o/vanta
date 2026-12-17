"""Analyze MT5 Trade History Report CSV exports (ReportHistory-*.csv).

These CSVs are typically produced by exporting an MT5 HTML report through Excel.
They contain multiple sections (Positions / Orders / Deals / Results).

This script focuses on execution quality for Strategy C style pending orders:
- Match entry deals (Direction=in) to their originating order ticket.
- Compute slippage in pips: requested order price vs deal fill price.
- Compute open->fill latency (seconds): deal_time - order_open_time.

Outputs
- Per-entry CSV
- Summary JSON (by account, symbol)

Usage
  py "helper scripts/analyze_mt5_report_history_csv.py" \
    --in "ReportHistory-26387265.xlsx - Sheet1.csv" "ReportHistory-37362764.xlsx - Sheet1.csv"

Stdlib only.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


SECTION_NAMES = {"Positions", "Orders", "Deals", "Results"}


def _pip_size(symbol: str) -> float:
    s = (symbol or "").strip().upper()
    return 0.01 if s.endswith("JPY") else 0.0001


def _parse_float(x: str) -> Optional[float]:
    t = (x or "").strip()
    if not t:
        return None
    # MT5 exports often use spaces as thousands separators.
    t = t.replace(" ", "")
    try:
        return float(t)
    except ValueError:
        return None


def _parse_time(x: str) -> Optional[dt.datetime]:
    t = (x or "").strip()
    if not t:
        return None
    try:
        return dt.datetime.strptime(t, "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None


def adverse_slippage_pips(*, symbol: str, order_type: str, requested: float, filled: float) -> float:
    pip = _pip_size(symbol)
    ot = (order_type or "").lower().strip()
    if ot.startswith("buy"):
        return (filled - requested) / pip
    if ot.startswith("sell"):
        return (requested - filled) / pip
    return abs(filled - requested) / pip


def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(float(x) for x in values)
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * (p / 100.0)
    f = int(k)
    c = min(len(xs) - 1, f + 1)
    if f == c:
        return xs[f]
    d0 = xs[f] * (c - k)
    d1 = xs[c] * (k - f)
    return float(d0 + d1)


@dataclass
class OrderRow:
    open_time: Optional[dt.datetime]
    order_id: str
    symbol: str
    order_type: str
    volume: str
    price: Optional[float]
    sl: Optional[float]
    tp: Optional[float]
    done_time: Optional[dt.datetime]
    state: str
    comment: str


@dataclass
class DealRow:
    time: Optional[dt.datetime]
    deal_id: str
    symbol: str
    deal_type: str
    direction: str
    volume: str
    price: Optional[float]
    order_id: str
    profit: Optional[float]
    balance: Optional[float]
    comment: str


def read_csv_rows(path: Path) -> List[List[str]]:
    rows: List[List[str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            rows.append([c.strip() for c in row])
    return rows


def extract_account_meta(rows: List[List[str]]) -> Tuple[str, str]:
    account_id = ""
    account_desc = ""
    for row in rows[:50]:
        if not row:
            continue
        if row[0].startswith("Account:"):
            # Example: Account:,,,"26387265 (GBP, VantageMarkets-Demo, demo, Hedge)"
            joined = " ".join([c for c in row if c])
            m = re.search(r"(\d+)", joined)
            if m:
                account_id = m.group(1)
            account_desc = joined.replace("Account:", "").strip().strip('"')
            break
    if not account_id:
        # fallback: try parse filename
        m = re.search(r"(\d+)", str(path))
        if m:
            account_id = m.group(1)
    return account_id, account_desc


def section_slice(rows: List[List[str]], section: str) -> List[List[str]]:
    start = -1
    for i, row in enumerate(rows):
        if row and row[0] == section:
            start = i
            break
    if start < 0:
        return []

    # section header row is next non-empty row
    j = start + 1
    while j < len(rows) and (not rows[j] or all(not c for c in rows[j])):
        j += 1

    # data rows start after header
    k = j + 1

    out: List[List[str]] = []
    while k < len(rows):
        row = rows[k]
        first = row[0] if row else ""
        if first in SECTION_NAMES and first != section:
            break
        if first == "":
            # allow empty lines inside but stop on long empties
            # (simple heuristic)
            if out and all(not c for c in row):
                # might be spacing row; keep going
                k += 1
                continue
        # skip fully empty rows
        if not row or all(not c for c in row):
            k += 1
            continue
        out.append(row)
        k += 1
    return out


def parse_orders(rows: List[List[str]]) -> List[OrderRow]:
    data = section_slice(rows, "Orders")
    out: List[OrderRow] = []

    for r in data:
        if len(r) < 10:
            continue
        open_time = _parse_time(r[0])
        order_id = r[1]
        symbol = r[2]
        order_type = r[3]
        volume = r[4]
        price = _parse_float(r[5])
        sl = _parse_float(r[6])
        tp = _parse_float(r[7])
        done_time = _parse_time(r[8])
        state = r[9]
        # comment tends to be in col 11, but just take the last non-empty cell.
        comment = ""
        for cell in reversed(r):
            if cell:
                comment = cell
                break

        out.append(
            OrderRow(
                open_time=open_time,
                order_id=order_id,
                symbol=symbol,
                order_type=order_type,
                volume=volume,
                price=price,
                sl=sl,
                tp=tp,
                done_time=done_time,
                state=state,
                comment=comment,
            )
        )

    return out


def parse_deals(rows: List[List[str]]) -> List[DealRow]:
    data = section_slice(rows, "Deals")
    out: List[DealRow] = []

    for r in data:
        # Deals header:
        # Time,Deal,Symbol,Type,Direction,Volume,Price,Order,Commission,Fee,Swap,Profit,Balance,Comment
        if len(r) < 9:
            continue
        time_ = _parse_time(r[0])
        deal_id = r[1]
        symbol = r[2]
        deal_type = r[3]
        direction = r[4]
        volume = r[5] if len(r) > 5 else ""
        price = _parse_float(r[6]) if len(r) > 6 else None
        order_id = r[7] if len(r) > 7 else ""
        profit = _parse_float(r[11]) if len(r) > 11 else None
        balance = _parse_float(r[12]) if len(r) > 12 else None
        comment = r[13] if len(r) > 13 else (r[-1] if r else "")

        out.append(
            DealRow(
                time=time_,
                deal_id=deal_id,
                symbol=symbol,
                deal_type=deal_type,
                direction=direction,
                volume=volume,
                price=price,
                order_id=order_id,
                profit=profit,
                balance=balance,
                comment=comment,
            )
        )

    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Analyze MT5 ReportHistory CSV exports for entry slippage.")
    ap.add_argument("--in", dest="inputs", nargs="+", required=True)
    ap.add_argument("--out-csv", default="data/processed/research/execution_quality/mt5_entry_slippage_from_csv.csv")
    ap.add_argument(
        "--out-summary",
        default="data/processed/research/execution_quality/mt5_entry_slippage_from_csv_summary.json",
    )
    args = ap.parse_args()

    out_rows: List[Dict[str, object]] = []

    for in_path in args.inputs:
        path = Path(in_path)
        rows = read_csv_rows(path)
        account_id, account_desc = extract_account_meta(rows)

        orders = parse_orders(rows)
        deals = parse_deals(rows)

        order_by_id: Dict[str, OrderRow] = {o.order_id: o for o in orders}

        for d in deals:
            if (d.direction or "").lower() != "in":
                continue
            if not d.order_id or d.order_id not in order_by_id:
                continue
            o = order_by_id[d.order_id]
            if o.price is None or d.price is None:
                continue

            adverse = adverse_slippage_pips(
                symbol=o.symbol,
                order_type=o.order_type,
                requested=o.price,
                filled=d.price,
            )
            signed = (d.price - o.price) / _pip_size(o.symbol)

            latency_s = None
            if o.open_time and d.time:
                latency_s = (d.time - o.open_time).total_seconds()

            out_rows.append(
                {
                    "account_id": account_id,
                    "account_desc": account_desc,
                    "order_id": o.order_id,
                    "order_type": o.order_type,
                    "symbol": o.symbol,
                    "order_open_time": o.open_time.isoformat(sep=" ") if o.open_time else "",
                    "deal_time": d.time.isoformat(sep=" ") if d.time else "",
                    "requested_price": o.price,
                    "filled_price": d.price,
                    "signed_slippage_pips": signed,
                    "adverse_slippage_pips": adverse,
                    "open_to_fill_s": latency_s,
                    "state": o.state,
                    "comment": o.comment,
                    "deal_id": d.deal_id,
                }
            )

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "account_id",
        "account_desc",
        "symbol",
        "order_id",
        "deal_id",
        "order_type",
        "order_open_time",
        "deal_time",
        "requested_price",
        "filled_price",
        "signed_slippage_pips",
        "adverse_slippage_pips",
        "open_to_fill_s",
        "state",
        "comment",
    ]

    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in out_rows:
            w.writerow(r)

    by_acct_sym: Dict[Tuple[str, str], List[float]] = {}
    by_sym: Dict[str, List[float]] = {}
    by_acct: Dict[str, List[float]] = {}
    for r in out_rows:
        acct = str(r["account_id"])
        sym = str(r["symbol"])
        v = float(r["adverse_slippage_pips"])
        by_acct_sym.setdefault((acct, sym), []).append(v)
        by_sym.setdefault(sym, []).append(v)
        by_acct.setdefault(acct, []).append(v)

    def stats(vals: List[float]) -> Dict[str, object]:
        adverse = [v for v in vals if v > 0]
        return {
            "count": len(vals),
            "adverse_count": len(adverse),
            "adverse_pct": (len(adverse) / len(vals)) if vals else 0.0,
            "mean": mean(vals) if vals else 0.0,
            "median": median(vals) if vals else 0.0,
            "p75": percentile(vals, 75),
            "p90": percentile(vals, 90),
            "p95": percentile(vals, 95),
            "max": max(vals) if vals else 0.0,
        }

    summary = {
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "inputs": [str(x) for x in args.inputs],
        "out_csv": str(out_csv),
        "rows": len(out_rows),
        "by_account": {acct: stats(vals) for acct, vals in sorted(by_acct.items())},
        "by_symbol": {sym: stats(vals) for sym, vals in sorted(by_sym.items())},
        "by_account_symbol": {
            f"{acct}:{sym}": stats(vals) for (acct, sym), vals in sorted(by_acct_sym.items())
        },
    }

    out_sum = Path(args.out_summary)
    out_sum.parent.mkdir(parents=True, exist_ok=True)
    out_sum.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"Wrote: {out_csv}")
    print(f"Wrote: {out_sum}")
    print(f"Rows: {len(out_rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
