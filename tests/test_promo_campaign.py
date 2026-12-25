# tests/test_promo_campaign.py
import pytest
from datetime import datetime, timezone, timedelta
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from api import models


@pytest.mark.asyncio
async def test_promo_status_is_per_user_not_per_node(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Regression: user B must NOT see user A's volume/keys even when
    explicitly passing user A's node_uuid (чужой node ignored).

    Linkage is MetaMask-based (referral_code + node wallet + UID);
    the affiliate payout_address is intentionally NOT used.
    """
    wallet_a = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    wallet_b = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    user_a = models.User(
        username="promo_user_a",
        email="promo_user_a@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-PROMO-A",
    )
    user_b = models.User(
        username="promo_user_b",
        email="promo_user_b@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-PROMO-B",
    )
    db_session.add_all([user_a, user_b])
    await db_session.commit()
    await db_session.refresh(user_a)
    await db_session.refresh(user_b)

    # Public mode so non-admin users can see the campaign.
    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user_a.id,
            name="UserA Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...aaaa",
            exchange="bitget",
            is_active=True,
        )
    )
    db_session.add(
        models.HubNode(
            node_uuid="user-a-promo-node",
            name="UserANode",
            secret_hash="secret",
            bitget_uid="uid_user_a",
            wallet_address=wallet_a,
            node_referral_code="REF-PROMO-A",
            total_mined=0.0,
        )
    )
    # User B owns an empty node (no UID, no volume) — own identity exists,
    # so a чужой X-Node-UUID must be ignored for personal data.
    db_session.add(
        models.HubNode(
            node_uuid="user-b-promo-node",
            name="UserBNode",
            secret_hash="secret",
            wallet_address=wallet_b,
            node_referral_code="REF-PROMO-B",
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="user-a-promo-node",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    client_a: AsyncClient = await authenticated_client_factory(user_a)
    client_b: AsyncClient = await authenticated_client_factory(user_b)

    # User A sees own aggregated data without passing any node header.
    res_a = await client_a.get("/api/v1/hub/promo/status")
    assert res_a.status_code == 200
    quest_a = next(q for q in res_a.json()["quests"] if q["questType"] == "api_volume")
    assert quest_a["requirements"]["totalVolume"] == 1500.0
    assert quest_a["requirements"]["verifiedVolume"] == 1500.0
    assert quest_a["requirements"]["hasExchangeKey"] is True
    assert quest_a["requirements"]["exchangeUid"] == "uid_user_a"
    assert quest_a["requirements"]["hasWallet"] is True

    # No physical node -> quest 2 card shows its own (empty) physical context.
    quest_a2 = next(
        q for q in res_a.json()["quests"] if q["questType"] == "node_runner"
    )
    assert quest_a2["requirements"]["totalVolume"] == 0.0
    assert quest_a2["requirements"]["isPhysicalNode"] is False
    assert quest_a2["allRequirementsMet"] is False

    # User B passes user A's node explicitly -> still sees only own (empty) data.
    res_b = await client_b.get(
        "/api/v1/hub/promo/status",
        headers={"X-Node-UUID": "user-a-promo-node"},
    )
    assert res_b.status_code == 200
    quest_b = next(q for q in res_b.json()["quests"] if q["questType"] == "api_volume")
    assert quest_b["requirements"]["totalVolume"] == 0.0
    assert quest_b["requirements"]["verifiedVolume"] == 0.0
    assert quest_b["requirements"]["hasExchangeKey"] is False
    assert quest_b["requirements"]["exchangeUid"] is None
    assert quest_b["isClaimed"] is False

    # User B cannot claim on top of user A's volume either (rejected: no own
    # UID/volume — чужой node context is ignored for identified users).
    res_claim = await client_b.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "user-a-promo-node"},
    )
    assert res_claim.status_code == 400
    detail = res_claim.json()["detail"].lower()
    assert ("volume requirement not met" in detail) or ("uid" in detail)


@pytest.mark.asyncio
async def test_promo_affiliate_payout_alone_grants_nothing(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Affiliate User.payout_address is unrelated to mining/promo:
    without a MetaMask-bound wallet it must not satisfy hasWallet,
    must not resolve volume, and must not allow claims."""
    user = models.User(
        username="promo_affiliate_only",
        email="promo_affiliate_only@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        payout_address="0xdddddddddddddddddddddddddddddddddddddddd",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    quest = next(q for q in res.json()["quests"] if q["questType"] == "api_volume")
    assert quest["requirements"]["hasWallet"] is False
    assert quest["requirements"]["totalVolume"] == 0.0
    assert quest["allRequirementsMet"] is False

    res_claim = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
    )
    assert res_claim.status_code == 400


@pytest.mark.asyncio
async def test_promo_volume_split_central_vs_physical(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Volume is split by context: non-physical (central) nodes feed quest 1,
    physical server nodes feed quest 2. Each quest is claimed from its own
    volume and the reward lands on the node of that context."""
    wallet = "0xcccccccccccccccccccccccccccccccccccccccc"
    user = models.User(
        username="promo_multi_node",
        email="promo_multi_node@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-MULTI-001",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    # Public mode so non-admin users can see the campaign.
    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Multi Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...cccc",
            exchange="bitget",
            is_active=True,
        )
    )
    # NOTE: HubNode.wallet_address is unique, so the second (server) node
    # links via referral_code + exchange UID instead of duplicating wallet.
    now = datetime.now(timezone.utc)
    db_session.add(
        models.HubNode(
            node_uuid="multi-node-central",
            name="MultiNodeCentral",
            secret_hash="secret",
            bitget_uid="uid_multi",
            wallet_address=wallet,
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1200.0,
            exchange_id="bitget_futures",
            node_uuid="multi-node-central",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    db_session.add(
        models.HubNode(
            node_uuid="multi-node-server",
            name="MultiNodeServer",
            secret_hash="secret",
            bitget_uid="uid_multi",
            node_referral_code="REF-MULTI-001",
            ip_address="198.51.100.77",
            last_ping=now,
            created_at=now - timedelta(days=20),
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="multi-node-server",
            verification_status="VERIFIED",
            is_verified=True,
            created_at=now - timedelta(days=1),
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    data = res.json()

    quest1 = next(q for q in data["quests"] if q["questType"] == "api_volume")
    assert quest1["requirements"]["totalVolume"] == 1200.0
    assert quest1["requirements"]["verifiedVolume"] == 1200.0
    assert quest1["requirements"]["volumeContext"] == "central"
    assert quest1["allRequirementsMet"] is True

    quest2 = next(q for q in data["quests"] if q["questType"] == "node_runner")
    assert quest2["requirements"]["totalVolume"] == 1500.0
    assert quest2["requirements"]["verifiedVolume"] == 1500.0
    assert quest2["requirements"]["volumeContext"] == "physical"
    assert quest2["requirements"]["isPhysicalNode"] is True
    assert quest2["requirements"]["nodeAgeDays"] == 20
    assert quest2["requirements"]["hasActiveMining"] is True
    assert quest2["allRequirementsMet"] is True

    # Claim quest 1 -> reward lands on the central node.
    res_c1 = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
    )
    assert res_c1.status_code == 200

    # Claim quest 2 (same UID/wallet, different quest_type is allowed) ->
    # reward lands on the physical server node.
    res_c2 = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "node_runner"},
    )
    assert res_c2.status_code == 200

    db_session.expire_all()
    central_node = (
        (
            await db_session.execute(
                select(models.HubNode).where(
                    models.HubNode.node_uuid == "multi-node-central"
                )
            )
        )
        .scalars()
        .first()
    )
    server_node = (
        (
            await db_session.execute(
                select(models.HubNode).where(
                    models.HubNode.node_uuid == "multi-node-server"
                )
            )
        )
        .scalars()
        .first()
    )
    assert central_node.total_mined == 5000.0
    assert server_node.total_mined == 25000.0


@pytest.mark.asyncio
async def test_promo_claim_reward_never_lands_on_foreign_node(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Identified user claiming with a чужой X-Node-UUID: volume is own,
    and the reward is credited to the OWN node, never the чужой one."""
    wallet_own = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    wallet_other = "0xffffffffffffffffffffffffffffffffffffffff"
    user = models.User(
        username="promo_target_check",
        email="promo_target_check@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-TARGET-001",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Target Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...eeee",
            exchange="bitget",
            is_active=True,
        )
    )
    db_session.add(
        models.HubNode(
            node_uuid="own-central-node",
            name="OwnCentral",
            secret_hash="secret",
            bitget_uid="uid_target",
            wallet_address=wallet_own,
            node_referral_code="REF-TARGET-001",
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="own-central-node",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    db_session.add(
        models.HubNode(
            node_uuid="foreign-node",
            name="Foreign",
            secret_hash="secret",
            bitget_uid="uid_foreign",
            wallet_address=wallet_other,
            total_mined=0.0,
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res_claim = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "foreign-node"},
    )
    assert res_claim.status_code == 200

    campaign_id = sample_campaign.id
    db_session.expire_all()
    own_node = (
        (
            await db_session.execute(
                select(models.HubNode).where(
                    models.HubNode.node_uuid == "own-central-node"
                )
            )
        )
        .scalars()
        .first()
    )
    foreign_node = (
        (
            await db_session.execute(
                select(models.HubNode).where(models.HubNode.node_uuid == "foreign-node")
            )
        )
        .scalars()
        .first()
    )
    assert own_node.total_mined == 5000.0
    assert foreign_node.total_mined == 0.0
    claim = (
        (
            await db_session.execute(
                select(models.PromoClaim).where(
                    models.PromoClaim.campaign_id == campaign_id,
                    models.PromoClaim.quest_type == "api_volume",
                )
            )
        )
        .scalars()
        .first()
    )
    assert claim.node_uuid == "own-central-node"
    assert claim.exchange_uid == "uid_target"


@pytest.fixture
async def promo_admin_user(db_session: AsyncSession) -> models.User:
    admin = models.User(
        username="promoadmin",
        email="promoadmin@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="admin",
    )
    db_session.add(admin)
    await db_session.commit()
    await db_session.refresh(admin)
    return admin


@pytest.fixture
async def sample_campaign(db_session: AsyncSession) -> models.PromoCampaign:
    campaign = models.PromoCampaign(
        id="bitget_launch_test",
        name="Bitget Launch Airdrop Test",
        description="Connect API keys & trade to earn tokens",
        exchange_id="bitget",
        total_pool=10_000_000.0,
        distributed=0.0,
        admin_only=True,
        is_active=True,
        quests=[
            {
                "quest_type": "api_volume",
                "title": "Bitget API Pioneer",
                "description": "Connect API key & trade $1,000",
                "reward": 5000.0,
                "total_slots": 2,
                "volume_threshold": 1000.0,
            },
            {
                "quest_type": "node_runner",
                "title": "Infrastructure Pioneer",
                "description": "Run node for 14+ days & trade $1,000",
                "reward": 25000.0,
                "total_slots": 2,
                "volume_threshold": 1000.0,
                "min_node_age_days": 14,
            },
        ],
        ui_config={"accent_color": "#00F0FF", "primary_color": "#1DA2B4"},
    )
    db_session.add(campaign)
    await db_session.commit()
    await db_session.refresh(campaign)
    return campaign


@pytest.mark.asyncio
async def test_admin_only_preview_visibility(
    db_session: AsyncSession,
    authenticated_client_factory,
    free_user: models.User,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies that while admin_only=True, regular users see no campaign, but admin sees preview."""
    user_client: AsyncClient = await authenticated_client_factory(free_user)
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    # Regular user check
    res = await user_client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    data = res.json()
    assert data["hasActiveCampaign"] is False

    # Admin user check
    res_admin = await admin_client.get("/api/v1/hub/promo/status")
    assert res_admin.status_code == 200
    data_admin = res_admin.json()
    assert data_admin["hasActiveCampaign"] is True
    assert data_admin["isAdminPreview"] is True
    assert data_admin["campaignId"] == "bitget_launch_test"
    assert len(data_admin["quests"]) == 2


@pytest.mark.asyncio
async def test_campaign_admin_crud(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    free_user: models.User,
    monkeypatch,
):
    """Verifies admin CRUD on promo campaigns and Central Hub enforcement."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)
    user_client: AsyncClient = await authenticated_client_factory(free_user)

    # 1. Non-central hub rejected
    monkeypatch.setenv("IS_CENTRAL_HUB", "false")
    res_fail = await admin_client.get("/api/v1/hub/promo/admin/campaigns")
    assert res_fail.status_code == 403

    # 2. Central hub allowed
    monkeypatch.setenv("IS_CENTRAL_HUB", "true")

    # Regular user rejected
    res_user = await user_client.get("/api/v1/hub/promo/admin/campaigns")
    assert res_user.status_code == 403

    # Admin creates campaign
    new_campaign_payload = {
        "id": "bybit_summer_promo",
        "name": "Bybit Summer Promo",
        "exchangeId": "bybit",
        "totalPool": 5000000.0,
        "adminOnly": False,
        "isActive": True,
        "quests": [
            {
                "quest_type": "api_volume",
                "title": "Bybit Trader",
                "reward": 2500.0,
                "total_slots": 500,
                "volume_threshold": 500.0,
            }
        ],
    }
    res_create = await admin_client.post(
        "/api/v1/hub/promo/admin/campaigns", json=new_campaign_payload
    )
    assert res_create.status_code == 200
    created = res_create.json()
    assert created["id"] == "bybit_summer_promo"
    assert created["exchangeId"] == "bybit"

    # List campaigns
    res_list = await admin_client.get("/api/v1/hub/promo/admin/campaigns")
    assert res_list.status_code == 200
    campaigns = res_list.json()
    assert any(c["id"] == "bybit_summer_promo" for c in campaigns)


@pytest.mark.asyncio
async def test_claim_api_volume_success(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies node with verified Bitget volume claims API quest and receives DEPTH reward."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    node = models.HubNode(
        node_uuid="test-node-claim-1",
        name="ClaimerNode",
        secret_hash="secret",
        bitget_uid="123456789",
        wallet_address="0x1111111111111111111111111111111111111111",
        total_mined=0.0,
    )
    db_session.add(node)
    await db_session.commit()

    # Add verified telemetry trade volume
    report = models.HubTelemetryReport(
        symbol="BTCUSDT",
        direction="LONG",
        timeframe="1m",
        entry_price=50000.0,
        exit_price=51000.0,
        trade_mode="live",
        trade_volume_usdt=1500.0,
        exchange_id="bitget_futures",
        node_uuid="test-node-claim-1",
        verification_status="VERIFIED",
        is_verified=True,
    )
    db_session.add(report)
    await db_session.commit()

    # Claim quest
    claim_payload = {
        "campaign_id": sample_campaign.id,
        "quest_type": "api_volume",
    }
    res = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json=claim_payload,
        headers={"X-Node-UUID": "test-node-claim-1"},
    )
    assert res.status_code == 200
    res_data = res.json()
    assert res_data["success"] is True
    assert res_data["rewardAmount"] == 5000.0

    # Verify node received tokens
    await db_session.refresh(node)
    assert node.total_mined == 5000.0

    # Verify campaign distributed tokens updated
    await db_session.refresh(sample_campaign)
    assert sample_campaign.distributed == 5000.0

    # Verify second claim by same UID is rejected (409 Conflict)
    res_duplicate = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json=claim_payload,
        headers={"X-Node-UUID": "test-node-claim-1"},
    )
    assert res_duplicate.status_code == 409


@pytest.mark.asyncio
async def test_claim_node_runner_validation(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies node runner quest enforces physical node, minimum age (14 days), linked wallet, and active trades."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    # 1. Virtual central hub node (no IP, no last_ping) -> rejected because it's not a physical node
    young_node = models.HubNode(
        node_uuid="young-node-uuid",
        name="YoungNode",
        secret_hash="secret",
        bitget_uid="99887766",
        wallet_address="0x2222222222222222222222222222222222222222",
        created_at=datetime.now(timezone.utc) - timedelta(days=20),
        total_mined=0.0,
    )
    db_session.add(young_node)

    # Add verified trade volume
    db_session.add(
        models.HubTelemetryReport(
            symbol="ETHUSDT",
            direction="LONG",
            entry_price=3000.0,
            exit_price=3100.0,
            trade_mode="live",
            trade_volume_usdt=2000.0,
            exchange_id="bitget",
            node_uuid="young-node-uuid",
            verification_status="VERIFIED",
            is_verified=True,
            created_at=datetime.now(timezone.utc) - timedelta(days=2),
        )
    )
    await db_session.commit()

    claim_payload = {
        "campaign_id": sample_campaign.id,
        "quest_type": "node_runner",
    }
    res_virtual = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json=claim_payload,
        headers={"X-Node-UUID": "young-node-uuid"},
    )
    assert res_virtual.status_code == 400
    assert "physical node requirement not met" in res_virtual.json()["detail"].lower()

    # 2. Make it a physical node but only 5 days old -> rejected for age
    young_node.ip_address = "198.51.100.42"
    young_node.last_ping = datetime.now(timezone.utc)
    young_node.created_at = datetime.now(timezone.utc) - timedelta(days=5)
    await db_session.commit()

    res_too_young = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json=claim_payload,
        headers={"X-Node-UUID": "young-node-uuid"},
    )
    assert res_too_young.status_code == 400
    assert "node active for" in res_too_young.json()["detail"].lower()

    # 3. Update created_at to 20 days ago -> now eligible!
    young_node.created_at = datetime.now(timezone.utc) - timedelta(days=20)
    await db_session.commit()

    res_success = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json=claim_payload,
        headers={"X-Node-UUID": "young-node-uuid"},
    )
    assert res_success.status_code == 200
    assert res_success.json()["rewardAmount"] == 25000.0


