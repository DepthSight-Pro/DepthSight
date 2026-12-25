"""Single-use Data Pipeline process without Hub database, Redis or AWS credentials."""

import argparse
from base64 import b64encode
from hashlib import file_digest
import os
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.error import HTTPError

from infra.aws.compute import current_execution_ref
from infra.history_pipeline import stage_history
from infra.job_worker_client import JobWorkerClient
from infra.pipeline_execution import CAPABILITY_PURPOSE


class PipelineClient(JobWorkerClient):
    scheme = "s3"

    def __init__(self, origin, task_id, ref, token):
        super().__init__(origin, CAPABILITY_PURPOSE, task_id, ref, token)
        self.prefix = f"candidates/{task_id}/"
        self.progress = 0

    def upload(self, bucket, key, file):
        self.write_object(key.removeprefix(self.prefix), file)

    def upload_with_sha256(self, bucket, key, file):
        with file.open("rb") as stream:
            checksum = b64encode(file_digest(stream, "sha256").digest()).decode("ascii")
        self.write_object(key.removeprefix(self.prefix), file, checksum=checksum)
        return checksum

    def report(self, progress, _message=None):
        self.progress = max(self.progress, progress)
        self.call("progress", progress=self.progress)


def main():
    from bot_module.cloud_history import CandleArchive

    parser = argparse.ArgumentParser()
    parser.add_argument("task_id")
    task_id = parser.parse_args().task_id
    ref = current_execution_ref()
    if not ref:
        raise RuntimeError("Pipeline requires an ECS execution identity")
    client = PipelineClient(
        os.environ["PIPELINE_HUB_ORIGIN"],
        task_id,
        ref,
        os.environ["PIPELINE_JOB_TOKEN"],
    )
    wait = Event()
    for attempt in range(24):
        try:
            claim = client.call("claim")
            break
        except HTTPError as exc:
            if exc.code != 409 or attempt == 23:
                raise
            wait.wait(3)
    params = claim["params"]
    os.environ["CLOUD_HISTORY_PIPELINE_BUCKET"] = claim["bucket"]
    os.environ["CLOUD_HISTORY_PIPELINE_MAX_MIB"] = str(claim["max_mib"])

    def heartbeat():
        while not wait.wait(15):
            try:
                client.report(client.progress)
            except OSError:
                # The dispatcher closes jobs when the heartbeat expires.
                continue

    pulse = Thread(target=heartbeat, daemon=True)
    pulse.start()
    try:
        with TemporaryDirectory(prefix="depthsight-input-") as folder:
            archive = CandleArchive.for_job(client, folder, 8 * 1024**3)
            stage_history(task_id, params, client.report, store=client, archive=archive)
        client.call("complete")
    finally:
        wait.set()
        pulse.join(timeout=1)


if __name__ == "__main__":
    main()
