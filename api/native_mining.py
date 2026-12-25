"""Create only account-scoped native mining observations from a trusted Hub worker.

An observation has no reward value. The separate Hub proof/settlement process
must independently confirm a trade and the builder's received USDC.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import time

from sqlalchemy import select

from api import models, security
from api.native_wallet_store import WalletStore
from bot_module.exchanges.native.catalog import network_for
from bot_module.exchanges.native.mining_scope import (
    NATIVE_MAINNET_MINING_VENUES,
    NATIVE_REPORT_PREFIX,
    native_mainnet_mining_venue,
)
from bot_module.exchanges.native.runtime import native_mainnet_hub_key_allowed
from bot_module.exchanges.native.wallet_protocol import configured_builder
from bot_module.node_identity import find_identity_pair


@dataclass(frozen=True)
class NativeWorkerReportScope:
    reference: str
    account: str
    owner: str
    builder: str
    trade_id: int


async def native_worker_report_reference(db, payload, node_uuid, *, user_id, key_id):
    scoped = await native_worker_report_scope(
        db, payload, node_uuid, user_id=user_id, key_id=key_id
    )
    return scoped.reference if scoped else None


async def native_worker_report_scope(db, payload, node_uuid, *, user_id, key_id):
    if os.getenv("IS_CENTRAL_HUB", "false").lower() != "true":
        return None
    venue = native_mainnet_mining_venue(
        payload.get("exchange_id"),
        payload.get("market_type"),
        payload.get("trade_mode"),
        NATIVE_MAINNET_MINING_VENUES,
    )
    entry = payload.get("broker_trade_id")
    symbol = payload.get("symbol")
    if not (
        venue
        and isinstance(symbol, str)
        and symbol
        and isinstance(entry, str)
        and 0 < len(entry) <= 100
        and type(user_id) is int
        and user_id > 0
        and type(key_id) is int
        and key_id > 0
    ):
        return None

    cfg = await db.scalar(
        select(models.AppConfig).where(models.AppConfig.user_id == user_id)
    )
    if cfg is None or cfg.is_mining_enabled is not True:
        return None
    owned_uuid, encrypted_secret = find_identity_pair(cfg.exchange_settings)
    if not owned_uuid or node_uuid != owned_uuid or not encrypted_secret:
        return None
    node = await db.scalar(
        select(models.HubNode).where(models.HubNode.node_uuid == node_uuid)
    )
    secret = security.decrypt_node_secret(encrypted_secret)
    if (
        node is None
        or node.is_banned
        or not node.secret_hash
        or not secret
        or not hmac.compare_digest(
            node.secret_hash, hashlib.sha256(secret.encode()).hexdigest()
        )
    ):
        return None

    key = (
        await db.execute(
            select(models.ApiKey.exchange, models.ApiKey.encrypted_api_key).where(
                models.ApiKey.id == key_id, models.ApiKey.user_id == user_id
            )
        )
    ).one_or_none()
    if key is None or key.exchange != venue or not native_mainnet_hub_key_allowed(key):
        return None
    network = network_for(venue)
    binding = await WalletStore(db).linked_worker(
        user_id, key_id, network, int(time.time())
    )
    policy = configured_builder(network)
    if (
        binding is None
        or not policy
        or not 0 < binding["fee_units"] <= policy.max_units
        or binding["builder"] != policy.recipient
        or security.decrypt_data(key.encrypted_api_key)
        != "native-wallet-pointer:" + binding["id"]
    ):
        return None
    finalized_trade_id = await db.scalar(
        select(models.Trade.id)
        .where(
            models.Trade.user_id == user_id,
            models.Trade.api_key_id == key_id,
            models.Trade.position_entry_id == entry,
            models.Trade.symbol == symbol,
            models.Trade.trade_mode == "LIVE",
            models.Trade.is_final_exit.is_(True),
        )
        .limit(1)
    )
    if finalized_trade_id is None:
        return None

    # An opaque ID keeps both native venues/accounts apart in the legacy
    # globally unique broker_trade_id column, without exposing the wallet.
    identity = json.dumps(
        (
            network.venue,
            network.name,
            network.chain_id,
            "perp",
            binding["account"],
            entry,
        ),
        separators=(",", ":"),
    ).encode()
    return NativeWorkerReportScope(
        NATIVE_REPORT_PREFIX + hashlib.sha256(identity).hexdigest(),
        binding["account"],
        binding["owner"],
        binding["builder"],
        finalized_trade_id,
    )
