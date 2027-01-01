import json
import re
import time
from datetime import datetime, timedelta

import ahocorasick
import requests as rq
from sqlalchemy.exc import IntegrityError

from . import rpc_policy
from .config import config
from .logging import logger
from .models import ManualReview, Settings, TxNotifications, db
from .rpc import scrub_text, trace_internal_transfers, verify_transfer
from .token import Token, get_all_accounts, make_provider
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


_scanner_endpoints = None
_loaded_policy = None


def refresh_scanner_policy():
    """Only the listener installs policies, never a request or payout worker."""
    if not config.get("RPC_POLICY_KEY", "").strip():
        return False
    try:
        info = rpc_policy.catalog()
        row = rpc_policy.read_row(info)
        if not row:
            return False
        version = info["catalog"], row["revision"]
        if (version == _loaded_policy and row["catalog"] == info["catalog"]
                and row["applied_revision"] == row["revision"] and not row["failed"]):
            return False
        try:
            if row["catalog"] != info["catalog"]:
                raise ValueError
            endpoints = rpc_policy.resolve(info, json.loads(row["selection"]))
            candidate = make_provider(endpoints=endpoints)
            # Keep the last working client if no candidate answers. Never move
            # the persisted cursor to the block returned by this probe.
            chain_head(candidate)
        except Exception:
            if not row["failed"]:
                rpc_policy.acknowledge(info, row)
                logger.warning("Scanner RPC selection unavailable; retaining previous sources")
            return False

        def install():
            global w3, _scanner_endpoints, _loaded_policy
            w3, _scanner_endpoints, _loaded_policy = candidate, endpoints, version

        return rpc_policy.acknowledge(info, row, install)
    except Exception:
        logger.warning("Cannot refresh scanner RPC policy; retaining current sources")
        return False


def _network_key() -> str:
    return config["CURRENT_NETWORK"]


def _token_contract_addresses() -> list[str]:
    """Collect contract addresses of all configured tokens on active network,
    including deprecated alias deployments."""
    from .config import iter_token_contracts

    network = _network_key()
    addresses = []
    for token in config["TOKENS"][network]:
        for entry in iter_token_contracts(token):
            addresses.append(entry["contract_address"])
    return addresses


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


# Grace period before a still-pending claim counts as abandoned: a live
# webhook worker retries bounded attempts over ~25s, so anything pending
# longer than this belongs to a dead thread/process (daemon threads are
# discarded silently on interpreter shutdown — the queue must compensate).
_PENDING_RETRY_GRACE_SECONDS = 60


def retry_pending_notifications(batch: int = 20) -> int:
    """Compensation loop for abandoned notification claims.

    Webhook deliveries run on daemon threads with bounded attempts; when a
    thread dies mid-flight (exception, shutdown discard) or exhausts its
    attempts while the core is down, the (symbol, txid) claim stays
    ``pending`` and without compensation the deposit would never reach
    SHKeeper. The scanner loop calls this periodically: pending claims older
    than the grace period are re-delivered (bounded attempts per pass) and
    marked done on success. Re-claiming uses the same TTL logic as
    ``claim_tx_notification``; a concurrent live worker cannot be double-
    delivered because its claim is fresh and its delivery loop is still
    inside the grace window.
    """
    from .tasks import drain_account  # noqa: F401 — import guards circularity parity

    now = datetime.utcnow()
    grace = timedelta(seconds=_PENDING_RETRY_GRACE_SECONDS)
    max_attempts = int(config.get("WEBHOOK_NOTIFY_MAX_ATTEMPTS", 5)) or 1
    retried = 0
    try:
        rows = (
            TxNotifications.query.filter_by(status="pending")
            .filter(TxNotifications.claimed_at < now - grace)
            .limit(batch)
            .all()
        )
    except Exception:
        db.session.rollback()
        return 0

    for row in rows:
        # Retake the stale claim atomically; skip when a fresher claimant exists.
        reclaimed = (
            TxNotifications.query.filter_by(
                symbol=row.symbol, txid=row.txid, status="pending"
            )
            .filter(TxNotifications.claimed_at == row.claimed_at)
            .update({"claimed_at": datetime.utcnow()}, synchronize_session=False)
        )
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            continue
        if not reclaimed:
            continue
        retried += 1
        try:
            delivered = walletnotify_shkeeper(
                row.symbol, row.txid, max_attempts=max_attempts
            )
        except Exception as exc:
            logger.warning(
                "Pending notification retry crashed for %s/%s: %s",
                row.symbol,
                row.txid,
                scrub_text(exc),
            )
            continue
        if delivered:
            logger.warning(
                "Compensated abandoned notification %s/%s",
                row.symbol,
                row.txid,
            )
            complete_tx_notification(row.symbol, row.txid)
        else:
            logger.warning(
                "Pending notification %s/%s still undeliverable, retry deferred",
                row.symbol,
                row.txid,
            )
    return retried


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


