"""Trade journal: pulls every filled order from both paper accounts, pairs buys with sells
(FIFO per symbol), and writes logs/journal.json for the HTML report. Read-only on Alpaca."""
import csv
import datetime as dt
import json

from common import LOGS, load_config, trading_client

START = dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc)


def _filled_orders(tc):
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    seen, out, until = set(), [], None
    while True:
        batch = tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=START, until=until,
                                               limit=500, nested=True, direction="desc"))
        if not batch:
            break
        for o in batch:
            for x in [o] + list(o.legs or []):
                if x.id in seen or x.filled_at is None or not float(x.filled_qty or 0):
                    continue
                seen.add(x.id)
                out.append(x)
        if len(batch) < 500:
            break
        until = min(o.submitted_at for o in batch)
    return sorted(out, key=lambda x: x.filled_at)


def _csv_rows(strategy):
    path = LOGS / f"trades_{strategy}.csv"
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["t"] = dt.datetime.fromisoformat(r["time"])
    return rows


def _nearest(rows, symbol, action, t, window_min=30):
    best = None
    for r in rows:
        if r["action"] != action or r["symbol"] not in (symbol, "ALL"):
            continue
        gap = abs((r["t"] - t).total_seconds()) / 60
        if gap <= window_min and (best is None or gap < best[0]):
            best = (gap, r)
    return best[1]["reason"] if best else ""


def _exit_reason(order, logged):
    t = str(getattr(order.type, "value", order.type)).lower()
    if t == "limit":  # bracket take-profit leg
        return "take_profit"
    if "stop" in t:
        return "stop_loss"
    return logged or "manual"


def build():
    cfg = load_config()
    trades, open_pos = [], []
    from common import accounts
    mom_start = cfg["strategies"].get("momentum", {}).get("start_date", "9999-12-31")
    for acct, label in accounts(cfg):
        tc = trading_client(acct)
        rows = _csv_rows("swing") + _csv_rows("momentum") if acct == "swing" else _csv_rows(acct)
        lots = {}  # symbol -> list of open lots
        for o in _filled_orders(tc):
            sym, qty, px = o.symbol, float(o.filled_qty), float(o.filled_avg_price)
            side = str(getattr(o.side, "value", o.side)).lower()
            if side == "buy":
                strategy = label if acct != "swing" else (
                    "momentum" if o.filled_at.date().isoformat() >= mom_start and label == "momentum" else "swing")
                lots.setdefault(sym, []).append({
                    "strategy": strategy, "symbol": sym, "qty": qty, "entry_px": px,
                    "entry_time": o.filled_at.isoformat(),
                    "entry_reason": _nearest(rows, sym, "BUY", o.filled_at)})
                continue
            logged = _nearest(rows, sym, "SELL", o.filled_at)
            reason = _exit_reason(o, logged)
            while qty > 1e-9 and lots.get(sym):
                lot = lots[sym][0]
                take = min(qty, lot["qty"])
                trades.append({**lot, "qty": take, "exit_px": px, "exit_time": o.filled_at.isoformat(),
                               "exit_reason": reason, "pnl": round((px - lot["entry_px"]) * take, 2),
                               "pnl_pct": round((px / lot["entry_px"] - 1) * 100, 2)})
                lot["qty"] -= take
                qty -= take
                if lot["qty"] <= 1e-9:
                    lots[sym].pop(0)
        prices = {p.symbol: float(p.current_price) for p in tc.get_all_positions()}
        for sym, ls in lots.items():
            for lot in ls:
                cur = prices.get(sym, lot["entry_px"])
                open_pos.append({**lot, "current_px": cur,
                                 "pnl": round((cur - lot["entry_px"]) * lot["qty"], 2),
                                 "pnl_pct": round((cur / lot["entry_px"] - 1) * 100, 2)})
    equity = []
    eq_path = LOGS / "equity.csv"
    if eq_path.exists():
        with open(eq_path, encoding="utf-8") as f:
            equity = list(csv.DictReader(f))
    data = {"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
            "starting_equity": cfg["starting_equity"], "benchmark": cfg["benchmark"],
            "trades": sorted(trades, key=lambda x: x["exit_time"], reverse=True),
            "open": open_pos, "equity": equity}
    try:  # extra block only: trades, equity and P/L above are never changed by it
        import purification
        data["purification"] = purification.build(data["trades"], open_pos)
    except Exception as e:  # noqa: BLE001
        print(f"[purification error] {type(e).__name__}: {e}")
    (LOGS / "journal.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"journal: {len(trades)} closed, {len(open_pos)} open")
    return data


if __name__ == "__main__":
    build()
