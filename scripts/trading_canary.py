"""Manage fenced trading accounts and their worker fleet."""

import argparse
import asyncio
from getpass import getpass
import json
import logging
import os

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import select

from api.cloud_compute import cloud_budget
from api.database import AsyncSessionLocal
from api.fleet_capacity import read_fleet_resources
from api.models import ApiKey, TradingAccountOwner, TradingOrderWrite
from api.redis_client import get_redis_client
from bot_module.trading_ownership import (
    CEX_TESTNET_MODES,
    CanarySettings,
    ROTATION_HOLD,
    now,
    worker_name,
)
from infra.trading_fleet import FleetLimits, fleet_tick


async def prove_replacement(
    mode, exchange, api_key, api_secret, snapshot=None, pending=()
):
    from bot_module.exchanges import create_exchange_executor
    from bot_module.trading_ownership import managed_cex_evidence

    sandbox = mode in CEX_TESTNET_MODES.values()
    if sandbox and CEX_TESTNET_MODES.get(exchange) != mode:
        raise ValueError("Replacement key must use the same Demo venue")

    executor = create_exchange_executor(
        exchange=exchange,
        api_key=api_key,
        api_secret=api_secret,
        session=None,
        market_type="futures_usdtm",
        sandbox=sandbox,
        **({"bybit_demo": True} if mode == "bybit-testnet" else {}),
    )
    try:
        evidence = managed_cex_evidence(executor, mode)
        account_scope = await evidence.account_scope()
        for item in pending:
            if item.operation == "place":
                if not await evidence.has_order(
                    item.symbol, item.client_order_ref, item.is_algo
                ):
                    raise ValueError(
                        "Pending placement lacks positive exchange evidence"
                    )
            elif item.operation != "cancel" or not await evidence.cancel_is_terminal(
                item
            ):
                raise ValueError("Pending cancellation lacks terminal evidence")
        await evidence.verify_checkpoint(snapshot)
        return account_scope
    finally:
        await executor.close()


async def rotate_key(
    args, settings, api_key, api_secret, *, sessions=AsyncSessionLocal
):
    from api import crud, security

    protected = args.confirm == "fenced-protected-account"
    if (
        args.confirm not in {"inactive-flat-account", "fenced-protected-account"}
        or args.key not in settings.key_ids
    ):
        raise ValueError("Rotation requires an allowlisted, inactive managed account")
    if not api_key or not api_secret:
        raise ValueError("Provide both components of the replacement key")
    async with sessions.begin() as db:
        owner = await db.scalar(
            select(TradingAccountOwner)
            .where(
                TradingAccountOwner.api_key_id == args.key,
                TradingAccountOwner.user_id == args.user,
            )
            .with_for_update()
        )
        key = await db.scalar(
            select(ApiKey)
            .where(ApiKey.id == args.key, ApiKey.user_id == args.user)
            .with_for_update()
        )
        mode = settings.mode_for_key(key) if key else None
        if (
            not mode
            or mode == "binance-testnet"
            or not owner
            or owner.token is not None
            or owner.requested_worker is not None
            or not owner.account_scope
            or owner.generation != args.generation
            or (
                protected
                and (
                    not key.is_active
                    or owner.state != "assigned"
                    or owner.worker != ROTATION_HOLD
                    or not owner.checkpoint
                    or not owner.checkpoint_at
                )
            )
            or (not protected and (key.is_active or owner.state != "inactive"))
        ):
            raise ValueError(
                "Rotation requires an inactive flat account or a fenced account on rotation hold"
            )
        if await db.scalar(
            select(TradingOrderWrite.operation_id)
            .where(
                TradingOrderWrite.api_key_id == key.id,
                TradingOrderWrite.user_id == key.user_id,
                TradingOrderWrite.resolved_at.is_(None),
            )
            .limit(1)
        ):
            raise ValueError("Resolve pending exchange writes before rotating a key")
        if await crud.check_api_key_exists(db, api_key):
            raise ValueError("Register a new key that is absent from DepthSight")
        try:
            proof = (mode, key.exchange, api_key, api_secret)
            if protected:
                scope = await asyncio.wait_for(
                    prove_replacement(*proof, snapshot=owner.checkpoint), timeout=30
                )
            else:
                scope = await asyncio.wait_for(prove_replacement(*proof), timeout=30)
        except Exception:
            raise ValueError(
                "Replacement key did not confirm the required obligations"
            ) from None
        if scope != owner.account_scope:
            raise ValueError("Replacement key belongs to another exchange account")
        key.encrypted_api_key = security.encrypt_data(api_key)
        key.encrypted_api_secret = security.encrypt_data(api_secret)
        key.api_key_hash = security.hash_data(api_key)
        key.key_prefix = api_key[:4] + "..." + api_key[-4:]
        key.status = "untested"
        key.last_used = None
        owner.generation += 1
        owner.updated_at = now()
        if protected:
            owner.worker = "hub"
        return {"key": key.id, "generation": owner.generation, "state": owner.state}


