from unittest.mock import MagicMock, patch

import pytest
from web3 import Web3

from app import events
from app.events import log_loop, process_block, process_internal_transactions
from app.rpc import RPCRequestTooLarge, RPCScanEndpointChanged, TRANSFER_TOPIC
from app.utils import chain_head


class TestChainHeadInEvents:
    def test_chain_head_after_batch_style_tuple(self):
        w3 = MagicMock()
        w3.eth.get_block_number.return_value = (42,)
        assert chain_head(w3) == 42


class TestProcessBlock:
    def test_skips_transactions_without_recipient(self):
        block = MagicMock()
        block.transactions = [
            {
                "from": "0x" + "1" * 40,
                "to": None,
                "hash": MagicMock(hex=lambda: "0xabababababababababababababababababababababababababababababababab"),
            },
        ]
        with patch("app.events.walletnotify_shkeeper") as notify:
            block_txs = process_block(block, set(), 100)
            notify.assert_not_called()
        assert block_txs == []

    def test_returns_involved_addresses(self):
        our_addr = "0x" + "aa" * 20
        sender = "0x" + "bb" * 20
        block = MagicMock()
        block.transactions = [
            {
                "from": sender,
                "to": our_addr,
                "hash": MagicMock(hex=lambda: "0xdededededededededededededededededededededededededededededededede"),
            },
        ]
        with (
            patch("app.events.walletnotify_shkeeper"),
            patch("app.events.handle_event"),
            patch("app.events._should_drain", return_value=False),
        ):
            block_txs = process_block(block, {our_addr}, 100)
        assert our_addr.lower() in block_txs
        assert sender.lower() in block_txs


