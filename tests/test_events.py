from unittest.mock import MagicMock, patch

from app.events import log_loop, process_block, process_internal_transactions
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
        block = {"number": 1, "transactions": []}
        batch.execute.return_value = [block]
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
            _save_last_block_hash,
            detect_and_rollback_reorg,
        )
        from app.models import Settings, db

        db.session.add(Settings(name="last_block", value="200"))
        db.session.commit()
        _save_last_block_hash(sqlite_app, 200, "0x" + "aa" * 32)

        with patch("app.events.w3") as mock_w3, patch.dict(
            "app.events.config", {"REORG_LOOKBACK_BLOCKS": 12}
        ):
            mock_w3.eth.get_block.return_value = {"hash": "0x" + "bb" * 32}
            new_cursor = detect_and_rollback_reorg(sqlite_app, 200)

        assert new_cursor == 188
        row = Settings.query.filter_by(name="last_block").first()
        assert row.value == "188"

    def test_no_reorg_keeps_cursor(self, sqlite_app):
        from app.events import (
            _save_last_block_hash,
            detect_and_rollback_reorg,
        )
        from app.models import Settings, db

        db.session.add(Settings(name="last_block", value="200"))
        db.session.commit()
        _save_last_block_hash(sqlite_app, 200, "0x" + "aa" * 32)

        with patch("app.events.w3") as mock_w3:
            mock_w3.eth.get_block.return_value = {"hash": "0x" + "aa" * 32}
            new_cursor = detect_and_rollback_reorg(sqlite_app, 200)

        assert new_cursor == 200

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
