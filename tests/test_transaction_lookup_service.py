"""Behavioral tests for TransactionLookupService (post-refactor parity)."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.services.transaction_lookup import TransactionLookupService


@pytest.fixture
def accounts():
    return ["0xOurWallet", "0xOther"]


@pytest.fixture
def mock_w3():
    w3 = MagicMock()
    w3.eth.block_number = 110
    w3.from_wei = lambda value, unit: Decimal(value) / Decimal(10**18)
    return w3


@pytest.fixture
def eth_config():
    return {
        "COIN_SYMBOL": "ETH",
        "CURRENT_NETWORK": "sepolia",
        "TOKENS": {
            "sepolia": {
                "ETH-USDT": {"contract_address": "0xTokenContract"},
            },
        },
    }


class TestLookupRouting:
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config", {"COIN_SYMBOL": "ETH", "CURRENT_NETWORK": "sepolia", "TOKENS": {"sepolia": {}}})
    def test_unknown_symbol_returns_error(self, mock_accounts, mock_w3):
        mock_accounts.return_value = []
        service = TransactionLookupService(mock_w3)

        result = service.lookup("UNKNOWN", "0xabc")

        assert result == {
            "status": "error",
            "msg": "Currency is not defined in config",
        }


class TestRegularCoinTransaction:
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_regular_receive(self, mock_config, mock_accounts, mock_w3, accounts, eth_config):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_config.get = lambda key, default=None: eth_config.get(key, default)
        mock_accounts.return_value = accounts

        tx = {
            "from": "0xSender",
            "to": "0xOurWallet",
            "value": 10**18,
            "blockNumber": 100,
        }
        mock_w3.eth.get_transaction.return_value = tx

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == [["0xOurWallet", Decimal(1), 10, "receive"]]
        mock_w3.eth.get_block.assert_not_called()

    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_regular_internal_both_known(self, mock_config, mock_accounts, mock_w3, eth_config):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_config.get = lambda key, default=None: eth_config.get(key, default)
        mock_accounts.return_value = ["0xOurWallet", "0xOther"]

        tx = {
            "from": "0xOurWallet",
            "to": "0xOther",
            "value": 0,
            "blockNumber": 100,
        }
        mock_w3.eth.get_transaction.return_value = tx

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == [["0xOurWallet", Decimal(0), 10, "internal"]]


class TestCoinExceptionHandling:
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_returns_empty_list_on_exception(
        self, mock_config, mock_accounts, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = []
        mock_w3.eth.get_transaction.side_effect = RuntimeError("rpc down")

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == []


class TestInternalCoinTransaction:
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_no_related_address_in_input_returns_error(
        self, mock_config, mock_accounts, mock_tx_input, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]
        mock_tx_input.return_value = "deadbeef"

        tx = {"from": "0xA", "to": "0xB", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        block = MagicMock()
        block.transactions = []
        mock_w3.eth.get_block.return_value = block

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == {
            "status": "error",
            "msg": "txid is not related to any known address",
        }

    @patch("app.services.transaction_lookup.trace_internal_transfers")
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_internal_receive_attributed_from_trace(
        self, mock_config, mock_accounts, mock_tx_input, mock_trace, mock_w3, eth_config
    ):
        """H2: the credited amount comes from the transaction's own callTracer
        attribution, never from a block-wide balance delta."""
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        tx = {"from": "0xContract", "to": "0xContract", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        mock_tx_input.return_value = "ourwallet"
        mock_trace.return_value = {"0xourwallet": 2 * 10**18}

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        mock_trace.assert_called_once_with(mock_w3, "0xtx1")
        assert result == [["0xOurWallet", Decimal(2), 60, "receive"]]

    @patch("app.services.transaction_lookup.trace_internal_transfers")
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_same_block_drain_does_not_cancel_real_deposit(
        self, mock_config, mock_accounts, mock_tx_input, mock_trace, mock_w3, eth_config
    ):
        """H2 regression: a drain of the deposit address in the same block
        nets the block-wide balance delta to ~zero; per-transaction trace
        attribution must still credit the real deposit amount."""
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        tx = {"from": "0xA", "to": "0xB", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        mock_tx_input.return_value = "ourwallet"
        # The tx itself delivered 3 ETH to the deposit address, regardless of
        # what other transactions in the block moved.
        mock_trace.return_value = {"0xourwallet": 3 * 10**18}

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == [["0xOurWallet", Decimal(3), 60, "receive"]]
        mock_w3.eth.get_balance.assert_not_called()

    @patch("app.services.transaction_lookup.trace_internal_transfers")
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_skips_zero_amount_internal(
        self, mock_config, mock_accounts, mock_tx_input, mock_trace, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        tx = {"from": "0xA", "to": "0xB", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        mock_tx_input.return_value = "ourwallet"
        mock_trace.return_value = {"0xourwallet": 0}

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == []

    @patch("app.services.transaction_lookup.trace_internal_transfers")
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_calldata_mention_without_trace_delivery_not_credited(
        self, mock_config, mock_accounts, mock_tx_input, mock_trace, mock_w3, eth_config
    ):
        """H1: calldata containing the deposit address proves nothing — only
        trace-proven value delivery counts."""
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        tx = {"from": "0xA", "to": "0xB", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        mock_tx_input.return_value = "ourwallet"
        mock_trace.return_value = {"0xattacker": 10**18}

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == []

    @patch("app.services.transaction_lookup.trace_internal_transfers")
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_trace_unavailable_fails_closed_with_error(
        self, mock_config, mock_accounts, mock_tx_input, mock_trace, mock_w3, eth_config
    ):
        """Fail-closed: without a trace there is no amount attribution, and
        the lookup must surface an error instead of crediting anything."""
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        tx = {"from": "0xA", "to": "0xB", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        mock_tx_input.return_value = "ourwallet"
        mock_trace.side_effect = RuntimeError("method not available")

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == {
            "status": "error",
            "msg": "internal transfer trace unavailable, cannot verify amount",
        }

    @patch("app.services.transaction_lookup.trace_internal_transfers")
    @patch("app.services.transaction_lookup.tx_input_hex")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_second_same_block_reference_still_attributed(
        self, mock_config, mock_accounts, mock_tx_input, mock_trace, mock_w3, eth_config
    ):
        """H2 regression: the old block-wide exclusivity filter silently
        dropped an address referenced by a second internal tx in the same
        block. Per-transaction attribution credits each tx independently."""
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        tx = {"from": "0xA", "to": "0xB", "value": 0, "blockNumber": 50}
        mock_w3.eth.get_transaction.return_value = tx
        mock_tx_input.return_value = "ourwallet"
        mock_trace.return_value = {"0xourwallet": 10**18}

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH", "0xtx1")

        assert result == [["0xOurWallet", Decimal(1), 60, "receive"]]
        mock_w3.eth.get_block.assert_not_called()


class TestTokenTransaction:
    @patch("app.services.transaction_lookup.Token")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_token_not_found_returns_error(
        self, mock_config, mock_accounts, mock_token_cls, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]
        mock_token_cls.return_value.get_token_transaction.return_value = []

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH-USDT", "0xtx1")

        assert result == {
            "status": "error",
            "msg": "txid is not found for this crypto ",
        }

    @patch("app.services.transaction_lookup.Token")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_token_transfer_receive(
        self, mock_config, mock_accounts, mock_token_cls, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        token = mock_token_cls.return_value
        token.get_token_transaction.return_value = [
            {
                "from": "0xSender",
                "to": "0xOurWallet",
                "amount": 1_000_000,
                "block_number": 100,
            },
        ]
        token.contract.functions.decimals.return_value.call.return_value = 6
        token.provider.to_checksum_address.side_effect = lambda addr: addr

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH-USDT", "0xtx1")

        assert result == [["0xOurWallet", Decimal(1), 10, "receive"]]

    @patch("app.services.transaction_lookup.Token")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_token_unrelated_returns_error(
        self, mock_config, mock_accounts, mock_token_cls, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = ["0xOurWallet"]

        token = mock_token_cls.return_value
        token.get_token_transaction.return_value = [
            {
                "from": "0xA",
                "to": "0xB",
                "amount": 1,
                "block_number": 100,
            },
        ]
        token.contract.functions.decimals.return_value.call.return_value = 6
        token.provider.to_checksum_address.side_effect = lambda addr: addr

        service = TransactionLookupService(mock_w3)
        result = service.lookup("ETH-USDT", "0xtx1")

        assert result == {
            "status": "error",
            "msg": "txid is not related to any known address",
        }

    @patch("app.services.transaction_lookup.Token")
    @patch("app.services.transaction_lookup.get_all_accounts")
    @patch("app.services.transaction_lookup.config")
    def test_token_exception_propagates(
        self, mock_config, mock_accounts, mock_token_cls, mock_w3, eth_config
    ):
        mock_config.__getitem__ = lambda self, key: eth_config[key]
        mock_accounts.return_value = []
        mock_token_cls.return_value.get_token_transaction.side_effect = ValueError(
            "rpc"
        )

        service = TransactionLookupService(mock_w3)

        with pytest.raises(ValueError, match="rpc"):
            service.lookup("ETH-USDT", "0xtx1")
