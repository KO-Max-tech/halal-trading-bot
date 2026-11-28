"""Builds logs/backtest.html from logs/backtest.json (python build_backtest_html.py)."""
import json

from common import LOGS, ROOT

data = json.loads((LOGS / "backtest.json").read_text(encoding="utf-8"))
blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
html = (ROOT / "backtest_template.html").read_text(encoding="utf-8").replace("/*DATA*/null", blob, 1)
(LOGS / "backtest.html").write_text(html, encoding="utf-8")
print("backtest.html written")
