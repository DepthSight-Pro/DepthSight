# RISEx and Decibel USDC perpetual integration (in progress)

## Implemented on this branch

- Native all-market perpetual catalogs (no spot), per-network REST and WS
  configurations, precise exchange units, original USDC settlement, and strict
  symbol scope. Scoped read-only account snapshots cover holdings and open
  orders; their write/recovery product wiring is not enabled.
- Public market transport and document/SDK-derived fixtures: RISEx book,
  trades and oracle; Decibel book, mark, and candles. Chart fetches do not
  fall back to Binance for either of these two venues. The market worker uses
  its existing subscription registry and Redis publisher for supported native
  streams, not a second private trade-ingestion path.
- Desktop/PWA native marks receive coalesced authenticated NDJSON from the
  API, multiplexing one native upstream mark socket per active network per
  API worker. No venue secret is needed by either browser.
- Pure RISEx EIP-712 draft permit/action hashes and Decibel Move entry point
  payloads, including builder-ceiling units and tests with ephemeral local
  signers. These functions are not wired to any live submit path.
- Decibel's optional Geomi credentials are set on the backend via
  DECIBEL_GEOMI_MAINNET_API_KEY and DECIBEL_GEOMI_TESTNET_API_KEY. Never put
  either key in the frontend bundles.

## Wallet onboarding preview

- The API Keys tab on Web and Trading settings on PWA now expose owner wallet
  connection, network selection, a fee slider in hundredths of a basis point,
  and separate explicit approvals for delegation and the maximum builder fee.
  The app never receives the owner's private key. RISEx uses EIP-1193/EIP-712
  and a one-shot gas-sponsored relay; Decibel uses an AIP-62 wallet and
  exact, finalized Aptos transaction verification. Decibel requires a
  pre-existing trading subaccount and uses the PERP-only delegation entry.
- The feature defaults off: set DEPTH_NATIVE_WALLET_ONBOARDING=testnet for an
  explicit test setup (or both to expose verified onboarding on both
  networks; this does not activate strategies). Apply the new Alembic
  revision and configure the shared Fernet secret before exposing the route.
  No default builder recipient is invented. Per-venue/network settings:
  DEPTH_RISEX_TESTNET_BUILDER_RECIPIENT, _ID, _SLUG and _MAX_UNITS; and
  DEPTH_DECIBEL_TESTNET_BUILDER_RECIPIENT and _MAX_UNITS, replacing TESTNET
  with MAINNET for a separate approved configuration. One unit = 0.01 bps.
  Optional Aptos node packages are in requirements-aptos.txt.
- If the web API's dependencies conflict with the pinned Aptos SDK, install
  `requirements-aptos.txt` in a separate virtual environment in the API image.
  Set `DEPTH_NATIVE_WALLET_SDK_PYTHON` to that environment's Python executable.
  Wallet onboarding uses it for Decibel delegate generation and SDK network
  configuration. The helper receives only the operation and network, with an
  empty inherited environment. The managed trading worker still uses its own
  SDK installation.
- Socket/RPC endpoints are server-chosen. Binding IDs and verified wallets
  are distinct from legacy CEX credentials, testnet never joins mainnet,
  and the app exposes only a scoped balance read with a verified binding.
  Connecting a wallet does not trigger referral awards, permit order writes,
  activate bots, or enable mining. Native wallets must currently be opened
  in a browser exposing one of the supported wallet interfaces; no
  WalletConnect or wallet-extension testing was performed.
- References: https://developer.rise.trade/reference/authservice_registersigner,
  https://developer.rise.trade/reference/orderservice_approvebuilderfee,
  https://docs.decibel.trade/developer-hub/on-chain/builder-fee/approve-max-builder-fee,
  and the official SDK ABI for the network-pinned trading delegation entry.

## Isolated native testnet canary (not run live)

- The existing bot runner accepts the native-testnet mode only with all of:
  an isolated testnet environment, DEPTH_NATIVE_TESTNET_RUNTIME=verified-binding-only,
  HUB_TRADING_OWNERSHIP=native-testnet, explicit HUB_TRADING_NATIVE_TESTNET_KEYS,
  an inventoried app admin and a current owned wallet binding. No mainnet
  execution or autoscale route is enabled by this mode.
