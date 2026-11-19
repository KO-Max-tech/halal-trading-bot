"""Samsung Electronics daily tracker (separate from the trading bot — read-only, never trades).
Price of 005930.KS vs KOSPI + news split into Mobile (MX) first, then Semiconductors (DS)."""
import datetime as dt
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests
import yfinance as yf

from common import telegram

MOBILE_Q = ['Samsung Galaxy', 'Samsung smartphone shipments', 'Samsung "Mobile eXperience" OR "MX division"',
            'Samsung foldable Fold Flip', 'One UI Samsung']
CHIP_Q = ['Samsung HBM', 'Samsung foundry OR memory chips']
MOBILE_WORDS = ("galaxy", "smartphone", "phone", "fold", "flip", "one ui", "mobile", "mx ", "tablet", "wearable")


def pct(a, b):
    return (a / b - 1) * 100 if b else 0.0


def price_block():
    h = yf.Ticker("005930.KS").history(period="1y", auto_adjust=False).dropna(subset=["Close"])
    k = yf.Ticker("^KS11").history(period="10d").dropna(subset=["Close"])
    if h.empty:
        return "⚠️ ماقدرتش أجيب سعر السهم النهارده."
    c = h["Close"]
    last = c.iloc[-1]
    ytd = c[c.index.year == c.index[-1].year]
    kospi = pct(k["Close"].iloc[-1], k["Close"].iloc[-2]) if len(k) > 1 else 0.0
    day = pct(last, c.iloc[-2])
    trend = "🟢" if day >= 0 else "🔴"
    def word(x):
        return f"طلع {x:.1f}%" if x >= 0 else f"نزل {abs(x):.1f}%"
    return (f"{trend} سهم سامسونج — {c.index[-1].date()}\n"
            f"السهم النهارده {word(day)}، والسوق الكوري كله {word(kospi)}.\n"
            f"آخر أسبوع {word(pct(last, c.iloc[-6]))}، وآخر شهر {word(pct(last, c.iloc[-22]))}، "
            f"ومن أول السنة {word(pct(last, ytd.iloc[0]))}.\n"
            f"(السعر: {last:,.0f} وون — وحركته أغلبها بسبب الرقائق مش الموبايلات)")


def news(queries, hours=30, limit=5, mobile_filter=False):
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    seen, out = set(), []
    for q in queries:
        url = f"https://news.google.com/rss/search?q={quote(q)}&hl=en-US&gl=US&ceid=US:en"
        try:
            root = ET.fromstring(requests.get(url, timeout=20).content)
        except Exception as e:
            print(f"[news error] {q}: {e}")
            continue
        for it in root.iter("item"):
            title = it.findtext("title", "").rsplit(" - ", 1)[0].strip()
            try:
                when = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                continue
            key = title.lower()[:70]
            if when < since or key in seen:
                continue
            if mobile_filter and not any(w in title.lower() for w in MOBILE_WORDS):
                continue
            seen.add(key)
            out.append((when, title))
    return [t for _, t in sorted(out, reverse=True)[:limit]]


def main():
    # Daily price only, in plain Arabic. The sales/news analysis (in Arabic, with its effect on
    # the MX bonus) comes from a separate Claude scheduled task, because raw English headlines
    # were not useful.
    telegram(price_block() + "\n\n📱 تحليل مبيعات الموبايلات وتأثيرها على البونص بيوصلك في تطبيق Claude.")


if __name__ == "__main__":
    main()