@pytest.mark.asyncio
async def test_anti_fraud_duplicate_wallet_rejected(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies that if a user deletes their node identity and creates a new node

    with the same wallet address, the second claim is rejected because the wallet
    is permanently recorded in promo_claims.
    """
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)
    shared_wallet = "0x3333333333333333333333333333333333333333"

    # Node 1 is registered and trades
    node1 = models.HubNode(
        node_uuid="wallet-node-1",
        name="Node1",
        secret_hash="secret",
        bitget_uid="uid_111",
        wallet_address=shared_wallet,
        total_mined=0.0,
    )
    db_session.add(node1)
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="wallet-node-1",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    # Node 1 claims -> success!
    res1 = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "wallet-node-1"},
    )
    assert res1.status_code == 200

    # User removes node 1 (e.g. deletes node_identity.json) and registers node 2 with same wallet
    node1.wallet_address = None
    node2 = models.HubNode(
        node_uuid="wallet-node-2",
        name="Node2",
        secret_hash="secret",
        bitget_uid="uid_222",
        wallet_address=shared_wallet,
        total_mined=0.0,
    )
    db_session.add(node2)
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="wallet-node-2",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    # Node 2 tries to claim with the same wallet -> 409 Conflict
    res2 = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "wallet-node-2"},
    )
    assert res2.status_code == 409
    assert "already claimed" in res2.json()["detail"].lower()


@pytest.mark.asyncio
async def test_volume_threshold_rejected(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies that a node with volume below threshold is rejected."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    low_vol_node = models.HubNode(
        node_uuid="low-vol-node",
        name="LowVolNode",
        secret_hash="secret",
        bitget_uid="uid_low",
        wallet_address="0x4444444444444444444444444444444444444444",
        total_mined=0.0,
    )
    db_session.add(low_vol_node)

    # Volume $500 < $1,000 threshold
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=500.0,
            exchange_id="bitget",
            node_uuid="low-vol-node",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    res = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "low-vol-node"},
    )
    assert res.status_code == 400
    assert "volume requirement not met" in res.json()["detail"].lower()


@pytest.mark.asyncio
async def test_promo_detects_preexisting_api_key_without_uid(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies that promo status detects pre-existing Bitget API keys in api_keys table even if UID is not resolved yet."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    # Pre-existing API key connected before promo without exchange_settings UID
    api_key = models.ApiKey(
        user_id=promo_admin_user.id,
        name="Pre-existing Bitget Key",
        encrypted_api_key="enc_key",
        encrypted_api_secret="enc_secret",
        key_prefix="bg...1234",
        exchange="bitget",
        is_active=True,
    )
    db_session.add(api_key)
    await db_session.commit()

    res = await admin_client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    data = res.json()
    assert data["hasActiveCampaign"] is True
    assert len(data["quests"]) > 0
    # The first quest requirements should detect hasExchangeKey = True
    assert data["quests"][0]["requirements"]["hasExchangeKey"] is True


@pytest.mark.asyncio
async def test_unverified_pending_volume_cannot_be_claimed(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies that pending (unverified) trades fill total_volume and trigger is_volume_verifying,
    but cannot be claimed until broker verification marks them VERIFIED."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    node = models.HubNode(
        node_uuid="pending-vol-node",
        name="PendingVolNode",
        secret_hash="secret",
        bitget_uid="uid_pending",
        wallet_address="0x5555555555555555555555555555555555555555",
        total_mined=0.0,
    )
    db_session.add(node)

    # Add a pending trade report of $1,200 (> $1,000 threshold, but unverified)
    trade = models.HubTelemetryReport(
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=60000.0,
        exit_price=61200.0,
        trade_mode="live",
        trade_volume_usdt=1200.0,
        exchange_id="bitget_futures",
        node_uuid="pending-vol-node",
        verification_status="PENDING",
        is_verified=False,
    )
    db_session.add(trade)
    await db_session.commit()

    # Check promo status: total_volume is 1200, verified_volume is 0
    res_status = await admin_client.get(
        "/api/v1/hub/promo/status",
        headers={"X-Node-UUID": "pending-vol-node"},
    )
    assert res_status.status_code == 200
    data = res_status.json()
    api_quest = next(q for q in data["quests"] if q["questType"] == "api_volume")
    assert api_quest["requirements"]["totalVolume"] == 1200.0
    assert api_quest["requirements"]["verifiedVolume"] == 0.0
    assert api_quest["requirements"]["isVolumeVerifying"] is True
    assert api_quest["requirements"]["isVolumeVerified"] is False
    assert api_quest["allRequirementsMet"] is False

    # Attempting to claim must fail with 400 and state undergoing broker verification
    res_claim_fail = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "pending-vol-node"},
    )
    assert res_claim_fail.status_code == 400
    assert "broker verification" in res_claim_fail.json()["detail"].lower()

    # Now simulate broker verification marking the trade as VERIFIED
    trade.verification_status = "VERIFIED"
    trade.is_verified = True
    await db_session.commit()

    # Re-check status: now verified_volume is 1200, isVolumeVerifying is False, isVolumeVerified is True
    res_status2 = await admin_client.get(
        "/api/v1/hub/promo/status",
        headers={"X-Node-UUID": "pending-vol-node"},
    )
    assert res_status2.status_code == 200
    data2 = res_status2.json()
    api_quest2 = next(q for q in data2["quests"] if q["questType"] == "api_volume")
    assert api_quest2["requirements"]["totalVolume"] == 1200.0
    assert api_quest2["requirements"]["verifiedVolume"] == 1200.0
    assert api_quest2["requirements"]["isVolumeVerifying"] is False
    assert api_quest2["requirements"]["isVolumeVerified"] is True
    assert api_quest2["allRequirementsMet"] is True

    # Claim now succeeds
    res_claim_success = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "pending-vol-node"},
    )
    assert res_claim_success.status_code == 200
    assert res_claim_success.json()["success"] is True


@pytest.mark.asyncio
async def test_promo_admin_relink_node(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    free_user: models.User,
    monkeypatch,
):
    """Admin relink binds an unlinked volume node to a referrer, is
    idempotent, and rejects unknown/self/cycle targets + non-admins."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)
    user_client: AsyncClient = await authenticated_client_factory(free_user)

    inviter = models.HubNode(
        node_uuid="relink-inviter-node",
        name="RelinkInviter",
        secret_hash="secret",
        node_referral_code="DSN-REF-RELINK-01",
        total_mined=0.0,
    )
    volume_node = models.HubNode(
        node_uuid="relink-volume-node",
        name="RelinkVolume",
        secret_hash="secret",
        bitget_uid="uid_relink",
        wallet_address="0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        node_referral_code="DSN-REF-VOL-01",
        total_mined=0.0,
    )
    db_session.add_all([inviter, volume_node])
    await db_session.commit()

    # Non-central hub rejected
    monkeypatch.setenv("IS_CENTRAL_HUB", "false")
    res_hub = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-RELINK-01"},
    )
    assert res_hub.status_code == 403
    monkeypatch.setenv("IS_CENTRAL_HUB", "true")

    # Non-admin rejected
    res_user = await user_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-RELINK-01"},
    )
    assert res_user.status_code == 403

    # Unknown node -> 404
    res_404 = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "no-such-node", "referrer_code": "DSN-REF-RELINK-01"},
    )
    assert res_404.status_code == 404

    # Unknown code -> 400, link unchanged
    res_bad_code = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-NOPE-00"},
    )
    assert res_bad_code.status_code == 400

    # Self link -> 400 (node pointing at its own code)
    db_session.add(
        models.HubNode(
            node_uuid="relink-self-node",
            name="RelinkSelf",
            secret_hash="secret",
            node_referral_code="DSN-REF-SELF-01",
            total_mined=0.0,
        )
    )
    await db_session.commit()
    res_self2 = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-self-node", "referrer_code": "DSN-REF-SELF-01"},
    )
    assert res_self2.status_code == 400

    # Success: unlinked volume node -> inviter, previous None
    res_ok = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-RELINK-01"},
    )
    assert res_ok.status_code == 200
    assert res_ok.json()["referrerNodeUuid"] == "relink-inviter-node"
    assert res_ok.json()["previousReferrerNodeUuid"] is None

    db_session.expire_all()
    linked = (
        (
            await db_session.execute(
                select(models.HubNode).where(
                    models.HubNode.node_uuid == "relink-volume-node"
                )
            )
        )
        .scalars()
        .first()
    )
    assert linked.referrer_node_uuid == "relink-inviter-node"

    # Idempotent repeat
    res_repeat = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-RELINK-01"},
    )
    assert res_repeat.status_code == 200
    assert "already linked" in res_repeat.json()["message"].lower()

    # Admin override: relink to a different referrer records previous link
    db_session.add(
        models.HubNode(
            node_uuid="relink-third-node",
            name="RelinkThird",
            secret_hash="secret",
            node_referral_code="DSN-REF-THIRD-01",
            total_mined=0.0,
        )
    )
    await db_session.commit()
    res_override = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-THIRD-01"},
    )
    assert res_override.status_code == 200
    assert res_override.json()["referrerNodeUuid"] == "relink-third-node"
    assert res_override.json()["previousReferrerNodeUuid"] == "relink-inviter-node"

    # Cycle: volume -> third exists, so third -> volume must fail.
    # Re-link volume back to inviter first to set up volume -> inviter.
    res_back = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-volume-node", "referrer_code": "DSN-REF-RELINK-01"},
    )
    assert res_back.status_code == 200
    res_cycle = await admin_client.post(
        "/api/v1/hub/promo/admin/relink-node",
        json={"node_uuid": "relink-inviter-node", "referrer_code": "DSN-REF-VOL-01"},
    )
    assert res_cycle.status_code == 400
    assert "cycle" in res_cycle.json()["detail"].lower()


