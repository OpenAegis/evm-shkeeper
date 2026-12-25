"""Base uses the OP stack, with separate RPC, wallets and token addresses."""
from . import optimism

COIN = "BASEETH"
WALLET_ALIASES = ("BASE",)
CHAIN_NAME = "base"
DB_NAME = "base-shkeeper"
FULLNODE_URL = "http://base:8545"
# Override with verified FULLNODE_URLS before enabling any channel.
PUBLIC_ENDPOINTS = {
    "main": [
        {"url": "https://mainnet.base.org", "operator": "base"},
        {"url": "https://base-rpc.publicnode.com", "operator": "publicnode"},
    ],
    "sepolia": [
        {"url": "https://sepolia.base.org", "operator": "base"},
        {"url": "https://base-sepolia-rpc.publicnode.com", "operator": "publicnode"},
    ],
}
ENV = {
    "network": ("CURRENT_BASE_NETWORK", "BASE_NETWORK", "COIN_NETWORK", "CURRENT_NETWORK"),
    "network_default": "sepolia",
    "username": ("BASE_USERNAME",),
    "password": ("BASE_PASSWORD",),
}
DEFAULTS = dict(optimism.DEFAULTS)
L1_GAS_PRICE_ORACLE = optimism.L1_GAS_PRICE_ORACLE
# Never inherit OP token deployments.
TOKENS = {"main": {}, "sepolia": {}}
