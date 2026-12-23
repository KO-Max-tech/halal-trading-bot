"""Backtest: replays the live strategies (same signal functions as bot.py) on past Alpaca data.
Read-only: places no orders. Writes logs/backtest.json for the backtest page.
Usage: python backtest.py   (needs SWING_KEY/SWING_SECRET; runs in GitHub Actions)"""
import copy
import datetime as dt
import json
from zoneinfo import ZoneInfo

import pandas as pd

from bot import orb_signal, swing_signal
from common import LOGS, data_client, load_config, load_whitelist, sma, trading_client

NY = ZoneInfo("America/New_York")
SLIP = 0.0005          # 0.05% per side, to stay honest about fills
SWING_YEARS = 2
ORB_DAYS = 365


def bars(dc, symbols, tf, start, end):
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    df = dc.get_stock_bars(StockBarsRequest(symbol_or_symbols=symbols, timeframe=tf, start=start,
                                            end=end, feed=DataFeed.IEX)).df
    return {s: df.xs(s, level=0) for s in df.index.get_level_values(0).unique()}


def stats(trades, equity_curve, start_eq, days):
    pnl = [t["pnl"] for t in trades]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x <= 0]
    eq = pd.Series([e for _, e in equity_curve]) if equity_curve else pd.Series([start_eq])
    dd = float(((eq / eq.cummax()) - 1).min() * 100)
    total = float(eq.iloc[-1] - start_eq)
    return {"trades": len(trades), "win_rate": round(len(wins) / len(pnl) * 100, 1) if pnl else 0,
            "total_pnl": round(total, 2), "return_pct": round(total / start_eq * 100, 2),
            "avg_win": round(sum(wins) / len(wins), 2) if wins else 0,
            "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0,
            "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
            "max_dd_pct": round(dd, 2), "per_day": round(total / max(days, 1), 2),
            "trades_per_week": round(len(trades) / max(days, 1) * 5, 2)}


def by_symbol(trades):
    out = {}
    for t in trades:
        s = out.setdefault(t["symbol"], {"trades": 0, "pnl": 0.0, "wins": 0})
        s["trades"] += 1
        s["pnl"] = round(s["pnl"] + t["pnl"], 2)
        s["wins"] += t["pnl"] > 0
    return out