@pytest.mark.asyncio
async def test_promo_referrals_node_linked_flag(
    db_session: AsyncSession,
    authenticated_client_factory,
):
    """Referrals expose nodeUuid + nodeLinked: True only when the referral's
    node-level link points at the inviter (user-level invite alone = False)."""
    inviter = models.User(
        username="ref_inviter",
        email="ref_inviter@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-INV-001",
    )
    linked_user = models.User(
        username="ref_linked",
        email="ref_linked@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-LINKED-001",
        referred_by_user_id=None,
    )
    unlinked_user = models.User(
        username="ref_unlinked",
        email="ref_unlinked@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-UNLINKED-001",
    )
    db_session.add_all([inviter, linked_user, unlinked_user])
    await db_session.commit()
    await db_session.refresh(inviter)
    await db_session.refresh(linked_user)
    await db_session.refresh(unlinked_user)
    linked_user.referred_by_user_id = inviter.id
    unlinked_user.referred_by_user_id = inviter.id

    inviter_node = models.HubNode(
        node_uuid="ref-inviter-node",
        name="RefInviter",
        secret_hash="secret",
        node_referral_code="REF-INV-001",
        total_mined=0.0,
    )
    # Linked referral: node-level link points at inviter's node
    linked_node = models.HubNode(
        node_uuid="ref-linked-node",
        name="RefLinked",
        secret_hash="secret",
        node_referral_code="REF-LINKED-001",
        referrer_node_uuid="ref-inviter-node",
        total_mined=0.0,
    )
    # Unlinked referral: user-level invite only, node link missing
    unlinked_node = models.HubNode(
        node_uuid="ref-unlinked-node",
        name="RefUnlinked",
        secret_hash="secret",
        node_referral_code="REF-UNLINKED-001",
        total_mined=0.0,
    )
    db_session.add_all([inviter_node, linked_node, unlinked_node])
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(inviter)
    res = await client.get("/api/v1/hub/mining/referrals")
    assert res.status_code == 200
    by_name = {r["name"]: r for r in res.json()["referrals"]}
    assert by_name["ref_linked"]["nodeUuid"] == "ref-linked-node"
    assert by_name["ref_linked"]["nodeLinked"] is True
    assert by_name["ref_unlinked"]["nodeUuid"] == "ref-unlinked-node"
    assert by_name["ref_unlinked"]["nodeLinked"] is False


