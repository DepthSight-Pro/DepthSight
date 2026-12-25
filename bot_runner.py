# bot_runner.py
# ruff: noqa: E402
import faulthandler

faulthandler.enable()
import asyncio
import platform

if platform.system() == "Windows":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    print("INFO: Applied WindowsSelectorEventLoopPolicy for aiodns compatibility.")

from dotenv import load_dotenv
from pathlib import Path

env_path = Path(".") / ".env"
load_dotenv(dotenv_path=env_path)
import os
import logging
import signal
import json
import socket
import time
import aiohttp
from aiohttp import ThreadedResolver
import multiprocessing
from typing import Any, Dict, Optional

# --- Local Imports ---
from bot_module import config
from bot_module.logger_setup import setup_global_logging
from bot_module.data_consumer import DataConsumer
from bot_module.db_session import owned_session
from bot_module.exchanges import create_exchange_executor
from bot_module.exchanges.native.runtime import (
    native_mainnet_hub_enabled,
    native_mainnet_hub_key_allowed,
    NATIVE_MAINNET_VENUES,
    native_testnet_hub_admin,
    native_testnet_hub_key_allowed,
)
from bot_module.risk_manager import RiskManager
from bot_module.controller import TradingController
from bot_module.telegram_notifier import TelegramNotifier
from bot_module.compass_strategy import CompassStrategy
from bot_module.strategy import STRATEGIES

# Register CompassStrategy manually to avoid circular imports in strategy.py
STRATEGIES["CompassStrategy"] = CompassStrategy

# --- API Imports for Multi-User Setup ---
from api.database import get_db, session_scope
from bot_module.redis_handler import user_id_context, publish_command_ack
from api import crud, models, security
from api.plans import plans_config
from api.push_sender import send_push_notification
from api.redis_client import get_redis_client
from api.fleet_capacity import (
    FLEET_KEY_TTL_SECONDS,
    FLEET_RESOURCE_KEY_PREFIX,
    fleet_controller_key,
    fleet_strategy_key,
)
from bot_module.runtime_dependencies import configure_runtime_dependencies

from bot_module.paper_executor import PaperTradingExecutor
from bot_module.trading_runtime import trading_runtime_scope
from bot_module import trading_idle
from bot_module.trading_ownership import (
    BinanceCheckpointExchange,
    BinanceTestnetExchange,
    CanarySettings,
    OwnedExecutor,
    TradingOwnership,
    managed_cex_evidence,
    refresh_canary_accounts,
)

configure_runtime_dependencies(
    crud_module=crud,
    get_db_factory=get_db,
    push_sender=send_push_notification,
)

# --- Logging Setup ---
setup_global_logging("bot_runner.log")
from bot_module.logger_setup import setup_bot_logging

setup_bot_logging()
logger = logging.getLogger("bot_module.runner")

import threading

user_controllers: Dict[int, Dict[int, TradingController]] = {}
# Async generators backing each controller's dedicated DB session. They must stay
# referenced for the process lifetime, otherwise the session is closed while the
# controller is still using it. See the note at the bootstrap loop in run_bot().
_controller_session_gens: Dict[tuple, Any] = {}
_lifecycle_lock = asyncio.Lock()
# Only identifiers are retained for dormant accounts.
_dormant_keys: Dict[tuple, float] = {}
_idle_since: Dict[tuple, float] = {}
shutdown_event = threading.Event()
telegram_notifier: Optional[TelegramNotifier] = None


def _count_active_controllers() -> int:
    """Bot controllers, i.e. one per (user x API key) pair.

    Controllers are created at bootstrap for every key the bot finds, whether
    or not a strategy is running on them, and they are what holds the ~45 MB
    of RAM each. This is the capacity number to watch - NOT the strategy count.
    """
    return sum(len(controllers) for controllers in user_controllers.values())


def _count_running_strategy_instances() -> int:
    """Running strategy instances across all controllers on this shard.

    A controller can host several strategies (free plan allows 5 live ones per
    exchange per user), so this grows without creating a new controller. It is
    the unit a strategy start adds to, which makes it the unit the global
    admission cap gates.
    """
    total = 0
    for controllers in user_controllers.values():
        for controller in controllers.values():
            instances = getattr(controller, "running_strategy_instances", None)
            if instances:
                total += len(instances)
    return total


def _coerce_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _plan_allows_live_trading(plan_name: Optional[str]) -> bool:
    if not plan_name:
        return False

    plan_config = plans_config.get_plan(plan_name)
    permissions = set(plan_config.get("permissions", []))
    limits = plan_config.get("limits", {})

    has_live_permission = "allow_real_trading" in permissions
    has_live_limit = bool(limits.get("allow_real_trading", has_live_permission))

    if has_live_permission != has_live_limit:
        logger.warning(
            "Plan '%s' has inconsistent live-trading flags (permission=%s, limit=%s). "
            "Live controller startup will remain disabled until the config is aligned.",
            plan_name,
            has_live_permission,
            has_live_limit,
        )

    return has_live_permission and has_live_limit


def _user_is_live_eligible(user: models.User) -> bool:
    plan = getattr(user, "plan", None)
    if plan:
        plan_config = plans_config.get_plan(plan)
        limits = plan_config.get("limits", {})
        if (
            limits.get("allow_free_bybit_trading", False)
            or limits.get("allow_free_weex_trading", False)
            or limits.get("allow_free_okx_trading", False)
            or limits.get("allow_free_bitget_trading", False)
        ):
            return True
    return _plan_allows_live_trading(plan)


def _api_key_belongs_to_shard(
    api_key_id: Optional[int], shard_id: int, num_workers: int
) -> bool:
    if num_workers <= 1:
        return True

    normalized_api_key_id = _coerce_int(api_key_id)
    if normalized_api_key_id is None:
        return False

    return normalized_api_key_id % num_workers == shard_id


async def _get_sharded_active_api_keys_for_user(
    user, db, shard_id: int, num_workers: int
):
    normal_eligible = _user_is_live_eligible(user)
    if not normal_eligible and not native_testnet_hub_admin(user):
        return []

    active_keys = await crud.get_active_api_keys_for_user(db, user.id)
    native_keys = [
        key for key in active_keys if native_testnet_hub_key_allowed(user, key)
    ]
    if not normal_eligible:
        active_keys = []

    plan_name = getattr(user, "plan", None)
    if plan_name:
        plan_config = plans_config.get_plan(plan_name)
        limits = plan_config.get("limits", {})
        if "allow_real_trading" not in plan_config.get("permissions", []):
            allow_bybit = limits.get("allow_free_bybit_trading", False)
            allow_weex = limits.get("allow_free_weex_trading", False)
            allow_okx = limits.get("allow_free_okx_trading", False)
            allow_bitget = limits.get("allow_free_bitget_trading", False)
            if allow_bybit or allow_weex or allow_okx or allow_bitget:
                active_keys = [
                    k
                    for k in active_keys
                    if (
                        allow_bybit
                        and (
                            k.exchange.lower() == "bybit"
                            or k.exchange.lower().startswith("bybit")
                        )
                    )
                    or (allow_weex and k.exchange.lower().startswith("weex"))
                    or (allow_okx and k.exchange.lower().startswith("okx"))
                    or (allow_bitget and k.exchange.lower().startswith("bitget"))
                ]

    eligible_keys = {key.id: key for key in (*active_keys, *native_keys)}
    return [
        api_key_obj
        for api_key_obj in eligible_keys.values()
        if _api_key_belongs_to_shard(api_key_obj.id, shard_id, num_workers)
        and (
            api_key_obj.exchange not in NATIVE_MAINNET_VENUES
            or (
                native_mainnet_hub_key_allowed(api_key_obj)
                and _plan_allows_live_trading(user.plan)
            )
        )
    ]


async def _clear_strategy_runtime_state(
    redis_client, user_id: int, api_key_id: int
) -> None:
    if redis_client is None:
        return

    strategies_key = f"{config.REDIS_STATE_KEY_STRATEGIES}:{user_id}:{api_key_id}"
    notification_channel = f"depthsight:events:strategies:{user_id}"
    notification_payload = json.dumps({"user_id": user_id})

    try:
        await redis_client.set(strategies_key, "[]")
        await redis_client.publish(notification_channel, notification_payload)
    except Exception as exc:
        logger.error(
            "Failed to clear strategy runtime state for user_id=%s api_key_id=%s: %s",
            user_id,
            api_key_id,
            exc,
            exc_info=True,
        )