def _effective_min_confirmations() -> int:
    """Confirmation floor applied to both scanner lag and payment verification:
    always the stricter of BLOCK_SCAN_LAG and VERIFICATION_MIN_CONFIRMATIONS."""
    return max(
        int(config.get("BLOCK_SCAN_LAG", 0)),
        int(config.get("VERIFICATION_MIN_CONFIRMATIONS", 1)),
    )


def _verification_kwargs():
    return {
        "endpoints": _scanner_endpoints or config["FULLNODE_ENDPOINTS"],
        "timeout": int(config["VERIFICATION_TIMEOUT"]),
        "min_operators": int(config["VERIFICATION_MIN_OPERATORS"]),
        "min_confirmations": _effective_min_confirmations(),
    }


def verify_incoming_payment(symbol, txid, recipient, token_contract=None,
                            internal_recipient=None) -> bool:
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
        internal_recipient=internal_recipient,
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
        scrub_text(result.detail),
    )
    try:
        existing = ManualReview.query.filter_by(txid=txid, symbol=symbol).first()
        prefix = "[internal] " if internal_recipient else ""
        reason = (prefix + scrub_text(result.detail))[:490]
        if existing is None:
            db.session.add(
                ManualReview(
                    txid=txid,
                    symbol=symbol,
                    recipient=recipient,
                    contract_address=token_contract,
                    reason=reason,
                    status="pending",
                )
            )
        else:
            existing.reason = reason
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
        internal_recipient = (
            review.recipient
            if token_contract is None
            and (review.reason or "").startswith("[internal]")
            else None
        )
        result = verify_transfer(
            endpoints,
            review.txid,
            token_contract=token_contract,
            internal_recipient=internal_recipient,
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
    """Detect internal ETH transfers inside contract input data.

    tx.input is attacker-controlled calldata: containing a deposit address
    as bytes proves nothing about actual fund movement. Every candidate is
    therefore checked against ``debug_traceTransaction`` (callTracer) and
    only internal calls that actually delivered >0 wei to one of our
    addresses in a non-reverted frame are reported. If the trace call
    itself fails the payment is NOT notified — verification is failed
    closed, the scanner does not fall back to trusting calldata.
    """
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

    for transaction in transactions:
        tx_to = transaction.get("to")
        if tx_to is None:
            continue

        if tx_to.lower() in token_addrs_lower:
            continue

        tx_input = tx_input_hex(transaction)
        if len(tx_input) <= 6:
            continue

        matched_fragments = []
        for _end_index, (_idx, found_address) in automaton.iter(tx_input):
            if found_address not in matched_fragments:
                matched_fragments.append(found_address)
        if not matched_fragments:
            continue

        # Calldata candidates matched — verify actual internal value arrival
        # via the transaction trace before anything else. Each candidate is
        # attributed per transaction, so same-block drains or multiple
        # references never cancel or over-count each other.
        txid = transaction["hash"].hex()
        trace_error = None
        try:
            transfers = trace_internal_transfers(w3, txid)
        except Exception as exc:
            transfers = None
            trace_error = scrub_text(f"{type(exc).__name__}: {exc}")
            logger.warning(
                "Internal-transfer trace unavailable for tx %s (%s); "
                "notifying nothing — verification is fail-closed",
                txid,
                trace_error,
            )

        for fragment in matched_fragments:
            full_address = f"0x{fragment}"
            address_lower = full_address.lower()

            if address_lower in block_txs:
                logger.warning(
                    "There was already a regular %s tx to %s in block %s",
                    config["COIN_SYMBOL"],
                    full_address,
                    block_number,
                )
                continue

            if transfers is None:
                logger.warning(
                    "Candidate internal tx %s to %s not notified: trace failed",
                    txid,
                    full_address,
                )
                continue

            delivered_wei = transfers.get(address_lower, 0)
            if delivered_wei <= 0:
                logger.warning(
                    "Internal tx %s mentions %s in calldata but trace shows "
                    "no actual value delivery — ignoring attacker-controlled input",
                    txid,
                    full_address,
                )
                continue

            logger.warning(
                "Found internal tx %s to %s, trace-proven delivery %s wei",
                txid,
                full_address,
                delivered_wei,
            )
            # internal transfers are incoming payments by construction —
            # they must pass the same multi-source verification gate, and the
            # verifier additionally re-traces the transaction per operator.
            if verify_incoming_payment(
                config["COIN_SYMBOL"],
                txid,
                full_address,
                internal_recipient=full_address,
            ):
                notify_tx(config["COIN_SYMBOL"], normalize_tx_hash(txid), "scanner")
            break


def process_token_transfers(
    token_names: list[str],
    accounts: set,
    start_block: int,
    end_block: int,
) -> None:
    from .config import iter_token_contracts

    for token_name in token_names:
        for contract_entry in iter_token_contracts(token_name):
            token_instance = Token(token_name, contract_entry=contract_entry, provider=w3 if _scanner_endpoints else None)
            transfers = token_instance.get_all_transfers(start_block, end_block)

            for transaction in transfers:
                from_addr = token_instance.provider.to_checksum_address(
                    transaction["from"]
                )
                to_addr = token_instance.provider.to_checksum_address(
                    transaction["to"]
                )

                if from_addr not in accounts and to_addr not in accounts:
                    continue

                handle_event(transaction)
                if _is_incoming(from_addr, to_addr, accounts):
                    handle_incoming_payment(
                        token_name,
                        transaction["txid"],
                        from_addr,
                        to_addr,
                        accounts,
                        end_block,
                        token_contract=contract_entry["contract_address"],
                    )
                else:
                    # Notifications always use the canonical token name: alias
                    # deployments are legacy variants of the same asset and the
                    # core only knows the canonical crypto.
                    notify_tx(
                        token_name, normalize_tx_hash(transaction["txid"]), "scanner"
                    )


def _save_last_block(app, block_number: int) -> None:
    settings = Settings.query.filter_by(name="last_block").first()
    settings.value = str(block_number)

    with app.app_context():
        db.session.add(settings)
        db.session.commit()
        db.session.close()


def _save_last_block_hash(app, block_number: int, block_hash) -> None:
    """Persist the hash of the last scanned block for reorg detection."""
    row = Settings.query.filter_by(name="last_block_hash").first()
    if row is None:
        row = Settings(name="last_block_hash", value="")
    row.value = f"{block_number}:{block_hash}"

    with app.app_context():
        db.session.add(row)
        db.session.commit()
        db.session.close()


def _load_last_block_hash() -> tuple:
    """Return (block_number, hash) of the persisted scan cursor hash, or
    (None, None) when no hash has ever been stored."""
    row = Settings.query.filter_by(name="last_block_hash").first()
    if not row or not row.value or ":" not in row.value:
        return None, None
    number, _, stored_hash = row.value.partition(":")
    try:
        return int(number), stored_hash
    except ValueError:
        return None, None


def detect_and_rollback_reorg(app, last_checked_block: int) -> int:
    """Compare the chain's current view of ``last_checked_block`` with the
    hash persisted after scanning it. On mismatch the scanner must rewind:
    the cursor is monotonic by construction, so an on-chain reorg would
    otherwise silently lose the replacement transactions (or credit payments
    from the orphaned branch).

    Rewinds by ``REORG_LOOKBACK_BLOCKS`` blocks (never below 0) and persists
    the lowered cursor; dedup claims keep re-scanning idempotent.
    """
    stored_number, stored_hash = _load_last_block_hash()
    if stored_number is None or stored_number != last_checked_block:
        return last_checked_block

    try:
        block = w3.eth.get_block(last_checked_block)
    except Exception as exc:
        logger.warning(
            "Reorg check failed for block %s: %s",
            last_checked_block,
            scrub_text(exc),
        )
        return last_checked_block
    if block is None:
        return last_checked_block

    current_hash = block["hash"].hex() if hasattr(block["hash"], "hex") else str(block["hash"])
    if current_hash == stored_hash:
        return last_checked_block

    lookback = int(config.get("REORG_LOOKBACK_BLOCKS", 12))
    rewound = max(0, last_checked_block - lookback)
    logger.warning(
        "Chain reorg detected at block %s (stored hash %s != current %s); "
        "rewinding scan cursor to %s for rescan",
        last_checked_block,
        stored_hash,
        current_hash,
        rewound,
    )
    _save_last_block(app, rewound)
    # The stored hash no longer matches anything meaningful; clear it so the
    # next iteration re-anchors on the replacement branch.
    row = Settings.query.filter_by(name="last_block_hash").first()
    if row is not None:
        row.value = ""
        try:
            with app.app_context():
                db.session.add(row)
                db.session.commit()
        except Exception:
            db.session.rollback()
    return rewound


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

    network = _network_key()
    token_names = list(config["TOKENS"][network].keys())
    token_addresses = _token_contract_addresses()
    batch_size = int(config["BLOCK_SCANNER_BATCH_SIZE"])
    scan_lag = _effective_min_confirmations()

    while True:
        refresh_scanner_policy()
        last_checked_block = detect_and_rollback_reorg(app, last_checked_block)
        latest_block = chain_head(w3)
        target_block = max(0, latest_block - scan_lag)

        accounts = set(get_all_accounts())

        if last_checked_block > latest_block:
            logger.warning(
                "last_checked_block (%s) > chain head (%s), waiting",
                last_checked_block,
                latest_block,
            )
            time.sleep(check_interval)
            continue

        if last_checked_block >= target_block:
            logger.debug(
                "Within %s blocks of head (checked=%s, head=%s), waiting",
                scan_lag,
                last_checked_block,
                latest_block,
            )
            time.sleep(check_interval)
            continue

        first_batch = True
        while last_checked_block < target_block:
            if not first_batch and refresh_scanner_policy():
                # Recheck reorg and target height on the new source.
                break
            first_batch = False
            start = last_checked_block + 1
            end = min(last_checked_block + batch_size, target_block)

            logger.warning("Scanning blocks %s - %s", start, end)

            if end % int(config["VERIFICATION_RECHECK_EVERY_BLOCKS"]) < batch_size:
                try:
                    recheck_manual_reviews()
                except Exception as exc:
                    logger.warning("Manual review recheck failed: %s", exc)
                try:
                    retry_pending_notifications()
                except Exception as exc:
                    logger.warning(
                        "Pending notification retry failed: %s", scrub_text(exc)
                    )

            last_block_hash = None
            with w3.batch_requests() as batch:
                for block_num in range(start, end + 1):
                    batch.add(w3.eth.get_block(block_num, True))

                for block in batch.execute():
                    block_txs = process_block(block, accounts, end)
                    process_internal_transactions(
                        block,
                        accounts,
                        token_addresses,
                        block_txs,
                    )
                    bhash = (
                        block.get("hash")
                        if isinstance(block, dict)
                        else getattr(block, "hash", None)
                    )
                    if bhash is not None:
                        last_block_hash = (
                            bhash.hex() if hasattr(bhash, "hex") else str(bhash)
                        )

            process_token_transfers(token_names, accounts, start, end)

            last_checked_block = end
            _save_last_block(app, end)
            if last_block_hash is not None:
                _save_last_block_hash(app, end, last_block_hash)

            # 节流：避免连续批请求压爆 RPC 限额（QuickNode 20/s），
            # 每批后短暂休眠，让限流恢复。
            time.sleep(0.5)

        time.sleep(check_interval)


# ── entry point ──────────────────────────────────────────────────────────

def events_listener() -> None:
    from app import create_app

    app = create_app()
    app.app_context().push()

    while True:
        refresh_scanner_policy()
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