@pytest.mark.asyncio
async def test_promo_pending_trade_counts_as_activity_not_volume(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """A PENDING trade on an owned physical node sets hasActiveMining (liveness)
    but cannot satisfy the verified volume threshold (value gate)."""
    wallet = "0xdddddddddddddddddddddddddddddddddddddddd"
    user = models.User(
        username="promo_pending_activity",
        email="promo_pending_activity@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-PENDING-ACT",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Pending Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...dddd",
            exchange="bitget",
            is_active=True,
        )
    )
    now = datetime.now(timezone.utc)
    db_session.add(
        models.HubNode(
            node_uuid="pending-physical-node",
            name="PendingPhysical",
            secret_hash="secret",
            bitget_uid="uid_pending_act",
            wallet_address=wallet,
            node_referral_code="REF-PENDING-ACT",
            ip_address="198.51.100.88",
            last_ping=now,
            created_at=now - timedelta(days=20),
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=60000.0,
            exit_price=61200.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="pending-physical-node",
            verification_status="PENDING",
            is_verified=False,
            created_at=now - timedelta(days=1),
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    quest = next(q for q in res.json()["quests"] if q["questType"] == "node_runner")
    assert quest["requirements"]["totalVolume"] == 1500.0
    assert quest["requirements"]["verifiedVolume"] == 0.0
    assert quest["requirements"]["isVolumeVerifying"] is True
    assert quest["requirements"]["hasActiveMining"] is True
    assert quest["allRequirementsMet"] is False

    res_claim = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "node_runner"},
    )
    assert res_claim.status_code == 400
    assert "broker verification" in res_claim.json()["detail"].lower()


