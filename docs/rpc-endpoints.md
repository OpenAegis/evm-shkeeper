# Multi-source RPC endpoints, failover and payment verification

## Configuration

- `FULLNODE_URLS` — comma-separated endpoint list, each optionally annotated
  with an operator label: `https://a.example/rpc|publicnode,https://b.example/rpc`.
  Overrides everything else. Operator labels decide which sources count as
  *independent* for payment verification.
- `FULLNODE_URL` (legacy single-source config) — still supported unchanged: it
  becomes the primary endpoint and the chain's authoritative public endpoints
  are appended as failover/verification sources.
- `RPC_FAILOVER_COOLDOWN_SECONDS` (default 60) — how long a failed endpoint is
  skipped before it becomes a candidate again.
- `VERIFICATION_MIN_OPERATORS` (default 2), `VERIFICATION_TIMEOUT` (default 20),
  `VERIFICATION_RECHECK_EVERY_BLOCKS` (default 50).

## Failover behaviour

`app.rpc.FailoverHTTPProvider` retries the identical request on the next
endpoint when the current one fails with: connect/timeout errors, HTTP 400
(including batch rejection), 413, 429, 5xx, or a rate-limit JSON-RPC error
(e.g. BSC's `-32005 limit exceeded`). Failed endpoints cool down and are used
again after the cooldown, so scanning never freezes on a single dead source and
a recovered source rejoins rotation. `eth_sendRawTransaction` never fails over
(a lost response after broadcast must surface to the caller, not be blindly
resubmitted).

## Payment verification (funds-safety rule)

An incoming payment is only auto-processed when at least
`VERIFICATION_MIN_OPERATORS` independent operators agree on recipient, amount
and confirmations (within a few blocks of skew). Disagreement, or only one
operator being able to see the transaction, sends the payment to the
`manual_reviews` table instead of auto-crediting; the scanner re-verifies
pending entries every `VERIFICATION_RECHECK_EVERY_BLOCKS` blocks.

## Endpoint inventory and sources

Every endpoint was probed on 2026-12-21 with the scanner's real call pattern:
a JSON-RPC **batch** of `eth_getBlockByNumber` (full transactions) covering the
chain's `BLOCK_SCANNER_BATCH_SIZE` plus `eth_getLogs` with the ERC-20 Transfer
topic filter over the same block range.

### Ethereum mainnet (chainId 1)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://fullnode.ethereum.shkeeper.io` | shkeeper | SHKeeper official fullnode (ops-provided, mandatory candidate) | **connection refused** — kept in list, failover skips it; evidence below |
| `https://cloudflare-eth.com` | cloudflare | Cloudflare Web3 gateway docs | batch ok, getLogs ok (~180 logs) |
| `https://ethereum-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://1rpc.io/eth` | 1rpc | 1RPC (Automata Network) | batch ok, getLogs ok |

Rejected candidates (evidence): `eth.llamarpc.com` → HTTP 525 (origin down);
`eth-mainnet.public.blastapi.io` → HTTP 403/429/400 on the free tier.

### Arbitrum One (chainId 42161)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://arb1.arbitrum.io/rpc` | arbitrum-official | Arbitrum docs (node providers) | batch ok, getLogs ok |
| `https://arbitrum-one-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://1rpc.io/arb` | 1rpc | 1RPC (Automata Network) | batch ok, getLogs ok |

### OP Mainnet (chainId 10)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://mainnet.optimism.io` | optimism-official | Optimism docs (networks) | batch ok (batch=9), getLogs ok |
| `https://optimism-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://1rpc.io/op` | 1rpc | 1RPC (Automata Network) | batch ok, getLogs ok |

### BNB Smart Chain (chainId 56)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://fullnode.bnb.shkeeper.io` | shkeeper | SHKeeper official fullnode (ops-provided, mandatory candidate) | **connection refused** — kept in list, failover skips it |
| `https://bsc-dataseed.bnbchain.org` | bnbchain-official | BNB Chain docs (RPC endpoints) | batch ok, but **eth_getLogs always fails** with `-32005 limit exceeded` even for a 1-block range — unusable for the token scanner; rate-limit error triggers failover automatically |
| `https://bsc-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok (~1300 logs) |
| `https://1rpc.io/bnb` | 1rpc | 1RPC (Automata Network) | batch ok, getLogs ok |

### Avalanche C-Chain (chainId 43114)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://fullnode.avalanche.shkeeper.io` | shkeeper | SHKeeper official fullnode (ops-provided, mandatory candidate) | **connection refused** — kept in list, failover skips it |
| `https://api.avax.network/ext/bc/C/rpc` | avalanche-official | Ava Labs docs (public API server) | batch ok, getLogs ok |
| `https://avalanche-c-chain-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://1rpc.io/avax/c` | 1rpc | 1RPC (Automata Network) | batch ok, getLogs ok |

### Polygon (chainId 137)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://polygon-bor-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://rpc-mainnet.matic.quiknode.pro` | quicknode | QuickNode public endpoint | batch ok, getLogs ok |
| `https://1rpc.io/matic` | 1rpc | 1RPC (Automata Network) | batch ok, getLogs ok |

Rejected: `polygon.drpc.org` — answers single calls but rejects the scanner's
batch with HTTP 400 ("Batch requests are limited to 0").

### Testnets

ETH sepolia: `ethereum-sepolia-rpc.publicnode.com`, `1rpc.io/sepolia`,
`sepolia.drpc.org` (all probed ok). ARB sepolia: `sepolia-rollup.arbitrum.io/rpc`
+ `arbitrum-sepolia-rpc.publicnode.com`. OP sepolia: `sepolia.optimism.io` +
`optimism-sepolia-rpc.publicnode.com`. BNB testnet: `data-seed-prebsc-1-s1.bnbchain.org:8545`
(same getLogs restriction as mainnet dataseed) + `bsc-testnet-rpc.publicnode.com`.
Polygon Amoy: `polygon-amoy-bor-rpc.publicnode.com` + `rpc-amoy.polygon.technology`
(official, intermittently unreachable). Avalanche Fuji: `api.avax-test.network` +
`avalanche-fuji-c-chain-rpc.publicnode.com`.

## SHKeeper official fullnode availability (measured 2026-12-21)

All probed with `eth_chainId` + batch/getLogs pattern:

- `fullnode.ethereum.shkeeper.io` — connection refused (port 443).
- `fullnode.bnb.shkeeper.io` — connection refused.
- `fullnode.avalanche.shkeeper.io` — connection refused.
- `fullnode.tron.shkeeper.io` — HTTPS connection refused; plain HTTP
  answers with a generic HTTP 400 HTML error page, not JSON-RPC.

This matches the user's report that the SHKeeper-hosted fullnodes are
unmaintained. They remain in the endpoint lists as configured candidates
(failover simply skips dead endpoints), and every chain additionally has at
least one independent authoritative backup operator — no chain depends solely
on SHKeeper-operated infrastructure.

## TRON note (outside EVM scope)

TRON is not part of this EVM scanner repository. Its single-source
configuration lives in the tron-shkeeper service; since
`fullnode.tron.shkeeper.io` is currently dead, that service needs the
same multi-source treatment with authoritative backups (TronGrid
`https://api.trongrid.io` — official TRON foundation API, and PublicNode
`https://tron-evm-rpc.publicnode.com` for the JSON-RPC interface). Config-level
backup plan documented here per ops request; implementation belongs to the
tron-shkeeper repository.
