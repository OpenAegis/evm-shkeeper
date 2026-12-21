# flake8: noqa: E501
"""Push notification ingestion (webhooks) for deposit detection.

Two independent push paths feed the same `notify_tx` dedup layer that the
block scanner uses, so a deposit is notified exactly once even when both
providers push it and the scanner picks it up too:

- Alchemy Notify ADDRESS_ACTIVITY — primary path, covers all six supported
  chains. Signed with a per-webhook HMAC-SHA256 signing key
  (`X-Alchemy-Signature` over the raw body).
- QuickNode Streams — backup path. A per-network stream runs a filter
  function embedding a bloom filter of our deposit addresses; delivery is
  signed with the stream destination security token
  (`X-QN-Signature` = HMAC-SHA256 hex of nonce+timestamp+body).

Both are fail-closed: without a usable signing key the endpoint rejects
every request.
"""

import base64
import gzip
import hashlib
import hmac
import json
import threading
import time

import requests as rq
from flask import Blueprint, current_app, request

from .config import config
from .events import normalize_tx_hash, notify_tx, verify_incoming_payment
from .logging import logger
from .models import Settings, db
from .token import get_all_accounts

webhook_blueprint = Blueprint("webhooks", __name__, url_prefix="/webhooks")

# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def owner_accounts():
    """Lowercase deposit addresses — the storage form is case-insensitive
    hex for matching purposes, and provider payloads are lowercase."""
    return {account.lower() for account in get_all_accounts()}


def token_contract_index():
    """lowercase contract address -> canonical token symbol (incl. aliases)."""
    from .config import iter_token_contracts

    index = {}
    for token in config["TOKENS"][config["CURRENT_NETWORK"]]:
        for entry in iter_token_contracts(token):
            index[entry["contract_address"].lower()] = token
    return index


def _notify(symbol, txid, source, recipient=None, token_contract=None,
            internal_recipient=None):
    """Gate a webhook-reported deposit through multi-source verification.

    The funds-safety rule applies to every deposit path, not only the
    scanner: a pushed deposit is auto-processed only when independent RPC
    operators confirm it on-chain with the same effective confirmation depth
    the scanner uses (max(BLOCK_SCAN_LAG, VERIFICATION_MIN_CONFIRMATIONS));
    otherwise it goes to manual review. Webhooks therefore cannot outpace
    the block-scan confirmation protection into crediting.
    """
    if recipient is not None:
        kwargs = {"token_contract": token_contract}
        if internal_recipient is not None:
            kwargs["internal_recipient"] = internal_recipient
        if not verify_incoming_payment(symbol, txid, recipient, **kwargs):
            return False
    return notify_tx(
        symbol,
        txid,
        source,
        max_attempts=int(config.get("WEBHOOK_NOTIFY_MAX_ATTEMPTS", 5)),
    )


def _dispatch(app, target, payload, name):
    """Process a verified webhook payload on a daemon worker thread.

    Failures inside the worker are NOT terminal: `handle_*` notifications go
    through `notify_tx`, whose (symbol, txid) claim row persists as
    ``pending`` when the worker dies or delivery is incomplete, and the
    scanner's `retry_pending_notifications` compensation pass re-delivers
    them. That is the queueing layer daemon threads alone cannot provide
    (they are discarded silently at interpreter shutdown).
    """
    def run():
        with app.app_context():
            try:
                target(payload)
            except Exception:
                logger.exception(
                    "%s webhook processing failed; pending claims are "
                    "re-delivered by the scanner compensation pass",
                    name,
                )
            finally:
                db.session.remove()

    threading.Thread(target=run, daemon=True, name=name).start()


# ---------------------------------------------------------------------------
# Provider network mappings
# ---------------------------------------------------------------------------

# Repo network name -> Alchemy ADDRESS_ACTIVITY network identifier. Alchemy
# tracks ETH/ERC20 transfers on every chain here, and internal transfers on
# all six as well (BNB and Avalanche included).
ALCHEMY_NETWORKS = {
    "ethereum": {"main": "ETH_MAINNET", "sepolia": "ETH_SEPOLIA"},
    "arbitrum": {"main": "ARB_MAINNET", "sepolia": "ARB_SEPOLIA"},
    "optimism": {"main": "OPT_MAINNET", "sepolia": "OPT_SEPOLIA"},
    "bnb": {"main": "BNB_MAINNET", "testnet": "BNB_TESTNET"},
    "polygon": {"main": "MATIC_MAINNET", "amoy": "MATIC_AMOY"},
    "avalanche": {"main": "AVAX_MAINNET", "testnet": "AVAX_FUJI"},
}

