"""Detailed, educational trade report: every trade today with why it was entered/exited,
its P&L, open positions, and the news on those stocks (Alpaca News API)."""
import csv
import datetime as dt

from common import LOGS, keys

STRAT_AR = {"swing": "Swing (يمسك أيام)", "intraday": "Intraday (نفس اليوم)",
            "momentum": "Momentum (أقوى ٥ أسهم، يمسكهم شهر)"}
EXIT_AR = {"limit": "🎯 جني ربح — السعر وصل للهدف",
           "stop": "🛑 وقف خسارة — السعر نزل لحد الوقف فالبوت خرج عشان يحمي الفلوس",
           "below_sma20": "📉 الاتجاه انكسر — السهم قفل تحت متوسط ٢٠ يوم",
           "max_hold": "⏳ خلصت المدة — عدّى ١٠ أيام من غير ما يوصل للهدف",
           "end_of_day": "🔔 آخر اليوم — Intraday بيقفل كل حاجة قبل الإغلاق"}


def _csv_reasons(strategy, action):
    path = LOGS / f"trades_{strategy}.csv"
    out = {}
    if path.exists():
        for row in csv.DictReader(open(path, encoding="utf-8")):
            if row["action"] == action:
                out[row["symbol"]] = row["reason"]  # latest wins
    return out


def _buy_reason_ar(strategy, raw):
    extra = f" ({raw})" if raw else ""
    if strategy == "momentum":
        return "من أقوى ٥ أسهم في القائمة الحلال آخر ٦ شهور، هيتمسك لحد أول الشهر الجاي" + extra
    if strategy == "swing":
        return "السهم في اتجاه صاعد (فوق متوسط ٥٠ يوم) ونزل تصحيح وبدأ يرجع يطلع" + extra
    return "السعر كسر أعلى نقطة في أول ٣٠ دقيقة بفوليوم عالي" + extra


def _news(symbols, since):
    if not symbols:
        return {}
    try:
        from alpaca.data.historical.news import NewsClient
        from alpaca.data.requests import NewsRequest
        k, s = keys("swing")
        ns = NewsClient(k, s).get_news(NewsRequest(symbols=",".join(sorted(symbols)), start=since,
                                                   limit=50, exclude_contentless=False))
        items = getattr(ns, "news", None) or ns.data.get("news", [])
    except Exception as e:
        print(f"[news error] {e}")
        return {}
    out = {}
    for n in items:
        for sym in n.symbols:
            if sym in symbols and len(out.setdefault(sym, [])) < 2:
                out[sym].append(n.headline)
    return out


def strategy_section(name, tc, day_start, is_stopped=False):
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    orders = tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, nested=True, limit=500,
                                            after=day_start - dt.timedelta(days=30)))
    flat = []
    for o in orders:
        flat.append(o)
        flat.extend(o.legs or [])
    fills = sorted([o for o in flat if o.filled_at and o.filled_avg_price], key=lambda o: o.filled_at)
    buy_px = {}
    buys_today, sells_today = [], []
    for o in fills:
        side = o.side.value if hasattr(o.side, "value") else str(o.side)
        if side == "buy":
            buy_px[o.symbol] = float(o.filled_avg_price)
            if o.filled_at >= day_start:
                buys_today.append(o)
        elif o.filled_at >= day_start:
            sells_today.append((o, buy_px.get(o.symbol)))

    buy_reasons = _csv_reasons(name, "BUY")
    sell_reasons = _csv_reasons(name, "SELL")
    lines = [f"\n━━ {STRAT_AR[name]} ━━"]
    wins = losses = 0
    realized = 0.0
    for o in buys_today:
        lines.append(f"🟢 اشترى {o.symbol}: {float(o.filled_qty):g} سهم × ${float(o.filled_avg_price):.2f}\n"
                     f"   ليه؟ {_buy_reason_ar(name, buy_reasons.get(o.symbol, ''))}")
    for o, entry in sells_today:
        px, qty = float(o.filled_avg_price), float(o.filled_qty)
        otype = (o.order_type.value if hasattr(o.order_type, "value") else str(o.order_type)) if o.order_type else ""
        why = EXIT_AR.get(otype) if otype in ("limit", "stop") else \
            EXIT_AR.get(sell_reasons.get(o.symbol, "") or (sell_reasons.get("ALL", "")), "قفل الصفقة")
        if entry:
            pnl = (px - entry) * qty
            realized += pnl
            wins, losses = (wins + 1, losses) if pnl >= 0 else (wins, losses + 1)
            pnl_txt = f"{pnl:+,.0f}$ ({(px / entry - 1) * 100:+.2f}%) — دخل ${entry:.2f} خرج ${px:.2f}"
        else:
            pnl_txt = f"خرج ${px:.2f}"
        lines.append(f"{'✅' if entry and px >= entry else '❌'} باع {o.symbol}: {pnl_txt}\n   السبب: {why}")
    if not buys_today and not sells_today and is_stopped:
        lines.append("الاستراتيجية دي متوقفة، فمفيش صفقات جديدة. الرصيد والصفقات القديمة محفوظين.")
    elif not buys_today and not sells_today:
        lines.append("مفيش صفقات النهارده — الشروط ماتحققتش في ولا سهم (ده طبيعي، البوت بيستنى فرصة واضحة).")
    if sells_today:
        lines.append(f"الحصيلة: {wins} كسبانة / {losses} خسرانة — صافي {realized:+,.0f}$")

    held = tc.get_all_positions()
    if held:
        lines.append("📂 لسه مفتوح:")
        for p in held:
            lines.append(f"   {p.symbol}: {float(p.qty):g} سهم | دخل ${float(p.avg_entry_price):.2f} "
                         f"| دلوقتي ${float(p.current_price):.2f} | {float(p.unrealized_pl):+,.0f}$ "
                         f"({float(p.unrealized_plpc) * 100:+.2f}%)")
    touched = {o.symbol for o in buys_today} | {o.symbol for o, _ in sells_today} | {p.symbol for p in held}
    return lines, touched


def detailed_report(today_ny):
    from zoneinfo import ZoneInfo
    from common import load_config, trading_client
    cfg = load_config()
    day_start = dt.datetime.combine(today_ny, dt.time(0, 0), ZoneInfo("America/New_York")).astimezone(dt.timezone.utc)
    lines, touched = [f"📒 تفاصيل صفقات {today_ny}"], set()
    from common import accounts, stopped
    for acct, label in accounts(cfg):
        sec, t = strategy_section(label, trading_client(acct), day_start, stopped(cfg, label))
        lines += sec
        touched |= t
    news = _news(touched, day_start - dt.timedelta(hours=12))
    if news:
        lines.append("\n📰 أخبار الأسهم دي:")
        for sym, heads in news.items():
            for h in heads:
                lines.append(f"• {sym}: {h}")
    lines.append("\n💡 القاعدة: الصفقة الخسرانة بوقف خسارة صغير مش غلطة — دي الحماية شغالة. "
                 "المهم إن مجموع المكسب أكبر من مجموع الخسارة على المدى.")
    return "\n".join(lines)
