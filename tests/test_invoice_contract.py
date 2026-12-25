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