- The authenticated testnet-only prepare-testnet-worker action creates
  inactive key metadata. It does not activate any bot, move funds, award
  referral bonuses, create a signing wallet externally, or bypass the
  owner gate. Fresh DB binding plus live venue delegation re-checks are
  required before each wire action. Go through the existing managed
  deactivation/flat check before removing an inventoried wallet.
- Native hedge readiness takes the common base lot, network-scoped
  owners, fresh marks and explicit per-leg bounds. Both exact terminal
  order/fill states are needed before declaring the legs matched. An
  imbalance is reported, not silently flattened or replaced by this
  adapter. The existing launch route resolves exact native lot metadata
  in paper mode and rejects a live native pair before sending either
  command. Full UI/controller lifecycle and automated residual handling
  still need end-to-end compatibility verification. Optional canary
  market-cap config DEPTH_NATIVE_TESTNET_MAX_SLIPPAGE_BPS (1–100) uses
  the current native mark. Managed RISEx Testnet defaults to 50 bps for
  market orders without a caller-provided price bound.
- Ordinary RISEx orders use the active API wallet delegation. If a strategy
  requires a mark-triggered stop, the controller checks the account's
  OperatorHub authorization before opening or adding exposure; the gateway
  checks it again before sending the conditional order. Resting reduce-only
  limit take profits use the ordinary order path.
- Testnet Aptos package is pinned from current official Decibel release
  config, which differs from older Python SDK 0.3.0 constants. ABI fixtures
  are under tests/fixtures/native_perp_abi. No faucet, signed testnet order,
  real wallet, AWS worker, or live session was exercised.

## Not yet ready

- This is **not** production trading support: protected writes/reconciliation, managed hedge activation and actual
  on-chain fee/mining proofs are not complete.
- The RISEx chart codec uses the official TradingView V2 OpenAPI fields and
  timestamp units. Live time ranges and historical retention remain unverified;
  unknown schemas fail rather than generating a substitute price.
- RISEx doesn't document a native candle WS topic; active streams refresh
  authoritative v2 candle bars through rate-limited venue polling and
  the existing Redis publisher. Missing bars are not synthesized. Decibel does not yet feed aggregate-trade
  strategy metrics: confirm taker identification and avoid counting both
  sides of the same fill. Unsupported streams are not relabeled or faked.
- No venue, testnet, AWS, affiliate, points, or Trade Mining behavior has
  been tested live. Testnet configuration alone is not proof of trading.
- Guarded limit submission and cancellation helpers use exact RISEx permits
  or official Aptos Python SDK BCS transport, scoped to trading-only entry
  points, behind a durable ownership journal. Optional Aptos node packages
  are in requirements-aptos.txt. These paths were validated with mocks only. The candidate factory requires a
  verified internal binding and explicitly protected callbacks. The journal
  bridge uses the existing OwnedExecutor's durable ownership reservation,
  not a second journal. The API creates a separately stored read binding,
  not a production trading profile. An isolated native testnet canary can
  prepare an explicitly inactive worker key from a verified wallet binding;
  only the existing worker allowlist and ownership gate can admit it.
- Documented native TP/SL codecs, owner-fenced transport and independent
  scoped read-back are available in mock-tested adapters. RISEx signs the
  distinct PlaceTpslOrder/CancelTpslOrder envelopes; Decibel uses only the
  position TP/SL Move entry points and ties the stop to its committed
  transaction version. Both refuse an unknown or unarmed stop. Triggered
  fills still need venue-specific client/state recovery before live hedge
  activation. RISEx's standalone protection API does not take a builder
  tag, and its triggers need a separately owner-signed OperatorHub
  PermitSingle spending budget. There is no automatic approval in this
  branch. New RISEx exposure/TP-SL fails closed without independently
  verified current budget and expiration. A timed API session and builder
  fee approval do not grant this separate authority.
- Neither venue's IOC can become an execution merely from an
  acknowledgement. Decibel uses order history for terminal state and
  matching on-chain Aptos TradeEvents to prove cumulative size/VWAP,
  even when the SDK REST history only gives transaction versions.
  WS events with no proved execution price are not sent as fills.
  Missing/incomplete data leaves the durable reservation unresolved;
  it never launches a replacement order.
