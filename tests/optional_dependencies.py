"""Dependency gates for tests also collected by the public repository."""

from importlib import import_module

import pytest


def require_optional_package(name: str, *, allow_module_level: bool = False):
    """Skip only when the named optional provider is absent, not when broken."""
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        pytest.skip(
            f"Optional test dependency {name!r} is not installed",
            allow_module_level=allow_module_level,
        )
