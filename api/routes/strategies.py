import asyncio
import logging
import copy
import json
import math
import time
import uuid
from typing import Annotated, Dict, List, Optional, Tuple, Literal
import redis.asyncio as redis
from fastapi import APIRouter, Depends, Header, HTTPException, status, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud, models, schemas, ai_assistant
from ..ai_workflows import schedule_ai_workflow
from ..auth import get_current_user
from ..database import get_db
from ..redis_client import get_redis_client
from ..dependencies import require_permission, is_strategy_kline_only
from ..gamification import grant_achievement

try:
    from bot_module import config as bot_config
except ImportError:

    class MockConfig:
        REDIS_STATE_KEY_STRATEGIES = "depthsight:state:strategies"
        REDIS_COMMAND_CHANNEL = "depthsight:commands"

    bot_config = MockConfig()
REDIS_COMMAND_CHANNEL = getattr(
    bot_config, "REDIS_COMMAND_CHANNEL", "depthsight:commands"
)

logger = logging.getLogger(__name__)

strategies_router = APIRouter(
    prefix="/api/v1/strategies",
    tags=["Strategies"],
    dependencies=[Depends(get_current_user)],
)


@strategies_router.get(
    "", response_model=schemas.ApiResponseData[List[schemas.StrategyInfo]]
)
async def list_strategies(
    redis_client: redis.Redis = Depends(get_redis_client),
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    mode: Literal["live", "paper"] = Query("live"),
    api_key_id: Optional[int] = Query(
        None, description="Filter by specific API key (subaccount)"
    ),
):
    """
    Fetches the list of running strategy instances for the current user from Redis,
    filtered by the selected trading mode ('live' or 'paper') and optionally by api_key_id.
    """
    logger.info(
        f"User '{current_user.username}' listing running '{mode}' strategies from Redis. api_key_id filter: {api_key_id}"
    )
    # Use user-specific key to isolate data between users
    # New structure: strategies:user_id:api_key_id
    base_strategies_key = f"{bot_config.REDIS_STATE_KEY_STRATEGIES}:{current_user.id}"

    strategies_data = []

    try:
        if api_key_id is not None:
            # Fetch for specific account
            specific_key = f"{base_strategies_key}:{api_key_id}"
            strategies_json = await redis_client.get(specific_key)
            if strategies_json:
                strategies_data.extend(json.loads(strategies_json))
        else:
            # Aggregation: Scan for all keys associated with this user
            pattern = f"{base_strategies_key}:*"
            keys = await redis_client.keys(pattern)
            if keys:
                values = await redis_client.mget(keys)
                for v in values:
                    if v:
                        strategies_data.extend(json.loads(v))

        if not strategies_data:
            return {"data": []}

        # Filter strategies for the requested mode (user_id already filtered by key)
        user_mode_strategies = [
            s
            for s in strategies_data
            if s.get("mode") == mode and str(s.get("user_id")) == str(current_user.id)
        ]

        # --- MULTI-ACCOUNT: Filter by api_key_id if specified ---
        if api_key_id is not None:
            user_mode_strategies = [
                s for s in user_mode_strategies if s.get("api_key_id") == api_key_id
            ]

        # Fallback: fill missing exchange from ApiKey (controller is
        # primary source, DB is secondary).
        try:
            key_rows = (
                await db.execute(
                    select(models.ApiKey.id, models.ApiKey.exchange).where(
                        models.ApiKey.user_id == current_user.id
                    )
                )
            ).all()
            exchange_by_key = {
                int(k_id): str(k_ex or "").lower()
                for k_id, k_ex in key_rows
                if k_id is not None
            }
            for s in user_mode_strategies:
                if not s.get("exchange") and s.get("api_key_id") is not None:
                    try:
                        fallback_ex = exchange_by_key.get(int(s.get("api_key_id")))
                    except (TypeError, ValueError):
                        fallback_ex = None
                    if fallback_ex:
                        s["exchange"] = fallback_ex
        except Exception as ex_err:
            logger.warning(
                f"Failed to backfill strategy exchange from ApiKeys: {ex_err}"
            )

        validated_strategies = [schemas.StrategyInfo(**s) for s in user_mode_strategies]
        return {"data": validated_strategies}
    except Exception as e:
        logger.error(
            f"Error processing strategies state from Redis: {e}", exc_info=True
        )
        return {"data": []}


