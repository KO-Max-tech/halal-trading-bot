import os
"""Halal paper-trading bot. Usage: python bot.py swing | intraday"""
import datetime as dt
import sys

import pandas as pd

from common import (daily_loss_hit, data_client, load_config, load_whitelist,
                    log_row, position_qty, rsi, sma, telegram, trading_client)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def get_bars(dc, symbols, timeframe, start, split_adjusted=False):
    """Raw prices by default. split_adjusted=True rewrites the bars before a stock split to today's
    share count, so a 10:1 split does not look like a 90% crash. Use it to compare dates, not to size orders."""
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    extra = {"adjustment": Adjustment.SPLIT} if split_adjusted else {}
    req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=timeframe,
                           start=start, feed=DataFeed.IEX, **extra)
    df = dc.get_stock_bars(req).df
    return {s: df.xs(s, level=0) for s in df.index.get_level_values(0).unique()}


def bracket_buy(tc, symbol, qty, tp, sl, tif):
    from alpaca.trading.enums import OrderClass, OrderSide
    from alpaca.trading.requests import (MarketOrderRequest, StopLossRequest,
                                         TakeProfitRequest)
    return tc.submit_order(MarketOrderRequest(
        symbol=symbol, qty=qty, side=OrderSide.BUY, time_in_force=tif,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=round(tp, 2)),
        stop_loss=StopLossRequest(stop_price=round(sl, 2))))


def close(tc, symbol, reason, strategy):
    """Sell the whole position safely: cancel its orders -> wait until the broker confirms and frees the
    shares -> sell -> wait for the fill. Alpaca refuses a sale while a live stop still reserves the shares.
    Returns True once the position is gone; False = not finished, call again later (safe to repeat)."""
    import time as _t

    def state():
        pos, orders = _position(tc, symbol), _symbol_orders(tc, symbol)
        alive = [o for o in orders if _val(o.status) not in DEAD]
        selling = any(_val(o.side) == "sell" and _val(o.type) == "market" for o in alive)
        return pos, alive, selling

    def note(why):
        log_row(f"trades_{strategy}", {"time": now_utc().isoformat(), "symbol": symbol, "action": "SELL", "reason": why})
        alert(strategy, symbol, "SELL", why)

    pos, alive, selling = state()
    if not selling:
        if pos is None:
            return True
        for o in alive:
            try:
                tc.cancel_order_by_id(o.id)
            except Exception as e:  # noqa: BLE001 — already filled or cancelled: the check below decides
                print(f"[close {symbol} cancel] {e}")
        for _ in range(10):
            pos, alive, selling = state()
            if pos is None:
                note("stop_filled")  # the protective stop sold it while it was being cancelled
                return True
            free = getattr(pos, "qty_available", None)
            if not alive and (free is None or float(free) >= float(pos.qty)):
                break
            _t.sleep(3)
        else:
            print(f"[close {symbol}] the old stop is not confirmed cancelled, not selling yet")
            return False
        for attempt in range(3):
            try:
                tc.close_position(symbol)
            except Exception as e:  # noqa: BLE001 — it may still have gone through: look before trying again
                print(f"[close {symbol} try {attempt + 1}] {e}")
            _t.sleep(3)
            pos, alive, selling = state()  # if this read fails we stop here: never risk a second sale
            if pos is None or selling:
                break
        else:
            return False
        note(reason)
    for _ in range(10):  # the buys that follow need the cash of this sale
        if _position(tc, symbol) is None:
            return True
        _t.sleep(3)
    return False


def alert(strategy, symbol, action, reason):
    """Telegram ping for every trade so Khaled sees it live. Never breaks trading."""
    icon = "🟢 شراء" if action == "BUY" else "🔴 بيع"
    reason = {"rebalance": "خرج من أقوى ٥ أسهم أول الشهر", "below_sma20": "نزل تحت متوسط ٢٠ يوم",
              "max_hold": "عدّى ١٠ أيام", "end_of_day": "قفل قبل الإغلاق",
              "stop_filled": "وقف الحماية اتنفذ"}.get(reason, reason)
    try:
        telegram(f"{icon} [{strategy}] {symbol}\n{reason}")
    except Exception as e:  # noqa: BLE001
        print(f"[alert failed] {e}")