# --- Signal Handler ---
def handle_signal(signum, frame):
    logger.warning(f"Received signal {signum}. Initiating shutdown...")
    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            loop.call_soon_threadsafe(shutdown_event.set)
        else:
            logger.warning("Event loop not running, cannot set shutdown event.")
    except RuntimeError:
        logger.warning("No running event loop found in signal handler.")


# --- Main Bot Runner Function ---
_managed_runtime_scope = None


async def run_bot(shard_id: int = 0, num_workers: int = 1):
    from bot_module.exchanges.native.runtime import native_testnet_hub_enabled

    global _managed_runtime_scope
    settings = CanarySettings.from_env()
    native_hub = native_testnet_hub_enabled()
    mainnet_native_hub = native_mainnet_hub_enabled()
    lock = (
        os.getenv("HUB_TRADING_RUNTIME_LOCK")
        if settings or native_hub or mainnet_native_hub
        else None
    )
    if mainnet_native_hub and (not lock or num_workers != 1):
        raise ValueError(
            "DEX Mainnet trading requires the Hub's single-worker runtime lock"
        )
    if native_hub and (not lock or num_workers != 1):
        raise ValueError(
            "DEX Testnet trading requires the Hub's single-worker runtime lock"
        )
    if settings and settings.mode == "cex-testnet" and (not lock or num_workers != 1):
        raise ValueError("CEX Demo trading requires a single-worker runtime lock")
    with trading_runtime_scope(lock, settings.worker if settings else "hub") as scope:
        _managed_runtime_scope = scope
        try:
            await _run_bot(shard_id, num_workers)
        finally:
            _managed_runtime_scope = None


async def _run_bot(shard_id: int, num_workers: int):
    global user_controllers, telegram_notifier
    session = None
    redis_client = None
    command_listener_task = None

    try:
        canary = CanarySettings.from_env()
        if canary and num_workers != 1:
            raise ValueError("The trading canary runs one process per worker")
        logger.info("Starting multi-user bot initialization...")

        # 1. Initialize shared components (Telegram, aiohttp Session)
        # TelegramNotifier is always created if we have a bot token.
        # This allows test messages to be sent even if global notifications are disabled.
        # The queue processor (for automatic notifications) is only started if TELEGRAM_NOTIFICATIONS_ENABLED is True.
        if (
            config.TELEGRAM_BOT_TOKEN
            and "YOUR_TELEGRAM_BOT_TOKEN" not in config.TELEGRAM_BOT_TOKEN
        ):
            try:
                telegram_notifier = TelegramNotifier(
                    bot_token=config.TELEGRAM_BOT_TOKEN,
                    chat_id=config.TELEGRAM_CHAT_ID
                    if config.TELEGRAM_CHAT_ID
                    and "YOUR_TELEGRAM_CHAT_ID" not in config.TELEGRAM_CHAT_ID
                    else "",
                    loop=asyncio.get_running_loop(),
                )
                # Only start the message queue processor if global notifications are enabled
                if config.TELEGRAM_NOTIFICATIONS_ENABLED:
                    await telegram_notifier.start()
                    logger.info(
                        "Shared TelegramNotifier initialized and queue processor started."
                    )
                else:
                    logger.info(
                        "Shared TelegramNotifier initialized (test messages only, queue processor not started because TELEGRAM_NOTIFICATIONS_ENABLED=False)."
                    )
            except Exception as e_tg_init:
                logger.error(
                    f"Failed to initialize TelegramNotifier: {e_tg_init}", exc_info=True
                )
                telegram_notifier = None
        else:
            logger.info(
                "Telegram bot token not configured. TelegramNotifier will not be available."
            )

        logger.info("Creating shared aiohttp session...")
        timeout = aiohttp.ClientTimeout(total=config.API_REQUEST_TIMEOUT_SECONDS * 2)
        resolver = ThreadedResolver()
        connector = aiohttp.TCPConnector(
            # DNS cache on: 1000 bots resolving api.bitget.com etc. on every
            # reconnect storm hammers the resolver and adds latency to every
            # REST call. limit_per_host stays low on purpose - it is a
            # client-side throttle protecting the exchanges (see B4).
            resolver=resolver,
            limit_per_host=20,
            use_dns_cache=True,
        )
        session = aiohttp.ClientSession(timeout=timeout, connector=connector)
        logger.info("Shared aiohttp session created.")

        # 2. Initialize Redis Client
        logger.info("Initializing Redis client...")
        redis_client = await get_redis_client()
        logger.info("Redis client initialized.")

        # 2.5 Initialize Telegram bot handlers and polling if enabled
        # Only start polling on shard 0 to avoid 409 Conflict from multiple workers
        if (
            telegram_notifier
            and config.TELEGRAM_NOTIFICATIONS_ENABLED
            and shard_id == 0
            and (not canary or canary.worker == "hub")
        ):
            telegram_notifier.setup_handlers(get_db, redis_client)
            await telegram_notifier.start_polling()
            logger.info("Telegram Bot handlers registered and polling started.")
        elif telegram_notifier and config.TELEGRAM_NOTIFICATIONS_ENABLED:
            logger.info(
                "Telegram polling skipped on shard %s (only shard 0 polls).",
                shard_id,
            )

        # 3. Connect to DB and initialize controllers for each user
        logger.info("Connecting to the database to set up user controllers...")
        # This session is for the BOOTSTRAP loop only (listing users, reading their
        # keys). It must never be handed to a long-lived component: every
        # controller of the shard used to share it, so concurrent paper-wallet
        # creation and risk/state writes collided on one session and raised
        # "InvalidRequestError: Session is already flushing" - which the paper
        # executor swallowed, turning every balance read into $0.00 and getting
        # all signals rejected with ZERO_BALANCE. Each controller now gets its own
        # session below. See _controller_session().
        bootstrap_db_gen = get_db()
        bootstrap_db = await anext(bootstrap_db_gen)

        users = await crud.get_users(bootstrap_db, limit=None)
        controllers_to_initialize = []
        eligible_live_users = 0

        for user in users:
            if not (_user_is_live_eligible(user) or native_testnet_hub_admin(user)):
                continue

            eligible_live_users += 1
            my_keys = await _get_sharded_active_api_keys_for_user(
                user, bootstrap_db, shard_id, num_workers
            )
            controllers_to_initialize.extend((user, key) for key in my_keys)

        logger.info(
            "[Shard %s/%s] Initializing %s live controllers across %s live-eligible users "
            "(out of %s total users).",
            shard_id,
            num_workers,
            len(controllers_to_initialize),
            eligible_live_users,
            len(users),
        )

        for user, api_key_obj in controllers_to_initialize:
            if _lazy_controllers_enabled() and await _may_sleep(
                user, api_key_obj, session, redis_client
            ):
                _dormant_keys[(user.id, api_key_obj.id)] = time.monotonic()
                continue
            await _init_controller_with_own_session(
                user,
                api_key_obj,
                session,
                redis_client,
                telegram_notifier,
            )

        # Release the bootstrap pin (same mechanism as the per-controller pin
        # above: bootstrap reads checked out a connection this session never
        # returns until commit). Reads only, so committing is pure release.
        try:
            await bootstrap_db.commit()
        except Exception as e_commit:
            logger.warning(f"Bootstrap session release commit failed: {e_commit}")

        # 4. Start the command listener and wait for shutdown
        logger.info(
            "Bot runner initialized with %s active controllers across %s users on shard %s.",
            _count_active_controllers(),
            len(user_controllers),
            shard_id,
        )

        # The command listener, not the runner/controller registry, owns its session.
        command_listener_task = asyncio.create_task(
            _run_command_listener_with_own_session(
                session,
                redis_client,
                telegram_notifier,
                shard_id,
                num_workers,
            ),
            name=f"BotRunnerCommandListener_S{shard_id}",
        )

        logger.info("Command listener started. Waiting for shutdown signal...")
        canary_refresh = None
        if canary:

            async def attach(user, key):
                if _user_is_live_eligible(user):
                    await _init_controller_with_own_session(
                        user, key, session, redis_client, telegram_notifier
                    )

            canary_refresh = asyncio.create_task(
                refresh_canary_accounts(canary, user_controllers, attach),
                name="TradingCanaryOwnership",
            )
        telemetry_task = asyncio.create_task(
            _pool_telemetry_loop(shard_id, redis_client),
            name=f"BotRunnerPoolTelemetry_S{shard_id}",
        )
        idle_task = None
        if _lazy_controllers_enabled():
            idle_task = asyncio.create_task(
                _idle_controller_loop(session, redis_client, telegram_notifier),
                name="TradingControllerIdleReaper",
            )
        logger.info(
            "Trading idle policy enabled=%s dormant=%s",
            bool(idle_task),
            len(_dormant_keys),
        )
        while not shutdown_event.is_set():
            await asyncio.sleep(1)
        logger.info("Shutdown event received.")

        # Clean up the command listener
        command_listener_task.cancel()
        telemetry_task.cancel()
        if idle_task:
            idle_task.cancel()
            await asyncio.gather(idle_task, return_exceptions=True)
        if canary_refresh:
            canary_refresh.cancel()
            await asyncio.gather(canary_refresh, return_exceptions=True)
        try:
            await command_listener_task
        except asyncio.CancelledError:
            logger.info("Command listener task cancelled.")
        try:
            await telemetry_task
        except asyncio.CancelledError:
            logger.info("Pool telemetry task cancelled.")
        await _drain_managed_controllers(user_controllers)

    except Exception as e:
        logger.critical(
            f"Critical unhandled exception in bot_runner: {e}", exc_info=True
        )
        if telegram_notifier:
            await telegram_notifier.bot_error(
                error_description=f"CRITICAL ERROR in bot_runner main: {e}",
                module_function="run_bot",
                action_taken="Bot is shutting down.",
            )
    finally:
        if command_listener_task is not None and not command_listener_task.done():
            command_listener_task.cancel()
            await asyncio.gather(command_listener_task, return_exceptions=True)
        if redis_client:
            await redis_client.close()
            logger.info("Redis client closed.")

        # Release the per-controller DB sessions. Without this the pool would be
        # drained one connection per controller on every restart, and the shard
        # would eventually fail to reach the database at all.
        closed = 0
        for gen in list(_controller_session_gens.values()):
            try:
                await gen.aclose()
                closed += 1
            except Exception as e_close:
                logger.warning(f"Error closing controller DB session: {e_close}")
        _controller_session_gens.clear()
        _dormant_keys.clear()
        _idle_since.clear()
        if closed:
            logger.info(f"Closed {closed} controller DB session(s).")

        try:
            await bootstrap_db_gen.aclose()
        except Exception:
            pass


