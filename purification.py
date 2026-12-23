"""Purification (تطهير): how much would be given away for the companies' interest income, if the money were real.
A calculation, not a fatwa. Read-only: it never touches orders, equity or P/L.

Two methods, side by side:
1. AAOIFI Shariah Standard 21, clause 3/4/6 (main): company interest income / number of shares x shares owned at the
   END of the company's financial year. Due whether or not there was a dividend or a profit; not due on shares sold
   before that date. https://documents.pse.com.ph/wp-content/uploads/sites/15/2021/04/AAOIFI-Sharia-Standard-No-21-Financial-Paper-1.pdf
2. Dividends + gains (recommended by Zoya's advisors): interest / revenue x (dividends + realised gains). Losing
   trades count as zero and are not netted. https://blog.zoya.finance/stock-purification-guide
Only interest income is covered: other impermissible revenue is not published per company in a free source."""
import datetime as dt
from zoneinfo import ZoneInfo

import yaml

from common import ROOT, keys

NY = ZoneInfo("America/New_York")
START = dt.date(2026, 11, 18)


def _day(iso):
    return dt.datetime.fromisoformat(iso).astimezone(NY).date()


def load_ratios():
    return yaml.safe_load((ROOT / "purification.yaml").read_text(encoding="utf-8"))


def fetch_dividends(symbols, today):
    """[(symbol, ex-date, $ per share)] from Alpaca. The paper account itself never receives dividends."""
    from alpaca.data.enums import CorporateActionsType
    from alpaca.data.historical.corporate_actions import CorporateActionsClient
    from alpaca.data.requests import CorporateActionsRequest
    k, s = keys("swing")
    got = CorporateActionsClient(k, s).get_corporate_actions(CorporateActionsRequest(
        symbols=sorted(symbols), types=[CorporateActionsType.CASH_DIVIDEND], start=START, end=today))
    return [(d.symbol, d.ex_date, float(d.rate)) for d in got.data.get("cash_dividends", [])]


def compute(trades, open_pos, today, dividends, ratios):
    """`dividends` None = could not be read (shown as missing, never as zero)."""
    lots = [{"s": t["symbol"], "qty": t["qty"], "in": _day(t["entry_time"]),
             "out": _day(t["exit_time"]) if t.get("exit_time") else None, "gain": max(t["pnl"], 0) if t.get("exit_time") else 0}
            for t in trades + open_pos]
    rows, missing = [], []
    for sym in sorted({x["s"] for x in lots}):
        mine, r = [x for x in lots if x["s"] == sym], ratios["stocks"].get(sym, {})
        now = sum(x["qty"] for x in mine if x["out"] is None)
        gains = sum(x["gain"] for x in mine)
        divs = None if dividends is None else sum(
            rate * x["qty"] for s, ex, rate in dividends if s == sym for x in mine
            if x["in"] < ex and (x["out"] is None or x["out"] >= ex))
        row = {"symbol": sym, "qty_now": now, "gains": round(gains, 2), "dividends": None if divs is None else round(divs, 2),
               "fy": r.get("fy")}
        if r.get("interest_m") is None or not r.get("revenue_m") or not r.get("shares_m"):
            missing.append(sym)
            rows.append({**row, "missing": True})
            continue
        ps, pct = r["interest_m"] / r["shares_m"], r["interest_m"] / r["revenue_m"]
        ends = [dt.date.fromisoformat(d) for d in r["fy_ends"]]
        due = sum(ps * x["qty"] for e in ends if e < today for x in mine
                  if x["in"] <= e and (x["out"] is None or x["out"] > e))
        nxt = next((e for e in ends if e >= today), None)
        rows.append({**row, "missing": False, "per_share": round(ps, 4), "pct": round(pct * 100, 2), "due": round(due, 2),
                     "next_end": nxt.isoformat() if nxt else None, "if_held": round(ps * now, 2),
                     "div_gain": round(pct * (gains + (divs or 0)), 2)})
    ok = [r for r in rows if not r["missing"]]
    return {"checked": ratios["checked"], "rows": rows, "missing": missing, "dividends_known": dividends is not None,
            "due": round(sum(r["due"] for r in ok), 2), "if_held": round(sum(r["if_held"] for r in ok), 2),
            "div_gain": round(sum(r["div_gain"] for r in ok), 2)}


def build(trades, open_pos):
    today = dt.datetime.now(NY).date()
    syms = {t["symbol"] for t in trades + open_pos}
    try:
        dividends = fetch_dividends(syms, today) if syms else []
    except Exception as e:  # noqa: BLE001
        print(f"[dividends error] {type(e).__name__}: {e}")
        dividends = None
    return compute(trades, open_pos, today, dividends, load_ratios())


def message(p):
    """Arabic lines for the daily Telegram report."""
    d = lambda iso: f"{int(iso[8:])}/{int(iso[5:7])}/{iso[:4]}"  # noqa: E731
    out = ["🧾 التطهير (دخل الفوايد جوه الشركات)", "رقم توضيحي: الفلوس وهمية، فمفيش حاجة عليك تخرّجها دلوقتي.",
           f"\nمعيار AAOIFI: ${p['due']:.2f} لحد النهارده",
           f"ولو الأسهم المفتوحة فضلت لحد نهاية سنة كل شركة: ${p['if_held']:.2f}",
           f"طريقة التوزيعات والأرباح (Zoya): ${p['div_gain']:.2f}\n"]
    for r in p["rows"]:
        if r["missing"]:
            out.append(f"• {r['symbol']}: ناقص، دخل الفوايد مش معلن")
        elif r["qty_now"] or r["due"] or r["div_gain"]:
            tail = f" | لو فضل لحد {d(r['next_end'])}: ${r['if_held']:.2f}" if r["qty_now"] and r["next_end"] else ""
            out.append(f"• {r['symbol']}: AAOIFI ${r['due']:.2f}{tail} | توزيعات وأرباح ${r['div_gain']:.2f}")
    if p["missing"]:
        out.append(f"\n⚠️ المجموع من غير {'، '.join(p['missing'])}.")
    if not p["dividends_known"]:
        out.append("⚠️ التوزيعات ماتقرتش النهارده، فطريقة Zoya محسوبة من الأرباح بس.")
    out.append("حساب مش فتوى.")
    return "\n".join(out)
