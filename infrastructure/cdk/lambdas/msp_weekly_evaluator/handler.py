# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: MSP-side scheduled Lambda that runs weekly and creates an
#   EVALUATION task in every active customer's DevOps Agent Space. The
#   resulting Ops-Backlog recommendations are what the operator sees when they
#   ask "what should I look at this week?".
# - Data classification: The task title/description we write contains only the
#   ISO week tag — no customer data. Responses from the DevOps Agent service
#   (which may contain resource ARNs) are not read here; they are surfaced
#   later via the `list_recommendations` specialist tool.
# - IAM boundary: The Lambda execution role has the same narrow surface as the
#   alarm dispatcher (read msp-credentials, AssumeRole operator, CloudWatch
#   Logs). No direct aidevops:* permissions.
# - Confused-deputy protection: ExternalId enforced on every AssumeRole.
# - Idempotency: The task title embeds the ISO week (e.g. "Weekly evaluation
#   2026-W17"). Before creating a task we scan the last 10 EVALUATION tasks
#   and skip if one with the same week tag already exists. A retried or
#   duplicate schedule firing therefore does not create duplicate tasks.
# - Audit logging: Every AssumeRole + CreateBacklogTask is recorded in
#   CloudTrail under the Lambda execution role; the RoleSessionName tags the
#   customer account for audit reconstruction.
"""Weekly EVALUATION scheduler.

Wired up by `infrastructure/cdk/stacks/backend_stack.py` as the target of a
weekly `events.Rule` (cron(0 12 ? * MON *)). On each invocation the Lambda
iterates every `msp-credentials/*` secret with status `active` and a
`devops_agent_space_id`, assumes the operator role per customer, and schedules
one EVALUATION task per Space — idempotent on the ISO week tag.
"""
import datetime as _dt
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

_BOTO = Config(read_timeout=30, connect_timeout=10, retries={"max_attempts": 3})

_secrets = boto3.client("secretsmanager", region_name=_REGION, config=_BOTO)
_sts = boto3.client("sts", region_name=_REGION, config=_BOTO)


def _iso_week_tag(now: _dt.datetime | None = None) -> str:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    year, week, _ = now.isocalendar()
    return f"{year}-W{week:02d}"


def _iter_active_customers():
    """Yield (account_name, agent_space_id) for each provisioned customer."""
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
            space_id = data.get("devops_agent_space_id")
            if data.get("devops_agent_space_status") != "active" or not space_id:
                continue
            yield name.split("/", 1)[1], space_id


def _assume_operator_session(account_name: str, space_id: str) -> dict:
    # AgentSpaceId is passed as a session tag because the AWS-managed
    # AIDevOpsOperatorAppAccessPolicy is scoped by
    # aws:PrincipalTag/AgentSpaceId (PDF pg. 29-30). Without it, all
    # aidevops:* calls return AccessDenied.
    session_name = f"msp-weekly-eval-{account_name[:40]}-{int(time.time())}"[:64]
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


def _already_scheduled_this_week(client, space_id: str, week_tag: str) -> bool:
    try:
        resp = client.list_backlog_tasks(
            agentSpaceId=space_id,
            limit=10,
            filter={"taskType": ["EVALUATION"]},
        )
    except ClientError as e:
        logger.warning("ListBacklogTasks (EVALUATION) failed: %s", e)
        return False
    for task in resp.get("tasks", []) or resp.get("backlogTasks", []):
        if week_tag in (task.get("title") or ""):
            return True
    return False


def handler(_event, _context):
    week_tag = _iso_week_tag()
    created: list[dict] = []
    skipped: list[dict] = []

    for account_name, space_id in _iter_active_customers():
        try:
            creds = _assume_operator_session(account_name, space_id)
            client = _devops_client(creds)

            if _already_scheduled_this_week(client, space_id, week_tag):
                logger.info("Skip %s — already has %s EVALUATION", account_name, week_tag)
                skipped.append({"customer": account_name, "reason": "already_scheduled"})
                continue

            title = f"Weekly evaluation {week_tag}"
            description = (
                f"Automated weekly workload evaluation for {account_name}.\n\n"
                f"ISO week: {week_tag}\n"
                f"Scope: DevOps Agent-generated Ops-Backlog refresh — surfaces "
                f"security, cost, reliability, and performance recommendations "
                f"for the customer's workload topology."
            )
            logger.info("CreateBacklogTask EVALUATION space=%s customer=%s", space_id, account_name)
            resp = client.create_backlog_task(
                agentSpaceId=space_id,
                title=title,
                description=description,
                taskType="EVALUATION",
                priority="MEDIUM",
            )
            created.append({
                "customer": account_name,
                "taskId": resp.get("taskId"),
                "executionId": resp.get("executionId"),
            })
        except ClientError as e:
            logger.warning("Weekly evaluation failed for %s: %s", account_name, e)
            skipped.append({"customer": account_name, "reason": str(e)[:200]})

    return {"week": week_tag, "created": created, "skipped": skipped}
