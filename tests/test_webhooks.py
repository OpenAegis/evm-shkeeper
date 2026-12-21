import gzip
import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from app import db
from app.events import normalize_tx_hash, notify_tx
from app.models import Accounts, Settings, TxNotifications

COIN = "ETH"
SEPOLIA_NETWORK = "sepolia"

# Token contract fixtures: canonical USDT plus one deprecated alias, mirroring
# how chain configs register legacy deployments.
CANONICAL_USDT = "0x" + "c1" * 20
ALIAS_USDT = "0x" + "a1" * 20
USDT_ENTRY = {
    "contract_address": CANONICAL_USDT,
    "abi": "[]",
    "aliases": [{"contract_address": ALIAS_USDT}],
}
TOKENS = {SEPOLIA_NETWORK: {"ETH-USDT": USDT_ENTRY}}

OWNER = "0x" + "ab" * 20
STRANGER = "0x" + "cd" * 20
TX_NATIVE = "ab" * 32
TX_TOKEN = "cd" * 32
TX_INTERNAL = "ef" * 32

ALCHEMY_KEY = "whsec-test-signing-key"
QN_TOKEN = "qn-security-token"


def _account(address=OWNER, crypto="ETH"):
    row = Accounts(address=address, crypto=crypto, amount=0, status="active")
    db.session.add(row)
    db.session.commit()
    return row


def _alchemy_payload(tx_hash, category, to_addr, contract=None, removed=False):
    item = {
        "hash": "0x" + tx_hash,
        "fromAddress": STRANGER,
        "toAddress": to_addr,
        "category": category,
        "rawContract": {"address": contract} if contract else None,
        "log": {"removed": removed},
    }
    return {
        "webhookId": "wh_test",
        "id": "whevt_test",
        "type": "ADDRESS_ACTIVITY",
        "event": {"network": "ETH_SEPOLIA", "activity": [item]},
    }


def _sign_alchemy(body, key=ALCHEMY_KEY):
    return hmac.new(key.encode(), body, hashlib.sha256).hexdigest()


def _sign_quicknode(body, nonce="nonce-1", ts=None, key=QN_TOKEN):
    ts = str(ts if ts is not None else int(time.time()))
    sig = hmac.new(key.encode(), nonce.encode() + ts.encode() + body, hashlib.sha256).hexdigest()
    return nonce, ts, sig


@pytest.fixture
def webhook_config():
    """Config values the webhook module reads via app.webhooks.config."""
    values = {
        "COIN_SYMBOL": COIN,
        "CHAIN_NAME": "ethereum",
        "CURRENT_NETWORK": SEPOLIA_NETWORK,
        "TOKENS": TOKENS,
        "WEBHOOK_NOTIFY_MAX_ATTEMPTS": 1,
        "WEBHOOK_NOTIFY_CLAIM_TTL_SECONDS": 600,
        "WEBHOOK_SIGNATURE_TOLERANCE_SECONDS": 300,
        "ALCHEMY_WEBHOOK_SIGNING_KEY": ALCHEMY_KEY,
        "ALCHEMY_NOTIFY_TOKEN": "",
        "QUICKNODE_STREAMS_API_KEY": "",
        "QUICKNODE_STREAMS_SECURITY_TOKEN": QN_TOKEN,
        "WEBHOOK_PUBLIC_URL": "https://backend.example.com",
    }
    # Deposits in these tests are fixtures, not real chain transactions:
    # default the multi-source verification gate to pass so the dedup/notify
    # behaviour under test is exercised; gate behaviour itself is covered in
    # TestVerificationGate below.
    with patch.dict("app.webhooks.config", values, clear=False), patch(
        "app.webhooks.verify_incoming_payment", return_value=True
    ):
        yield values


@pytest.fixture
def client(sqlite_app):
    from app.webhooks import webhook_blueprint

    sqlite_app.register_blueprint(webhook_blueprint)
    return sqlite_app.test_client()


