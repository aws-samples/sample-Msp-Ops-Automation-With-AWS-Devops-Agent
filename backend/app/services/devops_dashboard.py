# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: Backend service module that talks directly to the AWS DevOps Agent
#   service ("devops-agent" / aidevops:*) to power the per-customer dashboard
#   surfaces (Investigations, Recommendations, Space status). All reads and the
#   single `update_recommendation_status` write are scoped per customer through
#   the documented Operator-plane IAM boundary.
# - Data classification: Backlog tasks and recommendation payloads carry resource
#   ARNs / metric values from the customer account. Treat as Confidential — log
#   counts and IDs only, never full records.
# - IAM boundary: This module assumes the MSP-side Operator role
#   (MSPAssistant-DevOpsAgentOperatorRole) with `Tags=[AgentSpaceId=...]` matching
#   the customer Space being addressed. The AWS-managed
#   AIDevOpsOperatorAppAccessPolicy enforces aws:PrincipalTag/AgentSpaceId so
#   cross-customer data leakage is impossible by construction.
# - TLS: All DevOps Agent calls go over the AWS-managed TLS endpoint
#   (aidevops.<region>.amazonaws.com). boto3 verifies the certificate chain.
# - Confused-deputy protection: ExternalId enforced on every AssumeRole.
"""DevOps Agent service module — drives the per-customer dashboard.

Mirrors the runtime-specialist's per-tool resolution pattern (resolve customer
secret → assume operator role with AgentSpaceId tag → call aidevops:*) but
runs in-process inside the backend so the dashboard can answer poll requests
without an A2A round-trip to the specialist runtime.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, UnknownServiceError

logger = logging.getLogger(__name__)

_REGION = os.environ.get("AWS_REGION", "us-east-1")
_OPERATOR_ROLE_ARN = os.environ.get("DEVOPS_OPERATOR_ROLE_ARN", "")
_OPERATOR_EXTERNAL_ID = os.environ.get("DEVOPS_OPERATOR_EXTERNAL_ID", "")
_SECRETS_PREFIX = os.environ.get("MSP_SECRETS_PREFIX", "msp-credentials")

_BOTO = Config(read_timeout=30, connect_timeout=10, retries={"max_attempts": 3})

# Per-process credential cache keyed by (role_arn, agent_space_id). Same
# rationale as the runtime specialist: session credentials carry the
# AgentSpaceId session tag baked in at AssumeRole time, so reusing across
# customers would either fail (managed policy condition) or — worse — read a
# different customer's data. Refreshed ~5 minutes before expiry.
_operator_creds: Dict[tuple, Dict[str, Any]] = {}

_secrets_client = boto3.client("secretsmanager", region_name=_REGION, config=_BOTO)
_sts_client = boto3.client("sts", region_name=_REGION, config=_BOTO)


def _resolve_space_id(account_name: str) -> Optional[str]:
    """Read the customer's Agent Space ID from msp-credentials/{account_name}."""
    try:
        resp = _secrets_client.get_secret_value(SecretId=f"{_SECRETS_PREFIX}/{account_name}")
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise
    try:
        payload = json.loads(resp.get("SecretString") or "{}")
    except json.JSONDecodeError:
        return None
    return payload.get("devops_agent_space_id") or None