@pytest.mark.asyncio
async def test_stale_server_volume_returns_to_central(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Regression: the 48h freshness gate is load-bearing for the
    central/physical split. A server silent for 3 days is central again —
    its volume shows in quest 1 (never vanishes), quest 2 is empty with
    'not running'. (An 'ever pinged' rule would classify the whole network
    as physical since every registered node carries IP + ping.)"""
    wallet = "0xe1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e1e1"
    user = models.User(
        username="promo_stale_offline",
        email="promo_stale_offline@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-STALE-001",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Stale Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...stal",
            exchange="bitget",
            is_active=True,
        )
    )
    now = datetime.now(timezone.utc)
    db_session.add(
        models.HubNode(
            node_uuid="stale-offline-server",
            name="StaleOfflineServer",
            secret_hash="secret",
            bitget_uid="uid_stale_off",
            wallet_address=wallet,
            node_referral_code="REF-STALE-001",
            ip_address="203.0.113.45",
            # Last ping 3 days ago: offline -> central context again.
            last_ping=now - timedelta(days=3),
            created_at=now - timedelta(days=20),
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=60000.0,
            exit_price=61200.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="stale-offline-server",
            verification_status="VERIFIED",
            is_verified=True,
            created_at=now - timedelta(days=1),
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    data = res.json()
    quest1 = next(q for q in data["quests"] if q["questType"] == "api_volume")
    assert quest1["requirements"]["totalVolume"] == 1500.0
    assert quest1["requirements"]["verifiedVolume"] == 1500.0
    quest2 = next(q for q in data["quests"] if q["questType"] == "node_runner")
    reqs = quest2["requirements"]
    assert reqs["totalVolume"] == 0.0
    assert reqs["isPhysicalNode"] is False
    assert quest2["allRequirementsMet"] is False


@pytest.mark.asyncio
async def test_source_node_volume_counts_as_physical(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Volume mined THROUGH the physical server (source_node_uuid) counts for
    quest 2 even when attributed to the wallet node."""
    wallet = "0xa1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"
    user = models.User(
        username="promo_source_ctx",
        email="promo_source_ctx@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-SOURCE-001",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Source Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...srce",
            exchange="bitget",
            is_active=True,
        )
    )
    now = datetime.now(timezone.utc)
    db_session.add(
        models.HubNode(
            node_uuid="source-wallet-node",
            name="SourceWallet",
            secret_hash="secret",
            bitget_uid="uid_source_ctx",
            wallet_address=wallet,
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubNode(
            node_uuid="source-physical-server",
            name="SourcePhysical",
            secret_hash="secret",
            bitget_uid="uid_source_ctx",
            node_referral_code="REF-SOURCE-001",
            ip_address="198.51.100.99",
            last_ping=now,
            created_at=now - timedelta(days=20),
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=60000.0,
            exit_price=61200.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="source-wallet-node",
            source_node_uuid="source-physical-server",
            verification_status="VERIFIED",
            is_verified=True,
            created_at=now - timedelta(hours=12),
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    quest2 = next(q for q in res.json()["quests"] if q["questType"] == "node_runner")
    assert quest2["requirements"]["totalVolume"] == 1500.0
    assert quest2["requirements"]["verifiedVolume"] == 1500.0
    assert quest2["requirements"]["hasActiveMining"] is True


@pytest.mark.asyncio
async def test_trade_window_days_is_respected(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """trade_window_days from the quest config gates activity (not a hardcoded
    7 days): a 2-day-old trade is inactive under window=1."""
    quests = [dict(q) for q in (sample_campaign.quests or [])]
    for q in quests:
        if q.get("quest_type") == "node_runner":
            q["trade_window_days"] = 1
    sample_campaign.quests = quests
    sample_campaign.admin_only = False
    await db_session.commit()

    wallet = "0xb1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1"
    user = models.User(
        username="promo_window_cfg",
        email="promo_window_cfg@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-WINDOW-001",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Window Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...wind",
            exchange="bitget",
            is_active=True,
        )
    )
    now = datetime.now(timezone.utc)
    db_session.add(
        models.HubNode(
            node_uuid="window-physical-node",
            name="WindowPhysical",
            secret_hash="secret",
            bitget_uid="uid_window_cfg",
            wallet_address=wallet,
            node_referral_code="REF-WINDOW-001",
            ip_address="203.0.113.77",
            last_ping=now,
            created_at=now - timedelta(days=20),
            total_mined=0.0,
        )
    )
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=60000.0,
            exit_price=61200.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="window-physical-node",
            verification_status="VERIFIED",
            is_verified=True,
            created_at=now - timedelta(days=2),
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    quest = next(q for q in res.json()["quests"] if q["questType"] == "node_runner")
    assert quest["requirements"]["tradeWindowDays"] == 1
    # 2-day-old trade is outside the 1-day window.
    assert quest["requirements"]["hasActiveMining"] is False
    assert quest["allRequirementsMet"] is False


@pytest.mark.asyncio
async def test_admin_upsert_rejects_empty_quests(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
):
    """Guard against accidental campaign wipes: an upsert with zero quests is
    rejected instead of deleting every quest card for all users."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)
    res = await admin_client.post(
        "/api/v1/hub/promo/admin/campaigns",
        json={
            "id": "wipe_attempt",
            "name": "Wipe Attempt",
            "exchangeId": "bitget",
            "totalPool": 1000.0,
            "adminOnly": True,
            "isActive": False,
            "quests": [],
        },
    )
    assert res.status_code == 400


@pytest.mark.asyncio
async def test_paper_volume_never_feeds_quests(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Regression (paper in mining): PAPER sandbox fills must never count
    toward quest volume, activity or claims — only LIVE broker volume does."""
    wallet = "0xc1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1"
    user = models.User(
        username="promo_paper_excluded",
        email="promo_paper_excluded@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-PAPER-001",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    await db_session.commit()

    db_session.add(
        models.ApiKey(
            user_id=user.id,
            name="Paper Bitget Key",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            key_prefix="bg...papr",
            exchange="bitget",
            is_active=True,
        )
    )
    now = datetime.now(timezone.utc)
    db_session.add(
        models.HubNode(
            node_uuid="paper-physical-node",
            name="PaperPhysical",
            secret_hash="secret",
            bitget_uid="uid_paper_excl",
            wallet_address=wallet,
            node_referral_code="REF-PAPER-001",
            ip_address="203.0.113.99",
            last_ping=now,
            created_at=now - timedelta(days=20),
            total_mined=0.0,
        )
    )
    # LIVE report, still pending verification.
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=60000.0,
            exit_price=61200.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="paper-physical-node",
            verification_status="PENDING",
            is_verified=False,
            created_at=now - timedelta(hours=12),
        )
    )
    # PAPER report, verified, huge: must be invisible to quests.
    db_session.add(
        models.HubTelemetryReport(
            symbol="XRPUSDT",
            direction="LONG",
            entry_price=1.40,
            exit_price=1.41,
            trade_mode="PAPER",
            trade_volume_usdt=26610.0,
            exchange_id="bitget_futures",
            node_uuid="paper-physical-node",
            verification_status="VERIFIED",
            is_verified=True,
            created_at=now - timedelta(hours=11),
        )
    )
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    quest2 = next(q for q in res.json()["quests"] if q["questType"] == "node_runner")
    reqs = quest2["requirements"]
    assert reqs["totalVolume"] == 1500.0
    assert reqs["verifiedVolume"] == 0.0
    assert reqs["isVolumeVerifying"] is True
    assert reqs["hasActiveMining"] is True

    res_claim = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "node_runner"},
    )
    assert res_claim.status_code == 400
    assert "broker verification" in res_claim.json()["detail"].lower()