class TestNormalizeTxHash:
    def test_strips_prefix_and_lowercases(self):
        assert normalize_tx_hash("0x" + "AB" * 32) == "ab" * 32

    def test_accepts_bare_hex(self):
        assert normalize_tx_hash("ab" * 32) == "ab" * 32

    def test_rejects_garbage(self):
        assert normalize_tx_hash("0xdead") is None
        assert normalize_tx_hash(None) is None
        assert normalize_tx_hash("") is None


class TestAlchemyEndpoint:
    def test_valid_signature_accepted(self, client, webhook_config):
        _account()
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        body = json.dumps(payload).encode()
        with patch("app.webhooks._dispatch") as dispatch:
            response = client.post(
                "/webhooks/alchemy",
                data=body,
                headers={"X-Alchemy-Signature": _sign_alchemy(body)},
                content_type="application/json",
            )
        assert response.status_code == 202
        assert dispatch.called

    def test_bad_signature_rejected(self, client, webhook_config):
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        body = json.dumps(payload).encode()
        response = client.post(
            "/webhooks/alchemy",
            data=body,
            headers={"X-Alchemy-Signature": "0" * 64},
            content_type="application/json",
        )
        assert response.status_code == 403

    def test_tampered_body_rejected(self, client, webhook_config):
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        body = json.dumps(payload).encode()
        signature = _sign_alchemy(body)
        tampered = body.replace(STRANGER.encode(), OWNER.encode())
        response = client.post(
            "/webhooks/alchemy",
            data=tampered,
            headers={"X-Alchemy-Signature": signature},
            content_type="application/json",
        )
        assert response.status_code == 403

    def test_fail_closed_without_keys(self, client):
        """No signing key persisted or configured: even a correctly-shaped
        request is rejected rather than trusted."""
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        body = json.dumps(payload).encode()
        with patch.dict("app.webhooks.config", {"ALCHEMY_WEBHOOK_SIGNING_KEY": ""}, clear=False):
            response = client.post(
                "/webhooks/alchemy",
                data=body,
                headers={"X-Alchemy-Signature": _sign_alchemy(body)},
                content_type="application/json",
            )
        assert response.status_code == 403

    def test_persisted_key_accepted(self, client, webhook_config):
        """Keys the sync task persisted in settings unlock the endpoint."""
        db.session.add(
            Settings(
                name=f"webhook:alchemy:ethereum:{SEPOLIA_NETWORK}:signing_key",
                value=ALCHEMY_KEY,
            )
        )
        db.session.commit()
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        body = json.dumps(payload).encode()
        with patch.dict("app.webhooks.config", {"ALCHEMY_WEBHOOK_SIGNING_KEY": ""}, clear=False):
            response = client.post(
                "/webhooks/alchemy",
                data=body,
                headers={"X-Alchemy-Signature": _sign_alchemy(body)},
                content_type="application/json",
            )
        assert response.status_code == 202


class TestAlchemyEventHandling:
    def test_native_transfer_notified(self, webhook_config):
        _account()
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert notified == [(COIN, TX_NATIVE)]
        notify.assert_called_once()

    def test_token_transfer_on_alias_uses_canonical_symbol(self, webhook_config):
        _account()
        payload = _alchemy_payload(TX_TOKEN, "token", OWNER, contract=ALIAS_USDT)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert notified == [("ETH-USDT", TX_TOKEN)]
        args, _ = notify.call_args
        assert args[0] == "ETH-USDT"
        assert args[1] == TX_TOKEN

    def test_unconfigured_contract_skipped(self, webhook_config):
        _account()
        payload = _alchemy_payload(TX_TOKEN, "token", OWNER, contract="0x" + "99" * 20)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert notified == []
        notify.assert_not_called()

    def test_stranger_transfer_skipped(self, webhook_config):
        _account()
        payload = _alchemy_payload(TX_NATIVE, "external", STRANGER)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert notified == []
        notify.assert_not_called()

    def test_reorged_transfer_skipped(self, webhook_config):
        _account()
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER, removed=True)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert notified == []
        notify.assert_not_called()

    def test_internal_transfer_notified(self, webhook_config):
        _account()
        payload = _alchemy_payload(TX_INTERNAL, "internal", OWNER)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert notified == [(COIN, TX_INTERNAL)]
        notify.assert_called_once()

    def test_replay_only_notifies_once(self, webhook_config):
        """The provider retries deliveries at least once; the dedup layer
        must collapse replays of the same (symbol, txid)."""
        _account()
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            first = handle_alchemy_event(payload)
            replay = handle_alchemy_event(dict(payload, id="whevt_replay"))
        assert first == [(COIN, TX_NATIVE)]
        assert replay == []
        notify.assert_called_once()