def _assume_operator(space_id: str, account_name: str) -> Dict[str, str]:
    """Assume the MSP Operator role tagged with AgentSpaceId=<space>."""
    if not _OPERATOR_ROLE_ARN:
        raise RuntimeError(
            "DEVOPS_OPERATOR_ROLE_ARN is not set. Backend ECS task role must be "
            "wired with the operator role ARN; see backend_stack.py."
        )
    # Fail-fast on a missing or placeholder ExternalId. The CDK trust policy
    # requires an exact match including the account-id suffix; a deploy that
    # forgot to render this env var would otherwise call AssumeRole with an
    # empty string and surface as an opaque AccessDenied. See finding F-SEC-01.
    if not _OPERATOR_EXTERNAL_ID or _OPERATOR_EXTERNAL_ID == "msp-devops-operator":
        raise RuntimeError(
            "DEVOPS_OPERATOR_EXTERNAL_ID is not set or uses the placeholder "
            "value 'msp-devops-operator'. The CDK stack renders the real value "
            "as 'msp-devops-operator-{account_id}' and writes it into the ECS "
            "task definition; verify that backend_stack.py was deployed and the "
            "task definition was refreshed."
        )
    cache_key = (_OPERATOR_ROLE_ARN, space_id)
    cached = _operator_creds.get(cache_key)
    if cached and cached["expiry"] - time.time() > 300:
        return cached["creds"]
    session_name = f"msp-devops-dashboard-{account_name[:40]}-{int(time.time())}"[:64]
    resp = _sts_client.assume_role(
        RoleArn=_OPERATOR_ROLE_ARN,
        RoleSessionName=session_name,
        ExternalId=_OPERATOR_EXTERNAL_ID,
        DurationSeconds=3600,
        Tags=[{"Key": "AgentSpaceId", "Value": space_id}],
    )
    creds = resp["Credentials"]
    _operator_creds[cache_key] = {
        "creds": {
            "aws_access_key_id": creds["AccessKeyId"],
            "aws_secret_access_key": creds["SecretAccessKey"],
            "aws_session_token": creds["SessionToken"],
        },
        "expiry": creds["Expiration"].timestamp(),
    }
    return _operator_creds[cache_key]["creds"]


def _devops_client(space_id: str, account_name: str):
    """Return a boto3 `devops-agent` client scoped to this customer's Space."""
    creds = _assume_operator(space_id, account_name)
    return boto3.client("devops-agent", region_name=_REGION, config=_BOTO, **creds)


class NoAgentSpaceError(RuntimeError):
    """Raised when a customer has no provisioned Agent Space yet."""


def _require_space(account_name: str) -> str:
    space_id = _resolve_space_id(account_name)
    if not space_id:
        raise NoAgentSpaceError(
            f"Customer {account_name!r} has no provisioned DevOps Agent Space. "
            "Run onboarding to create one."
        )
    return space_id


def _empty_response(account_name: str, key: str) -> Dict[str, Any]:
    """Return an empty list payload — callers render the capability card."""
    return {
        key: [],
        "count": 0,
        "account_name": account_name,
        "agent_space_id": None,
        "no_agent_space": True,
    }


def list_investigations(account_name: str, limit: int = 20) -> Dict[str, Any]:
    """Return the customer's recent INVESTIGATION backlog tasks."""
    try:
        space_id = _require_space(account_name)
    except NoAgentSpaceError:
        return _empty_response(account_name, "tasks")
    client = _devops_client(space_id, account_name)
    try:
        resp = client.list_backlog_tasks(
            agentSpaceId=space_id,
            limit=max(1, min(limit, 50)),
            filter={"taskType": ["INVESTIGATION"]},
        )
    except (ClientError, UnknownServiceError) as e:
        logger.warning(f"[DevOps] list_investigations error account={account_name}: {e}")
        return {"tasks": [], "count": 0, "account_name": account_name,
                "agent_space_id": space_id, "error": _safe_error(e)}
    tasks = resp.get("tasks") or resp.get("backlogTasks") or []
    return {
        "tasks": tasks,
        "count": len(tasks),
        "account_name": account_name,
        "agent_space_id": space_id,
    }


def list_recommendations_by_priority(account_name: str, limit: int = 50) -> Dict[str, Any]:
    """Return the customer's Ops-Backlog recommendations grouped by priority."""
    try:
        space_id = _require_space(account_name)
    except NoAgentSpaceError:
        return _empty_response(account_name, "recommendations")
    client = _devops_client(space_id, account_name)
    try:
        resp = client.list_recommendations(
            agentSpaceId=space_id,
            limit=max(1, min(limit, 100)),
        )
    except (ClientError, UnknownServiceError) as e:
        logger.warning(f"[DevOps] list_recommendations error account={account_name}: {e}")
        return {"recommendations": [], "by_priority": {}, "count": 0,
                "account_name": account_name, "agent_space_id": space_id,
                "error": _safe_error(e)}
    recs = resp.get("recommendations") or []
    by_priority: Dict[str, List[Dict[str, Any]]] = {}
    for rec in recs:
        prio = (rec.get("priority") or "MEDIUM").upper()
        by_priority.setdefault(prio, []).append(rec)
    return {
        "recommendations": recs,
        "by_priority": by_priority,
        "count": len(recs),
        "account_name": account_name,
        "agent_space_id": space_id,
    }


