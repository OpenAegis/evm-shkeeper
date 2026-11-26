# evm-backend

EVM-chain payment backend for SHKeeper — a maintained fork of
[`vsys-host/evm-shkeeper`](https://github.com/vsys-host/evm-shkeeper).

## Why this fork exists

Tether is migrating bridged USDT deployments to the omnichain **USDt0**
standard chain by chain. Once a chain migrates, exchanges (Binance, Phemex,
XT, …) withdraw the new contract, while payment processors that still watch
the old contract silently miss incoming payments.

| Chain | Migration | Canonical contract | Legacy alias |
|---|---|---|---|
| Arbitrum One | 2025-01, in-place upgrade of `0xFd086bC7…FCbb9` | same address (no alias) | — |
| OP Mainnet | 2026-09, new deployment | `0x01bFF41798a0BcF287b996046Ca68b395DbC1071` | `0x94b008aA00579c1307B0EF2c499aD98a8ce58e58` (OPUSDTE) |

Upstream `evm-shkeeper` hardcodes the legacy contracts and has not yet
followed the migrations. This fork tracks them.

## Changes relative to upstream

### Multi-contract token registration (`aliases`)

A token entry may declare deprecated deployments in `aliases`:

```python
"OP-USDT": {
    "contract_address": "0x01bFF41798a0BcF287b996046Ca68b395DbC1071",  # USDt0
    "abi": "...",
    "aliases": [
        {"contract_address": "0x94b008aA00579c1307B0EF2c499aD98a8ce58e58"},  # legacy bridged USDT
    ],
},
```

Semantics:

- **Scanning**: every contract (canonical + aliases) is scanned for `Transfer`
  events, so customers paying with the legacy token are still detected.
- **Notification**: the core is always notified under the canonical token
  name (`OP-USDT`); the checkout never gains a second currency option.
- **Lookup**: transaction resolution falls back to alias contracts when the
  tx is not found on the canonical one.
- **Draining**: funds are drained per receiving contract — legacy receipts are
  swept with the legacy contract, canonical receipts with the canonical one.
- **Payouts / balances**: always use the canonical contract, so merchants pay
  out the modern token that exchanges accept.

### Chain changes

- `optimism.py` — `OP-USDT` canonical contract switched to USDt0, legacy
  bridged USDT registered as alias.
- `arbitrum.py` — added missing `ARB-USDT` registration at the (in-place
  migrated) USDt0 contract.
- Both new entries use a minimal standard ERC20 ABI
  (`decimals`/`balanceOf`/`transfer`/`Transfer`), which is all the backend
  needs.

## Syncing with upstream

Upstream remote is expected as `upstream`:

```bash
git remote add upstream https://github.com/vsys-host/evm-shkeeper.git
git fetch upstream
git merge upstream/main
```

When upstream adopts a migration (e.g. switches `OP-USDT` to USDt0 itself),
drop the corresponding fork change.

## Container images

GitHub Actions publishes Linux `amd64` images to GitHub Container Registry
(GHCR). A push to `main` publishes `sha-<full-commit-sha>`. A Git tag like
`v1.1.3-oa.2` publishes the image tag `1.1.3-oa.2`.

Use a versioned image or its digest in Compose. For example:

```yaml
image: ghcr.io/openaegis/evm-shkeeper:1.1.3-oa.2
```

The workflow uses the repository's `GITHUB_TOKEN` to publish images.
After a release, update the image reference in Compose and pull the new
version before recreating the EVM services.

## License

Upstream `evm-shkeeper` ships **without a LICENSE file**. The parent project
`vsys-host/shkeeper.io` is GPL-3.0, and this backend is its official EVM
component. All modifications in this fork are licensed under GPL-3.0 (see
`LICENSE`); upstream code remains under whatever terms its authors apply —
if you redistribute, consider asking upstream to clarify their licensing.