async def _initialize_user_controllers(
    user,
    db,
    session,
    redis_client,
    telegram_notifier_instance,
    shard_id: int = 0,
    num_workers: int = 1,
):
    """
    Initializes TradingControllers for all active API keys of a single user
    that belong to the current shard.
    """
    db.expire_all()
    if not (_user_is_live_eligible(user) or native_testnet_hub_admin(user)):
        logger.info(
            "Skipping live controller initialization for user %s (ID: %s) because plan '%s' does not allow live trading.",
            user.username,
            user.id,
            user.plan,
        )
        return

    active_keys = await _get_sharded_active_api_keys_for_user(
        user, db, shard_id, num_workers
    )

    if not active_keys:
        logger.debug(
            "User %s (ID: %s) has no active API keys assigned to shard %s/%s.",
            user.username,
            user.id,
            shard_id,
            num_workers,
        )
        return

    for api_key_obj in active_keys:
        if _lazy_controllers_enabled() and await _may_sleep(
            user, api_key_obj, session, redis_client
        ):
            _dormant_keys[(user.id, api_key_obj.id)] = time.monotonic()
            continue
        await _init_controller_with_own_session(
            user, api_key_obj, session, redis_client, telegram_notifier_instance
        )


async def _drain_managed_controllers(controllers):
    async def drain(controller):
        managed = getattr(controller, "trading_canary", None)
        if managed is None:
            return
        owner, exchange = managed
        complete = False
        try:
            await owner.reconcile_pending(exchange)
            complete = await owner.drain(
                exchange,
                controller._capture_runtime_state if owner.account_scope else None,
                require_flat=not owner.account_scope,
            )
        except Exception:
            logger.exception(
                "Managed drain could not be confirmed for key %s", owner.key_id
            )
        finally:
            await controller.stop()
        if complete:
            await owner.finish_handoff()
        else:
            logger.error(
                "Managed key %s needs fenced recovery after shutdown", owner.key_id
            )

    results = await asyncio.gather(
        *(
            drain(controller)
            for accounts in controllers.values()
            for controller in accounts.values()
        ),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, Exception):
            logger.error(
                "Managed shutdown could not release ownership", exc_info=result
            )


async def _init_controller_with_own_session(
    user, api_key_obj, session, redis_client, telegram_notifier_instance
):
    """Give this controller its own DB session, then initialize it.

    Centralised so every entry point (startup loop, per-user init, and the
    dynamic path that reacts to ACTIVATE_API_KEY) gets an isolated session.
    Sharing one session across a shard's controllers caused concurrent writes to
    collide ("Session is already flushing"), which silently zeroed paper balances
    and rejected every signal.
    """
    canary = CanarySettings.from_env()
    if canary and canary.worker != "hub" and not canary.allows(api_key_obj):
        return False
    identity = (user.id, api_key_obj.id)
    if api_key_obj.id in user_controllers.get(user.id, {}):
        return True
    controller_db_gen = get_db()
    result = False
    try:
        controller_db = await anext(controller_db_gen)
        result = await _initialize_controller_for_key(
            user,
            api_key_obj,
            controller_db,
            session,
            redis_client,
            telegram_notifier_instance,
        )
        if result:
            _controller_session_gens[identity] = controller_db_gen
            _dormant_keys.pop(identity, None)
        return result
    finally:
        if not result:
            await controller_db_gen.aclose()


def _lazy_controllers_enabled():
    # Managed deployments retain their existing fenced lifecycle.
    return config.LAZY_TRADING_CONTROLLERS and CanarySettings.from_env() is None


async def _may_sleep(user, key, session, redis):
    try:
        if user is None or key is None:
            return False
        async with session_scope() as db:
            if await trading_idle.durable_obligations(db, redis, user.id, key.id):
                return False
        if not await trading_idle.exchange_flat(key, session):
            return False
        async with session_scope() as db:
            return not await trading_idle.durable_obligations(
                db, redis, user.id, key.id
            )
    except Exception as exc:
        logger.warning("Idle controller evidence unavailable (%s)", type(exc).__name__)
        return False


def _controller_is_idle(controller):
    return not (
        controller._active_positions
        or controller.running_strategy_instances
        or controller._closing_managed_symbols
        or any(
            getattr(executor, "_open_orders", None)
            for executor in controller.executors.values()
        )
        or getattr(controller, "_runner_start_in_progress", False)
        or hasattr(controller, "trading_canary")
    )


async def _detach_controller(user_id, key_id, controller):
    await controller.stop()
    user_controllers[user_id].pop(key_id)
    if not user_controllers[user_id]:
        user_controllers.pop(user_id)
    generator = _controller_session_gens.pop((user_id, key_id), None)
    if generator is not None:
        await generator.aclose()