# ---------------- swing ----------------
def sim_swing(daily, p, risk, start_eq, trade_from=None):
    dates = sorted(set().union(*[set(df.index) for df in daily.values()]))
    cash, pos, trades, curve = start_eq, {}, [], []
    for i, day in enumerate(dates):
        # exits first: stop/target inside the day (stop wins if both), then close-based rules
        for sym in list(pos):
            df = daily[sym]
            if day not in df.index:
                continue
            bar, ps = df.loc[day], pos[sym]
            ps["held"] += 1
            exit_px, reason = None, None
            if bar["low"] <= ps["sl"]:
                exit_px, reason = min(ps["sl"], bar["open"]), "stop_loss"
            elif bar["high"] >= ps["tp"]:
                exit_px, reason = max(ps["tp"], bar["open"]), "take_profit"
            else:
                closes = df.loc[:day, "close"]
                if ps["held"] >= p["max_hold_days"]:
                    exit_px, reason = bar["close"], "max_hold"
                elif len(closes) >= p["sma_exit"] and closes.iloc[-1] < sma(closes, p["sma_exit"]).iloc[-1]:
                    exit_px, reason = bar["close"], "below_sma20"
            if exit_px is not None:
                px = exit_px * (1 - SLIP)
                cash += px * ps["qty"]
                trades.append({"symbol": sym, "entry": str(ps["date"].date()), "exit": str(day.date()),
                               "qty": ps["qty"], "entry_px": round(ps["px"], 2), "exit_px": round(px, 2),
                               "pnl": round((px - ps["px"]) * ps["qty"], 2), "reason": reason})
                del pos[sym]
        equity = cash + sum(daily[s].loc[:day, "close"].iloc[-1] * v["qty"] for s, v in pos.items())
        curve.append((str(day.date()), round(equity, 2)))
        # entries at today's close, best (lowest) RSI first — same ordering as bot.py
        if trade_from is not None and day < trade_from:
            continue
        cands = []
        for sym, df in daily.items():
            if sym in pos or day not in df.index:
                continue
            ok, r = swing_signal(df.loc[:day, "close"], p)
            if ok:
                cands.append((r, sym, float(df.loc[day, "close"])))
        for r, sym, price in sorted(cands)[:max(risk["max_open_positions"] - len(pos), 0)]:
            px = price * (1 + SLIP)
            qty = int(equity * risk["max_position_pct"] // px)
            if qty < 1 or qty * px > cash:
                continue
            cash -= qty * px
            pos[sym] = {"qty": qty, "px": px, "date": day, "held": 0,
                        "sl": price * (1 - p["stop_loss_pct"]), "tp": price * (1 + p["take_profit_pct"])}
    return trades, curve


# ---------------- intraday ORB ----------------
def _ny(date, t):
    """Calendar open/close come as naive NY datetimes (or times, on older alpaca-py)."""
    ts = pd.Timestamp(t if isinstance(t, dt.datetime) else dt.datetime.combine(date, t))
    return ts.tz_localize(NY) if ts.tzinfo is None else ts.tz_convert(NY)


def sim_orb(five, calendar, p, risk, start_eq):
    equity, trades, curve = start_eq, [], []
    for day in calendar:
        o, c = (_ny(day.date, x).tz_convert("UTC") for x in (day.open, day.close))
        flat_at = c - pd.Timedelta(minutes=p["close_before_minutes"])
        day_bars = {s: df[(df.index >= o) & (df.index < c)] for s, df in five.items()}
        events = []  # (entry_time, symbol, entry, stop, target, bars after entry)
        for sym, db in day_bars.items():
            for k in range(len(db)):
                if db.index[k] >= flat_at:
                    break
                sig = orb_signal(db.iloc[:k + 1], o, p)
                if sig:
                    events.append((db.index[k], sym, *sig, db.iloc[k + 1:]))
                    break  # one entry per symbol per day
        events.sort(key=lambda e: e[0])
        day_pnl, taken, open_until = 0.0, 0, []
        for t0, sym, entry, stop, target, rest in events:
            if taken >= p["max_trades_per_day"]:
                break
            open_until = [x for x in open_until if x > t0]
            if len(open_until) >= risk["max_open_positions"]:
                continue
            px = entry * (1 + SLIP)
            qty = int(equity * risk["max_position_pct"] // px)
            if qty < 1:
                continue
            exit_px, reason, t1 = None, None, flat_at
            for ts, b in rest.iterrows():
                if ts >= flat_at:
                    exit_px, reason, t1 = b["open"], "end_of_day", ts
                    break
                if b["low"] <= stop:
                    exit_px, reason, t1 = min(stop, b["open"]), "stop_loss", ts
                    break
                if b["high"] >= target:
                    exit_px, reason, t1 = max(target, b["open"]), "take_profit", ts
                    break
            if exit_px is None:
                exit_px = float(rest["close"].iloc[-1]) if len(rest) else entry
                reason = "end_of_day"
            xp = exit_px * (1 - SLIP)
            pnl = (xp - px) * qty
            day_pnl += pnl
            taken += 1
            open_until.append(t1)
            trades.append({"symbol": sym, "entry": t0.astimezone(NY).strftime("%Y-%m-%d %H:%M"),
                           "exit": pd.Timestamp(t1).astimezone(NY).strftime("%H:%M"), "qty": qty,
                           "entry_px": round(px, 2), "exit_px": round(xp, 2), "pnl": round(pnl, 2), "reason": reason})
        equity += day_pnl
        curve.append((str(day.date), round(equity, 2)))
    return trades, curve



# ---------------- monthly momentum rotation ----------------
def sim_momentum(daily, bench, top, lookback, trend_filter, start_eq, trade_from):
    """1st trading day of each month: hold the `top` whitelist stocks with the best `lookback`-day
    return (cash only, whole shares). Optional filter: go to cash when SPUS is below its 200-day SMA."""
    dates = [d for d in sorted(set().union(*[set(df.index) for df in daily.values()])) if d >= trade_from]
    closes = pd.DataFrame({s: df["close"] for s, df in daily.items()}).sort_index()
    cash, pos, trades, curve, last_month = start_eq, {}, [], [], None
    for day in dates:
        px_now = closes.loc[:day].iloc[-1]
        if day.month != last_month:
            last_month = day.month
            hist = closes.loc[:day]
            ret = (hist.iloc[-1] / hist.iloc[-lookback - 1] - 1).dropna() if len(hist) > lookback else pd.Series(dtype=float)
            pick = list(ret[ret > 0].sort_values(ascending=False).index[:top])
            if trend_filter:
                b = bench.loc[:day, "close"]
                if len(b) >= 200 and b.iloc[-1] < b.rolling(200).mean().iloc[-1]:
                    pick = []
            for sym in [s for s in pos if s not in pick]:
                ps = pos.pop(sym)
                xp = float(px_now[sym]) * (1 - SLIP)
                cash += xp * ps["qty"]
                trades.append({"symbol": sym, "entry": ps["date"], "exit": str(day.date()), "qty": ps["qty"],
                               "entry_px": round(ps["px"], 2), "exit_px": round(xp, 2),
                               "pnl": round((xp - ps["px"]) * ps["qty"], 2), "reason": "rebalance"})
            equity = cash + sum(float(px_now[s]) * v["qty"] for s, v in pos.items())
            new = [s for s in pick if s not in pos]
            for sym in new:
                bp = float(px_now[sym]) * (1 + SLIP)
                qty = int(min(equity / top, cash) // bp)
                if qty >= 1:
                    cash -= qty * bp
                    pos[sym] = {"qty": qty, "px": bp, "date": str(day.date())}
        equity = cash + sum(float(px_now[s]) * v["qty"] for s, v in pos.items())
        curve.append((str(day.date()), round(equity, 2)))
    for sym, ps in pos.items():  # mark open positions at the end so P/L per stock is complete
        xp = float(closes[sym].dropna().iloc[-1])
        trades.append({"symbol": sym, "entry": ps["date"], "exit": "مفتوحة", "qty": ps["qty"],
                       "entry_px": round(ps["px"], 2), "exit_px": round(xp, 2),
                       "pnl": round((xp - ps["px"]) * ps["qty"], 2), "reason": "open"})
    return trades, curve


def sim_hold(bench, start_eq, trade_from):
    b = bench[bench.index >= trade_from]["close"]
    qty = int(start_eq // (b.iloc[0] * (1 + SLIP)))
    cash = start_eq - qty * b.iloc[0] * (1 + SLIP)
    return [(str(d.date()), round(cash + qty * float(p), 2)) for d, p in b.items()]


def main():
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.trading.requests import GetCalendarRequest
    cfg = load_config()
    syms = load_whitelist(cfg)
    dc, tc = data_client("swing"), trading_client("swing")
    end = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)
    s_start = end - dt.timedelta(days=365 * SWING_YEARS)
    o_start = end - dt.timedelta(days=ORB_DAYS)
    warm = s_start - dt.timedelta(days=320)  # indicator warm-up (200-day SMA, 6-month momentum)

    daily = bars(dc, syms, TimeFrame.Day, warm, end)
    bench = bars(dc, [cfg["benchmark"]], TimeFrame.Day, warm, end).get(cfg["benchmark"])
    print(f"daily bars: {sum(len(v) for v in daily.values())}")
    five = {}
    for s in syms:  # one symbol at a time keeps memory small
        five.update(bars(dc, [s], TimeFrame(5, TimeFrameUnit.Minute), o_start, end))
    print(f"5-min bars: {sum(len(v) for v in five.values())}")
    cal = tc.get_calendar(GetCalendarRequest(start=o_start.date(), end=end.date()))

    def bench_ret(start):
        b = bench[bench.index >= pd.Timestamp(start)]["close"]
        return round((b.iloc[-1] / b.iloc[0] - 1) * 100, 2) if len(b) > 1 else None

    sw, ib, risk, eq0 = cfg["strategies"]["swing"], cfg["strategies"]["intraday"], cfg["risk"], cfg["starting_equity"]
    # trim swing data to the test window after warm-up (signals still see the warm-up history)
    variants = {
        "swing": [("الإعدادات الحالية", {}), ("RSI تحت ٤٥ بدل ٤٠", {"rsi_entry_max": 45}),
                  ("وقف ٧٪ وهدف ١٥٪", {"stop_loss_pct": 0.07, "take_profit_pct": 0.15})],
        "intraday": [("الإعدادات الحالية", {}), ("نطاق أول ١٥ دقيقة بدل ٣٠", {"opening_range_minutes": 15}),
                     ("الهدف ١.٥ ضعف المخاطرة بدل ٢", {"reward_risk": 1.5})],
    }
    out = {"generated": end.isoformat(timespec="minutes"), "symbols": syms, "slippage_pct": SLIP * 100,
           "benchmark": cfg["benchmark"], "starting_equity": eq0, "swing": [], "intraday": []}
    swing_days = None
    for label, change in variants["swing"]:
        p = {**sw, **change}
        trades, curve = sim_swing(daily, p, risk, eq0, pd.Timestamp(s_start))
        curve = [(d, e) for d, e in curve if d >= str(s_start.date())]
        trades = [t for t in trades if t["entry"] >= str(s_start.date())]
        swing_days = len(curve)
        out["swing"].append({"label": label, "params": change, **stats(trades, curve, eq0, len(curve)),
                             "by_symbol": by_symbol(trades), "curve": curve[::5] + curve[-1:],
                             "sample": trades[-15:]})
        print("swing", label, out["swing"][-1]["return_pct"])
    for label, change in variants["intraday"]:
        p = {**ib, **change}
        trades, curve = sim_orb(five, cal, p, risk, eq0)
        out["intraday"].append({"label": label, "params": change, **stats(trades, curve, eq0, len(curve)),
                                "by_symbol": by_symbol(trades), "curve": curve[::3] + curve[-1:],
                                "sample": trades[-15:]})
        print("intraday", label, out["intraday"][-1]["return_pct"])
    t0 = pd.Timestamp(s_start)
    hold = sim_hold(bench, eq0, t0)
    out["momentum"] = [{"label": f"اشتري {cfg['benchmark']} وسيبه (للمقارنة)", "params": {"hold": True},
                        **stats([], hold, eq0, len(hold)), "by_symbol": {}, "curve": hold[::5] + hold[-1:], "sample": []}]
    for label, top, lb, filt in [("أحسن ٣ أسهم آخر ٦ شهور", 3, 126, False),
                                 ("أحسن ٥ أسهم آخر ٦ شهور", 5, 126, False),
                                 ("أحسن ٣ أسهم آخر ٣ شهور", 3, 63, False),
                                 ("أحسن ٣ أسهم + كاش لما السوق يقع", 3, 126, True)]:
        trades, curve = sim_momentum(daily, bench, top, lb, filt, eq0, t0)
        out["momentum"].append({"label": label, "params": {"top": top, "lookback": lb, "trend_filter": filt},
                                **stats(trades, curve, eq0, len(curve)), "by_symbol": by_symbol(trades),
                                "curve": curve[::5] + curve[-1:], "sample": trades[-15:]})
        print("momentum", label, out["momentum"][-1]["return_pct"])
    out["momentum_period"] = {"from": str(s_start.date()), "to": str(end.date()), "days": len(hold),
                              "bench_pct": bench_ret(s_start)}
    out["swing_period"] = {"from": str(s_start.date()), "to": str(end.date()), "days": swing_days,
                           "bench_pct": bench_ret(s_start)}
    out["intraday_period"] = {"from": str(o_start.date()), "to": str(end.date()), "days": len(cal),
                              "bench_pct": bench_ret(o_start)}
    (LOGS / "backtest.json").write_text(json.dumps(out, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    print("backtest.json written")


if __name__ == "__main__":  # test branch only: run the stop comparison instead of the full backtest
    import split_test
    split_test.main()
