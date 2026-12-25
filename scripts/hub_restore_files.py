"""Restore only DepthSight state files from a verified hub_backup.sh archive."""

import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
from tempfile import TemporaryDirectory

DIRECTORIES = {"data", "data_storage", "L2_data"}
FILES = {".env", "gcp_key.json"}
RECEIPT = ".aws-file-restore.sha256"


def restore_files(backup, target):
    backup, target = backup.resolve(strict=True), target.resolve(strict=True)
    subprocess.run(
        ["sha256sum", "--strict", "--check", "SHA256SUMS"], cwd=backup, check=True
    )
    archive = backup / "files.tar.gz"
    with archive.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    receipt = target / RECEIPT
    if receipt.is_symlink():
        raise ValueError("Invalid restore receipt")
    if receipt.exists() and receipt.read_text().strip() == digest:
        return
    existing = [name for name in DIRECTORIES | FILES if os.path.lexists(target / name)]
    if existing or receipt.exists():
        raise ValueError("The target already has state: " + ", ".join(sorted(existing)))
    with TemporaryDirectory(prefix=".aws-restore-", dir=target) as temporary:
        staging = Path(temporary)
        with tarfile.open(archive, "r:gz") as saved:
            for member in saved:
                path = PurePosixPath(member.name)
                if not path.parts or path.is_absolute() or ".." in path.parts:
                    raise ValueError("Invalid member in the backup archive")
                top = path.parts[0]
                if top not in DIRECTORIES and not (
                    top in FILES and len(path.parts) == 1
                ):
                    continue
                if not member.isfile() and not (top in DIRECTORIES and member.isdir()):
                    raise ValueError(
                        "A backup state member must be a regular file or directory"
                    )
                if len(path.parts) == 1 and top in DIRECTORIES and not member.isdir():
                    raise ValueError(f"Expected a directory for {top}")
                saved.extract(member, path=staging, filter="data")
        if not (staging / ".env").is_file():
            raise ValueError("The archive does not contain the original .env")
        (staging / ".env").chmod(0o600)
        if (staging / "gcp_key.json").exists():
            credentials = staging / "gcp_key.json"
            credentials.chmod(0o600)
            os.chown(credentials, 1000, 1000)
        for directory in DIRECTORIES:
            state = staging / directory
            if state.exists():
                for nested in state.rglob("*"):
                    os.chown(nested, 1000, 1000)
                os.chown(state, 1000, 1000)
        for path in staging.iterdir():
            path.rename(target / path.name)
        receipt.write_text(digest + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    restore_files(args.backup, args.target)


if __name__ == "__main__":
    main()
