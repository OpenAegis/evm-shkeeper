# Multi-source RPC endpoints, failover and payment verification

## Configuration

- `FULLNODE_URLS` — comma-separated endpoint list, each optionally annotated
  with an operator label: `https://a.example/rpc|publicnode,https://b.example/rpc`.
  Overrides everything else. Operator labels decide which sources count as
  *independent* for payment verification. This is also the sanctioned way to
  re-add any candidate listed below (e.g. a self-hosted SHKeeper fullnode once
  it is maintained again).
- `FULLNODE_URL` (legacy single-source config) — still supported unchanged: it
  becomes the primary endpoint and the chain's authoritative public endpoints
  are appended as failover/verification sources.
- `RPC_FAILOVER_COOLDOWN_SECONDS` (default 60), `VERIFICATION_MIN_OPERATORS`
  (default 2), `VERIFICATION_TIMEOUT` (default 20),
  `VERIFICATION_MIN_CONFIRMATIONS` (default 1),
  `VERIFICATION_RECHECK_EVERY_BLOCKS` (default 50).
- `CHECK_NEW_BLOCK_EVERY_SECONDS` (default 6) and `BLOCK_SCAN_LAG` (default 2).
  `BLOCK_SCANNER_BATCH_SIZE` overrides the chain-specific upper limit.

## Failover behaviour

