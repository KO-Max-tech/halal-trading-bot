"""Momentum protective-stop comparison (none / 25% / 20% ...). Read-only: places no orders.
Same rules as backtest.sim_momentum + bot.run_momentum: the stop is set once from the buy price, is
checked against the intraday low, fills at min(stop, open) so gap-downs cost more, and a stopped stock
is not bought again before the next monthly rebalance."""
import datetime as dt
import json

import pandas as pd

from backtest import SLIP, bars, sim_hold, sim_momentum
from common import LOGS, data_client, load_config, load_whitelist

STOPS = [None, 0.30, 0.25, 0.20, 0.15]


def simulate(daily, top, lookback, stop, eq0, start, end=None, nth=1):
    """Monthly rotation on the `nth` trading day of each month, with an optional protective stop."""
    closes = pd.DataFrame({s: d["close"] for s, d in daily.items()}).sort_index()
    dates = [d for d in closes.index if d >= start and (end is None or d <= end)]
    cash, pos, trades, curve, stops = eq0, {}, [], [], []
    month, count, done = None, 0, False
    for day in dates:
        now = closes.loc[:day].iloc[-1]
        hit = set()
        for s in list(pos):  # stop first: it rests at the broker all day
            if stop is None or day not in daily[s].index:
                continue
            b, ps = daily[s].loc[day], pos[s]
            if b["low"] <= ps["sl"]:
                raw = min(ps["sl"], float(b["open"]))
                xp = raw * (1 - SLIP)
                cash += xp * ps["qty"]
                hit.add(s)
                pos.pop(s)
                trades.append((s, ps["date"], day, ps["qty"], ps["px"], xp, "stop"))
                stops.append((s, ps["date"], day, ps["px"], raw))
        if day.month != month:
            month, count, done = day.month, 0, False
        count += 1
        if not done and (count == nth or (not curve and nth == 1)):
            done = True
            hist = closes.loc[:day]
            ret = (hist.iloc[-1] / hist.iloc[-lookback - 1] - 1).dropna() if len(hist) > lookback else pd.Series(dtype=float)
            pick = list(ret[ret > 0].sort_values(ascending=False).index[:top])
            for s in [s for s in pos if s not in pick]:
                ps = pos.pop(s)
                xp = float(now[s]) * (1 - SLIP)
                cash += xp * ps["qty"]
                trades.append((s, ps["date"], day, ps["qty"], ps["px"], xp, "rebalance"))
            equity = cash + sum(float(now[s]) * v["qty"] for s, v in pos.items())
            for s in [s for s in pick if s not in pos and s not in hit]:
                bp = float(now[s]) * (1 + SLIP)
                qty = int(min(equity / top, cash) // bp)
                if qty >= 1:
                    cash -= qty * bp
                    pos[s] = {"qty": qty, "px": bp, "date": day, "sl": float(now[s]) * (1 - (stop or 0))}
        curve.append((day, cash + sum(float(now[s]) * v["qty"] for s, v in pos.items())))
    for s, ps in pos.items():
        xp = float(closes[s].loc[:dates[-1]].dropna().iloc[-1])
        trades.append((s, ps["date"], dates[-1], ps["qty"], ps["px"], xp, "open"))
    return trades, curve, stops


def summary(trades, curve, stops, eq0):
    eq = pd.Series([e for _, e in curve])
    by = {}
    for s, *_x, qty, px, xp, _r in trades:
        by[s] = round(by.get(s, 0) + (xp - px) * qty)
    return {"ret": round((eq.iloc[-1] / eq0 - 1) * 100, 2), "dd": round(((eq / eq.cummax()) - 1).min() * 100, 2),
            "stops": len(stops), "trades": len(trades), "by": by}


def after(stops, daily, curve_end):
    """What each stopped stock did next, against its fill price."""
    out = []
    for s, ent, day, px, fill in stops:
        c = daily[s]["close"]
        c = c[(c.index >= day) & (c.index <= curve_end)]
        nxt = c[(c.index.month != day.month) | (c.index.year != day.year)]
        rel = lambda v: round((float(v) / fill - 1) * 100, 1)  # noqa: E731
        out.append({"s": s, "buy": str(ent.date()), "stop": str(day.date()), "fill_vs_buy": round((fill / px - 1) * 100, 1),
                    "next_rebalance": rel(nxt.iloc[0]) if len(nxt) else None,
                    "d21": rel(c.iloc[21]) if len(c) > 21 else None, "d63": rel(c.iloc[63]) if len(c) > 63 else None})
    return out


def analyse(daily, bench, p, eq0, start, end):
    top, lb = p["top"], p["lookback_days"]
    out = {"from": str(start.date()), "to": str(end.date()), "runs": {}, "events": {}}
    for st in STOPS:
        t, c, ev = simulate(daily, top, lb, st, eq0, start, end)
        out["runs"][str(st)] = summary(t, c, ev, eq0)
        if st in (0.25, 0.20):
            out["events"][str(st)] = after(ev, daily, end)
    b = bench[(bench.index <= end)]
    if len(b[b.index >= start]) > 1:
        h = pd.Series([e for _, e in sim_hold(b, eq0, start)])
        out["bench"] = {"ret": round((h.iloc[-1] / eq0 - 1) * 100, 2), "dd": round(((h / h.cummax()) - 1).min() * 100, 2),
                        "from": str(b[b.index >= start].index[0].date())}
    # same rules, but rebalancing on another day of the month: does the ranking survive?
    out["by_day"] = []
    for nth in range(1, 20):
        row = {"nth": nth}
        for st in (None, 0.25, 0.20):
            t, c, ev = simulate(daily, top, lb, st, eq0, start, end, nth)
            m = summary(t, c, ev, eq0)
            row[str(st)] = [m["ret"], m["dd"], m["stops"]]
        out["by_day"].append(row)
    out["without_one"] = {}
    for drop in daily:  # leave one stock out
        d2 = {s: v for s, v in daily.items() if s != drop}
        out["without_one"][drop] = {}
        for st in (None, 0.25, 0.20):
            t, c, ev = simulate(d2, top, lb, st, eq0, start, end)
            m = summary(t, c, ev, eq0)
            out["without_one"][drop][str(st)] = [m["ret"], m["dd"], m["stops"]]
    return out


def main():
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    cfg = load_config()
    syms, p, eq0, bm = load_whitelist(cfg), cfg["strategies"]["momentum"], cfg["starting_equity"], cfg["benchmark"]
    dc = data_client("swing")
    utc = dt.timezone.utc
    out = {}
    # 1) the published setup (IEX, raw prices, 28 Nov 2024 - 28 Nov 2026)
    pub0, pub1 = dt.datetime(2024, 11, 28, tzinfo=utc), dt.datetime(2026, 11, 28, 23, tzinfo=utc)
    raw = bars(dc, syms, TimeFrame.Day, pub0 - dt.timedelta(days=320), pub1)
    rb = bars(dc, [bm], TimeFrame.Day, pub0 - dt.timedelta(days=320), pub1)[bm]
    t, c = sim_momentum(raw, rb, p["top"], p["lookback_days"], False, eq0, pd.Timestamp(pub0))
    out["original_function_ret"] = round((c[-1][1] / eq0 - 1) * 100, 2)
    out["published_iex_raw"] = analyse(raw, rb, p, eq0, pd.Timestamp(pub0), pd.Timestamp(pub1))

    # 2) full-market prices, split-adjusted
    def sip(symbols, start, end):
        def ask(feed):
            return dc.get_stock_bars(StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame.Day, start=start,
                                                      end=end, feed=feed, adjustment=Adjustment.SPLIT)).df
        try:
            df, out["feed"] = ask(DataFeed.SIP), "sip"
        except Exception as e:  # noqa: BLE001
            print("SIP refused, using IEX:", type(e).__name__)
            df, out["feed"] = ask(DataFeed.IEX), "iex"
        return {s: df.xs(s, level=0) for s in df.index.get_level_values(0).unique()}
    now = dt.datetime.now(utc) - dt.timedelta(hours=1)
    adj = sip(syms, dt.datetime(2016, 1, 1, tzinfo=utc), now)
    ab = sip([bm], dt.datetime(2016, 1, 1, tzinfo=utc), now)[bm]
    out["coverage"] = {s: [str(d.index[0].date()), str(d.index[-1].date()), len(d)] for s, d in {**adj, bm: ab}.items()}
    out["split_like_jumps_raw"] = {s: [str(i.date()) for i, v in d["close"].pct_change().items() if abs(v) > .4] for s, d in raw.items()}
    ts = lambda *a: pd.Timestamp(dt.datetime(*a, tzinfo=utc))  # noqa: E731
    out["two_years_adj"] = analyse(adj, ab, p, eq0, pd.Timestamp(pub0), pd.Timestamp(pub1))
    out["two_years_to_now_adj"] = analyse(adj, ab, p, eq0, pd.Timestamp(now - dt.timedelta(days=730)), pd.Timestamp(now))
    out["ten_years_adj"] = analyse(adj, ab, p, eq0, ts(2016, 8, 1), pd.Timestamp(now))
    # non-overlapping two-year windows
    out["windows"] = []
    for y in range(2016, 2026, 2):
        a, b = ts(y, 12, 1), min(ts(y + 2, 11, 30), pd.Timestamp(now))
        row = {"from": str(a.date()), "to": str(b.date())}
        for st in (None, 0.25, 0.20):
            m = summary(*simulate(adj, p["top"], p["lookback_days"], st, eq0, a, b), eq0)
            row[str(st)] = [m["ret"], m["dd"], m["stops"]]
        out["windows"].append(row)
    txt = json.dumps(out, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    (LOGS / "stop_test.json").write_text(txt, encoding="utf-8")
    print("stop_test.json written", out["original_function_ret"], out["published_iex_raw"]["runs"])


if __name__ == "__main__":
    main()
