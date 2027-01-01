import os
from decimal import Decimal

from .chains import CHAINS, SUPPORTED_COINS, WALLET_ALIASES
from .rpc import parse_endpoints_env


def _env_first(*keys, default=None):
    for key in keys:
        value = os.environ.get(key)
        if value is not None:
            return value
    return default


def _env_bool(*keys, default=False):
    value = _env_first(*keys)
    if value is None:
        return default
    return value.lower() in ("1", "true", "yes", "on")


def detect_active_coin():
    coin = _env_first("WALLET", "COIN_SYMBOL")
    if not coin:
        raise ValueError(
            "WALLET env variable is not set. "
            f'Supported coins: {", ".join(SUPPORTED_COINS)}'
        )
    coin = WALLET_ALIASES.get(coin.upper(), coin.upper())
    if coin not in SUPPORTED_COINS:
        raise ValueError(
            f'Unsupported coin: {coin}. Supported: {", ".join(SUPPORTED_COINS)}'
        )
    return coin


def detect_network(chain):
    return _env_first(*chain.ENV["network"], default=chain.ENV["network_default"])


def detect_api_username(chain):
    return _env_first(*chain.ENV["username"], default="shkeeper")


def detect_api_password(chain):
    return _env_first(*chain.ENV["password"], default="shkeeper")


COIN = detect_active_coin()
_chain = CHAINS[COIN]
_coin_defaults = _chain.DEFAULTS
_COIN_NETWORK = detect_network(_chain)


def resolve_fullnode_endpoints(chain, network, min_operators=None):
    """Resolve the ordered list of RPC endpoints for the active chain/network.

    Priority:
    1. FULLNODE_URLS — comma-separated URLs, each optionally ``url|operator``.
       Overrides everything below.
    2. FULLNODE_URL (legacy single-source config) — used as the primary
       endpoint, followed by the chain's authoritative public endpoints as
       failover/verification sources, so scanning and verification survive an
       outage of the primary source. URLs already attributed in the chain's
       PUBLIC_ENDPOINTS keep their operator label.

    Fail-fast safety gate: requires at least ``min_operators`` (default 2)
    distinct operators unless ``ALLOW_SINGLE_OPERATOR_RPC=true`` is
    explicitly opted into (e.g., local dev / single-node testnet).
    """
    if min_operators is None:
        min_operators = int(os.environ.get("VERIFICATION_MIN_OPERATORS", "2"))

    env_multi = os.environ.get("FULLNODE_URLS")
    if env_multi:
        endpoints = parse_endpoints_env(env_multi)
        if not endpoints:
            raise ValueError("FULLNODE_URLS is set but contains no valid endpoint")
    else:
        primary = _env_first("FULLNODE_URL", default=chain.FULLNODE_URL)
        known = {}
        for entries in getattr(chain, "PUBLIC_ENDPOINTS", {}).values():
            for entry in entries:
                known[entry["url"]] = entry["operator"]

        endpoints = [(primary, known.get(primary, primary))]
        for entry in getattr(chain, "PUBLIC_ENDPOINTS", {}).get(network, []):
            if entry["url"] != primary:
                endpoints.append((entry["url"], entry["operator"]))

    distinct_operators = {operator for _url, operator in endpoints}
    if (
        len(distinct_operators) < min_operators
        and not _env_bool("ALLOW_SINGLE_OPERATOR_RPC", default=False)
    ):
        raise ValueError(
            f"Configured RPC endpoints belong to only {len(distinct_operators)} "
            f"independent operator(s), fewer than required {min_operators}; "
            "refusing to start scanner without multi-source verification. "
            "Configure FULLNODE_URLS with endpoints from at least "
            f"{min_operators} independent operators (or set "
            "ALLOW_SINGLE_OPERATOR_RPC=true only for non-production dev)."
        )
    return endpoints


_FULLNODE_ENDPOINTS = resolve_fullnode_endpoints(_chain, _COIN_NETWORK)
_CHAIN_MIN_CONFIRMATIONS = int(_coin_defaults.get("MIN_CONFIRMATIONS", 12))
_VERIFICATION_MIN_CONFIRMATIONS = int(
    os.environ.get("VERIFICATION_MIN_CONFIRMATIONS", str(_CHAIN_MIN_CONFIRMATIONS))
)
_BLOCK_SCAN_LAG = max(
    int(os.environ.get("BLOCK_SCAN_LAG", str(_CHAIN_MIN_CONFIRMATIONS))),
    _VERIFICATION_MIN_CONFIRMATIONS,
)

