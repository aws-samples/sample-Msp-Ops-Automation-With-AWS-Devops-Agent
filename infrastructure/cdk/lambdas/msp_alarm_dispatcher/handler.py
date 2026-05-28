# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: MSP-side Lambda that receives forwarded CloudWatch Alarm state-change
#   events from customer accounts via a custom EventBridge bus (msp-alarm-bus),
#   maps the originating AWS account ID back to a customer `account_name` by
#   scanning Secrets Manager, assumes the DevOps Agent operator role, and
#   creates an INVESTIGATION backlog task in the customer's Agent Space.
# - Data classification: The alarm event contains resource ARNs, metric values,
#   and state-reason text from the customer account. Treat as Confidential —
#   log IDs and counts only, never full records.
# - IAM boundary: The Lambda execution role has:
#     * secretsmanager:GetSecretValue + :ListSecrets on msp-credentials/*
#     * sts:AssumeRole on the operator role only (ExternalId enforced)
#     * logs:* on its own log group
#   It has NO direct aidevops:* permissions — all DevOps Agent calls go through
#   the operator session that gets short-lived credentials from AssumeRole.
# - Confused-deputy protection: The AssumeRole call passes the documented
#   ExternalId; the operator role's trust policy requires a matching value.
# - Idempotency: A flapping alarm fires many state-change events in quick
#   succession. Before creating a new task we call ListBacklogTasks and skip
#   creation if an INVESTIGATION with the same alarm name was opened in the
#   last 60 minutes. Without this guard one flap = N duplicate tasks.
# - Audit logging: Every AssumeRole + CreateBacklogTask lands in CloudTrail
#   under the Lambda execution role; the role session name tags the customer
#   account so ops can reconstruct "which alarm triggered which task when".
"""EventBridge → DevOps Agent `create_backlog_task` dispatcher.

Wired up by `infrastructure/cdk/stacks/backend_stack.py` as the target of the
single rule on `msp-alarm-bus`. Customer-side forwarding rules (created via the
CLI snippet printed during onboarding) send CloudWatch Alarm state-change events
from each customer account onto this MSP-side bus; this handler receives the
union and dispatches one INVESTIGATION task per alarm, scoped to the correct
customer Agent Space by resolving `event['account']` → `account_name` via the
`msp-credentials/*` secret catalogue.
"""
import json
import logging
import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_REGION = os.environ.get("AWS_REGION", "us-east-1")
_OPERATOR_ROLE_ARN = os.environ["DEVOPS_OPERATOR_ROLE_ARN"]
_OPERATOR_EXTERNAL_ID = os.environ["DEVOPS_OPERATOR_EXTERNAL_ID"]
_SECRETS_PREFIX = os.environ.get("MSP_SECRETS_PREFIX", "msp-credentials")
# How far back to look for a duplicate INVESTIGATION of the same alarm before
# suppressing a new one. 60 min covers the typical flap window while still
# letting a re-raised alarm after a fix attempt open a fresh task.
_DEDUP_WINDOW_SECONDS = int(os.environ.get("ALARM_DEDUP_WINDOW_SECONDS", "3600"))

_BOTO = Config(read_timeout=30, connect_timeout=10, retries={"max_attempts": 3})

_secrets = boto3.client("secretsmanager", region_name=_REGION, config=_BOTO)
_sts = boto3.client("sts", region_name=_REGION, config=_BOTO)


def _resolve_account_name(aws_account_id: str) -> tuple[str, str] | tuple[None, None]:
    """Scan msp-credentials/* and return (account_name, agent_space_id) for the match.

    Returns (None, None) when no provisioned customer matches the originating
    AWS account ID — the caller should log-and-drop so stray events do not
    crash the Lambda.
    """
    paginator = _secrets.get_paginator("list_secrets")
    pages = paginator.paginate(
        Filters=[{"Key": "name", "Values": [f"{_SECRETS_PREFIX}/"]}]
    )
    for page in pages:
        for entry in page.get("SecretList", []):
            name = entry.get("Name", "")
            if not name.startswith(f"{_SECRETS_PREFIX}/"):
                continue
            try:
                resp = _secrets.get_secret_value(SecretId=name)
                data = json.loads(resp.get("SecretString") or "{}")
            except (ClientError, json.JSONDecodeError):
                continue
            if data.get("account_id") != aws_account_id:
                continue
            space_id = data.get("devops_agent_space_id")
            if not space_id:
                logger.info(
                    "Customer %s matches but has no devops_agent_space_id; skipping",
                    name,
                )
                return None, None
            account_name = name.split("/", 1)[1]
            return account_name, space_id
    return None, None