async def _idle_controller_loop(session, redis, notifier):
    interval = config.TRADING_CONTROLLER_IDLE_SECONDS
    while True:
        await asyncio.sleep(min(interval, 30))
        now = time.monotonic()
        # One read-only probe at a time on the shard. Never hold the lifecycle
        # lock across network I/O, so unrelated strategy starts can proceed.
        candidates = list(_dormant_keys)
        for user_id, controllers in list(user_controllers.items()):
            for key_id, controller in list(controllers.items()):
                identity = (user_id, key_id)
                if not _controller_is_idle(controller):
                    _idle_since.pop(identity, None)
                elif now - _idle_since.setdefault(identity, now) >= interval:
                    candidates.append(identity)
        for user_id, key_id in candidates:
            identity = (user_id, key_id)
            dormant_at = _dormant_keys.get(identity)
            if dormant_at is not None and now - dormant_at < interval:
                continue
            controller = user_controllers.get(user_id, {}).get(key_id)
            try:
                async with session_scope() as db:
                    user = await db.get(models.User, user_id)
                    key = await crud.get_api_key_by_id(db, user_id, key_id)
                if not user or not key or not key.is_active:
                    _dormant_keys.pop(identity, None)
                    _idle_since.pop(identity, None)
                    continue
                can_sleep = await _may_sleep(user, key, session, redis)
                async with _lifecycle_lock:
                    current = user_controllers.get(user_id, {}).get(key_id)
                    if controller is not current:
                        continue
                    if controller is None:
                        if can_sleep:
                            _dormant_keys[identity] = now
                        elif _user_is_live_eligible(
                            user
                        ) or native_testnet_hub_key_allowed(user, key):
                            await _init_controller_with_own_session(
                                user, key, session, redis, notifier
                            )
                    elif can_sleep and _controller_is_idle(controller):
                        async with session_scope() as db:
                            if await trading_idle.durable_obligations(
                                db, redis, user_id, key_id
                            ):
                                continue
                        if _controller_is_idle(controller):
                            await _detach_controller(user_id, key_id, controller)
                            _dormant_keys[identity] = now
                            _idle_since.pop(identity, None)
                    else:
                        _idle_since[identity] = now
            except Exception as exc:
                logger.warning(
                    "Idle controller maintenance skipped (%s)", type(exc).__name__
                )


async def _key_execution_route(canary, user, key, db, redis):
    from api.models import TradingAccountOwner

    managed_mode = canary.mode_for_key(key) if canary else None
    enrolled = await db.get(TradingAccountOwner, key.id)
    if key.exchange.strip().lower() in NATIVE_MAINNET_VENUES:
        if (
            native_mainnet_hub_key_allowed(key)
            and _managed_runtime_scope is not None
            and key.is_active
            and key.status == "valid"
            and _plan_allows_live_trading(user.plan)
            and (canary is None or canary.worker == "hub" and canary.mode == "mainnet")
            and (enrolled is None or enrolled.worker == "hub")
        ):
            return "native-mainnet"
        return None
    if native_testnet_hub_key_allowed(user, key) and (
        canary is None
        or canary.worker == "hub"
        and canary.mode not in {"native-testnet", "cex-testnet"}
    ):
        return (
            "native-testnet" if enrolled is None or enrolled.worker == "hub" else None
        )
    if managed_mode:
        if enrolled is not None:
            return managed_mode
        if canary.worker != "hub":
            return None
        saved = await redis.get(
            f"depthsight:controller:runtime_state:{user.id}:{key.id}"
        )
        if saved:
            snapshot = json.loads(saved)
            if any(
                item.get("market_type") == "spot"
                for family in ("active_positions", "running_strategies")
                for item in (
                    snapshot.get(family, {}).values()
                    if family == "active_positions"
                    else snapshot.get(family, [])
                )
            ):
                if canary.mode == "cex-testnet":
                    return None
                logger.warning(
                    "Keeping key %s in ordinary execution for existing Spot activity",
                    key.id,
                )
                return "ordinary"
        return managed_mode
    if enrolled is not None:
        logger.error("Managed key %s requires an explicit fenced transfer", key.id)
        return None
    if canary and (
        canary.worker != "hub"
        or canary.mode in {"binance-testnet", "native-testnet", "cex-testnet"}
    ):
        return None
    if key.exchange.strip().lower().removesuffix("_testnet") in {"risex", "decibel"}:
        # Native credentials cannot silently fall through to the ordinary
        # non-owned/spot startup path.
        return None
    return "ordinary"


async def _prepare_native_key(user, key, db, session):
    from api.native_wallet_store import WalletStore
    from bot_module.exchanges.native.catalog import NativeVenueError, network_for
    from bot_module.exchanges.native.runtime import (
        native_testnet_hub_key_allowed,
        prepare_native_worker,
    )

    # The startup session is committed/closed long before a TP or SL sends.
    # Never let a worker callback retain SQLAlchemy objects from this session.
    user_id, key_id = user.id, key.id
    exchange, encrypted_key = key.exchange, key.encrypted_api_key
    network = network_for(exchange)
    if network.name == "testnet" and getattr(user, "role", None) != "admin":
        raise NativeVenueError(
            "Native testnet trading requires an administrator wallet binding"
        )
    if network.name == "mainnet" and not (
        native_mainnet_hub_key_allowed(key) and _plan_allows_live_trading(user.plan)
    ):
        raise NativeVenueError("Native Mainnet trading is not enabled for this key")
    row = await WalletStore(db).linked_worker(
        user_id, key_id, network, int(time.time())
    )
    if not row:
        raise NativeVenueError(
            f"Native {network.name} key has no verified scoped wallet binding"
        )
    projection = security.decrypt_data(encrypted_key)
    if projection != "native-wallet-pointer:" + row["id"]:
        raise NativeVenueError("Native key projection is inconsistent")

    async def unchanged(record):
        # Use a fresh session on the authoritative DB before any wire call.
        async with session_scope() as reader:
            if network.name == "mainnet":
                fresh_key = await crud.get_api_key_by_id(reader, user_id, key_id)
                if (
                    fresh_key is None
                    or not native_mainnet_hub_key_allowed(fresh_key)
                    or not fresh_key.is_active
                    or fresh_key.status != "valid"
                    or fresh_key.exchange != exchange
                    or fresh_key.encrypted_api_key != encrypted_key
                ):
                    return False
            fresh = await WalletStore(reader).linked_worker(
                user_id, key_id, network, int(time.time())
            )
        fields = (
            "id",
            "owner",
            "account",
            "delegate",
            "fee_units",
            "builder",
            "sealed_key",
            "expires_at",
        )
        return bool(fresh and all(fresh[f] == record[f] for f in fields))

    operator_reader = None
    if network.venue == "risex" and network.name == "mainnet":
        from api.native_wallet_operator import risex_mainnet_operator_reader

        reader = risex_mainnet_operator_reader(session)

        async def operator_reader(scope, operator):
            if (
                scope.network != network
                or (scope.owner_wallet, scope.account, scope.delegate)
                != (row["owner"], row["account"], row["delegate"])
                or not await unchanged(row)
            ):
                raise NativeVenueError("RISEx Mainnet OperatorHub wallet scope changed")
            return await reader.read_existing(scope, operator)
    elif network.venue == "risex":
        from api.native_wallet_operator_relay import OperatorRelay, relay_enabled
        from api.native_wallet_operator_store import OperatorAuditStore
        from bot_module.exchanges.native.risex_operator import OPERATOR

        # The usual managed Hub accepts the owner's already-confirmed on-chain
        # allowance, regardless of how it was granted. Enabling the Web relay
        # must not turn an existing exchange-issued grant into a local audit
        # requirement. Keep the strict audit reader on the isolated canary.
        canary = CanarySettings.from_env()
        hub_key = native_testnet_hub_key_allowed(user, key)
        ordinary_hub = hub_key and (
            canary is None
            or canary.worker == "hub"
            and canary.mode not in {"native-testnet", "cex-testnet"}
        )
        if relay_enabled() and not ordinary_hub:

            async def operator_reader(scope, operator):
                if (
                    operator != OPERATOR
                    or scope.network != network
                    or scope.account != row["account"]
                ):
                    raise NativeVenueError("RISEx OperatorHub reader scope mismatch")
                async with session_scope() as reader:
                    relay = OperatorRelay(
                        WalletStore(reader),
                        session,
                        uid=user_id,
                        audit=OperatorAuditStore(reader),
                    )
                    return await relay.current_for_canary(row["id"], "1")
        elif hub_key:
            from api.native_wallet_operator import risex_operator_reader
            from bot_module.exchanges.native.signing import evm_address

            reader = risex_operator_reader(session)

            async def operator_reader(scope, operator):
                observed = (scope.owner_wallet, scope.account, scope.delegate)
                bound = (row["owner"], row["account"], row["delegate"])
                if (
                    operator != OPERATOR
                    or scope.network != network
                    or tuple(map(evm_address, observed))
                    != tuple(map(evm_address, bound))
                ):
                    raise NativeVenueError("RISEx OperatorHub reader scope mismatch")
                if not await unchanged(row):
                    raise NativeVenueError(
                        "RISEx Testnet wallet binding changed before allowance verification"
                    )
                return await reader.read_existing(scope, operator)

    return await prepare_native_worker(
        row,
        exchange=exchange,
        user_id=user_id,
        key_id=key_id,
        session=session,
        decrypt=security.decrypt_data,
        verify_current=unchanged,
        operator_budget_reader=operator_reader,
    )