class TestInternalTransactions:
    @patch("app.events.walletnotify_shkeeper")
    def test_notifies_on_address_in_input(self, notify):
        our_addr = "0x" + "ab" * 20
        accounts = {our_addr}
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": "0x" + "22" * 20,
                    "input": "0x" + "00" * 10 + our_addr[2:],
                    "hash": MagicMock(hex=lambda: "0xdededededededededededededededededededededededededededededededede"),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ), patch("app.events.verify_incoming_payment", return_value=True):
            process_internal_transactions(
                block, accounts, token_addresses=[], block_txs=[]
            )
        notify.assert_called_once_with("ETH", "dededededededededededededededededededededededededededededededede")

    @patch("app.events.walletnotify_shkeeper")
    def test_skipped_when_disabled(self, notify):
        block = {"number": 1, "transactions": []}
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": False, "COIN_SYMBOL": "ETH"},
        ):
            process_internal_transactions(block, set(), [], [])
        notify.assert_not_called()

    @patch("app.events.walletnotify_shkeeper")
    def test_skips_tx_to_token_contract(self, notify):
        our_addr = "0x" + "ab" * 20
        token_contract = "0x" + "cc" * 20
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": token_contract,
                    "input": "0x" + "00" * 10 + our_addr[2:],
                    "hash": MagicMock(hex=lambda: "0xbebebebebebebebebebebebebebebebebebebebebebebebebebebebebebebebe"),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ):
            process_internal_transactions(
                block,
                {our_addr},
                token_addresses=[token_contract],
                block_txs=[],
            )
        notify.assert_not_called()

    @patch("app.events.walletnotify_shkeeper")
    def test_skips_already_notified_regular_tx(self, notify):
        our_addr = "0x" + "ab" * 20
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": "0x" + "22" * 20,
                    "input": "0x" + "00" * 10 + our_addr[2:],
                    "hash": MagicMock(hex=lambda: "0xdededededededededededededededededededededededededededededededede"),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ):
            process_internal_transactions(
                block,
                {our_addr},
                token_addresses=[],
                block_txs=[our_addr.lower()],
            )
        notify.assert_not_called()

    @patch("app.events.walletnotify_shkeeper")
    def test_skips_short_input(self, notify):
        our_addr = "0x" + "ab" * 20
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": "0x" + "22" * 20,
                    "input": "0x1234",
                    "hash": MagicMock(hex=lambda: "0xdededededededededededededededededededededededededededededededede"),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ):
            process_internal_transactions(block, {our_addr}, [], [])
        notify.assert_not_called()

    @patch("app.events.walletnotify_shkeeper")
    def test_handles_bytes_input(self, notify):
        """web3 v6+ returns HexBytes for input, not str."""
        our_addr = "0x" + "ab" * 20
        accounts = {our_addr}
        raw_input = bytes.fromhex("deadbeef" + "00" * 10 + our_addr[2:])
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": "0x" + "22" * 20,
                    "input": raw_input,
                    "hash": MagicMock(hex=lambda: "0xcacacacacacacacacacacacacacacacacacacacacacacacacacacacacacacaca"),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ), patch("app.events.verify_incoming_payment", return_value=True):
            process_internal_transactions(block, accounts, [], [])
        notify.assert_called_once_with("ETH", "cacacacacacacacacacacacacacacacacacacacacacacacacacacacacacacaca")

    @patch("app.events.walletnotify_shkeeper")
    def test_dedup_internal_within_block(self, notify):
        """Only one notification per address per block."""
        our_addr = "0x" + "ab" * 20
        accounts = {our_addr}
        input_data = "0x" + "00" * 10 + our_addr[2:]
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": "0x" + "22" * 20,
                    "input": input_data,
                    "hash": MagicMock(hex=lambda: "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
                },
                {
                    "from": "0x" + "33" * 20,
                    "to": "0x" + "44" * 20,
                    "input": input_data,
                    "hash": MagicMock(hex=lambda: "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ), patch("app.events.verify_incoming_payment", return_value=True):
            process_internal_transactions(block, accounts, [], [])
        notify.assert_called_once_with("ETH", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")


class TestLogLoop:
    @patch("app.events._save_last_block")
    @patch("app.events.process_token_transfers")
    @patch("app.events.process_internal_transactions")
    @patch("app.events.process_block", return_value=[])
    @patch("app.events.get_all_accounts", return_value=["0x" + "a" * 40])
    @patch("app.events.chain_head", return_value=10)
    @patch("app.create_app")
    @patch("app.events.w3")
    def test_scans_until_caught_up(
        self,
        mock_w3,
        mock_create_app,
        mock_chain_head,
        *_mocks,
    ):
        mock_app = MagicMock()
        mock_create_app.return_value = mock_app

        batch = MagicMock()
        batch.execute.return_value = [_scan_block(n) for n in range(1, 9)]
        mock_w3.batch_requests.return_value.__enter__.return_value = batch

        with patch(
            "app.events.config",
            {
                "TOKENS": {"sepolia": {}},
                "CURRENT_NETWORK": "sepolia",
                "BLOCK_SCANNER_BATCH_SIZE": 12,
                "BLOCK_SCAN_LAG": 2,
                "CHECK_NEW_BLOCK_EVERY_SECONDS": 2,
                "VERIFICATION_RECHECK_EVERY_BLOCKS": 50,
            },
        ), patch("app.events.time.sleep", side_effect=InterruptedError):
            try:
                log_loop(0, 1)
            except InterruptedError:
                pass

        assert batch.add.call_count == 8  # head=10, lag=2 → scan blocks 1..8 only
        assert mock_chain_head.call_count >= 1

    @patch("app.events._save_last_block")
    @patch("app.events.process_token_transfers")
    @patch("app.events.process_internal_transactions")
    @patch("app.events.process_block", return_value=[])
    @patch("app.events.get_all_accounts", return_value=["0x" + "a" * 40])
    @patch("app.events.chain_head", return_value=10)
    @patch("app.create_app")
    @patch("app.events.w3")
    def test_waits_when_already_two_blocks_behind_head(
        self,
        mock_w3,
        mock_create_app,
        *_mocks,
    ):
        mock_create_app.return_value = MagicMock()

        with patch(
            "app.events.config",
            {
                "TOKENS": {"sepolia": {}},
                "CURRENT_NETWORK": "sepolia",
                "BLOCK_SCANNER_BATCH_SIZE": 12,
                "BLOCK_SCAN_LAG": 2,
                "CHECK_NEW_BLOCK_EVERY_SECONDS": 2,
                "VERIFICATION_RECHECK_EVERY_BLOCKS": 50,
            },
        ), patch("app.events.time.sleep", side_effect=InterruptedError):
            try:
                log_loop(8, 1)  # already at head - 2
            except InterruptedError:
                pass

        mock_w3.batch_requests.assert_not_called()


def _scan_block(number):
    return {"number": number, "hash": number, "parentHash": number - 1, "transactions": []}


@pytest.fixture
def scan_env(monkeypatch):
    monkeypatch.setitem(events.config, "BLOCK_SCANNER_BATCH_SIZE", 3)
    monkeypatch.setitem(events.config, "BLOCK_SCAN_LAG", 2)
    monkeypatch.setattr(events, "get_all_accounts", lambda: set())
    monkeypatch.setattr(events, "_token_contracts", lambda _: {"contract": ["token"]})
    with patch("app.create_app"), patch.object(events, "w3"), patch.object(events.time, "sleep", side_effect=InterruptedError):
        yield


def test_scanner_retries_from_saved_cursor_after_partial_logs(scan_env):
    blocks = MagicMock(side_effect=lambda start, end: [_scan_block(n) for n in range(start, end + 1)])
    seen = []

    def get_logs(query):
        start, end = query["fromBlock"], query["toBlock"]
        seen.append((start, end))
        if (start, end) == (4, 6):
            raise RPCRequestTooLarge
        if (start, end) == (6, 6):
            raise RuntimeError("right half failed")
        return []

    events.w3.eth.get_logs.side_effect = get_logs
    with (
        patch.object(events, "chain_head", return_value=9),
        patch.object(events, "_get_scan_blocks", blocks),
        patch.object(events, "_save_last_block") as save,
        patch.object(events, "process_block") as native,
    ):
        with pytest.raises(RuntimeError, match="right half failed"):
            log_loop(0, 6)
        assert [call.args[1] for call in save.call_args_list] == [3]
        assert [call.args[0]["number"] for call in native.call_args_list] == [1, 2, 3]
        assert seen == [(1, 3), (4, 6), (4, 5), (6, 6)]

        events.w3.eth.get_logs.side_effect = lambda query: seen.append((query["fromBlock"], query["toBlock"])) or []
        with pytest.raises(InterruptedError):
            log_loop(3, 6)
        assert [call.args[1] for call in save.call_args_list] == [3, 6, 7]
        assert [call.args[0]["number"] for call in native.call_args_list] == list(range(1, 8))
        assert seen[-2:] == [(4, 6), (7, 7)]


def test_scanner_rereads_head_after_switching_sources(scan_env):
    events.time.sleep.side_effect = [None, None, InterruptedError]
    with (
        patch.object(events, "chain_head", side_effect=[10, 6, 9]) as head,
        patch.object(events, "_get_scan_blocks", side_effect=[
            RPCScanEndpointChanged, [_scan_block(n) for n in range(5, 8)],
        ]) as blocks,
        patch.object(events, "_get_transfer_logs", return_value=[]),
        patch.object(events, "_save_last_block") as save,
        patch.object(events, "process_block") as native,
    ):
        with pytest.raises(InterruptedError):
            log_loop(4, 6)
        assert head.call_count == 3
        assert [call.args for call in blocks.call_args_list] == [(5, 7), (5, 7)]
        assert [call.args[1] for call in save.call_args_list] == [7]
        assert [call.args[0]["number"] for call in native.call_args_list] == [5, 6, 7]
        assert [call.args for call in events.time.sleep.call_args_list] == [(6,)] * 3


@pytest.mark.parametrize("blocks, logs, error", [
    ([_scan_block(5), _scan_block(7)], [], "every block"),
    ([_scan_block(5), {**_scan_block(6), "parentHash": "old fork"}, _scan_block(7)], [], "different forks"),
    ([_scan_block(n) for n in range(5, 8)], [{"blockNumber": 7, "blockHash": "old fork"}], "outside the scanned chain"),
])
def test_scanner_does_not_commit_incomplete_or_reorged_ranges(scan_env, blocks, logs, error):
    with (
        patch.object(events, "chain_head", return_value=9),
        patch.object(events, "_get_scan_blocks", return_value=blocks),
        patch.object(events, "_get_transfer_logs", return_value=logs),
        patch.object(events, "_save_last_block") as save,
        patch.object(events, "process_block") as native,
    ):
        with pytest.raises(RuntimeError, match=error):
            log_loop(4, 6)
        save.assert_not_called()
        native.assert_not_called()


def test_block_batch_splits_into_inclusive_subranges(monkeypatch):
    pending = []
    requests = []
    batch = MagicMock()

    def execute():
        numbers = tuple(pending)
        pending.clear()
        requests.append(numbers)
        if len(numbers) > 1 or numbers == (3,):
            raise RPCRequestTooLarge
        return [_scan_block(numbers[0])]

    batch.add.side_effect = lambda block: pending.append(block["number"])
    batch.execute.side_effect = execute
    mock_w3 = MagicMock()
    mock_w3.batch_requests.return_value.__enter__.return_value = batch
    mock_w3.eth.get_block.side_effect = lambda number, full: _scan_block(number)
    monkeypatch.setattr(events, "w3", mock_w3)
    assert events._get_scan_blocks(1, 3) == [_scan_block(n) for n in range(1, 4)]
    assert requests == [(1, 2, 3), (1, 2), (1,), (2,), (3,)]
    assert [call.args for call in mock_w3.eth.get_block.call_args_list][-2:] == [(3, True), (3, True)]


def test_combined_logs_and_alias_dispatch(monkeypatch):
    canonical, alias, other, sender, recipient = ("0x" + f"{n:040x}" for n in range(1, 6))
    contracts = {canonical: ["USDT"], alias: ["USDT"], other: ["USDC"]}
    topics = [bytes.fromhex(TRANSFER_TOPIC[2:]), bytes.fromhex(sender[2:].zfill(64)), bytes.fromhex(recipient[2:].zfill(64))]
    logs = [{"address": address, "topics": topics, "transactionHash": bytes([i]) * 32}
            for i, address in enumerate(contracts)]
    mock_w3 = MagicMock()
    mock_w3.eth.get_logs.return_value = logs
    mock_w3.to_checksum_address.side_effect = Web3.to_checksum_address
    monkeypatch.setattr(events, "w3", mock_w3)
    with patch.object(events, "handle_incoming_payment") as pay:
        transfers = events._get_transfer_logs(list(contracts), 10, 15)
        events.process_token_transfers(contracts, {recipient}, transfers, 15)
    mock_w3.eth.get_logs.assert_called_once_with({
        "fromBlock": 10, "toBlock": 15, "address": list(contracts), "topics": [TRANSFER_TOPIC],
    })
    assert [(call.args[0], call.kwargs["token_contract"]) for call in pay.call_args_list] == [
        ("USDT", canonical), ("USDT", alias), ("USDC", other),
    ]


class TestVerificationGateScanner:
    """Funds-safety: scanner incoming payments only notify after verification."""

    def _incoming_block(self):
        our_addr = "0x" + "aa" * 20
        sender = "0x" + "bb" * 20
        block = MagicMock()
        block.transactions = [
            {
                "from": sender,
                "to": our_addr,
                "hash": MagicMock(
                    hex=lambda: "0x" + "de" * 32
                ),
            },
        ]
        return block, our_addr

    def test_verified_incoming_payment_notifies(self):
        block, our_addr = self._incoming_block()
        with (
            patch("app.events.notify_tx") as notify,
            patch("app.events.handle_event"),
            patch("app.events.verify_incoming_payment", return_value=True),
            patch("app.events._should_drain", return_value=False),
        ):
            process_block(block, {our_addr}, 100)
        notify.assert_called_once()

    def test_unverified_incoming_payment_not_notified(self):
        block, our_addr = self._incoming_block()
        with (
            patch("app.events.notify_tx") as notify,
            patch("app.events.handle_event"),
            patch("app.events.verify_incoming_payment", return_value=False),
            patch("app.events._should_drain", return_value=True),
        ):
            process_block(block, {our_addr}, 100)
        notify.assert_not_called()

    def test_outgoing_transfer_bypasses_gate(self):
        our_addr = "0x" + "aa" * 20
        recipient = "0x" + "bb" * 20
        block = MagicMock()
        block.transactions = [
            {
                "from": our_addr,
                "to": recipient,
                "hash": MagicMock(hex=lambda: "0x" + "de" * 32),
            },
        ]
        with (
            patch("app.events.notify_tx") as notify,
            patch("app.events.handle_event"),
            patch("app.events.verify_incoming_payment") as verify,
        ):
            process_block(block, {our_addr}, 100)
        verify.assert_not_called()
        notify.assert_called_once_with("ETH", "de" * 32, "scanner")

    def test_unverified_internal_tx_not_notified(self):
        our_addr = "0x" + "ab" * 20
        block = {
            "number": 100,
            "transactions": [
                {
                    "from": "0x" + "11" * 20,
                    "to": "0x" + "22" * 20,
                    "input": "0x" + "00" * 10 + our_addr[2:],
                    "hash": MagicMock(hex=lambda: "0x" + "de" * 32),
                },
            ],
        }
        with patch.dict(
            "app.events.config",
            {"ENABLE_INTERNAL_TX_SCAN": True, "COIN_SYMBOL": "ETH"},
        ), patch("app.events.verify_incoming_payment", return_value=False), patch(
            "app.events.notify_tx"
        ) as notify:
            process_internal_transactions(block, {our_addr}, [], [])
        notify.assert_not_called()