async def change_owner(args, settings, *, sessions=AsyncSessionLocal):
    if args.key not in settings.key_ids:
        raise ValueError("Key is outside the trading canary allowlist")
    async with sessions.begin() as db:
        owner = await db.scalar(
            select(TradingAccountOwner)
            .join(
                ApiKey,
                (ApiKey.id == TradingAccountOwner.api_key_id)
                & (ApiKey.user_id == TradingAccountOwner.user_id),
            )
            .where(
                ApiKey.id == args.key,
                ApiKey.user_id == args.user,
                ApiKey.is_active.is_(True),
            )
            .with_for_update()
        )
        key = await db.get(ApiKey, args.key)
        if (
            owner is None
            or owner.generation != args.generation
            or not settings.allows(key)
        ):
            raise ValueError("Managed owner or generation does not match")
        if args.command in {"handoff", "pause-for-rotation"}:
            target = (
                ROTATION_HOLD if args.command == "pause-for-rotation" else args.worker
            )
            if owner.state != "active" or target == owner.worker:
                raise ValueError(
                    "Handoff requires an active owner and a different target"
                )
            if target.startswith("i-"):
                raise ValueError(
                    "EC2 target assignments are selected by the fleet controller"
                )
            if target == ROTATION_HOLD and (
                args.command != "pause-for-rotation"
                or settings.mode_for_key(key) == "binance-testnet"
            ):
                raise ValueError("Use the dedicated Mainnet rotation hold")
            if owner.requested_worker not in {None, target}:
                raise ValueError(
                    "Account already has a handoff request to another worker"
                )
            owner.requested_worker = target
        elif args.command == "recover":
            if (
                owner.state
                not in {
                    "active",
                    "starting",
                    "drained",
                    "drained_flat",
                    "quarantined",
                    "recovery_needed",
                }
                or args.worker != owner.worker
            ):
                raise ValueError(
                    "Recovery must select the previous worker and its exact generation"
                )
            if args.confirm != "previous-process-fenced":
                raise ValueError(
                    "Confirm externally that the previous process cannot send requests"
                )
            owner.token = None
            owner.requested_worker = None
            owner.state = "assigned"
        elif args.command == "resolve":
            if (
                owner.token is not None
                or owner.requested_worker is not None
                or not owner.account_scope
                or (
                    owner.state != "recovery_needed"
                    and not (
                        owner.state == "assigned" and owner.worker == ROTATION_HOLD
                    )
                )
                or args.confirm
                not in {"verified-checkpoint", "exchange-confirmed-flat"}
            ):
                raise ValueError("Manual resolution requires a fenced account")
            if settings.mode_for_key(key) == "binance-testnet":
                raise ValueError("Use isolated testnet recovery for this account")
            pending = (
                await db.scalars(
                    select(TradingOrderWrite)
                    .where(
                        TradingOrderWrite.api_key_id == key.id,
                        TradingOrderWrite.user_id == key.user_id,
                        TradingOrderWrite.resolved_at.is_(None),
                    )
                    .limit(51)
                    .with_for_update()
                )
            ).all()
            if len(pending) > 50:
                raise ValueError("Too many unresolved exchange writes for one review")
            from api import security

            reset = args.confirm == "exchange-confirmed-flat"
            snapshot = None if reset else owner.checkpoint
            try:
                proof = await asyncio.wait_for(
                    prove_replacement(
                        settings.mode_for_key(key),
                        key.exchange,
                        security.decrypt_data(key.encrypted_api_key),
                        security.decrypt_data(key.encrypted_api_secret),
                        snapshot=snapshot,
                        pending=pending,
                    ),
                    timeout=30,
                )
            except Exception:
                raise ValueError(
                    "Unconfirmed obligations or order history. The account stays fenced."
                ) from None
            if proof != owner.account_scope:
                raise ValueError(
                    "Exchange account identity differs from the recorded owner"
                )
            if reset:
                owner.checkpoint = None
                owner.checkpoint_at = None
            for item in pending:
                item.resolved_at = now()
            owner.worker = "hub"
            owner.state = "assigned"
        else:
            raise ValueError("Unknown managed account command")
        owner.updated_at = now()
        return {
            "key": args.key,
            "generation": owner.generation,
            "state": owner.state,
            "worker": owner.worker,
            "requested_worker": owner.requested_worker,
        }


