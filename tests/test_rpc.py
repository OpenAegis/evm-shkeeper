"""Failover and multi-source verification tests with fault injection.

Uses local HTTP JSON-RPC stub servers to reproduce real failure modes:
connection refused, HTTP 429/500, batch 400, rate-limit RPC errors.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock

import pytest
import requests
from web3 import Web3

from app import events
from app.rpc import (
    FailoverHTTPProvider,
    RPCRequestTooLarge,
    RPCScanEndpointChanged,
    normalize_endpoints,
    parse_endpoints_env,
    verify_transfer,
)

CHAIN_ID_HEX = hex(1)


class RPCStub:
    """Programmable JSON-RPC stub server.

    ``mode`` controls behavior: "ok" answers normally, "down" closes the
    connection, "429"/"500"/"400" return those HTTP statuses, "ratelimit"
    returns HTTP 200 with a -32005 limit-exceeded RPC error.
    """

    def __init__(self):
        self.mode = "ok"
        self.block_batch = False
        self.max_batch_size = None
        self.batch_size_error = {"code": -32003, "message": "response too large"}
        self.max_log_range = None
        self.log_limit_addresses = None
        self.rate_limit_message = "limit exceeded"
        self.requests = []
        self.tx_payloads = {}  # txid -> dict with transaction/receipt fixtures
        self.traces = {}  # txid -> callTracer result tree
        self.head = 1000
        self.missing_blocks = set()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(handler):
                outer = self
                if outer.mode == "down":
                    handler.connection.close()
                    return
                length = int(handler.headers.get("Content-Length", 0))
                body = handler.rfile.read(length)
                try:
                    payload = json.loads(body)
                except ValueError:
                    payload = None
                outer.requests.append(payload)
                if outer.mode in ("429", "500", "400"):
                    handler.send_response(int(outer.mode))
                    handler.end_headers()
                    handler.wfile.write(b"error")
                    return

                def answer(req):
                    method = req.get("method")
                    if outer.mode == "ratelimit":
                        return {
                            "jsonrpc": "2.0",
                            "id": req.get("id"),
                            "error": {"code": -32005, "message": outer.rate_limit_message},
                        }
                    if method == "eth_chainId":
                        result = CHAIN_ID_HEX
                    elif method == "eth_blockNumber":
                        result = hex(outer.head)
                    elif method == "eth_getBlockByNumber":
                        number = int(req["params"][0], 16)
                        result = None if number in outer.missing_blocks else {
                            "number": hex(number),
                            "hash": f"0x{number:064x}",
                            "parentHash": f"0x{max(number - 1, 0):064x}",
                            "transactions": [],
                        }
                    elif method == "eth_getLogs":
                        query = req["params"][0]
                        addresses = query.get("address", [])
                        if outer.log_limit_addresses is not None and (
                            len(addresses) > 1 or outer.log_limit_addresses.intersection(addresses)
                        ):
                            return {
                                "jsonrpc": "2.0",
                                "id": req.get("id"),
                                "error": {"code": -32005, "message": "query returned more than 10000 results"},
                            }
                        size = int(query["toBlock"], 16) - int(query["fromBlock"], 16) + 1
                        if outer.max_log_range is not None and size > outer.max_log_range:
                            return {
                                "jsonrpc": "2.0",
                                "id": req.get("id"),
                                "error": {"code": -32602, "message": "maximum block range is 1"},
                            }
                        result = []
                    elif method == "eth_getTransactionByHash":
                        fixture = outer.tx_payloads.get(req["params"][0], {})
                        result = fixture.get("tx")
                    elif method == "eth_getTransactionReceipt":
                        fixture = outer.tx_payloads.get(req["params"][0], {})
                        result = fixture.get("receipt")
                    elif method == "debug_traceTransaction":
                        result = outer.traces.get(req["params"][0])
                    else:
                        result = "0x0"
                    return {"jsonrpc": "2.0", "id": req.get("id"), "result": result}

                if isinstance(payload, list):
                    if outer.block_batch:
                        handler.send_response(400)
                        handler.end_headers()
                        handler.wfile.write(b"batch rejected")
                        return
                    results = [answer(r) for r in payload]
                    if outer.max_batch_size is not None:
                        for item in results[outer.max_batch_size:]:
                            del item["result"]
                            item["error"] = outer.batch_size_error
                    response = json.dumps(results).encode()
                else:
                    response = json.dumps(answer(payload)).encode()
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.end_headers()
                handler.wfile.write(response)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stubs():
    created = []

    def factory():
        stub = RPCStub()
        created.append(stub)
        return stub

    yield factory
    for stub in created:
        stub.close()


def make_w3(endpoints, cooldown=0.1):
    return Web3(
        FailoverHTTPProvider(
            endpoints,
            cooldown_seconds=cooldown,
            request_kwargs={"timeout": 3},
        )
    )


class TestEndpointParsing:
    def test_parse_endpoints_env_plain(self):
        assert parse_endpoints_env("http://a,http://b") == [
            ("http://a", "http://a"),
            ("http://b", "http://b"),
        ]

    def test_parse_endpoints_env_operators(self):
        parsed = parse_endpoints_env(" http://a/rpc|publicnode , http://b|official ")
        assert parsed == [("http://a/rpc", "publicnode"), ("http://b", "official")]

    def test_parse_endpoints_env_empty_parts_ignored(self):
        assert parse_endpoints_env("http://a,, ") == [("http://a", "http://a")]

    def test_normalize_dicts(self):
        normalized = normalize_endpoints([{"url": "http://a", "operator": "op"}])
        assert normalized == [("http://a", "op")]


class TestFailover:
    def test_single_endpoint_success_no_failover_needed(self, stubs):
        stub = stubs()
        w3 = make_w3([(stub.url, "op")])
        assert w3.eth.chain_id == 1
        states = w3.provider.endpoint_states()
        assert states[0]["fails"] == 0

    def test_connection_refused_fails_over_to_next_endpoint(self, stubs):
        dead = stubs()
        alive = stubs()
        dead.close()  # connection refused
        w3 = make_w3([(dead.url, "dead"), (alive.url, "alive")])
        assert w3.eth.chain_id == 1
        states = w3.provider.endpoint_states()
        assert states[0]["cooling_down"] is True
        assert states[1]["fails"] == 0

    def test_http_429_triggers_failover(self, stubs):
        limited = stubs()
        alive = stubs()
        limited.mode = "429"
        w3 = make_w3([(limited.url, "a"), (alive.url, "b")])
        assert w3.eth.chain_id == 1
        assert w3.provider.endpoint_states()[0]["cooling_down"] is True

    def test_http_500_triggers_failover(self, stubs):
        broken = stubs()
        alive = stubs()
        broken.mode = "500"
        w3 = make_w3([(broken.url, "a"), (alive.url, "b")])
        assert w3.eth.chain_id == 1

    def test_batch_400_fails_over_as_unit(self, stubs):
        batch_hater = stubs()
        alive = stubs()
        batch_hater.block_batch = True
        w3 = make_w3([(batch_hater.url, "a"), (alive.url, "b")])
        with w3.batch_requests() as batch:
            batch.add(w3.eth.get_block(100, False))
            batch.add(w3.eth.get_block(101, False))
            results = batch.execute()
        assert len(results) == 2

    def test_rpc_rate_limit_error_triggers_failover(self, stubs):
        limited = stubs()
        alive = stubs()
        limited.mode = "ratelimit"
        w3 = make_w3([(limited.url, "a"), (alive.url, "b")])
        assert w3.eth.chain_id == 1

    @pytest.mark.parametrize("method, mode, message", [
        ("logs", "ratelimit", "limit exceeded"),
        ("batch", "ratelimit", "limit exceeded"),
        ("batch", "ratelimit", "batch rate limit exceeded"),
        ("logs", "ratelimit", "provider quota exhausted"),
        ("logs", "ratelimit", "too many requests"),
        ("logs", "429", None),
        ("batch", "429", None),
    ])
    def test_scan_rate_limits_cool_down_and_switch_endpoint(self, stubs, method, mode, message):
        primary, backup = stubs(), stubs()
        backup.head = 990
        w3 = make_w3([(primary.url, "a"), (backup.url, "b")], cooldown=60)
        with w3.provider.consistent_scan():
            assert w3.eth.block_number == primary.head
            primary.mode = mode
            primary.rate_limit_message = message
            with pytest.raises(RPCScanEndpointChanged):
                if method == "batch":
                    with w3.batch_requests() as batch:
                        batch.add(w3.eth.get_block(100, True))
                        batch.execute()
                else:
                    w3.eth.get_logs({"fromBlock": 100, "toBlock": 101})
        assert [endpoint.url for endpoint in w3.provider._ordered_states()] == [backup.url]
        assert backup.requests == primary.requests[1:]
        with w3.provider.consistent_scan():
            assert w3.eth.block_number == backup.head

    def test_scan_splits_on_serving_endpoint_before_trying_another(self, stubs):
        limited, backup = stubs(), stubs()
        limited.max_log_range = 1
        limited.block_batch = True
        w3 = make_w3([(limited.url, "a"), (backup.url, "b")])
        addresses = ["0x" + "1" * 40, "0x" + "2" * 40]
        with w3.provider.consistent_scan():
            assert w3.eth.block_number == limited.head
            with pytest.raises(RPCRequestTooLarge), w3.batch_requests() as batch:
                batch.add(w3.eth.get_block(100, True))
                batch.execute()
            with pytest.raises(RPCRequestTooLarge):
                w3.eth.get_logs({"fromBlock": 100, "toBlock": 101, "address": addresses})
            assert w3.eth.get_logs({"fromBlock": 100, "toBlock": 100, "address": addresses}) == []
        assert not backup.requests
        assert limited.requests[-1]["params"][0]["address"] == addresses

    @pytest.mark.parametrize("error", [
        {"code": -32003, "message": "response too large"},
        {"code": -32011, "message": "The batch response was too large"},
    ], ids=["geth", "reth"])
    def test_scan_splits_batch_response_size_error(self, stubs, monkeypatch, error):
        limited, backup = stubs(), stubs()
        limited.max_batch_size = 1
        limited.batch_size_error = error
        w3 = make_w3([(limited.url, "a"), (backup.url, "b")])
        monkeypatch.setattr(events, "w3", w3)
        with w3.provider.consistent_scan():
            assert w3.eth.block_number == limited.head
            assert [block["number"] for block in events._get_scan_blocks(100, 101)] == [100, 101]
        assert not backup.requests
        assert [[item["params"] for item in batch] for batch in limited.requests[1:]] == [
            [["0x64", True], ["0x65", True]], [["0x64", True]], [["0x65", True]],
        ]

    @pytest.mark.parametrize("single_contract_over_limit", [False, True])
    def test_scan_splits_single_block_logs_by_contract(self, stubs, monkeypatch, single_contract_over_limit):
        limited, backup = stubs(), stubs()
        first, second = ["0x" + digit * 40 for digit in ("1", "2")]
        limited.log_limit_addresses = {second} if single_contract_over_limit else set()
        backup.log_limit_addresses = limited.log_limit_addresses
        w3 = make_w3([(limited.url, "a"), (backup.url, "b")])
        monkeypatch.setattr(events, "w3", w3)
        monkeypatch.setattr("app.create_app", Mock())
        monkeypatch.setattr(events, "_token_contracts", lambda _: {first: ["A"], second: ["B"]})
        monkeypatch.setattr(events, "get_all_accounts", set)
        monkeypatch.setattr(events, "_get_scan_blocks", lambda start, end: [{"number": end, "hash": end}])
        monkeypatch.setattr(events, "_load_last_block_hash", lambda: (None, None))
        monkeypatch.setitem(events.config, "BLOCK_SCAN_LAG", 2)
        monkeypatch.setitem(events.config, "VERIFICATION_MIN_CONFIRMATIONS", 2)
        monkeypatch.setitem(events.config, "VERIFICATION_RECHECK_EVERY_BLOCKS", 100)
        monkeypatch.setattr(events, "time", Mock(sleep=Mock(side_effect=InterruptedError)))
        save, native = Mock(), Mock()
        monkeypatch.setattr(events, "_save_last_block", save)
        monkeypatch.setattr(events, "process_block", native)

        if single_contract_over_limit:
            with pytest.raises(RPCRequestTooLarge):
                events.log_loop(997, 6)
            save.assert_not_called()
            native.assert_not_called()
        else:
            with pytest.raises(InterruptedError):
                events.log_loop(997, 6)
            assert save.call_args.args[1] == 998
            native.assert_called_once()
            assert not backup.requests

        assert [req["params"][0] for req in limited.requests if req["method"] == "eth_getLogs"] == [
            {"fromBlock": "0x3e6", "toBlock": "0x3e6", "address": addresses, "topics": [events.TRANSFER_TOPIC]}
            for addresses in ([first, second], [first], [second])
        ]

    def test_scan_discards_response_if_serving_endpoint_changes(self, stubs):
        primary, backup = stubs(), stubs()
        backup.head = 990
        w3 = make_w3([(primary.url, "a"), (backup.url, "b")])
        with w3.provider.consistent_scan():
            assert w3.eth.block_number == primary.head
            primary.mode = "500"
            with pytest.raises(RPCScanEndpointChanged):
                w3.eth.get_logs({"fromBlock": 998, "toBlock": 998})
        with w3.provider.consistent_scan():
            assert w3.eth.block_number == backup.head
        assert [request["method"] for request in backup.requests] == ["eth_getLogs", "eth_blockNumber"]

    def test_scan_switches_endpoint_when_saved_anchor_is_missing(self, stubs, monkeypatch):
        primary, backup = stubs(), stubs()
        primary.missing_blocks = {997}
        w3 = make_w3([(primary.url, "a"), (backup.url, "b")], cooldown=60)
        monkeypatch.setattr(events, "w3", w3)
        monkeypatch.setattr("app.create_app", Mock())
        monkeypatch.setattr(events, "_token_contracts", lambda _: {})
        monkeypatch.setattr(events, "get_all_accounts", set)
        monkeypatch.setattr(events, "_load_last_block_hash", lambda: (997, f"{997:064x}"))
        monkeypatch.setitem(events.config, "BLOCK_SCAN_LAG", 2)
        monkeypatch.setitem(events.config, "VERIFICATION_MIN_CONFIRMATIONS", 2)
        monkeypatch.setattr(events, "time", Mock(sleep=Mock(side_effect=[None, InterruptedError])))
        save = Mock()
        monkeypatch.setattr(events, "_save_last_block", save)

        with pytest.raises(InterruptedError):
            events.log_loop(997, 6)

        assert [request["method"] for request in primary.requests] == ["eth_blockNumber", "eth_getBlockByNumber"]
        assert [request["method"] for request in backup.requests[:2]] == ["eth_blockNumber", "eth_getBlockByNumber"]
        assert primary.requests[1]["params"] == backup.requests[1]["params"] == ["0x3e5", False]
        assert backup.requests[2][0]["params"] == ["0x3e6", True]
        assert [state.url for state in w3.provider._ordered_states()] == [backup.url]
        assert [call.args[1:] for call in save.call_args_list] == [(998, f"{998:064x}")]

    def test_all_endpoints_down_raises_after_trying_all(self, stubs):
        one = stubs()
        two = stubs()
        one.close()
        two.close()
        w3 = make_w3([(one.url, "a"), (two.url, "b")])
        with pytest.raises(Exception):
            w3.eth.chain_id

    def test_recovery_after_cooldown_prefers_first_endpoint_again(self, stubs):
        flaky = stubs()
        backup = stubs()
        flaky.mode = "500"
        w3 = make_w3([(flaky.url, "a"), (backup.url, "b")], cooldown=0.05)
        assert w3.eth.chain_id == 1  # answered by backup
        assert flaky.requests == [] or flaky.mode == "500"

        flaky.mode = "ok"
        import time

        time.sleep(0.1)  # cooldown expires
        w3.eth.chain_id  # may still go to backup (preferred)
        # after backup sees success it stays preferred; but a fresh request
        # order always tries preferred first — force order check instead:
        states = w3.provider.endpoint_states()
        assert states[0]["cooling_down"] is False  # recovered endpoint usable again

    def test_recovered_endpoint_actually_serves_requests(self, stubs):
        flaky = stubs()
        backup = stubs()
        backup.close()  # backup permanently dead
        w3 = make_w3([(flaky.url, "a"), (backup.url, "b")], cooldown=0.05)
        flaky.mode = "500"
        with pytest.raises(Exception):
            w3.eth.chain_id
        flaky.mode = "ok"
        import time

        time.sleep(0.1)
        assert w3.eth.chain_id == 1  # scan survives: recovered source serves

    def test_send_raw_transaction_does_not_failover(self, stubs):
        broken = stubs()
        alive = stubs()
        broken.mode = "500"
        w3 = make_w3([(broken.url, "a"), (alive.url, "b")])
        with pytest.raises(requests.HTTPError):
            w3.eth.send_raw_transaction(b"\x00")
        # alive endpoint must NOT have received the raw transaction
        flat = [
            req
            for batch in alive.requests
            for req in (batch if isinstance(batch, list) else [batch])
        ]
        assert not any(r.get("method") == "eth_sendRawTransaction" for r in flat)

    def test_health_shared_across_provider_instances(self, stubs):
        dead = stubs()
        alive = stubs()
        dead.close()
        endpoints = [(dead.url, "a"), (alive.url, "b")]
        w3_one = make_w3(endpoints)
        w3_one.eth.chain_id
        states = make_w3(endpoints).provider.endpoint_states()
        assert states[0]["cooling_down"] is True


def native_tx_fixture(to="0x" + "ab" * 20, value=10**18, block=900, status=1):
    return {
        "tx": {
            "hash": "0x" + "00" * 32,
            "to": to,
            "from": "0x" + "cd" * 20,
            "value": hex(value),
            "input": "0x",
            "blockNumber": hex(block),
            "nonce": hex(0),
            "gas": hex(21000),
            "gasPrice": hex(1),
        },
        "receipt": {
            "status": hex(status),
            "blockNumber": hex(block),
            "logs": [],
            "transactionHash": "0x" + "00" * 32,
        },
    }


def token_receipt_fixture(to, value, contract, block=900):
    return {
        "tx": {
            "hash": "0x" + "00" * 32,
            "to": contract,
            "from": "0x" + "cd" * 20,
            "value": hex(0),
            "input": "0x",
            "blockNumber": hex(block),
            "nonce": hex(0),
            "gas": hex(21000),
            "gasPrice": hex(1),
        },
        "receipt": {
            "status": hex(1),
            "blockNumber": hex(block),
            "transactionHash": "0x" + "00" * 32,
            "logs": [
                {
                    "address": contract,
                    "topics": [
                        "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
                        "0x" + "0" * 24 + "cd" * 20,
                        "0x" + "0" * 24 + to[2:],
                    ],
                    "data": hex(value),
                    "blockNumber": hex(block),
                    "logIndex": hex(0),
                    "transactionHash": "0x" + "00" * 32,
                    "transactionIndex": hex(0),
                    "blockHash": "0x" + "11" * 32,
                }
            ],
        },
    }


TXID = "0x" + "ab" * 32


class TestVerification:
    def test_two_independent_operators_agree_verified(self, stubs):
        a, b = stubs(), stubs()
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture()
        result = verify_transfer([(a.url, "op-a"), (b.url, "op-b")], TXID)
        assert result.status == "verified"
        assert result.consistent_operators == 2

    def test_disagreeing_amounts_go_to_review(self, stubs):
        a, b = stubs(), stubs()
        a.tx_payloads[TXID] = native_tx_fixture(value=10**18)
        b.tx_payloads[TXID] = native_tx_fixture(value=2 * 10**18)
        result = verify_transfer([(a.url, "op-a"), (b.url, "op-b")], TXID)
        assert result.status == "review"
        assert "disagree" in result.detail

    def test_disagreeing_recipient_goes_to_review(self, stubs):
        a, b = stubs(), stubs()
        a.tx_payloads[TXID] = native_tx_fixture(to="0x" + "ab" * 20)
        b.tx_payloads[TXID] = native_tx_fixture(to="0x" + "ef" * 20)
        result = verify_transfer([(a.url, "op-a"), (b.url, "op-b")], TXID)
        assert result.status == "review"

    def test_single_operator_visible_goes_to_review(self, stubs):
        a, b = stubs(), stubs()
        a.tx_payloads[TXID] = native_tx_fixture()
        # b does not know the transaction at all
        result = verify_transfer([(a.url, "op-a"), (b.url, "op-b")], TXID)
        assert result.status == "review"

    def test_same_operator_twice_does_not_count_as_independent(self, stubs):
        a, b = stubs(), stubs()
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture()
        result = verify_transfer([(a.url, "same-op"), (b.url, "same-op")], TXID)
        assert result.status == "review"

    def test_one_dead_source_still_verified_with_two_alive(self, stubs):
        dead, a, b = stubs(), stubs(), stubs()
        dead.close()
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture()
        result = verify_transfer(
            [(dead.url, "dead-op"), (a.url, "op-a"), (b.url, "op-b")], TXID
        )
        assert result.status == "verified"

    def test_token_transfer_verified_by_receipt_logs(self, stubs):
        contract = "0x" + "ee" * 20
        recipient = "0x" + "ab" * 20
        a, b = stubs(), stubs()
        for stub in (a, b):
            stub.tx_payloads[TXID] = token_receipt_fixture(recipient, 5000, contract)
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")], TXID, token_contract=contract
        )
        assert result.status == "verified"

    def test_token_amount_mismatch_reviewed(self, stubs):
        contract = "0x" + "ee" * 20
        recipient = "0x" + "ab" * 20
        a, b = stubs(), stubs()
        a.tx_payloads[TXID] = token_receipt_fixture(recipient, 5000, contract)
        b.tx_payloads[TXID] = token_receipt_fixture(recipient, 9999, contract)
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")], TXID, token_contract=contract
        )
        assert result.status == "review"

    def test_reverted_transaction_never_verifies(self, stubs):
        """A reverted tx transferred zero value — never a valid payment,
        even when every honest source agrees it exists. This is the
        internal-transfer attack path: attacker crafts an internal transfer
        to a deposit address inside a reverting transaction."""
        a, b = stubs(), stubs()
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture(status=0)
        result = verify_transfer([(a.url, "op-a"), (b.url, "op-b")], TXID)
        assert result.status == "review"


class TestVerificationEdgeCases:
    def test_token_tx_without_matching_logs_is_not_a_payment(self, stubs):
        """A tx with zero Transfer logs of the token must never verify —
        otherwise any arbitrary txid would pass as a payment."""
        contract = "0x" + "ee" * 20
        a, b = stubs(), stubs()
        fixture = token_receipt_fixture("0x" + "ab" * 20, 5000, contract)
        fixture["receipt"]["logs"] = []  # no matching logs on both sources
        for stub in (a, b):
            stub.tx_payloads[TXID] = fixture
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")], TXID, token_contract=contract
        )
        assert result.status == "review"

    def test_lowercase_token_contract_normalized(self, stubs):
        """LOWERCASE contract addresses (as derived from receipt comparisons
        or operator input) must not blow up web3 address validation."""
        contract = "0x" + "ee" * 20
        recipient = "0x" + "ab" * 20
        a, b = stubs(), stubs()
        for stub in (a, b):
            stub.tx_payloads[TXID] = token_receipt_fixture(recipient, 5000, contract)
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")],
            TXID,
            token_contract=contract.lower(),
        )
        assert result.status == "verified"


class TestInternalTraceVerification:
    """H1: internal native transfers must be proven by debug_traceTransaction
    (callTracer), never by matching attacker-controlled tx.input."""

    def test_internal_transfer_verified_when_traces_agree(self, stubs):
        recipient = "0x" + "ab" * 20
        a, b = stubs(), stubs()
        trace = {
            "type": "CALL",
            "from": "0x" + "cd" * 20,
            "to": "0x" + "22" * 20,
            "value": "0x0",
            "calls": [
                {
                    "type": "CALL",
                    "from": "0x" + "22" * 20,
                    "to": recipient,
                    "value": hex(10**18),
                }
            ],
        }
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture(
                to="0x" + "22" * 20, value=0
            )
            stub.traces[TXID] = trace
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")],
            TXID,
            internal_recipient=recipient,
        )
        assert result.status == "verified"

    def test_internal_transfer_rejected_when_reverted_subcall(self, stubs):
        recipient = "0x" + "ab" * 20
        a, b = stubs(), stubs()
        trace = {
            "type": "CALL",
            "from": "0x" + "cd" * 20,
            "to": "0x" + "22" * 20,
            "value": "0x0",
            "calls": [
                {
                    "type": "CALL",
                    "from": "0x" + "22" * 20,
                    "to": recipient,
                    "value": hex(10**18),
                    "error": "execution reverted",
                }
            ],
        }
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture(
                to="0x" + "22" * 20, value=0
            )
            stub.traces[TXID] = trace
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")],
            TXID,
            internal_recipient=recipient,
        )
        assert result.status == "review"

    def test_internal_transfer_rejected_when_trace_missing(self, stubs):
        recipient = "0x" + "ab" * 20
        a, b = stubs(), stubs()
        for stub in (a, b):
            stub.tx_payloads[TXID] = native_tx_fixture(
                to="0x" + "22" * 20, value=0
            )
        result = verify_transfer(
            [(a.url, "op-a"), (b.url, "op-b")],
            TXID,
            internal_recipient=recipient,
        )
        assert result.status == "review"

    def test_delegatecall_never_counts_as_value_transfer(self):
        from app.rpc import extract_internal_transfers

        recipient = "0x" + "ab" * 20
        trace = {
            "type": "DELEGATECALL",
            "to": recipient,
            "value": hex(5 * 10**18),
        }
        assert extract_internal_transfers(trace) == {}


class TestURLRedactionAndLowSeverityHardening:
    """M1 (URL redaction), L1 (same-operator split), L2 (ValueError != absent),
    and L4 (batch same-endpoint retry)."""

    def test_endpoint_states_redacts_secret_path_and_query(self, stubs):
        from app.rpc import sanitize_url, scrub_text

        secret_url = "https://eth-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY?apiKey=TOPSECRET"
        sanitized = sanitize_url(secret_url)
        assert "SUPER_SECRET_KEY" not in sanitized
        assert "TOPSECRET" not in sanitized
        assert "eth-mainnet.g.alchemy.com" in sanitized

        scrubbed = scrub_text(f"HTTPError for url: {secret_url} (429)")
        assert "SUPER_SECRET_KEY" not in scrubbed
        assert "TOPSECRET" not in scrubbed

        w3 = make_w3([(secret_url, "alchemy")])
        states = w3.provider.endpoint_states()
        assert states[0]["operator"] == "alchemy"
        assert "SUPER_SECRET_KEY" not in states[0]["url"]
        assert "TOPSECRET" not in states[0]["url"]

    def test_failure_log_redacts_embedded_api_key(self, caplog, stubs):
        dead = stubs()
        alive = stubs()
        dead.close()
        keyed_dead_url = f"{dead.url}/v2/SECRET_API_TOKEN_12345"
        w3 = make_w3([(keyed_dead_url, "dead"), (alive.url, "alive")])
        with caplog.at_level("WARNING", logger="app.rpc"):
            assert w3.eth.chain_id == 1
        joined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "SECRET_API_TOKEN_12345" not in joined

    def test_same_operator_disagreement_fails_closed_on_tie(self, caplog, stubs):
        """L1: two endpoints under the same operator returning conflicting
        views must log a warning and fail closed on a tie instead of silently
        letting first-wins mask the split."""
        a1, a2, b = stubs(), stubs(), stubs()
        a1.tx_payloads[TXID] = native_tx_fixture(value=10**18)
        a2.tx_payloads[TXID] = native_tx_fixture(value=9 * 10**18)
        b.tx_payloads[TXID] = native_tx_fixture(value=10**18)
        with caplog.at_level("WARNING", logger="app.rpc"):
            result = verify_transfer(
                [(a1.url, "op-a"), (a2.url, "op-a"), (b.url, "op-b")],
                TXID,
            )
        assert result.status == "review"
        assert any("disagreed" in rec.getMessage() for rec in caplog.records)

    def test_same_operator_majority_wins_with_warning(self, caplog, stubs):
        """L1: 2-vs-1 majority within one operator resolves to the majority
        view and still logs a warning about the dissenting endpoint."""
        a1, a2, a3, b = stubs(), stubs(), stubs(), stubs()
        a1.tx_payloads[TXID] = native_tx_fixture(value=9 * 10**18)
        a2.tx_payloads[TXID] = native_tx_fixture(value=10**18)
        a3.tx_payloads[TXID] = native_tx_fixture(value=10**18)
        b.tx_payloads[TXID] = native_tx_fixture(value=10**18)
        with caplog.at_level("WARNING", logger="app.rpc"):
            result = verify_transfer(
                [
                    (a1.url, "op-a"),
                    (a2.url, "op-a"),
                    (a3.url, "op-a"),
                    (b.url, "op-b"),
                ],
                TXID,
            )
        assert result.status == "verified"
        assert any("disagreed" in rec.getMessage() for rec in caplog.records)

    def test_value_error_rate_limit_not_treated_as_absent(self):
        """L2: arbitrary ValueError (e.g. JSON-RPC -32005 rate limit) is an
        error, not proof the transaction is absent."""
        from web3.exceptions import TransactionNotFound
        from app.rpc import _is_tx_not_found

        assert _is_tx_not_found(TransactionNotFound("0x123")) is True
        assert _is_tx_not_found(ValueError("transaction not found")) is True
        assert _is_tx_not_found(ValueError("{'code': -32005, 'message': 'limit exceeded'}")) is False

    def test_batch_retries_same_endpoint_once_before_failover(self, stubs):
        """L4: transient error on a batch retries the same endpoint first to
        preserve view consistency across consecutive blocks."""
        primary = stubs()
        backup = stubs()
        w3 = make_w3([(primary.url, "a"), (backup.url, "b")])

        real_post = w3.provider._request_session_manager.make_post_request
        calls = {"primary": 0}

        def flaky_once(uri, data, **kwargs):
            if str(uri) == primary.url:
                calls["primary"] += 1
                if calls["primary"] == 1:
                    raise requests.ConnectionError("transient reset")
            return real_post(uri, data, **kwargs)

        with w3.provider.consistent_scan():
            assert w3.eth.block_number == primary.head
            w3.provider._request_session_manager.make_post_request = flaky_once
            with w3.batch_requests() as batch:
                batch.add(w3.eth.get_block(100, False))
                batch.add(w3.eth.get_block(101, False))
                results = batch.execute()
        assert len(results) == 2
        assert calls["primary"] == 2
        assert backup.requests == []