async def _initialize_controller_for_key(
    user, api_key_obj, db, session, redis_client, telegram_notifier_instance
):
    """
    Initializes a single TradingController for a specific API key of a user.
    """
    global user_controllers

    # Check if controller for this key already exists
    if user.id in user_controllers and api_key_obj.id in user_controllers[user.id]:
        logger.warning(
            f"Controller for user {user.username}, key {api_key_obj.name} (ID: {api_key_obj.id}) already exists. Skipping."
        )
        return False

    token = None
    ownership = None
    user_controller = None
    opened_executors = []
    started = False
    try:
        canary = CanarySettings.from_env()
        route = await _key_execution_route(canary, user, api_key_obj, db, redis_client)
        if route is None:
            return False
        managed_mode = None if route == "ordinary" else route
        # Set user context for logging (user_id is shared across all keys of this user)
        token = user_id_context.set(user.id)

        logger.info(
            f"--- Initializing controller for user: {user.username}, key: {api_key_obj.name} (ID: {api_key_obj.id}) ---"
        )

        if managed_mode not in {"native-testnet", "native-mainnet"}:
            decrypted_key = security.decrypt_data(api_key_obj.encrypted_api_key)
            decrypted_secret = security.decrypt_data(api_key_obj.encrypted_api_secret)

            if not decrypted_key or not decrypted_secret:
                logger.error(
                    f"Failed to decrypt API keys for user {user.username}, key {api_key_obj.name}. Skipping."
                )
                return False

        user_app_config = await crud.get_config(db, user_id=user.id)
        builder_fee_rate = None
        if user_app_config and user_app_config.exchange_settings:
            hyperliquid_settings = (
                user_app_config.exchange_settings.get("hyperliquid") or {}
            )
            builder_fee_rate = hyperliquid_settings.get("builder_fee_rate")

        if managed_mode == "binance-testnet" and not canary.open_testnet_handoff:
            ownership = TradingOwnership(
                user.id,
                api_key_obj.id,
                canary.worker,
                runtime_scope=_managed_runtime_scope,
            )
            if not await ownership.claim():
                return False

        exchange = None
        if managed_mode in {"native-testnet", "native-mainnet"}:
            live_executor, exchange = await _prepare_native_key(
                user, api_key_obj, db, session
            )
        else:
            demo_options = (
                {"bybit_demo": True} if managed_mode == "bybit-testnet" else {}
            )
            live_executor = create_exchange_executor(
                exchange=api_key_obj.exchange,
                api_key=decrypted_key,
                api_secret=decrypted_secret,
                session=session,
                market_type="futures_usdtm",
                builder_fee_rate=builder_fee_rate,
                **demo_options,
            )
        opened_executors.append(live_executor)
        if managed_mode:
            try:
                if ownership:
                    exchange = BinanceTestnetExchange(live_executor)
                    await ownership.start(exchange)
                else:
                    if canary and canary.open_testnet_handoff:
                        exchange = BinanceCheckpointExchange(
                            live_executor, sandbox=True
                        )
                        account_scope = f"binance:testnet:key:{api_key_obj.id}"
                    else:
                        if exchange is None:
                            exchange = managed_cex_evidence(live_executor, managed_mode)
                        account_scope = await exchange.account_scope()
                    ownership = TradingOwnership(
                        user.id,
                        api_key_obj.id,
                        canary.worker if canary else "hub",
                        account_scope=account_scope,
                        runtime_scope=_managed_runtime_scope,
                    )
                    if not await ownership.claim():
                        await live_executor.close()
                        return False
            except (Exception, asyncio.CancelledError):
                await live_executor.close()
                raise
            live_executor = OwnedExecutor(live_executor, ownership, exchange)
        market_executors = {"futures_usdtm": live_executor}
        if not managed_mode:
            market_executors["spot"] = create_exchange_executor(
                exchange=api_key_obj.exchange,
                api_key=decrypted_key,
                api_secret=decrypted_secret,
                session=session,
                market_type="spot",
                builder_fee_rate=builder_fee_rate,
            )

            opened_executors.append(market_executors["spot"])

        # Create DataConsumer, which will be shared within THIS controller (one per account)
        data_consumer = DataConsumer(
            loop=asyncio.get_running_loop(), executor=live_executor, event_queue=None
        )

        # Create PaperTradingExecutor. db_session_factory gives its read paths
        # short-lived sessions (never pins a pool connection); the long-lived
        # session stays for write paths that commit (and release) themselves.
        paper_executor = PaperTradingExecutor(
            user_id=user.id,
            db_session=db,
            data_consumer=data_consumer,
            redis_client=redis_client,
            db_session_factory=session_scope,
        )

        # Initialize equity tracking
        await paper_executor.initialize_equity_tracking()
        user_settings = user_app_config.model_dump() if user_app_config else {}
        if not user_settings:
            logger.warning(
                f"Could not load AppConfig for user {user.username}, using empty settings for RiskManager."
            )

        # RiskManager should be initialized with the live executor
        user_risk_manager = RiskManager(
            executor=live_executor,
            paper_executor=paper_executor,
            user_id=user.id,
            db_session=db,
            user_settings=user_settings,
            api_key_name=api_key_obj.name,
            db_session_factory=session_scope,
        )
        await user_risk_manager.initialize()

        if telegram_notifier_instance:
            user_risk_manager.telegram_notifier = telegram_notifier_instance
            user_risk_manager.loop_from_controller = asyncio.get_running_loop()

        user_controller = TradingController(
            loop=asyncio.get_running_loop(),
            data_consumer=data_consumer,
            live_executor=live_executor,
            paper_executor=paper_executor,
            risk_manager=user_risk_manager,
            user_id=user.id,
            api_key_id=api_key_obj.id,
            telegram_notifier=telegram_notifier_instance,
            market_executors=market_executors,
            api_key_name=api_key_obj.name,
        )

        user_controller._runner_routes_start = _lazy_controllers_enabled()
        if ownership and ownership.account_scope:
            user_controller.trading_checkpoint = ownership, exchange
        await user_controller.start()
        if ownership:
            user_controller.trading_canary = (ownership, exchange)

        if user.id not in user_controllers:
            user_controllers[user.id] = {}

        user_controllers[user.id][api_key_obj.id] = user_controller
        started = True
        logger.info(
            f"Controller for user '{user.username}', key '{api_key_obj.name}' started successfully."
        )
        # Release the bootstrap pin: the first read on this session checked out
        # a pool connection that reads never return (only commit/rollback/close
        # do). With ~1 pinned connection per controller the pool silently fills
        # as the fleet grows and dies at ~350 controllers. All bootstrap writes
        # already commit themselves, so this only releases the connection.
        try:
            await db.commit()
        except Exception as e_commit:
            logger.warning(
                f"Bootstrap session release commit failed for user {user.username}: {e_commit}"
            )
        return True

    except Exception as e_user_init:
        if ownership and ownership.generation is not None:
            try:
                from bot_module.exchanges.native.catalog import NativeReadUnavailable

                deferred = (
                    isinstance(e_user_init, NativeReadUnavailable)
                    and await ownership.defer_native_read_startup()
                )
                if deferred:
                    logger.warning(
                        "Native startup deferred until account reads recover; checkpoint retained."
                    )
                else:
                    await ownership.quarantine()
            except Exception:
                logger.error(
                    "Could not update managed account recovery state", exc_info=True
                )
        logger.error(
            f"Failed to initialize controller for user {user.username}, key {api_key_obj.name}: {api_key_obj.id}): {e_user_init}",
            exc_info=True,
        )
        # The session opened a transaction on its first read and only
        # commit/rollback/close gives the connection back. Without this every
        # failed init pins one server connection for the life of the process
        # (18 of them ate a third of the pooler on 2026-10-19).
        try:
            await db.rollback()
        except Exception as e_rollback:
            logger.debug(f"Rollback after failed controller init failed: {e_rollback}")
        return False
    finally:
        if not started:
            if user_controller and user_controller._running:
                try:
                    await user_controller.stop()
                except Exception:
                    logger.warning(
                        "Cleanup after controller startup failed", exc_info=True
                    )
            await asyncio.gather(
                *(executor.close() for executor in opened_executors),
                return_exceptions=True,
            )
        if token:
            user_id_context.reset(token)