def get_space_status(account_name: str) -> Dict[str, Any]:
    """Merge live GetAgentSpace status with the cached secret status.

    Live status drives the dashboard badge; the cached value is returned for
    drift visibility.
    """
    try:
        resp = _secrets_client.get_secret_value(
            SecretId=f"{_SECRETS_PREFIX}/{account_name}"
        )
        secret = json.loads(resp.get("SecretString") or "{}")
    except ClientError:
        return {"account_name": account_name, "agent_space_id": None,
                "live_status": None, "secret_status": None}
    space_id = secret.get("devops_agent_space_id")
    secret_status = secret.get("devops_agent_space_status")
    if not space_id:
        return {"account_name": account_name, "agent_space_id": None,
                "live_status": None, "secret_status": secret_status}
    live_status: Optional[str] = None
    try:
        client = _devops_client(space_id, account_name)
        live = client.get_agent_space(agentSpaceId=space_id)
        raw = (live.get("status") or live.get("agentSpaceStatus") or "").upper()
        topology = (live.get("topologyStatus") or "").upper()
        if topology and topology not in {"READY", "COMPLETED"}:
            live_status = "pending-topology" if topology == "BUILDING" else "topology-failed"
        elif raw in {"ACTIVE", "READY"}:
            live_status = "active"
        elif raw in {"FAILED", "ERROR"}:
            live_status = "failed"
        else:
            live_status = raw.lower() or None
    except (ClientError, UnknownServiceError) as e:
        logger.info(f"[DevOps] get_space_status live fallback account={account_name}: {e}")
    return {
        "account_name": account_name,
        "agent_space_id": space_id,
        "live_status": live_status,
        "secret_status": secret_status,
    }


_UI_TO_API_DECISION = {
    "KEEP": "ACCEPTED",
    "DISCARD": "REJECTED",
    "IMPLEMENT": "COMPLETED",
}