@strategies_router.get(
    "/config",
    response_model=schemas.ApiResponseData[List[schemas.StrategyConfig]],
)
async def list_saved_strategy_configurations(
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns list of ALL saved strategy configurations for the user from DB.
    """
    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) listing saved strategy configs from DB."
    )
    try:
        configs = await crud.get_strategy_configs_by_user(db, user_id=current_user.id)
        # Explicitly validate each ORM model against the Pydantic schema
        validated_configs = [schemas.StrategyConfig.model_validate(c) for c in configs]
        return {"data": validated_configs}
    except Exception as e:
        logger.error(
            f"User '{current_user.username}' (ID: {current_user.id}) - DB Error listing configs: {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="Database error while fetching strategy configurations.",
        )


@strategies_router.post(
    "/generate-from-text",
    response_model=schemas.ApiResponseData[schemas.StrategyV2ConfigData],
    status_code=status.HTTP_200_OK,
    summary="Generate strategy JSON from text description",
    dependencies=[Depends(require_permission("use_ai_assistant"))],
)
async def generate_strategy_from_text_endpoint(
    request: schemas.GenerateStrategyRequest,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    idempotency_key: Annotated[str | None, Header()] = None,
):
    """
    Accepts text strategy description, processes it using Gemini
    and returns complete strategy JSON structure.
    """
    queued = await schedule_ai_workflow(
        db, current_user, None, "generate", request, idempotency_key=idempotency_key
    )
    if queued:
        return queued
    from ..depthsight_api import (
        _enforce_strategy_plan_restrictions,
        _user_has_pro_tier_access,
    )

    logger.info(f"User '{current_user.username}' generating strategy from text prompt.")
    try:
        generated_json = await ai_assistant.generate_strategy_json_from_prompt(
            request, current_user
        )
        _enforce_strategy_plan_restrictions(generated_json, current_user)
        if is_strategy_kline_only(generated_json) and not _user_has_pro_tier_access(
            current_user
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Generated strategy requires Precision-compatible blocks that are unavailable on your current plan.",
            )
        return {"data": generated_json}
    except ConnectionError as e:
        logger.error(
            f"AI Assistant connection error for user '{current_user.username}': {e}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)
        )
    except ValueError as e:
        logger.warning(
            f"AI Assistant validation/parsing error for user '{current_user.username}': {e}"
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in AI Assistant endpoint for user '{current_user.username}': {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while generating the strategy.",
        )


@strategies_router.post(
    "/config",
    response_model=schemas.ApiResponseData[schemas.StrategyConfig],
    status_code=status.HTTP_201_CREATED,
)
async def save_strategy_configuration(
    strategy_create: schemas.StrategyConfigCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Saves new strategy configuration to DB.
    """
    from ..depthsight_api import (
        _coerce_strategy_config_dict,
        _enforce_strategy_plan_restrictions,
    )

    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) saving new strategy config: {strategy_create.name}"
    )
    config_data = _coerce_strategy_config_dict(strategy_create.config_data, "new")
    _enforce_strategy_plan_restrictions(config_data, current_user)
    db_config = await crud.create_strategy_config(
        db=db, user_id=current_user.id, config_create=strategy_create
    )

    # Grant 'first_save' achievement
    user_configs = await crud.get_strategy_configs_by_user(db, user_id=current_user.id)
    if len(user_configs) == 1:
        await grant_achievement(db, current_user.id, "first_save")

    await db.commit()
    await db.refresh(db_config)
    logger.info(
        f"User '{current_user.username}' saved config '{db_config.name}' with ID {db_config.id}"
    )
    return {"data": db_config}


@strategies_router.get(
    "/config/{config_id}",
    response_model=schemas.ApiResponseData[schemas.StrategyConfig],
)
async def get_saved_strategy_configuration(
    config_id: str,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns details of ONE saved configuration from DB.
    """
    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) requesting config details from DB for ID: {config_id}"
    )
    db_config = await crud.get_strategy_config(
        db, user_id=current_user.id, config_id=config_id
    )
    if not db_config:
        logger.warning(
            f"User '{current_user.username}' (ID: {current_user.id}) - Config not found in DB: {config_id}"
        )
        raise HTTPException(
            status_code=404, detail="Strategy configuration not found in database"
        )
    return {"data": db_config}


@strategies_router.put(
    "/config/{config_id}",
    response_model=schemas.ApiResponseData[schemas.StrategyConfig],
)
async def update_saved_strategy_configuration(
    config_id: str,
    strategy_update: schemas.StrategyConfigUpdate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Updates existing strategy configuration in DB.
    """
    from ..depthsight_api import (
        _coerce_strategy_config_dict,
        _enforce_strategy_plan_restrictions,
        count_blocks,
    )

    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) updating config: {config_id}"
    )
    if strategy_update.config_data is not None:
        config_data = _coerce_strategy_config_dict(
            strategy_update.config_data, config_id
        )
        _enforce_strategy_plan_restrictions(config_data, current_user)
    updated_config = await crud.update_strategy_config(
        db, user_id=current_user.id, config_id=config_id, config_update=strategy_update
    )
    if not updated_config:
        raise HTTPException(status_code=404, detail="Strategy configuration not found")

    # Grant achievement for creating a strategy with 5+ blocks
    if strategy_update.config_data and count_blocks(strategy_update.config_data) >= 5:
        await grant_achievement(db, current_user.id, "strategy_5_blocks")

    await db.commit()
    await db.refresh(updated_config)
    return {"data": updated_config}


@strategies_router.delete("/config/{config_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_saved_strategy_configuration(
    config_id: str,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis_client),
):
    """
    Deletes saved strategy configuration from DB.
    IMPORTANT: Forbids deletion if a strategy with this config is active.
    """
    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) attempting to delete config: {config_id}"
    )

    # 1. Check if strategy is running
    try:
        # Use user-specific key to isolate data between users
        user_strategies_key = (
            f"{bot_config.REDIS_STATE_KEY_STRATEGIES}:{current_user.id}"
        )
        strategies_json = await redis_client.get(user_strategies_key)
        if strategies_json:
            running_strategies = json.loads(strategies_json)
            for strategy in running_strategies:
                # Running instances carry 'config_id' since a config may spawn
                # several instances; fall back to 'id' for legacy entries.
                running_config_id = strategy.get("config_id") or strategy.get("id")
                if running_config_id == config_id:
                    logger.warning(
                        f"User '{current_user.username}' cannot delete config {config_id} because it is currently running."
                    )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Cannot delete a strategy configuration that is currently running. Please stop the strategy first.",
                    )
    except Exception as e:
        logger.error(
            f"Error checking running strategies in Redis for user {current_user.id}: {e}",
            exc_info=True,
        )
        # Do not block deletion if Redis is unavailable, but log the error
        pass

    # 2. Deletion from DB
    deleted_config = await crud.delete_strategy_config(
        db, user_id=current_user.id, config_id=config_id
    )
    if not deleted_config:
        raise HTTPException(status_code=404, detail="Strategy configuration not found")

    await db.commit()
    logger.info(
        f"User '{current_user.username}' successfully deleted config {config_id}."
    )
    return None


def _symbols_from_running_entry(entry: dict) -> set:
    """Returns the concrete symbol set covered by a running instance entry."""
    symbols = entry.get("symbols")
    if isinstance(symbols, list) and symbols:
        return {str(s).strip().upper() for s in symbols if str(s).strip()}
    # Legacy entries only expose a display string.
    display = entry.get("symbol")
    if display and display not in ("Dynamic (All)", "None", None):
        return {s.strip().upper() for s in str(display).split(",") if s.strip()}
    return set()


