"""Shared helpers: config, shariah filter, clients, indicators, logging, Telegram."""
import csv
import datetime as dt
import os
import sys
from pathlib import Path

import pandas as pd
import requests
import yaml

ROOT = Path(__file__).parent
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)


def load_config():
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if cfg["mode"] != "paper":
        sys.exit("STOP: mode must stay 'paper' during the trial period.")
    if cfg["risk"]["use_margin"] or cfg["risk"]["allow_short"]:
        sys.exit("STOP: margin and short selling are not allowed.")
    return cfg


def load_whitelist(cfg, today=None):
    """Return verified halal symbols, or exit if the list is stale/unverified."""
    today = today or dt.date.today()
    path = ROOT / cfg["shariah"]["whitelist_file"]
    symbols, verified = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.lower().startswith("# verified:"):
            try:
                verified = dt.date.fromisoformat(line.split(":", 1)[1].split()[0])
            except ValueError:
                verified = None
        elif line and not line.startswith("#"):
            symbols.append(line.upper())
    if verified is None:
        sys.exit("STOP: shariah whitelist not verified. Check it on Musaffa/Zoya and set '# verified: YYYY-MM-DD'.")
    age = (today - verified).days
    if age > cfg["shariah"]["max_verify_age_days"]:
        sys.exit(f"STOP: shariah whitelist verified {age} days ago. Re-check it (quarterly).")
    return symbols


def accounts(cfg):
    """(paper account, strategy label) pairs the reports cover. Momentum runs on the swing account.
    Intraday stays listed after it was stopped: its balance and closed trades are part of the trial's
    $200,000 start, so dropping it would shift every total. What trades is decided by `enabled` only."""
    st = cfg["strategies"]
    out = []
    if st.get("momentum", {}).get("enabled"):
        out.append(("swing", "momentum"))
    elif st["swing"]["enabled"]:
        out.append(("swing", "swing"))
    out.append(("intraday", "intraday"))
    return out


def stopped(cfg, strategy):
    return not cfg["strategies"].get(strategy, {}).get("enabled", False)


def keys(strategy):
    p = strategy.upper()
    return os.environ[f"{p}_KEY"], os.environ[f"{p}_SECRET"]


def trading_client(strategy):
    from alpaca.trading.client import TradingClient
    k, s = keys(strategy)
    return TradingClient(k, s, paper=True)  # paper hard-coded on purpose


def data_client(strategy):
    from alpaca.data.historical import StockHistoricalDataClient
    k, s = keys(strategy)
    return StockHistoricalDataClient(k, s)


# ---------- indicators ----------
def sma(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n).mean()


def rsi(series: pd.Series, n: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss.replace(0, 1e-12)
    return 100 - 100 / (1 + rs)


# ---------- risk ----------
def daily_loss_hit(account, limit_pct):
    equity, last = float(account.equity), float(account.last_equity)
    return last > 0 and (equity - last) / last <= -limit_pct


def position_qty(account, price, max_pct):
    """Whole shares, cash only (no margin)."""
    budget = min(float(account.equity) * max_pct, float(account.cash))
    return int(budget // price) if price > 0 else 0


# ---------- logging / telegram ----------
def log_row(name, row: dict):
    path = LOGS / f"{name}.csv"
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if new:
            w.writeheader()
        w.writerow(row)


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[telegram skipped]\n" + text)
        return
    r = requests.post(f"https://api.telegram.org/bot{token.strip()}/sendMessage",
                      json={"chat_id": chat.strip(), "text": text}, timeout=20)
    if not r.ok:
        print(f"[telegram error] {r.status_code}: {r.json().get('description')}")
        r.raise_for_status()