def update_recommendation_decision(
    account_name: str,
    recommendation_id: str,
    decision: str,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply a Keep/Discard/Implement decision via aidevops:UpdateRecommendation."""
    space_id = _require_space(account_name)
    api_status = _UI_TO_API_DECISION.get(decision.upper())
    if not api_status:
        raise ValueError(f"decision must be KEEP / DISCARD / IMPLEMENT, got {decision!r}")
    client = _devops_client(space_id, account_name)
    kwargs: Dict[str, Any] = {
        "agentSpaceId": space_id,
        "recommendationId": recommendation_id,
        "status": api_status,
    }
    if note:
        kwargs["additionalContext"] = note
    logger.info(
        f"[DevOps] UpdateRecommendation account={account_name} rec={recommendation_id} "
        f"decision={decision.upper()} status={api_status}"
    )
    resp = client.update_recommendation(**kwargs)
    resp.pop("ResponseMetadata", None)
    return {
        "account_name": account_name,
        "recommendation_id": recommendation_id,
        "decision": decision.upper(),
        "api_status": api_status,
        "result": resp,
    }


def start_investigation(
    account_name: str,
    title: str,
    description: str,
    priority: str = "HIGH",
) -> Dict[str, Any]:
    """Manually create an INVESTIGATION task from the dashboard."""
    space_id = _require_space(account_name)
    client = _devops_client(space_id, account_name)
    logger.info(
        f"[DevOps] CreateBacklogTask manual account={account_name} "
        f"priority={priority} title_len={len(title)}"
    )
    resp = client.create_backlog_task(
        agentSpaceId=space_id,
        title=title[:100],
        description=description,
        taskType="INVESTIGATION",
        priority=priority,
    )
    return {
        "account_name": account_name,
        "agent_space_id": space_id,
        "taskId": resp.get("taskId"),
        "executionId": resp.get("executionId"),
        "title": title[:100],
        "priority": priority,
    }


def _safe_error(e: Exception) -> str:
    if isinstance(e, ClientError):
        err = e.response.get("Error", {}) or {}
        return f"{err.get('Code', 'ClientError')}: {err.get('Message', '')[:200]}"
    return f"{type(e).__name__}: {str(e)[:200]}"


# Per the User Guide (pg. 187, 191), each terminal investigation produces a
# canonical markdown summary as a journal record whose record_type ends in
# `_summary_md`. The dashboard's Triage flow reads this directly so the
# downstream workflow can preseed Step 0 (devops_rca) without a second hop
# through the Supervisor.
_SUMMARY_RECORD_TYPES = frozenset({
    "investigation_summary_md",
    "mitigation_summary_md",
})


def get_investigation_summary_md(account_name: str, execution_id: str) -> Dict[str, Any]:
    """Return the canonical markdown RCA for an investigation execution.

    Mirrors the runtime specialist's `get_investigation_summary` tool but runs
    in-process inside the backend so the Triage endpoint can fetch the summary
    without a second A2A round-trip.
    """
    space_id = _require_space(account_name)
    client = _devops_client(space_id, account_name)
    summaries: List[Dict[str, Any]] = []
    next_token: Optional[str] = None
    pages = 0
    seen_records = 0
    latest_record_type: Optional[str] = None
    while pages < 10:
        kwargs: Dict[str, Any] = {
            "agentSpaceId": space_id,
            "executionId": execution_id,
            "limit": 100,
        }
        if next_token:
            kwargs["nextToken"] = next_token
        try:
            resp = client.list_journal_records(**kwargs)
        except (ClientError, UnknownServiceError) as e:
            logger.warning(f"[DevOps] list_journal_records error account={account_name}: {e}")
            return {"executionId": execution_id, "summaries": [], "summary_count": 0,
                    "error": _safe_error(e)}
        records = resp.get("records") or []
        seen_records += len(records)
        for rec in records:
            rec_type = rec.get("recordType") or rec.get("record_type") or ""
            latest_record_type = rec_type or latest_record_type
            if rec_type in _SUMMARY_RECORD_TYPES:
                content = (
                    rec.get("content")
                    or rec.get("body")
                    or (rec.get("data") or {}).get("content")
                    or ""
                )
                summaries.append({"recordType": rec_type, "content": content})
        next_token = resp.get("nextToken")
        pages += 1
        if not next_token:
            break
    if summaries:
        return {
            "executionId": execution_id,
            "summaries": summaries,
            "summary_count": len(summaries),
            "summary_md": "\n\n".join(s["content"] for s in summaries if s.get("content")),
        }
    return {
        "executionId": execution_id,
        "summaries": [],
        "summary_count": 0,
        "summary_md": "",
        "note": (
            f"Investigation has not produced a summary record yet "
            f"(records_seen={seen_records}, latest_record_type={latest_record_type!r})."
        ),
    }


_PRIORITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "MINIMAL": 4}


def list_top_recommendations(account_name: str, n: int = 5) -> List[Dict[str, Any]]:
    """Return the top-N Ops-Backlog recommendations sorted by priority desc.

    Used by the Triage endpoint to seed the workflow with the agent's most
    actionable suggestions before KB search runs.
    """
    try:
        space_id = _require_space(account_name)
    except NoAgentSpaceError:
        return []
    client = _devops_client(space_id, account_name)
    try:
        resp = client.list_recommendations(agentSpaceId=space_id, limit=50)
    except (ClientError, UnknownServiceError) as e:
        logger.warning(f"[DevOps] list_top_recommendations error account={account_name}: {e}")
        return []
    recs = resp.get("recommendations") or []
    recs_sorted = sorted(recs, key=lambda r: _PRIORITY_RANK.get((r.get("priority") or "MEDIUM").upper(), 9))
    out: List[Dict[str, Any]] = []
    for rec in recs_sorted[: max(1, min(n, 20))]:
        out.append({
            "recommendationId": rec.get("recommendationId") or rec.get("id"),
            "title": rec.get("title") or "",
            "category": rec.get("category") or "",
            "priority": (rec.get("priority") or "").upper(),
            "rationale": (rec.get("rationale") or rec.get("description") or "")[:500],
        })
    return out


def get_investigation(account_name: str, task_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single backlog task — used by the Triage endpoint to read the
    alarm name out of the task title (the alarm dispatcher writes the alarm
    name as the task title)."""
    try:
        space_id = _require_space(account_name)
    except NoAgentSpaceError:
        return None
    client = _devops_client(space_id, account_name)
    try:
        resp = client.get_backlog_task(agentSpaceId=space_id, taskId=task_id)
    except (ClientError, UnknownServiceError) as e:
        logger.warning(f"[DevOps] get_backlog_task error account={account_name}: {e}")
        return None
    resp.pop("ResponseMetadata", None)
    return resp.get("task") or resp.get("backlogTask") or resp
