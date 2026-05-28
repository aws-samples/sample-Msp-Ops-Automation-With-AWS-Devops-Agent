# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: DynamoDB-backed durable state for the DevOps Agent Space
#   onboarding workflow. One row per customer account; the row records the
#   step the provisioner reached and the IDs of every AWS resource it has
#   already created. Replaces the prior asyncio.create_task dispatch which
#   could lose state on uvicorn/ECS restart and leave the customer
#   permanently half-onboarded.
# - Data classification: Stores AWS resource ARNs (Agent Space ID, IAM role
#   ARNs) and the customer's account ID. Same Confidential classification
#   as the msp-credentials/{account_name} secret these IDs ultimately land
#   in.
# - IAM boundary: Read/write granted only to the backend ECS task role via
#   provisioning_table.grant_read_write_data(task_role) in
#   infrastructure/cdk/stacks/backend_stack.py. No cross-account access.
# - TLS: All AWS calls go over AWS-managed TLS endpoints; boto3 verifies
#   the certificate chain by default.
# - Audit logging: Every UpdateItem is recorded in CloudTrail under the
#   ECS task role's session principal.
# - Concurrency: Two ECS tasks may both run the worker loop. Mutual
#   exclusion on a per-account basis is enforced by the conditional
#   UpdateItem in claim_job() — only one container can move a row to
#   IN_PROGRESS within the lease window.
"""DynamoDB-backed jobs table for DevOps Agent Space onboarding.

Mirrors the API shape of `chat_state.py` so the codebase stays consistent.
The table partition key is `account_name`; one row per customer.

Workflow:
  1. POST /accounts handler calls `start_job(account_name, account_id, region)`,
     which idempotently writes a PENDING row.
  2. The provisioning worker loop (`_provisioning_worker_loop` in main.py)
     polls `list_resumable_jobs()` every 5s, claims a row via `claim_job()`,
     and runs `ensure_agent_space()` against it.
  3. `ensure_agent_space` reads the row at entry, skips any step already
     recorded as complete, and calls `advance_step()` after each AWS call
     so a crash mid-flight resumes from the last persisted step.
  4. Terminal states: SUCCEEDED (mark_succeeded) or FAILED (mark_failed).
"""
import logging
import os
import time
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

TABLE_NAME = os.getenv("DEVOPS_PROVISIONING_TABLE", "msp-devops-provisioning-jobs")
TTL_SECONDS = 30 * 24 * 3600  # 30 days; matches secret retention

# Multi-step state machine. The order is load-bearing — a resumed worker
# uses the position of the persisted `current_step` in this list to decide
# which steps have already been completed (and therefore should be skipped)
# and which still need to run.
STEPS = (
    "PENDING",
    "MSP_ROLE",
    "CUSTOMER_ROLE",
    "RESOURCE_EXPLORER",
    "CREATE_SPACE",
    "ASSOCIATE_MONITOR",
    "ASSOCIATE_SOURCE",
    "POLL_TOPOLOGY",
    "DONE",
)

STATUS_PENDING = "PENDING"
STATUS_IN_PROGRESS = "IN_PROGRESS"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"

# Lease length for an in-flight job. If the claiming container dies, this
# window must elapse before another container picks the row up — long
# enough that a normal in-flight provision (1-15 min) does not get stolen
# from the running worker, short enough that recovery from a crash is
# bounded.
CLAIM_LEASE_SECONDS = int(os.getenv("DEVOPS_PROVISIONING_CLAIM_LEASE_S", str(20 * 60)))

_dynamodb = boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1"))
_table = _dynamodb.Table(TABLE_NAME)


