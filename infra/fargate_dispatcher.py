"""AWS dispatcher entry point, retained for existing compute-control images."""

import asyncio
import logging
import os

from infra.aws.compute import FargateProvider, launch_config_from_env
from infra.compute_dispatcher import run_dispatcher


async def main():
    provider_name = os.getenv("HUB_COMPUTE_PROVIDER", "aws")
    if provider_name == "enterprise-v1":
        from infra.enterprise import EnterpriseClient, EnterpriseComputeProvider

        provider = EnterpriseComputeProvider(EnterpriseClient.from_env())
        settings = provider.launch_config()
        if version := os.getenv("CLOUD_HISTORY_VERSION"):
            settings["historyVersion"] = version
        await run_dispatcher(settings, provider)
        return
    if provider_name != "aws":
        raise ValueError("Unknown Hub compute provider")
    try:
        settings = launch_config_from_env()
    except (KeyError, ValueError) as exc:
        logging.getLogger(__name__).error("New cloud launches disabled: %s", exc)
        settings = None
    await run_dispatcher(settings, FargateProvider())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
