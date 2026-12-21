import re
import time
from datetime import datetime, timedelta

import ahocorasick
import requests as rq
from sqlalchemy.exc import IntegrityError

from .config import config
from .logging import logger
from .models import ManualReview, Settings, TxNotifications, db
from .rpc import RPCRequestTooLarge, RPCScanEndpointChanged, TRANSFER_TOPIC, verify_transfer
from .token import get_all_accounts, make_provider
from .utils import chain_head, tx_input_hex

HEX_TXID = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


def normalize_tx_hash(value):
    """Normalize an EVM transaction hash to the bare lowercase hex form the
    scanner has always used for notifications (HexBytes.hex() output, no
    0x prefix), so scanner and webhook paths claim the same (symbol, txid)."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if not HEX_TXID.match(value):
        return None
    return value[2:] if value.startswith("0x") else value


w3 = make_provider()


def _network_key() -> str:
    return config["CURRENT_NETWORK"]


def _token_contracts(network):
    from .config import iter_token_contracts

    contracts = {}
    for token in config["TOKENS"][network]:
        for entry in iter_token_contracts(token):
            address = entry["contract_address"]
            contracts.setdefault(w3.to_checksum_address(address), []).append(token)
    return contracts


def handle_event(transaction) -> None:
    logger.info("new transaction: %r", transaction)


def walletnotify_shkeeper(symbol: str, txid: str, max_attempts=None) -> bool:
    """Notify SHKeeper about a transaction.

    Scanner callers omit max_attempts and retry until the core accepts, as
    before. Webhook background threads pass max_attempts so a down core
    cannot pile up unbounded retry loops; the dedup claim then stays pending
    and is reclaimed for retry after WEBHOOK_NOTIFY_CLAIM_TTL_SECONDS.
    """
    logger.warning("Notifying about %s/%s", symbol, txid)
    url = f'http://{config["SHKEEPER_HOST"]}/api/v1/walletnotify/{symbol}/{txid}'
    headers = {"X-Shkeeper-Backend-Key": config["SHKEEPER_KEY"]}

    attempt = 0
    while True:
        attempt += 1
        try:
            response = rq.post(url, headers=headers).json()
            if response.get("status") == "success":
                logger.warning("Notification success %s/%s", symbol, txid)
                return True
            logger.warning(
                "Notification failed %s/%s, response: %s",
                symbol,
                txid,
                response,
            )
        except Exception as exc:
            logger.warning("Notification error %s/%s: %s", symbol, txid, exc)
        if max_attempts is not None and attempt >= max_attempts:
            return False
        time.sleep(5)


# ── unified notification dedup ───────────────────────────────────────────
#
# Both webhook providers push the same deposits and the block scanner finds
# them too. Every path funnels through notify_tx, which atomically claims
# (symbol, txid) in the tx_notifications table: the first claimant delivers
# the notification, everyone else skips it. A crashed claimant leaves a
# pending row that is reclaimed after the TTL so retries still go through.

def _insert_ignore_clause():
    """Dialect-specific atomic insert-or-ignore for the dedup claim: only an
    actual DB-level conflict resolution can be atomic across concurrent
    webhook worker threads (mysql: INSERT IGNORE, sqlite: ON CONFLICT)."""
    dialect = db.engine.dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return lambda values: sqlite_insert(TxNotifications).values(
            values
        ).on_conflict_do_nothing(index_elements=["symbol", "txid"])
    if dialect in ("mysql", "mariadb"):
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        return lambda values: mysql_insert(TxNotifications).values(values).prefix_with(
            "IGNORE"
        )

    def fallback(values):
        # Unsupported dialect: plain insert, IntegrityError handled upstream.
        from sqlalchemy import insert as sql_insert

        return sql_insert(TxNotifications).values(values)

    return fallback


def claim_tx_notification(symbol: str, txid: str, source: str) -> bool:
    """Atomically claim (symbol, txid) for notification. Returns True when
    the caller owns the notification and must deliver it."""
    now = datetime.utcnow()
    ttl = timedelta(seconds=int(config.get("WEBHOOK_NOTIFY_CLAIM_TTL_SECONDS", 600)))
    row = {
        "symbol": symbol,
        "txid": txid,
        "source": source,
        "status": "pending",
        "claimed_at": now,
    }
    inserted = False
    for attempt in range(4):
        try:
            insert = _insert_ignore_clause()(row)
            result = db.session.execute(insert)
            db.session.commit()
            inserted = (result.rowcount or 0) > 0
            break
        except IntegrityError:
            db.session.rollback()
            break
        except Exception as exc:
            # Transient failures (lock contention, connection drops) must
            # fail closed: claiming here would duplicate the notification.
            db.session.rollback()
            if attempt == 3:
                logger.warning(
                    "Tx notification dedup store failed for %s/%s: %s",
                    symbol,
                    txid,
                    exc,
                )
                return False
            time.sleep(0.05 * (attempt + 1))
    if inserted:
        return True
    # The row exists already: only an expired pending claim may be retaken.
    reclaimed = (
        TxNotifications.query.filter_by(symbol=symbol, txid=txid, status="pending")
        .filter(TxNotifications.claimed_at < now - ttl)
        .update({"claimed_at": now, "source": source}, synchronize_session=False)
    )
    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.warning(
            "Tx notification dedup reclaim failed for %s/%s: %s", symbol, txid, exc
        )
        return False
    return reclaimed > 0


def complete_tx_notification(symbol: str, txid: str) -> None:
    try:
        (
            TxNotifications.query.filter_by(
                symbol=symbol, txid=txid, status="pending"
            ).update({"status": "done"}, synchronize_session=False)
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.warning(
            "Tx notification dedup complete failed for %s/%s: %s", symbol, txid, exc
        )


def notify_tx(symbol: str, txid: str, source: str, max_attempts=None) -> bool:
    """Deliver a deposit notification at most once per (symbol, txid) across
    both webhook providers and the block scanner."""
    if not txid:
        return False
    if not claim_tx_notification(symbol, txid, source):
        logger.warning(
            "Tx %s/%s already claimed, skipping duplicate notification",
            symbol,
            txid,
        )
        return False
    if max_attempts is None:
        delivered = walletnotify_shkeeper(symbol, txid)
    else:
        delivered = walletnotify_shkeeper(symbol, txid, max_attempts=max_attempts)
    if not delivered:
        logger.warning(
            "Notification for %s/%s not delivered, claim left pending for retry",
            symbol,
            txid,
        )
        return False
    complete_tx_notification(symbol, txid)
    return True


def _should_drain(sender: str, recipient: str, accounts: set, ref_block: int) -> bool:
    return (
        recipient in accounts
        and sender not in accounts
        and (chain_head(w3) - ref_block) < 40
    )


def _is_incoming(sender: str, recipient: str, accounts: set) -> bool:
    return recipient in accounts and sender not in accounts


# ── multi-source payment verification (funds-safety gate) ────────────────
#
# An incoming payment is auto-processed only when at least
# VERIFICATION_MIN_OPERATORS independent RPC operators agree on recipient,
# amount and confirmation depth. Otherwise it lands in the manual_reviews
# table and is NOT auto-credited; the scan loop re-verifies pending entries
# periodically.


def _verification_kwargs():
    return {
        "endpoints": config["FULLNODE_ENDPOINTS"],
        "timeout": int(config["VERIFICATION_TIMEOUT"]),
        "min_operators": int(config["VERIFICATION_MIN_OPERATORS"]),
        "min_confirmations": int(config["VERIFICATION_MIN_CONFIRMATIONS"]),
    }


def verify_incoming_payment(symbol, txid, recipient, token_contract=None) -> bool:
    """Multi-source verification gate for one incoming payment.

    Returns True only when enough independent operators agree on the
    transfer. Otherwise the payment is queued for manual review.
    """
    kwargs = _verification_kwargs()
    endpoints = kwargs.pop("endpoints")
    result = verify_transfer(
        endpoints,
        txid,
        token_contract=token_contract,
        **kwargs,
    )
    if result.status == "verified":
        logger.warning("Multi-source verification passed for %s/%s", symbol, txid)
        return True

    logger.warning(
        "MANUAL REVIEW required for %s/%s to %s — NOT auto-crediting: %s",
        symbol,
        txid,
        recipient,
        result.detail,
    )
    try:
        existing = ManualReview.query.filter_by(txid=txid, symbol=symbol).first()
        if existing is None:
            db.session.add(
                ManualReview(
                    txid=txid,
                    symbol=symbol,
                    recipient=recipient,
                    contract_address=token_contract,
                    reason=result.detail[:490],
                    status="pending",
                )
            )
        else:
            existing.reason = result.detail[:490]
            db.session.add(existing)
        db.session.commit()
    except Exception:
        db.session.rollback()
    return False


def recheck_manual_reviews() -> None:
    """Re-verify pending manual-review payments; process newly verified ones."""
    from .tasks import drain_account

    try:
        pending = ManualReview.query.filter_by(status="pending").all()
    except Exception:
        db.session.rollback()
        return

    for review in pending:
        # Prefer the contract recorded when the payment was first seen:
        # alias deployments (legacy token migrations) would otherwise never
        # re-verify because the canonical contract has no matching logs.
        token_contract = review.contract_address
        if token_contract is None and review.symbol != config["COIN_SYMBOL"]:
            token_contract = get_token_entry_contract(review.symbol)
        kwargs = _verification_kwargs()
        endpoints = kwargs.pop("endpoints")
        result = verify_transfer(
            endpoints,
            review.txid,
            token_contract=token_contract,
            **kwargs,
        )
        if result.status != "verified":
            continue
        logger.warning(
            "Manual review %s/%s now verified across %s operators — processing",
            review.symbol,
            review.txid,
            result.consistent_operators,
        )
        review.status = "verified"
        try:
            db.session.add(review)
            db.session.commit()
        except Exception:
            db.session.rollback()
            continue
        notify_tx(review.symbol, normalize_tx_hash(review.txid), "verification-recheck")
        drain_account.delay(review.symbol, review.recipient, token_contract)


def get_token_entry_contract(symbol):
    if symbol == config["COIN_SYMBOL"]:
        return None
    network = _network_key()
    if symbol in config["TOKENS"][network]:
        return config["TOKENS"][network][symbol]["contract_address"]
    return None


def handle_incoming_payment(
    symbol, txid, sender, recipient, accounts, ref_block, token_contract=None
) -> None:
    """Verify, notify and drain an incoming payment (funds-safety critical path)."""
    from .tasks import drain_account

    if not verify_incoming_payment(
        symbol, txid, recipient, token_contract=token_contract
    ):
        return
    notify_tx(symbol, normalize_tx_hash(txid), "scanner")
    if _should_drain(sender, recipient, accounts, ref_block):
        drain_account.delay(symbol, recipient, token_contract)


def process_block(block, accounts: set, last_batch_block: int) -> list[str]:
    """Process native coin transactions (ETH or chain coin)."""
    block_txs = []

    for transaction in block.transactions:
        tx_from = transaction["from"]
        tx_to = transaction.get("to")

        if tx_to is None:
            continue

        if tx_from in accounts or tx_to in accounts:
            handle_event(transaction)

            block_txs.append(tx_to.lower())
            block_txs.append(tx_from.lower())

            txid = transaction["hash"].hex()
            if _is_incoming(tx_from, tx_to, accounts):
                handle_incoming_payment(
                    config["COIN_SYMBOL"],
                    txid,
                    tx_from,
                    tx_to,
                    accounts,
                    last_batch_block,
                )
            else:
                # outgoing/self transfers originate from our own wallets
                notify_tx(config["COIN_SYMBOL"], normalize_tx_hash(txid), "scanner")

    return block_txs


def process_internal_transactions(
    block,
    accounts: set,
    token_addresses: list[str],
    block_txs: list[str],
) -> None:
    """Detect internal ETH transfers inside contract input data."""
    if not config.get("ENABLE_INTERNAL_TX_SCAN"):
        return

    account_fragments = {addr[2:].lower() for addr in accounts if len(addr) > 2}
    if not account_fragments:
        return

    automaton = ahocorasick.Automaton()
    for idx, fragment in enumerate(account_fragments):
        automaton.add_word(fragment, (idx, fragment))
    automaton.make_automaton()

    token_addrs_lower = {addr.lower() for addr in token_addresses}

    transactions = block["transactions"] if isinstance(block, dict) else block.transactions
    block_number = block["number"] if isinstance(block, dict) else block.number

    block_internal_txs = []

    for transaction in transactions:
        tx_to = transaction.get("to")
        if tx_to is None:
            continue

        if tx_to.lower() in token_addrs_lower:
            continue

        tx_input = tx_input_hex(transaction)
        if len(tx_input) <= 6:
            continue

        for _end_index, (_idx, found_address) in automaton.iter(tx_input):
            full_address = f"0x{found_address}"
            address_lower = full_address.lower()

            if address_lower in block_txs:
                logger.warning(
                    "There was already a regular %s tx to %s in block %s",
                    config["COIN_SYMBOL"],
                    full_address,
                    block_number,
                )
                continue

            if address_lower in block_internal_txs:
                logger.warning(
                    "Duplicate internal tx to %s in block %s skipped",
                    full_address,
                    block_number,
                )
                continue

            logger.warning(
                "Found internal tx %s to %s",
                transaction["hash"].hex(),
                full_address,
            )
            block_internal_txs.append(address_lower)
            txid = transaction["hash"].hex()
            # internal transfers are incoming payments by construction —
            # they must pass the same multi-source verification gate
            if verify_incoming_payment(config["COIN_SYMBOL"], txid, full_address):
                notify_tx(config["COIN_SYMBOL"], normalize_tx_hash(txid), "scanner")
            break


def _get_scan_blocks(start, end):
    try:
        with w3.batch_requests() as batch:
            for number in range(start, end + 1):
                batch.add(w3.eth.get_block(number, True))
            return batch.execute()
    except RPCRequestTooLarge:
        if start == end:
            return [w3.eth.get_block(start, True)]
        middle = (start + end) // 2
        return _get_scan_blocks(start, middle) + _get_scan_blocks(middle + 1, end)


def _get_transfer_logs(addresses, start, end):
    if not addresses:
        return []
    query = {
        "fromBlock": start, "toBlock": end,
        "address": addresses, "topics": [TRANSFER_TOPIC],
    }
    try:
        return w3.eth.get_logs(query)
    except RPCRequestTooLarge:
        if start == end:
            if len(addresses) == 1:
                raise
            return [
                log
                for address in addresses
                for log in w3.eth.get_logs({**query, "address": [address]})
            ]
        middle = (start + end) // 2
        return _get_transfer_logs(addresses, start, middle) + _get_transfer_logs(addresses, middle + 1, end)


def _validate_scan_batch(start, end, blocks, logs, previous_hash):
    if [block["number"] for block in blocks] != list(range(start, end + 1)):
        raise RuntimeError("RPC did not return every block in the requested range")
    if (
        (previous_hash is not None and blocks[0]["parentHash"] != previous_hash)
        or any(block["hash"] != following["parentHash"] for block, following in zip(blocks, blocks[1:]))
    ):
        raise RuntimeError("RPC returned blocks from different forks")

    hashes = {block["number"]: block["hash"] for block in blocks}
    for log in logs:
        if log.get("removed") or log["blockNumber"] not in hashes or hashes[log["blockNumber"]] != log["blockHash"]:
            raise RuntimeError("RPC returned logs from outside the scanned chain")


def process_token_transfers(contracts, accounts, transfers, end_block):
    for log in transfers:
        address = w3.to_checksum_address(log["address"])
        if address not in contracts:
            continue
        from_addr = w3.to_checksum_address("0x" + log["topics"][1].hex()[24:])
        to_addr = w3.to_checksum_address("0x" + log["topics"][2].hex()[24:])
        if from_addr not in accounts and to_addr not in accounts:
            continue

        handle_event(log)
        txid = log["transactionHash"].hex()
        for token_name in contracts[address]:
            if _is_incoming(from_addr, to_addr, accounts):
                handle_incoming_payment(
                    token_name, txid, from_addr, to_addr, accounts, end_block,
                    token_contract=address,
                )
            else:
                notify_tx(token_name, normalize_tx_hash(txid), "scanner")


def _save_last_block(app, block_number: int) -> None:
    settings = Settings.query.filter_by(name="last_block").first()
    settings.value = str(block_number)

    with app.app_context():
        db.session.add(settings)
        db.session.commit()
        db.session.close()


def _init_last_block(app) -> None:
    already_set = Settings.query.filter_by(name="last_block").first()
    locked = config["LAST_BLOCK_LOCKED"].lower() == "true"

    if not already_set and not locked:
        head = chain_head(w3)
        logger.warning("Setting last_block to chain head %s (not in DB)", head)

        with app.app_context():
            db.session.add(Settings(name="last_block", value=str(head)))
            db.session.commit()
            db.session.close()
            db.session.remove()
            db.engine.dispose()


# ── main scan loop ───────────────────────────────────────────────────────

def log_loop(last_checked_block: int, check_interval: int) -> None:
    from app import create_app

    app = create_app()
    app.app_context().push()

    contracts = _token_contracts(_network_key())
    token_addresses = list(contracts)
    batch_size = int(config["BLOCK_SCANNER_BATCH_SIZE"])
    scan_lag = int(config["BLOCK_SCAN_LAG"])

    while True:
        try:
            with w3.provider.consistent_scan():
                latest_block = chain_head(w3)
                target_block = max(0, latest_block - scan_lag)
                accounts = set(get_all_accounts())
                previous_hash = None

                if last_checked_block > latest_block:
                    logger.warning(
                        "last_checked_block (%s) > chain head (%s), waiting",
                        last_checked_block,
                        latest_block,
                    )

                while last_checked_block < target_block:
                    start = last_checked_block + 1
                    end = min(last_checked_block + batch_size, target_block)
                    logger.warning("Scanning blocks %s - %s", start, end)

                    blocks = _get_scan_blocks(start, end)
                    transfers = _get_transfer_logs(token_addresses, start, end)
                    _validate_scan_batch(start, end, blocks, transfers, previous_hash)

                    if end % int(config["VERIFICATION_RECHECK_EVERY_BLOCKS"]) <= end - start:
                        try:
                            recheck_manual_reviews()
                        except Exception as exc:
                            logger.warning("Manual review recheck failed: %s", exc)

                    for block in blocks:
                        block_txs = process_block(block, accounts, end)
                        process_internal_transactions(block, accounts, token_addresses, block_txs)
                    process_token_transfers(contracts, accounts, transfers, end)

                    _save_last_block(app, end)
                    previous_hash = blocks[-1]["hash"]
                    last_checked_block = end
        except RPCScanEndpointChanged as exc:
            logger.warning("%s", exc)

        time.sleep(check_interval)


# ── entry point ──────────────────────────────────────────────────────────

def events_listener() -> None:
    from app import create_app

    app = create_app()
    app.app_context().push()

    while True:
        if not get_all_accounts():
            logger.warning("No accounts yet — waiting 60 s before scanning")
            time.sleep(60)
            continue

        _init_last_block(app)

        try:
            settings = Settings.query.filter_by(name="last_block").first()
            log_loop(
                int(settings.value),
                int(config["CHECK_NEW_BLOCK_EVERY_SECONDS"]),
            )
        except Exception as exc:
            logger.exception("Scanner crashed: %s", exc)
            time.sleep(60)