class TestQuickNodeEndpoint:
    def _body(self):
        return json.dumps(
            [{"kind": "native", "txid": "0x" + TX_NATIVE, "from": STRANGER, "to": OWNER}]
        ).encode()

    def test_valid_signature_accepted(self, client, webhook_config):
        _account()
        body = self._body()
        nonce, ts, sig = _sign_quicknode(body)
        with patch("app.webhooks._dispatch") as dispatch:
            response = client.post(
                "/webhooks/quicknode",
                data=body,
                headers={
                    "X-QN-Nonce": nonce,
                    "X-QN-Timestamp": ts,
                    "X-QN-Signature": sig,
                },
                content_type="application/json",
            )
        assert response.status_code == 202
        assert dispatch.called

    def test_bad_signature_rejected(self, client, webhook_config):
        body = self._body()
        response = client.post(
            "/webhooks/quicknode",
            data=body,
            headers={
                "X-QN-Nonce": "n",
                "X-QN-Timestamp": str(int(time.time())),
                "X-QN-Signature": "0" * 64,
            },
            content_type="application/json",
        )
        assert response.status_code == 403

    def test_stale_timestamp_rejected(self, client, webhook_config):
        body = self._body()
        stale = int(time.time()) - 400
        nonce, ts, sig = _sign_quicknode(body, ts=stale)
        response = client.post(
            "/webhooks/quicknode",
            data=body,
            headers={"X-QN-Nonce": nonce, "X-QN-Timestamp": ts, "X-QN-Signature": sig},
            content_type="application/json",
        )
        assert response.status_code == 403

    def test_gzip_body_verified_after_decompress(self, client, webhook_config):
        body = self._body()
        compressed = gzip.compress(body)
        nonce, ts, sig = _sign_quicknode(body)
        with patch("app.webhooks._dispatch") as dispatch:
            response = client.post(
                "/webhooks/quicknode",
                data=compressed,
                headers={
                    "X-QN-Nonce": nonce,
                    "X-QN-Timestamp": ts,
                    "X-QN-Signature": sig,
                    "Content-Encoding": "gzip",
                },
                content_type="application/json",
            )
        assert response.status_code == 202
        assert dispatch.called

    def test_fail_closed_without_token(self, client):
        body = self._body()
        nonce, ts, sig = _sign_quicknode(body)
        with patch.dict("app.webhooks.config", {"QUICKNODE_STREAMS_SECURITY_TOKEN": ""}, clear=False):
            response = client.post(
                "/webhooks/quicknode",
                data=body,
                headers={"X-QN-Nonce": nonce, "X-QN-Timestamp": ts, "X-QN-Signature": sig},
                content_type="application/json",
            )
        assert response.status_code == 403


class TestQuickNodeEventHandling:
    def test_bloom_false_positive_dropped(self, webhook_config):
        """The filter may bloom-match strangers; server-side validation must
        drop them before notifying."""
        _account()
        payload = [
            {"kind": "native", "txid": "0x" + TX_NATIVE, "from": STRANGER, "to": STRANGER}
        ]
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_quicknode_event

            notified = handle_quicknode_event(payload)
        assert notified == []
        notify.assert_not_called()

    def test_token_candidate_notified(self, webhook_config):
        _account()
        payload = [
            {
                "kind": "token",
                "txid": "0x" + TX_TOKEN,
                "contract": CANONICAL_USDT.lower(),
                "from": STRANGER,
                "to": OWNER,
            }
        ]
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_quicknode_event

            notified = handle_quicknode_event(payload)
        assert notified == [("ETH-USDT", TX_TOKEN)]
        args, _ = notify.call_args
        assert args[0] == "ETH-USDT"