def _assume_operator_session(account_name: str, space_id: str) -> dict:
    """Assume the MSP operator role; session name tags the customer for audit.

    AgentSpaceId is passed as a session tag because the AWS-managed
    AIDevOpsOperatorAppAccessPolicy is scoped by
    aws:PrincipalTag/AgentSpaceId (PDF pg. 29-30). Without it, all
    aidevops:* calls return AccessDenied.
    """
    session_name = f"msp-alarm-dispatch-{account_name[:40]}-{int(time.time())}"[:64]
    resp = _sts.assume_role(
        RoleArn=_OPERATOR_ROLE_ARN,
        RoleSessionName=session_name,
        ExternalId=_OPERATOR_EXTERNAL_ID,
        DurationSeconds=900,
        Tags=[{"Key": "AgentSpaceId", "Value": space_id}],
    )
    return resp["Credentials"]


def _devops_client(creds: dict):
    return boto3.client(
        "devops-agent",
        region_name=_REGION,
        config=_BOTO,
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
    )


def _recent_duplicate(client, space_id: str, alarm_name: str) -> bool:
    """Return True if an INVESTIGATION with this alarm name was opened recently.

    Best-effort — if ListBacklogTasks fails we fail open (create the task) so a
    transient API error does not swallow a real incident signal.
    """
    try:
        resp = client.list_backlog_tasks(
            agentSpaceId=space_id,
            limit=50,
            filter={"taskType": ["INVESTIGATION"]},
        )
    except ClientError as e:
        logger.warning("ListBacklogTasks failed during dedup check: %s", e)
        return False

    cutoff = time.time() - _DEDUP_WINDOW_SECONDS
    for task in resp.get("tasks", []) or resp.get("backlogTasks", []):
        if alarm_name.lower() not in (task.get("title") or "").lower():
            continue
        created_at = task.get("createdAt")
        if hasattr(created_at, "timestamp"):
            created_ts = created_at.timestamp()
        elif isinstance(created_at, (int, float)):
            created_ts = float(created_at)
        else:
            continue
        if created_ts >= cutoff:
            return True
    return False


def handler(event, _context):
    """EventBridge rule target — one invocation per alarm state-change event."""
    logger.info("Received event source=%s detail-type=%s", event.get("source"), event.get("detail-type"))

    detail = event.get("detail") or {}
    state = (detail.get("state") or {}).get("value")
    alarm_name = detail.get("alarmName") or (event.get("resources") or ["unknown"])[0].split(":")[-1]
    reason = (detail.get("state") or {}).get("reason", "")
    origin_account = event.get("account")

    if state != "ALARM":
        logger.info("Dropping non-ALARM state %r for %s", state, alarm_name)
        return {"status": "ignored", "reason": f"state={state}"}

    if not origin_account:
        logger.warning("Event missing 'account' field; cannot route")
        return {"status": "ignored", "reason": "missing_account"}

    account_name, space_id = _resolve_account_name(origin_account)
    if not account_name:
        logger.info("No provisioned customer matches origin account %s; dropping", origin_account)
        return {"status": "ignored", "reason": "no_matching_customer"}

    creds = _assume_operator_session(account_name, space_id)
    client = _devops_client(creds)

    if _recent_duplicate(client, space_id, alarm_name):
        logger.info(
            "Suppressing duplicate investigation for alarm=%s customer=%s (within %ds)",
            alarm_name, account_name, _DEDUP_WINDOW_SECONDS,
        )
        return {"status": "suppressed", "customer": account_name, "alarm": alarm_name}

    description = (
        f"Auto-created from CloudWatch alarm state change.\n\n"
        f"Alarm: {alarm_name}\n"
        f"Account: {origin_account}\n"
        f"Reason: {reason[:1000]}"
    )
    logger.info(
        "CreateBacklogTask space=%s customer=%s alarm=%s",
        space_id, account_name, alarm_name,
    )
    resp = client.create_backlog_task(
        agentSpaceId=space_id,
        title=alarm_name[:100],
        description=description,
        taskType="INVESTIGATION",
        priority="HIGH",
    )
    return {
        "status": "created",
        "customer": account_name,
        "alarm": alarm_name,
        "taskId": resp.get("taskId"),
        "executionId": resp.get("executionId"),
    }
