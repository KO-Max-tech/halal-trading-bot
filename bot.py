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
    """Cancel only this symbol's open bracket legs, then sell it."""
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    for o in tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol], nested=True)):
        tc.cancel_order_by_id(o.id)
    tc.close_position(symbol)
    log_row(f"trades_{strategy}", {"time": now_utc().isoformat(), "symbol": symbol,
                                   "action": "SELL", "reason": reason})
    alert(strategy, symbol, "SELL", reason)


def alert(strategy, symbol, action, reason):
    """Telegram ping for every trade so Khaled sees it live. Never breaks trading."""
    icon = "🟢 شراء" if action == "BUY" else "🔴 بيع"
    reason = {"rebalance": "خرج من أقوى ٥ أسهم أول الشهر", "below_sma20": "نزل تحت متوسط ٢٠ يوم",
              "max_hold": "عدّى ١٠ أيام", "end_of_day": "قفل قبل الإغلاق"}.get(reason, reason)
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
                close(tc, sym, reason, "swing")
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


def run_momentum(cfg, symbols):
    import time as _t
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
    positions = {pos.symbol: pos for pos in tc.get_all_positions()}
    started = os.path.exists(os.path.join("logs", "trades_momentum.csv"))
    if not first_day and (positions or started):
        return  # hold for the month (no re-buy after a stop); only the very first entry may happen mid-month
    since = dt.datetime.combine(today, dt.time(0), tzinfo=ZoneInfo("America/New_York"))
    traded = [o for o in tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=since, limit=50))
              if str(getattr(o.type, "value", o.type)).lower() == "market"]
    if traded:
        return  # already rebalanced today

    # ranking compares today with 6 months ago, so it needs split-adjusted prices;
    # order size and stop use the raw price, which is what the stock really trades at
    raw = get_bars(dc, symbols, TimeFrame.Day, now_utc() - dt.timedelta(days=15))
    bars = get_bars(dc, symbols, TimeFrame.Day, now_utc() - dt.timedelta(days=220), split_adjusted=True)
    closes = pd.DataFrame({s: df["close"] for s, df in bars.items()}).sort_index()
    picks, rets = momentum_picks(closes, p["top"], p["lookback_days"])
    for sym in [s for s in positions if s not in picks]:
        close(tc, sym, "rebalance", "momentum")
    if any(s not in picks for s in positions):
        _t.sleep(5)  # let the sells settle into cash
    acct = tc.get_account()
    equity, cash = float(acct.equity), float(acct.cash)  # cash only: never touch margin buying power
    for rank, sym in enumerate(picks, 1):
        if sym in positions:
            continue
        price = float(raw[sym]["close"].iloc[-1])
        qty = int(min(equity * p["position_pct"], cash) // price)
        if qty < 1:
            continue
        tc.submit_order(MarketOrderRequest(symbol=sym, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.GTC,
                                           order_class=OrderClass.OTO,
                                           stop_loss=StopLossRequest(stop_price=round(price * (1 - p["stop_loss_pct"]), 2))))
        cash -= qty * price
        reason = f"mom={rets[sym] * 100:.1f}% rank={rank} qty={qty} px={price:.2f}"
        log_row("trades_momentum", {"time": now_utc().isoformat(), "symbol": sym, "action": "BUY", "reason": reason})
        alert("momentum", sym, "BUY", f"{qty} سهم بسعر {price:.2f}$ | رقم {rank} في القوة (طلع {rets[sym] * 100:.0f}% في ٦ شهور) | وقف حماية {price * (1 - p['stop_loss_pct']):.2f}")
    if not picks:
        telegram("📭 Momentum: مفيش ولا سهم في القائمة طالع آخر ٦ شهور، فالحساب فضل كاش الشهر ده.")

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
