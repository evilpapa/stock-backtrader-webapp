"""In-memory codec fixture for isolated trial runs. No network or fallback connection."""
import json

from .qmt_bridge import _probe


class FixtureWire:
    """Allow only the four read methods, through the real adapter codec and identity checks."""
    def __init__(self):
        self.calls = []

    def rpush(self, key, payload):
        from bigqmt_signal_trader.rpc_codec import decode_rpc_request_payload
        self.request = json.loads(decode_rpc_request_payload(payload))
        if key != "bigqmt:rpc:queue:synthetic" or self.request["account_id"] != "synthetic":
            raise ValueError("模拟队列错误")
        self.calls.append(self.request["method"])

    def get(self, key):
        method = self.request["method"]
        data = {
            "ping": dict(pong=True, account_type="STOCK", account_id="synthetic",
                         allow_order_methods=False, sim_enabled=False),
            "query_stock_asset": dict(account_id="synthetic", cash=2_000_000., frozen_cash=0.),
            "query_stock_positions": [], "query_stock_orders": [],
        }[method]
        return json.dumps(dict(ok=True, method=method, account_id="synthetic",
                               request_id=self.request["request_id"], data=data,
                               bridge_identity=dict(environment="live", channel="live-vk", qmt_host="192.168.0.200")))

    def expire(self, *args):
        pass

    def close(self):
        pass


def fixture_probe(profile, *, snapshot):
    wire = FixtureWire()
    result = _probe(profile, wire, snapshot)
    return {**result, "fixture_methods": wire.calls}