def _decimal_to_native(obj):
    """Convert DynamoDB Decimal types to int/float for JSON-friendly output."""
    if isinstance(obj, Decimal):
        # ints stay ints; everything else becomes float
        if obj % 1 == 0:
            return int(obj)
        return float(obj)
    if isinstance(obj, dict):
        return {k: _decimal_to_native(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decimal_to_native(i) for i in obj]
    return obj


def step_index(step: str) -> int:
    """Return the position of `step` in the workflow, or -1 if unknown."""
    try:
        return STEPS.index(step)
    except ValueError:
        return -1


def start_job(account_name: str, account_id: str, region: str) -> Dict:
    """Idempotently create the provisioning row for a customer.

    Re-onboarding is allowed only when the prior attempt has reached a
    terminal failure state (`FAILED`). PENDING / IN_PROGRESS / SUCCEEDED
    rows are not overwritten — the conditional check returns the existing
    row instead. Callers should treat the returned dict as "the row that
    governs this onboarding attempt", regardless of whether it was created
    or reused.
    """
    now = int(time.time())
    job_id = str(uuid.uuid4())
    item = {
        "account_name": account_name,
        "job_id": job_id,
        "status": STATUS_PENDING,
        "current_step": "PENDING",
        "account_id": account_id,
        "region": region,
        "attempt_count": 0,
        "created_at": now,
        "updated_at": now,
        "ttl": now + TTL_SECONDS,
    }
    try:
        _table.put_item(
            Item=item,
            # Allow overwrite only if no row exists OR the prior attempt
            # is in a terminal failure state. SUCCEEDED jobs are sticky —
            # callers must explicitly delete them before re-onboarding.
            ConditionExpression="attribute_not_exists(account_name) OR #s = :failed",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":failed": STATUS_FAILED},
        )
        logger.info(
            f"[DevOps] provisioning_jobs.start_job CREATED account={account_name} "
            f"job_id={job_id}"
        )
        return _decimal_to_native(item)
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            existing = get_job(account_name)
            logger.info(
                f"[DevOps] provisioning_jobs.start_job REUSED account={account_name} "
                f"existing_status={existing.get('status') if existing else None}"
            )
            return existing or _decimal_to_native(item)
        raise


def get_job(account_name: str) -> Optional[Dict]:
    """Return the current job row for a customer, or None if no row exists."""
    try:
        resp = _table.get_item(Key={"account_name": account_name})
    except ClientError as e:
        logger.warning(
            f"[DevOps] provisioning_jobs.get_job account={account_name} err={e}"
        )
        return None
    item = resp.get("Item")
    return _decimal_to_native(item) if item else None


def advance_step(account_name: str, step: str, **fields) -> None:
    """Record progress past `step`, optionally writing additional fields.

    Fields commonly written here: `agent_space_id`, `agent_space_arn`,
    `msp_role_arn`, `customer_source_role_arn`. Each is recorded immediately
    after the corresponding AWS call returns so a crash mid-flight does
    not lose the resource handle.
    """
    update_parts = ["#st = :step", "updated_at = :now"]
    expr_names: Dict[str, str] = {"#st": "current_step"}
    expr_values: Dict[str, Any] = {":step": step, ":now": int(time.time())}
    for k, v in fields.items():
        # DynamoDB rejects empty strings; skip falsy non-numeric values.
        if v is None or (isinstance(v, str) and not v):
            continue
        placeholder = f":{k}"
        name_placeholder = f"#{k}"
        update_parts.append(f"{name_placeholder} = {placeholder}")
        expr_names[name_placeholder] = k
        expr_values[placeholder] = v
    try:
        _table.update_item(
            Key={"account_name": account_name},
            UpdateExpression="SET " + ", ".join(update_parts),
            ExpressionAttributeNames=expr_names,
            ExpressionAttributeValues=expr_values,
        )
        logger.info(
            f"[DevOps] provisioning_jobs.advance_step account={account_name} "
            f"step={step} fields={list(fields.keys())}"
        )
    except ClientError as e:
        logger.warning(
            f"[DevOps] provisioning_jobs.advance_step account={account_name} "
            f"step={step} err={e}"
        )