async def inspect_account(args, settings, *, sessions=AsyncSessionLocal):
    if args.key not in settings.key_ids:
        raise ValueError("Key is outside the trading canary allowlist")
    async with sessions() as db:
        owner = await db.scalar(
            select(TradingAccountOwner).where(
                TradingAccountOwner.api_key_id == args.key,
                TradingAccountOwner.user_id == args.user,
            )
        )
        if not owner:
            raise ValueError("Unknown managed account")
        pending = (
            await db.scalars(
                select(TradingOrderWrite)
                .where(
                    TradingOrderWrite.api_key_id == owner.api_key_id,
                    TradingOrderWrite.user_id == owner.user_id,
                    TradingOrderWrite.resolved_at.is_(None),
                )
                .order_by(TradingOrderWrite.created_at)
                .limit(51)
            )
        ).all()
        return {
            "key": owner.api_key_id,
            "generation": owner.generation,
            "state": owner.state,
            "worker": owner.worker,
            "requested_worker": owner.requested_worker,
            "checkpoint_at": owner.checkpoint_at.isoformat()
            if owner.checkpoint_at
            else None,
            "positions_recorded": len(
                (owner.checkpoint or {}).get("active_positions", {})
            ),
            "pending": [
                {
                    "operation": row.operation,
                    "symbol": row.symbol,
                    "client_ref": row.client_order_ref,
                    "exchange_ref": row.exchange_order_ref,
                }
                for row in pending[:50]
            ],
            "pending_truncated": len(pending) > 50,
        }


async def control_fleet(args, settings):
    testnet = (
        settings.mode in {"binance-testnet", "cex-testnet"}
        and os.getenv("HUB_TRADING_EC2_CANARY") == "enabled-testnet"
    )
    mainnet_scope = settings.fleet_scope()
    if settings.worker != "hub" or not (testnet or mainnet_scope):
        raise ValueError("Configure an explicitly accepted trading fleet on the Hub")
    limits = FleetLimits(
        args.max_workers,
        args.strategies_per_host,
        args.monthly_microusd,
        args.rate_microusd_hour,
        recover_terminated=args.recover_terminated or bool(mainnet_scope),
        launch_cooldown_seconds=args.launch_cooldown_seconds,
        accounts_per_host=args.accounts_per_host,
        streams_per_host=args.streams_per_host,
        venues=settings.autoscale_venues
        or (
            frozenset(CEX_TESTNET_MODES)
            if settings.mode == "cex-testnet"
            else frozenset({"binance_testnet"})
        ),
        mainnet_scope=mainnet_scope,
    )
    if limits.monthly_microusd and not cloud_budget()[2]:
        raise ValueError(
            "Set HUB_CLOUD_TRADING_OBLIGATION_MICROUSD before admitting EC2 workers"
        )
    provider, backend_id = fleet_provider(args)
    if mainnet_scope:
        backend_id = f"{backend_id}:mainnet:{mainnet_scope[:16]}"
    redis = None
    try:
        while True:
            try:
                try:
                    if redis is None:
                        redis = await asyncio.wait_for(get_redis_client(), timeout=5)
                    samples = await asyncio.wait_for(
                        read_fleet_resources(redis), timeout=5
                    )
                except (HTTPException, RedisError, TimeoutError, ValueError):
                    logging.warning("Trading resource telemetry unavailable")
                    samples = []
                result = await fleet_tick(
                    provider,
                    backend_id,
                    samples,
                    settings.key_ids,
                    limits,
                )
                print(json.dumps(result), flush=True)
            except Exception:
                if not args.watch:
                    raise
                logging.exception("Trading fleet state could not be confirmed")
            if not args.watch:
                return None
            await asyncio.sleep(30)
    finally:
        if redis is not None:
            await redis.aclose()