# Repo network name -> QuickNode Streams network identifier.
QUICKNODE_NETWORKS = {
    "ethereum": {"main": "ethereum-mainnet", "sepolia": "ethereum-sepolia"},
    "arbitrum": {"main": "arbitrum-mainnet", "sepolia": "arbitrum-sepolia"},
    "optimism": {"main": "optimism-mainnet", "sepolia": "optimism-sepolia"},
    "bnb": {"main": "bnbchain-mainnet", "testnet": "bnbchain-testnet"},
    "polygon": {"main": "polygon-mainnet", "amoy": "polygon-amoy"},
    "avalanche": {"main": "avalanche-mainnet", "testnet": "avalanche-fuji"},
}

ALCHEMY_API_BASE = "https://dashboard.alchemy.com/api"
QUICKNODE_API_BASE = "https://api.quicknode.com/streams/rest/v1"


def alchemy_network_name():
    return ALCHEMY_NETWORKS[config["CHAIN_NAME"]].get(config["CURRENT_NETWORK"])


def quicknode_network_name():
    return QUICKNODE_NETWORKS[config["CHAIN_NAME"]].get(config["CURRENT_NETWORK"])


def _public_url(path):
    base = (config.get("WEBHOOK_PUBLIC_URL") or "").strip().rstrip("/")
    return f"{base}{path}" if base else ""


# ---------------------------------------------------------------------------
# Alchemy Notify — primary path
# ---------------------------------------------------------------------------


def verify_alchemy_signature(raw_body, signature, key):
    if not signature or not key:
        return False
    digest = hmac.new(key.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, signature.strip().lower())


def handle_alchemy_event(payload):
    """Process one Alchemy ADDRESS_ACTIVITY payload.

    The payload is a batch: event.activity lists every transfer touching a
    tracked address. Each item is matched here against owner accounts and,
    for token categories, against configured contracts — provider matching is
    untrusted input and re-validated (Alchemy matches exact addresses, but
    the endpoint must not trust that blindly). Returns notified pairs.
    """
    if payload.get("type") != "ADDRESS_ACTIVITY":
        return []
    event = payload.get("event") or {}
    activity = event.get("activity")
    if not isinstance(activity, list):
        return []

    accounts = owner_accounts()
    contracts = token_contract_index()
    coin = config["COIN_SYMBOL"]
    notified = []
    fired = set()

    def fire(symbol, txid, recipient, token_contract=None, internal=False):
        pair = (symbol, txid)
        if pair not in fired and _notify(
            symbol,
            txid,
            "alchemy-webhook",
            recipient=recipient,
            token_contract=token_contract,
            internal_recipient=recipient if internal else None,
        ):
            fired.add(pair)
            notified.append(pair)

    for item in activity:
        if not isinstance(item, dict):
            continue
        log = item.get("log") or {}
        if item.get("removed") or log.get("removed"):
            continue  # re-orged out — the scanner fallback is authoritative
        txid = normalize_tx_hash(item.get("hash"))
        if not txid:
            continue
        to_addr = (item.get("toAddress") or "").lower()
        if not to_addr or to_addr not in accounts:
            continue
        category = item.get("category") or ""
        if category == "internal":
            # Provider-reported internal transfers must pass the same
            # trace-proven value-delivery check as scanner-discovered ones:
            # the pushed payload itself is only an unverified hint.
            fire(coin, txid, to_addr, internal=True)
        elif category == "external":
            fire(coin, txid, to_addr)
        elif category in ("token", "erc20", "erc721", "erc1155"):
            contract = (item.get("rawContract") or {}).get("address") or ""
            symbol = contracts.get(contract.lower())
            if symbol:
                fire(symbol, txid, to_addr, token_contract=contract)
            else:
                logger.info(
                    "alchemy activity for unconfigured contract %s in tx %s skipped",
                    contract,
                    txid,
                )
    return notified