@pytest.mark.asyncio
async def test_promo_claims_export_admin(
    db_session: AsyncSession,
    promo_admin_user: models.User,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Verifies Thirdweb CSV export for promo claims with token IDs and auth."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    # Insert 3 test claims (one for each tier: telemetry_pass=0, api_volume=1, node_runner=2)
    node = models.HubNode(
        node_uuid="export-test-node",
        name="ExportNode",
        secret_hash="secret",
    )
    db_session.add(node)
    await db_session.commit()

    claim0 = models.PromoClaim(
        campaign_id=sample_campaign.id,
        quest_type="telemetry_pass",
        node_uuid=node.node_uuid,
        exchange_uid="UID-000",
        wallet_address="0x0000000000000000000000000000000000000001",
        reward_amount=10000.0,
        status="reserved",
    )
    claim1 = models.PromoClaim(
        campaign_id=sample_campaign.id,
        quest_type="api_volume",
        node_uuid=node.node_uuid,
        exchange_uid="UID-001",
        wallet_address="0x0000000000000000000000000000000000000002",
        reward_amount=5000.0,
        status="credited",
    )
    claim2 = models.PromoClaim(
        campaign_id=sample_campaign.id,
        quest_type="node_runner",
        node_uuid=node.node_uuid,
        exchange_uid="UID-002",
        wallet_address="0x0000000000000000000000000000000000000003",
        reward_amount=25000.0,
        status="credited",
    )
    db_session.add_all([claim0, claim1, claim2])
    await db_session.commit()

    # 1. Export via canonical route /api/v1/hub/promo/admin/claims/export
    res = await admin_client.get(
        f"/api/v1/hub/promo/admin/claims/export?campaign_id={sample_campaign.id}&format=thirdweb"
    )
    assert res.status_code == 200
    assert "text/csv" in res.headers.get("content-type", "")
    lines = res.text.strip().splitlines()
    assert lines[0] == "address,tokenId,quantity"
    assert "0x0000000000000000000000000000000000000001,0,1" in lines
    assert "0x0000000000000000000000000000000000000002,1,1" in lines
    assert "0x0000000000000000000000000000000000000003,2,1" in lines

    # 2. Export via legacy route /api/hub/promo/admin/claims/export (redirects to /api/v1/hub/...)
    res_legacy = await admin_client.get(
        f"/api/hub/promo/admin/claims/export?campaign_id={sample_campaign.id}"
    )
    assert res_legacy.status_code == 307
    assert "/api/v1/hub/promo/admin/claims/export" in res_legacy.headers.get(
        "location", ""
    )

    # 3. Export specific quest_type
    res_q0 = await admin_client.get(
        f"/api/v1/hub/promo/admin/claims/export?campaign_id={sample_campaign.id}&quest_type=telemetry_pass"
    )
    assert res_q0.status_code == 200
    q0_lines = res_q0.text.strip().splitlines()
    assert len(q0_lines) == 2
    assert q0_lines[1] == "0x0000000000000000000000000000000000000001,0,1"


@pytest.mark.asyncio
async def test_delete_promo_campaign_admin(
    monkeypatch,
    db_session: AsyncSession,
    promo_admin_user: models.User,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Admin-only endpoint to delete a campaign and its claims."""
    monkeypatch.setenv("IS_CENTRAL_HUB", "true")
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)

    # Add a claim referencing the campaign
    node = models.HubNode(
        node_uuid="node-to-delete-test",
        name="DeleteTestNode",
        secret_hash="secret",
    )
    db_session.add(node)
    await db_session.commit()

    claim = models.PromoClaim(
        campaign_id=sample_campaign.id,
        quest_type="telemetry_pass",
        node_uuid=node.node_uuid,
        exchange_uid="UID-DEL-1",
        wallet_address="0x0000000000000000000000000000000000000099",
        reward_amount=10000.0,
        status="credited",
    )
    db_session.add(claim)
    await db_session.commit()

    # Call DELETE endpoint
    res = await admin_client.delete(
        f"/api/v1/hub/promo/admin/campaigns/{sample_campaign.id}"
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True

    # Verify campaign and claims are removed from DB
    res_camp = await db_session.execute(
        select(models.PromoCampaign).where(
            models.PromoCampaign.id == sample_campaign.id
        )
    )
    assert res_camp.scalars().first() is None

    res_claim = await db_session.execute(
        select(models.PromoClaim).where(
            models.PromoClaim.campaign_id == sample_campaign.id
        )
    )
    assert res_claim.scalars().first() is None

    # Deleting non-existent returns 404
    res_404 = await admin_client.delete(
        "/api/v1/hub/promo/admin/campaigns/non_existent_id"
    )
    assert res_404.status_code == 404


@pytest.mark.asyncio
async def test_anti_fraud_casing_wallet_rejected(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """
    Verifies that claiming with mixed-case / checksummed wallet vs lowercase
    wallet is normalized and rejected with 409 Conflict.
    """
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)
    wallet_mixed = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"
    wallet_lower = wallet_mixed.lower()

    # Node 1 is registered with mixed-case wallet and trades
    node1 = models.HubNode(
        node_uuid="casing-node-1",
        name="Node1",
        secret_hash="secret",
        bitget_uid="uid_casing_1",
        wallet_address=wallet_mixed,
        total_mined=0.0,
    )
    db_session.add(node1)
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="casing-node-1",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    # Node 1 claims -> success
    res1 = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "casing-node-1"},
    )
    assert res1.status_code == 200

    # Node 2 with lowercase wallet tries to claim
    node1.wallet_address = None
    node2 = models.HubNode(
        node_uuid="casing-node-2",
        name="Node2",
        secret_hash="secret",
        bitget_uid="uid_casing_2",
        wallet_address=wallet_lower,
        total_mined=0.0,
    )
    db_session.add(node2)
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="casing-node-2",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    res2 = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "casing-node-2"},
    )
    assert res2.status_code == 409
    assert "already claimed" in res2.json()["detail"].lower()


@pytest.mark.asyncio
async def test_invalid_zero_address_wallet_rejected(
    db_session: AsyncSession,
    authenticated_client_factory,
    promo_admin_user: models.User,
    sample_campaign: models.PromoCampaign,
):
    """Verifies that an empty or zero EVM wallet address is rejected."""
    admin_client: AsyncClient = await authenticated_client_factory(promo_admin_user)
    zero_wallet = "0x0000000000000000000000000000000000000000"

    node = models.HubNode(
        node_uuid="zero-wallet-node",
        name="ZeroNode",
        secret_hash="secret",
        bitget_uid="uid_zero",
        wallet_address=zero_wallet,
        total_mined=0.0,
    )
    db_session.add(node)
    db_session.add(
        models.HubTelemetryReport(
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=50000.0,
            exit_price=51000.0,
            trade_mode="live",
            trade_volume_usdt=1500.0,
            exchange_id="bitget_futures",
            node_uuid="zero-wallet-node",
            verification_status="VERIFIED",
            is_verified=True,
        )
    )
    await db_session.commit()

    res = await admin_client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
        headers={"X-Node-UUID": "zero-wallet-node"},
    )
    assert res.status_code == 400
    assert "Invalid or empty EVM wallet address" in res.json()["detail"]


@pytest.mark.asyncio
async def test_non_node_quests_volume_deduction_on_claim(
    db_session: AsyncSession,
    authenticated_client_factory,
    sample_campaign: models.PromoCampaign,
):
    """Verify volume behavior between non-node quests:
    1. Before claiming, central volume is shared across both non-node quests.
    2. When one non-node quest is claimed, its volume stops at its threshold (e.g. 5,000),
       and the remaining volume (total - 5,000) is what counts for the second quest (e.g. 7,355 - 5,000 = 2,355).
    """
    wallet = "0x955d00000000000000000000000000000000b97f"
    user = models.User(
        username="promo_multi_quest_user",
        email="promo_multi_quest@example.com",
        hashed_password="somehashedpassword",
        is_active=True,
        role="user",
        referral_code="REF-MULTI-Q",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    sample_campaign.admin_only = False
    sample_campaign.quests = [
        {
            "quest_type": "telemetry_pass",
            "title": "DepthSight Genesis Pass",
            "reward": 10000.0,
            "total_slots": 500,
            "volume_threshold": 5000.0,
            "nft_token_id": 0,
        },
        {
            "quest_type": "api_volume",
            "title": "DepthSight Core Syndicate Pass",
            "reward": 25000.0,
            "total_slots": 150,
            "volume_threshold": 25000.0,
            "nft_token_id": 1,
        },
        {
            "quest_type": "node_runner",
            "title": "DepthSight Apex Syndicate Pass",
            "reward": 50000.0,
            "total_slots": 25,
            "volume_threshold": 50000.0,
            "nft_token_id": 2,
        },
    ]
    await db_session.commit()

    # User node & API key
    node = models.HubNode(
        node_uuid="multi-quest-node-1",
        name="CentralNode",
        secret_hash="secret",
        bitget_uid="6234323332",
        wallet_address=wallet,
        node_referral_code="REF-MULTI-Q",
        total_mined=0.0,
    )
    api_key = models.ApiKey(
        user_id=user.id,
        name="Multi Bitget Key",
        encrypted_api_key="enc_key",
        encrypted_api_secret="enc_secret",
        key_prefix="bg...6234",
        exchange="bitget",
        is_active=True,
    )
    db_session.add_all([node, api_key])

    # Add verified live central trade volume: $7,355.83
    trade = models.HubTelemetryReport(
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=50000.0,
        exit_price=51000.0,
        trade_mode="live",
        trade_volume_usdt=7355.83,
        exchange_id="bitget_futures",
        node_uuid="multi-quest-node-1",
        verification_status="VERIFIED",
        is_verified=True,
    )
    db_session.add(trade)
    await db_session.commit()

    client: AsyncClient = await authenticated_client_factory(user)

    # 1. Check status BEFORE claim:
    # Both non-node quests see the full 7355.83
    res = await client.get("/api/v1/hub/promo/status")
    assert res.status_code == 200
    data = res.json()
    q_genesis = next(q for q in data["quests"] if q["questType"] == "telemetry_pass")
    q_core = next(q for q in data["quests"] if q["questType"] == "api_volume")

    assert q_genesis["requirements"]["totalVolume"] == 7355.83
    assert q_genesis["requirements"]["verifiedVolume"] == 7355.83
    assert q_genesis["allRequirementsMet"] is True  # 7355.83 >= 5000.0
    assert q_genesis["isClaimed"] is False

    assert q_core["requirements"]["totalVolume"] == 7355.83
    assert q_core["requirements"]["verifiedVolume"] == 7355.83
    assert q_core["allRequirementsMet"] is False  # 7355.83 < 25000.0
    assert q_core["isClaimed"] is False

    # 2. Claim Genesis Pass ($5,000 threshold)
    claim_res = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "telemetry_pass"},
    )
    assert claim_res.status_code == 200

    # 3. Check status AFTER claim:
    # Genesis Pass should stop at 5000.0
    # Core Pass should have remaining volume: 7355.83 - 5000.0 = 2355.83!
    res_after = await client.get("/api/v1/hub/promo/status")
    assert res_after.status_code == 200
    data_after = res_after.json()
    q_genesis_after = next(
        q for q in data_after["quests"] if q["questType"] == "telemetry_pass"
    )
    q_core_after = next(
        q for q in data_after["quests"] if q["questType"] == "api_volume"
    )

    assert q_genesis_after["isClaimed"] is True
    assert q_genesis_after["requirements"]["totalVolume"] == 5000.0
    assert q_genesis_after["requirements"]["verifiedVolume"] == 5000.0

    assert q_core_after["isClaimed"] is False
    assert round(q_core_after["requirements"]["totalVolume"], 2) == 2355.83
    assert round(q_core_after["requirements"]["verifiedVolume"], 2) == 2355.83
    assert q_core_after["allRequirementsMet"] is False

    # 4. Attempting to claim Core Pass fails due to insufficient volume (2355.83 < 25000)
    claim_core_fail = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
    )
    assert claim_core_fail.status_code == 400
    assert "Volume requirement not met" in claim_core_fail.json()["detail"]
    assert "2,355.83" in claim_core_fail.json()["detail"]

    # 5. Add more volume: $23,000 more (total = 30,355.83)
    trade_2 = models.HubTelemetryReport(
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=50000.0,
        exit_price=51000.0,
        trade_mode="live",
        trade_volume_usdt=23000.0,
        exchange_id="bitget_futures",
        node_uuid="multi-quest-node-1",
        verification_status="VERIFIED",
        is_verified=True,
    )
    db_session.add(trade_2)
    await db_session.commit()

    # Core Pass now has 30355.83 - 5000 = 25355.83 >= 25000!
    res_boosted = await client.get("/api/v1/hub/promo/status")
    q_core_boosted = next(
        q for q in res_boosted.json()["quests"] if q["questType"] == "api_volume"
    )
    assert round(q_core_boosted["requirements"]["totalVolume"], 2) == 25355.83
    assert q_core_boosted["allRequirementsMet"] is True

    # Claim Core Pass succeeds!
    claim_core_ok = await client.post(
        "/api/v1/hub/promo/claim",
        json={"campaign_id": sample_campaign.id, "quest_type": "api_volume"},
    )
    assert claim_core_ok.status_code == 200

    # Both now claimed, Core stops at 25000
    res_final = await client.get("/api/v1/hub/promo/status")
    q_core_final = next(
        q for q in res_final.json()["quests"] if q["questType"] == "api_volume"
    )
    assert q_core_final["isClaimed"] is True
    assert q_core_final["requirements"]["totalVolume"] == 25000.0
