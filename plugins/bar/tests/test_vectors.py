import hashlib
import json
from datetime import datetime
from pathlib import Path

from joseph_api.execution import OrderCommand
from joseph_trading_gw_bar import BarGateway

from .test_placement import Bar, Feed, ZeroCosts


def test_bar_004():
    vector = json.loads((Path(__file__).parent / "vectors/bar-004.json").read_text())
    feed = Feed()
    gateway = BarGateway(
        feed,
        cost_inputs=ZeroCosts(),
        participation=float(vector["context"]["participation"]),
        fill_timing="next_open",
    )
    reports = []
    order = vector["orders"][0]
    for step, snapshot in enumerate(vector["snapshots"]):
        timestamp = datetime.fromisoformat(snapshot["recv_ts"])
        bar = Bar(
            symbol=snapshot["symbol"],
            timestamp=timestamp,
            trading_date=timestamp.date(),
            **{k: float(snapshot[k]) for k in ("open", "high", "low", "close", "volume")},
            limit_up=float(snapshot["upper_limit"]),
            limit_down=float(snapshot["lower_limit"]),
        )
        feed.push(bar)
        reports += list(gateway.poll())
        if step == 0:
            gateway.submit(
                OrderCommand(
                    order_id=order["order_id"],
                    symbol=order["symbol"],
                    side=order["side"].upper(),
                    offset="OPEN",
                    type=order["type"].upper(),
                    quantity=order["quantity"],
                    price=float(order["limit_price"]),
                    as_of=datetime.fromisoformat(order["as_of"]),
                )
            )
            reports += list(gateway.poll())
    fills = []
    for report in reports:
        if report.kind == "fill":
            snapshot = next(
                s
                for s in vector["snapshots"]
                if datetime.fromisoformat(s["recv_ts"]) == report.venue_clock
            )
            fills.append(
                {
                    "order_id": report.order_id,
                    "symbol": order["symbol"],
                    "side": order["side"],
                    "quantity": int(report.quantity),
                    "price": f"{report.price:.6f}",
                    "step": snapshot["seq"],
                    "recv_ts": snapshot["recv_ts"],
                    "snapshot_seq": snapshot["seq"],
                }
            )
    stream = "".join(
        json.dumps(fill, ensure_ascii=False, separators=(",", ":")) + "\n" for fill in fills
    )
    digest = "sha256:" + hashlib.sha256(stream.encode("utf-8")).hexdigest()
    assert fills == vector["expected"]["fills"]
    assert digest == vector["expected"]["digest"]
