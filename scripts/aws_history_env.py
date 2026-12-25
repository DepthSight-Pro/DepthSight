"""Synchronize revision pins from a reviewed history activation receipt."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile


def history_env_update(source, receipt, component):
    activation = receipt["activation"]
    if activation.get("status") not in {"active", "already_active"}:
        raise ValueError("A completed history activation receipt is required")
    stack, account, region = (activation[key] for key in ("stack", "account", "region"))
    revision = activation["outputs"]["ComputeTaskDefinition"]
    version = receipt["version"]
    if not (
        re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]{0,47}", stack)
        and re.fullmatch(r"[0-9]{12}", account)
        and re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", region)
        and re.fullmatch(r"[a-f0-9]{64}", receipt["digest"])
        and version == f"overlay-{receipt['digest'][:32]}"
        and re.fullmatch(
            rf"arn:aws(?:-[a-z]+)*:ecs:{re.escape(region)}:{account}:task-definition/{re.escape(stack)}-compute:[1-9][0-9]*",
            revision,
        )
    ):
        raise ValueError("Invalid history activation deployment or revision")
    updates = {"HUB_ECS_TASK_DEFINITION": revision}
    if component == "hub":
        deployment_key, version_key = "HUB_ECS_DEPLOYMENT_ID", "CLOUD_HISTORY_VERSION"
        updates[version_key] = version
    elif component == "enterprise":
        deployment_key, version_key = "HUB_ENTERPRISE_DEPLOYMENT", None
    else:
        raise ValueError("Unknown history deployment component")
    keys = {"AWS_REGION", deployment_key, *updates}
    values, indexes = {}, {}
    lines = source.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = re.match(
            r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*(?:\r?\n)?$", line
        )
        if not match or match[1] not in keys:
            continue
        key, value = match.groups()
        if key in values:
            raise ValueError(f"Ambiguous environment setting {key}")
        values[key], indexes[key] = value.strip("'\""), index
    if (
        keys != values.keys()
        or values["AWS_REGION"] != region
        or values[deployment_key] != stack
    ):
        raise ValueError("The environment does not match the reviewed AWS deployment")
    previous_revision = values["HUB_ECS_TASK_DEFINITION"]
    if not re.fullmatch(
        rf"{re.escape(revision.rsplit(':', 1)[0])}:[1-9][0-9]*", previous_revision
    ):
        raise ValueError("The previous revision belongs to another AWS task family")
    if int(previous_revision.rsplit(":", 1)[1]) > int(revision.rsplit(":", 1)[1]):
        raise ValueError("The environment already references a newer task definition")
    if version_key and values[version_key] not in {version, activation["base"]}:
        raise ValueError("The Hub history version changed since publication")
    for key, value in updates.items():
        if values[key] != value:
            index = indexes[key]
            ending = (
                "\r\n"
                if lines[index].endswith("\r\n")
                else "\n"
                if lines[index].endswith("\n")
                else ""
            )
            lines[index] = f"{key}={value}{ending}"
    return "".join(lines), updates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--component", required=True, choices=("hub", "enterprise"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        metadata = args.env.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Use the prepared regular deployment environment file")
        source = args.env.read_bytes().decode()
        receipt = json.loads(args.receipt.read_bytes())
        content, updates = history_env_update(source, receipt, args.component)
        if args.apply and source != content:
            with NamedTemporaryFile(
                dir=args.env.parent, prefix=".history-env-", delete=False
            ) as stream:
                temp = Path(stream.name)
                try:
                    stream.write(content.encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                    if hasattr(os, "fchown"):
                        os.fchown(stream.fileno(), metadata.st_uid, metadata.st_gid)
                    os.chmod(temp, stat.S_IMODE(metadata.st_mode))
                except BaseException:
                    stream.close()
                    temp.unlink(missing_ok=True)
                    raise
            try:
                current = args.env.lstat()
                if (
                    current.st_dev,
                    current.st_ino,
                    current.st_mtime_ns,
                    current.st_mode,
                ) != (
                    metadata.st_dev,
                    metadata.st_ino,
                    metadata.st_mtime_ns,
                    metadata.st_mode,
                ) or args.env.read_bytes().decode() != source:
                    raise ValueError("The environment changed during activation")
                os.replace(temp, args.env)
            finally:
                temp.unlink(missing_ok=True)
        print(
            json.dumps(
                {"applied": args.apply, "changed": source != content, "pins": updates}
            )
        )
    except (OSError, TypeError, KeyError, ValueError) as exc:
        parser.exit(1, f"History configuration failed: {exc}\n")


if __name__ == "__main__":
    main()