- No guessed builder fee is accepted for DEPTH. Verify actual amount, coin,
  recipient, finalized chain transaction, isolated network, and exact fill
  attribution before enabling any new mining/Genesis Pass handling. The
  strict validator is present in hub_private/native_fee_evidence.py.
  For Decibel an independently read single-fill mainnet receipt must
  agree across TradeEvent fee distribution, actual positive native-USDC
  collateral credit to the builder, and the builder-scoped history row.
  This proves a narrow unambiguous fee with mocks, not a reward
  deployment. No batch is split when attribution is ambiguous. RISEx
  fee event observation has builder ID/token/raw amount but no buyer,
  fill/order/market identity. Proof of recipient and independent
  per-fill assignment must precede RISEx reward activation. The broker
  verifier keeps native reports out of the unrelated Bybit fallback.
  Unproved or disabled DEX observations do not block existing CEX epoch
  finalization. Production reward/balance writes and node reward onboarding
  are not enabled. The new receipt table has unique trade and cashflow IDs. Existing mining
  settlement excludes DEX reports without proved receipts and independent FX
  normalization, and does not use its legacy estimate fallback for either
  venue. DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED defaults off.

## Offline acceptance added in this draft

- RISEx has a separate, user-initiated testnet allowance flow in Web/PWA,
  bounded to at most 1,000 USD notional and 10–60 minutes, independent of
  builder fees. Default is off; read-only preview is available with
  `DEPTH_RISEX_OPERATORHUB_PREVIEW=testnet-read-only`. A separate explicit
  request prepares the exact wallet-signed PermitSingle, with a 120-second
  server signing window. The server rechecks wallet/binding and grant state,
  recovers the connected owner, and commits one dispatch claim before the
  fixed testnet relay POST. It does not retain the reusable signature or a
  private key. A lost response or rejected/ambiguous relay ack never triggers
  resend; status reads require the matching finalized grant (exact initial
  amount, exact signed expiry) AND a fresh pinned latest snapshot. Later
  observations allow consumption, not larger or changed grants. The
  connected owner can also explicitly revoke through the pinned testnet
  Authorization transaction; the app reports a submitted hash separately
  from observed finalized revocation. Unlinking does not revoke.
- The authenticated Settings paths under
  `/api/v1/config/native-wallets/{binding_id}/operator-hub` are:
  `GET /` (status), `POST /preview` (unsigned only), `POST /challenge`
  (persisted, unsigned), `POST /approvals/{id}/submit` (one owner signature;
  no automatic repeat) and `GET /approvals/{id}` (read-only recovery).
  These do not start a worker or send trades.
