"""Test branch only, READ-ONLY: the new stop check against the real account. Any write raises."""
import datetime as dt
import bot
from common import load_config, trading_client
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import StopOrderRequest
tc = trading_client("swing")
def no(*a, **k): raise SystemExit("write attempted")
tc.submit_order = tc.cancel_order_by_id = tc.cancel_orders = tc.close_position = tc.close_all_positions = tc.replace_order_by_id = no
cfg = load_config(); days = cfg["strategies"]["momentum"]["renew_stop_days_before"]
U = dt.timezone.utc
for p in tc.get_all_positions():
    out = []
    for now in (dt.datetime.now(U), dt.datetime(2027, 2, 19, 15, tzinfo=U), dt.datetime(2027, 2, 22, 15, tzinfo=U)):
        st, pos, orders, live = bot._stop_state(tc, p.symbol, now, days)
        out.append(f"{now:%d %b}={st}")
    print("STATE", p.symbol, *out, "stop", live[0].stop_price, "orders", len(orders))
r = StopOrderRequest(symbol="LLY", qty=14, side=OrderSide.SELL, time_in_force=TimeInForce.GTC, stop_price=1045.88)
print("STATE request built, not sent:", r.to_request_fields())
