"""Build protected DEX executors from verified network-scoped wallet bindings."""

from __future__ import annotations

from decimal import Decimal
import os
import time

from .accounts import NativeAccounts
from .adapter import NativePerpAdapter
from .catalog import NativeVenueError, integer, network_for
from .decibel_gateway import DecibelGateway
from .execution import FeeAuthorization, Intent
from .order_evidence import NativeOrderEvidence
from .ownership_bridge import OwnershipJournalBridge
from .protection import ProtectiveIntent
from .public import NativePublicMarket, decibel_api_token
from .risex_gateway import RiseXGateway
from .wallet_protocol import (
    OwnerProtocol,
    checked_builder_binding,
    configured_builder,
    risex_status_only,
)


def native_testnet_runtime_enabled(env=os.environ) -> bool:
    return (
        env.get("DEPTH_NATIVE_TESTNET_RUNTIME") == "verified-binding-only"
        and env.get("ACTIVE_TRADING_ENVIRONMENT", "").strip().lower() == "testnet"
    )


def native_testnet_hub_enabled(env=os.environ) -> bool:
    return (
        env.get("HUB_NATIVE_TESTNET_TRADING", "false").lower() == "true"
        and env.get("HUB_TRADING_WORKER", "hub") == "hub"
        and env.get("HUB_TRADING_AUTOSCALE", "false").lower() == "false"
    )


def native_testnet_hub_admin(user, env=os.environ) -> bool:
    return getattr(user, "role", None) == "admin" and native_testnet_hub_enabled(env)


def native_testnet_hub_key_allowed(user, key, env=os.environ) -> bool:
    return getattr(key, "exchange", None) in {
        "risex_testnet",
        "decibel_testnet",
    } and native_testnet_hub_admin(user, env)


NATIVE_MAINNET_VENUES = frozenset({"risex", "decibel"})


def native_mainnet_hub_enabled(env=os.environ) -> bool:
    """Explicit production rollout; never admitted to a test or fleet worker."""
    return (
        env.get("HUB_NATIVE_MAINNET_TRADING") == "true"
        and env.get("HUB_TRADING_MAINNET_GATE") == "exchange-and-handoff-accepted"
        and env.get("ACTIVE_TRADING_ENVIRONMENT", "").strip().lower() == "mainnet"
        and env.get("HUB_TRADING_WORKER", "hub") == "hub"
        and env.get("HUB_TRADING_AUTOSCALE", "false").lower() == "false"
        and env.get("HUB_TRADING_OWNERSHIP", "") in ("", "mainnet")
    )


def native_mainnet_hub_key_allowed(key, env=os.environ) -> bool:
    return (
        getattr(key, "exchange", None) in NATIVE_MAINNET_VENUES
        and native_mainnet_hub_enabled(env)
        and (
            key.exchange != "decibel"
            or bool(decibel_api_token(network_for(key.exchange), env))
        )
    )