# ================= SWING =================
def swing_signal(closes: pd.Series, p):
    """Uptrend (above SMA50) + pullback (RSI was < max) that is turning up."""
    if len(closes) < p["sma_trend"] + 2:
        return False, None
    r = rsi(closes, p["rsi_period"])
    trend = closes.iloc[-1] > sma(closes, p["sma_trend"]).iloc[-1]
    pullback = r.iloc[-2] < p["rsi_entry_max"] and r.iloc[-1] > r.iloc[-2]
    return bool(trend and pullback), float(r.iloc[-1])


def swing_exit(closes: pd.Series, p, held_days):
    if held_days >= p["max_hold_days"]:
        return "max_hold"
    if closes.iloc[-1] < sma(closes, p["sma_exit"]).iloc[-1]:
        return "below_sma20"
    return None


def entry_date(tc, symbol):
    from alpaca.trading.enums import OrderSide, QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    orders = tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED,
                                            symbols=[symbol], side=OrderSide.BUY, limit=1))
    return orders[0].filled_at.date() if orders and orders[0].filled_at else dt.date.today()


def run_swing(cfg, symbols):
    from alpaca.data.timeframe import TimeFrame
    from alpaca.trading.enums import TimeInForce
    p, risk = cfg["strategies"]["swing"], cfg["risk"]
    tc, dc = trading_client("swing"), data_client("swing")
    if not tc.get_clock().is_open:
        return print("market closed")
    acct = tc.get_account()
    if daily_loss_hit(acct, risk["daily_loss_limit_pct"]):
        tc.close_all_positions(cancel_orders=True)
        return telegram("🛑 Swing: وصلنا حد الخسارة اليومي، اتقفل كل حاجة.")

    bars = get_bars(dc, symbols, TimeFrame.Day, now_utc() - dt.timedelta(days=120))
    positions = {pos.symbol: pos for pos in tc.get_all_positions()}

    # exits (bracket handles stop/target; here: trend break or max hold)
    for sym in list(positions):
        if sym in bars:
            held = (dt.date.today() - entry_date(tc, sym)).days
            reason = swing_exit(bars[sym]["close"], p, held)
            if reason:
                if close(tc, sym, reason, "swing"):
                    positions.pop(sym)

    # entries, best (lowest RSI) first
    slots = risk["max_open_positions"] - len(positions)
    cands = []
    for sym, df in bars.items():
        if sym in positions:
            continue
        ok, r = swing_signal(df["close"], p)
        if ok:
            cands.append((r, sym, float(df["close"].iloc[-1])))
    for r, sym, price in sorted(cands)[:max(slots, 0)]:
        qty = position_qty(tc.get_account(), price, risk["max_position_pct"])
        if qty < 1:
            continue
        bracket_buy(tc, sym, qty, price * (1 + p["take_profit_pct"]),
                    price * (1 - p["stop_loss_pct"]), TimeInForce.GTC)
        log_row("trades_swing", {"time": now_utc().isoformat(), "symbol": sym,
                                 "action": "BUY", "reason": f"rsi={r:.1f} qty={qty} px={price:.2f}"})
        alert("swing", sym, "BUY", f"{qty} سهم بسعر {price:.2f}$ | وقف {price*(1-p['stop_loss_pct']):.2f} | هدف {price*(1+p['take_profit_pct']):.2f}")



# ================= MOMENTUM (monthly rotation, uses the swing paper account) =================
def momentum_picks(closes: pd.DataFrame, top, lookback):
    """Top `top` symbols by `lookback`-day return, positive returns only (same rule as backtest.py)."""
    if len(closes) <= lookback:
        return [], {}
    ret = (closes.iloc[-1] / closes.iloc[-lookback - 1] - 1).dropna()
    ret = ret[ret > 0].sort_values(ascending=False)
    return list(ret.index[:top]), ret.to_dict()


_change = {}  # today's monthly change while it is unfinished: {"date", "picks", "rets", "tries", "kept"}


