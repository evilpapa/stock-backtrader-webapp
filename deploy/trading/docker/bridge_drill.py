"""Two synthetic queue consumers on an isolated Valkey. Never opens either QMT endpoint."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import time

from bigqmt_signal_trader.rpc_codec import decode_rpc_request_payload
import valkey

from src.datahub.clock_sync import ClockGuard, ClockSkewError
from src.datahub.exceptions import ProviderPermissionError
from src.datahub.providers.qmt_bridge import BridgeProfile, SimulationDispatch, _BoundRpc, _Market
from src.trading.deployment import HUSKY, load_manifest


@contextmanager
def rejected(error):
    try:
        yield
    except error:
        return
    raise RuntimeError("unexpected acceptance")


def respond(vk, profile, methods, skew):
    queue = "bigqmt:rpc:queue:" + profile.account_id
    while True:
        item = vk.blpop(queue, timeout=5)
        if not item:
            raise TimeoutError("drill consumer idle")
        if item[1] == b"stop":
            return
        request = json.loads(decode_rpc_request_payload(item[1].decode("utf-8")))
        method = request["method"]
        methods.append(method)
        if request["account_id"] != profile.account_id or method not in ("ping", "get_full_tick"):
            raise RuntimeError("unexpected bridge request")
        data = dict(pong=True, account_type="STOCK", account_id=profile.account_id,
                    allow_order_methods=False, sim_enabled=False, server_time=time.time()+skew[0])
        if method == "get_full_tick":
            data = {"000001.SZ": {"time": int((time.time()-90)*1000), "lastPrice": 10.0}}
        response = dict(ok=True, request_id=request["request_id"], method=method, data=data,
                        account_id=profile.account_id, sim_dispatch_v1=True, bridge_identity=profile.identity())
        key = f"bigqmt:rpc:respq:{profile.account_id}:{request['request_id']}"
        with vk.pipeline() as pipe:
            pipe.rpush(key, json.dumps(response)).expire(key, 10).execute()


def exercise(admin, connect):
    manifest = load_manifest(Path(__file__).resolve().parents[1] / "instances.example.toml")
    timings = []
    results = {}
    pairs = []
    with ExitStack() as stack:
        for env in ("sim", "live"):
            account = "drill-" + secrets.token_hex(12)
            password = secrets.token_urlsafe(24)
            profile = BridgeProfile(**getattr(manifest, env).model_dump(), environment=env, account_id=account,
                                    username=account, password=password)
            queue = "bigqmt:rpc:queue:" + account
            admin.execute_command("ACL", "SETUSER", account, "reset", "on", ">" + password,
                                  "~" + queue, f"~bigqmt:rpc:resp*:{account}:*",
                                  "+ping", "+get", "+rpush", "+blpop", "+del", "+expire", "+multi", "+exec")
            stack.callback(admin.execute_command, "ACL", "DELUSER", account)
            stack.callback(admin.delete, queue)
            client = stack.enter_context(connect(account, password))
            server = stack.enter_context(connect(account, password))
            pairs.append((profile, client, server, queue))
        with ThreadPoolExecutor(max_workers=2) as pool:
            skew = [0]
            logs = [[], []]
            workers = [pool.submit(respond, server, profile, logs[i], skew)
                       for i, (profile, _, server, _) in enumerate(pairs)]
            try:
                for i, (profile, vk, _, queue) in enumerate(pairs):
                    other, _, _, other_queue = pairs[1-i]
                    rpc = _BoundRpc(profile, vk, None)
                    for _ in range(5):
                        start = time.perf_counter()
                        rpc.call("ping")
                        timings.append(round(1000*(time.perf_counter()-start), 3))
                    with rejected(valkey.exceptions.AuthenticationError):
                        with connect(profile.username, other.password.get_secret_value()) as wrong:
                            wrong.ping()
                    with rejected(valkey.exceptions.NoPermissionError):
                        vk.rpush(other_queue, "wrong queue")
                    with rejected(ProviderPermissionError):
                        rpc.call("query_stock_asset", account_id=other.account_id)
                    with rejected(ProviderPermissionError):
                        rpc.call("order_stock")
                    crossed = other.model_copy(update={"account_id": profile.account_id})
                    with rejected(ProviderPermissionError):
                        _BoundRpc(crossed, vk, None).call("ping")
                    if profile.environment == "sim":
                        grant = SimulationDispatch(strategy_id=HUSKY, stage="auction")
                        with rejected(ProviderPermissionError):
                            _BoundRpc(profile, vk, grant).call("ping")
                    guard = ClockGuard(lambda: rpc.call("ping"), samples=1, tolerance=2)
                    skew[0] = -60
                    with rejected(ClockSkewError):
                        guard.check(correct=False)
                    skew[0] = 0
                    if guard.check(correct=False) is None:
                        raise RuntimeError("clock not rechecked")
                    data = rpc.call("get_full_tick")
                    if not data or _Market(None, rpc, lambda: datetime.now(timezone.utc))._fresh(data, set(data)):
                        raise RuntimeError("expired tick accepted")
                    vk.close()
                    with connect(profile.username, profile.password.get_secret_value()) as new:
                        _BoundRpc(profile, new, None).call("ping")
                    results[profile.environment] = dict(ping=logs[i].count("ping"), ticks=logs[i].count("get_full_tick"),
                                                        orders=sum("order" in method for method in logs[i]))
            finally:
                for _, _, server, queue in pairs:
                    server.rpush(queue, "stop")
                    server.expire(queue, 10)
                for worker in workers:
                    worker.result()
    return dict(terminals=results, ping_ms=timings, crossed_identity="blocked", crossed_password="blocked",
                crossed_queue="blocked", wrong_account="blocked", sim_dispatch="blocked", stale_tick="blocked",
                skew="blocked_then_recovered", reconnect="ok")


if __name__ == "__main__":
    def client(username, password):
        return valkey.Valkey(host="sbw-valkey", username=username, password=password,
                             socket_timeout=8, socket_connect_timeout=3, protocol=2)

    with client("sbw-app", Path("/run/app.pass").read_text().strip()) as admin:
        print(json.dumps(exercise(admin, client)))
