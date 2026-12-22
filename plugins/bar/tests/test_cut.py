from dataclasses import replace
from datetime import timedelta

from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts, command


def test_cut():
    outcomes = []
    for price in (100, 102):
        feed = Feed()
        gateway = BarGateway(feed, cost_inputs=ZeroCosts(), fill_timing="next_open")
        bar = Bar()
        feed.push(bar)
        list(gateway.poll())
        cmd = command()
        gateway.submit(cmd)
        received = list(gateway.poll())
        feed.push(replace(bar, timestamp=bar.timestamp + timedelta(minutes=1), open=price))
        outcomes.append((cmd, received, list(gateway.poll())))
    assert outcomes[0][:2] == outcomes[1][:2]
    assert outcomes[0][2][-1].price != outcomes[1][2][-1].price
