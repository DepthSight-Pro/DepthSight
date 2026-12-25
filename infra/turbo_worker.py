"""AWS worker entry point, also used by revision-pinned task definitions."""

import asyncio
import json
import logging
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

from infra.aws.compute import current_execution_ref


async def main(task_id):
    # Some shared application imports initialize security helpers. Research tasks
    # use process-local keys and never receive the Hub signing or encryption keys.
    from cryptography.fernet import Fernet

    if (
        os.getenv("HUB_COMPUTE_STRICT_ROLE") == "true"
        and os.getenv("POSTGRES_USER") != "depthsight_research"
    ):
        raise ValueError("Configure the dedicated research database role")
    os.environ["JWT_SECRET_KEY"] = secrets.token_urlsafe(48)
    os.environ["CONFIRMATION_SECRET_KEY"] = secrets.token_urlsafe(48)
    os.environ["API_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
    from infra.compute_worker import run

    try:
        execution_ref = await asyncio.to_thread(current_execution_ref)
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("ECS task metadata is unavailable")
        execution_ref = None
    credentials = os.environ.pop("CLOUD_VERTEX_CREDENTIALS_JSON", "")
    if not credentials:
        await run(task_id, execution_ref)
        return
    with TemporaryDirectory(prefix="depthsight-vertex-") as scratch:
        path = Path(scratch) / "credentials.json"
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "w",
            encoding="utf-8",
        ) as stream:
            try:
                document = json.loads(credentials)
            except ValueError:
                raise ValueError(
                    "The configured Vertex credentials are not valid JSON"
                ) from None
            if (
                not isinstance(document, dict)
                or document.get("type") != "service_account"
            ):
                raise ValueError("Configure a Vertex service account credential")
            json.dump(document, stream)
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(path)
        try:
            await run(task_id, execution_ref)
        finally:
            os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main(UUID(sys.argv[1]).hex))
