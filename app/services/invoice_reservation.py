"""Isolated invoice reservation. No automatic schema creation or live route."""
from sqlalchemy import Column, MetaData, String, Table, UniqueConstraint
from sqlalchemy.exc import IntegrityError
from web3 import Web3

from .invoice_contract import prepare_invoice_request

reservations = Table(
    "invoice_reservations", MetaData(),
    Column("chain", String(16), primary_key=True),
    Column("namespace_id", String(64), primary_key=True),
    Column("reference", String(128), primary_key=True),
    Column("namespace", String(128), nullable=False),
    Column("address", String(42), nullable=False),
    Column("factory", String(42), nullable=False),
    Column("treasury", String(42), nullable=False),
    Column("asset", String(42), nullable=False),
    Column("runtime_hash", String(64), nullable=False),
    Column("order_key", String(64), nullable=False),
    UniqueConstraint("chain", "address"),
    UniqueConstraint("chain", "order_key"),
)


def reserve_invoice(engine, chain, payload, **settings):
    """Return only after commit. Recheck providers and immutable terms on retries."""
    result = prepare_invoice_request(chain, payload, **settings)
    if result is None:
        return None
    namespace = settings["namespace"]
    reference = payload["external_id"]
    if max(len(namespace), len(reference)) > 128:
        raise ValueError("Invoice identity too long")
    record = dict(
        chain=chain, namespace=namespace, reference=reference,
        namespace_id=bytes(Web3.keccak(text=namespace)).hex(),
        address=result.address, factory=result.factory,
        treasury=Web3.to_checksum_address(settings["treasury"]),
        asset=Web3.to_checksum_address(settings["asset"]),
        runtime_hash=bytes(settings["runtime_hash"]).hex(),
        order_key=bytes(result.order).hex(),
    )
    try:
        with engine.begin() as conn:
            conn.execute(reservations.insert().values(**record))
    except IntegrityError:
        # Read after rollback so a concurrent winner is visible.
        with engine.connect() as conn:
            query = reservations.select()
            for key in reservations.primary_key:
                query = query.where(key == record[key.name])
            previous = conn.execute(query).mappings().one_or_none()
            if previous is None or dict(previous) != record:
                raise ValueError("Invoice reservation conflict")
    return result
