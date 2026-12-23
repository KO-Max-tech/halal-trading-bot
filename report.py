"""Daily report after US close: P&L per strategy vs the Islamic ETF benchmark → Telegram + logs/equity.csv"""
import datetime as dt

from common import data_client, load_config, log_row, telegram, trading_client


def benchmark_return(cfg):
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    dc = data_client("swing")
    start = dt.datetime.fromisoformat(cfg["start_date"]).replace(tzinfo=dt.timezone.utc)
    df = dc.get_stock_bars(StockBarsRequest(symbol_or_symbols=cfg["benchmark"], timeframe=TimeFrame.Day,
                                            start=start - dt.timedelta(days=10), feed=DataFeed.IEX)).df
    if df.empty or "close" not in df:
        return 0.0
    c = df["close"].droplevel(0) if isinstance(df.index, __import__("pandas").MultiIndex) else df["close"]
    before = c[c.index < start]
    base = before.iloc[-1] if len(before) else c.iloc[0]  # last close before the trial started
    return (c.iloc[-1] / base - 1) * 100


def last_session_date():
    """Most recent trading day whose session has started (works after midnight NY too)."""
    from zoneinfo import ZoneInfo
    from alpaca.trading.requests import GetCalendarRequest
    ny = ZoneInfo("America/New_York")
    now = dt.datetime.now(ny)
    cal = trading_client("swing").get_calendar(GetCalendarRequest(start=now.date() - dt.timedelta(days=10),
                                                                  end=now.date()))
    started = [c.date for c in cal if dt.datetime.combine(c.date, c.open.time() if hasattr(c.open, "time") else c.open, ny) <= now]
    return started[-1] if started else now.date()


def main():
    try:
        _main()
    finally:  # HTML journal page, even when the Telegram report was already sent
        try:
            import build_html
            build_html.build()
        except Exception as e:  # noqa: BLE001
            print(f"[html error] {e}")


def _main():
    book = {}
    try:  # trade journal for the HTML report; never block the Telegram report
        import journal
        book = journal.build()
    except Exception as e:  # noqa: BLE001
        print(f"[journal error] {e}")
    cfg = load_config()
    from zoneinfo import ZoneInfo
    from common import LOGS
    today = last_session_date().isoformat()  # the session this report covers
    eq_log = LOGS / "equity.csv"
    if eq_log.exists() and any(l.startswith(today + ",") for l in eq_log.read_text().splitlines()):
        return print(f"report for {today} already sent")
    lines = [f"📊 ريبورت {today}"]
    bench = benchmark_return(cfg)
    from common import accounts, stopped
    for name, label in accounts(cfg):
        tc = trading_client(name)
        a = tc.get_account()
        eq, last = float(a.equity), float(a.last_equity)
        day = eq - last
        total = (eq / cfg["starting_equity"] - 1) * 100
        npos = len(tc.get_all_positions())
        log_row("equity", {"date": today, "strategy": name, "equity": round(eq, 2),
                           "day_pnl": round(day, 2), "total_pct": round(total, 2),
                           "benchmark_pct": round(bench, 2), "open_positions": npos})
        off = " (متوقفة، مفيش صفقات جديدة)" if stopped(cfg, label) else ""
        lines.append(f"\n{label.upper()}{off}\nالرصيد: ${eq:,.0f}\nاليوم: {day:+,.0f}$\n"
                     f"من البداية: {total:+.2f}% | {cfg['benchmark']}: {bench:+.2f}%\nصفقات مفتوحة: {npos}")
    lines.append("\n(فلوس وهمية — تجربة)")
    telegram("\n".join(lines))
    try:
        from details import detailed_report
        text = detailed_report(dt.date.fromisoformat(today))
        for i in range(0, len(text), 3800):  # Telegram message limit
            telegram(text[i:i + 3800])
    except Exception as e:  # the summary already went out; don't fail the run over details
        print(f"[details error] {e}")
        telegram(f"⚠️ التفاصيل ماطلعتش النهارده: {e}")
    try:
        from purification import message
        telegram(message(book["purification"]) if book.get("purification") else "⚠️ حسبة التطهير ماطلعتش النهارده.")
    except Exception as e:  # noqa: BLE001
        print(f"[purification message error] {e}")


if __name__ == "__main__":
    main()