`app.rpc.FailoverHTTPProvider` retries the identical request on the next
endpoint when the current one fails with: connect/timeout errors, HTTP 400
(including batch rejection), 413, 429, 5xx, or a rate-limit JSON-RPC error
(e.g. BSC's `-32005 limit exceeded`). Failed endpoints cool down and are used
again after the cooldown, so scanning never freezes on a single dead source and
a recovered source rejoins rotation. `eth_sendRawTransaction` never fails over
(a lost response after broadcast must surface to the caller, not be blindly
resubmitted).

## Scanner request budget

The scanner still fetches every full block for native payments in one
JSON-RPC batch, plus one `eth_getLogs` per batch for all configured ERC-20
contracts and aliases. On an RPC size-limit error it bisects the inclusive
range; providers rejecting block batches completely can serve individual full
blocks. If a single block exceeds the log limit, it tries one request per
contract. An irreducible log error leaves the cursor unchanged. The scanner
re-reads the head if the serving endpoint changes rather than mixing blocks
and logs from different endpoints. It rejects missing blocks, broken parent
links within a poll, and logs whose block hash does not match the full block.
Scan lag is still the main protection against shallow reorgs; the scanner
does not rewind committed blocks after a deeper reorg.

Estimated mainnet reads, in thousands/day, when caught up and not splitting
or retrying (before deposit verification, sweeps, and balance refresh):

| Chain | Batch cap | Seconds/block used | HTTP | JSON-RPC calls | Discovery wait estimate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethereum | 4 | 12 | 28.8 | 28.8 | 30 s |
| BNB Smart Chain | 32 | 0.45 | 43.2 | 220.8 | 6.9 s |
| Polygon | 16 | 1.5 | 43.2 | 86.4 | 9 s |
| Arbitrum One | 32 | 0.25–0.293 | 43.2 | 323.7–374.4 | 6.5–6.6 s |
| OP Mainnet | 12 | 2 | 43.2 | 72.0 | 10 s |
| Avalanche C-Chain | 16 | 0.8–1.2 | 43.2 | 100.8–136.8 | 7.6–8.4 s |

With healthy endpoints and a caught-up scanner, the wait from block inclusion
to the next eligible scan is up to one polling interval after two more blocks
arrive, about four seconds longer than before. RPC processing, payment
verification, notification delivery, irregular block times, and recovery from
backlog or RPC failure are additional; this is not an end-to-end callback SLA.

The default rotation contains only endpoints measured working with the
previous scanner call pattern. Known-dead or scanner-incompatible candidates are
deliberately excluded from defaults and documented below with evidence; they
can be re-added explicitly through `FULLNODE_URLS` when they become usable.

## Payment verification (funds-safety rule)

An incoming payment is only auto-processed when at least
`VERIFICATION_MIN_OPERATORS` independent operators agree on recipient, amount
and confirmation depth (each at least `VERIFICATION_MIN_CONFIRMATIONS`).
Disagreement, or only one operator being able to see the transaction, sends the
payment to the `manual_reviews` table instead of auto-crediting; the scanner
re-verifies pending entries every `VERIFICATION_RECHECK_EVERY_BLOCKS` blocks.
Endpoints are only counted as independent when they carry distinct operator
labels; relay-type aggregators that themselves proxy to other providers should
not be used to satisfy the operator count.

## Default endpoint inventory and sources

Probed 2026-12-21 with the previous scanner's call pattern: a JSON-RPC **batch**
of `eth_getBlockByNumber` (full transactions) covering the chain's
then-default batch size plus `eth_getLogs` with the ERC-20 Transfer topic
and a single contract filter over the same block range.

### Ethereum mainnet (chainId 1)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://ethereum-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://rpc.flashbots.net` | flashbots | Flashbots Protect public RPC (docs.flashbots.net) | batch ok, getLogs ok |

### Arbitrum One (chainId 42161)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://arb1.arbitrum.io/rpc` | arbitrum-official | Arbitrum docs (node providers) | batch ok, getLogs ok, receipts ok |
| `https://arbitrum-one-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok, **receipts rejected** (see note) |
| `https://rpc-arbitrum.blockmachine.io` | blockmachine | BlockMachine, operator of endpoints listed in official BNB Chain docs | batch ok, getLogs ok, receipts ok (live-verified 2/2 quorum with official) |

### OP Mainnet (chainId 10)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://mainnet.optimism.io` | optimism-official | Optimism docs (networks) | batch ok, getLogs ok, receipts ok |
| `https://optimism-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok, **receipts rejected** (see note) |
| `https://rpc-optimism.blockmachine.io` | blockmachine | BlockMachine, operator of endpoints listed in official BNB Chain docs | batch ok, getLogs ok, receipts ok (live-verified 2/2 quorum with official) |

**Note — PublicNode receipt limitation**: on Arbitrum and Optimism,
`*-rpc.publicnode.com` answers blocks and logs but rejects
`eth_getTransactionReceipt` with "Archive requests require a personal token"
(measured 2026-12-21, even for transactions 30 blocks old). Token payment
verification needs receipts, so PublicNode cannot count toward a verification
quorum on those two chains — the BlockMachine direct endpoints fill that role
there (live-verified `2/2` quorums with the chain-official endpoints on
2026-12-21, see evidence section). On ETH, BNB, Avalanche and Polygon,
PublicNode receipts work fine.

### BNB Smart Chain (chainId 56)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://rpc-bnb.blockmachine.io` | blockmachine | listed in official BNB Chain docs (json-rpc-endpoint page) | batch ok, getLogs ok (~900 logs) |
| `https://bsc-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok (~1300 logs) |

### Avalanche C-Chain (chainId 43114)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://api.avax.network/ext/bc/C/rpc` | avalanche-official | Ava Labs docs (public API server) | batch ok, getLogs ok |
| `https://avalanche-c-chain-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |

### Polygon (chainId 137)

| Endpoint | Operator | Source | Probe result |
|---|---|---|---|
| `https://polygon-bor-rpc.publicnode.com` | publicnode | PublicNode/Allnodes (chainlist.org) | batch ok, getLogs ok |
| `https://rpc-mainnet.matic.quiknode.pro` | quicknode | QuickNode public endpoint | batch ok, getLogs ok |

### Testnets

- ETH sepolia: `ethereum-sepolia-rpc.publicnode.com` (probed ok) +
  `rpc.sepolia.ethpandaops.io` — ethPandaOps, the Ethereum Foundation DevOps
  team (probed ok).
- ARB sepolia: `sepolia-rollup.arbitrum.io/rpc` + `arbitrum-sepolia-rpc.publicnode.com` (probed ok).
- OP sepolia: `sepolia.optimism.io` + `optimism-sepolia-rpc.publicnode.com` (probed ok).
- Polygon Amoy: `polygon-amoy-bor-rpc.publicnode.com` + `rpc-amoy.polygon.technology` (official, intermittently unreachable).
- Avalanche Fuji: `api.avax-test.network` + `avalanche-fuji-c-chain-rpc.publicnode.com` (probed ok).
- BNB testnet: only `bsc-testnet-rpc.publicnode.com` is in the default list.
  No second authoritative endpoint could serve the scanner's call pattern
  (evidence below); testnet payments therefore cannot reach a two-operator
  verification quorum and go to manual review — acceptable for testnet,
  mainnet is unaffected. Candidates re-tested: onfinality (429), omniatech
  (521), zan.top (`eth_getLogs` forbidden), all dataseed hosts (see below).

## Measured candidates excluded from defaults (evidence)

### SHKeeper official fullnodes — all dead as of 2026-12-21

Probed with `eth_chainId` + batch/getLogs pattern:

- `fullnode.ethereum.shkeeper.io` — connection refused (port 443).
- `fullnode.bnb.shkeeper.io` — connection refused.
- `fullnode.avalanche.shkeeper.io` — connection refused.
- `fullnode.tron.shkeeper.io` — HTTPS connection refused; plain HTTP
  answers with a generic HTTP 400 HTML error page, not JSON-RPC.

This matches the user's report that the SHKeeper-hosted fullnodes are
unmaintained. Per ops requirement they remain documented candidates and can be
re-added through `FULLNODE_URLS` once maintained again; they are not in the
default rotation because a dead source in rotation adds cooldown latency on
first failure. No chain depends solely on SHKeeper-operated infrastructure.

### BNB Chain official dataseed family — incompatible with the token scanner

`bsc-dataseed.bnbchain.org`, `bsc-dataseed1/2.bnbchain.org`,
`bsc-dataseed1.defibit.io`, `bsc-dataseed1.ninicoin.io`,
`bsc-dataseed-public.bnbchain.org`, `bsc.nodereal.io` (all listed in the
official docs) answer batched block requests but **always** fail `eth_getLogs`
with `-32005 limit exceeded` — even for a single-block range with a contract
filter, retried after a pause. The scanner's token detection is `eth_getLogs`
over `BLOCK_SCANNER_BATCH_SIZE` blocks, so these endpoints cannot serve it.
They can be re-added via `FULLNODE_URLS` for block-scan-only use: the rate-limit
error triggers failover automatically, so they degrade gracefully rather than
stalling the scan.

### Other rejected candidates (measured)

- `cloudflare-eth.com` — deprecated per ops review (ticket exclusion list).
- `eth.llamarpc.com` — HTTP 525 (Cloudflare origin down).
- `eth-mainnet.public.blastapi.io` and other `*.public.blastapi.io` — the
  free tier intermittently 403/429s single calls and rejects batched block
  fetches with HTTP 400/429 during measurement; unstable for scanner use.
- `*.drpc.org` (polygon/arbitrum/optimism/avalanche) — rejects the scanner's
  batch with HTTP 400 ("batch requests are limited"); also a relay.
- `rpc.ankr.com/*` free endpoints — `Unauthorized` without API key.
- `polygon-rpc.com` — HTTP 401.
- 1RPC (`1rpc.io/*`) — measured working but excluded from defaults on all
  chains: it is a relay service (requests are proxied to third-party
  providers, so it is not independent infrastructure for verification
  purposes), its free quota was exhausted during verification probing, and it
  is outside the approved source categories. Can still be added explicitly
  via `FULLNODE_URLS` if ops accepts it for scanning redundancy.

## Live verification evidence (2026-12-21)

`verify_transfer` run against real mainnet transactions (USDT/USDC), first
observation per operator, 2-operator quorum:

| Chain | Sources | Result |
|---|---|---|
| ETH mainnet | publicnode + flashbots | verified 2/2 |
| BNB mainnet | blockmachine + publicnode | verified 2/2 |
| Arbitrum | official + blockmachine | verified 2/2 |
| Optimism | official + blockmachine | verified 2/2 |
| Avalanche | official + publicnode | verified 2/2 |
| Polygon | publicnode + quicknode | verified 2/2 |

PublicNode on ARB/OP intentionally does not join the quorum (receipt
rejection above); with it excluded the pair reaches review-by-design.
1RPC probing reached its free quota (`-32001 usage limit`) during evidence
collection, confirming it is not a dependable default.

## TRON note (outside EVM scope)

TRON is not part of this EVM scanner repository. Its single-source
configuration lives in the tron-shkeeper service; since
`fullnode.tron.shkeeper.io` is currently dead, that service needs the
same multi-source treatment with authoritative backups (TronGrid
`https://api.trongrid.io` — official TRON foundation API, and PublicNode
`https://tron-evm-rpc.publicnode.com` for the JSON-RPC interface). Config-level
backup plan documented here per ops request; implementation belongs to the
tron-shkeeper repository.
