"""Execution-host-only summary producer and restricted operator command handler."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, ValidationError

from src.monitor_summary import InstanceSummary, Mode, RiskEvent, Summary, store_summary
from src.trading.allocation import manual_pending
from src.trading.deployment import Environment, Instance, Name, Production, Simulation
from src.trading.portfolio import PortfolioLedger
from src.trading.risk import MODES, SHANGHAI, Limits, RiskBook, bindings


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Host(_Record):
    root: str
    environment: Environment
    account_alias: Name

    @property
    def ledger(self):
        root = Path(self.root)
        file = root / self.environment / self.account_alias / "portfolios.sqlite"
        if not root.is_absolute() or file.resolve() != file or not file.is_file():
            raise ValueError("registered local ledger required")
        return file


class Operator(_Record):
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    role: Literal["stop", "manage"]


class ControlHost(Host):
    operators: dict[Name, Operator] = Field(min_length=1)


class Request(_Record):
    environment: Environment
    account_alias: Name
    operator: Name
    token: SecretStr
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    issued_at: AwareDatetime
    action: Mode
    instance: Name | None = None
    revision: int | None = Field(default=None, ge=0)
    reason: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")


def _now():
    return datetime.now(SHANGHAI)


def _registered(host, ledger):
    """Live registration is accepted here only. D14's dispatch gate remains simulation-only."""
    path = host.ledger
    if host.environment == "sim":
        profile, items = bindings(path)
        endpoint = Simulation
    else:
        registry = path.with_name("bindings.json")
        if registry.is_symlink() or not registry.is_file():
            raise ValueError("missing production binding")
        data = json.loads(registry.read_bytes())
        profile = data["profile"]
        items = {}
        for key, raw in data["instances"].items():
            item = Instance.model_validate(raw)
            if item.instance_id != key or item.role != "production" or item.strategy_id in items:
                raise ValueError("invalid production binding")
            items[item.strategy_id] = item
        endpoint = Production
    account = profile.pop("account_id")
    if (profile.pop("environment") != host.environment or not items or not isinstance(account, str)
            or not account.strip() or endpoint.model_validate(profile).account_alias != host.account_alias):
        raise ValueError("invalid monitoring identity")
    wallets = {}
    for row in ledger.wallets():
        if row["account"] != account or row["strategy"] not in items:
            raise ValueError("foreign wallet")
        wallets[row["strategy"]] = row
    if host.environment == "sim" and wallets.keys() != items.keys():
        raise ValueError("missing registered wallet")
    return RiskBook(ledger, account), items, wallets


# Do not publish order remarks, contract IDs, operator input, credentials or exception text.
_PUBLIC_RULES = set(Limits.model_fields) | set(MODES) | {
    "install", "invalid_binding", "account_mismatch", "missing_policy", "missing_or_changed_grant",
    "authorization_window", "trade_date", "missing_snapshot", "invalid_mode", "missing_valuation",
    "bad_request", "unauthenticated", "wrong_target", "expired_request", "replay", "stale_revision",
    "insufficient_role", "pending_review", "unknown_instance",
}


def _events(book, items):
    if not book.exists():
        return []
    result = []
    known = {item.instance_id for item in items.values()}
    rows = book.db.execute(
        "SELECT id,at,kind,detail FROM risk_events WHERE account=? "
        "AND kind IN ('denied','control','control_rejected') ORDER BY id DESC LIMIT 20", (book.account,))
    for row in rows:
        detail = json.loads(row["detail"])
        instance = detail.get("instance") or detail.get("target")
        rule = detail.get("rule") or detail.get("action")
        result.append(RiskEvent(id=row["id"], at=datetime.fromtimestamp(row["at"], SHANGHAI),
                                kind=row["kind"], instance=instance if instance in known else None,
                                rule=rule if rule in _PUBLIC_RULES else "other"))
    return result