def _alchemy_signing_keys():
    """Per-webhook signing keys persisted by the sync task plus any static
    env-configured keys (comma-separated)."""
    values = []
    try:
        rows = Settings.query.filter(
            Settings.name.like("webhook:alchemy:%:signing_key")
        ).all()
        values = [(row.value or "").strip() for row in rows]
    except Exception as exc:
        # Fail-closed: keys cannot be loaded, no request can be trusted.
        logger.warning("alchemy signing keys unavailable, rejecting: %s", exc)
        return []
    for item in (config.get("ALCHEMY_WEBHOOK_SIGNING_KEY") or "").split(","):
        item = item.strip()
        if item:
            values.append(item)
    keys = []
    for value in values:
        if value and value not in keys:
            keys.append(value)
    return keys


@webhook_blueprint.post("/alchemy")
def alchemy_webhook():
    keys = _alchemy_signing_keys()
    signature = (request.headers.get("X-Alchemy-Signature") or "").strip()
    if not keys or not any(
        verify_alchemy_signature(request.get_data(), signature, key) for key in keys
    ):
        return {"status": "error", "msg": "bad signature"}, 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"status": "error", "msg": "bad payload"}, 400
    if payload.get("type") == "WEBHOOK_TEST":
        # Sent once when the webhook is created in the Alchemy dashboard.
        return {"status": "ok"}, 200
    if payload.get("type") != "ADDRESS_ACTIVITY":
        return {"status": "error", "msg": "unsupported type"}, 400
    _dispatch(
        current_app._get_current_object(),
        handle_alchemy_event,
        dict(payload),
        "alchemy-webhook",
    )
    return {"status": "accepted"}, 202


# ---------------------------------------------------------------------------
# QuickNode Streams — backup path
# ---------------------------------------------------------------------------


def verify_quicknode_signature(raw_body, headers, key):
    """Streams delivery signature: lowercase hex HMAC-SHA256 of
    nonce+timestamp+rawbody keyed by the destination security token."""
    nonce = (headers.get("X-QN-Nonce") or "").strip()
    timestamp = (headers.get("X-QN-Timestamp") or "").strip()
    signature = (headers.get("X-QN-Signature") or "").strip()
    if not (nonce and timestamp and signature and key):
        return False
    try:
        ts = float(timestamp)
    except ValueError:
        return False
    tolerance = int(config.get("WEBHOOK_SIGNATURE_TOLERANCE_SECONDS", 300))
    if abs(time.time() - ts) > tolerance:
        return False
    signed = nonce.encode() + timestamp.encode() + raw_body
    digest = hmac.new(key.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, signature.lower())


def quicknode_security_token():
    return (config.get("QUICKNODE_STREAMS_SECURITY_TOKEN") or "").strip()


def handle_quicknode_event(payload):
    """Process one QuickNode Streams delivery.

    The stream filter already emitted only deposit candidates (bloom-matched
    recipients on configured token contracts); every entry is re-validated
    against the owner account list here because bloom filters produce false
    positives. Returns notified pairs.
    """
    events = []
    if isinstance(payload, list):
        events = payload
    elif isinstance(payload, dict):
        result = payload.get("result")
        if isinstance(result, list):
            events = result
        elif isinstance(result, dict):
            events = [result]
    if not events:
        return []

    accounts = owner_accounts()
    contracts = token_contract_index()
    coin = config["COIN_SYMBOL"]
    notified = []
    fired = set()

    def fire(symbol, txid, recipient, token_contract=None):
        pair = (symbol, txid)
        if pair not in fired and _notify(
            symbol,
            txid,
            "quicknode-webhook",
            recipient=recipient,
            token_contract=token_contract,
        ):
            fired.add(pair)
            notified.append(pair)

    for event in events:
        if not isinstance(event, dict):
            continue
        txid = normalize_tx_hash(event.get("txid"))
        if not txid:
            continue
        to_addr = (event.get("to") or "").lower()
        if not to_addr or to_addr not in accounts:
            continue
        if event.get("kind") == "native":
            fire(coin, txid, to_addr)
        elif event.get("kind") == "token":
            contract = (event.get("contract") or "").lower()
            symbol = contracts.get(contract)
            if symbol:
                fire(symbol, txid, to_addr, token_contract=contract)
    return notified


@webhook_blueprint.post("/quicknode")
def quicknode_webhook():
    key = quicknode_security_token()
    raw = request.get_data()
    if request.headers.get("Content-Encoding") == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            return {"status": "error", "msg": "bad encoding"}, 400
    if not key or not verify_quicknode_signature(raw, request.headers, key):
        return {"status": "error", "msg": "bad signature"}, 403
    try:
        payload = json.loads(raw)
    except ValueError:
        return {"status": "error", "msg": "bad payload"}, 400
    _dispatch(
        current_app._get_current_object(),
        handle_quicknode_event,
        payload,
        "quicknode-webhook",
    )
    return {"status": "accepted"}, 202