def run_momentum(cfg, symbols):
    """Monthly change. Returns True when it is unfinished and should be tried again soon."""
    from zoneinfo import ZoneInfo
    from alpaca.data.timeframe import TimeFrame
    from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
    from alpaca.trading.requests import (GetCalendarRequest, GetOrdersRequest, MarketOrderRequest,
                                         StopLossRequest)
    p = cfg["strategies"]["momentum"]
    tc, dc = trading_client("swing"), data_client("swing")
    clock = tc.get_clock()
    if not clock.is_open:
        return print("market closed")
    today = clock.timestamp.astimezone(ZoneInfo("America/New_York")).date()
    month_days = tc.get_calendar(GetCalendarRequest(start=today.replace(day=1), end=today))
    first_day = bool(month_days) and month_days[0].date == today
    if today.isoformat() < str(p.get("start_date", "1970-01-01")):
        return  # not started yet
    if _change.get("date") != today:
        _change.clear()
    positions = {pos.symbol: pos for pos in tc.get_all_positions()}
    started = os.path.exists(os.path.join("logs", "trades_momentum.csv"))
    if not _change and not first_day and (positions or started):
        return  # hold for the month (no re-buy after a stop); only the very first entry may happen mid-month
    since = dt.datetime.combine(today, dt.time(0), tzinfo=ZoneInfo("America/New_York"))

    def market_orders():
        return [o for o in tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=since, limit=50))
                if _val(o.type) == "market"]

    if not _change and market_orders():
        return  # already rebalanced today

    # ranking compares today with 6 months ago, so it needs split-adjusted prices;
    # order size and stop use the raw price, which is what the stock really trades at
    raw = get_bars(dc, symbols, TimeFrame.Day, now_utc() - dt.timedelta(days=15))
    if not _change:  # an unfinished change keeps the picks it started with: the ranking moves during the day
        bars = get_bars(dc, symbols, TimeFrame.Day, now_utc() - dt.timedelta(days=220), split_adjusted=True)
        closes = pd.DataFrame({s: df["close"] for s, df in bars.items()}).sort_index()
        picks, rets = momentum_picks(closes, p["top"], p["lookback_days"])
        _change.update(date=today, picks=picks, rets=rets, tries=0, kept={s for s in positions if s in picks})
    picks, rets = _change["picks"], _change["rets"]
    _change["tries"] += 1

    unsold, unbought = [], []
    for sym in [s for s in positions if s not in picks]:
        try:
            sold = close(tc, sym, "rebalance", "momentum")
        except Exception as e:  # noqa: BLE001 — one stock's problem must not stop the rest of the change
            print(f"[momentum sell {sym}] {e}")
            sold = False
        if not sold:
            unsold.append(sym)
    positions = {pos.symbol: pos for pos in tc.get_all_positions()}
    bought = {o.symbol for o in market_orders() if _val(o.side) == "buy" and _val(o.status) != "rejected"}
    done = set(positions) | bought | _change["kept"]  # kept: if its stop fires today it is not bought back
    slots = p["top"] - len(unsold) - len([s for s in picks if s in done])
    acct = tc.get_account()
    equity, cash = float(acct.equity), float(acct.cash)  # cash only: never touch margin buying power
    for rank, sym in enumerate(picks, 1):
        if sym in done:
            continue
        if slots < 1:  # its money is still in a stock that has not been sold yet
            unbought.append(sym)
            continue
        price = float(raw[sym]["close"].iloc[-1])
        qty = int(min(equity * p["position_pct"], cash) // price)
        if qty < 1:
            continue
        try:
            tc.submit_order(MarketOrderRequest(symbol=sym, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.GTC,
                                               order_class=OrderClass.OTO,
                                               stop_loss=StopLossRequest(stop_price=round(price * (1 - p["stop_loss_pct"]), 2))))
        except Exception as e:  # noqa: BLE001
            print(f"[momentum buy {sym}] {e}")
            unbought.append(sym)
            continue
        slots -= 1
        cash -= qty * price
        reason = f"mom={rets[sym] * 100:.1f}% rank={rank} qty={qty} px={price:.2f}"
        log_row("trades_momentum", {"time": now_utc().isoformat(), "symbol": sym, "action": "BUY", "reason": reason})
        alert("momentum", sym, "BUY", f"{qty} سهم بسعر {price:.2f}$ | رقم {rank} في القوة (طلع {rets[sym] * 100:.0f}% في ٦ شهور) | وقف حماية {price * (1 - p['stop_loss_pct']):.2f}")
    if unsold or unbought:
        again = _change["tries"] < 6  # every 5 minutes at first, then with the hourly run
        _tell(("change", today), "⚠️ [momentum] تغيير أول الشهر لسه ماكملش.\n"
              + (f"مااتباعش لسه: {', '.join(unsold)}\n" if unsold else "")
              + (f"مااتشراش لسه: {', '.join(unbought)}\n" if unbought else "")
              + "البوت هيحاول تاني لوحده لحد الإغلاق.")
        return again
    if _change["tries"] > 1:
        _tell(("change done", today), "✅ [momentum] تغيير أول الشهر كمل.")
    _change.clear()
    if not picks:
        telegram("📭 Momentum: مفيش ولا سهم في القائمة طالع آخر ٦ شهور، فالحساب فضل كاش الشهر ده.")


# ---------------- momentum: keep every protective stop alive ----------------
DEAD = {"filled", "canceled", "expired", "replaced", "rejected"}
_warned = set()  # one Telegram message per problem per session, not one every time


def _val(x):
    return str(getattr(x, "value", x)).lower()


def _symbol_orders(tc, sym):
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    # ALL, not OPEN: a stop that waits for its buy to settle ("held") must count as alive too
    return tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, symbols=[sym], nested=False, limit=500))


