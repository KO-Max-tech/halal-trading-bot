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
                                            start=start, feed=DataFeed.IEX)).df
    c = df["close"]
    return (c.iloc[-1] / c.iloc[0] - 1) * 100 if len(c) > 1 else 0.0


def main():
    cfg = load_config()
    today = dt.date.today().isoformat()
    lines = [f"📊 ريبورت {today}"]
    bench = benchmark_return(cfg)
    for name in ("swing", "intraday"):
        if not cfg["strategies"][name]["enabled"]:
            continue
        tc = trading_client(name)
        a = tc.get_account()
        eq, last = float(a.equity), float(a.last_equity)
        day = eq - last
        total = (eq / cfg["starting_equity"] - 1) * 100
        npos = len(tc.get_all_positions())
        log_row("equity", {"date": today, "strategy": name, "equity": round(eq, 2),
                           "day_pnl": round(day, 2), "total_pct": round(total, 2),
                           "benchmark_pct": round(bench, 2), "open_positions": npos})
        lines.append(f"\n{name.upper()}\nالرصيد: ${eq:,.0f}\nاليوم: {day:+,.0f}$\n"
                     f"من البداية: {total:+.2f}% | {cfg['benchmark']}: {bench:+.2f}%\nصفقات مفتوحة: {npos}")
    lines.append("\n(فلوس وهمية — تجربة)")
    telegram("\n".join(lines))


if __name__ == "__main__":
    main()