async def _log_pool_telemetry_once(shard_id, redis_client=None) -> None:
    """Single pool/loop telemetry sample for fleet forensics.

    Names the pool holder class on the next load run instead of post-hoc log
    archaeology: checkedout rising with idle PG means client-side pinning;
    checkedout tracking task/controller counts means congestion. Import of the
    engine is deferred so module import never touches the database.

    Also publishes the live controller count to Redis (fleet gauge): it is the
    number behind the admin dashboard gauge and the global admission cap, and
    the bot process is the only place that knows it. Redis client is optional
    so telemetry keeps working in tests and degraded environments.
    """
    from api.database import engine as _telemetry_engine

    pool = _telemetry_engine.pool
    try:
        import resource as _resource

        rss_mb = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss / 1024
        rss_str = f"{rss_mb:.0f}MB"
    except Exception:
        rss_str = "n/a"
    try:
        import collections as _collections

        _task_names = _collections.Counter(t.get_name() for t in asyncio.all_tasks())
        _n_tasks = sum(_task_names.values())
        _tasks_top = ",".join(
            f"{_name}:{_cnt}" for _name, _cnt in _task_names.most_common(5)
        )
    except Exception:
        _n_tasks = -1
        _tasks_top = "n/a"
    logger.info(
        "[PoolTelemetry] shard=%s pool checkedout=%s checkedin=%s overflow=%s "
        "size=%s tasks=%s tasks_top=%s controllers=%s strategies=%s rss=%s",
        shard_id,
        pool.checkedout(),
        pool.checkedin(),
        pool.overflow(),
        pool.size(),
        _n_tasks,
        _tasks_top,
        _count_active_controllers(),
        _count_running_strategy_instances(),
        rss_str,
    )
    telemetry_path = os.environ.get("POOL_TELEMETRY_PATH", "")
    if telemetry_path:
        try:
            import datetime as _datetime

            with open(telemetry_path, "a", encoding="utf-8") as _tf:
                _tf.write(
                    f"{_datetime.datetime.now(_datetime.timezone.utc).isoformat()},"
                    f"{shard_id},{pool.checkedout()},{pool.checkedin()},"
                    f"{pool.overflow()},{pool.size()},{_n_tasks},"
                    f"{_count_active_controllers()},{rss_str}\n"
                )
        except Exception as e_tlm:
            logger.debug(f"[PoolTelemetry] file append failed: {e_tlm}")

    if redis_client is not None:
        canary = CanarySettings.from_env()
        gauge_shard = f"{canary.worker}:{shard_id}" if canary else shard_id
        try:
            await redis_client.set(
                fleet_strategy_key(gauge_shard),
                _count_running_strategy_instances(),
                ex=FLEET_KEY_TTL_SECONDS,
            )
            await redis_client.set(
                fleet_controller_key(gauge_shard),
                _count_active_controllers(),
                ex=FLEET_KEY_TTL_SECONDS,
            )
        except Exception as e_fleet:
            # Never let telemetry break trading (same rule as the CSV append).
            logger.debug(f"[PoolTelemetry] fleet gauge publish failed: {e_fleet}")

        if os.getenv("HUB_TRADING_TELEMETRY", "false").lower() == "true":
            try:
                import psutil
                from bot_module.private_stream_registry import running_stream_count

                host = socket.gethostname()
                if canary:
                    host = canary.worker
                memory = psutil.virtual_memory()
                sample = {
                    "worker": host,
                    "shard": shard_id,
                    "timestamp": time.time(),
                    "strategy_instances": _count_running_strategy_instances(),
                    "trading_accounts": _count_active_controllers(),
                    "private_streams": running_stream_count(),
                    "dormant_accounts": len(_dormant_keys),
                    "background_tasks": len(asyncio.all_tasks()),
                    "screener_tasks": sum(
                        task.get_name()
                        in {"MainAppWSLoop", "DynamicSymbolSelectionLoop"}
                        for task in asyncio.all_tasks()
                    ),
                    "positions_under_management": sum(
                        position.mode == "live"
                        and position.status in {"PENDING_ENTRY", "OPEN", "CLOSING"}
                        for accounts in user_controllers.values()
                        for controller in accounts.values()
                        for position in controller._active_positions.values()
                    ),
                    "host_cpu_percent": psutil.cpu_percent(interval=None),
                    "host_memory_total_bytes": memory.total,
                    "host_memory_available_bytes": memory.available,
                    "worker_rss_bytes": psutil.Process().memory_info().rss,
                }
                if canary and (scope := canary.fleet_scope()):
                    sample["mainnet_fleet_scope"] = scope
                await redis_client.set(
                    f"{FLEET_RESOURCE_KEY_PREFIX}{host}:{shard_id}",
                    json.dumps(sample),
                    ex=FLEET_KEY_TTL_SECONDS,
                )
            except Exception as exc:
                logger.debug(
                    "[PoolTelemetry] worker resource sample unavailable: %s", exc
                )


async def _pool_telemetry_loop(
    shard_id, redis_client=None, interval_seconds: float = 60.0
) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await _log_pool_telemetry_once(shard_id, redis_client)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[PoolTelemetry] sample failed: %s", e)


async def _existing_native_testnet_activation(
    controller, *, user_id, api_key_id, prepare_controller
):
    """An occupied controller slot is not proof of a ready native wallet."""
    if prepare_controller is not True:
        return None
    checkpoint = getattr(controller, "trading_checkpoint", None)
    if not checkpoint:
        return None
    owner, evidence = checkpoint
    network = getattr(evidence, "network", None)
    if getattr(network, "name", None) != "testnet" or getattr(
        network, "venue", None
    ) not in {"decibel", "risex"}:
        return None
    if owner.user_id != user_id or owner.key_id != api_key_id:
        return "native_testnet_worker_unavailable"
    try:
        async with owner.sessions.begin() as db:
            row = await owner.owner(db)
            if row is not None and row.state in {"quarantined", "recovery_needed"}:
                return "native_testnet_worker_quarantined"
            if row is None or not owner.matches(row) or row.state != "active":
                return "native_testnet_worker_unavailable"
    except Exception:
        logger.warning(
            "Unable to verify existing native Testnet worker %s",
            api_key_id,
            exc_info=True,
        )
        return "native_testnet_worker_unavailable"
    return None


async def _run_command_listener_with_own_session(
    session, redis_client, telegram_notifier_instance, shard_id, num_workers
):
    async with owned_session(get_db) as db:
        await _run_command_listener(
            db, session, redis_client, telegram_notifier_instance, shard_id, num_workers
        )


