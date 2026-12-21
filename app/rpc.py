"""Multi-source RPC failover and cross-source payment verification.

Failover
--------
``FailoverHTTPProvider`` is a drop-in ``web3.HTTPProvider`` replacement that
holds a list of JSON-RPC endpoints (``(url, operator)`` pairs). On transport
failures — connect/timeout errors, HTTP 429/5xx/400 (incl. batch 400) and
rate-limit RPC errors — the request is transparently retried on the next
endpoint. Failed endpoints enter a cooldown; after it expires they become
candidates again, so a recovered endpoint is used once more.

Verification
------------
``verify_transfer`` implements the funds-safety rule: an incoming payment only
counts as arrived when multiple *independent* (different operator) sources
agree on recipient, amount and confirmations. Disagreement or a single
responding operator yields a ``review`` verdict — the payment must not be
auto-credited.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager


from eth_typing import URI
from web3 import HTTPProvider, Web3
from web3.types import RPCEndpoint

import logging

logger = logging.getLogger("app.rpc")

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

# JSON-RPC error substrings that mean "this endpoint is overloaded/limited",
# not "the request is wrong" — safe to retry the identical request elsewhere.
_RATE_LIMIT_MARKERS = (
    "rate limit",
    "too many requests",
    "limit exceeded",
    "request limited",
    "calls limited",
    "exceed",
)

# Methods whose re-submission on a different endpoint could have side effects.
# eth_sendRawTransaction is idempotent by hash in practice, but a lost response
# after a successful broadcast would make a blind retry ambiguous — surface the
# error to the caller (celery retry) instead of switching endpoints.
_NO_FAILOVER_METHODS = frozenset({"eth_sendRawTransaction", "eth_sendTransaction"})


class RPCRequestTooLarge(ValueError):
    pass


class RPCScanEndpointChanged(RuntimeError):
    pass


def _request_size_error(method, error):
    if method not in ("__batch__", "eth_getLogs"):
        return False

    message = str(error.get("message", "")).strip().lower()
    if any(phrase in message for phrase in (
        "query returned more than", "too many results", "too many logs", "exceeds max results",
        "response size exceeded", "response too large", "response was too large", "log response size",
    )):
        return True

    if method == "__batch__":
        return any(phrase in message for phrase in (
            "batch limit", "batch too large", "maximum batch size", "batch size limit",
            "too many requests in batch", "too many requests in a batch",
            "maximum number of requests in a batch",
        ))
    return (
        "block range" in message and any(
            word in message for word in ("limit", "exceed", "too wide", "too large", "maximum")
        )
    )


def _can_split_scan_request(method, request_data):
    if method == "__batch__":
        return True
    if method == "eth_getLogs":
        query = json.loads(request_data)["params"][0]
        addresses = query.get("address")
        return query.get("fromBlock") != query.get("toBlock") or (
            isinstance(addresses, list) and len(addresses) > 1
        )
    return False


class EndpointState:
    __slots__ = ("url", "operator", "fails", "cooldown_until")

    def __init__(self, url, operator):
        self.url = url
        self.operator = operator
        self.fails = 0
        self.cooldown_until = 0.0

    def available(self):
        return time.monotonic() >= self.cooldown_until


def normalize_endpoints(raw):
    """Normalize endpoint config into a list of ``(url, operator)`` tuples.

    Accepts tuples/lists, plain strings or dicts with ``url``/``operator``.
    """
    endpoints = []
    for item in raw:
        if isinstance(item, str):
            endpoints.append((item, item))
        elif isinstance(item, dict):
            endpoints.append((item["url"], item.get("operator") or item["url"]))
        else:
            url, operator = (list(item) + [item[0]])[:2]
            endpoints.append((url, operator))
    return endpoints


def parse_endpoints_env(value):
    """Parse FULLNODE_URLS env value.

    Format: comma-separated URLs, each optionally followed by ``|operator``
    (``https://a.example/rpc|publicnode,https://b.example/rpc``). Operator
    labels decide which sources count as independent for verification.
    """
    endpoints = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "|" in part:
            url, operator = part.rsplit("|", 1)
            endpoints.append((url.strip(), operator.strip() or url.strip()))
        else:
            endpoints.append((part, part))
    return endpoints


class FailoverHTTPProvider(HTTPProvider):
    """HTTPProvider that fails over across multiple JSON-RPC endpoints."""

    # Process-wide shared health state, keyed by endpoint tuple identity:
    # all provider instances created for the same chain share cooldowns.
    _registries = {}
    _registries_lock = threading.Lock()

    def __init__(
        self,
        endpoints,
        cooldown_seconds=60,
        operator_distinct=True,
        **kwargs,
    ):
        endpoints = normalize_endpoints(endpoints)
        if not endpoints:
            raise ValueError("FailoverHTTPProvider requires at least one endpoint")
        self._endpoints_key = tuple(u for u, _ in endpoints)
        with self._registries_lock:
            registry = self._registries.get(self._endpoints_key)
            if registry is None:
                registry = {
                    "states": [EndpointState(u, op) for u, op in endpoints],
                    "preferred": 0,
                    "lock": threading.Lock(),
                }
                self._registries[self._endpoints_key] = registry
        self._registry = registry
        self.cooldown_seconds = float(cooldown_seconds)
        self.operator_distinct = operator_distinct
        self._scan = threading.local()
        super().__init__(endpoint_uri=endpoints[0][0], **kwargs)

    @contextmanager
    def consistent_scan(self):
        self._scan.active = True
        self._scan.endpoint = None
        try:
            yield
        finally:
            self._scan.active = False
            self._scan.endpoint = None

    # ── endpoint selection ─────────────────────────────────────────────

    def _ordered_states(self):
        """Available endpoints, preferred-first, preferring distinct operators."""
        states = self._registry["states"]
        preferred = self._registry["preferred"]
        order = states[preferred:] + states[:preferred]
        available = [s for s in order if s.available()]
        if not available:
            # everything cooling down — still try every endpoint, a cooldown is
            # a heuristic, not proof the endpoint is still broken
            return list(order)
        if self.operator_distinct and len(available) > 1:
            seen = set()
            distinct = []
            rest = []
            for state in available:
                if state.operator not in seen:
                    seen.add(state.operator)
                    distinct.append(state)
                else:
                    rest.append(state)
            return distinct + rest
        return available

    def _mark_failure(self, state, cause):
        with self._registry["lock"]:
            state.fails += 1
            state.cooldown_until = time.monotonic() + self.cooldown_seconds
            states = self._registry["states"]
            if states[self._registry["preferred"]] is state:
                for idx, candidate in enumerate(states):
                    if candidate.available() and candidate is not state:
                        self._registry["preferred"] = idx
                        break
        logger.warning(
            "RPC endpoint %s failed (%s), cooling down %ss",
            state.url,
            cause,
            self.cooldown_seconds,
        )

    def _mark_success(self, state):
        with self._registry["lock"]:
            state.fails = 0
            state.cooldown_until = 0.0
            idx = self._registry["states"].index(state)
            self._registry["preferred"] = idx

    def endpoint_states(self):
        """Snapshot of endpoint health, for diagnostics/tests."""
        return [
            {
                "url": s.url,
                "operator": s.operator,
                "fails": s.fails,
                "cooling_down": not s.available(),
            }
            for s in self._registry["states"]
        ]

    # ── transport with failover ────────────────────────────────────────

    @staticmethod
    def _response_errors(raw):
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            return ()
        items = payload if isinstance(payload, list) else [payload]
        return [item["error"] for item in items
                if isinstance(item, dict) and isinstance(item.get("error"), dict)]

    def _post_with_failover(self, method, request_data):
        allow_failover = method not in _NO_FAILOVER_METHODS
        states = self._ordered_states()
        scan_endpoint = getattr(self._scan, "endpoint", None)
        if scan_endpoint in states:
            states = [scan_endpoint] + [state for state in states if state is not scan_endpoint]
        last_error = None
        size_error = None
        attempts = states if allow_failover else states[:1]
        for state in attempts:
            try:
                raw = self._request_session_manager.make_post_request(
                    URI(state.url), request_data, **self.get_request_kwargs()
                )
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if (method == "__batch__" and status in (400, 413)) or (
                    method == "eth_getLogs" and status == 413
                ):
                    size_error = RPCRequestTooLarge(f"{method} rejected with HTTP {status}")
                    if state is scan_endpoint and _can_split_scan_request(method, request_data):
                        raise size_error from exc
                    continue
                last_error = exc
                self._mark_failure(state, f"{type(exc).__name__}: {exc}")
                continue
            errors = self._response_errors(raw)
            if any(_request_size_error(method, error) for error in errors):
                size_error = RPCRequestTooLarge(f"{method} exceeds an RPC provider limit")
                if state is scan_endpoint and _can_split_scan_request(method, request_data):
                    raise size_error
                continue
            if any(
                error.get("code") == -32005
                or any(marker in str(error.get("message", "")).lower() for marker in _RATE_LIMIT_MARKERS)
                for error in errors
            ):
                last_error = ValueError("rate limited by endpoint")
                self._mark_failure(state, "rate-limit RPC error")
                continue
            self._mark_success(state)
            self.endpoint_uri = URI(state.url)
            if getattr(self._scan, "active", False):
                if scan_endpoint is not None and state is not scan_endpoint:
                    raise RPCScanEndpointChanged("RPC endpoint changed during scan; re-read the chain head")
                self._scan.endpoint = state
            return raw
        if size_error is not None:
            raise size_error
        raise last_error if last_error is not None else ConnectionError(
            "no RPC endpoints configured"
        )

    def _make_request(self, method: RPCEndpoint, request_data: bytes) -> bytes:
        return self._post_with_failover(str(method), request_data)

    def make_batch_request(self, batch_requests):
        self.logger.debug(
            "Making batch request HTTP, uri: `%s`", self.endpoint_uri
        )
        request_data = self.encode_batch_rpc_request(batch_requests)
        raw_response = self._post_with_failover("__batch__", request_data)
        response = self.decode_rpc_response(raw_response)
        if not isinstance(response, list):
            # RPC errors return only one response with the error object
            return response
        from web3._utils.batching import sort_batch_response_by_response_ids

        return sort_batch_response_by_response_ids(response)


def make_failover_provider(endpoints, timeout=60, cooldown_seconds=60):
    provider = Web3(
        FailoverHTTPProvider(
            endpoints,
            cooldown_seconds=cooldown_seconds,
            request_kwargs={"timeout": timeout},
        )
    )
    return provider


# ── cross-source payment verification ─────────────────────────────────


class VerificationResult:
    def __init__(self, status, consistent_operators, total_operators, detail):
        self.status = status  # "verified" or "review"
        self.consistent_operators = consistent_operators
        self.total_operators = total_operators
        self.detail = detail

    def __repr__(self):
        return (
            f"VerificationResult({self.status}, "
            f"{self.consistent_operators}/{self.total_operators} operators, "
            f"{self.detail})"
        )


def _fetch_tx_observation(url, txid, token_contract, timeout):
    """Fetch one endpoint's view of a transaction.

    Returns a signature tuple or raises. Signature covers recipient, amount
    and exact receipt contents so two sources can only agree when they see
    the same transaction.
    """
    w3 = Web3(HTTPProvider(url, request_kwargs={"timeout": timeout}))
    txid_hex = txid if txid.startswith("0x") else "0x" + txid
    if token_contract is not None:
        # stored/filter-derived contract addresses may be lowercase; web3
        # rejects non-checksummed input in comparison paths, normalize once
        token_contract = Web3.to_checksum_address(token_contract)
    try:
        tx = w3.eth.get_transaction(txid_hex)
    except Exception as exc:
        if "not found" in str(exc).lower() or isinstance(exc, ValueError):
            return ("absent",)
        raise
    if tx is None:
        return ("absent",)
    receipt = w3.eth.get_transaction_receipt(txid_hex)
    if receipt is None:
        return ("pending",)
    if int(receipt["status"]) != 1:
        # a reverted transaction transferred zero value — it is never a
        # valid payment even when every honest source agrees it exists
        return ("absent",)
    head = w3.eth.block_number
    confirmations = max(0, int(head) - int(tx["blockNumber"])) + 1

    if token_contract is None:
        # native coin transfer: recipient + value + input (input carries the
        # recipient of internal transfers) + success flag
        signature = (
            "native",
            str(tx["to"]).lower() if tx["to"] else None,
            int(tx["value"]),
            bytes(tx["input"]).hex() if not isinstance(tx["input"], str) else tx["input"].lower(),
            int(receipt["status"]),
            confirmations,
        )
    else:
        transfers = []
        contract_lower = token_contract.lower()
        for log in receipt["logs"]:
            if str(log["address"]).lower() != contract_lower:
                continue
            topics = log["topics"]
            if len(topics) < 3 or topics[0].hex() != TRANSFER_TOPIC[2:]:
                continue
            transfers.append(
                (
                    "0x" + topics[1].hex()[24:],
                    "0x" + topics[2].hex()[24:],
                    int(log["data"].hex(), 16) if isinstance(log["data"], bytes) else int(log["data"], 16),
                )
            )
        if not transfers:
            # the transaction contains no Transfer of this token at all —
            # it is not a payment in this token and must not verify
            return ("absent",)
        signature = (
            "token",
            tuple(sorted(transfers)),
            int(receipt["status"]),
            confirmations,
        )
    return signature


def verify_transfer(
    endpoints,
    txid,
    token_contract=None,
    timeout=20,
    min_operators=2,
    min_confirmations=1,
):
    """Cross-check a payment transaction across independent RPC sources.

    ``endpoints`` is a list of ``(url, operator)`` pairs. Returns a
    ``VerificationResult``: ``verified`` only when at least ``min_operators``
    distinct operators report the transaction with identical
    recipient/amount/success AND at least ``min_confirmations`` confirmations
    each. Exact confirmation counts are not compared across sources —
    independent nodes are never exactly in sync (on fast chains the head
    moves several blocks during the check itself), so equality would be
    unachievable; requiring a minimum depth per source is the robust form of
    the confirmation requirement.
    """
    endpoints = normalize_endpoints(endpoints)
    observations = {}  # operator -> signature or error string

    def fetch(item):
        url, operator = item
        try:
            return operator, _fetch_tx_observation(url, txid, token_contract, timeout), None
        except Exception as exc:
            return operator, None, f"{type(exc).__name__}: {exc}"

    workers = min(len(endpoints), 8) or 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for operator, signature, error in pool.map(fetch, endpoints):
            # first observation per operator wins — same-operator duplicates
            # must not count as independent confirmation
            if operator in observations:
                continue
            observations[operator] = error if error else signature

    good = {
        op: sig
        for op, sig in observations.items()
        if isinstance(sig, tuple)
        and sig[0] not in ("absent", "pending")
        and sig[-1] >= min_confirmations
    }
    detail = {
        op: (sig if isinstance(sig, str) else "observed")
        for op, sig in observations.items()
    }
    if not good:
        return VerificationResult(
            "review", 0, len(observations),
            f"no source could confirm {txid}: {detail}",
        )

    # group operators by everything except confirmations
    groups = {}
    for op, sig in good.items():
        key = sig[:-1]
        groups.setdefault(key, {})[op] = sig[-1]

    best_key = max(groups, key=lambda k: len(groups[k]))
    group = groups[best_key]

    if len(group) >= min_operators:
        return VerificationResult(
            "verified", len(group), len(observations),
            f"{len(group)} independent operators agree on {txid}",
        )

    if len(groups) > 1:
        reason = "sources disagree on transaction details"
    else:
        reason = f"only {len(group)} independent operator(s) could verify"
    return VerificationResult(
        "review", len(group), len(observations),
        f"{reason} for {txid}: {detail}",
    )