async def _ensure_no_overlapping_running_instance(
    *,
    redis_client,
    config_id: str,
    api_key_id: Optional[int],
    symbol_selection_mode: Optional[str],
    symbols: Optional[List[str]],
    user_id: int,
) -> None:
    """
    Ensures the requested launch does not overlap a currently running instance
    of the same config on the same account. A config may run several instances
    on disjoint symbol sets; DYNAMIC instances cover everything and therefore
    conflict with any other launch of the same config on that account.
    """
    from ..live_runtime import load_user_running_strategies

    try:
        running_instances = await load_user_running_strategies(
            redis_client,
            bot_config.REDIS_STATE_KEY_STRATEGIES,
            user_id,
        )
    except Exception as e:
        logger.error(
            f"Failed to load running strategies for overlap check (user {user_id}): {e}",
            exc_info=True,
        )
        return

    requested_mode = (symbol_selection_mode or "STATIC").upper()
    requested_symbols = {
        str(s).strip().upper() for s in (symbols or []) if str(s).strip()
    }

    for entry in running_instances:
        entry_config_id = entry.get("config_id") or entry.get("id")
        if str(entry_config_id) != str(config_id):
            continue
        if api_key_id is not None and str(entry.get("api_key_id")) != str(api_key_id):
            continue

        entry_mode = (entry.get("symbol_selection_mode") or "STATIC").upper()
        entry_symbols = _symbols_from_running_entry(entry)

        if requested_mode == "DYNAMIC" or entry_mode == "DYNAMIC":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This strategy configuration is already running in dynamic "
                    "symbol-selection mode on this account. Stop the existing "
                    "instance before launching another copy."
                ),
            )

        overlap = requested_symbols & entry_symbols
        if overlap:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This strategy configuration is already running on symbol(s): "
                    f"{', '.join(sorted(overlap))}. Stop the existing instance or "
                    "choose different coins."
                ),
            )


# --- Hedge SYNC_STEP lot-spec cache: {exchange: (cached_at_epoch, markets)} ---
_HEDGE_MARKETS_CACHE: Dict[str, Tuple[float, dict]] = {}
_HEDGE_MARKETS_TTL_SECONDS = 24 * 3600


def _extract_hedge_lot_spec(market: dict) -> Tuple[float, Optional[float]]:
    """Returns (qty_step, min_qty) from a ccxt unified market dict.

    These venues report the amount step directly in ``precision.amount``
    (e.g. weex XRP 10.0, bitget XRP 1.0, weex ZEC 0.1).
    """
    precision = (market.get("precision") or {}).get("amount")
    limits_amount = (market.get("limits") or {}).get("amount") or {}
    try:
        step = float(precision) if precision is not None else 0.0
    except (TypeError, ValueError):
        step = 0.0
    try:
        min_qty = (
            float(limits_amount.get("min"))
            if limits_amount.get("min") is not None
            else None
        )
    except (TypeError, ValueError):
        min_qty = None
    if step <= 0:
        raise ValueError(f"Unusable lot step in market spec: {market!r}")
    return step, min_qty


async def _fetch_hedge_lot_specs(exchange: str, symbols: List[str]) -> Dict[str, dict]:
    """Public lot specs + last prices per symbol via ccxt (no API keys).

    Returns ``{SYMBOL: {"step": ..., "min_qty": ..., "price": ...}}``.
    Raises HTTPException(502/400) when specs cannot be resolved — a SYNC
    launch must fail loudly rather than silently desync volumes.
    """
    venue = (exchange or "").strip().lower()
    if venue.removesuffix("_testnet") in {"risex", "decibel"}:
        from bot_module.exchanges.native.catalog import NativeVenueError
        from bot_module.exchanges.native.hedge_contract import native_hedge_lot_specs
        from bot_module.exchanges.native.public import NativePublicMarket

        native = NativePublicMarket(venue)
        try:
            return await native_hedge_lot_specs(native, symbols)
        except NativeVenueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        finally:
            await native.close()

    try:
        import ccxt.async_support as ccxt
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"ccxt is not installed: {exc}",
        )

    exchange_id = venue.removesuffix("_testnet")
    now_epoch = time.time()
    cached = _HEDGE_MARKETS_CACHE.get(venue)
    markets = None
    if cached and (now_epoch - cached[0]) < _HEDGE_MARKETS_TTL_SECONDS:
        markets = cached[1]

    exchange_instance = None
    try:
        exchange_cls = getattr(ccxt, exchange_id, None)
        if exchange_cls is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Exchange '{exchange_id}' is not available in ccxt",
            )
        exchange_instance = exchange_cls(
            {
                "enableRateLimit": True,
                "timeout": 15000,
                "options": {
                    "defaultType": "future" if exchange_id == "binance" else "swap"
                },
            }
        )
        if venue in {"hyperliquid_testnet", "bitget_testnet", "okx_testnet"}:
            exchange_instance.set_sandbox_mode(True)
        elif venue == "bybit_testnet":
            exchange_instance.enable_demo_trading(True)
        if markets is None:
            markets = await asyncio.wait_for(
                exchange_instance.load_markets(), timeout=30
            )
            _HEDGE_MARKETS_CACHE[venue] = (now_epoch, markets)

        specs: Dict[str, dict] = {}
        for raw_symbol in symbols:
            symbol_upper = (raw_symbol or "").strip().upper()
            ccxt_symbol = symbol_upper
            if exchange_id == "hyperliquid":
                base = ccxt_symbol.split("/", 1)[0]
                if "/" not in ccxt_symbol and base.endswith(("USDT", "USDC")):
                    base = base[:-4]
                if base.startswith("1000"):
                    base = "K" + base[4:]
                ccxt_symbol = f"{base}/USDC:USDC"
            elif "/" not in ccxt_symbol:
                for quote in ("USDT", "USDC", "USD"):
                    if ccxt_symbol.endswith(quote) and len(ccxt_symbol) > len(quote):
                        base = ccxt_symbol[: -len(quote)]
                        ccxt_symbol = f"{base}/{quote}:{quote}"
                        break
            market = (markets or {}).get(ccxt_symbol)
            if not market:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Symbol '{symbol_upper}' is not listed on {exchange_id}; "
                        "SYNC_STEP hedge needs it on both exchanges."
                    ),
                )
            try:
                step, min_qty = _extract_hedge_lot_spec(market)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"{exchange_id} lot spec error for {symbol_upper}: {exc}",
                )
            try:
                ticker = await asyncio.wait_for(
                    exchange_instance.fetch_ticker(ccxt_symbol), timeout=20
                )
                price = float(ticker.get("last") or ticker.get("close") or 0.0)
            except Exception:
                price = 0.0
            specs[symbol_upper] = {
                "step": step,
                "min_qty": min_qty,
                "price": price,
            }
        return specs
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(f"Hedge lot-spec fetch failed for {exchange_id}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not load lot specs for {exchange_id}: {exc}",
        )
    finally:
        if exchange_instance is not None:
            try:
                await exchange_instance.close()
            except Exception:
                pass