- Published PermitSingle and revision-pinned deployed code are separate
  sources: the [approval reference](https://developer.rise.trade/reference/authservice_approvesingle)
  specifies the owner action and read name; on RISEx testnet chain 11155931,
  code read from the [documented RPC](https://docs.risechain.com/docs/builders/frontend/viem/get-started)
  at Authorization implementation `0x53d6c17dd1ddcf74f1a86460acd8ae64af6f3186`
  confirms `getAllowance(address,address)` returns exactly 64 bytes:
  `uint96` remaining USD WAD followed by `uint32` Unix expiry. This is
  observed from the deployed runtime, **not** a published verified ABI.
  Testnet Authorization and OperatorHub are pinned in code. RPC verification
  rejects network, proxy/code, owner, notional or expiry mismatch and stale
  observations. Test fixtures enforce canonical finalized block hash
  addressing (EIP-1898). Public testnet metadata checks on the official RPC
  observed latest age 0 s and finalized age 1,099–1,173 s, verified finalized
  hash-pinned proxy storage, bytecode and public USDC decimals. One latest
  hash-pinned public-call sample timed out; failures remain closed. The
  allowance reader accepts finalized history at most 40 minutes old only
  alongside a matching latest view at most 20 seconds old. If observed
  settlement lag plus ten minutes would use the full requested lifetime,
  preparing relay consent fails; choose 45–60 minutes rather than assuming
  a ten-minute approval can be confirmed, always within the 60-minute cap.
  No public metadata check used a wallet, approval or order.
- `test_native_perp_lifecycle.py` exercises the native worker factory,
  actual ownership-aware controller executor, both providers' wire
  codecs and account normalizers, two opposite bounded fills,
  independent per-venue unrealized funding and explicit reduce-only
  closes to flat. It also tests a lost acknowledgment after fill,
  partial sibling, existing journal recovery, exact read-only
  imbalance reconstruction, revocation, and launch denial. Venue
  and persistence boundaries are mocked; no live collateral, funding
  cashflow, user wallet, Redis, PostgreSQL, AWS or transactions were tested.
  The helper is read-only and cannot automatically start or close either leg.

## Manual testnet setup (operator only; no release activation)

Do not enable these flags in a production service and do not copy production
secrets. For a separately approved isolated testnet deployment, after the
existing test credentials and databases have been reviewed:

1. Apply the new audit migration only in the isolated test database:
   `alembic upgrade 2da3c95510bf`. This branch has not run it against a
   deployed database. The arm/approval audit stores exact request fields and
   verification anchors, not wallet signatures or keys.
2. Enable only the testnet API/UI flow with:
   `ACTIVE_TRADING_ENVIRONMENT=testnet`,
   `DEPTH_NATIVE_WALLET_ONBOARDING=testnet`, and
   `DEPTH_RISEX_OPERATORHUB_RELAY=explicit-testnet`.
   In Settings use the separately labeled prepare, then sign-and-relay
   controls. If the result is unclear use `Check submitted approval`, don't
   sign twice. Keep recovery read-only until a fresh pinned finalized
   observation is available. Revoke via the distinct wallet action only
   after reviewing protection for any open position.
3. For **read-only** two-venue handoff, additionally configure
   `HUB_TRADING_OWNERSHIP=native-testnet`,
   `HUB_TRADING_AUTOSCALE=false`,
   `DEPTH_NATIVE_TESTNET_RUNTIME=verified-binding-only`,
   `HUB_TRADING_NATIVE_TESTNET_KEYS=<two isolated inventoried key IDs>`,
   `DEPTH_NATIVE_MANUAL_CANARY=read-only-preflight`, and
   `DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED=false`. A testnet-only worker
   identity still uses the existing `HUB_TRADING_WORKER` setting.
   From an authenticated admin client send
   `POST /api/v1/config/native-wallets/manual-canary/preflight` using the
   two verified binding IDs (`risex_binding`, `decibel_binding`),
   `symbol` (e.g. `BTC/USDC:USDC`), `buy_risex`, precise base
   `quantity`, `slippage_bps` and `reference_cap_usdc` (at most 100
   USDC per leg, for reference notional, not the realized sell total).
   Both owner fences must be active and stable, both accounts genuinely flat
   with no open or unresolved order, and both delegates independently current.
   The RISEx budget must cover twice the proposed reference notional and
   at least 300 seconds. Fee proof and mining are not inputs.
4. This HTTP endpoint never publishes to Redis or turns on generic
   live hedge launch. There is a distinct **interactive operator CLI** for
   a later explicitly authorized supervised testnet run. Use a separate
   PostgreSQL database with `testnet` in its name, set
   `DEPTH_NATIVE_MANUAL_CANARY_DB` to that exact `POSTGRES_DB` name and
   `DEPTH_NATIVE_MANUAL_CANARY_EXECUTION=supervised-testnet-only`. Assign two
   funded, zero-builder-fee testnet keys to the stopped dedicated
   `HUB_TRADING_WORKER=native-manual-<name>`, and make sure the normal bot
   runner is not running for that worker. Do not supply production keys.
   With the above rollout flags and after verifying test collateral on
   both venues, use a human terminal:

   ```sh
   python -m bot_module.exchanges.native.manual_cli --user-id <testnet-admin-id>      --risex-binding <testnet-binding-id> --decibel-binding <testnet-binding-id>      --symbol BTC/USDC:USDC --side BUY --quantity <exact-common-lot-base-size>      --reference-cap <usdc-cap-at-most-100> --slippage-bps <bounded-bps>
   ```

   The CLI takes only the approved database-owned fence generations,
   persists a one-minute plan of exact capped IOC legs, then requires the
   exact printed `EXECUTE <id>`. The first confirmed full RISEx fill,
   current matching scoped position, a fresh mark, both fences, and the
   current allowance must all hold before the Decibel sibling can be
   signed. Each leg uses the actual `OwnedExecutor` plus durable SQL
   compare-and-set before the wire. A partial/unproved first leg always
   stops before the second; an unknown result is quarantined, not retried.
   Definite known residuals in the same session have a separate exact
   `CLOSE <id>` for bounded reduce-only cleanup, which rejects unrelated
   positions/orders. There is no automatic flatten, repeat, or fallback.
   A separate command only reconciles durable IDs and current obligations:

   ```sh
   python -m bot_module.exchanges.native.manual_cli --user-id <testnet-admin-id> --recover-id <attempt-id>
   ```

   It has no access to the owner wallet signer and never resumes writes.
   After uncertain fills, verify the original order IDs and current
   obligations before authorizing any separate remediation. On-chain
   latency, real test collateral, actual settlement, PostgreSQL lease
   contention and process/Redis handoff still need the later live canary;
   mocks do not clear the full production or autonomous hedge gate.

## Before enabling any real-account integration

1. Validate wallet approvals and fee amounts on each isolated testnet;
   compare actual returned balance, market units, and conditional-order
   schema against the app. For RISEx explicitly verify the owner-managed
   OperatorHub allowance and expiry rather than assuming registration
   grants it. Use the separate Settings panel to inspect the OperatorHub,
   chain, USD limit and expiry. The actual wallet approval and relay still
   require a separate explicitly authorized end-to-end live testnet run;
   do not silently create or broaden a permission. With separate authorization, use two throwaway **testnet-only**
   owner wallets (RISEx EVM and Decibel Aptos with a registered trading
   subaccount), existing test collateral/faucets and any testnet Geomi
   credential via the existing secrets configuration. Provide only public
   wallet/subaccount addresses, market IDs, test approval transaction
   hashes and a finalized block hash if troubleshooting; never share
   seed phrases, private keys, or bearer tokens in the PR/chat. Verify
   owner-signed approval, remaining budget after one trigger, expiry and
   explicit revocation; validate the RPC's live canonical-read support.
   RISEx's portfolio API lists free collateral but doesn't specify its
   units in the public schema. Verify the exact units against the wallet
   UI before mapping it into the existing risk allocator.
2. Compare the ordinary and native order envelopes against the existing
   controller using empty, partial, rejected, complete and interrupted IOC
   fixtures. Exercise worker fencing/handoff, open protection recovery, and
   both hedge-leg outcomes on PostgreSQL/Redis before enabling any native
   live pair. Native candle chart history and metrics need live-quality
   measurements, not synthetic parity numbers.
3. Validate proof for real fees before any mining rollout. Both venues need
   authenticated node-to-venue wallet binding and real round-trip fill
   reconciliation. For RISEx, independently establish exact fee recipient
   at the execution block and exact payer/fill; the fee manager's aggregate
   log alone cannot do this. Obtain the deployed perp match-event ABI and
   representative sanitized receipts for maker-only attribution,
   taker-only attribution, both on the same match, a batched/multi-fill
   transaction, and a no-builder control. For each provide chain ID,
   transaction hash, finalized block hash, fill/order and market IDs, the
   fill feed's block-global log index, historical builder ID/recipient,
   and the actual builder-fee ledger entries before and after collection.
   The [official fill stream](https://developer.rise.trade/reference/fills-channel)
   provides a chain log locator and total fee, not the builder split.
   Decibel's built-in single-fill proof is only a narrow base. Confirm multi-fill pairing and the existing USDC/USDT
   accounting policy before using it for issuance.
4. On each approved venue, use a real sanctioned smoke trade to verify
   builder fee receipt, separate native referral attribution and points,
   and the resulting DEPTH/Genesis Pass credit. No such smoke trade was run
   for this branch. Never infer campaign eligibility from API route access.

Run the focused local fixtures (no keys and no outgoing venue requests):

    python -m unittest discover -s tests -p 'test_native_perp_*.py'

Primary references: https://developer.rise.trade/reference/general-information,
https://developer.rise.trade/reference/integration,
https://docs.decibel.trade/api-reference/websocket/overview,
https://github.com/decibeltrade/python-sdk.

Additional primary ABI sources: https://github.com/decibeltrade/sdk/blob/main/src/release-config.ts,
https://github.com/decibeltrade/sdk/blob/main/src/abi/json/testnet.json,
https://github.com/aptos-labs/decibel-indexer-example,
https://docs.decibel.trade/api-reference/referrals/get-the-transactions-that-paid-an-owner-builder-fees,
https://developer.rise.trade/reference/contract-address.