def _live_sells(orders):
    return [o for o in orders if _val(o.side) == "sell" and _val(o.status) not in DEAD]


def _position(tc, sym):
    return next((x for x in tc.get_all_positions() if x.symbol == sym and int(float(x.qty)) >= 1), None)


def _tell(key, text):
    """key None = always send; otherwise once per session."""
    if key is not None and key in _warned:
        return
    _warned.add(key)
    try:
        telegram(text)
    except Exception as e:  # noqa: BLE001
        print(f"[stop alert failed] {e}")


def _stop_state(tc, sym, now, renew_days):
    """(state, position, orders, live sells). States: ok, skip, missing, wrong_qty, expiring."""
    pos, orders = _position(tc, sym), _symbol_orders(tc, sym)
    live = _live_sells(orders)
    if pos is None:
        return "skip", pos, orders, live
    if any(_val(o.side) == "buy" and (_val(o.status) not in DEAD or
           (o.filled_at and now - o.filled_at < dt.timedelta(minutes=30))) for o in orders):
        return "skip", pos, orders, live  # just bought: its own stop is still being switched on
    if any(_val(o.type) != "stop" for o in live):
        return "skip", pos, orders, live  # being sold right now (monthly change)
    if not live:
        return "missing", pos, orders, live
    if len(live) > 1 or sum(int(float(o.qty)) - int(float(o.filled_qty or 0)) for o in live) != int(float(pos.qty)):
        return "wrong_qty", pos, orders, live
    if live[0].expires_at and live[0].expires_at - now <= dt.timedelta(days=renew_days):
        return "expiring", pos, orders, live
    return "ok", pos, orders, live


def _place_stop(tc, sym, qty, price):
    """Place one GTC sell stop and confirm the broker holds it. Returns the live order, or None."""
    import time as _t
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import StopOrderRequest
    for attempt in range(3):
        try:
            tc.submit_order(StopOrderRequest(symbol=sym, qty=qty, side=OrderSide.SELL,
                                             time_in_force=TimeInForce.GTC, stop_price=price))
        except Exception as e:  # noqa: BLE001 — it may still have gone through: look before trying again
            print(f"[stop {sym} try {attempt + 1}] {e}")
        _t.sleep(5)
        live = _live_sells(_symbol_orders(tc, sym))  # if this read fails we stop here: never risk a second order
        if live:
            return live[0]
    return None


