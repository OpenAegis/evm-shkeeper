import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app import events, rpc_policy
from app.api import api
from app.chains import CHAINS
from app.config import config
from app.utils import DecimalConverter
from test_rpc import RPCStub
from app.rpc import FailoverHTTPProvider


@pytest.mark.parametrize("message, limited", [
    ("execution reverted", False),
    ("header not found", False),
    ("gas required exceeds allowance", False),
    ("rate limit exceeded", True),
    ("Request rate exceeded", True),
    ("Too many requests", True),
])
def test_server_error_is_not_itself_a_rate_limit(message, limited):
    error = {"code": -32000, "message": message}
    for response in (error, {"error": error}, [{"result": "0x1"}, {"error": error}]):
        assert FailoverHTTPProvider._is_rate_limit_payload(json.dumps(response)) is limited


@pytest.fixture
def client(sqlite_app, monkeypatch):
    monkeypatch.setitem(config, "RPC_POLICY_KEY", "isolated-test-key")
    monkeypatch.setitem(config, "CURRENT_NETWORK", "main")
    monkeypatch.setitem(config, "VERIFICATION_MIN_OPERATORS", 2)
    monkeypatch.setattr(events, "_scanner_endpoints", None)
    monkeypatch.setattr(events, "_loaded_policy", None)
    monkeypatch.setattr(events, "w3", events.w3)
    sqlite_app.url_map.converters["decimal"] = DecimalConverter
    sqlite_app.register_blueprint(api)
    return sqlite_app.test_client()


def call(client, body=None, coin=None):
    return client.open(
        f'/{coin or config["COIN"]}/rpc-policy', json=body,
        method="GET" if body is None else "POST",
        headers={"X-RPC-Policy-Key": "isolated-test-key"},
        auth=(config["API_USERNAME"], config["API_PASSWORD"]),
    )


def payload(client, order):
    response = call(client)
    assert response.status_code == 200
    values = {k: response.json[k] for k in ("coin", "network", "catalog", "revision")}
    return dict(values, order=order)


def test_auth_scope_and_redaction(client, monkeypatch):
    url = f'/{config["COIN"]}/rpc-policy'
    assert client.get(url, headers={"X-RPC-Policy-Key": "isolated-test-key"}).status_code == 401
    assert client.get(url, auth=(config["API_USERNAME"], config["API_PASSWORD"])).status_code == 403
    assert call(client, coin="OTHER").status_code == 400
    monkeypatch.setitem(config, "FULLNODE_ENDPOINTS", [("https://private.invalid/path", "private")])
    assert b"private" not in call(client).data
    monkeypatch.setitem(config, "RPC_POLICY_KEY", "")
    assert call(client).status_code == 403
    assert not events.refresh_scanner_policy()


@pytest.mark.parametrize("change", [
    {"order": [0]}, {"order": [0, 1, 1]}, {"order": [False, 1]}, {"order": [0, -1]},
    {"order": [0, 999]}, {"order": "0,1"}, {"order": None}, {"revision": False},
    {"url": "invalid"}, {"minimum": 1},
])
def test_reject_invalid(client, change):
    assert call(client, {**payload(client, [1, 0]), **change}).status_code == 400
    assert call(client).json["revision"] == 0


def test_same_operator_cannot_supply_quorum(client, monkeypatch):
    entries = CHAINS[config["COIN"]].PUBLIC_ENDPOINTS
    first, second = entries["main"][:2]
    monkeypatch.setitem(entries, "main", [first, dict(second, operator=first["operator"])])
    assert call(client, payload(client, [0, 1])).status_code == 400
    assert call(client).json["revision"] == 0


def test_concurrent_first_save(client, sqlite_app):
    data = payload(client, [0, 1])
    start = Barrier(2)

    def save(order):
        with sqlite_app.app_context():
            start.wait(timeout=10)
            try:
                rpc_policy.save(dict(data, order=order))
            except rpc_policy.StalePolicy:
                return None
            return order

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, [[0, 1], [1, 0]]))
    assert results.count(None) == 1
    result = call(client).json
    assert result["revision"] == 1 and result["order"] in results


