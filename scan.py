#!/usr/bin/env python3
"""Read-only Coinbase futures scan.

Writes a draft ticket. Does not preview, place, cancel, convert, or transfer.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("COINBASE_ROOT", Path.home() / ".config" / "coinbase"))
OPERATOR = ROOT / "operator.json"
INBOX = ROOT / "inbox"
ET = ZoneInfo("America/New_York")
CLI = (
    os.environ.get("COINBASE_CLI")
    or shutil.which("coinbase")
    or os.path.expanduser("~/.nvm/versions/node/v24.18.0/bin/coinbase")
)

KEY_FILE = Path.home() / ".config/coinbase/cdp-api-key.json"
CASH_PCT = 0.06
VOLUME_MIN = 500
EXPIRY_DAYS = 7
BUFFER = 10.0
NET_GOAL = 200.0


def run(args: list[str]) -> dict:
    proc = subprocess.run([CLI, *args], capture_output=True, text=True)
    text = (proc.stdout or "").strip()
    if proc.returncode != 0:
        err = (proc.stderr or text or "CLI failed")[:400]
        raise SystemExit(f"CLI_FAIL {' '.join(args[:3])}: {err}")
    if not text:
        return {}
    return json.loads(text)


def fnum(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def money(value: float) -> str:
    return f"${value:,.2f}"


def products() -> list[dict]:
    """The CLI drops margin and contract size. Read the same brokerage list the CLI uses."""
    script = r"""