config = {
    "CHAIN_NAME": _chain.CHAIN_NAME,
    "COIN": COIN,
    "COIN_SYMBOL": COIN,
    "COIN_NETWORK": _COIN_NETWORK,
    "CURRENT_NETWORK": _COIN_NETWORK,
    "FULLNODE_URL": _FULLNODE_ENDPOINTS[0][0],
    "FULLNODE_ENDPOINTS": _FULLNODE_ENDPOINTS,
    "FULLNODE_TIMEOUT": os.environ.get("FULLNODE_TIMEOUT", "60"),
    "RPC_FAILOVER_COOLDOWN_SECONDS": int(
        os.environ.get("RPC_FAILOVER_COOLDOWN_SECONDS", "60")
    ),
    "VERIFICATION_MIN_OPERATORS": int(
        os.environ.get("VERIFICATION_MIN_OPERATORS", "2")
    ),
    "VERIFICATION_TIMEOUT": int(os.environ.get("VERIFICATION_TIMEOUT", "20")),
    "VERIFICATION_MIN_CONFIRMATIONS": _VERIFICATION_MIN_CONFIRMATIONS,
    "VERIFICATION_RECHECK_EVERY_BLOCKS": int(
        os.environ.get("VERIFICATION_RECHECK_EVERY_BLOCKS", "50")
    ),
    "CHECK_NEW_BLOCK_EVERY_SECONDS": os.environ.get("CHECK_NEW_BLOCK_EVERY_SECONDS", 2),
    "TOKENS": _chain.TOKENS,
    "DEBUG": os.environ.get("DEBUG", False),
    "LOGGING_LEVEL": os.environ.get("LOGGING_LEVEL", "INFO"),
    "SQLALCHEMY_DATABASE_URI": _env_first(
        "SQLALCHEMY_DATABASE_URI",
        default=f"mariadb+pymysql://root:shkeeper@mariadb/{_chain.DB_NAME}?charset=utf8mb4",
    ),
    "UPDATE_TOKEN_BALANCES_EVERY_SECONDS": int(
        os.environ.get("UPDATE_TOKEN_BALANCES_EVERY_SECONDS", 3600)
    ),
    "RPC_POLICY_KEY": os.environ.get("RPC_POLICY_KEY", ""),
    "API_USERNAME": detect_api_username(_chain),
    "API_PASSWORD": detect_api_password(_chain),
    "SHKEEPER_KEY": os.environ.get("SHKEEPER_BACKEND_KEY", "shkeeper"),
    "SHKEEPER_HOST": os.environ.get("SHKEEPER_HOST", "shkeeper:5000"),
    "MULTIPLIER": os.environ.get("MULTIPLIER", "1.5"),
    "PAYOUT_MULTIPLIER": os.environ.get("PAYOUT_MULTIPLIER", "2"),
    "PRICE_MULTIPLIER": os.environ.get("PRICE_MULTIPLIER", "0.9"),
    "MAX_PRIORITY_FEE": _env_first(
        "MAX_PRIORITY_FEE",
        default=_coin_defaults["MAX_PRIORITY_FEE"],
    ),
    "MAX_PRIORITY_FEE_MODE": os.environ.get("MAX_PRIORITY_FEE_MODE", "static"),
    "DYNAMIC_MAX_PRIORITY_FEE_LIMIT": os.environ.get(
        "DYNAMIC_MAX_PRIORITY_FEE_LIMIT",
        "0.0000000005",
    ),
    "DYNAMIC_MAX_PRIORITY_FEE_PERCENTILE": os.environ.get(
        "DYNAMIC_MAX_PRIORITY_FEE_PERCENTILE",
        "20",
    ),
    "SLEEP_AFTER_SEEDING": int(
        _env_first("SLEEP_AFTER_SEEDING", default=_coin_defaults["SLEEP_AFTER_SEEDING"])
    ),
    "ACCOUNT_PASSWORD": os.environ.get("ACCOUNT_PASSWORD", "shkeeper"),
    "REDIS_HOST": os.environ.get("REDIS_HOST", "localhost"),
    "LAST_BLOCK_LOCKED": os.environ.get("LAST_BLOCK_LOCKED", "True"),
    "MIN_TRANSFER_THRESHOLD": Decimal(
        os.environ.get("MIN_TRANSFER_THRESHOLD", "0.001")
    ),
    "MIN_TOKEN_TRANSFER_THRESHOLD": Decimal(
        os.environ.get("MIN_TOKEN_TRANSFER_THRESHOLD", "0.5")
    ),
    "BLOCK_SCANNER_BATCH_SIZE": int(
        _env_first(
            "BLOCK_SCANNER_BATCH_SIZE",
            default=_coin_defaults["BLOCK_SCANNER_BATCH_SIZE"],
        )
    ),
    "BLOCK_SCAN_LAG": _BLOCK_SCAN_LAG,
    "REORG_LOOKBACK_BLOCKS": int(
        os.environ.get("REORG_LOOKBACK_BLOCKS", str(max(_BLOCK_SCAN_LAG, 12)))
    ),
    "ENABLE_INTERNAL_TX_SCAN": _env_bool(
        "ENABLE_INTERNAL_TX_SCAN",
        default=_coin_defaults["ENABLE_INTERNAL_TX_SCAN"],
    ),
    "ENABLE_GETH_METRICS": _env_bool(
        "ENABLE_GETH_METRICS",
        default=_coin_defaults["ENABLE_GETH_METRICS"],
    ),
    "ETHEREUM_HOST": _env_first(
        "ETHEREUM_HOST",
        default=_coin_defaults["ETHEREUM_HOST"],
    ),
    "UNLOCK_ACCOUNT_TIME": os.environ.get(
        "UNLOCK_ACCOUNT_TIME",
        _coin_defaults["UNLOCK_ACCOUNT_TIME"],
    ),
    "FORCE_ADD_WALLETS_TO_DB": os.environ.get("FORCE_ADD_WALLETS_TO_DB", "False"),
    "L1_GAS_PRICE_ORACLE": getattr(_chain, "L1_GAS_PRICE_ORACLE", None),
    "USE_POA_MIDDLEWARE": getattr(_chain, "USE_POA_MIDDLEWARE", False),
    # Push notification providers (see app/webhooks.py). Secrets stay in
    # server-side env configuration; the sync task persists only
    # provider-generated ids/signing keys in the settings table.
    "WEBHOOK_PUBLIC_URL": os.environ.get("WEBHOOK_PUBLIC_URL", ""),
    "WEBHOOK_NOTIFY_MAX_ATTEMPTS": os.environ.get("WEBHOOK_NOTIFY_MAX_ATTEMPTS", "5"),
    "WEBHOOK_NOTIFY_CLAIM_TTL_SECONDS": os.environ.get(
        "WEBHOOK_NOTIFY_CLAIM_TTL_SECONDS", "600"
    ),
    "WEBHOOK_SIGNATURE_TOLERANCE_SECONDS": os.environ.get(
        "WEBHOOK_SIGNATURE_TOLERANCE_SECONDS", "300"
    ),
    "WEBHOOK_SYNC_EVERY_SECONDS": int(
        os.environ.get("WEBHOOK_SYNC_EVERY_SECONDS", 600)
    ),
    "ALCHEMY_NOTIFY_TOKEN": os.environ.get("ALCHEMY_NOTIFY_TOKEN", ""),
    "ALCHEMY_WEBHOOK_SIGNING_KEY": os.environ.get("ALCHEMY_WEBHOOK_SIGNING_KEY", ""),
    "QUICKNODE_STREAMS_API_KEY": os.environ.get("QUICKNODE_STREAMS_API_KEY", ""),
    "QUICKNODE_STREAMS_SECURITY_TOKEN": os.environ.get(
        "QUICKNODE_STREAMS_SECURITY_TOKEN", ""
    ),
}


def get_min_token_transfer_threshold(symbol):
    return config["TOKENS"][config["COIN_NETWORK"]][symbol].get(
        "min_transfer_threshold",
        config["MIN_TOKEN_TRANSFER_THRESHOLD"],
    )


def get_token_entry(symbol):
    return config["TOKENS"][config["COIN_NETWORK"]][symbol]


def get_contract_address(symbol):
    return get_token_entry(symbol)["contract_address"]


def get_contract_abi(symbol):
    return get_token_entry(symbol)["abi"]


def iter_token_contracts(symbol):
    """Yield the canonical contract and every alias contract for a token.

    Tokens that went through an in-place contract migration (for example
    bridged USDT superseded by USDt0) can register deprecated deployments in
    the optional "aliases" list.  Aliases are scanned so customers paying with
    the legacy token are still credited, while payouts and balances always use
    the canonical contract.
    """
    entry = get_token_entry(symbol)
    yield {
        "contract_address": entry["contract_address"],
        "abi": entry["abi"],
        "canonical": True,
    }
    for alias in entry.get("aliases", []):
        yield {
            "contract_address": alias["contract_address"],
            "abi": alias.get("abi", entry["abi"]),
            "canonical": False,
        }
