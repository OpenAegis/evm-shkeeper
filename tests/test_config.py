import sys
from decimal import Decimal

import pytest

from app.chains import CHAINS

# app/__init__.py re-exports config dict as app.config; use the real module.
config_module = sys.modules["app.config"]


class TestEnvHelpers:
    def test_env_first_returns_first_set_key(self, monkeypatch):
        monkeypatch.setenv("A", "1")
        monkeypatch.setenv("B", "2")
        assert config_module._env_first("A", "B", default="x") == "1"

    def test_env_first_returns_default_when_missing(self, monkeypatch):
        monkeypatch.delenv("MISSING_KEY", raising=False)
        assert config_module._env_first("MISSING_KEY", default="fallback") == "fallback"

    def test_env_bool_parses_truthy_values(self, monkeypatch):
        for value in ("1", "true", "yes", "on", "TRUE"):
            monkeypatch.setenv("FLAG", value)
            assert config_module._env_bool("FLAG") is True

    def test_env_bool_returns_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("FLAG", raising=False)
        assert config_module._env_bool("FLAG", default=True) is True
        assert config_module._env_bool("FLAG", default=False) is False


class TestDetectActiveCoin:
    def test_detect_eth_from_wallet(self, monkeypatch):
        monkeypatch.setenv("WALLET", "ETH")
        monkeypatch.delenv("COIN_SYMBOL", raising=False)
        assert config_module.detect_active_coin() == "ETH"

    def test_detect_arbeth_from_arb_alias(self, monkeypatch):
        monkeypatch.setenv("WALLET", "arb")
        monkeypatch.delenv("COIN_SYMBOL", raising=False)
        assert config_module.detect_active_coin() == "ARBETH"

    def test_raises_when_wallet_missing(self, monkeypatch):
        monkeypatch.delenv("WALLET", raising=False)
        monkeypatch.delenv("COIN_SYMBOL", raising=False)
        with pytest.raises(ValueError, match="WALLET env variable is not set"):
            config_module.detect_active_coin()

    def test_raises_for_unsupported_coin(self, monkeypatch):
        monkeypatch.setenv("WALLET", "BTC")
        with pytest.raises(ValueError, match="Unsupported coin"):
            config_module.detect_active_coin()


class TestDetectNetworkAndCredentials:
    def test_detect_network_uses_chain_env_keys(self, monkeypatch, ethereum_chain):
        monkeypatch.setenv("ETH_NETWORK", "main")
        assert config_module.detect_network(ethereum_chain) == "main"

    def test_detect_network_falls_back_to_default(self, monkeypatch, ethereum_chain):
        for key in ethereum_chain.ENV["network"]:
            monkeypatch.delenv(key, raising=False)
        assert config_module.detect_network(ethereum_chain) == "sepolia"

    def test_detect_api_username_from_env(self, monkeypatch, arbitrum_chain):
        monkeypatch.setenv("ARB_USERNAME", "arb-user")
        assert config_module.detect_api_username(arbitrum_chain) == "arb-user"

    def test_detect_api_password_default(self, monkeypatch, ethereum_chain):
        for key in ethereum_chain.ENV["password"]:
            monkeypatch.delenv(key, raising=False)
        assert config_module.detect_api_password(ethereum_chain) == "shkeeper"


class TestRuntimeConfig:
    def test_loaded_config_uses_eth_chain(self):
        assert config_module.COIN == "ETH"
        assert config_module.config["COIN_SYMBOL"] == "ETH"
        assert config_module.config["FULLNODE_URL"] == CHAINS["ETH"].FULLNODE_URL
        assert "sepolia" in config_module.config["TOKENS"]

    def test_get_contract_address_for_sepolia_token(self):
        address = config_module.get_contract_address("ETH-USDT")
        assert (
            address == CHAINS["ETH"].TOKENS["sepolia"]["ETH-USDT"]["contract_address"]
        )

    def test_get_min_token_transfer_threshold_uses_default(self, monkeypatch):
        monkeypatch.setitem(config_module.config, "COIN_NETWORK", "sepolia")
        threshold = config_module.get_min_token_transfer_threshold("ETH-USDT")
        assert threshold == config_module.config["MIN_TOKEN_TRANSFER_THRESHOLD"]

    def test_get_min_token_transfer_threshold_uses_per_token_override(
        self, monkeypatch
    ):
        monkeypatch.setitem(config_module.config, "COIN_NETWORK", "sepolia")
        tokens = config_module.config["TOKENS"]
        tokens["sepolia"]["ETH-USDT"]["min_transfer_threshold"] = Decimal("2.5")
        try:
            assert config_module.get_min_token_transfer_threshold(
                "ETH-USDT"
            ) == Decimal("2.5")
        finally:
            tokens["sepolia"]["ETH-USDT"].pop("min_transfer_threshold", None)


class TestResolveFullnodeEndpoints:
    def test_legacy_single_fullnode_url_is_primary(self, monkeypatch, ethereum_chain):
        for key in ("FULLNODE_URLS", "FULLNODE_URL"):
            monkeypatch.delenv(key, raising=False)
        endpoints = config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")
        assert endpoints[0][0] == ethereum_chain.FULLNODE_URL
        assert len(endpoints) > 1

    def test_custom_fullnode_url_stays_primary_with_public_fallbacks(
        self, monkeypatch, ethereum_chain
    ):
        monkeypatch.delenv("FULLNODE_URLS", raising=False)
        monkeypatch.setenv("FULLNODE_URL", "http://mynode:8545")
        endpoints = config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")
        assert endpoints[0] == ("http://mynode:8545", "http://mynode:8545")
        assert len(endpoints) > 1
        operators = {operator for _url, operator in endpoints}
        assert len(operators) >= 2

    def test_fullnode_urls_env_overrides_everything(self, monkeypatch, ethereum_chain):
        monkeypatch.setenv(
            "FULLNODE_URLS", "http://a:8545|op-a,http://b:8545|op-b"
        )
        monkeypatch.setenv("FULLNODE_URL", "http://ignored:8545")
        endpoints = config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")
        assert endpoints == [("http://a:8545", "op-a"), ("http://b:8545", "op-b")]

    def test_fullnode_urls_env_invalid_raises(self, monkeypatch, ethereum_chain):
        monkeypatch.setenv("FULLNODE_URLS", " , ,")
        with pytest.raises(ValueError, match="FULLNODE_URLS"):
            config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")