def test_catalog_and_update_conflicts(client, monkeypatch):
    data = payload(client, [1, 0])
    for key in ("network", "coin", "catalog"):
        assert call(client, dict(data, **{key: "other"})).status_code == 409
    for revision in range(2):
        data["revision"] = revision
        assert call(client, data).status_code == 200
        assert call(client, data).status_code == 409
    chain = CHAINS[config["COIN"]]
    monkeypatch.setitem(chain.PUBLIC_ENDPOINTS, "main", list(reversed(chain.PUBLIC_ENDPOINTS["main"])))
    assert call(client).json["state"] == "error"
    assert not events.refresh_scanner_policy()
    assert call(client, payload(client, [])).status_code == 200


def test_failed_switch_retains_working_provider_and_recovers(client, monkeypatch):
    monkeypatch.setattr(events, "chain_head", lambda w3: 100)
    assert call(client, payload(client, [1, 0])).json["state"] == "pending"
    assert events.refresh_scanner_policy()
    previous = events.w3
    assert call(client, payload(client, [])).json["state"] == "pending"

    def unavailable(w3):
        raise TimeoutError

    monkeypatch.setattr(events, "chain_head", unavailable)
    assert not events.refresh_scanner_policy()
    result = call(client).json
    assert result["state"] == "error" and result["applied_revision"] == 1
    assert events.w3 is previous
    monkeypatch.setattr(events, "chain_head", lambda w3: 101)
    assert events.refresh_scanner_policy()
    assert events._verification_kwargs()["endpoints"] == config["FULLNODE_ENDPOINTS"]
    assert call(client).json["applied_order"] == []
    assert not events.refresh_scanner_policy()
    # Simulate installation in memory followed by a lost DB acknowledgement.
    read = rpc_policy.read_row
    with monkeypatch.context() as patch:
        patch.setattr(rpc_policy, "read_row", lambda info: dict(read(info), applied_revision=1))
        assert events.refresh_scanner_policy()
    monkeypatch.setattr(events, "_loaded_policy", None)
    assert events.refresh_scanner_policy()


def test_race_during_probe(client, monkeypatch):
    def save_newer(w3):
        assert call(client, payload(client, [])).status_code == 200
        return 100

    call(client, payload(client, [1, 0]))
    monkeypatch.setattr(events, "chain_head", save_newer)
    assert not events.refresh_scanner_policy()
    assert events._loaded_policy is None
    assert call(client).json["applied_revision"] is None


@pytest.mark.parametrize("coin", CHAINS)
def test_scanner_and_verifier_switch_at_boundary(client, monkeypatch, coin):
    monkeypatch.setitem(config, "COIN", coin)
    chain = CHAINS[coin]
    primary, backup = RPCStub(), RPCStub()
    try:
        entries = [dict(entry, url=stub.url) for entry, stub in zip(
            chain.PUBLIC_ENDPOINTS["main"], [backup, primary])]
        monkeypatch.setitem(chain.PUBLIC_ENDPOINTS, "main", entries)
        result = call(client, payload(client, [1, 0])).json
        assert result["state"] == "pending" and result["applied_revision"] is None
        assert events.refresh_scanner_policy()
        report = call(client).json
        assert report["state"] == "applied" and report["applied_revision"] == 1
        assert [url for url, _ in events._verification_kwargs()["endpoints"]] == [primary.url, backup.url]
        assert primary.requests and not backup.requests
        primary.block_batch = True
        with events.w3.batch_requests() as batch:
            for n in (100, 101):
                batch.add(events.w3.eth.get_block(n, True))
            assert [block.number for block in batch.execute()] == [100, 101]
        assert any(isinstance(req, list) for req in backup.requests)
        address = "0x" + "11" * 20
        token = events.Token("TEST", contract_entry={"contract_address": address, "abi": []}, provider=events.w3)
        assert token.get_all_transfers(100, 101) == []
        assert any(isinstance(req, dict) and req["method"] == "eth_getLogs"
                   and req["params"][0]["address"] in (address, [address]) for req in backup.requests)
        assert events.w3.eth.get_block(102, True).number == 102
    finally:
        primary.close()
        backup.close()