async def prepare_native_worker(
    binding,
    *,
    exchange,
    user_id,
    key_id,
    session,
    decrypt,
    verify_current,
    clock=time.time,
    env=os.environ,
    public_factory=NativePublicMarket,
    protocol_factory=OwnerProtocol,
    rise_gateway=RiseXGateway,
    decibel_gateway=DecibelGateway,
    operator_budget_reader=None,
):
    network = network_for(exchange)
    status_only = risex_status_only(
        binding["venue"],
        binding["network"],
        binding["expires_at"],
        binding["fee_units"],
        binding["builder"],
    )
    admitted = (
        native_testnet_runtime_enabled(env) or native_testnet_hub_enabled(env)
        if network.name == "testnet"
        else native_mainnet_hub_enabled(env)
    )
    if (
        not admitted
        or binding["venue"] != network.venue
        or binding["network"] != network.name
        or binding["chain_id"] != network.chain_id
        or binding["user_id"] != user_id
        or binding["runtime_key_id"] != key_id
        or (not status_only and clock() >= binding["expires_at"])
    ):
        raise NativeVenueError(
            f"Native managed runtime requires an explicit, current {network.name} wallet binding"
        )

    if operator_budget_reader is not None and (
        network.venue != "risex"
        or (
            network.name == "testnet"
            and not native_testnet_hub_enabled(env)
            and env.get("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "")
            not in ("", "0", "false")
        )
    ):
        # Keep the isolated Testnet proof-harness interlock. On a managed
        # Hub, the read-only OperatorHub reader verifies order authority;
        # the separate Mainnet settlement flag grants it no authority and
        # must not stop a concurrently enabled Testnet wallet.
        raise NativeVenueError(
            "An OperatorHub reader is limited to RISEx with unmodified evidence gates"
        )
    mainnet_token = None
    if network.venue == "decibel" and network.name == "mainnet":
        mainnet_token = decibel_api_token(network, env)
        if not mainnet_token:
            raise NativeVenueError("Decibel Mainnet Geomi API key is not configured")
    public = public_factory(
        exchange,
        session=session,
        **({"api_token": mainnet_token} if mainnet_token else {}),
    )
    accounts = NativeAccounts(
        public, account=binding["account"], owner_wallet=binding["owner"]
    )
    # A changed/missing fee configuration cannot strand existing Mainnet
    # positions. Keep the delegate and read/reduction path available, but
    # route every new exposure through a mandatory fee check.
    if network.name == "mainnet":
        try:
            policy = configured_builder(network, env)
        except NativeVenueError:
            policy = None
        try:
            units = checked_builder_binding(network, policy, binding)
        except NativeVenueError:
            units = 0
    else:
        policy = configured_builder(network, env)
        units = integer(binding["fee_units"], 0, policy.max_units if policy else 0)
        if units and (not policy or binding["builder"] != policy.recipient):
            raise NativeVenueError(
                "Native worker fee policy does not match the wallet approval"
            )
    protocol = protocol_factory(network, session, policy=policy, public=public)
    secret = decrypt(binding["sealed_key"])
    if not secret:
        raise NativeVenueError("Native trading delegate decryption failed")

    # Credential revocation from the account service is honored before
    # every wire action, including a worker that already held a key in memory.
    async def current():
        if network.name == "mainnet" and not native_mainnet_hub_enabled(env):
            raise NativeVenueError("Native Mainnet execution is not enabled")
        if not await verify_current(binding):
            raise NativeVenueError(
                "Native wallet binding was revoked, expired or rotated"
            )
        observed = int(clock())
        if not status_only and observed >= binding["expires_at"]:
            raise NativeVenueError("Native wallet binding expired")
        await protocol.verify_delegation(binding, observed)
        return None

    from .execution import RequestScope

    scope = RequestScope(
        network, accounts.account, binding["delegate"], True, accounts.owner_wallet
    )
    journal = OwnershipJournalBridge(network, accounts.account)
    fee_bps = str(Decimal(units).scaleb(-2))

    async def approved_fee(scope_arg, builder):
        if scope_arg != scope or builder != binding["builder"]:
            raise NativeVenueError("Native trading fee lookup crossed its owner scope")
        # Binding and delegation have already passed the hard current() gate
        # and the gateway independently verified the trading grant. Keep this
        # callback fee-only: a fee fallback must never swallow a failure of
        # the worker's binding/delegate authorization.
        observed = int(clock())
        verified = await protocol.verify_fee(binding)
        return FeeAuthorization(
            network,
            accounts.account,
            policy.recipient,
            verified,
            observed,
            binding["expires_at"],
        )

    if network.venue == "risex":
        gateway = rise_gateway(
            accounts=accounts,
            scope=scope,
            journal=journal,
            delegate_key=secret,
            builder_slug=policy.slug if policy else None,
            builder_id=policy.builder_id if policy else 0,
            builder_recipient=policy.recipient if policy else None,
            builder_fee_bps=fee_bps,
            clock=clock,
            verify_operator_budget=operator_budget_reader,
        )
    else:
        gateway = decibel_gateway(
            accounts=accounts,
            scope=scope,
            journal=journal,
            delegate_key=secret,
            builder_subaccount=policy.recipient if policy else "",
            builder_fee_bps=fee_bps,
            verify_fee_approval=approved_fee if units else None,
            clock=clock,
            public_token=(
                mainnet_token
                if network.name == "mainnet"
                else env.get("DECIBEL_GEOMI_TESTNET_API_KEY")
            ),
        )

    def require_current_mainnet_fee():
        if network.name == "mainnet":
            from .ownership_bridge import NativeWriteNotSent

            try:
                current_policy = configured_builder(network, env)
                selected = checked_builder_binding(network, current_policy, binding)
                if current_policy != policy or selected != units:
                    raise NativeVenueError(
                        "Mainnet fee configuration changed; reconnect the wallet"
                    )
            except NativeVenueError as exc:
                raise NativeWriteNotSent(str(exc)) from None

    async def place(intent):
        # The existing risk controller supplies an explicit price bound for
        # market/IOC. This adapter never turns a missing bound into an
        # unbounded DEX order, even on the testnet managed route.
        if not isinstance(intent, (Intent, ProtectiveIntent)):
            raise NativeVenueError("Unexpected managed native order intent")
        try:
            # Verify binding/delegation before all writes. The gateway separately
            # verifies the current account-scoped builder cap before signing.
            # Revoked optional fee consent must not block protective exits.
            await current()
        except Exception as exc:
            from .ownership_bridge import NativeWriteNotSent

            raise NativeWriteNotSent(
                f"Wallet verification failed before native order submission ({type(exc).__name__})"
            ) from exc
        if isinstance(intent, Intent) and not intent.reduce_only:
            require_current_mainnet_fee()
        report = await gateway.place(intent)
        if (
            isinstance(intent, Intent)
            and intent.tif == "IOC"
            and report["status"] == "FILLED"
        ):
            try:
                row = await evidence.terminal_hedge_order(
                    intent.market.symbol, intent.durable_id
                )
            except NativeVenueError:
                # Keep the acknowledgement for controller reconciliation if the
                # venue has not published an independent terminal record yet.
                return report
            # The acknowledgement carries the quantity submitted in native lots.
            if row["orderId"] != report["orderId"] or Decimal(
                row["executedQty"]
            ) != Decimal(report["origQty"]):
                raise NativeVenueError(
                    "Native IOC execution does not match the acknowledged order"
                )
            return {**report, "executionAverage": row["avgPrice"]}
        return report

    async def cancel(row):
        await current()
        return await gateway.cancel(row)

    close = getattr(gateway, "close", None)
    bounded_cap = (
        env.get("DEPTH_NATIVE_MAINNET_MAX_SLIPPAGE_BPS", "50")
        if network.name == "mainnet"
        else env.get(
            "DEPTH_NATIVE_TESTNET_MAX_SLIPPAGE_BPS",
            "100"
            if network.venue == "risex" or native_testnet_hub_enabled(env)
            else None,
        )
    )

    async def check_entry_protection(symbol, quantity, entry_price, stop_price):
        await current()
        require_current_mainnet_fee()
        await gateway.check_entry_protection(symbol, quantity, entry_price, stop_price)

    adapter = NativePerpAdapter(
        accounts,
        place_protected=place,
        cancel_protected=cancel,
        close_protected=close,
        market_price_cap_bps=bounded_cap,
        testnet_entry_tp_guard_fraction=(
            env.get("DEPTH_NATIVE_TESTNET_ENTRY_MAX_SLIPPAGE_FRACTION_OF_TP", "0")
            if network.name == "testnet"
            else None
        ),
        execution_price=getattr(gateway, "verified_execution_average", None),
    )
    if network.venue == "risex":
        adapter.check_entry_protection = check_entry_protection
    # OwnershipAccount verification fails rather than claiming a wallet if a
    # delegation/API/RPC check cannot be established at controller startup.
    evidence = NativeOrderEvidence(adapter, verifier=current)
    return adapter, evidence