class TestUnifiedDedup:
    def _alchemy(self, tx_hash=TX_NATIVE):
        return _alchemy_payload(tx_hash, "external", OWNER)

    def _quicknode(self, tx_hash=TX_NATIVE):
        return [{"kind": "native", "txid": "0x" + tx_hash, "from": STRANGER, "to": OWNER}]

    def test_scanner_webhook_collapse(self, webhook_config):
        """A deposit seen by the scanner and pushed by both webhook
        providers must produce exactly one core notification."""
        _account()
        from app.webhooks import handle_alchemy_event, handle_quicknode_event

        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            scanner = notify_tx(COIN, TX_NATIVE, "scanner")
            alchemy = handle_alchemy_event(self._alchemy())
            quicknode = handle_quicknode_event(self._quicknode())
        assert scanner is True
        assert alchemy == []
        assert quicknode == []
        notify.assert_called_once_with(COIN, TX_NATIVE)

    def test_webhook_first_scanner_skips(self, webhook_config):
        _account()
        from app.webhooks import handle_alchemy_event

        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            alchemy = handle_alchemy_event(self._alchemy())
            scanner = notify_tx(COIN, TX_NATIVE, "scanner")
        assert alchemy == [(COIN, TX_NATIVE)]
        assert scanner is False
        notify.assert_called_once()

    def test_concurrent_dual_provider_single_notification(self, webhook_config, sqlite_app):
        """Both providers push the same deposit at the same moment — as they
        will in production — and exactly one delivery must win the claim."""
        _account()
        from app.webhooks import handle_alchemy_event, handle_quicknode_event

        barrier = threading.Barrier(2)
        delivered = []
        lock = threading.Lock()

        def fake_walletnotify(symbol, txid, max_attempts=None):
            time.sleep(0.01)  # widen the race window
            with lock:
                delivered.append((symbol, txid))
            return True

        results = {}

        def run_alchemy():
            # worker threads run their own app context, like production
            with sqlite_app.app_context():
                barrier.wait()
                results["alchemy"] = handle_alchemy_event(self._alchemy())

        def run_quicknode():
            with sqlite_app.app_context():
                barrier.wait()
                results["quicknode"] = handle_quicknode_event(self._quicknode())

        with patch("app.events.walletnotify_shkeeper", side_effect=fake_walletnotify):
            threads = [threading.Thread(target=fn) for fn in (run_alchemy, run_quicknode)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert len(delivered) == 1, f"expected exactly one delivery, got {delivered}"
        assert delivered[0] == (COIN, TX_NATIVE)
        winners = sum(1 for value in results.values() if value)
        assert winners == 1

    def test_endpoints_concurrent_delivery_single_notification(
        self, client, webhook_config, sqlite_app
    ):
        """End to end through both HTTP endpoints: real signature
        verification, real dispatch threads, both providers posting the same
        deposit at the same time — exactly one core notification."""
        _account()
        alchemy_body = json.dumps(self._alchemy()).encode()
        quicknode_body = json.dumps(self._quicknode()).encode()
        nonce, ts, sig = _sign_quicknode(quicknode_body)

        delivered = []
        lock = threading.Lock()

        def fake_walletnotify(symbol, txid, max_attempts=None):
            time.sleep(0.02)  # widen the race window
            with lock:
                delivered.append((symbol, txid))
            return True

        barrier = threading.Barrier(2)
        responses = {}

        def post_alchemy():
            # separate clients: the shared werkzeug test client is not
            # thread-safe, unlike the gunicorn workers this emulates
            barrier.wait()
            responses["alchemy"] = sqlite_app.test_client().post(
                "/webhooks/alchemy",
                data=alchemy_body,
                headers={"X-Alchemy-Signature": _sign_alchemy(alchemy_body)},
                content_type="application/json",
            )

        def post_quicknode():
            barrier.wait()
            responses["quicknode"] = sqlite_app.test_client().post(
                "/webhooks/quicknode",
                data=quicknode_body,
                headers={"X-QN-Nonce": nonce, "X-QN-Timestamp": ts, "X-QN-Signature": sig},
                content_type="application/json",
            )

        deadline = time.time() + 10
        with patch("app.events.walletnotify_shkeeper", side_effect=fake_walletnotify):
            threads = [threading.Thread(target=fn) for fn in (post_alchemy, post_quicknode)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            while time.time() < deadline and not delivered:
                time.sleep(0.01)
            time.sleep(0.3)  # let the losing thread finish its claim attempt

        assert responses["alchemy"].status_code == 202
        assert responses["quicknode"].status_code == 202
        assert delivered == [(COIN, TX_NATIVE)]

    def test_pending_claim_reclaimed_after_ttl(self, webhook_config):
        """A claimant that crashed mid-delivery leaves a pending row; after
        the TTL a later push must retry the notification."""
        _account()
        from app.webhooks import handle_alchemy_event

        stale = datetime.utcnow() - timedelta(seconds=3600)
        db.session.add(
            TxNotifications(
                symbol=COIN, txid=TX_NATIVE, source="alchemy-webhook",
                status="pending", claimed_at=stale,
            )
        )
        db.session.commit()
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            notified = handle_alchemy_event(self._alchemy())
        assert notified == [(COIN, TX_NATIVE)]
        notify.assert_called_once()

    def test_pending_claim_within_ttl_not_duplicated(self, webhook_config):
        _account()
        from app.webhooks import handle_alchemy_event

        db.session.add(
            TxNotifications(
                symbol=COIN, txid=TX_NATIVE, source="scanner",
                status="pending", claimed_at=datetime.utcnow(),
            )
        )
        db.session.commit()
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            notified = handle_alchemy_event(self._alchemy())
        assert notified == []
        notify.assert_not_called()

    def test_failed_delivery_retried_on_next_push(self, webhook_config):
        """The core was down for the first push (bounded attempts), and the
        provider's retry delivery still gets through."""
        _account()
        from app.webhooks import handle_alchemy_event

        with patch("app.events.walletnotify_shkeeper", return_value=False):
            first = handle_alchemy_event(self._alchemy())
        assert first == []
        row = TxNotifications.query.filter_by(symbol=COIN, txid=TX_NATIVE).one()
        assert row.status == "pending"

        # Simulate the retry arriving after the claim TTL expired.
        row.claimed_at = datetime.utcnow() - timedelta(seconds=3600)
        db.session.commit()
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            second = handle_alchemy_event(dict(self._alchemy(), id="whevt_retry"))
        assert second == [(COIN, TX_NATIVE)]
        notify.assert_called_once()
        assert TxNotifications.query.filter_by(symbol=COIN, txid=TX_NATIVE).one().status == "done"

    def test_native_and_token_in_same_tx_notified_separately(self, webhook_config):
        """Dedup is per (symbol, txid): a tx carrying both a native deposit
        and a token deposit still credits both assets."""
        _account()
        payload = _alchemy_payload(TX_TOKEN, "token", OWNER, contract=CANONICAL_USDT)
        payload["event"]["activity"].append(
            _alchemy_payload(TX_TOKEN, "external", OWNER)["event"]["activity"][0]
        )
        with patch("app.events.walletnotify_shkeeper", return_value=True) as notify:
            from app.webhooks import handle_alchemy_event

            notified = handle_alchemy_event(payload)
        assert (COIN, TX_TOKEN) in notified
        assert ("ETH-USDT", TX_TOKEN) in notified
        assert notify.call_count == 2


class TestBloomFilter:
    def test_member_in_python_mirror(self):
        from app.webhooks import _bloom_index, make_address_bloom

        addresses = [OWNER, STRANGER]
        bits, size = make_address_bloom(addresses)
        for address in addresses:
            for seed in range(7):
                idx = _bloom_index(address, seed, size)
                assert bits[idx // 8] & (1 << (idx % 8)), f"missing bit for {address}"

    def test_rendered_filter_is_valid_javascript_shape(self, webhook_config):
        import base64

        from app.webhooks import render_quicknode_filter

        source = base64.b64decode(render_quicknode_filter([OWNER])).decode()
        assert "function member" in source
        assert OWNER.lower() not in source  # addresses live only in bit form
        assert CANONICAL_USDT.lower() in source  # contracts are exact-match


class TestAlchemySync:
    def _fake_api(self, state):
        """Dispatcher emulating the Alchemy dashboard API."""

        def fake(method, path, payload=None, params=None):
            if path == "/team-webhooks":
                return {"data": list(state["webhooks"].values())}
            if path == "/create-webhook":
                hook = {
                    "id": "wh_created",
                    "webhook_type": payload["webhook_type"],
                    "network": payload["network"],
                    "webhook_url": payload["webhook_url"],
                    "signing_key": "whsec-created",
                }
                state["webhooks"]["wh_created"] = hook
                return hook
            if path == "/webhook-signing-key":
                return {"signing_key": state["webhooks"][params["webhook_id"]]["signing_key"]}
            if path == "/webhook-addresses":
                hook_id = params["webhook_id"]
                rows = sorted(state["addresses"].get(hook_id, set()))
                return {"data": [{"address": a} for a in rows]}
            if path == "/update-webhook-addresses":
                hook_id = payload["webhook_id"]
                current = state["addresses"].setdefault(hook_id, set())
                current.update(a.lower() for a in payload["addresses_to_add"])
                current.difference_update(a.lower() for a in payload["addresses_to_remove"])
                state["patches"].append(payload)
                return {}
            raise AssertionError(f"unexpected {method} {path}")

        return fake

    def _config(self):
        return {
            "CHAIN_NAME": "ethereum",
            "CURRENT_NETWORK": SEPOLIA_NETWORK,
            "TOKENS": TOKENS,
            "COIN_SYMBOL": COIN,
            "ALCHEMY_NOTIFY_TOKEN": "test-auth-token",
            "WEBHOOK_PUBLIC_URL": "https://backend.example.com",
        }

    def test_creates_webhook_and_subscribes(self, webhook_config):
        _account()
        state = {"webhooks": {}, "addresses": {}, "patches": []}
        with (
            patch.dict("app.webhooks.config", self._config(), clear=False),
            patch("app.webhooks._alchemy_request", side_effect=self._fake_api(state)),
        ):
            from app.webhooks import sync_alchemy_subscription

            result = sync_alchemy_subscription()
        assert result["enabled"] is True
        assert result["added"] == 1
        assert OWNER.lower() in state["addresses"]["wh_created"]
        key_row = Settings.query.filter_by(
            name=f"webhook:alchemy:ethereum:{SEPOLIA_NETWORK}:signing_key"
        ).one()
        assert key_row.value == "whsec-created"

    def test_incremental_diff_only(self, webhook_config):
        """A second sync with one new account adds just that address instead
        of rewriting the whole subscription."""
        _account()
        stale = "0x" + "00" * 20
        state = {
            "webhooks": {
                "wh_existing": {
                    "id": "wh_existing",
                    "webhook_type": "ADDRESS_ACTIVITY",
                    "network": "ETH_SEPOLIA",
                    "webhook_url": "https://backend.example.com/webhooks/alchemy",
                    "signing_key": "whsec-existing",
                }
            },
            "addresses": {"wh_existing": {OWNER.lower(), stale}},
            "patches": [],
        }
        new_account = "0x" + "ee" * 20
        _account(new_account)
        with (
            patch.dict("app.webhooks.config", self._config(), clear=False),
            patch("app.webhooks._alchemy_request", side_effect=self._fake_api(state)),
        ):
            from app.webhooks import sync_alchemy_subscription

            result = sync_alchemy_subscription()
        assert result["added"] == 1
        assert result["removed"] == 1
        added = [a for p in state["patches"] for a in p["addresses_to_add"]]
        removed = [a for p in state["patches"] for a in p["addresses_to_remove"]]
        assert added == [new_account.lower()]
        assert removed == [stale]

    def test_disabled_without_credentials(self, webhook_config):
        with patch.dict(
            "app.webhooks.config",
            {"ALCHEMY_NOTIFY_TOKEN": "", "WEBHOOK_PUBLIC_URL": ""},
            clear=False,
        ):
            from app.webhooks import sync_alchemy_subscription

            assert sync_alchemy_subscription() == {"enabled": False}


class TestQuickNodeSync:
    def _fake_api(self, state):
        def fake(method, path, payload=None):
            if method == "GET" and path.startswith("/streams/"):
                stream_id = path.rsplit("/", 1)[-1]
                if stream_id in state["streams"]:
                    return state["streams"][stream_id]
                raise RuntimeError("404")
            if method == "POST" and path == "/streams":
                state["streams"]["42"] = {"id": "42", **payload}
                return {"id": "42"}
            if method == "PATCH":
                stream_id = path.rsplit("/", 1)[-1]
                state["patches"].append(payload)
                state["streams"][stream_id].update(payload)
                return state["streams"][stream_id]
            raise AssertionError(f"unexpected {method} {path}")

        return fake

    def _config(self):
        return {
            "CHAIN_NAME": "ethereum",
            "CURRENT_NETWORK": SEPOLIA_NETWORK,
            "TOKENS": TOKENS,
            "COIN_SYMBOL": COIN,
            "QUICKNODE_STREAMS_API_KEY": "qn-api-key",
            "QUICKNODE_STREAMS_SECURITY_TOKEN": QN_TOKEN,
            "WEBHOOK_PUBLIC_URL": "https://backend.example.com",
        }

    def test_creates_stream_with_webhook_destination(self, webhook_config):
        _account()
        state = {"streams": {}, "patches": []}
        with (
            patch.dict("app.webhooks.config", self._config(), clear=False),
            patch("app.webhooks._quicknode_request", side_effect=self._fake_api(state)),
        ):
            from app.webhooks import sync_quicknode_stream

            result = sync_quicknode_stream()
        assert result["created"] is True
        stream = state["streams"]["42"]
        assert stream["network"] == "ethereum-sepolia"
        assert stream["dataset"] == "block_with_receipts"
        assert stream["destination_attributes"]["url"] == "https://backend.example.com/webhooks/quicknode"
        assert stream["status"] == "active"

    def test_unchanged_addresses_no_api_writes(self, webhook_config):
        _account()
        state = {"streams": {}, "patches": []}
        with (
            patch.dict("app.webhooks.config", self._config(), clear=False),
            patch("app.webhooks._quicknode_request", side_effect=self._fake_api(state)),
        ):
            from app.webhooks import sync_quicknode_stream

            sync_quicknode_stream()
            second = sync_quicknode_stream()
        assert second["updated"] is False
        assert state["patches"] == []

    def test_new_address_renders_new_filter(self, webhook_config):
        _account()
        state = {"streams": {}, "patches": []}
        with (
            patch.dict("app.webhooks.config", self._config(), clear=False),
            patch("app.webhooks._quicknode_request", side_effect=self._fake_api(state)),
        ):
            from app.webhooks import sync_quicknode_stream

            sync_quicknode_stream()
            _account("0x" + "ee" * 20)
            result = sync_quicknode_stream()
        assert result["updated"] is True
        assert len(state["patches"]) == 1
        assert "filter_function" in state["patches"][0]

    def test_disabled_without_credentials(self, webhook_config):
        with patch.dict(
            "app.webhooks.config",
            {"QUICKNODE_STREAMS_API_KEY": "", "WEBHOOK_PUBLIC_URL": ""},
            clear=False,
        ):
            from app.webhooks import sync_quicknode_stream

            assert sync_quicknode_stream() == {"enabled": False}


class TestVerificationGate:
    """Webhook deposits must pass multi-source verification before notify."""

    def _post_alchemy(self, client, payload):
        body = json.dumps(payload).encode()
        signature = hmac.new(
            ALCHEMY_KEY.encode(), body, hashlib.sha256
        ).hexdigest()
        return client.post(
            "/webhooks/alchemy",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Alchemy-Signature": signature,
            },
        )

    def test_unverified_deposit_not_notified(self, client, webhook_config):
        from app.models import TxNotifications

        _account()
        payload = _alchemy_payload(TX_NATIVE, "external", OWNER)
        with patch(
            "app.webhooks.verify_incoming_payment", return_value=False
        ):
            response = self._post_alchemy(client, payload)
            # give the background dispatch thread a moment
            deadline = time.time() + 3
            while time.time() < deadline:
                rows = TxNotifications.query.filter_by(txid=TX_NATIVE).all()
                if rows:
                    break
                time.sleep(0.05)
        assert response.status_code == 202
        assert TxNotifications.query.filter_by(txid=TX_NATIVE).count() == 0

    def test_verification_receives_recipient_and_contract(self, client, webhook_config):
        _account()
        payload = _alchemy_payload(TX_TOKEN, "erc20", OWNER, contract=CANONICAL_USDT)
        seen = {}

        def spy(symbol, txid, recipient, token_contract=None):
            seen.update(
                symbol=symbol, recipient=recipient, token_contract=token_contract
            )
            return True

        body = json.dumps(payload).encode()
        signature = hmac.new(ALCHEMY_KEY.encode(), body, hashlib.sha256).hexdigest()
        with patch("app.webhooks.verify_incoming_payment", side_effect=spy):
            client.post(
                "/webhooks/alchemy",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Alchemy-Signature": signature,
                },
            )
            deadline = time.time() + 3
            while time.time() < deadline and not seen:
                time.sleep(0.05)
        assert seen.get("recipient") == OWNER
        assert seen.get("token_contract") == CANONICAL_USDT

    def test_alchemy_internal_category_passes_internal_recipient(self, webhook_config):
        """H1/M3: webhook-reported internal transfers must pass
        internal_recipient into the verification gate so callTracer verifies
        actual value arrival."""
        from app.webhooks import handle_alchemy_event

        _account()
        payload = _alchemy_payload(TX_INTERNAL, "internal", OWNER)
        with patch(
            "app.webhooks.verify_incoming_payment", return_value=True
        ) as verify, patch("app.webhooks.notify_tx", return_value=True):
            handle_alchemy_event(payload)
        verify.assert_called_once_with(
            COIN,
            TX_INTERNAL,
            OWNER,
            token_contract=None,
            internal_recipient=OWNER,
        )

    def test_webhook_enforces_effective_confirmation_depth(self, webhook_config):
        """M3: webhook path cannot bypass BLOCK_SCAN_LAG — verification
        always uses max(BLOCK_SCAN_LAG, VERIFICATION_MIN_CONFIRMATIONS)."""
        from app.events import verify_incoming_payment
        from app.rpc import VerificationResult

        with patch.dict(
            "app.events.config",
            {
                "FULLNODE_ENDPOINTS": [("http://a", "op-a"), ("http://b", "op-b")],
                "VERIFICATION_TIMEOUT": 5,
                "VERIFICATION_MIN_OPERATORS": 2,
                "VERIFICATION_MIN_CONFIRMATIONS": 2,
                "BLOCK_SCAN_LAG": 12,
            },
        ), patch(
            "app.events.verify_transfer",
            return_value=VerificationResult("review", 0, 2, "too shallow"),
        ) as vt:
            assert verify_incoming_payment(COIN, TX_NATIVE, OWNER) is False
        assert vt.call_args.kwargs["min_confirmations"] == 12
