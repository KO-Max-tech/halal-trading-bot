"""Test branch only, READ-ONLY: how Alpaca lists the live protective stops."""
from common import trading_client
from alpaca.trading.enums import QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest
v = lambda x: str(getattr(x, "value", x))  # noqa: E731
def show(tag, os_, depth=0):
    for o in os_:
        print(tag, "  " * depth, o.symbol, v(o.side), v(o.type), v(o.order_class), v(o.status), "qty", o.qty, "stop", o.stop_price, "tif", v(o.time_in_force),
              "created", str(o.created_at)[:16], "submitted", str(o.submitted_at)[:16], "expires", str(o.expires_at)[:16], "legs", len(o.legs or []))
        show(tag, o.legs or [], depth + 1)
tc = trading_client("swing")
for p in tc.get_all_positions():
    print("POS", p.symbol, p.qty, "available", p.qty_available, "avg", p.avg_entry_price, "now", p.current_price)
for nested in (False, True):
    show(f"OPEN nested={nested}", tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, nested=nested, limit=100)))
    show(f"OPEN LLY nested={nested}", tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=["LLY"], nested=nested)))
show("ALL TSLA", tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, symbols=["TSLA"], nested=False, limit=50)))
print("INTRADAY open positions", len(trading_client("intraday").get_all_positions()), "orders", len(trading_client("intraday").get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))))