async def _wait_for_command_ack(pubsub, command_id, timeout_seconds):
    """Wait for a bot-command ack with our command_id (A2 fix).

    Returns (confirmed: bool, detail). Timeout is NOT an error - it means the
    bot has not applied the command (still booting, wrong shard, or down) and
    the caller must retry instead of assuming success. CancelledError is never
    swallowed.
    """
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, "ack timeout: bot did not confirm in time"
            try:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=min(1.0, remaining)
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                return False, f"ack channel error: {e}"
            if not message or message.get("type") != "message":
                continue
            try:
                ack = json.loads(message["data"])
            except (TypeError, json.JSONDecodeError):
                continue
            if ack.get("command_id") != command_id:
                continue  # ack for somebody else's command
            if ack.get("status") == "ok":
                return True, ack.get("detail")
            return False, ack.get("detail") or "bot reported an error"
    except asyncio.CancelledError:
        raise


@strategies_router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=schemas.ApiResponseData,
)
async def start_strategy_instance(
    request: schemas.StrategyStartRequest,
    redis_client: redis.Redis = Depends(get_redis_client),
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Starts an instance of a saved strategy configuration by sending a command to the bot.
    This endpoint now handles both 'live' and 'paper' modes uniformly.
    """
    from ..depthsight_api import (
        _enforce_live_strategy_limit,
        _check_intracandle_trigger_permission,
        _coerce_strategy_config_dict,
        _enforce_strategy_plan_restrictions,
    )
    from ..plans import plans_config

    config_id = request.config_id
    mode = request.mode
    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) requested to run strategy config ID: {config_id} in mode: {mode}"
    )

    # 1. Find the configuration in the DB
    config_to_run = await crud.get_strategy_config(
        db, user_id=current_user.id, config_id=config_id
    )
    if not config_to_run:
        raise HTTPException(
            status_code=404,
            detail="Strategy configuration not found or you don't have permission.",
        )

    if request.api_key_id is not None:
        api_key = await crud.get_api_key_by_id(db, current_user.id, request.api_key_id)
        if not api_key:
            raise HTTPException(
                status_code=404,
                detail="API key not found or you don't have permission.",
            )
    else:
        if mode == "live":
            raise HTTPException(
                status_code=400, detail="API key must be specified for live trading."
            )
        active_keys = await crud.get_active_api_keys_for_user(db, current_user.id)
        if not active_keys:
            raise HTTPException(
                status_code=400,
                detail="You need at least one active API key to run paper trading.",
            )
        request.api_key_id = active_keys[0].id
        api_key = active_keys[0]

    # --- Hedge (mirror) leg B resolution (before permission checks) ---
    hedge_request = (
        request.hedge if (request.hedge is not None and request.hedge.enabled) else None
    )
    leg_b_key = None
    native_pair = False
    from bot_module.exchanges.native.runtime import (
        native_mainnet_hub_enabled,
        native_mainnet_hub_key_allowed,
        native_testnet_hub_admin,
        native_testnet_hub_key_allowed,
    )

    allow_native_live = native_testnet_hub_admin(current_user)
    native_testnet_keys = []
    native_worker_keys = []
    if hedge_request is not None:
        if hedge_request.leg_b_api_key_id is None:
            raise HTTPException(
                status_code=400,
                detail="hedge.leg_b_api_key_id is required for a hedge launch.",
            )
        leg_b_key = await crud.get_api_key_by_id(
            db, current_user.id, int(hedge_request.leg_b_api_key_id)
        )
        if not leg_b_key:
            raise HTTPException(
                status_code=404,
                detail="Hedge leg B API key not found or you don't have permission.",
            )
        if int(leg_b_key.id) == int(api_key.id):
            raise HTTPException(
                status_code=400,
                detail="Hedge legs must use two different API keys (accounts).",
            )
        if not leg_b_key.is_active or (leg_b_key.status or "") == "invalid":
            raise HTTPException(
                status_code=400,
                detail="Hedge leg B API key is not active. Verify it in Settings.",
            )
        base_ex_a = ((api_key.exchange or "").strip().lower()).replace("_testnet", "")
        base_ex_b = ((leg_b_key.exchange or "").strip().lower()).replace("_testnet", "")
        if not base_ex_a or not base_ex_b or base_ex_a == base_ex_b:
            raise HTTPException(
                status_code=400,
                detail="Hedge legs must run on two different exchanges "
                f"(got '{api_key.exchange}' and '{leg_b_key.exchange}').",
            )

        from bot_module.exchanges.native.catalog import NativeVenueError
        from bot_module.exchanges.native.hedge_contract import native_hedge_pair

        try:
            native_pair = native_hedge_pair(
                api_key.exchange,
                leg_b_key.exchange,
                size_mode=hedge_request.size_mode,
                live=mode == "live",
                allow_live_testnet=allow_native_live,
                allow_live_mainnet=native_mainnet_hub_enabled(),
            )
        except NativeVenueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    if mode == "live":
        from api.native_wallet_store import WalletStore
        from bot_module.exchanges.native.catalog import network_for

        for key in (api_key, leg_b_key):
            if key is None or (key.exchange or "").removesuffix("_testnet") not in {
                "risex",
                "decibel",
            }:
                continue
            is_testnet = key.exchange.endswith("_testnet")
            allowed = (
                native_testnet_hub_key_allowed(current_user, key)
                if is_testnet
                else native_mainnet_hub_key_allowed(key)
            )
            if (
                not allowed
                or not key.is_active
                or (key.status == "invalid" if is_testnet else key.status != "valid")
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Select an active, verified DEX key for the enabled network",
                )
            if not await WalletStore(db).linked_worker(
                current_user.id, key.id, network_for(key.exchange), int(time.time())
            ):
                raise HTTPException(
                    status_code=409,
                    detail="The selected DEX wallet is expired or unavailable",
                )
            native_worker_keys.append(key.id)
            if is_testnet:
                native_testnet_keys.append(key.id)

    # Ensure plans config is synchronized from database
    await plans_config.load_from_db(db)

    # --- Live/Paper Trading Permission Checks (both hedge legs) ---
    user_plan = plans_config.get_plan(current_user.plan)
    limits = user_plan.get("limits", {})
    keys_for_permission_check = [api_key] if leg_b_key is None else [api_key, leg_b_key]
    verified_native_testnet = len(native_testnet_keys) == len(keys_for_permission_check)
    if not verified_native_testnet and "allow_real_trading" not in user_plan.get(
        "permissions", []
    ):
        allow_free_bybit = limits.get("allow_free_bybit_trading", False)
        allow_free_weex = limits.get("allow_free_weex_trading", False)
        allow_free_okx = limits.get("allow_free_okx_trading", False)
        allow_free_bitget = limits.get("allow_free_bitget_trading", False)
        if allow_free_bybit or allow_free_weex or allow_free_okx or allow_free_bitget:
            allowed_exchanges = []
            if allow_free_bybit:
                allowed_exchanges.append("Bybit")
            if allow_free_weex:
                allowed_exchanges.append("WEEX")
            if allow_free_okx:
                allowed_exchanges.append("OKX")
            if allow_free_bitget:
                allowed_exchanges.append("Bitget")
            allowed_str = " or ".join(allowed_exchanges)
            for key_to_check in keys_for_permission_check:
                exch = (
                    key_to_check.exchange.strip().lower()
                    if (key_to_check and key_to_check.exchange)
                    else ""
                )
                is_valid = False
                if allow_free_bybit and (exch == "bybit" or exch.startswith("bybit")):
                    is_valid = True
                elif allow_free_weex and exch.startswith("weex"):
                    is_valid = True
                elif allow_free_okx and exch.startswith("okx"):
                    is_valid = True
                elif allow_free_bitget and exch.startswith("bitget"):
                    is_valid = True

                if not is_valid:
                    leg_note = (
                        ""
                        if leg_b_key is None
                        else f" (hedge leg '{key_to_check.name}')"
                    )
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"Trading on your plan is only allowed using {allowed_str} API keys{leg_note}.",
                    )
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Your current plan ({current_user.plan}) does not allow trading.",
            )

    # 2. Determine launch overrides
    symbol_selection_mode = (
        request.symbol_selection_mode
        if request.symbol_selection_mode
        else config_to_run.symbol_selection_mode
    )
    symbols = request.symbols if request.symbols is not None else config_to_run.symbols

    # 2b. Reject overlapping duplicates of the same config before dispatching.
    # A config may run as several independent instances on *disjoint* symbol sets,
    # but the same symbol may only be covered once per API key.
    await _ensure_no_overlapping_running_instance(
        redis_client=redis_client,
        config_id=config_id,
        api_key_id=request.api_key_id,
        symbol_selection_mode=symbol_selection_mode,
        symbols=symbols,
        user_id=current_user.id,
    )

    await _enforce_live_strategy_limit(
        user=current_user,
        request=request,
        db=db,
        redis_client=redis_client,
        verified_native_testnet=verified_native_testnet,
    )

    # Hedge leg B counts as its own live instance against the plan limit.
    if leg_b_key is not None:
        await _ensure_no_overlapping_running_instance(
            redis_client=redis_client,
            config_id=config_id,
            api_key_id=int(leg_b_key.id),
            symbol_selection_mode=symbol_selection_mode,
            symbols=symbols,
            user_id=current_user.id,
        )
        await _enforce_live_strategy_limit(
            user=current_user,
            request=request.model_copy(update={"api_key_id": int(leg_b_key.id)}),
            db=db,
            redis_client=redis_client,
            verified_native_testnet=verified_native_testnet,
        )

    # 3. Perform permission checks (symbol list restrictions only apply to backtests)
    pass

    _check_intracandle_trigger_permission(current_user, config_to_run.config_data)

    # 4. Prepare the command payload, now unified for both 'live' and 'paper' modes.

    config_data_dict = _coerce_strategy_config_dict(
        config_to_run.config_data, config_id
    )

    # --- Apply Dynamic Overrides from Request ---
    if request.params:
        logger.info(
            f"Applying override params for strategy run {config_id} (User: {current_user.id}): {request.params}"
        )
        # We perform a shallow update. For deep merges, a more complex utility would be needed,
        # but typically params overrides specific top-level keys like 'natr_settings'.
        config_data_dict.update(request.params)

    _enforce_strategy_plan_restrictions(config_data_dict, current_user)

    # --- Hedge blocks: futures-only, shared group id, per-leg roles ---
    hedge_group_id: Optional[str] = None
    leg_b_config_data: Optional[dict] = None
    if leg_b_key is not None and hedge_request is not None:
        market_type_raw = str(
            config_data_dict.get("marketType")
            or config_data_dict.get("market_type")
            or "FUTURES"
        ).upper()
        if market_type_raw == "SPOT":
            raise HTTPException(
                status_code=400,
                detail="Hedge (mirror) mode requires FUTURES market type "
                "(SHORT leg is impossible on SPOT).",
            )
        hedge_group_id = uuid.uuid4().hex
        exit_policy = hedge_request.exit_policy
        base_hedge = {
            "enabled": True,
            "group_id": hedge_group_id,
            "side_mode": "OPPOSITE",
            "exit_policy": exit_policy,
            "size_mode": hedge_request.size_mode,
            "notional_usd": hedge_request.notional_usd,
            "spread_exit_threshold_pct": hedge_request.spread_exit_threshold_pct,
            "spread_exit_cooldown_sec": hedge_request.spread_exit_cooldown_sec,
            "spread_convergence_ratio_pct": hedge_request.spread_convergence_ratio_pct,
            "spread_convergence_target_pct": hedge_request.spread_convergence_target_pct,
            "entry_sync_timeout_sec": hedge_request.entry_sync_timeout_sec,
        }
        # SYNC_STEP: resolve the shared lot step per symbol (coarsest of the
        # two venues) and pre-validate the notional against both min lots,
        # so a leg can never be stillborn at runtime.
        if hedge_request.size_mode == "SYNC_STEP":
            static_symbols = [
                str(s).strip().upper() for s in (symbols or []) if str(s).strip()
            ]
            if (
                symbol_selection_mode or "STATIC"
            ).upper() != "STATIC" or not static_symbols:
                raise HTTPException(
                    status_code=400,
                    detail="Hedge size_mode='SYNC_STEP' requires an explicit "
                    "STATIC symbol list (lot steps are per symbol).",
                )
            try:
                specs_a, specs_b = await asyncio.gather(
                    _fetch_hedge_lot_specs(api_key.exchange, static_symbols),
                    _fetch_hedge_lot_specs(leg_b_key.exchange, static_symbols),
                )
            except HTTPException:
                raise
            qty_steps: Dict[str, float] = {}
            notional = float(hedge_request.notional_usd or 0.0)
            for sym in static_symbols:
                spec_a = specs_a.get(sym, {})
                spec_b = specs_b.get(sym, {})
                try:
                    step_a = float(spec_a.get("step") or 0.0)
                    step_b = float(spec_b.get("step") or 0.0)
                    price_a = float(spec_a.get("price") or 0.0)
                    price_b = float(spec_b.get("price") or 0.0)
                except (TypeError, ValueError):
                    step_a = step_b = price_a = price_b = 0.0
                if step_a <= 0 or step_b <= 0:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Unusable lot specs for {sym}.",
                    )
                if native_pair:
                    from bot_module.exchanges.native.catalog import decimal, positive
                    from bot_module.exchanges.native.hedge_contract import shared_lot

                    lot = shared_lot(spec_a["step"], spec_b["step"])
                    notional_dec = positive(hedge_request.notional_usd)
                    # Higher mark yields the smaller common size; both
                    # minimums must be met at that exact shared quantity.
                    size = (
                        notional_dec
                        / max(positive(spec_a["price"]), positive(spec_b["price"]))
                        // lot
                    ) * lot
                    if size < max(
                        decimal(spec_a["min_qty"]), decimal(spec_b["min_qty"])
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail=f"Native hedge notional misses the exact common lot/minimum for {sym}.",
                        )
                    qty_steps[sym] = float(lot)
                    continue
                shared_step = max(step_a, step_b)
                qty_steps[sym] = shared_step
                # Pre-validate: the synced qty must clear both min lots.
                for leg_label, leg_min, leg_price, leg_ex in (
                    ("A", spec_a.get("min_qty"), price_a, api_key.exchange),
                    ("B", spec_b.get("min_qty"), price_b, leg_b_key.exchange),
                ):
                    ref_price = leg_price if leg_price > 0 else None
                    if ref_price is None:
                        continue  # price unknown: runtime guards still apply
                    synced_qty = (
                        math.floor(notional / ref_price / shared_step) * shared_step
                    )
                    try:
                        min_qty = float(leg_min) if leg_min is not None else 0.0
                    except (TypeError, ValueError):
                        min_qty = 0.0
                    if synced_qty <= 0 or (min_qty > 0 and synced_qty < min_qty):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Hedge SYNC_STEP: notional ${notional:g} is too "
                                f"small for {sym} on leg {leg_label} ({leg_ex}): "
                                f"synced qty {synced_qty:g} < min {min_qty:g}. "
                                "Raise the USD notional."
                            ),
                        )
            base_hedge["qty_steps"] = qty_steps
        config_data_dict["hedge"] = {
            **base_hedge,
            "leg": "A",
            "invert": False,
            "api_key_id": int(api_key.id),
            "sibling_api_key_id": int(leg_b_key.id),
        }
        leg_b_config_data = copy.deepcopy(config_data_dict)
        leg_b_config_data["hedge"] = {
            **base_hedge,
            "leg": "B",
            "invert": True,
            "api_key_id": int(leg_b_key.id),
            "sibling_api_key_id": int(api_key.id),
        }

    # Resolve target_api_key_id for multi-account support
    target_api_key_id = request.api_key_id
    if target_api_key_id is None:
        active_key = await crud.get_active_api_key_for_user(db, current_user.id)
        if active_key:
            target_api_key_id = active_key.id

    instance_id = f"{config_id}:{uuid.uuid4().hex[:8]}"
    payload = {
        "user_id": current_user.id,
        "id": instance_id,  # Unique instance identifier for this launch
        "config_id": config_id,  # Source strategy config id
        "mode": mode,
        "symbol_selection_mode": symbol_selection_mode,
        "symbols": symbols,
        "config_data": config_data_dict,
        # Pass the rest of the config attributes
        "name": config_to_run.name,
        "description": config_to_run.description,
        "use_ml_confirmation": config_to_run.use_ml_confirmation,
        "foundation_weights": config_to_run.foundation_weights,
        "api_key_id": target_api_key_id,  # Multi-account support
    }

    command_id = uuid.uuid4().hex
    command = {
        "command": "START_STRATEGY",
        "command_id": command_id,
        "payload": payload,
    }

    # Hedge leg B payload: same strategy/symbols, mirrored role.
    leg_b_instance_id: Optional[str] = None
    leg_b_command: Optional[dict] = None
    if leg_b_key is not None and leg_b_config_data is not None:
        leg_b_instance_id = f"{config_id}:{uuid.uuid4().hex[:8]}"
        leg_b_payload = {
            **payload,
            "id": leg_b_instance_id,
            "config_data": leg_b_config_data,
            "api_key_id": int(leg_b_key.id),
        }
        leg_b_command = {
            "command": "START_STRATEGY",
            "command_id": uuid.uuid4().hex,
            "payload": leg_b_payload,
        }

    # 5. Publish the command(s) to Redis

    # A2 fix: subscribe to the ack channel BEFORE publishing - an ack that
    # arrives between publish and subscribe is lost forever (pub/sub backlog).
    # The endpoint then waits for the bot to confirm it actually applied
    # START_STRATEGY instead of answering 202 for a strategy that never starts.
    # Leg B stays fire-and-forget (rare path); only the main command is awaited.
    confirmed = False
    ack_detail = None
    ack_pubsub = None
    try:
        try:
            ack_pubsub = redis_client.pubsub()
            await ack_pubsub.subscribe(bot_config.REDIS_COMMAND_ACK_CHANNEL)
        except Exception as e_sub:
            logger.warning(f"Could not subscribe to command ack channel: {e_sub}")
            ack_pubsub = None

        for key_id in native_worker_keys:
            if ack_pubsub is None:
                raise HTTPException(
                    status_code=503, detail="DEX worker status is unavailable"
                )

            async def activate_wallet():
                activation = uuid.uuid4().hex
                await redis_client.publish(
                    bot_config.REDIS_COMMAND_CHANNEL,
                    json.dumps(
                        {
                            "command": "ACTIVATE_API_KEY",
                            "command_id": activation,
                            "payload": {
                                "user_id": current_user.id,
                                "api_key_id": key_id,
                                "prepare_controller": True,
                            },
                        }
                    ),
                )
                return await _wait_for_command_ack(
                    ack_pubsub, activation, bot_config.BOT_COMMAND_ACK_TIMEOUT_SECONDS
                )

            if key_id in native_testnet_keys:
                from api.native_quarantine_recovery import (
                    NativeRecoveryBlocked,
                    prepare_native_testnet_strategy_worker,
                )

                try:
                    ready = await prepare_native_testnet_strategy_worker(
                        current_user, key_id, activate_wallet
                    )
                except NativeRecoveryBlocked as exc:
                    raise HTTPException(exc.status_code, str(exc)) from None
            else:
                ready, _ = await activate_wallet()
            if not ready:
                raise HTTPException(
                    status_code=503,
                    detail="DEX worker could not initialize the wallet",
                )

        if target_api_key_id and target_api_key_id not in native_worker_keys:
            activate_cmd = {
                "command": "ACTIVATE_API_KEY",
                "command_id": uuid.uuid4().hex,
                "payload": {
                    "user_id": current_user.id,
                    "api_key_id": target_api_key_id,
                },
            }
            await redis_client.publish(
                bot_config.REDIS_COMMAND_CHANNEL, json.dumps(activate_cmd)
            )

        await redis_client.publish(
            bot_config.REDIS_COMMAND_CHANNEL, json.dumps(command)
        )
        logger.info(
            f"START_STRATEGY command {command_id} published for config_id {config_id} in mode {mode} (api_key_id: {target_api_key_id})."
        )

        if leg_b_command is not None and leg_b_instance_id is not None:
            leg_b_activate_cmd = {
                "command": "ACTIVATE_API_KEY",
                "command_id": uuid.uuid4().hex,
                "payload": {
                    "user_id": current_user.id,
                    "api_key_id": int(leg_b_key.id),
                },
            }
            if leg_b_key.id not in native_worker_keys:
                await redis_client.publish(
                    bot_config.REDIS_COMMAND_CHANNEL, json.dumps(leg_b_activate_cmd)
                )
            await redis_client.publish(
                bot_config.REDIS_COMMAND_CHANNEL, json.dumps(leg_b_command)
            )
            logger.info(
                f"Hedge leg B START_STRATEGY published for config_id {config_id} "
                f"in mode {mode} (api_key_id: {leg_b_key.id}, "
                f"group: {hedge_group_id})."
            )

        if ack_pubsub is not None:
            confirmed, ack_detail = await _wait_for_command_ack(
                ack_pubsub, command_id, bot_config.BOT_COMMAND_ACK_TIMEOUT_SECONDS
            )
            if confirmed:
                logger.info(
                    f"START_STRATEGY command {command_id} confirmed by the bot."
                )
            else:
                logger.warning(
                    f"START_STRATEGY command {command_id} NOT confirmed: {ack_detail}. "
                    "The caller must retry."
                )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Failed to publish START_STRATEGY for config {config_id}. Error: {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=503, detail="Failed to send start strategy command to the bot."
        )
    finally:
        if ack_pubsub is not None:
            try:
                await ack_pubsub.unsubscribe(bot_config.REDIS_COMMAND_ACK_CHANNEL)
                await ack_pubsub.close()
            except Exception:
                pass

    response_data = {
        "message": f"START_STRATEGY command sent for config {config_id}.",
        "mode": mode,
        "instance_id": instance_id,
        "command_id": command_id,
        "confirmed": confirmed,
    }
    if not confirmed:
        response_data["ack_detail"] = ack_detail
    if hedge_group_id is not None:
        response_data["hedge_group_id"] = hedge_group_id
        response_data["leg_b_instance_id"] = leg_b_instance_id
        response_data["leg_b_api_key_id"] = (
            int(leg_b_key.id) if leg_b_key is not None else None
        )
    return {"data": response_data}


@strategies_router.delete(
    "/{instance_id}",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=schemas.ApiResponseData,
)
async def stop_strategy_instance(
    instance_id: str,
    redis_client: redis.Redis = Depends(get_redis_client),
    current_user: models.User = Depends(get_current_user),
):
    """
    Stops running strategy instance by sending command to the bot.
    """
    from ..plans import plans_config

    # Enforce stop strategy permission
    user_plan = plans_config.get_plan(current_user.plan)
    if "allow_real_trading" not in user_plan.get("permissions", []):
        limits = user_plan.get("limits", {})
        if not (
            limits.get("allow_free_bybit_trading", False)
            or limits.get("allow_free_weex_trading", False)
            or limits.get("allow_free_okx_trading", False)
            or limits.get("allow_free_bitget_trading", False)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Your current plan ({current_user.plan}) does not allow stopping strategies.",
            )

    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) requested to stop strategy instance ID: {instance_id}."
    )

    command = {
        "command": "STOP_STRATEGY",
        "payload": {"strategy_id": instance_id, "user_id": current_user.id},
    }
    try:
        await redis_client.publish(REDIS_COMMAND_CHANNEL, json.dumps(command))
        logger.info(f"STOP_STRATEGY command published for instance {instance_id}.")
    except Exception as e:
        logger.error(
            f"Failed to publish STOP_STRATEGY for instance {instance_id}. Error: {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=503, detail="Failed to send stop strategy command to the bot."
        )

    return {
        "data": {"message": f"STOP_STRATEGY command sent for strategy {instance_id}."}
    }


# ==============================================================================
# EVOLUTION TREE ENDPOINTS
# ==============================================================================


@strategies_router.get(
    "/lineages",
    response_model=schemas.ApiResponseData[List[schemas.RootStrategy]],
)
async def get_strategy_lineages(
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get all root strategies (lineage origins) for the current user.
    These are strategies without parent_strategy_id.
    """
    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) listing strategy lineages."
    )

    root_strategies = await crud.get_root_strategies(db, user_id=current_user.id)

    # Convert to response format
    response_data = []
    for strategy in root_strategies:
        response_data.append(
            schemas.RootStrategy(
                id=strategy.id,
                name=strategy.name,
                generation=strategy.generation,
                created_at=strategy.created_at,
                descendants_count=len(strategy.children) if strategy.children else 0,
            )
        )

    return {"data": response_data}