def _fix_stop(tc, sym, p, now):
    """Returns True when the symbol still needs another try soon."""
    import time as _t
    days = p.get("renew_stop_days_before", 10)
    state, pos, orders, live = _stop_state(tc, sym, now, days)
    if state in ("missing", "wrong_qty"):  # orders and positions are two reads: look twice before acting
        _t.sleep(5)
        state, pos, orders, live = _stop_state(tc, sym, now, days)
    if state in ("ok", "skip"):
        return False

    last, rule = float(pos.current_price), round(float(pos.avg_entry_price) * (1 - p["stop_loss_pct"]), 2)
    bought = max((o.filled_at for o in orders if _val(o.side) == "buy" and o.filled_at), default=None)
    past = sorted((o for o in orders if _val(o.side) == "sell" and _val(o.type) == "stop" and o.stop_price
                   and (bought is None or o.created_at >= bought - dt.timedelta(hours=1))),
                  key=lambda o: o.created_at, reverse=True)
    old = float(past[0].stop_price) if past else rule
    price = old if abs(old / rule - 1) <= 0.10 else rule  # after a stock split the old price would be far off
    if state == "missing" and last <= price:
        _tell((sym, "below"), f"❌ [momentum] {sym}: مفيش وقف شغال، والسعر {last:.2f}$ تحت سعر الوقف {price:.2f}$.\n"
                              "البوت مابعش حاجة لوحده. محتاج قرارك.")
        return False

    for o in live:
        tc.cancel_order_by_id(o.id)
    waited = 0
    while live and _live_sells(_symbol_orders(tc, sym)):
        if waited >= 30:
            _tell((sym, "cancel"), f"⚠️ [momentum] {sym}: الوقف القديم لسه ماتلغاش، فالبوت ماحطش واحد جديد علشان "
                                   "مايبقوش اتنين. هيحاول تاني بعد ٥ دقايق.")
            return True
        _t.sleep(3)
        waited += 3
    pos = _position(tc, sym)
    if pos is None:
        return False  # the old stop sold the shares while it was being cancelled
    qty = int(float(pos.qty))
    new = _place_stop(tc, sym, qty, price)
    log_row("stops", {"time": now.isoformat(), "symbol": sym, "why": state, "qty": qty, "stop": price, "ok": bool(new)})
    if new is None:
        _tell((sym, "naked"), f"❌ [momentum] {sym}: {qty} سهم من غير وقف حماية دلوقتي! الأمر الجديد عند {price:.2f}$ "
                              "ماتقبلش. البوت هيحاول تاني كل ٥ دقايق لحد الإغلاق.")
        return True
    _warned.difference_update({(sym, "naked"), (sym, "cancel"), (sym, "error")})
    until = f"، وصالح لحد {new.expires_at:%d/%m/%Y}" if new.expires_at else ""
    title = {"missing": "مكانش عليه وقف شغال، فالبوت حط واحد", "expiring": "الوقف القديم كان قرب ينتهي، فاتجدد",
             "wrong_qty": "الوقف مكانش مغطي العدد صح، فاتظبط"}[state]
    _tell(None, f"🛡️ [momentum] {sym}: {title}\n{qty} سهم، وقف {price:.2f}$ (السعر دلوقتي {last:.2f}$){until}")
    return False


def renew_stops(cfg, _symbols=None):
    """Every open Momentum position keeps exactly one live stop. Alpaca cancels GTC orders 90 days after
    creation and cannot replace the stop of an OTO order, so: cancel -> wait until it is really cancelled
    -> place the same price again. A new stop is never sent while an old sell order is alive, and nothing is
    ever sold here. Returns True when a stock still needs another try soon."""
    tc = trading_client("swing")
    if not tc.get_clock().is_open:
        return False
    again = False
    for sym in [x.symbol for x in tc.get_all_positions()]:
        try:
            again |= _fix_stop(tc, sym, cfg["strategies"]["momentum"], now_utc())
        except Exception as e:  # noqa: BLE001 — one stock's problem must not leave the others unchecked
            print(f"[renew_stops {sym}] {e}")
            _tell((sym, "error"), f"⚠️ [momentum] {sym}: مشكلة في مراجعة وقف الحماية: {e}\nالبوت هيراجعه تاني بعد ٥ دقايق.")
            again = True
    return again