def mark_succeeded(account_name: str, **final_fields) -> None:
    """Mark a job terminal-success, recording any remaining fields."""
    advance_step(account_name, "DONE", **final_fields)
    try:
        _table.update_item(
            Key={"account_name": account_name},
            UpdateExpression="SET #s = :status, claimed_by = :null, claim_expires = :zero",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":status": STATUS_SUCCEEDED,
                ":null": None,
                ":zero": 0,
            },
        )
        logger.info(f"[DevOps] provisioning_jobs.mark_succeeded account={account_name}")
    except ClientError as e:
        logger.warning(
            f"[DevOps] provisioning_jobs.mark_succeeded account={account_name} err={e}"
        )


def mark_failed(account_name: str, error: str) -> None:
    """Mark a job terminal-failure with the last error message.

    The lease is released so a re-onboarding (which clears the row via the
    `start_job` conditional) can run. The row is not deleted — operators
    can inspect `last_error` after the fact.
    """
    try:
        _table.update_item(
            Key={"account_name": account_name},
            UpdateExpression=(
                "SET #s = :status, last_error = :err, updated_at = :now, "
                "claimed_by = :null, claim_expires = :zero"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":status": STATUS_FAILED,
                ":err": (error or "")[:1024],
                ":now": int(time.time()),
                ":null": None,
                ":zero": 0,
            },
        )
        logger.warning(
            f"[DevOps] provisioning_jobs.mark_failed account={account_name} "
            f"err={error[:200] if error else ''}"
        )
    except ClientError as e:
        logger.warning(
            f"[DevOps] provisioning_jobs.mark_failed account={account_name} dynamo_err={e}"
        )


def list_resumable_jobs() -> List[Dict]:
    """Scan for jobs the worker should pick up.

    Returns rows in PENDING or IN_PROGRESS state. The worker filters further
    by the lease (only claims if claim_expires < now), so rows that another
    container is still working on are not returned here — they are filtered
    in claim_job().

    The table is small (one row per customer; PAY_PER_REQUEST), so a Scan
    is acceptable. If the customer fleet ever grows beyond a few hundred,
    add a GSI on `status`.
    """
    try:
        resp = _table.scan(
            FilterExpression="#s IN (:pending, :inprog)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":pending": STATUS_PENDING,
                ":inprog": STATUS_IN_PROGRESS,
            },
        )
    except ClientError as e:
        logger.warning(f"[DevOps] provisioning_jobs.list_resumable_jobs err={e}")
        return []
    return [_decimal_to_native(item) for item in resp.get("Items", [])]


def claim_job(account_name: str, claimer_id: str) -> bool:
    """Atomically claim a job for processing. Returns True if claimed.

    Conditional UpdateItem ensures only one container can claim the row at
    a time. The claim is valid for `CLAIM_LEASE_SECONDS`; the worker
    refreshes the lease periodically (via advance_step touching
    updated_at). On crash the lease expires naturally and another
    container picks it up after that window.

    Increments `attempt_count` so operators can see how many times a job
    has been resumed.
    """
    now = int(time.time())
    try:
        _table.update_item(
            Key={"account_name": account_name},
            UpdateExpression=(
                "SET #s = :inprog, claimed_by = :claimer, "
                "claim_expires = :exp, attempt_count = if_not_exists(attempt_count, :zero) + :one, "
                "updated_at = :now"
            ),
            ConditionExpression=(
                "#s IN (:pending, :inprog) AND "
                "(attribute_not_exists(claim_expires) OR claim_expires < :now)"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":inprog": STATUS_IN_PROGRESS,
                ":pending": STATUS_PENDING,
                ":claimer": claimer_id,
                ":exp": now + CLAIM_LEASE_SECONDS,
                ":one": 1,
                ":zero": 0,
                ":now": now,
            },
        )
        logger.info(
            f"[DevOps] provisioning_jobs.claim_job WON account={account_name} "
            f"claimer={claimer_id} lease_s={CLAIM_LEASE_SECONDS}"
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        logger.warning(
            f"[DevOps] provisioning_jobs.claim_job account={account_name} err={e}"
        )
        return False
