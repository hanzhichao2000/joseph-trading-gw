from dataclasses import replace
from datetime import timedelta

from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts, command


def test_open_before_received():
    feed = Feed()
    gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
    bar = Bar()
    feed.push(bar)
    list(gateway.poll())
    gateway.submit(command("first"))
    list(gateway.poll())
    later = replace(bar, timestamp=bar.timestamp + timedelta(minutes=1))
    feed.push(later)
    gateway.submit(command("second", as_of=later.timestamp))
    reports = list(gateway.poll())
    assert [(r.order_id, r.kind.value) for r in reports] == [
        ("first", "placed"),
        ("first", "fill"),
        ("second", "received"),
    ]