# ---------------------------------------------------------------------------
# Bloom filter of deposit addresses (embedded into the stream filter)
# ---------------------------------------------------------------------------


def _bloom_index(value, seed, size):
    """64-bit FNV-1a of the lowercase value mixed with the seed, mod size.
    Must match the JS implementation embedded in the stream filter."""
    data = (value.lower() + ":" + str(seed)).encode()
    h = 0xCBF29CE484222325
    for byte in data:
        h = ((h ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h % size


def make_address_bloom(addresses, seed_count=7):
    """Build a bloom filter bit array for the addresses.

    Sized at ~10 bits/element with headroom so incremental additions keep
    false positives rare; server-side account re-validation makes false
    positives harmless anyway. Returns (bytes-list, bit-count).
    """
    n = max(len(addresses), 16) * 2  # headroom for growth between syncs
    size = max(1024, -(-(n * 10) // 8) * 8)  # round up to whole bytes
    bits = bytearray(size // 8)
    for address in addresses:
        for seed in range(seed_count):
            idx = _bloom_index(address, seed, size)
            bits[idx // 8] |= 1 << (idx % 8)
    return list(bits), size


_QUICKNODE_FILTER_TEMPLATE = """
var BITS = %(bits)s;
var SIZE = %(size)d;
var CONTRACTS = %(contracts)s;
function fnv(v, seed) {
    var data = v.toLowerCase() + ':' + seed;
    var h = 14695981039346656037n;
    for (var i = 0; i < data.length; i++) {
        h = ((h ^ BigInt(data.charCodeAt(i))) * 1099511628211n) & 0xFFFFFFFFFFFFFFFFn;
    }
    return Number(h %% BigInt(SIZE));
}
function member(v) {
    if (!v) return false;
    v = v.toLowerCase();
    for (var seed = 0; seed < 7; seed++) {
        var idx = fnv(v, seed);
        if ((BITS[idx >> 3] & (1 << (idx %% 8))) === 0) return false;
    }
    return true;
}
function isZero(v) {
    if (v === undefined || v === null || v === '') return true;
    v = typeof v === 'string' ? v : v.toString(16);
    v = v.replace(/^0x/i, '');
    for (var i = 0; i < v.length; i++) if (v[i] !== '0') return false;
    return true;
}
function addrOf(topic) {
    return topic ? '0x' + topic.slice(-40).toLowerCase() : null;
}
try {
    var data = JSON.parse(streamData);
    if (!Array.isArray(data)) data = [data];
    var out = [];
    for (var b = 0; b < data.length; b++) {
        var block = data[b] || {};
        var txs = block.transactions || [];
        var receipts = block.receipts || [];
        var byHash = {};
        for (var t = 0; t < txs.length; t++) {
            if (txs[t] && txs[t].hash) byHash[(txs[t].hash + '').toLowerCase()] = txs[t];
        }
        for (var r = 0; r < receipts.length; r++) {
            var rc = receipts[r] || {};
            var tx = byHash[(rc.transactionHash + '').toLowerCase()] || {};
            var txid = rc.transactionHash || tx.hash;
            if (!txid) continue;
            if (!isZero(tx.value) && member(tx.to)) {
                out.push({kind: 'native', txid: txid, from: tx.from, to: tx.to});
            }
            var logs = rc.logs || [];
            for (var l = 0; l < logs.length; l++) {
                var lg = logs[l] || {};
                var topics = lg.topics || [];
                if (topics.length !== 3) continue;
                if ((topics[0] + '').toLowerCase() !== '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef') continue;
                if (!CONTRACTS[(lg.address + '').toLowerCase()]) continue;
                var to = addrOf(topics[2]);
                if (!member(to)) continue;
                out.push({kind: 'token', txid: txid, contract: (lg.address + '').toLowerCase(), from: addrOf(topics[1]), to: to});
            }
        }
    }
    JSON.stringify(out);
} catch (e) {
    JSON.stringify([]);
}
"""


def render_quicknode_filter(addresses):
    """Render the base64 JS filter function embedding a bloom filter of the
    deposit addresses and the exact set of configured token contracts.

    The filter emits slim deposit candidates: native transfers paying a
    tracked address, and ERC-20 Transfer logs on configured contracts whose
    recipient bloom-matches. Only ERC-20-shaped logs (exactly 3 topics) are
    token candidates, matching what the scanner credits."""
    bits, size = make_address_bloom(sorted(addresses))
    contracts = {addr: True for addr in token_contract_index()}
    source = _QUICKNODE_FILTER_TEMPLATE % {
        "bits": json.dumps(bits),
        "size": size,
        "contracts": json.dumps(contracts, sort_keys=True),
    }
    return base64.b64encode(source.encode()).decode()


# ---------------------------------------------------------------------------
# Subscription management
# ---------------------------------------------------------------------------


def _get_setting(name):
    row = Settings.query.filter_by(name=name).first()
    return (row.value or "") if row else ""


def _set_setting(name, value):
    row = Settings.query.filter_by(name=name).first()
    if row is None:
        db.session.add(Settings(name=name, value=value))
    else:
        row.value = value
    db.session.commit()


# --- Alchemy Notify API -----------------------------------------------------


def _alchemy_request(method, path, payload=None, params=None):
    token = (config.get("ALCHEMY_NOTIFY_TOKEN") or "").strip()
    response = rq.request(
        method,
        f"{ALCHEMY_API_BASE}{path}",
        headers={"X-Alchemy-Token": token, "accept": "application/json"},
        json=payload,
        params=params,
        timeout=20,
    )
    response.raise_for_status()
    return response.json() if response.content else {}


def _alchemy_setting(suffix):
    return f"webhook:alchemy:{config['CHAIN_NAME']}:{config['CURRENT_NETWORK']}:{suffix}"


def sync_alchemy_subscription():
    """Create or reconcile the Alchemy ADDRESS_ACTIVITY webhook for the
    active network so it covers every deposit address. Incremental: only the
    address diff is PATCHed. Returns a small status dict."""
    network = alchemy_network_name()
    url = _public_url("/webhooks/alchemy")
    if not ((config.get("ALCHEMY_NOTIFY_TOKEN") or "").strip() and network and url):
        return {"enabled": False}

    hooks = _alchemy_request("GET", "/team-webhooks").get("data", [])
    existing = {hook.get("id"): hook for hook in hooks if isinstance(hook, dict)}

    def matches(hook):
        return (
            hook.get("webhook_type") == "ADDRESS_ACTIVITY"
            and hook.get("network") == network
            and (hook.get("webhook_url") or "").rstrip("/") == url.rstrip("/")
        )

    webhook_id = _get_setting(_alchemy_setting("webhook_id"))
    hook = existing.get(webhook_id)
    if hook is None or not matches(hook):
        hook = next((h for h in existing.values() if matches(h)), None)
    if hook is None:
        created = _alchemy_request(
            "POST",
            "/create-webhook",
            payload={
                "network": network,
                "webhook_type": "ADDRESS_ACTIVITY",
                "webhook_url": url,
                "addresses": [],
            },
        )
        hook = created.get("data", created) if isinstance(created, dict) else {}
    webhook_id = hook.get("id") or hook.get("webhook_id")
    if not webhook_id:
        raise RuntimeError("alchemy webhook provisioning returned no id")
    _set_setting(_alchemy_setting("webhook_id"), webhook_id)

    signing_key = hook.get("signing_key") or ""
    if not signing_key:
        try:
            signing_key = _alchemy_request(
                "GET", "/webhook-signing-key", params={"webhook_id": webhook_id}
            ).get("signing_key", "")
        except Exception as exc:
            logger.warning("alchemy signing key fetch failed: %s", exc)
    if signing_key:
        _set_setting(_alchemy_setting("signing_key"), signing_key)

    wanted = owner_accounts()
    if not wanted:
        return {"enabled": True, "webhook_id": webhook_id, "added": 0, "removed": 0}

    limit = 500
    offset = 0
    subscribed = set()
    while True:
        chunk = _alchemy_request(
            "GET",
            "/webhook-addresses",
            params={"webhook_id": webhook_id, "limit": limit, "offset": offset},
        ).get("data", [])
        page = [row.get("address") for row in chunk if isinstance(row, dict)]
        subscribed.update(a.lower() for a in page if a)
        if len(page) < limit:
            break
        offset += limit

    to_add = sorted(wanted - subscribed)
    to_remove = sorted(subscribed - wanted)
    step = 500
    for i in range(0, len(to_add), step):
        _alchemy_request(
            "PATCH",
            "/update-webhook-addresses",
            payload={
                "webhook_id": webhook_id,
                "addresses_to_add": to_add[i : i + step],
                "addresses_to_remove": [],
            },
        )
    for i in range(0, len(to_remove), step):
        _alchemy_request(
            "PATCH",
            "/update-webhook-addresses",
            payload={
                "webhook_id": webhook_id,
                "addresses_to_add": [],
                "addresses_to_remove": to_remove[i : i + step],
            },
        )
    return {
        "enabled": True,
        "webhook_id": webhook_id,
        "added": len(to_add),
        "removed": len(to_remove),
    }


# --- QuickNode Streams API ---------------------------------------------------


def _quicknode_request(method, path, payload=None):
    key = (config.get("QUICKNODE_STREAMS_API_KEY") or "").strip()
    response = rq.request(
        method,
        f"{QUICKNODE_API_BASE}{path}",
        headers={"x-api-key": key, "accept": "application/json"},
        json=payload,
        timeout=20,
    )
    response.raise_for_status()
    return response.json() if response.content else {}


def _quicknode_setting(suffix):
    return f"webhook:quicknode:{config['CHAIN_NAME']}:{config['CURRENT_NETWORK']}:{suffix}"


def sync_quicknode_stream():
    """Create or update the QuickNode stream backing the backup path.

    Streams have no server-side per-address filter management; instead the
    stream filter function embeds a bloom filter of the deposit addresses,
    so any change in the address set means re-rendering the filter (PATCH).
    Unchanged sync runs cost no API writes. Returns a small status dict.
    """
    network = quicknode_network_name()
    url = _public_url("/webhooks/quicknode")
    security_token = quicknode_security_token()
    if not (
        (config.get("QUICKNODE_STREAMS_API_KEY") or "").strip()
        and network
        and url
        and security_token
    ):
        return {"enabled": False}

    wanted = owner_accounts()
    state_hash = hashlib.sha256(
        "\n".join(sorted(a.lower() for a in wanted)).encode()
    ).hexdigest()
    stream_id = _get_setting(_quicknode_setting("stream_id"))

    existing = None
    if stream_id:
        try:
            existing = _quicknode_request("GET", f"/streams/{stream_id}")
        except Exception:
            existing = None

    if existing is None:
        created = _quicknode_request(
            "POST",
            "/streams",
            payload={
                "name": f"shkeeper-{config['CHAIN_NAME']}-{config['CURRENT_NETWORK']}",
                "network": network,
                "dataset": "block_with_receipts",
                "filter_function": render_quicknode_filter(wanted),
                "filter_language": "javascript",
                "destination": "webhook",
                "destination_attributes": {
                    "url": url,
                    "security_token": security_token,
                    "compression": "none",
                    "headers": {},
                    "max_retry": 5,
                    "retry_interval_sec": 30,
                    "post_timeout_sec": 15,
                },
                "status": "active",
                "fix_block_reorgs": 1,
                "keep_distance_from_tip": 2,
            },
        )
        stream_id = str(created.get("id") or "")
        if not stream_id:
            raise RuntimeError("quicknode stream provisioning returned no id")
        _set_setting(_quicknode_setting("stream_id"), stream_id)
        _set_setting(_quicknode_setting("state_hash"), state_hash)
        return {"enabled": True, "stream_id": stream_id, "created": True}

    if _get_setting(_quicknode_setting("state_hash")) != state_hash:
        _quicknode_request(
            "PATCH",
            f"/streams/{stream_id}",
            payload={"filter_function": render_quicknode_filter(wanted)},
        )
        _set_setting(_quicknode_setting("state_hash"), state_hash)
        return {"enabled": True, "stream_id": stream_id, "updated": True}
    return {"enabled": True, "stream_id": stream_id, "updated": False}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def sync_webhook_subscriptions():
    """Reconcile both providers; a failure of one never blocks the other."""
    results = {}
    for name, fn in (
        ("alchemy", sync_alchemy_subscription),
        ("quicknode", sync_quicknode_stream),
    ):
        try:
            results[name] = fn()
        except Exception as exc:
            logger.exception("%s webhook subscription sync failed", name)
            results[name] = {"error": str(exc)}
    return results