@strategies_router.get(
    "/lineage/{strategy_id}",
    response_model=schemas.ApiResponseData[schemas.StrategyLineageResponse],
)
async def get_strategy_lineage(
    strategy_id: str,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get the complete evolution tree (ancestors + descendants) for a specific strategy.
    Returns nodes and edges for visualization with react-flow or similar libraries.
    """
    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) requesting lineage for strategy {strategy_id}."
    )

    lineage_data = await crud.get_strategy_lineage(
        db, user_id=current_user.id, strategy_id=strategy_id
    )

    if not lineage_data:
        raise HTTPException(
            status_code=404, detail="Strategy not found or you don't have permission."
        )

    return {"data": lineage_data}


@strategies_router.post(
    "/breed",
    response_model=schemas.ApiResponseData[schemas.StrategyBreedResponse],
)
async def breed_strategies(
    breed_request: schemas.StrategyBreedRequest,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Breed (combine) two strategies to create a hybrid offspring.

    Breeding modes:
    - entry_a_exit_b: Entry logic from A, exit management from B
    - entry_b_exit_a: Entry logic from B, exit management from A
    - filters_a_entry_b: Filters from A, entry/exit from B
    - filters_b_entry_a: Filters from B, entry/exit from A
    - balanced_merge: Merge all components from both parents
    - best_of_both: Intelligently select best components from each

    Returns a new strategy configuration ready to be saved or backtested.
    """
    from ..strategy_breeder import StrategyBreeder

    logger.info(
        f"User '{current_user.username}' (ID: {current_user.id}) breeding strategies {breed_request.parent_a_id} × {breed_request.parent_b_id} (mode: {breed_request.mode})"
    )

    # Get parent strategies
    parent_a = await crud.get_strategy_config(
        db, user_id=current_user.id, config_id=breed_request.parent_a_id
    )
    parent_b = await crud.get_strategy_config(
        db, user_id=current_user.id, config_id=breed_request.parent_b_id
    )

    if not parent_a:
        raise HTTPException(
            status_code=404,
            detail=f"Parent strategy A (ID: {breed_request.parent_a_id}) not found",
        )
    if not parent_b:
        raise HTTPException(
            status_code=404,
            detail=f"Parent strategy B (ID: {breed_request.parent_b_id}) not found",
        )

    # Breed the strategies
    try:
        hybrid_config = StrategyBreeder.breed_strategies(
            parent_a_config=parent_a.config_data
            if isinstance(parent_a.config_data, dict)
            else json.loads(parent_a.config_data),
            parent_b_config=parent_b.config_data
            if isinstance(parent_b.config_data, dict)
            else json.loads(parent_b.config_data),
            mode=breed_request.mode,
            mutation_rate=breed_request.mutation_rate,
        )

        # Validate the hybrid config
        validated_config = schemas.StrategyV2ConfigData(**hybrid_config)

        response = schemas.StrategyBreedResponse(
            hybrid_config=validated_config,
            parent_a_name=parent_a.name,
            parent_b_name=parent_b.name,
            mode=breed_request.mode,
            suggested_name=hybrid_config.get(
                "name", f"Hybrid: {parent_a.name} × {parent_b.name}"
            ),
        )

        logger.info(
            f"Successfully bred strategies for user {current_user.id}. Hybrid: {response.suggested_name}"
        )
        return {"data": response}

    except Exception as e:
        logger.error(
            f"Failed to breed strategies for user {current_user.id}: {e}", exc_info=True
        )
        raise HTTPException(
            status_code=500, detail=f"Failed to breed strategies: {str(e)}"
        )
