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
        ), patch("app.events.verify_incoming_payment", return_value=True), patch(
            "app.events.trace_internal_transfers",
            return_value={our_addr.lower(): 10**18},
        ):
            process_internal_transactions(
                block, accounts, token_addresses=[], block_txs=[]
            )
        notify.assert_called_once_with("ETH", "dededededededededededededededededededededededededededededededede")

    @patch("app.events.walletnotify_shkeeper")
    def test_calldata_without_trace_delivery_not_notified(self, notify):
        """H1: tx.input is attacker-controlled — an address appearing in
        calldata with no trace-proven value delivery must never notify."""
        our_addr = "0x" + "ab" * 20
        accounts = {our_addr}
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
        ), patch("app.events.verify_incoming_payment", return_value=True), patch(
            "app.events.trace_internal_transfers",
            return_value={"0x" + "99" * 20: 10**18},
        ):
            process_internal_transactions(block, accounts, [], [])
        notify.assert_not_called()

    @patch("app.events.walletnotify_shkeeper")
    def test_trace_failure_fail_closed(self, notify):
        """H1 fail-closed: when debug_traceTransaction errors, the internal
        transfer is NOT credited — no fallback to trusting calldata."""
        our_addr = "0x" + "ab" * 20
        accounts = {our_addr}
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
        ), patch("app.events.verify_incoming_payment", return_value=True) as verify, patch(
            "app.events.trace_internal_transfers",
            side_effect=RuntimeError("method not available"),
        ):
            process_internal_transactions(block, accounts, [], [])
        notify.assert_not_called()
        verify.assert_not_called()

    @patch("app.events.walletnotify_shkeeper")
    def test_verification_receives_internal_recipient(self, notify):
        """The verification gate must re-verify internal transfers as
        trace-attributed internal deliveries, not plain native transfers."""
        our_addr = "0x" + "ab" * 20
        accounts = {our_addr}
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
        ), patch(
            "app.events.verify_incoming_payment", return_value=True
        ) as verify, patch(
            "app.events.trace_internal_transfers",
            return_value={our_addr.lower(): 5 * 10**17},
        ):
            process_internal_transactions(block, accounts, [], [])
        verify.assert_called_once_with(
            "ETH", "0x" + "de" * 32, our_addr, internal_recipient=our_addr
        )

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
        ), patch("app.events.verify_incoming_payment", return_value=True), patch(
            "app.events.trace_internal_transfers",
            return_value={our_addr.lower(): 10**18},
        ):
            process_internal_transactions(block, accounts, [], [])
        notify.assert_called_once_with("ETH", "cacacacacacacacacacacacacacacacacacacacacacacacacacacacacacacaca")

    @patch("app.events.walletnotify_shkeeper")
    def test_dedup_internal_within_block(self, notify):
        """H2: two distinct internal transfers paying the same address in one
        block are attributed per transaction — both are reported (the
        notification layer dedups per (symbol, txid), never per address)."""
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
        ), patch("app.events.verify_incoming_payment", return_value=True), patch(
            "app.events.trace_internal_transfers",
            return_value={our_addr.lower(): 10**18},
        ):
            process_internal_transactions(block, accounts, [], [])
        assert notify.call_count == 2
        txids = sorted(call.args[1] for call in notify.call_args_list)
        assert txids == sorted(["a" * 64, "b" * 64])


class TestLogLoop:
    @patch("app.events._load_last_block_hash", return_value=(None, None))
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

    @patch("app.events._load_last_block_hash", return_value=(None, None))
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
    monkeypatch.setitem(events.config, "VERIFICATION_MIN_CONFIRMATIONS", 2)
    monkeypatch.setattr(events, "_load_last_block_hash", lambda: (None, None))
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


@pytest.mark.parametrize("cursor", [97, 99])
def test_scanner_retries_pending_notifications_on_irreducible_log_error(scan_env, cursor):
    events.w3.eth.get_logs.side_effect = RPCRequestTooLarge
    with (
        patch.object(events, "chain_head", return_value=cursor + 3),
        patch.object(events, "_get_scan_blocks", return_value=[_scan_block(cursor + 1)]),
        patch.object(events, "retry_pending_notifications") as retry,
        patch.object(events, "_save_last_block") as save,
    ):
        with pytest.raises(RPCRequestTooLarge):
            log_loop(cursor, 6)
        retry.assert_called_once_with()
        save.assert_not_called()


