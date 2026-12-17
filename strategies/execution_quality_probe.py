"""Execution quality probe for MT5 (spread/slippage/latency).

This is a *live* tool meant to help compare execution across accounts.

It can:
- log spread at placement time
- (optionally) place a straddle (buy-stop + sell-stop)
- wait for one side to fill
- cancel the opposing pending order
- optionally close the opened position after a short hold

Outputs a JSONL log (one JSON object per line) so you can diff runs.

Safety:
- defaults to DRY RUN unless `--arm` is set
- prefer demo accounts first
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import MetaTrader5 as mt5

from mt5_helper.dotenv import load_dotenv
from mt5_helper.general_functions import (
    calc_lot_from_risk,
    cancel_orders_by_magic,
    close_positions_by_magic,
    ensure_symbol,
    get_bid_ask,
    pip_size,
    retryable_initialize,
    round_price,
    sanitize_mt5_comment,
)


@dataclass
class TickSnapshot:
    ts_utc: str
    bid: float
    ask: float
    spread_pips: float


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt_obj: Optional[datetime]) -> str:
    if not dt_obj:
        return ""
    return dt_obj.astimezone(timezone.utc).isoformat()


def _tick_snapshot(symbol: str) -> TickSnapshot:
    bid, ask = get_bid_ask(symbol)
    spread = (ask - bid) / pip_size(symbol)
    return TickSnapshot(ts_utc=_iso(_utc_now()), bid=float(bid), ask=float(ask), spread_pips=float(spread))


def _append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _history_deal_for_order(*, order_ticket: int, since_utc: datetime, until_utc: datetime) -> Optional[Any]:
    deals = mt5.history_deals_get(since_utc, until_utc)
    if deals is None:
        return None
    for d in deals:
        if int(getattr(d, "order", 0) or 0) == int(order_ticket):
            return d
    return None

def _place_pending(
    *,
    symbol: str,
    order_type: int,
    volume: float,
    price: float,
    sl: float,
    tp: float,
    deviation: int,
    magic: int,
    comment: str,
) -> Tuple[int, Dict[str, Any]]:
    req: Dict[str, Any] = {
        "action": mt5.TRADE_ACTION_PENDING,
        "symbol": symbol,
        "volume": float(volume),
        "type": int(order_type),
        "price": float(price),
        "sl": float(sl),
        "tp": float(tp),
        "deviation": int(deviation),
        "magic": int(magic),
        "comment": sanitize_mt5_comment(comment),
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_RETURN,
    }
    res = mt5.order_send(req)
    if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
        raise RuntimeError(f"order_send failed: {res} / {mt5.last_error()}")
    return int(res.order), {"req": req, "retcode": int(res.retcode), "comment": req["comment"]}


def main() -> int:
    ap = argparse.ArgumentParser(description="MT5 execution-quality probe")
    ap.add_argument("--symbols", nargs="+", required=True)
    ap.add_argument("--risk-pct", type=float, default=0.25)
    ap.add_argument("--risk-base", choices=["balance", "equity"], default="balance")
    ap.add_argument("--distance-pips", type=float, default=5.0)
    ap.add_argument("--sl-pips", type=float, default=20.0)
    ap.add_argument("--tp-pips", type=float, default=20.0)
    ap.add_argument("--magic", type=int, default=7099002)
    ap.add_argument("--deviation", type=int, default=50)
    ap.add_argument("--poll-seconds", type=float, default=0.5)
    ap.add_argument("--timeout-seconds", type=float, default=120.0)
    ap.add_argument("--close-after-seconds", type=float, default=0.0)
    ap.add_argument("--arm", action="store_true")
    ap.add_argument("--label", default="probe")
    ap.add_argument("--log-path", default="")
    args = ap.parse_args()

    loaded = load_dotenv()
    if loaded:
        print(f"Loaded .env: {loaded}")

    terminal_path = os.environ.get("MT5_TERMINAL_PATH", "").strip()
    if not terminal_path:
        raise SystemExit("Set MT5_TERMINAL_PATH (and MT5_LOGIN/MT5_PASSWORD/MT5_SERVER).")

    retryable_initialize(max_retries=5, delay_seconds=1, terminal_path=terminal_path)
    acc = mt5.account_info()
    if acc is None:
        raise SystemExit(f"No account info: {mt5.last_error()}")

    run_id = uuid.uuid4().hex[:10]
    started = _utc_now()
    if args.log_path.strip():
        out_path = Path(args.log_path.strip())
    else:
        stamp = started.strftime("%Y%m%dT%H%M%SZ")
        out_path = Path(f"data/processed/research/execution_quality/probe_{stamp}_{run_id}.jsonl")

    def log(obj: Dict[str, Any]) -> None:
        _append_jsonl(out_path, {**obj, "run_id": run_id, "label": str(args.label)})

    log(
        {
            "type": "run_start",
            "ts_utc": _iso(started),
            "account_login": int(getattr(acc, "login", 0) or 0),
            "account_currency": str(getattr(acc, "currency", "")),
            "arm": bool(args.arm),
            "symbols": [s.upper() for s in args.symbols],
            "risk_pct": float(args.risk_pct),
            "risk_base": str(args.risk_base),
            "distance_pips": float(args.distance_pips),
            "sl_pips": float(args.sl_pips),
            "tp_pips": float(args.tp_pips),
            "magic": int(args.magic),
        }
    )

    for symbol_raw in args.symbols:
        symbol = symbol_raw.strip().upper()
        if not symbol:
            continue

        ensure_symbol(symbol)
        tick0 = _tick_snapshot(symbol)
        lot = calc_lot_from_risk(
            symbol=symbol,
            risk_pct=float(args.risk_pct),
            sl_pips=float(args.sl_pips),
            use_equity=(args.risk_base == "equity"),
        )

        pip = pip_size(symbol)
        buy_price = round_price(symbol, tick0.ask + float(args.distance_pips) * pip)
        sell_price = round_price(symbol, tick0.bid - float(args.distance_pips) * pip)

        buy_sl = round_price(symbol, buy_price - float(args.sl_pips) * pip)
        buy_tp = round_price(symbol, buy_price + float(args.tp_pips) * pip)
        sell_sl = round_price(symbol, sell_price + float(args.sl_pips) * pip)
        sell_tp = round_price(symbol, sell_price - float(args.tp_pips) * pip)

        comment = f"VANTA_EQ_{run_id}_{symbol}"
        log(
            {
                "type": "symbol_plan",
                "ts_utc": _iso(_utc_now()),
                "symbol": symbol,
                "lot": lot,
                "tick": asdict(tick0),
                "buy": {"price": buy_price, "sl": buy_sl, "tp": buy_tp},
                "sell": {"price": sell_price, "sl": sell_sl, "tp": sell_tp},
            }
        )

        if not args.arm:
            print(f"{symbol}: DRY RUN (pass --arm to place orders)")
            continue

        cancel_orders_by_magic(magic=int(args.magic), symbol=symbol)
        close_positions_by_magic(magic=int(args.magic), symbol=symbol)

        placed_at = _utc_now()
        buy_ticket, buy_meta = _place_pending(
            symbol=symbol,
            order_type=mt5.ORDER_TYPE_BUY_STOP,
            volume=lot,
            price=buy_price,
            sl=buy_sl,
            tp=buy_tp,
            deviation=int(args.deviation),
            magic=int(args.magic),
            comment=comment,
        )
        sell_ticket, sell_meta = _place_pending(
            symbol=symbol,
            order_type=mt5.ORDER_TYPE_SELL_STOP,
            volume=lot,
            price=sell_price,
            sl=sell_sl,
            tp=sell_tp,
            deviation=int(args.deviation),
            magic=int(args.magic),
            comment=comment,
        )

        log(
            {
                "type": "orders_placed",
                "ts_utc": _iso(_utc_now()),
                "symbol": symbol,
                "placed_at_utc": _iso(placed_at),
                "buy_ticket": buy_ticket,
                "sell_ticket": sell_ticket,
                "buy_meta": buy_meta,
                "sell_meta": sell_meta,
            }
        )

        deadline = time.time() + float(args.timeout_seconds)
        filled_side: Optional[str] = None

        while time.time() < deadline:
            positions = mt5.positions_get(symbol=symbol)
            if positions:
                for p in positions:
                    if int(getattr(p, "magic", 0) or 0) != int(args.magic):
                        continue
                    filled_side = "buy" if int(getattr(p, "type", 0)) == mt5.POSITION_TYPE_BUY else "sell"
                    break
            if filled_side:
                break
            time.sleep(float(args.poll_seconds))

        if not filled_side:
            cancelled = cancel_orders_by_magic(magic=int(args.magic), symbol=symbol)
            log(
                {
                    "type": "timeout_cancel",
                    "ts_utc": _iso(_utc_now()),
                    "symbol": symbol,
                    "timeout_seconds": float(args.timeout_seconds),
                    "cancelled_orders": int(cancelled),
                }
            )
            continue

        cancelled = cancel_orders_by_magic(magic=int(args.magic), symbol=symbol)
        log(
            {
                "type": "filled",
                "ts_utc": _iso(_utc_now()),
                "symbol": symbol,
                "filled_side": filled_side,
                "cancelled_orders": int(cancelled),
            }
        )

        order_ticket = buy_ticket if filled_side == "buy" else sell_ticket
        req_price = buy_price if filled_side == "buy" else sell_price

        time.sleep(1.0)
        deal = _history_deal_for_order(order_ticket=order_ticket, since_utc=placed_at, until_utc=_utc_now())
        if deal is not None:
            fill_price = float(getattr(deal, "price", 0.0) or 0.0)
            slippage_pips = (
                (fill_price - req_price) / pip if filled_side == "buy" else (req_price - fill_price) / pip
            )
            log(
                {
                    "type": "deal",
                    "ts_utc": _iso(_utc_now()),
                    "symbol": symbol,
                    "order_ticket": int(order_ticket),
                    "deal_id": int(getattr(deal, "ticket", 0) or 0),
                    "req_price": float(req_price),
                    "fill_price": float(fill_price),
                    "slippage_pips": float(slippage_pips),
                    "deal_time": str(getattr(deal, "time", "")),
                    "deal_comment": str(getattr(deal, "comment", "")),
                }
            )

        if float(args.close_after_seconds) > 0:
            time.sleep(float(args.close_after_seconds))
            closed = close_positions_by_magic(magic=int(args.magic), symbol=symbol)
            log(
                {
                    "type": "close_after",
                    "ts_utc": _iso(_utc_now()),
                    "symbol": symbol,
                    "closed_positions": int(closed),
                }
            )

    log({"type": "run_end", "ts_utc": _iso(_utc_now())})
    print(f"Wrote log: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