async def _run_command_listener(
    db, session, redis_client, telegram_notifier_instance, shard_id, num_workers
):
    """
    Listens for Redis commands to dynamically manage user controllers.
    Only acts on controllers assigned to this shard.
    """
    import json

    logger.info(
        f"Starting bot runner command listener on channel: '{config.REDIS_COMMAND_CHANNEL}'"
    )
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(config.REDIS_COMMAND_CHANNEL)

    while True:
        try:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=1.0
            )
            if message and message["type"] == "message":
                try:
                    command_data = json.loads(message["data"])
                    command_type = command_data.get("command")
                    payload = command_data.get("payload", {})

                    if command_type == "START_STRATEGY" and _lazy_controllers_enabled():
                        user_id = _coerce_int(payload.get("user_id"))
                        api_key_id = _coerce_int(payload.get("api_key_id"))
                        if not user_id or (
                            api_key_id
                            and not _api_key_belongs_to_shard(
                                api_key_id, shard_id, num_workers
                            )
                        ):
                            continue
                        async with _lifecycle_lock:
                            user = await db.get(
                                models.User, user_id, populate_existing=True
                            )
                            keys = []
                            if user:
                                keys = await _get_sharded_active_api_keys_for_user(
                                    user,
                                    db,
                                    shard_id,
                                    num_workers,
                                )
                            controllers = user_controllers.get(user_id, {})
                            selected = {key.id for key in keys} | controllers.keys()
                            if api_key_id:
                                selected &= {api_key_id}
                            applied = False
                            for key_id in sorted(selected):
                                controller = user_controllers.get(user_id, {}).get(
                                    key_id
                                )
                                if controller is None:
                                    key = next(key for key in keys if key.id == key_id)
                                    await _init_controller_with_own_session(
                                        user,
                                        key,
                                        session,
                                        redis_client,
                                        telegram_notifier_instance,
                                    )
                                    controller = user_controllers.get(user_id, {}).get(
                                        key_id
                                    )
                                if controller:
                                    context = user_id_context.set(user_id)
                                    try:
                                        applied = (
                                            bool(
                                                await controller._handle_start_strategy_command(
                                                    payload
                                                )
                                            )
                                            or applied
                                        )
                                    finally:
                                        user_id_context.reset(context)
                            await db.commit()
                        if selected or api_key_id:
                            await publish_command_ack(
                                redis_client,
                                command_data.get("command_id"),
                                status="ok" if applied else "error",
                                detail=None if applied else "start_strategy_failed",
                            )

                    elif command_type == "ACTIVATE_API_KEY":
                        user_id = _coerce_int(payload.get("user_id"))
                        api_key_id = _coerce_int(payload.get("api_key_id"))
                        # A2 fix: acknowledge the command so the API can tell
                        # "applied" apart from "silently dropped". A missing
                        # command_id means an old sender - apply without ack.
                        activate_command_id = command_data.get("command_id")
                        if user_id and api_key_id:
                            if not _api_key_belongs_to_shard(
                                api_key_id, shard_id, num_workers
                            ):
                                continue

                            logger.info(
                                "[Shard %s] Received ACTIVATE_API_KEY for user_id=%s, api_key_id=%s",
                                shard_id,
                                user_id,
                                api_key_id,
                            )

                            if (
                                user_id in user_controllers
                                and api_key_id in user_controllers[user_id]
                            ):
                                blocked = await _existing_native_testnet_activation(
                                    user_controllers[user_id][api_key_id],
                                    user_id=user_id,
                                    api_key_id=api_key_id,
                                    prepare_controller=payload.get(
                                        "prepare_controller"
                                    ),
                                )
                                if blocked:
                                    await publish_command_ack(
                                        redis_client,
                                        activate_command_id,
                                        status="error",
                                        detail=blocked,
                                    )
                                    continue
                                logger.info(
                                    f"Controller for user_id {user_id}, key_id {api_key_id} already exists. Ignoring."
                                )
                                await publish_command_ack(
                                    redis_client,
                                    activate_command_id,
                                    status="ok",
                                    detail="already_active",
                                )
                                continue

                            db.expire_all()
                            user = await crud.get_user_by_id(db, user_id=user_id)
                            api_key_obj = await crud.get_api_key_by_id(
                                db, user_id=user_id, key_id=api_key_id
                            )

                            if user and api_key_obj:
                                native_key = native_testnet_hub_key_allowed(
                                    user, api_key_obj
                                )
                                plan_config = plans_config.get_plan(user.plan)
                                limits = plan_config.get("limits", {})
                                if (
                                    not native_key
                                    and "allow_real_trading"
                                    not in plan_config.get("permissions", [])
                                ):
                                    allow_bybit = limits.get(
                                        "allow_free_bybit_trading", False
                                    )
                                    allow_weex = limits.get(
                                        "allow_free_weex_trading", False
                                    )
                                    allow_okx = limits.get(
                                        "allow_free_okx_trading", False
                                    )
                                    allow_bitget = limits.get(
                                        "allow_free_bitget_trading", False
                                    )
                                    if (
                                        allow_bybit
                                        or allow_weex
                                        or allow_okx
                                        or allow_bitget
                                    ):
                                        exch = api_key_obj.exchange.lower()
                                        keep = False
                                        if allow_bybit and (
                                            exch == "bybit" or exch.startswith("bybit")
                                        ):
                                            keep = True
                                        elif allow_weex and exch.startswith("weex"):
                                            keep = True
                                        elif allow_okx and exch.startswith("okx"):
                                            keep = True
                                        elif allow_bitget and exch.startswith("bitget"):
                                            keep = True

                                        if not keep:
                                            logger.warning(
                                                "[Shard %s] Ignoring ACTIVATE_API_KEY for user_id=%s, api_key_id=%s because plan '%s' only allows Bybit/WEEX/OKX/Bitget key live trading.",
                                                shard_id,
                                                user_id,
                                                api_key_id,
                                                user.plan,
                                            )
                                            await publish_command_ack(
                                                redis_client,
                                                activate_command_id,
                                                status="error",
                                                detail="plan_exchange_not_allowed",
                                            )
                                            continue

                                if not native_key and not _user_is_live_eligible(user):
                                    logger.warning(
                                        "[Shard %s] Ignoring ACTIVATE_API_KEY for user_id=%s, api_key_id=%s because plan '%s' does not allow live trading.",
                                        shard_id,
                                        user_id,
                                        api_key_id,
                                        user.plan,
                                    )
                                    await publish_command_ack(
                                        redis_client,
                                        activate_command_id,
                                        status="error",
                                        detail="plan_not_live_eligible",
                                    )
                                    continue

                                prepare_native = payload.get(
                                    "prepare_controller"
                                ) is True and api_key_obj.exchange in {
                                    "risex_testnet",
                                    "decibel_testnet",
                                    "risex",
                                    "decibel",
                                }
                                if _lazy_controllers_enabled() and not prepare_native:
                                    async with _lifecycle_lock:
                                        identity = (user_id, api_key_id)
                                        if api_key_id not in user_controllers.get(
                                            user_id, {}
                                        ):
                                            _dormant_keys.setdefault(identity, 0.0)
                                        success = True
                                else:
                                    success = await _init_controller_with_own_session(
                                        user,
                                        api_key_obj,
                                        session,
                                        redis_client,
                                        telegram_notifier_instance,
                                    )
                                if success:
                                    logger.info(
                                        f"Successfully activated controller for key {api_key_id}"
                                    )
                                    await publish_command_ack(
                                        redis_client,
                                        activate_command_id,
                                        status="ok",
                                    )
                                else:
                                    logger.error(
                                        f"Failed to activate controller for key {api_key_id}"
                                    )
                                    await publish_command_ack(
                                        redis_client,
                                        activate_command_id,
                                        status="error",
                                        detail="controller_init_failed",
                                    )
                            else:
                                logger.error(
                                    f"User {user_id} or Key {api_key_id} not found."
                                )
                                await publish_command_ack(
                                    redis_client,
                                    activate_command_id,
                                    status="error",
                                    detail="user_or_key_not_found",
                                )
                        else:
                            logger.error(f"Invalid ACTIVATE_API_KEY payload: {payload}")
                            await publish_command_ack(
                                redis_client,
                                command_data.get("command_id"),
                                status="error",
                                detail="invalid_payload",
                            )

                    elif command_type == "DEACTIVATE_API_KEY":
                        user_id = _coerce_int(payload.get("user_id"))
                        api_key_id = _coerce_int(payload.get("api_key_id"))
                        if user_id and api_key_id:
                            if not _api_key_belongs_to_shard(
                                api_key_id, shard_id, num_workers
                            ):
                                continue

                            logger.info(
                                "[Shard %s] Received DEACTIVATE_API_KEY for user_id=%s, api_key_id=%s",
                                shard_id,
                                user_id,
                                api_key_id,
                            )

                            if (
                                user_id in user_controllers
                                and api_key_id in user_controllers[user_id]
                            ):
                                controller = user_controllers[user_id][api_key_id]
                                if hasattr(controller, "trading_canary"):
                                    logger.info(
                                        "Managed key %s will detach after confirmed flat state",
                                        api_key_id,
                                    )
                                    continue
                                async with _lifecycle_lock:
                                    if controller is not user_controllers.get(
                                        user_id, {}
                                    ).get(api_key_id):
                                        continue
                                    if _lazy_controllers_enabled():
                                        if (
                                            not _controller_is_idle(controller)
                                            or not await _may_sleep(
                                                await db.get(models.User, user_id),
                                                await crud.get_api_key_by_id(
                                                    db, user_id, api_key_id
                                                ),
                                                session,
                                                redis_client,
                                            )
                                            or not _controller_is_idle(controller)
                                        ):
                                            logger.warning(
                                                "Retaining controller with unresolved obligations for key %s",
                                                api_key_id,
                                            )
                                            continue
                                    await _detach_controller(
                                        user_id, api_key_id, controller
                                    )
                            else:
                                logger.warning(
                                    f"Controller for key {api_key_id} not found. Nothing to deactivate."
                                )

                            await _clear_strategy_runtime_state(
                                redis_client, user_id, api_key_id
                            )
                        else:
                            logger.error(
                                f"Invalid DEACTIVATE_API_KEY payload: {payload}"
                            )

                    elif command_type == "INITIALIZE_USER_CONTROLLER":
                        # This command is broadcast to every shard. Each shard initializes only
                        # the API keys assigned to it for the specified user.
                        user_id = _coerce_int(payload.get("user_id"))
                        if user_id:
                            logger.info(
                                f"[Shard {shard_id}] Received INITIALIZE_USER_CONTROLLER for user_id: {user_id}"
                            )
                            db.expire_all()
                            user = await crud.get_user_by_id(db, user_id=user_id)
                            if user:
                                await _initialize_user_controllers(
                                    user,
                                    db,
                                    session,
                                    redis_client,
                                    telegram_notifier_instance,
                                    shard_id=shard_id,
                                    num_workers=num_workers,
                                )
                            else:
                                logger.error(
                                    f"User with ID {user_id} not found in database."
                                )
                        else:
                            logger.error(
                                f"Invalid INITIALIZE_USER_CONTROLLER payload: missing user_id. Payload: {payload}"
                            )

                    elif command_type == "TEST_NOTIFICATION":
                        # Handled centrally (not by per-user controllers) so the
                        # Telegram test works even when the user has no active
                        # trading controller. Only shard 0 acts to avoid
                        # duplicate sends in multi-process mode.
                        if shard_id != 0:
                            continue
                        test_chat_id = payload.get("chat_id")
                        test_user_id = _coerce_int(payload.get("user_id"))
                        if not test_chat_id:
                            logger.error(
                                f"Invalid TEST_NOTIFICATION payload: {payload}"
                            )
                        elif telegram_notifier_instance is None:
                            logger.warning(
                                "TEST_NOTIFICATION for user_id=%s ignored: TelegramNotifier not available.",
                                test_user_id,
                            )
                        else:
                            logger.info(
                                "Handling TEST_NOTIFICATION for user_id=%s, chat_id=%s",
                                test_user_id,
                                test_chat_id,
                            )

                            async def _send_test_notification(
                                _notifier=telegram_notifier_instance,
                                _chat_id=str(test_chat_id),
                                _user_id=test_user_id,
                            ):
                                try:
                                    await _notifier.send_test_message(chat_id=_chat_id)
                                    logger.info(
                                        "TEST_NOTIFICATION delivered to chat %s for user_id=%s",
                                        _chat_id,
                                        _user_id,
                                    )
                                except Exception as e_test:
                                    logger.error(
                                        "Failed to send TEST_NOTIFICATION to chat %s for user_id=%s: %s",
                                        _chat_id,
                                        _user_id,
                                        e_test,
                                        exc_info=True,
                                    )

                            asyncio.create_task(
                                _send_test_notification(),
                                name=f"TestNotify_{test_user_id}",
                            )

                    # Other commands are handled by individual controllers

                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse command message: {e}")
                except Exception as e:
                    logger.error(f"Error processing command: {e}", exc_info=True)
                finally:
                    # The listener session only reads, and a read opens a
                    # transaction that is never closed - pinning one server
                    # connection per worker for the whole run. Roll it back
                    # after every command so the connection goes back.
                    try:
                        await db.rollback()
                    except Exception as e_rel:
                        logger.debug(
                            f"Command listener session release failed: {e_rel}"
                        )

        except asyncio.CancelledError:
            logger.info("Bot runner command listener task cancelled.")
            break
        except Exception as e:
            logger.error(f"Error in bot runner command listener: {e}", exc_info=True)
            await asyncio.sleep(5)

    await pubsub.unsubscribe(config.REDIS_COMMAND_CHANNEL)
    logger.info("Bot runner command listener stopped.")


