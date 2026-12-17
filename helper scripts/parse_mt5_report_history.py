"""Parse MT5 Trade History Report HTML (ReportHistory-*.html).

Goal
- Extract Orders + Deals tables
- Match entry deals (Entry=in) to their originating pending order ticket
- Compute requested vs filled price slippage (pips)

This is intentionally stdlib-only (+ numpy optional for percentiles) because the
repo requirements are minimal.

Outputs
- Per-entry CSV: requested price vs fill price slippage
- Summary JSON with breakdowns by account + symbol

Usage
  py "helper scripts/parse_mt5_report_history.py" --in ReportHistory-26387265.html ReportHistory-37362764.html

Notes
- MT5 stop orders can legitimately fill beyond the requested trigger price.
  This script measures it; interpretation is up to analysis.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_TH_RE = re.compile(r"<th[^>]*>(.*?)</th>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(s: str) -> str:
    s2 = _TAG_RE.sub("", s)
    return html.unescape(s2).replace("\xa0", " ").strip()


def _pip_size(symbol: str) -> float:
    s = (symbol or "").strip().upper()
    return 0.01 if s.endswith("JPY") else 0.0001


def _parse_float(x: str) -> Optional[float]:
    t = (x or "").strip().replace(" ", "")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _parse_time(x: str) -> Optional[dt.datetime]:
    # MT5 report: YYYY.MM.DD HH:MM:SS
    t = (x or "").strip()
    if not t:
        return None
    try:
        return dt.datetime.strptime(t, "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None


def _section_rows(html_text: str, section_name: str, next_section: Optional[str]) -> List[str]:
    # Capture from <b>SECTION</b> header to before next header.
    start = html_text.lower().find(f"<b>{section_name.lower()}</b>")
    if start < 0:
        return []
    end = len(html_text)
    if next_section:
        nxt = html_text.lower().find(f"<b>{next_section.lower()}</b>", start + 1)
        if nxt > 0:
            end = nxt
    block = html_text[start:end]
    return [m.group(1) for m in _TR_RE.finditer(block)]


def _extract_account_id(html_text: str) -> str:
    # Prefer <title> "<acct>: ... - Trade History Report"
    m = re.search(r"<title>\s*(\d+)\s*:", html_text, re.IGNORECASE)
    if m:
        return m.group(1)
    # Fallback: Account row
    m = re.search(r"Account:</th>\s*<th[^>]*><b>(\d+)", html_text, re.IGNORECASE)
    if m:
        return m.group(1)
    return ""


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
    side: str
    entry: str
    volume: str
    price: Optional[float]
    order_id: str
    profit: Optional[float]
    comment: str


def parse_orders(html_text: str) -> List[OrderRow]:
    trs = _section_rows(html_text, "Orders", "Deals")
    out: List[OrderRow] = []

    for tr in trs:
        tds = [_strip_tags(x) for x in _TD_RE.findall(tr)]
        if not tds:
            continue
        # Skip header rows
        if tds[0].lower() in ("open time",):
            continue

        # Orders table columns (based on report):
        # 0 Open Time, 1 Order, 2 Symbol, 3 Type, 4 Volume, 5 Price, 6 S/L, 7 T/P,
        # 8 Time, 9-10 State (colspan=2), 11-13 Comment (colspan=3)
        if len(tds) < 10:
            continue

        open_time = _parse_time(tds[0])
        order_id = tds[1]
        symbol = tds[2]
        order_type = tds[3]
        volume = tds[4]
        price = _parse_float(tds[5])
        sl = _parse_float(tds[6])
        tp = _parse_float(tds[7])
        done_time = _parse_time(tds[8])
        # Depending on how colspan expands, state might be at 9 or 10
        state = tds[9]
        comment = tds[-1] if tds else ""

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


def parse_deals(html_text: str) -> List[DealRow]:
    trs = _section_rows(html_text, "Deals", "Results")
    out: List[DealRow] = []

    for tr in trs:
        tds = [_strip_tags(x) for x in _TD_RE.findall(tr)]
        if not tds:
            continue
        if tds[0].lower() in ("time",):
            continue

        # Deals table columns (observed):
        # 0 Time, 1 Deal, 2 Symbol, 3 Type (buy/sell), 4 Entry (in/out), 5 Volume,
        # 6 Price, 7 Order, ... Profit, Balance, Comment.
        if len(tds) < 10:
            continue

        time_ = _parse_time(tds[0])
        deal_id = tds[1]
        symbol = tds[2]
        side = tds[3]
        entry = tds[4]
        volume = tds[5]
        price = _parse_float(tds[6])
        order_id = tds[7]

        # Profit is typically near end; try best-effort.
        profit = None
        # find the first numeric that looks like profit among last 6 fields
        for cand in reversed(tds[-8:]):
            pf = _parse_float(cand)
            if pf is not None:
                profit = pf
                break

        comment = tds[-1]

        out.append(
            DealRow(
                time=time_,
                deal_id=deal_id,
                symbol=symbol,
                side=side,
                entry=entry,
                volume=volume,
                price=price,
                order_id=order_id,
                profit=profit,
                comment=comment,
            )
        )

    return out


def adverse_slippage_pips(*, symbol: str, order_type: str, requested: float, filled: float) -> float:
    pip = _pip_size(symbol)
    ot = (order_type or "").lower()

    # Treat anything starting with 'buy' as buy-side adverse when fill > requested.
    if ot.startswith("buy"):
        return (filled - requested) / pip
    # Sell-side adverse when fill < requested.
    if ot.startswith("sell"):
        return (requested - filled) / pip
    # fallback: use deal direction-less adverse as abs
    return abs(filled - requested) / pip


def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    try:
        import numpy as np  # type: ignore

        return float(np.percentile(np.array(values, dtype=float), p))
    except Exception:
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


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse MT5 ReportHistory HTML and compute entry slippage.")
    ap.add_argument("--in", dest="inputs", nargs="+", required=True, help="Input ReportHistory-*.html files")
    ap.add_argument("--out-csv", default="data/processed/research/execution_quality/mt5_entry_slippage.csv")
    ap.add_argument("--out-summary", default="data/processed/research/execution_quality/mt5_entry_slippage_summary.json")
    args = ap.parse_args()

    out_rows: List[Dict[str, object]] = []

    for in_path in args.inputs:
        path = Path(in_path)
        text = path.read_text(encoding="utf-8", errors="replace")
        account_id = _extract_account_id(text) or path.stem

        orders = parse_orders(text)
        deals = parse_deals(text)

        order_by_id: Dict[str, OrderRow] = {o.order_id: o for o in orders}

        for d in deals:
            if (d.entry or "").lower() != "in":
                continue
            if d.order_id not in order_by_id:
                continue

            o = order_by_id[d.order_id]
            if o.price is None or d.price is None:
                continue

            slp = adverse_slippage_pips(symbol=o.symbol, order_type=o.order_type, requested=o.price, filled=d.price)
            signed = (d.price - o.price) / _pip_size(o.symbol)

            out_rows.append(
                {
                    "account_id": account_id,
                    "order_id": o.order_id,
                    "deal_id": d.deal_id,
                    "symbol": o.symbol,
                    "order_type": o.order_type,
                    "order_open_time": o.open_time.isoformat(sep=" ") if o.open_time else "",
                    "order_done_time": o.done_time.isoformat(sep=" ") if o.done_time else "",
                    "deal_time": d.time.isoformat(sep=" ") if d.time else "",
                    "requested_price": o.price,
                    "filled_price": d.price,
                    "signed_slippage_pips": signed,
                    "adverse_slippage_pips": slp,
                    "state": o.state,
                    "comment": o.comment,
                }
            )

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "account_id",
        "symbol",
        "order_id",
        "deal_id",
        "order_type",
        "order_open_time",
        "order_done_time",
        "deal_time",
        "requested_price",
        "filled_price",
        "signed_slippage_pips",
        "adverse_slippage_pips",
        "state",
        "comment",
    ]

    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in out_rows:
            w.writerow(r)

    # Summary breakdown
    by_acct_sym: Dict[Tuple[str, str], List[float]] = {}
    by_sym: Dict[str, List[float]] = {}
    for r in out_rows:
        acct = str(r["account_id"])
        sym = str(r["symbol"])
        v = float(r["adverse_slippage_pips"])
        by_acct_sym.setdefault((acct, sym), []).append(v)
        by_sym.setdefault(sym, []).append(v)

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
        "generated": dt.datetime.utcnow().isoformat() + "Z",
        "inputs": [str(x) for x in args.inputs],
        "out_csv": str(out_csv),
        "rows": len(out_rows),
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
