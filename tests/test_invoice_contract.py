from unittest.mock import Mock

import pytest
from eth_abi import encode
from web3 import Web3

from app.services.invoice_contract import CHAIN_IDS, prepare_invoice

ASSET, FACTORY, TREASURY, ADDRESS = ["0x" + x * 40 for x in "1234"]


def rpc(chain_id, destination=ADDRESS):
    provider = Mock()
    provider.eth.chain_id = chain_id
    provider.eth.get_code.return_value = b"factory"
    provider.eth.call.side_effect = [
        encode(["address"], [TREASURY]), encode(["bool"], [True]),
        encode(["address"], [destination]),
    ]
    return provider


def prepare(chain, providers, invoice="1"):
    return prepare_invoice(chain, "merchant", invoice, ASSET, FACTORY,
                           TREASURY, Web3.keccak(b"factory"), providers)


@pytest.mark.parametrize("chain", CHAIN_IDS)
def test_network(chain):
    def sources():
        return {n: rpc(CHAIN_IDS[chain]) for n in ("first", "second")}
    result = prepare(chain, sources())
    assert result.address == ADDRESS
    assert result == prepare(chain, sources())
    assert result.order != prepare(chain, sources(), "2").order
    assert result.calldata[:4] == Web3.keccak(text="collect(bytes32,address)")[:4]


@pytest.mark.parametrize("chain,sources", [
    ("ethereum", {"a": rpc(1), "b": rpc(1)}),
    ("base", {"a": rpc(8453)}),
    ("base", {"a": rpc(8453), "b": rpc(10)}),
    ("base", {"a": rpc(8453), "b": rpc(8453, "0x" + "5" * 40)}),
])
def test_reject(chain, sources):
    with pytest.raises(ValueError):
        prepare(chain, sources)


def request_plan(chain, payload, providers):
    from app.services.invoice_contract import prepare_invoice_request

    return prepare_invoice_request(
        chain, payload, namespace="merchant", asset=ASSET, factory=FACTORY,
        treasury=TREASURY, runtime_hash=Web3.keccak(b"factory"), providers=providers,
    )


@pytest.mark.parametrize("chain", ["bnb", "polygon", "optimism", "arbitrum", "avalanche", "base"])
def test_forwarded_invoice(chain):
    def sources():
        return {n: rpc(CHAIN_IDS[chain]) for n in ("first", "second")}
    body = {"external_id": "inv-42", "factory": ADDRESS, "chain": "ethereum"}
    assert request_plan(chain, body, sources()) == prepare(chain, sources(), "inv-42")
    with pytest.raises(ValueError):
        request_plan(chain, body, {})


@pytest.mark.parametrize("chain", ["ethereum", "tron", "ton", "unknown"])
def test_unaffected_networks(chain):
    assert request_plan(chain, {"external_id": "inv-42"}, {}) is None


@pytest.mark.parametrize("payload", [
    None, {}, {"external_id": "dep-1-USDT"}, {"external_id": "pool-BNB-1"},
    {"external_id": "other"},
])
def test_non_invoice_address_requests(payload):
    assert request_plan("bnb", payload, {}) is None


@pytest.mark.parametrize("reference", ["inv-0", "inv-01", "inv-1\\n", "inv-", 42])
def test_reject_malformed_invoice_references(reference):
    with pytest.raises(ValueError, match="Invalid"):
        request_plan("bnb", {"external_id": reference}, {})


def test_reservation_retries_and_conflicts(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import create_engine

    from app.services.invoice_reservation import reservations, reserve_invoice

    engine = create_engine(f"sqlite:///{tmp_path}/reservations.db")
    reservations.create(engine)

    def reserve(ref, destination=ADDRESS, asset=ASSET):
        return reserve_invoice(
            engine, "base", {"external_id": ref}, namespace="merchant",
            asset=asset, factory=FACTORY, treasury=TREASURY,
            runtime_hash=Web3.keccak(b"factory"),
            providers={k: rpc(8453, destination) for k in ("a", "b")},
        )

    assert reserve("pool-USDT-1") is None
    with ThreadPoolExecutor(2) as workers:
        first, second = workers.map(reserve, ["inv-1", "inv-1"])
    assert first == second
    with pytest.raises(ValueError, match="reservation conflict"):
        reserve("inv-2")
    with pytest.raises(ValueError, match="reservation conflict"):
        reserve("inv-1", "0x" + "5" * 40)
    with pytest.raises(ValueError, match="reservation conflict"):
        reserve("inv-1", asset="0x" + "6" * 40)
    assert reserve("inv-1") == first
    with engine.connect() as conn:
        assert conn.execute(reservations.select()).one().address == ADDRESS
    engine.dispose()
