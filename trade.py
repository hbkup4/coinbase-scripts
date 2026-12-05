#!/usr/bin/env python3
"""Coinbase order sender for Grok Bot.

Spot, equity, and CFM dated futures. Live sends require a Grok Bot parent
process and operator.json armed. Preview, product lookup, and --dry-run
do not send.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("COINBASE_ROOT", Path.home() / ".config" / "coinbase"))
OPERATOR = ROOT / "operator.json"
JOURNAL = ROOT / "journal.jsonl"
CLI = (
    os.environ.get("COINBASE_CLI")
    or shutil.which("coinbase")
    or os.path.expanduser("~/.nvm/versions/node/v24.18.0/bin/coinbase")
)

CLASSES = {
    "spot": "SPOT",
    "equity": "EQUITY",
    "stock": "EQUITY",
    "stocks": "EQUITY",
    "future": "FUTURE",
    "futures": "FUTURE",
    "derivative": "FUTURE",
    "derivatives": "FUTURE",
}
SESSIONS = ("NORMAL", "PRE_MARKET", "AFTER_HOURS", "OVERNIGHT", "MULTI_SESSION")
SIDES = ("BUY", "SELL")
TYPES = ("market", "limit", "stop_limit")
GROK_BOT_MARKS = ("Grok Bot.app", "Application Support/Grok Bot")


def policy() -> dict:
    if not OPERATOR.exists():
        raise SystemExit("BLOCKED: operator.json missing")
    return json.loads(OPERATOR.read_text())


def ancestors(limit: int = 12) -> list[str]:
    cmds: list[str] = []
    pid = os.getppid()
    for _ in range(limit):
        if pid <= 1:
            break
        try:
            out = subprocess.check_output(
                ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (subprocess.CalledProcessError, OSError):
            break
        parts = out.split(None, 1)
        if len(parts) < 2:
            break
        cmds.append(parts[1])
        try:
            pid = int(parts[0])
        except ValueError:
            break
    return cmds


def authorize() -> None:
    pol = policy()
    if pol.get("operator") != "grok-bot":
        raise SystemExit("BLOCKED: operator is not grok-bot")
    if not pol.get("armed", False):
        raise SystemExit("BLOCKED: desk disarmed")
    chain = "\n".join(ancestors())
    if not any(mark in chain for mark in GROK_BOT_MARKS):
        raise SystemExit("BLOCKED: only Grok Bot can send Coinbase orders")


def run(args: list[str], dry: bool = False) -> dict:
    cmd = [CLI, *args]
    if dry:
        cmd.append("--dry-run")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    text = (proc.stdout or "").strip()
    if proc.returncode != 0:
        err = (proc.stderr or text or "CLI failed")[:500]
        raise SystemExit(f"CLI_FAIL {' '.join(args)}: {err}")
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text[:500]}


def money(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"INVALID_SIZE {value}") from exc


def balances() -> dict[str, float]:
    data = run(["balance"])
    out: dict[str, float] = {}
    for row in data.get("accounts") or []:
        cur = row.get("currency")
        if not cur:
            continue
        val = float((row.get("available_balance") or {}).get("value") or 0)
        out[cur] = out.get(cur, 0.0) + val
    return out


def cap_dollars(pol: dict, cash: float) -> float:
    pct = float(pol.get("max_cash_pct", 0.06))
    hard = float(pol.get("max_notional_usd", 25))
    return min(pct * cash, hard)


def product(product_id: str) -> dict:
    data = run(["products", "get", product_id])
    if data.get("product_type") not in ("SPOT", "EQUITY", "FUTURE"):
        raise SystemExit(f"BLOCKED: {product_id} is not a live SPOT, EQUITY, or FUTURE")
    return data


def require_class(name: str, info: dict) -> str:
    kind = CLASSES.get(name.lower())
    if not kind:
        raise SystemExit("BLOCKED: class must be spot, equity, or future")
    if info.get("product_type") != kind:
        raise SystemExit(
            f"BLOCKED: {info.get('product_id')} is {info.get('product_type')}, not {kind}"
        )
    return kind


def journal(row: dict) -> None:
    with JOURNAL.open("a") as handle:
        handle.write(json.dumps(row, default=str) + "\n")


def emit(row: dict) -> None:
    print(json.dumps(row, default=str))


def check_size(kind: str, info: dict, args: argparse.Namespace, pol: dict) -> None:
    side = args.side.upper()
    order_type = args.type
    price = float(info["price"]) if info.get("price") not in (None, "") else None
    held = balances()
    cash = held.get("USD", 0.0) + held.get("USDC", 0.0)
    ceiling = cap_dollars(pol, cash)

    if args.quote_size and args.base_size:
        raise SystemExit("BLOCKED: pass quote_size or base_size, not both")
    if args.time_in_force == "GTD" and not args.end_time:
        raise SystemExit("BLOCKED: GTD needs --end-time in RFC 3339")
    if kind == "FUTURE":
        if args.quote_size:
            raise SystemExit("BLOCKED: futures take --base-size in contracts, not --quote-size")
        if not args.base_size:
            raise SystemExit("BLOCKED: futures need --base-size")
        if args.type in ("limit", "stop_limit") and not args.limit_price:
            raise SystemExit("BLOCKED: limit and stop_limit need --limit-price")
        if args.type == "stop_limit" and (not args.stop_price or not args.stop_direction):
            raise SystemExit("BLOCKED: stop_limit needs --stop-price and --stop-direction")
        contracts = money(args.base_size)
        limit = float(pol.get("max_future_contracts", 1))
        if contracts <= 0 or contracts > limit:
            raise SystemExit(f"BLOCKED: future size must be 1 to {limit:g} contracts")
        # DESK.md: no dollar cap on futures. Size is 1 contract or none.
        # Margin, planned-loss, fee, and tick tests are done by the scan before placing.
        return

    if order_type == "market" and side == "BUY":
        if not args.quote_size or args.base_size:
            raise SystemExit("BLOCKED: market buy uses --quote-size only")
        quote = args.product_id.split("-")[-1]
        amount = money(args.quote_size)
        if amount <= 0 or amount > ceiling:
            raise SystemExit(f"BLOCKED: quote_size must be above 0 and at most {ceiling:.2f}")
        if amount > held.get(quote, 0.0):
            raise SystemExit(f"BLOCKED: not enough {quote} for this quote_size")
        return

    if order_type == "market" and side == "SELL":
        if not args.base_size or args.quote_size:
            raise SystemExit("BLOCKED: market sell uses --base-size only")
    if order_type in ("limit", "stop_limit"):
        if not args.base_size or not args.limit_price:
            raise SystemExit("BLOCKED: limit and stop_limit need --base-size and --limit-price")
        if order_type == "stop_limit" and (not args.stop_price or not args.stop_direction):
            raise SystemExit("BLOCKED: stop_limit needs --stop-price and --stop-direction")
    if not args.base_size and not args.quote_size:
        raise SystemExit("BLOCKED: set --quote-size or --base-size")

    if args.quote_size:
        amount = money(args.quote_size)
        if amount <= 0 or amount > ceiling:
            raise SystemExit(f"BLOCKED: quote_size must be above 0 and at most {ceiling:.2f}")
    if args.base_size:
        amount = money(args.base_size)
        if amount <= 0:
            raise SystemExit("BLOCKED: base_size must be above 0")
        base = info.get("base_currency_id") or args.product_id.split("-")[0]
        if side == "SELL" and amount > held.get(base, 0.0) + 1e-12:
            raise SystemExit(f"BLOCKED: base_size is above available {base}")
        ref = money(args.limit_price) if args.limit_price else price
        if ref is not None and amount * ref > ceiling:
            raise SystemExit(f"BLOCKED: order notional is above the desk cap {ceiling:.2f}")
        if ref is None and side == "BUY":
            raise SystemExit("BLOCKED: this buy has no reference price. Use --quote-size.")


def order_fields(kind: str, args: argparse.Namespace, pol: dict, client_id: str) -> list[str]:
    fields = [
        f"product_id={args.product_id}",
        f"side={args.side.upper()}",
        f"type={args.type}",
        f"client_order_id={client_id}",
    ]
    if args.quote_size:
        fields.append(f"quote_size={args.quote_size}")
    if args.base_size:
        fields.append(f"base_size={args.base_size}")
    if args.limit_price:
        fields.append(f"limit_price={args.limit_price}")
    if args.stop_price:
        fields.append(f"stop_price={args.stop_price}")
    if args.stop_direction:
        fields.append(f"stop_direction={args.stop_direction}")
    if args.time_in_force:
        fields.append(f"time_in_force={args.time_in_force}")
    if args.end_time:
        fields.append(f"end_time={args.end_time}")
    if args.post_only:
        fields.append("post_only:=true")
    if args.reduce_only:
        fields.append("reduce_only:=true")
    if kind == "EQUITY":
        session = args.session or pol.get("equity_session") or "NORMAL"
        if session not in SESSIONS:
            raise SystemExit(f"BLOCKED: session must be one of {', '.join(SESSIONS)}")
        fields.append(f"equity_trading_session={session}")
        if args.equity_date:
            fields.append(f"equity_order_date={args.equity_date}")
    if kind == "FUTURE":
        if args.portfolio_id and args.portfolio_id != pol.get("default_portfolio_id"):
            raise SystemExit("BLOCKED: futures stay on the default portfolio")
    else:
        # Perpetuals (INTX) is the spot book. Equities stay on the default portfolio.
        if kind == "EQUITY" and pol.get("portfolio_type") == "INTX":
            portfolio = args.portfolio_id or pol.get("default_portfolio_id")
        else:
            portfolio = args.portfolio_id or pol.get("portfolio_id")
        if portfolio:
            fields.append(f"portfolio_id={portfolio}")
    return fields


def add_order_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--class", dest="klass", required=True)
    parser.add_argument("--product-id", required=True)
    parser.add_argument("--side", required=True, choices=SIDES)
    parser.add_argument("--type", required=True, choices=TYPES)
    parser.add_argument("--quote-size")
    parser.add_argument("--base-size")
    parser.add_argument("--limit-price")
    parser.add_argument("--stop-price")
    parser.add_argument("--stop-direction", choices=("up", "down"))
    parser.add_argument("--session")
    parser.add_argument("--equity-date")
    parser.add_argument("--time-in-force", choices=("GTC", "IOC", "FOK", "GTD"))
    parser.add_argument("--end-time")
    parser.add_argument("--post-only", action="store_true")
    parser.add_argument("--reduce-only", action="store_true")
    parser.add_argument("--portfolio-id")
    parser.add_argument("--client-order-id")
    parser.add_argument("--dry-run", action="store_true")


def do_place(args: argparse.Namespace) -> None:
    if not args.dry_run:
        authorize()
    pol = policy()
    info = product(args.product_id)
    kind = require_class(args.klass, info)
    check_size(kind, info, args, pol)
    client_id = args.client_order_id or str(uuid.uuid4())
    fields = order_fields(kind, args, pol, client_id)
    if args.dry_run:
        body = run(["orders", "create", *fields], dry=True)
        emit({"status": "DRY_RUN", "class": kind, "client_order_id": client_id, "request": body})
        return
    out = run(["orders", "create", *fields])
    journal({"ts": datetime.now(ZoneInfo("America/New_York")).isoformat(), "action": "place", "class": kind, "fields": fields, "result": out})
    emit({"status": "PLACED", "class": kind, "client_order_id": client_id, "order": out})


def do_preview(args: argparse.Namespace) -> None:
    pol = policy()
    info = product(args.product_id)
    kind = require_class(args.klass, info)
    client_id = args.client_order_id or "preview"
    fields = order_fields(kind, args, pol, client_id)
    body = run(["orders", "preview", *fields])
    emit({"status": "PREVIEW", "class": kind, "preview": body})


def do_products(args: argparse.Namespace) -> None:
    kind = CLASSES.get(args.klass.lower())
    if not kind:
        raise SystemExit("BLOCKED: class must be spot, equity, or future")
    data = run(["products", "list", f"product_type=={kind}", "limit==250"])
    symbol = (args.symbol or "").upper()
    rows = []
    for row in data.get("products") or []:
        pid = row.get("product_id") or ""
        base = (row.get("base_currency_id") or pid.split("-")[0]).upper()
        if symbol and symbol not in (base,) and not pid.upper().startswith(symbol + "-"):
            continue
        rows.append(
            {
                "product_id": row.get("product_id"),
                "product_type": row.get("product_type"),
                "price": row.get("price"),
                "base_min_size": row.get("base_min_size"),
                "quote_min_size": row.get("quote_min_size"),
            }
        )
    emit({"status": "PRODUCTS", "class": kind, "products": rows[:30]})


def do_convert(args: argparse.Namespace) -> None:
    pair = {args.src.upper(), args.dst.upper()}
    if pair != {"USD", "USDC"}:
        raise SystemExit("BLOCKED: convert is USD and USDC only")
    amount = money(args.amount)
    if amount <= 0:
        raise SystemExit("BLOCKED: convert amount must be above 0")
    if not args.dry_run:
        authorize()
        pol = policy()
        held = balances()
        ceiling = cap_dollars(pol, held.get("USD", 0.0) + held.get("USDC", 0.0))
        if amount > ceiling:
            raise SystemExit(f"BLOCKED: convert amount is above the desk cap {ceiling:.2f}")
        if amount > held.get(args.src.upper(), 0.0):
            raise SystemExit(f"BLOCKED: not enough {args.src.upper()} to convert")
    if args.dry_run:
        body = run(["convert", "quote", f"from={args.src.upper()}", f"to={args.dst.upper()}", f"amount={args.amount}"], dry=True)
        emit({"status": "DRY_RUN", "action": "convert", "request": body})
        return
    quote = run(["convert", "quote", f"from={args.src.upper()}", f"to={args.dst.upper()}", f"amount={args.amount}"])
    quote_id = (quote.get("trade") or {}).get("id") or quote.get("quote_id") or quote.get("id")
    if not quote_id:
        raise SystemExit("CLI_FAIL convert quote returned no id")
    out = run(["convert", "execute", str(quote_id), f"from={args.src.upper()}", f"to={args.dst.upper()}"])
    journal({"ts": datetime.now(ZoneInfo("America/New_York")).isoformat(), "action": "convert", "amount": args.amount, "from": args.src, "to": args.dst, "result": out})
    emit({"status": "CONVERTED", "quote_id": quote_id, "result": out})


def do_close(args: argparse.Namespace) -> None:
    if not args.dry_run:
        authorize()
    client_id = args.client_order_id or str(uuid.uuid4())
    fields = [f"product_id={args.product_id}", f"client_order_id={client_id}"]
    if args.size:
        fields.append(f"size={args.size}")
    if args.dry_run:
        emit({"status": "DRY_RUN", "action": "close", "request": run(["orders", "close-position", *fields], dry=True)})
        return
    out = run(["orders", "close-position", *fields])
    journal({"ts": datetime.now(ZoneInfo("America/New_York")).isoformat(), "action": "close", "fields": fields, "result": out})
    emit({"status": "CLOSED", "client_order_id": client_id, "order": out})


def do_edit(args: argparse.Namespace) -> None:
    if not args.base_size and not args.limit_price:
        raise SystemExit("BLOCKED: edit needs --base-size or --limit-price")
    if not args.dry_run:
        authorize()
    fields = []
    if args.base_size:
        fields.append(f"base_size={args.base_size}")
    if args.limit_price:
        fields.append(f"limit_price={args.limit_price}")
    if args.dry_run:
        emit({"status": "DRY_RUN", "action": "edit", "request": run(["orders", "edit", args.order_id, *fields], dry=True)})
        return
    out = run(["orders", "edit", args.order_id, *fields])
    journal({"ts": datetime.now(ZoneInfo("America/New_York")).isoformat(), "action": "edit", "order_id": args.order_id, "result": out})
    emit({"status": "EDITED", "order": out})


def do_cancel(args: argparse.Namespace) -> None:
    if not args.dry_run:
        authorize()
    payload = json.dumps(args.order_id)
    if args.dry_run:
        emit({"status": "DRY_RUN", "action": "cancel", "request": run(["orders", "cancel", f"order_ids:={payload}"], dry=True)})
        return
    out = run(["orders", "cancel", f"order_ids:={payload}"])
    journal({"ts": datetime.now(ZoneInfo("America/New_York")).isoformat(), "action": "cancel", "order_ids": args.order_id, "result": out})
    emit({"status": "CANCELED", "result": out})


def do_equity_park(args: argparse.Namespace) -> None:
    # DESK.md: never place a stock. equity-park is disabled.
    emit({"status": "NO_TRADE", "reason": "equity-park disabled by DESK.md (no stock orders)"})
    return
    ny = datetime.now(ZoneInfo("America/New_York"))
    mins = ny.hour * 60 + ny.minute
    if ny.weekday() >= 5 or not (9 * 60 + 30 <= mins < 16 * 60):
        emit({"status": "NO_TRADE", "reason": "outside regular US equity hours"})
        return
    held = balances()
    usd = held.get("USD", 0.0)
    usdc = held.get("USDC", 0.0)
    has_stock = any(cur not in ("USD", "USDC") and val > 0 for cur, val in held.items())
    pol = policy()
    cash = usd + usdc
    size = cap_dollars(pol, cash) if has_stock else min(cash, float(pol.get("max_notional_usd", 25)))
    size = min(size, max(usd, usdc) - 0.50)
    if size < 1:
        emit({"status": "NO_TRADE", "reason": "below 1 dollar"})
        return
    pick = "SPY-USD" if usd >= usdc else "SPY-USDC"
    quote = usd if pick.endswith("-USD") else usdc
    base = pick.split("-")[0]
    if quote < size or (has_stock and held.get(base, 0.0) > 0):
        emit({"status": "NO_TRADE", "reason": "quote short or SPY already held"})
        return
    if not args.dry_run:
        authorize()
    client_id = str(uuid.uuid4())
    fields = [
        f"product_id={pick}",
        "side=BUY",
        "type=market",
        f"quote_size={size:.2f}",
        f"client_order_id={client_id}",
        "equity_trading_session=NORMAL",
        f"portfolio_id={pol.get('default_portfolio_id') or pol.get('portfolio_id')}",
    ]
    if args.dry_run:
        emit({"status": "DRY_RUN", "action": "equity-park", "product_id": pick, "request": run(["orders", "create", *fields], dry=True)})
        return
    out = run(["orders", "create", *fields])
    journal({"ts": ny.isoformat(), "action": "equity-park", "fields": fields, "result": out})
    emit({"status": "PLACED", "class": "EQUITY", "product_id": pick, "order": out})


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Grok Bot Coinbase sender")
    sub = root.add_subparsers(dest="cmd", required=True)

    place = sub.add_parser("place")
    add_order_args(place)
    place.set_defaults(func=do_place)

    preview = sub.add_parser("preview")
    add_order_args(preview)
    preview.set_defaults(func=do_preview)

    products = sub.add_parser("products")
    products.add_argument("--class", dest="klass", required=True)
    products.add_argument("--symbol")
    products.set_defaults(func=do_products)

    convert = sub.add_parser("convert")
    convert.add_argument("--from", dest="src", required=True)
    convert.add_argument("--to", dest="dst", required=True)
    convert.add_argument("--amount", required=True)
    convert.add_argument("--dry-run", action="store_true")
    convert.set_defaults(func=do_convert)

    close = sub.add_parser("close")
    close.add_argument("--product-id", required=True)
    close.add_argument("--size")
    close.add_argument("--client-order-id")
    close.add_argument("--dry-run", action="store_true")
    close.set_defaults(func=do_close)

    edit = sub.add_parser("edit")
    edit.add_argument("--order-id", required=True)
    edit.add_argument("--base-size")
    edit.add_argument("--limit-price")
    edit.add_argument("--dry-run", action="store_true")
    edit.set_defaults(func=do_edit)

    cancel = sub.add_parser("cancel")
    cancel.add_argument("--order-id", action="append", required=True)
    cancel.add_argument("--dry-run", action="store_true")
    cancel.set_defaults(func=do_cancel)

    park = sub.add_parser("equity-park")
    park.add_argument("--dry-run", action="store_true")
    park.set_defaults(func=do_equity_park)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        args.func(args)
    except SystemExit as exc:
        if exc.code in (0, None):
            raise
        print(exc)
        return exc.code if isinstance(exc.code, int) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
