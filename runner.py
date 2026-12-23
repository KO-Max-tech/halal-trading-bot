"""Session runner: one GitHub job stays alive through the US session and runs the
strategies itself, so late/dropped GitHub cron triggers no longer cost a trading day.
Intraday every 5 min (while enabled), swing/momentum every 60 min. Stops at market close or before GitHub's 6h job cap."""
import os
import time

import requests

from bot import renew_stops, run_intraday, run_momentum, run_swing
from common import load_config, load_whitelist, telegram, trading_client

MAX_RUNTIME = 5 * 3600 + 40 * 60   # stay under GitHub's 6h job limit
MAX_WAIT_FOR_OPEN = 4 * 3600 + 30 * 60  # GitHub crons fire hours late: a run that starts early waits up to 4.5h, then chains


def chain_next_run():
    """Start a fresh session run before GitHub's 6h job cap (GITHUB_TOKEN may dispatch workflow_dispatch)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        return False
    r = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/bot.yml/dispatches",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"ref": "main", "inputs": {"task": "session"}}, timeout=20)
    print(f"chain dispatch: {r.status_code}")
    return r.status_code == 204


def notify(text):
    """Status ping to Khaled; never let Telegram trouble stop the session."""
    try:
        telegram(text)
    except Exception as e:  # noqa: BLE001
        print(f"[notify failed] {e}")


def dubai(ts):
    from zoneinfo import ZoneInfo
    return ts.astimezone(ZoneInfo("Asia/Dubai")).strftime("%H:%M")


def live_snapshot():
    """Rebuild the trade journal page mid-session and push it, so the page is never more than an hour old."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    import subprocess
    try:
        import build_html
        import journal
        journal.build()
        build_html.build()
        sh = lambda *a: subprocess.run(list(a), capture_output=True, text=True, timeout=120)
        sh("git", "config", "user.name", "bot")
        sh("git", "config", "user.email", "bot@users.noreply.github.com")
        sh("git", "add", "logs/")
        if sh("git", "diff", "--cached", "--quiet").returncode == 0:
            return
        sh("git", "commit", "-m", "live update")
        for _ in range(3):
            if sh("git", "pull", "--rebase", "-X", "theirs").returncode == 0 and sh("git", "push").returncode == 0:
                return print("live snapshot pushed")
            sh("git", "rebase", "--abort")
            time.sleep(10)
    except Exception as e:  # noqa: BLE001 — never let the page stop the trading loop
        print(f"[live snapshot error] {e}")


def main():
    cfg = load_config()
    syms = load_whitelist(cfg)
    clock_client = trading_client("intraday")
    start = time.time()

    clock = None
    for attempt in range(4):  # Alpaca's paper API sometimes times out (often during weekend maintenance)
        try:
            clock = clock_client.get_clock()
            break
        except Exception as e:  # noqa: BLE001
            print(f"[alpaca clock error, try {attempt + 1}] {e}")
            time.sleep(30)
    if clock is None:
        from zoneinfo import ZoneInfo
        import datetime as _dt
        if _dt.datetime.now(ZoneInfo("America/New_York")).weekday() >= 5:
            return print("Alpaca unreachable on a weekend — market is closed anyway, nothing to do")
        notify("⚠️ Alpaca مش بيرد دلوقتي، والبوت مقدرش يبدأ. هيحاول تاني مع المنبه الجاي.")
        raise SystemExit(1)
    if not clock.is_open:
        wait = (clock.next_open - clock.timestamp).total_seconds()
        if wait > MAX_WAIT_FOR_OPEN:
            # tell Khaled once on a market holiday (the 17:15-17:20 Dubai start), not on every backup cron
            from zoneinfo import ZoneInfo
            now_dxb = clock.timestamp.astimezone(ZoneInfo("Asia/Dubai"))
            if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and now_dxb.hour == 17 and now_dxb.weekday() < 5 \
                    and clock.next_open.date() != clock.timestamp.date():
                notify("😴 السوق الأمريكي قافل النهارده (أجازة). البوت مش هيتداول، "
                       f"وهيرجع يشتغل أول ما السوق يفتح ({clock.next_open.astimezone(ZoneInfo('Asia/Dubai')):%d/%m %H:%M} دبي).")
            return print(f"market opens in {wait/3600:.1f}h — nothing to do")
        notify(f"🟢 البوت صحي ومستني فتح السوق الساعة {dubai(clock.next_open)} دبي. هيقفل الساعة {dubai(clock.next_close)} دبي.")
        print(f"waiting {wait/60:.0f} min for the open")
        time.sleep(max(wait, 0) + 60)

    else:
        notify(f"🟢 البوت شغال والسوق مفتوح، وهيكمّل لحد الإغلاق الساعة {dubai(clock.next_close)} دبي.")

    last_swing, last_snap, errors, stops_due, change_due = 0.0, time.time(), 0, False, False
    while True:
        if time.time() - start >= MAX_RUNTIME:
            if clock_client.get_clock().is_open:
                if chain_next_run():
                    notify("🔁 الجلسة قرّبت من حد الـ ٦ ساعات بتاع GitHub، فشغّلت نسخة جديدة تكمّل لحد الإغلاق.")
                    return print("runtime cap reached — next run chained, it continues the session")
                # couldn't chain: keep the intraday rule (never hold overnight) before leaving
                if cfg["strategies"]["intraday"]["enabled"]:
                    clock_client.close_all_positions(cancel_orders=True)
                    notify("⚠️ الجلسة وقفت قبل الإغلاق ومقدرتش تكمّل — قفلت صفقات Intraday احتياطي.")
                else:
                    notify("⚠️ الجلسة وقفت قبل الإغلاق ومقدرتش تكمّل. أسهم Momentum ووقف الحماية بتاعها زي ما هما.")
            break
        if not clock_client.get_clock().is_open:
            print("market closed — session done")
            break
        jobs = [("intraday", run_intraday)]
        if time.time() - last_swing >= 3600:
            if cfg["strategies"]["swing"]["enabled"]:
                jobs.append(("swing", run_swing))
            if cfg["strategies"].get("momentum", {}).get("enabled"):
                jobs.append(("momentum", run_momentum))
                stops_due = True  # after the monthly change, so new buys are seen
            last_swing = time.time()
        elif change_due:  # the monthly change is unfinished: a sale or a buy is still waiting
            jobs.append(("momentum", run_momentum))
            stops_due = True  # a stock whose sale failed must get its stop back
        change_due = False
        if stops_due:  # hourly, or every loop while a stock is waiting for its stop
            jobs.append(("momentum", renew_stops))
        for name, fn in jobs:
            if not cfg["strategies"][name]["enabled"]:
                continue
            try:
                result = fn(cfg, syms)
                if fn is run_momentum:
                    change_due = bool(result)
                if fn is renew_stops:
                    stops_due = bool(result)
            except Exception as e:  # keep the session alive; alert at most 3 times
                errors += 1
                print(f"[{name} error] {e}")
                if errors <= 3:
                    notify(f"⚠️ مشكلة في {name}: {e}\nالبوت لسه شغال وبيحاول تاني بعد ٥ دقايق.")
        if time.time() - last_snap >= 3600:
            live_snapshot()
            last_snap = time.time()
        time.sleep(300)

    # send the daily report right after the session, so it no longer depends on a GitHub cron
    if not clock_client.get_clock().is_open:
        try:
            import report
            report.main()
        except Exception as e:
            print(f"[report error] {e}")
            notify(f"⚠️ الريبورت ماطلعش: {e}")


if __name__ == "__main__":
    main()
