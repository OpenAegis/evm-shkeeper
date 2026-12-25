"""Read-only invoice preparation. No keys, transaction broadcast or wallet fallback."""
import re
from dataclasses import dataclass

from eth_abi import encode
from web3 import Web3

CHAIN_IDS = {
    "bnb": 56, "polygon": 137, "optimism": 10,
    "arbitrum": 42161, "avalanche": 43114, "base": 8453,
}


@dataclass(frozen=True)
class Collection:
    order: bytes
    address: str
    factory: str
    calldata: bytes


def _call(client, factory, signature, data=b""):
    result = bytes(client.eth.call({
        "to": factory, "data": Web3.keccak(text=signature)[:4] + data,
    }))
    if len(result) != 32:
        raise ValueError("Invalid factory response")
    return result


def prepare_invoice(chain, namespace, invoice_id, asset, factory, treasury,
                    runtime_hash, providers, required=2):
    """providers maps trusted, independent operator IDs to Web3 clients."""
    if chain not in CHAIN_IDS or required < 2 or len(providers) < required:
        raise ValueError("Unsupported network or insufficient operators")
    if any(not isinstance(v, str) or not v.strip() for v in (namespace, invoice_id)):
        raise ValueError("Invoice identity required")
    factory, treasury, asset = map(Web3.to_checksum_address, (factory, treasury, asset))
    if not int(treasury, 16) or not int(factory, 16) or factory == treasury:
        raise ValueError("Invalid destination")
    order = Web3.keccak(encode(
        ["string", "string", "address"], [namespace, invoice_id, asset]
    ))
    addresses = set()
    for operator, client in providers.items():
        if not operator or client.eth.chain_id != CHAIN_IDS[chain]:
            raise ValueError("Unexpected RPC network")
        code = client.eth.get_code(factory)
        if not code or Web3.keccak(code) != runtime_hash:
            raise ValueError("Unexpected factory bytecode")
        if _call(client, factory, "treasury()") != encode(["address"], [treasury]):
            raise ValueError("Unexpected treasury")
        if _call(client, factory, "allowed(address)", encode(["address"], [asset])) != encode(["bool"], [True]):
            raise ValueError("Asset not allowed")
        raw = _call(client, factory, "predict(bytes32)", order)
        if raw[:12] != bytes(12) or not any(raw):
            raise ValueError("Invalid invoice address")
        addresses.add(Web3.to_checksum_address(raw[12:]))
    if len(addresses) != 1:
        raise ValueError("Invoice predictions disagree")
    data = Web3.keccak(text="collect(bytes32,address)")[:4] + encode(
        ["bytes32", "address"], [order, asset]
    )
    return Collection(order, addresses.pop(), factory, data)


def prepare_invoice_request(chain, payload, *, namespace, asset, factory, treasury,
                            runtime_hash, providers, required=2):
    """Only invoice references on supported chains enter contract preparation.

    None means keep the current address flow. A failed contract check must
    propagate, never silently allocate a different wallet for an invoice.
    All network and contract parameters come from the caller, not the body.
    """
    if chain not in CHAIN_IDS or payload is None:
        return None
    if not isinstance(payload, dict):
        raise ValueError("Expected an address request object")
    reference = payload.get("external_id")
    if reference is None:
        return None
    if not isinstance(reference, str):
        raise ValueError("Invalid external_id")
    if not reference.startswith("inv-"):
        return None
    if not re.fullmatch(r"inv-[1-9][0-9]*", reference):
        raise ValueError("Invalid invoice reference")
    return prepare_invoice(chain, namespace, reference, asset, factory, treasury,
                           runtime_hash, providers, required)