const crypto = require('crypto');
const fs = require('fs');
const key = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
function b64url(buf) {
  return Buffer.from(buf).toString('base64').replace(/=/g, '').replace(/\+/g, '-').replace(/\//g, '_');
}
function jwt(method, host, path) {
  const now = Math.floor(Date.now() / 1000);
  const header = {alg: 'EdDSA', typ: 'JWT', kid: key.id, nonce: crypto.randomBytes(16).toString('hex')};
  const payload = {sub: key.id, iss: 'cdp', nbf: now, iat: now, exp: now + 120, uris: [`${method} ${host}${path}`]};
  const body = b64url(JSON.stringify(header)) + '.' + b64url(JSON.stringify(payload));
  const seed = Buffer.from(key.privateKey, 'base64').subarray(0, 32);
  const pkcs8 = Buffer.concat([Buffer.from('302e020100300506032b657004220420', 'hex'), seed]);
  const sig = crypto.sign(null, Buffer.from(body), {key: pkcs8, format: 'der', type: 'pkcs8'});
  return body + '.' + b64url(sig);
}
(async () => {
  const host = 'api.coinbase.com';
  const path = '/api/v3/brokerage/products';
  const rows = [];
  let cursor = '';
  for (let page = 0; page < 5; page++) {
    const qs = new URLSearchParams({product_type: 'FUTURE', limit: '250'});
    if (cursor) qs.set('cursor', cursor);
    const res = await fetch('https://' + host + path + '?' + qs.toString(), {
      headers: {Authorization: 'Bearer ' + jwt('GET', host, path)},
    });
    if (!res.ok) {
      console.error('products HTTP ' + res.status);
      process.exit(1);
    }
    const data = await res.json();
    rows.push(...(data.products || []));
    if (!data.has_next || !data.cursor) break;
    cursor = data.cursor;
  }
  process.stdout.write(JSON.stringify(rows));
})().catch((err) => {
  console.error(err.message || String(err));
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", script, str(KEY_FILE)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "product fetch failed")[:400]
        raise SystemExit(f"CLI_FAIL products: {err}")
    return json.loads(proc.stdout)


def cash_and_book(portfolio_id: str) -> tuple[float, list[str], list[str]]:
    bal = run(["balance", f"portfolio_id=={portfolio_id}"])
    cash = 0.0
    for row in bal.get("accounts") or []:
        cur = row.get("currency")
        if cur in ("USD", "USDC"):
            cash += fnum((row.get("available_balance") or {}).get("value"))
    orders = run(["orders", "list", "status==OPEN", "product_type==FUTURE", "limit==50"])
    open_ids = [row.get("product_id") or "" for row in orders.get("orders") or []]
    book = run(["portfolios", "get", portfolio_id])
    held = []
    for row in book.get("futures_positions") or []:
        if fnum(row.get("amount")) != 0:
            held.append(row.get("product_id") or "")
    return cash, [pid for pid in open_ids if pid], [pid for pid in held if pid]


def score_row(row: dict, now: datetime) -> dict | None:
    pid = row.get("product_id") or ""
    prefix = pid.split("-")[0]
    details = row.get("future_product_details") or {}
    if not details.get("non_crypto"):
        return None
    price = row.get("price")
    if price in (None, ""):
        return None
    px = fnum(price)
    if px <= 0:
        return None
    size = fnum(details.get("contract_size"))
    if size <= 0:
        return None
    expiry = parse_time(details.get("contract_expiry"))
    days = (expiry - now).total_seconds() / 86400 if expiry else -1
    notional = px * size
    change = fnum(row.get("price_percentage_change_24h"))
    side = "SHORT" if change < 0 else "LONG"
    rates = details.get("overnight_margin_rate") or {}
    long_rate = fnum(rates.get("long_margin_rate"))
    short_rate = fnum(rates.get("short_margin_rate"))
    rate = short_rate if side == "SHORT" and short_rate > 0 else long_rate
    margin = notional * rate
    tick = fnum(row.get("quote_increment")) * size
    rt = 0.002 * notional + 0.20
    session = row.get("fcm_trading_session_details") or {}
    return {
        "product_id": pid,
        "prefix": prefix,
        "name": details.get("display_name") or details.get("contract_display_name") or prefix,
        "price": px,
        "change": change,
        "side": side,
        "size": size,
        "notional": notional,
        "margin": margin,
        "volume": fnum(row.get("volume_24h")),
        "days": days,
        "expiry": expiry,
        "tick": tick,
        "rt": rt,
        "funding": details.get("funding_rate"),
        "session_open": bool(session.get("is_session_open")),
        "close_time": parse_time(session.get("close_time")),
    }


def pick_fronts(rows: list[dict], now: datetime) -> list[dict]:
    chosen: dict[str, dict] = {}
    for row in rows:
        item = score_row(row, now)
        if item is None or item["days"] <= EXPIRY_DAYS:
            continue
        prev = chosen.get(item["prefix"])
        if prev is None or item["days"] < prev["days"]:
            chosen[item["prefix"]] = item
    return list(chosen.values())


def min_loss(item: dict) -> float:
    """Smallest planned loss that covers the fee test and two ticks."""
    floor = item["rt"] * 3
    if item["tick"] > 0:
        floor = max(floor, item["tick"] * 2)
    return floor


def cash_need(item: dict) -> float:
    loss = min_loss(item)
    return max(loss / CASH_PCT, item["margin"] + loss + BUFFER)


def funded_checks(item: dict, blocked: set[str]) -> list[str]:
    """Gates other than cash. Fee and tick size depend on the live 6% loss."""
    fails = []
    if not item["session_open"]:
        fails.append("session closed")
    if item["days"] <= EXPIRY_DAYS:
        fails.append(f"expires in {item['days']:.1f} days")
    if item["volume"] < VOLUME_MIN:
        fails.append(f"volume {item['volume']:.0f}")
    if item["product_id"] in blocked or item["prefix"] in {pid.split('-')[0] for pid in blocked}:
        fails.append("open order or position")
    return fails


def deposit_for(item: dict, net: float) -> tuple[float, float]:
    loss = (net + item["rt"]) / 1.5
    need = max(loss / CASH_PCT, item["margin"] + loss + BUFFER)
    return loss, need


def line(item: dict, fails: list[str], need: float) -> str:
    loss = min_loss(item)
    net = 1.5 * loss - item["rt"]
    loss200, dep200 = deposit_for(item, NET_GOAL)
    carry = ""
    if item["funding"] not in (None, ""):
        carry = f", funding {item['funding']}"
    why = "clears volume, expiry, and session" if not fails else "; ".join(fails)
    return (
        f"{item['side']} {item['name']} {item['product_id']} | {item['price']} | 24h {item['change']:+.2f}% | "
        f"margin {money(item['margin'])} | vol {item['volume']:.0f} | "
        f"round trip {money(item['rt'])} | min loss {money(loss)} target {money(loss * 1.5)} nets {money(net)} | "
        f"deposit {money(need)} | "
        f"for a {money(NET_GOAL)} net, loss {money(loss200)} and deposit {money(dep200)} | "
        f"{why}{carry}"
    )


def main() -> int:
    pol = json.loads(OPERATOR.read_text())
    portfolio_id = pol["portfolio_id"]
    now = datetime.now(timezone.utc)
    now_et = now.astimezone(ET)
    rows = pick_fronts(products(), now)
    cash, open_ids, held = cash_and_book(portfolio_id)
    blocked = set(open_ids + held)
    planned = cash * CASH_PCT
    session_open = any(item["session_open"] for item in rows)
    close_time = next((item["close_time"] for item in rows if item["close_time"]), None)

    ready = []
    close = []
    for item in rows:
        fails = funded_checks(item, blocked)
        item["fails"] = fails
        item["cash_need"] = cash_need(item)
        if not fails:
            ready.append(item)
        else:
            close.append(item)
    ready.sort(key=lambda item: (item["cash_need"], item["margin"]))
    close.sort(key=lambda item: (len(item["fails"]), item["cash_need"]))

    hits = []
    for item in ready:
        if planned + 1e-9 < min_loss(item):
            continue
        if cash + 1e-9 < item["margin"] + planned + BUFFER:
            continue
        hits.append(item)
    hits = hits[:2]
    watch = ready[0] if ready and not hits else None

    stamp = now_et.strftime("%Y-%m-%d %H:%M ET")
    close_txt = close_time.astimezone(ET).strftime("%a %I:%M %p ET") if close_time else "unknown"
    parts = [
        f"TAPE {stamp} / session {'OPEN until ' + close_txt if session_open else 'CLOSED'}",
        f"ACCOUNT: cash {money(cash)} / planned loss {money(planned)} / no dollar cap",
    ]
    if hits:
        hit_lines = []
        for item in hits:
            hit_lines.append(
                f"{item['name']} | {item['side']} | {item['product_id']} | {item['price']} | "
                f"margin {money(item['margin'])} | volume {item['volume']:.0f}, "
                f"round trip {money(item['rt'])} | invalidation {money(planned)} | "
                f"target {money(planned * 1.5)} | 1 contract"
            )
        parts.append("HITS: " + " ; ".join(hit_lines))
    else:
        parts.append("HITS: none")
    if watch:
        parts.append(
            f"WATCH: {watch['side']} {watch['name']} {watch['product_id']} needs {money(watch['cash_need'])} "
            f"so 6% of cash covers fees and 2 ticks and still leaves overnight margin plus $10"
        )
    elif not session_open:
        parts.append("WATCH: none, session closed")
    else:
        parts.append("WATCH: none")
    parts.append(
        "Options TOOL BLOCK. The live underlying list is SPY, QQQ, TSLA, NVDA, IWM, AAPL, MU, SPCX, CRWV, INTC. "
        "No strike or premium is available, so no option ticket is built. Predictions are TOOL BLOCK. "
        "Do not send an option or a prediction."
    )
    parts.append(
        "Stocks DATA THIN. Screen: SHAK, EQWL, KN, RCUS, ALRM, DNLI, ATRC, HGV, SA, AMBP, CELC, LFTO, SII, HOG, HURN, IMAX. "
        "Bond funds DUSB, BSCU, and CGSD are skipped. The tools return no equity price. "
        "Regular session is Monday–Friday 9:30 AM–4:00 PM ET."
    )
    if hits:
        parts.append("PLACE the first HIT only. One contract. Preview, then create.")
    else:
        parts.append("NO TRADE")
    ticket = "\n".join(parts)

    board = ["", "Board, nearest contract more than 7 days out. Crypto coins are not scanned."]
    if ready:
        board.append("These pass volume, expiry, and session. Deposit is sized off 6% of cash, with no $25 cap:")
        for item in ready:
            board.append(line(item, [], item["cash_need"]))
    else:
        board.append("No name passes volume, expiry, and session.")
    board.append("These do not:")
    for item in close:
        board.append(line(item, item["fails"], item["cash_need"]))
    board.append(
        "There is no $25 cap. A $200 net on one contract uses the same 1.5 payoff. "
        "The deposit is the larger of the loss divided by 6% and overnight margin plus that loss plus $10."
    )
    text = ticket + "\n" + "\n".join(board) + "\n"

    INBOX.mkdir(parents=True, exist_ok=True)
    (INBOX / "latest.md").write_text(text)
    (INBOX / "latest.json").write_text(
        json.dumps(
            {
                "ts": now_et.isoformat(),
                "cash": round(cash, 2),
                "planned_loss": round(planned, 2),
                "hits": [item["product_id"] for item in hits],
                "watch": watch["product_id"] if watch else None,
                "ready": [item["product_id"] for item in ready],
                "placed": False,
            },
            indent=2,
        )
        + "\n"
    )
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
