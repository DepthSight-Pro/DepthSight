import json
import os
from datetime import date
from pathlib import Path
import shutil
import subprocess

from celery import Celery
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from infra.celery_app import compact_task_routes


@pytest.mark.parametrize("compact", [False, True])
def test_task_routing_retains_legacy_default(monkeypatch, compact):
    monkeypatch.setenv("CELERY_SPLIT_QUEUES", str(compact).lower())
    with Celery("routing-test", broker="memory://", set_as_current=False) as app:
        app.conf.task_routes = compact_task_routes()
        router = app.amqp.router
        for task, expected in {
            "tasks.process_mining_epoch": "hub-core",
            "tasks.check_expired_subscriptions": "hub-core",
            "run_backtest_task": "hub-compute",
            "run_genetic_search_task": "hub-compute",
            "tasks.train_model": "hub-compute",
            "unknown_extension_task": "celery",
        }.items():
            assert router.route({}, task)["queue"].name == (
                expected if compact else "celery"
            )


def test_compact_compose_services_and_dependencies(tmp_path):
    if (
        not shutil.which("docker")
        or subprocess.run(
            ["docker", "compose", "version"], capture_output=True
        ).returncode
    ):
        pytest.skip("Docker Compose CLI unavailable")
    root = Path(__file__).resolve().parents[1]
    for name in ("docker-compose.yml", "docker-compose.hub.yml"):
        shutil.copyfile(root / name, tmp_path / name)
    (tmp_path / ".env").write_text("POSTGRES_USER=test\nPOSTGRES_DB=test\n")
    command = [
        "docker",
        "compose",
        "-f",
        "docker-compose.yml",
        "-f",
        "docker-compose.hub.yml",
    ]
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("HUB_", "COMPOSE_", "AWS_"))
    }

    def services(*profiles):
        result = subprocess.run(
            [*command, *profiles, "config", "--format", "json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=True,
        )
        return json.loads(result.stdout)["services"]

    core = services()
    assert {
        "api",
        "websocket",
        "frontend",
        "pwa",
        "migrate",
        "celery_beat",
    } <= core.keys()
    assert {"bot", "market_data", "redis-market", "compute"}.isdisjoint(core)
    assert core["api"]["environment"]["ORACLE_PRELOAD"] == "false"
    assert core["api"]["environment"]["POSTGRES_HOST"] == "postgres"
    assert (
        core["api"]["depends_on"]["migrate"]["condition"]
        == "service_completed_successfully"
    )
    assert "hub-core" in core["celery_worker"]["command"]
    optional = services("--profile", "compute", "--profile", "live")
    assert {"bot", "market_data", "redis-market", "compute"} <= optional.keys()
    assert {"postgres", "redis", "mcp-memory", "migrate"} <= optional["compute"][
        "depends_on"
    ].keys()
    assert "hub-compute,celery" in optional["compute"]["command"]
    live_cloud = services("--profile", "cloud-compute", "--profile", "live")
    mebibyte = 1024**2
    assert int(live_cloud["market_data"]["mem_limit"]) == 512 * mebibyte
    steady_limit = sum(
        int(service["mem_limit"])
        for name, service in live_cloud.items()
        if name != "migrate"
    )
    assert steady_limit <= (4096 - 640) * mebibyte


def test_public_compose_from_example_uses_only_single_server_services(tmp_path):
    if (
        not shutil.which("docker")
        or subprocess.run(
            ["docker", "compose", "version"], capture_output=True
        ).returncode
    ):
        pytest.skip("Docker Compose CLI unavailable")
    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / "docker-compose.yml", tmp_path / "docker-compose.yml")
    shutil.copyfile(root / ".env.example", tmp_path / ".env")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COMPOSE_", "HUB_COMPUTE_", "AWS_"))
    }
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=True,
    )
    services = json.loads(result.stdout)["services"]
    assert {
        "api",
        "websocket",
        "frontend",
        "pwa",
        "caddy",
        "postgres",
        "redis",
        "celery_worker",
        "celery_beat",
        "bot",
        "market_data",
        "redis-market",
        "mcp-memory",
    } <= services.keys()
    assert {"compute", "compute-control", "migrate"}.isdisjoint(services)
    assert services["api"]["environment"]["HUB_COMPUTE_MODE"] == "local"
    assert services["api"]["environment"]["IS_CENTRAL_HUB"] == "false"
    assert "-Q" not in services["celery_worker"]["command"]


async def test_settlement_switch_does_not_open_transaction(monkeypatch):
    from tasks import _async_process_mining_epoch

    monkeypatch.setenv("MINING_SETTLEMENT_ENABLED", "false")

    def unexpected_session():
        pytest.fail("Disabled settlement tried to connect to the database")

    monkeypatch.setattr("api.database.get_isolated_worker_session", unexpected_session)
    assert (
        await _async_process_mining_epoch(force_yesterday_date=date(2026, 1, 1))
        is False
    )


async def test_postgres_settlement_lock_spans_epoch_dates():
    from tasks import _acquire_epoch_lock

    dsn = os.getenv("HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set HUB_TEST_POSTGRES_DSN for a disposable PostgreSQL database")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as first, sessions() as second:
            assert await _acquire_epoch_lock(first, date(2026, 1, 1))
            assert not await _acquire_epoch_lock(second, date(2026, 1, 2))
            await first.rollback()
            assert await _acquire_epoch_lock(second, date(2026, 1, 2))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("rollback", [False, True])
async def test_legacy_verifier_commit_is_owned_by_settlement(backend, rollback):
    from tasks import _acquire_epoch_lock, _verify_trades_in_settlement

    dsn = (
        os.getenv("HUB_TEST_POSTGRES_DSN")
        if backend == "postgres"
        else "sqlite+aiosqlite://"
    )
    if not dsn:
        pytest.skip("Set HUB_TEST_POSTGRES_DSN for a disposable PostgreSQL database")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine)

    async def legacy_verify(db, start, end):
        await db.execute(text("UPDATE audit_h8_report SET verification = 'VERIFIED'"))
        await db.commit()

    try:
        async with engine.connect() as connection:
            await connection.execute(
                text("CREATE TEMP TABLE audit_h8_report (verification VARCHAR)")
            )
            await connection.execute(
                text("INSERT INTO audit_h8_report VALUES ('PENDING')")
            )
            await connection.commit()
            async with sessions(bind=connection) as settlement:
                if backend == "sqlite":
                    # The SQLite driver otherwise may defer BEGIN until after SAVEPOINT.
                    await settlement.execute(text("BEGIN"))
                else:
                    assert await _acquire_epoch_lock(settlement, date(2026, 1, 1))
                outer = settlement.get_transaction()
                await _verify_trades_in_settlement(
                    settlement, legacy_verify, None, None
                )
                assert settlement.get_transaction() is outer
                assert (
                    await settlement.scalar(
                        text("SELECT verification FROM audit_h8_report")
                    )
                    == "VERIFIED"
                )
                if backend == "postgres":
                    async with sessions() as competitor:
                        assert not await _acquire_epoch_lock(
                            competitor, date(2026, 1, 1)
                        )
                if rollback:
                    await settlement.rollback()
                else:
                    await settlement.commit()
            assert await connection.scalar(
                text("SELECT verification FROM audit_h8_report")
            ) == ("PENDING" if rollback else "VERIFIED")
    finally:
        await engine.dispose()
