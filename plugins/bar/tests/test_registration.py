import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from joseph_trading_gw_bar.cash import CashBarGateway

from joseph_trading_gw import GatewayError, discover_cash_gateways, discover_gateways, open_session

from .test_placement import Bar, Feed, command
from .test_structured_costs import Costs


def test_registered_name_discovery_and_report_identity(monkeypatch):
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    entries = project["project"]["entry-points"]

    def entry_points(*, group):
        return [EntryPoint(name, value, group) for name, value in entries.get(group, {}).items()]

    monkeypatch.setattr("joseph_trading_gw.host.entry_points", entry_points)
    assert "NaiveBarGateway" in discover_gateways()
    assert "gw-bar" not in discover_gateways()
    assert discover_cash_gateways()["CashBarGateway"] is CashBarGateway
    with pytest.raises(GatewayError, match="unknown gateway"):
        open_session("gw-bar", fill_timing="same_close")
    feed = Feed()
    session = open_session(
        "NaiveBarGateway", feed=feed, cost_inputs=Costs(), fill_timing="same_close"
    )
    feed.push(Bar())
    session.submit(command(quantity=2))
    reports = list(session.reports())
    assert reports
    assert {report.gateway_id for report in reports} == {"NaiveBarGateway"}


def test_session_rejects_overridden_gateway_identity(monkeypatch):
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    entries = project["project"]["entry-points"]["joseph_trading_gw.gateways"]
    monkeypatch.setattr(
        "joseph_trading_gw.host.entry_points",
        lambda *, group: [EntryPoint(name, value, group) for name, value in entries.items()],
    )
    for gateway_id in ("gw-bar", "other"):
        with pytest.raises(GatewayError, match="NaiveBarGateway"):
            open_session(
                "NaiveBarGateway",
                feed=Feed(),
                cost_inputs=Costs(),
                gateway_id=gateway_id,
                fill_timing="same_close",
            )