class TestStartupBlocking:
    """M2: fewer than two independent operators must block startup, not just
    log an error — a scanner without multi-source verification quorum is a
    single point of compromise for deposit crediting."""

    def test_single_operator_fullnode_urls_fails_fast(self, monkeypatch, ethereum_chain):
        monkeypatch.setenv("FULLNODE_URLS", "http://a:8545|op-a")
        with pytest.raises(ValueError, match="independent operator"):
            config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")

    def test_two_urls_same_operator_fails_fast(self, monkeypatch, ethereum_chain):
        monkeypatch.setenv(
            "FULLNODE_URLS", "http://a:8545|op-a,http://b:8545|op-a"
        )
        with pytest.raises(ValueError, match="independent operator"):
            config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")

    def test_explicit_escape_hatch_allows_single_operator(
        self, monkeypatch, ethereum_chain
    ):
        monkeypatch.setenv("FULLNODE_URLS", "http://a:8545|op-a")
        monkeypatch.setenv("ALLOW_SINGLE_OPERATOR_RPC", "true")
        endpoints = config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")
        assert endpoints == [("http://a:8545", "op-a")]

    def test_two_independent_operators_pass(self, monkeypatch, ethereum_chain):
        monkeypatch.delenv("ALLOW_SINGLE_OPERATOR_RPC", raising=False)
        monkeypatch.setenv(
            "FULLNODE_URLS", "http://a:8545|op-a,http://b:8545|op-b"
        )
        endpoints = config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")
        assert len(endpoints) == 2


class TestConfirmationDepth:
    """H3: safe per-chain confirmation depth — the scan lag must never be
    shallower than the verification confirmation floor, and both default to
    the chain-specific safety value (Ethereum ≥ 12)."""

    def test_scan_lag_at_least_min_confirmations(self):
        scan_lag = int(config_module.config["BLOCK_SCAN_LAG"])
        min_conf = int(config_module.config["VERIFICATION_MIN_CONFIRMATIONS"])
        assert scan_lag >= min_conf

    def test_ethereum_default_min_confirmations_at_least_12(self):
        assert CHAINS["ETH"].DEFAULTS["MIN_CONFIRMATIONS"] >= 12
        assert int(config_module.config["VERIFICATION_MIN_CONFIRMATIONS"]) >= 12

    def test_every_chain_has_min_confirmations_default(self):
        for coin, module in CHAINS.items():
            assert module.DEFAULTS.get("MIN_CONFIRMATIONS", 0) >= 1, (
                f"{coin} must define a safe confirmation depth"
            )

    def test_loaded_config_exposes_endpoints(self):
        endpoints = config_module.config["FULLNODE_ENDPOINTS"]
        assert endpoints
        assert endpoints[0][0] == config_module.config["FULLNODE_URL"]
        assert all(isinstance(item, tuple) and len(item) == 2 for item in endpoints)

    def test_known_public_endpoint_keeps_operator_attribution(
        self, monkeypatch, ethereum_chain
    ):
        monkeypatch.delenv("FULLNODE_URLS", raising=False)
        public = ethereum_chain.PUBLIC_ENDPOINTS["sepolia"][0]
        monkeypatch.setenv("FULLNODE_URL", public["url"])
        endpoints = config_module.resolve_fullnode_endpoints(ethereum_chain, "sepolia")
        assert endpoints[0] == (public["url"], public["operator"])
        urls = [url for url, _op in endpoints]
        assert len(urls) == len(set(urls))

    def test_every_chain_has_independent_backup_operators(self):
        from app.chains import CHAINS

        # BNB testnet has no second authoritative endpoint able to serve the
        # scanner's call pattern (measured, see docs/rpc-endpoints.md) — its
        # single publicnode entry is a documented exception; mainnets must
        # always reach a two-operator quorum.
        documented_exceptions = {("BNB", "testnet")}
        for coin, module in CHAINS.items():
            for network, endpoints in module.PUBLIC_ENDPOINTS.items():
                operators = {entry["operator"] for entry in endpoints}
                if (coin, network) in documented_exceptions:
                    assert len(operators) >= 1
                    continue
                assert len(operators) >= 2, (
                    f"{coin}/{network} must not depend on a single operator"
                )

    def test_no_measured_dead_endpoints_in_defaults(self):
        """SHKeeper fullnodes (connection refused 2026-12-21) and BSC
        dataseed family (getLogs always -32005) must not be in the default
        rotation — they live in docs as re-addable candidates."""
        from app.chains import CHAINS

        banned_fragments = ("fullnode.", "bsc-dataseed", "nodereal.io")
        for coin, module in CHAINS.items():
            for network, endpoints in module.PUBLIC_ENDPOINTS.items():
                for entry in endpoints:
                    for fragment in banned_fragments:
                        assert fragment not in entry["url"], (
                            f"{coin}/{network} default contains measured-dead "
                            f"or scanner-incompatible endpoint {entry['url']}"
                        )
