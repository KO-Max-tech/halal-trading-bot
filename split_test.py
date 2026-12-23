"""Test branch only. Real prices, FAKE trading client: no orders, no Telegram, no log rows."""
import datetime as dt
import json
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pandas as pd

import bot
from common import LOGS, data_client, load_config, load_whitelist

NY = ZoneInfo("America/New_York")


class AsOf:
    """Real data client that cannot see past `end`; remembers each request."""
    def __init__(self, dc, end):
        self.dc, self.end, self.seen = dc, end, []

    def get_stock_bars(self, req):
        self.seen.append({k: str(v) for k, v in req.to_request_fields().items()})
        req.end = self.end
        return self.dc.get_stock_bars(req)


class FakeTrading:
    def __init__(self, now):
        self.now, self.orders = now, []

    def get_clock(self):
        return NS(is_open=True, timestamp=self.now, next_close=self.now + dt.timedelta(hours=6))

    def get_calendar(self, _r):
        return [NS(date=self.now.date())]

    def get_all_positions(self):
        return []

    def get_orders(self, _r):
        return []

    def get_account(self):
        return NS(equity="100000", cash="100000", last_equity="100000")

    def submit_order(self, o):
        self.orders.append({"symbol": o.symbol, "qty": float(o.qty), "stop": float(o.stop_loss.stop_price)})


def closes(dc, syms, start, adj):
    from alpaca.data.timeframe import TimeFrame
    b = bot.get_bars(dc, syms, TimeFrame.Day, start, split_adjusted=adj)
    return pd.DataFrame({s: d["close"] for s, d in b.items()}).sort_index()


def main():
    cfg = load_config()
    syms, p = load_whitelist(cfg), cfg["strategies"]["momentum"]
    real = data_client("swing")
    out = {"when": []}
    now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)
    days = [dt.datetime(y, m, d, 14, 35, tzinfo=dt.timezone.utc) for y, m, d in
            [(2024, 7, 1), (2024, 8, 1), (2024, 10, 1), (2025, 1, 2), (2025, 6, 2), (2026, 12, 2)]] + [now]
    for t in days:
        end = t if t == now else t.replace(hour=23)
        dc = AsOf(real, end)
        old, new = (closes(dc, syms, t - dt.timedelta(days=220), a) for a in (False, True))
        po, ro = bot.momentum_picks(old, p["top"], p["lookback_days"])
        pn, rn = bot.momentum_picks(new, p["top"], p["lookback_days"])
        lo, ln = old.iloc[-1], new.iloc[-1]
        out["when"].append({"date": str(t.date()), "before": po, "after": pn, "same": po == pn,
                            "last_price_same": bool((lo - ln).abs().max() < 0.005),
                            "ret_before": {s: round(v * 100, 1) for s, v in ro.items()},
                            "ret_after": {s: round(v * 100, 1) for s, v in rn.items()}})
    # the real run_momentum with a fake broker, two weeks before and after AVGO's 10:1 split, and today
    out["replays"] = {}
    bot.log_row = bot.alert = bot.telegram = lambda *a, **k: None
    for t in (days[0], days[1], now):
        end = t if t == now else t.replace(hour=23)
        dc, tc = AsOf(real, end), FakeTrading(t)
        bot.now_utc, bot.data_client, bot.trading_client = (lambda t=t: t), (lambda _s, dc=dc: dc), (lambda _s, tc=tc: tc)
        bot.run_momentum({**cfg, "strategies": {**cfg["strategies"], "momentum": {**p, "start_date": "2024-01-01"}}}, syms)
        raw = closes(AsOf(real, end), syms, t - dt.timedelta(days=10), False).iloc[-1]
        out["replays"][str(t.date())] = [
            {**o, "real_price": round(float(raw[o["symbol"]]), 2), "value": round(o["qty"] * float(raw[o["symbol"]])),
             "stop_vs_price": round((o["stop"] / float(raw[o["symbol"]]) - 1) * 100, 2)} for o in tc.orders]
        out["momentum_requests"] = dc.seen
    # what Swing and Intraday send: must carry no adjustment
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    d2 = AsOf(real, now)
    bot.get_bars(d2, syms, TimeFrame.Day, now - dt.timedelta(days=30))
    bot.get_bars(d2, syms, TimeFrame(5, TimeFrameUnit.Minute), now - dt.timedelta(days=1, hours=8))
    out["swing_intraday_requests"] = d2.seen
    (LOGS / "split_test.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("split_test.json written")


if __name__ == "__main__":
    main()
