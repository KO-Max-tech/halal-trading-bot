"""Builds logs/report.html (the trade journal page) from logs/journal.json + logs/equity.csv."""
import csv
import json

from common import LOGS, ROOT, load_config


def build():
    cfg = load_config()
    data = json.loads((LOGS / "journal.json").read_text(encoding="utf-8"))
    eq = LOGS / "equity.csv"
    if eq.exists():  # always the freshest equity rows (journal is written before today's row)
        with open(eq, encoding="utf-8") as f:
            data["equity"] = list(csv.DictReader(f))
    data["params"] = {**cfg["strategies"]["intraday"], **cfg["strategies"]["swing"]}
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = (ROOT / "report_template.html").read_text(encoding="utf-8").replace("/*DATA*/null", blob, 1)
    (LOGS / "report.html").write_text(html, encoding="utf-8")
    print(f"report.html: {len(data['trades'])} trades")


if __name__ == "__main__":
    build()