def fleet_provider(args):
    if args.provider == "enterprise-v1":
        from infra.enterprise import EnterpriseClient, EnterpriseTradingWorkers

        client = EnterpriseClient.from_env()
        stop_key = os.environ["HUB_ENTERPRISE_WORKER_STOP_KEY"]
        if stop_key == os.environ["HUB_ENTERPRISE_TOKEN"] or len(stop_key) < 32:
            raise ValueError("Configure an independent Hub worker stop key")
        return EnterpriseTradingWorkers(
            client, stop_key
        ), f"enterprise-v1:{client.deployment}"
    if not all(
        (
            args.region,
            args.account,
            args.fleet,
            args.template,
            args.version,
            args.subnet,
        )
    ):
        raise ValueError("Configure the AWS account and revision-pinned trading worker")

    import boto3
    from botocore.config import Config

    from infra.aws.trading import EC2TradingWorkers

    # SDK debug traces include the session token and signed request headers.
    for name in ("boto3", "botocore", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    config = Config(
        connect_timeout=4, read_timeout=12, retries={"total_max_attempts": 1}
    )
    if (
        session.client("sts", config=config).get_caller_identity()["Account"]
        != args.account
    ):
        raise ValueError("The AWS profile points to a different account")
    return EC2TradingWorkers(
        session.client("ec2", config=config),
        args.fleet,
        args.template,
        args.version,
        args.subnet,
    ), ":".join(
        (
            args.account,
            args.region,
            args.fleet,
            args.template,
            str(args.version),
            args.subnet,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("handoff", "recover", "pause-for-rotation", "resolve"):
        owner = commands.add_parser(command)
        owner.add_argument("--user", type=int, required=True)
        owner.add_argument("--key", type=int, required=True)
        owner.add_argument("--generation", type=int, required=True)
        if command in {"handoff", "recover"}:
            owner.add_argument("--worker", type=worker_name, required=True)
        if command == "recover":
            owner.add_argument("--confirm", required=True)
        if command == "resolve":
            owner.add_argument(
                "--confirm",
                required=True,
                choices=("verified-checkpoint", "exchange-confirmed-flat"),
            )
    rotation = commands.add_parser("rotate-key")
    for name in ("user", "key", "generation"):
        rotation.add_argument(f"--{name}", type=int, required=True)
    rotation.add_argument(
        "--confirm",
        required=True,
        choices=("inactive-flat-account", "fenced-protected-account"),
    )
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--user", type=int, required=True)
    inspect.add_argument("--key", type=int, required=True)
    fleet = commands.add_parser("fleet")
    fleet.add_argument("--provider", choices=("aws", "enterprise-v1"), default="aws")
    fleet.add_argument("--profile")
    for name in ("region", "account", "fleet", "template", "subnet"):
        fleet.add_argument(f"--{name}")
    fleet.add_argument("--version", type=int)
    for name in (
        "max-workers",
        "strategies-per-host",
        "monthly-microusd",
        "rate-microusd-hour",
    ):
        fleet.add_argument(f"--{name}", type=int, required=True)
    fleet.add_argument("--watch", action="store_true")
    fleet.add_argument("--recover-terminated", action="store_true")
    fleet.add_argument("--launch-cooldown-seconds", type=int, default=180)
    fleet.add_argument("--accounts-per-host", type=int, default=0)
    fleet.add_argument("--streams-per-host", type=int, default=0)
    args = parser.parse_args()
    settings = CanarySettings.from_env()
    if not settings:
        parser.error("Configure an explicit managed trading mode first")
    if args.command == "fleet":
        asyncio.run(control_fleet(args, settings))
    elif args.command == "inspect":
        print(json.dumps(asyncio.run(inspect_account(args, settings))))
    elif args.command == "rotate-key":
        import sys

        if not sys.stdin.isatty():
            parser.error("Enter new credentials in an interactive terminal")
        api_key = getpass("New API key: ").strip()
        api_secret = getpass("New API secret: ").strip()
        passphrase = getpass("New passphrase (if applicable): ").strip()
        if passphrase:
            api_secret = json.dumps({"secret": api_secret, "password": passphrase})
        try:
            print(
                json.dumps(asyncio.run(rotate_key(args, settings, api_key, api_secret)))
            )
        except Exception as exc:
            # Database and SDK failures may contain parameters or signed request details.
            parser.exit(1, f"Key rotation failed ({type(exc).__name__}).\n")
    else:
        print(json.dumps(asyncio.run(change_owner(args, settings))))


if __name__ == "__main__":
    main()
