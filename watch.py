"""Watch-only tracker for stocks in watchlist.yaml (never trades). Plain-Arabic Telegram after US close."""
import datetime as dt

import yaml

from common import ROOT, data_client, telegram


def word(x):
    return f"طلع {x:.1f}%" if x >= 0 else f"نزل {abs(x):.1f}%"


def main():
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    watch = yaml.safe_load(open(ROOT / "watchlist.yaml", encoding="utf-8")) or {}
    dc = data_client("swing")
    lines = ["👀 أسهم المتابعة (مش بنتداول فيها)"]
    for sym, info in watch.items():
        try:
            df = dc.get_stock_bars(StockBarsRequest(symbol_or_symbols=sym, timeframe=TimeFrame.Day,
                                                    start=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=40),
                                                    feed=DataFeed.IEX)).df
        except Exception as e:
            lines.append(f"\n{info['name']} ({sym}): ماقدرتش أجيب السعر ({e})")
            continue
        c = df["close"].droplevel(0).dropna() if not df.empty else df.get("close")
        if df.empty or c.empty:  # brand-new listing: no daily bar yet → use the latest trade
            try:
                from alpaca.data.requests import StockLatestTradeRequest
                t = dc.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=sym, feed=DataFeed.IEX))[sym]
                px, ref = float(t.price), float(info["ref_price"])
                lines.append(f"\n{info['name']} ({sym}) — آخر سعر ${px:,.2f}\n"
                             f"من {info['ref_label']} ${ref:g}: {word((px / ref - 1) * 100)}.\n"
                             f"لو كنت اشتريت بـ ١٠٠٠$ بسعر الطرح، كانوا بقوا {1000 * px / ref:,.0f}$.")
            except Exception:
                lines.append(f"\n{info['name']} ({sym}): لسه ماحصلش أول تداول")
            continue
        last, ref = float(c.iloc[-1]), float(info["ref_price"])
        day = (last / float(c.iloc[-2]) - 1) * 100 if len(c) > 1 else (last / float(df["open"].iloc[0]) - 1) * 100
        since = (last / ref - 1) * 100
        lines.append(f"\n{'🟢' if day >= 0 else '🔴'} {info['name']} ({sym}) — ${last:,.2f}\n"
                     f"النهارده {word(day)}.\n"
                     f"من {info['ref_label']} ${ref:g}: {word(since)}.\n"
                     f"لو كنت اشتريت بـ ١٠٠٠$ بسعر الطرح، كانوا بقوا {1000 * last / ref:,.0f}$.")
    telegram("\n".join(lines))


if __name__ == "__main__":
    main()
