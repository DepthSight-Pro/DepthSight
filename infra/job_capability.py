"""Domain-separated bearer capabilities for finite compute executions."""

import hashlib
import hmac
import re


def issue_job_token(purpose, task_id, secret):
    if not re.fullmatch(r"[0-9a-f]{32}", task_id) or len(secret) < 32:
        raise ValueError("Invalid job capability configuration")
    return hmac.new(
        secret.encode(), f"{purpose}:v1:{task_id}".encode(), hashlib.sha256
    ).hexdigest()


def accepts_job_token(purpose, task_id, secret, authorization):
    try:
        expected = issue_job_token(purpose, task_id, secret)
    except ValueError:
        return False
    return hmac.compare_digest(f"Bearer {expected}".encode(), authorization.encode())
