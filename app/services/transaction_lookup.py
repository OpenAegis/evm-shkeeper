from decimal import Decimal
from typing import Any, Optional

from ..config import config
from ..logging import logger
from ..rpc import scrub_text, trace_internal_transfers
from ..token import Token, get_all_accounts
from ..utils import tx_input_hex


def resolve_transaction_direction(
    tx_from: Optional[str],
    tx_to: Optional[str],
    known_accounts: set,
    provider=None,
) -> tuple[Optional[str], Optional[str]]:
    if provider:
        from_addr = provider.to_checksum_address(tx_from) if tx_from else None
        to_addr = provider.to_checksum_address(tx_to) if tx_to else None
    else:
        from_addr = tx_from
        to_addr = tx_to

    from_known = from_addr in known_accounts
    to_known = to_addr in known_accounts

    if from_known and to_known:
        return from_addr, "internal"
    if to_known:
        return to_addr, "receive"
    if from_known:
        return from_addr, "send"
    return None, None


class TransactionLookupService:
    def __init__(self, w3):
        self.w3 = w3

    def lookup(self, symbol: str, txid: str) -> Any:
        known_accounts = get_all_accounts()
        coin_symbol = config["COIN_SYMBOL"]
        network = config["CURRENT_NETWORK"]

        if symbol == coin_symbol:
            return self._lookup_coin_transaction(txid, coin_symbol, known_accounts)
        if symbol in config["TOKENS"][network]:
            return self._lookup_token_transaction(txid, symbol, known_accounts)
        return {"status": "error", "msg": "Currency is not defined in config"}

    def _lookup_coin_transaction(
        self,
        txid: str,
        coin_symbol: str,
        known_accounts: set,
    ) -> Any:
        try:
            transaction = self.w3.eth.get_transaction(txid)
            logger.warning("Checking transaction %s", txid)
            address, category = resolve_transaction_direction(
                transaction["from"],
                transaction["to"],
                known_accounts,
            )
            if category:
                return self._regular_coin_transaction(
                    transaction, txid, coin_symbol, address, category
                )
            return self._internal_coin_transaction(
                transaction, txid, coin_symbol, known_accounts
            )
        except Exception as exc:
            logger.warning({"status": "error", "msg": scrub_text(exc)})
            return []

    def _regular_coin_transaction(
        self,
        transaction,
        txid: str,
        coin_symbol: str,
        address: str,
        category: str,
    ) -> list:
        logger.warning(
            "Found related addresses in %s, checking it as a regular %s transaction",
            txid,
            coin_symbol,
        )
        amount = self.w3.from_wei(transaction["value"], "ether")
        confirmations = int(self.w3.eth.block_number) - int(transaction["blockNumber"])
        return [[address, amount, confirmations, category]]

    def _internal_coin_transaction(
        self,
        transaction,
        txid: str,
        coin_symbol: str,
        known_accounts: set,
    ) -> Any:
        logger.warning(
            "Addresses in %s is not related to any SHKeeper addresses. "
            "Checking %s as a smartcontract internal transaction",
            txid,
            txid,
        )
        # Amount attribution is per-transaction, taken from the transaction's
        # own execution trace (callTracer). Block-level balance deltas must
        # NOT be used: a same-block drain of the same deposit address would
        # cancel the real deposit out (net delta ≈ 0) or several deposits in
        # one block would be merged into one inflated amount.
        tx_input = tx_input_hex(transaction)
        candidates = [
            acc_addr
            for acc_addr in known_accounts
            if len(acc_addr) > 2 and acc_addr[2:].lower() in tx_input
        ]
        if not candidates:
            logger.warning("Did not find any related addresses in tx %s", txid)
            return {
                "status": "error",
                "msg": "txid is not related to any known address",
            }

        try:
            transfers = trace_internal_transfers(self.w3, txid)
        except Exception as exc:
            logger.warning(
                "Internal trace unavailable for tx %s: %s",
                txid,
                scrub_text(f"{type(exc).__name__}: {exc}"),
            )
            return {
                "status": "error",
                "msg": "internal transfer trace unavailable, cannot verify amount",
            }

        confirmations = max(
            0, int(self.w3.eth.block_number) - int(transaction["blockNumber"])
        )
        related_transactions = []
        for acc_addr in candidates:
            delivered_wei = transfers.get(acc_addr.lower(), 0)
            if delivered_wei <= 0:
                logger.warning(
                    "tx %s mentions %s in calldata but the trace shows no "
                    "value delivery to it — not crediting",
                    txid,
                    acc_addr,
                )
                continue
            amount = Decimal(self.w3.from_wei(delivered_wei, "ether"))
            if amount > 0:
                related_transactions.append(
                    [acc_addr, amount, confirmations, "receive"]
                )

        if not related_transactions:
            logger.warning(
                "There is not any transactions with amount > 0, respond with empty list"
            )
        return related_transactions

    def _lookup_token_transaction(
        self,
        txid: str,
        symbol: str,
        known_accounts: set,
    ) -> Any:
        from ..config import iter_token_contracts

        token_instance = Token(symbol)
        transactions_array = token_instance.get_token_transaction(txid)
        if not transactions_array:
            # The payment may have used a legacy alias deployment (for example
            # bridged USDT instead of USDt0); scan the other configured
            # contracts before giving up.
            for entry in iter_token_contracts(symbol):
                if entry["canonical"]:
                    continue
                alias_instance = Token(symbol, contract_entry=entry)
                transactions_array = alias_instance.get_token_transaction(txid)
                if transactions_array:
                    token_instance = alias_instance
                    logger.warning(
                        "Found %s transaction %s on legacy contract %s",
                        symbol,
                        txid,
                        entry["contract_address"],
                    )
                    break
        if not transactions_array:
            logger.warning(
                "There is not any token %s transaction with transactionID %s",
                symbol,
                txid,
            )
            return {"status": "error", "msg": "txid is not found for this crypto "}

        logger.warning(transactions_array)
        token_decimals = token_instance.contract.functions.decimals().call()
        related_transactions = []

        for transaction in transactions_array:
            address, category = resolve_transaction_direction(
                transaction["from"],
                transaction["to"],
                known_accounts,
                provider=token_instance.provider,
            )
            if not category:
                continue

            amount = Decimal(transaction["amount"]) / Decimal(10**token_decimals)
            confirmations = int(self.w3.eth.block_number) - int(
                transaction["block_number"]
            )
            related_transactions.append([address, amount, confirmations, category])

        if not related_transactions:
            logger.warning(
                "txid %s is not related to any known address for %s",
                txid,
                symbol,
            )
            return {
                "status": "error",
                "msg": "txid is not related to any known address",
            }
        return related_transactions