def collect(host: Host) -> Summary:
    """Observe one committed ledger snapshot. No broker, wallet creation or order synchronization."""
    started = _now()
    with PortfolioLedger.query_snapshot(host.ledger) as ledger:
        book, items, wallets = _registered(host, ledger)
        account = book.account
        status = book.status()
        pending = ledger.account_unresolved(account)
        unknown = sum(row["status"] in {"unknown", "sending"} or
                      (ledger.cancellation(row["client_id"]) or {}).get("state") in {"sending", "unknown"}
                      for row in pending)
        unknown += sum(1 for _ in ledger.unattributed_events(account))
        instances = []
        for strategy, item in sorted(items.items()):
            wallet = wallets.get(strategy)
            mode = max(status["mode"], status["overrides"].get(item.instance_id, "normal"), key=MODES.index)
            instances.append(InstanceSummary(
                instance_id=item.instance_id, strategy_id=strategy, release=item.release, mode=mode,
                ledger_day=wallet["day"] if wallet else None,
                positions=len(ledger.positions(account, strategy)) if wallet else None,
                pending=sum(row["strategy"] == strategy for row in pending) if wallet else None))
        return Summary(environment=host.environment, account_alias=host.account_alias, collected_at=started,
                       mode=status["mode"], revision=status["revision"],
                       policy_version=(status["policy"] or {}).get("version"),
                       authorization_window=status["authorization_window"], unresolved=len(pending),
                       unknown=unknown, instances=instances, events=_events(book, items))


def publish(host: Host, directory: Path) -> Summary:
    """Only replace a complete, valid public image in a dedicated export directory."""
    if (not directory.is_absolute() or directory.resolve() != directory
            or directory.is_relative_to(Path(host.root)) or Path(host.root).is_relative_to(directory)):
        raise ValueError("dedicated public directory required")
    summary = collect(host)
    store_summary(directory, summary)
    return summary


def _authorize(book, host, request, state, items, now):
    operator = host.operators.get(request.operator)
    token = request.token.get_secret_value()
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not operator or not re.fullmatch("[a-f0-9]{64}", token) or not hmac.compare_digest(digest, operator.token_sha256):
        return "unauthenticated"
    if (host.environment, host.account_alias) != (request.environment, request.account_alias):
        return "wrong_target"
    if not request.reason.strip():
        return "bad_request"
    if not 0 <= now.timestamp() - request.issued_at.timestamp() <= 120:
        return "expired_request"
    if request.instance is not None and request.instance not in {item.instance_id for item in items.values()}:
        return "unknown_instance"
    if book.exists() and book.db.execute(
            "SELECT 1 FROM risk_events WHERE account=? AND kind='control' "
            "AND json_extract(detail,'$.request_id')=? LIMIT 1",
            (book.account, request.request_id)).fetchone():
        return "replay"
    if request.action == "emergency_stop":
        return None
    if request.revision != state["revision"]:
        return "stale_revision"
    current = state["mode"] if request.instance is None else state["overrides"].get(request.instance, "normal")
    if request.action == "normal" or MODES.index(request.action) < MODES.index(current):
        if operator.role != "manage":
            return "insufficient_role"
        ledger = book.ledger
        manual = (ledger.allocations(book.account).state() or {}).get("manual_orders", {})
        if (ledger.account_unresolved(book.account) or any(ledger.unattributed_events(book.account))
                or any(manual_pending(row) for row in manual.values())):
            return "pending_review"
    return None


def control(host: ControlHost, payload: bytes) -> dict:
    """Handle one bounded request. Commit an audit result even on rejection."""
    try:
        request = Request.model_validate_json(payload) if len(payload) <= 4096 else None
    except ValidationError:
        request = None
    with closing(PortfolioLedger(host.ledger, existing_only=True)) as ledger, ledger.transaction():
        book, items, _ = _registered(host, ledger)
        now = _now()
        state = book.state()
        rule = _authorize(book, host, request, state, items, now) if request else "bad_request"
        if rule:
            detail = dict(rule=rule, revision=state["revision"])
            if request and rule != "unauthenticated":
                detail.update(operator=request.operator, request_id=request.request_id,
                              target=request.instance, action=request.action)
            book._append("control_rejected", detail, now)
            return dict(accepted=False, rule=rule)
        if request.instance is None:
            state["mode"] = request.action
        else:
            state["overrides"][request.instance] = request.action
        revision = book.record_control(state, now, request_id=request.request_id, operator=request.operator,
                                       reason=request.reason, action=request.action, target=request.instance,
                                       previous_revision=state["revision"])
        return dict(accepted=True, revision=revision)