# --- Entry Point ---
# --- Worker Entry Point for Multiprocessing ---
def worker_main(shard_id, num_workers):
    """
    Entry point for a child process. Sets up its own event loop and runs the bot.
    """
    import platform as worker_platform

    if worker_platform.system() == "Windows":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    os.environ["BOT_SHARD_ID"] = str(shard_id)
    os.environ["BOT_SHARD_COUNT"] = str(num_workers)
    try:
        setup_global_logging("bot_runner.log")
        setup_bot_logging()
    except Exception as e_log:
        logger.warning(f"Worker {shard_id}: per-shard logging setup failed: {e_log}")

    try:
        import loadtest_live_balance_shim as _worker_shim

        _worker_shim.install()
    except Exception as e_shim:
        logger.warning(f"Worker {shard_id}: loadtest shim unavailable: {e_shim}")

    # We re-register signals in the child process
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    logger.info(f"Worker shard {shard_id}/{num_workers} started (PID: {os.getpid()})")
    try:
        asyncio.run(run_bot(shard_id, num_workers))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.critical(f"Worker {shard_id} died with error: {e}", exc_info=True)


# --- Entry Point ---
def _run_multi_process(num_workers: int) -> int:
    """Spawn N worker shards and supervise them. Returns exit code.

    0 = clean shutdown via signal. 1 = every worker terminated: idling as a
    healthy-looking master while doing nothing is worse than a loud failure
    (`docker ps` shows Exited(1) instead of a fake-healthy Up).
    """
    import time

    # Multi-process mode (Sharding)
    logger.info(
        f"Starting bot runner in MULTI-PROCESS mode with {num_workers} workers..."
    )
    processes = []

    # Set start method for cleaner multiprocessing behavior (especially on Windows)
    if platform.system() != "Windows":
        try:
            multiprocessing.set_start_method("spawn", force=True)
        except RuntimeError:
            pass

    for i in range(num_workers):
        p = multiprocessing.Process(
            target=worker_main, args=(i, num_workers), name=f"BotShard_{i}"
        )
        p.start()
        processes.append(p)
        logger.info(f"Spawned worker shard {i} (PID: {p.pid})")

    # Main process waits for signals or child process completion
    all_workers_dead = False
    try:
        # Use a simple loop to check on children and wait for signal
        while not shutdown_event.is_set():
            # Check if all processes are still alive
            alive_count = sum(1 for p in processes if p.is_alive())
            if alive_count < num_workers:
                logger.warning(
                    f"Some workers died! (Alive: {alive_count}/{num_workers})."
                )

            exited_count = sum(1 for p in processes if p.exitcode is not None)
            if exited_count >= num_workers:
                logger.critical(
                    f"All {num_workers} workers terminated "
                    f"(exit codes: {[p.exitcode for p in processes]}). "
                    "Shutting down instead of idling as a zombie master."
                )
                all_workers_dead = True
                break

            # Sleep a bit to not burn CPU in the master process
            time.sleep(2)

    except (KeyboardInterrupt, SystemExit):
        logger.info("Master process received shutdown. Terminating workers...")
    finally:
        for p in processes:
            if p.is_alive():
                # Send SIGTERM to children
                try:
                    os.kill(p.pid, signal.SIGTERM)
                except Exception:
                    p.terminate()

        # Wait for them to finish
        for p in processes:
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()

        logger.info("All worker shards stopped. Master process exiting.")

    return 1 if all_workers_dead else 0


if __name__ == "__main__":
    try:
        num_workers = int(getattr(config, "BOT_RUNNER_PROCESSES", 1))
    except (ValueError, TypeError):
        num_workers = 1

    if num_workers <= 1:
        # Standard single-process mode
        try:
            signal.signal(signal.SIGINT, handle_signal)
            signal.signal(signal.SIGTERM, handle_signal)
            logger.info("Starting bot runner in SINGLE-PROCESS mode...")
            asyncio.run(run_bot(shard_id=0, num_workers=1))
        except KeyboardInterrupt:
            logger.info("Runner execution interrupted.")
        except Exception as e_main_run:
            logger.critical(
                f"Critical error in single-process run: {e_main_run}", exc_info=True
            )
    else:
        raise SystemExit(_run_multi_process(num_workers))