# ================= INTRADAY =================
def orb_signal(day_bars: pd.DataFrame, session_open, p):
    """Opening-range breakout on 5-min bars. Returns (entry, stop, target) or None."""
    or_end = session_open + dt.timedelta(minutes=p["opening_range_minutes"])
    rng = day_bars[day_bars.index < or_end]
    after = day_bars[day_bars.index >= or_end]
    if rng.empty or after.empty:
        return None
    hi, lo = rng["high"].max(), rng["low"].min()
    last = after.iloc[-1]
    if not (last["close"] > hi and last["volume"] > rng["volume"].mean()):
        return None
    entry = float(last["close"])
    risk_ps = entry - lo
    if not (p["min_risk_pct"] <= risk_ps / entry <= p["max_risk_pct"]):
        return None
    return entry, float(lo), entry + p["reward_risk"] * risk_ps


def run_intraday(cfg, symbols):
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
    from alpaca.trading.requests import GetCalendarRequest, GetOrdersRequest
    p, risk = cfg["strategies"]["intraday"], cfg["risk"]
    tc, dc = trading_client("intraday"), data_client("intraday")
    clock = tc.get_clock()
    if not clock.is_open:
        return print("market closed")

    if (clock.next_close - clock.timestamp).total_seconds() / 60 <= p["close_before_minutes"]:
        if not tc.get_all_positions():
            return  # nothing open — don't log a duplicate end_of_day row every loop
        tc.close_all_positions(cancel_orders=True)
        log_row("trades_intraday", {"time": now_utc().isoformat(), "symbol": "ALL",
                                    "action": "SELL", "reason": "end_of_day"})
        return alert("intraday", "ALL", "SELL", "قفل كل الصفقات قبل الإغلاق")
    acct = tc.get_account()
    if daily_loss_hit(acct, risk["daily_loss_limit_pct"]):
        tc.close_all_positions(cancel_orders=True)
        return telegram("🛑 Intraday: وصلنا حد الخسارة اليومي، اتقفل كل حاجة.")

    today = clock.timestamp.date()
    cal = tc.get_calendar(GetCalendarRequest(start=today, end=today))[0]
    session_open = pd.Timestamp(cal.open).tz_localize("America/New_York").tz_convert("UTC") \
        if pd.Timestamp(cal.open).tzinfo is None else pd.Timestamp(cal.open).tz_convert("UTC")

    buys_today = tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, side=OrderSide.BUY,
                                                after=session_open.to_pydatetime(), limit=50))
    if len(buys_today) >= p["max_trades_per_day"]:
        return print("max trades reached")

    held = {pos.symbol for pos in tc.get_all_positions()}
    if len(held) >= risk["max_open_positions"]:
        return
    bars = get_bars(dc, symbols, TimeFrame(5, TimeFrameUnit.Minute), session_open.to_pydatetime())
    for sym, df in bars.items():
        if sym in held or len(buys_today) >= p["max_trades_per_day"]:
            continue
        sig = orb_signal(df, session_open, p)
        if not sig:
            continue
        entry, stop, target = sig
        qty = position_qty(tc.get_account(), entry, risk["max_position_pct"])
        if qty < 1:
            continue
        bracket_buy(tc, sym, qty, target, stop, TimeInForce.DAY)
        buys_today.append(sym)
        log_row("trades_intraday", {"time": now_utc().isoformat(), "symbol": sym, "action": "BUY",
                                    "reason": f"ORB qty={qty} px={entry:.2f} sl={stop:.2f} tp={target:.2f}"})
        alert("intraday", sym, "BUY", f"{qty} سهم بسعر {entry:.2f}$ | وقف {stop:.2f} | هدف {target:.2f}")


if __name__ == "__main__":
    strategy = sys.argv[1] if len(sys.argv) > 1 else ""
    cfg = load_config()
    if strategy not in ("swing", "intraday") or not cfg["strategies"][strategy]["enabled"]:
        sys.exit("usage: python bot.py swing|intraday (and enable it in config.yaml)")
    syms = load_whitelist(cfg)
    try:
        (run_swing if strategy == "swing" else run_intraday)(cfg, syms)
    except Exception as e:  # tell Khaled instead of failing silently
        telegram(f"⚠️ {strategy} bot error: {e}")
        raise