def test_scanner_rereads_head_after_switching_sources(scan_env):
    events.time.sleep.side_effect = [None, None, InterruptedError]
    events.w3.eth.get_block.return_value = _scan_block(4)
    with (
        patch.object(events, "chain_head", side_effect=[10, 6, 9]) as head,
        patch.object(events, "_load_last_block_hash", return_value=(4, "4")),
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
        assert [call.args for call in events.w3.eth.get_block.call_args_list] == [(4,)] * 3
        assert [call.args for call in blocks.call_args_list] == [(5, 7), (5, 7)]
        assert [call.args[1:] for call in save.call_args_list] == [(7, "7")]
        assert [call.args[0]["number"] for call in native.call_args_list] == [5, 6, 7]
        assert [call.args for call in events.time.sleep.call_args_list] == [(6,)] * 3


@pytest.mark.parametrize("anchor_block, error", [
    (None, None),
    (_scan_block(4), "different forks"),
])
def test_scanner_does_not_advance_without_valid_anchor(scan_env, anchor_block, error):
    events.w3.eth.get_block.return_value = anchor_block
    blocks = [{**_scan_block(5), "parentHash": "other fork"}, _scan_block(6), _scan_block(7)]
    with (
        patch.object(events, "chain_head", return_value=9),
        patch.object(events, "_load_last_block_hash", return_value=(4, "4")),
        patch.object(events, "_get_scan_blocks", return_value=blocks),
        patch.object(events, "_get_transfer_logs", return_value=[]),
        patch.object(events, "_save_last_block") as save,
        patch.object(events, "process_block") as native,
    ):
        if anchor_block is None:
            with pytest.raises(InterruptedError):
                log_loop(4, 6)
            events.w3.provider.mark_scan_endpoint_failed.assert_called_once_with(
                "RPC did not return scan anchor block 4"
            )
        else:
            with pytest.raises(RuntimeError, match=error):
                log_loop(4, 6)
        save.assert_not_called()
        native.assert_not_called()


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
            "app.events.trace_internal_transfers",
            return_value={our_addr.lower(): 10**18},
        ), patch(
            "app.events.notify_tx"
        ) as notify:
            process_internal_transactions(block, {our_addr}, [], [])
        notify.assert_not_called()


class TestReorgRollbackAndPendingCompensation:
    """H3 (reorg rollback & confirmation floor) and M3 (daemon-thread
    abandoned-claim compensation)."""

    def test_reorg_detected_rewinds_cursor(self, sqlite_app):
        from app.events import (
            _load_last_block_hash,
            _save_last_block,
            detect_and_rollback_reorg,
        )
        from app.models import Settings, db

        db.session.add(Settings(name="last_block", value="200"))
        db.session.commit()
        _save_last_block(sqlite_app, 200, "0x" + "aa" * 32)

        with patch("app.events.w3") as mock_w3, patch.dict(
            "app.events.config", {"REORG_LOOKBACK_BLOCKS": 12}
        ):
            mock_w3.eth.get_block.return_value = {"hash": "0x" + "bb" * 32}
            new_cursor, anchor = detect_and_rollback_reorg(sqlite_app, 200)

        assert new_cursor == 188
        assert anchor is None
        assert _load_last_block_hash() == (None, None)
        row = Settings.query.filter_by(name="last_block").first()
        assert row.value == "188"

    def test_no_reorg_keeps_cursor(self, sqlite_app):
        from app.events import (
            _load_last_block_hash,
            _save_last_block,
            detect_and_rollback_reorg,
        )
        from app.models import Settings, db

        db.session.add(Settings(name="last_block", value="200"))
        db.session.commit()
        _save_last_block(sqlite_app, 200, "0x" + "aa" * 32)
        assert _load_last_block_hash() == (200, "0x" + "aa" * 32)

        with patch("app.events.w3") as mock_w3:
            mock_w3.eth.get_block.return_value = {"hash": "0x" + "aa" * 32}
            new_cursor, anchor = detect_and_rollback_reorg(sqlite_app, 200)

        assert new_cursor == 200
        assert anchor == "0x" + "aa" * 32

    def test_effective_min_confirmations_takes_max(self):
        from app.events import _effective_min_confirmations

        with patch.dict(
            "app.events.config",
            {"BLOCK_SCAN_LAG": 12, "VERIFICATION_MIN_CONFIRMATIONS": 6},
        ):
            assert _effective_min_confirmations() == 12
        with patch.dict(
            "app.events.config",
            {"BLOCK_SCAN_LAG": 4, "VERIFICATION_MIN_CONFIRMATIONS": 15},
        ):
            assert _effective_min_confirmations() == 15

    def test_retry_pending_notifications_compensates_abandoned_claim(self, sqlite_app):
        from datetime import datetime, timedelta
        from app.events import retry_pending_notifications
        from app.models import TxNotifications, db

        stale_ts = datetime.utcnow() - timedelta(seconds=120)
        db.session.add(
            TxNotifications(
                symbol="ETH",
                txid="ab" * 32,
                source="alchemy-webhook",
                status="pending",
                claimed_at=stale_ts,
            )
        )
        db.session.commit()

        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            retried = retry_pending_notifications()

        assert retried == 1
        notify.assert_called_once()
        row = TxNotifications.query.filter_by(symbol="ETH", txid="ab" * 32).first()
        assert row.status == "done"
