"""Import-boundary checks that never reload packages in the pytest interpreter."""

from pathlib import Path
import subprocess
import sys
from textwrap import dedent


def _assert_fresh_import(script: str) -> None:
    # Re-importing a package in pytest creates a new parent module, while
    # cached children and existing references still point at the old one.
    # Restoring sys.modules by itself doesn't repair those package attributes.
    result = subprocess.run(
        [sys.executable, "-c", dedent(script)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, (
        f"Fresh interpreter exited with status {result.returncode}:"
        f"\n{result.stdout}{result.stderr}"
    )


def test_exchanges_common_does_not_import_ccxt():
    _assert_fresh_import(
        """
        import sys

        from bot_module.exchanges.common import (
            normalize_exchange_id,
            exchange_settings_key,
            is_binance_exchange,
        )

        assert normalize_exchange_id("binance") == "binance"
        assert normalize_exchange_id("bybit") == "bybit_linear"
        assert exchange_settings_key("bybit_futures") == "bybit_linear"
        assert is_binance_exchange("binance_futures") is True
        assert is_binance_exchange("bybit_linear") is False

        assert "ccxt" not in sys.modules
        assert "bot_module.exchanges.factory" not in sys.modules
        assert "bot_module.exchanges.ccxt_executor" not in sys.modules
        """
    )


def test_celery_app_does_not_import_tasks():
    _assert_fresh_import(
        """
        import sys

        from api.celery_app import (
            celery_app,
            _simulation_inspector_state_key,
        )

        assert celery_app is not None
        assert (
            _simulation_inspector_state_key("test_task")
            == "simulation-inspector:test_task"
        )
        assert "tasks" not in sys.modules
        """
    )
