# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: This module is the DevOps-Agent specialist's sole interface to the
#   AWS "devops-agent" service (endpoint prefix `aidevops`). All reads are
#   scoped to the current customer's Agent Space, resolved per request from
#   the customer's Secrets Manager entry (`msp-credentials/{account_name}`).
# - Data classification: Investigation journals and recommendations may contain
#   resource ARNs, account IDs, metric values, and log snippets from the
#   customer account. Treat as Confidential — do not log full records; log
#   only IDs and counts.
# - IAM boundary: Two-plane split (see docs/DESIGN.md). This module assumes
#   only the Operator role (`MSPAssistant-DevOpsAgentOperatorRole`, backed by
#   the managed policy `AIDevOpsOperatorAppAccessPolicy`). It does not have
#   permission to create or delete Agent Spaces or IAM roles — those live on
#   the Admin role used only by the provisioner.
# - TLS: All calls go over the AWS-managed TLS endpoint
#   (`aidevops.<region>.amazonaws.com`). boto3 verifies the certificate chain
#   by default.
# - Audit logging: Every DevOps Agent API call is recorded in CloudTrail under
#   the operator role's session principal, tagged with the customer account
#   name via the STS session name, so ops can reconstruct "who asked about
#   which customer's investigations when".
# - Confused-deputy protection: The `sts:AssumeRole` call includes an
#   ExternalId that names the MSP deployment; the operator role's trust policy
#   requires a matching ExternalId, preventing a compromised worker in an
#   unrelated account from assuming this role.
"""DevOps Agent boto3 client wrapper + Strands @tool functions.

Replaces the Gateway MCP client used by the other specialists — the DevOps Agent
service is not fronted by an AgentCore MCP server, so the specialist talks to
boto3 directly instead of going through a Gateway MCP.

Request flow on every tool call:
  1. Read `account_name` and `region` from the context set by context_tools.py
     (populated from the A2A __metadata__ prefix).
  2. Look up the customer's `devops_agent_space_id` from Secrets Manager
     (`msp-credentials/{account_name}`).
  3. Assume the MSP-side Operator role (cached per request via a simple
     short-lived-credential cache; re-assumed when credentials are near
     expiry).
  4. Create a boto3 `devops-agent` client with the operator credentials and
     call the requested API, always passing the resolved `agentSpaceId` so
     that cross-customer data leakage is impossible by construction.
"""
import functools
import json
import logging
import os
import time
from typing import Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.exceptions import UnknownServiceError
from strands import tool

# context_tools sets a module-level _current_ctx dict on every A2A request.
# IMPORTANT: context_tools.set_context() *reassigns* _current_ctx to a new
# dict (rather than mutating in place), so a `from context_tools import
# _current_ctx` would bind to the stale dict at import time. We import the
# module and read `context_tools._current_ctx` on every call instead.
import context_tools as _ctx_mod


def _current_ctx_get(key: str, default=""):
    return _ctx_mod._current_ctx.get(key, default)

logger = logging.getLogger(__name__)


# One-time SDK probe — surfaces the most common failure mode (wrong boto3 pin)
# at module import. The DevOps Agent service model ships in boto3 1.43.0+; on
# older releases every @tool call below raises UnknownServiceError the first
# time it touches `boto3.client("devops-agent", ...)`, the supervisor's
# direct-router silently falls back to the Supervisor LLM, which then routes
# the question to the wrong specialist (e.g. CloudWatch).
_DEVOPS_SERVICE_AVAILABLE = "devops-agent" in boto3.Session().get_available_services()
logger.info(
    f"[DevOps] Specialist runtime import: boto3={boto3.__version__}, "
    f"devops-agent service available={_DEVOPS_SERVICE_AVAILABLE}"
)
if not _DEVOPS_SERVICE_AVAILABLE:
    logger.error(
        "[DevOps] boto3 in this runtime container does not ship the devops-agent "
        "service model. Bump agents/runtime_devops/requirements.txt to "
        "boto3>=1.43.6 and re-push the runtime image. Symptoms: every DevOps "
        "tool call raises UnknownServiceError; the Supervisor falls back and "
        "routes 'topology' / 'investigation' questions to the wrong specialist."
    )


# =============================================================================
# Configuration
# =============================================================================
def _load_env_file() -> None:
    """Load `env_config.txt` / `.env` into os.environ before reading config.

    deploy.sh writes container env vars (DEVOPS_OPERATOR_ROLE_ARN,
    DEVOPS_OPERATOR_EXTERNAL_ID) into env_config.txt, which AgentCore Runtime
    bundles into the image alongside the Python sources. Other specialists
    pick this up via `gateway_client._load_env_file()` (a side effect of
    importing gateway_client). The DevOps specialist does NOT use the
    Gateway, so that import chain never runs and the env file would be
    silently ignored. Load it directly here.
    """
    for name in ("env_config.txt", ".env"):
        for base in (os.path.dirname(__file__), os.getcwd()):
            path = os.path.join(base, name)
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, val = line.split("=", 1)
                        os.environ.setdefault(key.strip(), val.strip())
                return
            except OSError as e:
                logger.warning(f"[DevOps] env-file load failed at {path}: {e}")
                return


_load_env_file()

_MSP_REGION = os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1"))
_OPERATOR_ROLE_ARN = os.environ.get("DEVOPS_OPERATOR_ROLE_ARN", "")
_OPERATOR_EXTERNAL_ID = os.environ.get("DEVOPS_OPERATOR_EXTERNAL_ID", "msp-devops-operator")
_SECRETS_PREFIX = os.environ.get("MSP_SECRETS_PREFIX", "msp-credentials")

# boto3 client timeouts: DevOps Agent investigation calls are usually fast (<5s),
# but SendMessage on a topology chat can stream a multi-paragraph response that
# takes 30-60s; 120s read timeout keeps the tool responsive without masking
# genuine hangs.
_BOTO_CONFIG = Config(read_timeout=120, connect_timeout=10, retries={"max_attempts": 3})

# Per-process credential cache keyed by (operator role ARN, agent space id).
# Keying includes the space id because the operator role is assumed with
# Tags=[AgentSpaceId=...] (see _assume_operator_role below), and those tags
# are baked into the session credentials — reusing a session across two
# different customers would either fail (AccessDenied from the policy's
# aws:PrincipalTag/AgentSpaceId condition, PDF pg. 30) or, worse, succeed
# by accident and read a different customer's data. Refreshed ~5 minutes
# before expiry to avoid mid-request expiration.
_operator_creds: dict = {}

# Per-process secret cache. _get_agent_space_record is called by _require_space_id
# at the start of every tool, and a typical chat turn invokes 1-2 tools — without
# this cache, each tool re-fetches the same secret from Secrets Manager.
# 60 s TTL: long enough to coalesce all tool calls in one chat turn (which finish
# in <30 s), short enough that an offboarded customer's secret deletion shows up
# on the next tool invocation.
_secret_cache: dict = {}
_SECRET_TTL_S = 60.0


# =============================================================================
# Credential / client resolution
# =============================================================================
def _assume_operator_role(space_id: str) -> dict:
    """Assume the MSP-side Operator role scoped to a specific Agent Space.

    The AWS-managed AIDevOpsOperatorAppAccessPolicy is conditioned on
    `aws:PrincipalTag/AgentSpaceId` (PDF pg. 30), so every session must carry
    an AgentSpaceId session tag matching the Space being addressed.  The
    operator role's trust policy includes `sts:TagSession` to allow this.

    Credentials are cached in memory keyed by (role_arn, space_id) and reused
    across tool calls within the same container until they approach expiry.
    The cache is per-process, so every cold-started AgentCore Runtime assumes
    fresh credentials.
    """
    if not _OPERATOR_ROLE_ARN:
        raise RuntimeError(
            "DEVOPS_OPERATOR_ROLE_ARN is not set. The AgentCore Runtime role must be allowed "
            "to sts:AssumeRole this role; see deploy.sh step that writes env_config.txt."
        )
    if not space_id:
        raise RuntimeError(
            "Refusing to assume operator role without an Agent Space ID — the "
            "AIDevOpsOperatorAppAccessPolicy is scoped by aws:PrincipalTag/AgentSpaceId."
        )
    # Fail-fast on a missing or placeholder ExternalId. The CDK trust policy
    # requires an exact match including the account-id suffix; a runtime that
    # was never re-pushed after deploy.sh would otherwise AssumeRole with the
    # placeholder string and surface as an opaque AccessDenied. See F-SEC-01.
    if not _OPERATOR_EXTERNAL_ID or _OPERATOR_EXTERNAL_ID == "msp-devops-operator":
        raise RuntimeError(
            "DEVOPS_OPERATOR_EXTERNAL_ID is not set or uses the placeholder "
            "value 'msp-devops-operator'. deploy.sh writes the rendered value "
            "(msp-devops-operator-{account_id}) into env_config.txt before "
            "agentcore push; the runtime image must be re-pushed if this env "
            "var is missing."
        )

    cache_key = (_OPERATOR_ROLE_ARN, space_id)
    cached = _operator_creds.get(cache_key)
    if cached and cached["expiry"] - time.time() > 300:
        return cached["creds"]

    logger.info(
        f"Assuming DevOps Agent operator role {_OPERATOR_ROLE_ARN} "
        f"with AgentSpaceId={space_id}"
    )
    sts = boto3.client("sts", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    account_name = _current_ctx_get("account_name") or "default"
    # Session name includes the customer tag so CloudTrail shows which customer
    # context this API call was made under — aids audit and incident response.
    session_name = f"msp-devops-{account_name[:40]}-{int(time.time())}"[:64]

    resp = sts.assume_role(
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


def _devops_client(space_id: str, region: Optional[str] = None):
    """Return a boto3 `devops-agent` client using operator credentials scoped to `space_id`."""
    creds = _assume_operator_role(space_id)
    return boto3.client(
        "devops-agent",
        region_name=region or _current_ctx_get("region") or _MSP_REGION,
        config=_BOTO_CONFIG,
        **creds,
    )


def _get_agent_space_record(account_name: str) -> Optional[dict]:
    """Resolve the customer's DevOps Agent Space record from Secrets Manager.

    Returns the parsed secret payload (or None when no secret exists / the
    secret has no Agent Space). Callers that only want the ID can use
    _get_agent_space_id; callers that need to surface readiness caveats
    (e.g. "topology still building") read devops_agent_space_status off the
    returned dict.
    """
    if not account_name:
        return None

    cached = _secret_cache.get(account_name)
    if cached and cached["expiry"] > time.time():
        return cached["payload"]

    secret_id = f"{_SECRETS_PREFIX}/{account_name}"
    # Secrets Manager calls use the AgentCore Runtime role's default
    # credentials, NOT the operator session — the operator role has no
    # Secrets Manager permission on purpose (plane separation).
    sm = boto3.client("secretsmanager", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    try:
        resp = sm.get_secret_value(SecretId=secret_id)
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            logger.info(f"No msp-credentials secret for account {account_name!r}")
            return None
        raise

    try:
        payload = json.loads(resp.get("SecretString") or "{}")
    except json.JSONDecodeError:
        logger.warning(f"msp-credentials/{account_name} is not JSON; cannot read agent_space_id")
        return None

    if not payload.get("devops_agent_space_id"):
        logger.info(f"msp-credentials/{account_name} has no devops_agent_space_id")
        return None

    _secret_cache[account_name] = {"payload": payload, "expiry": time.time() + _SECRET_TTL_S}
    return payload


def _get_agent_space_id(account_name: str) -> Optional[str]:
    """Resolve just the Agent Space ID (back-compat shim around _get_agent_space_record)."""
    record = _get_agent_space_record(account_name)
    return record.get("devops_agent_space_id") if record else None


# Status values returned by the provisioner that mean the Agent Space is wired
# up and answering, but the topology / Agent Space Understanding skill has not
# finished discovering the customer's resources yet. Investigations still run,
# but RCA quality is degraded — callers should warn the user (PDF p.7-9).
_TOPOLOGY_DEGRADED_STATUSES = frozenset({"pending-topology", "topology-failed"})


# Live GetAgentSpace cache. The cached `devops_agent_space_status` in
# Secrets Manager is written once at provisioning time and never reconciled,
# so a Space that finished topology discovery still reads "pending-topology"
# from the secret. GetAgentSpace (PDF pg. 227) returns the live status per
# call. 30 s TTL keeps tool-call overhead minimal while staying fresh enough
# to drop the caveat shortly after the Space goes ACTIVE.
_space_status_cache: dict = {}
_SPACE_STATUS_TTL_S = 30.0


def _get_live_space_status(space_id: str) -> Optional[str]:
    """Fetch the live Space status, normalized to the same vocabulary as the
    cached secret value. Returns None if GetAgentSpace fails (caller falls
    back to the cached status)."""
    cached = _space_status_cache.get(space_id)
    if cached and cached["expiry"] > time.time():
        return cached["status"]
    try:
        client = _devops_client(space_id)
        resp = client.get_agent_space(agentSpaceId=space_id)
    except ClientError as e:
        logger.info(f"GetAgentSpace fallback (using cached status): {e.response.get('Error', {}).get('Code')}")
        return None
    except Exception as e:  # nosemgrep: broad-except-acceptable -- bound to GetAgentSpace surface, log-and-fallback
        logger.info(f"GetAgentSpace fallback (using cached status): {type(e).__name__}")
        return None
    raw = (resp.get("status") or resp.get("agentSpaceStatus") or "").upper()
    topology = (resp.get("topologyStatus") or "").upper()
    if topology and topology != "READY" and topology != "COMPLETED":
        normalized = "pending-topology" if topology == "BUILDING" else "topology-failed"
    elif raw in {"ACTIVE", "READY"}:
        normalized = "active"
    elif raw in {"FAILED", "ERROR"}:
        normalized = "failed"
    else:
        normalized = raw.lower() or None
    _space_status_cache[space_id] = {"status": normalized, "expiry": time.time() + _SPACE_STATUS_TTL_S}
    return normalized


def _topology_caveat(status: Optional[str], space_id: Optional[str] = None) -> Optional[str]:
    """Return a short human-readable caveat when topology is unavailable, else None.

    When `space_id` is provided, the live Space status (via GetAgentSpace) wins
    over the cached `status` argument so the caveat reflects current reality
    instead of the snapshot Secrets Manager wrote at onboarding time.
    """
    effective = status
    if space_id:
        live = _get_live_space_status(space_id)
        if live is not None:
            effective = live
    if effective == "pending-topology":
        return (
            "DevOps Agent topology discovery is still building for this customer; "
            "RCA quality may be degraded until it completes."
        )
    if effective == "topology-failed":
        return (
            "DevOps Agent topology discovery reported a failure for this customer; "
            "investigations run but RCA quality is degraded — inspect the Agent Space console."
        )
    return None


def _require_space_id() -> str:
    """Resolve the Agent Space ID or raise a user-facing error."""
    account_name = _current_ctx_get("account_name") or ""
    space_id = _get_agent_space_id(account_name)
    if not space_id:
        raise RuntimeError(
            f"No DevOps Agent Space provisioned for customer {account_name!r}. "
            "Run customer onboarding to create one, or check the msp-credentials secret."
        )
    return space_id


def _require_space_id_with_status() -> tuple:
    """Resolve (space_id, status) — used by tools that surface readiness caveats."""
    account_name = _current_ctx_get("account_name") or ""
    record = _get_agent_space_record(account_name)
    if not record:
        raise RuntimeError(
            f"No DevOps Agent Space provisioned for customer {account_name!r}. "
            "Run customer onboarding to create one, or check the msp-credentials secret."
        )
    return record["devops_agent_space_id"], record.get("devops_agent_space_status")


# =============================================================================
# Strands @tool functions (narrow surface — one per primary DevOps Agent API)
# =============================================================================
def _paginate(method, result_key: str, cap: int,
              page_max: int = 50, page_guard: int = 20,
              **base_kwargs) -> list:
    """Drain a paginated list call up to `cap` items.

    `method` is a bound boto3 client method; `result_key` is the response
    field holding the list (`tasks`, `records`, `recommendations`,
    `executions`). All page-independent kwargs go in `base_kwargs`.
    `page_guard` defends against an empty-pages-with-persistent-token loop.
    """
    collected: list = []
    next_token: Optional[str] = None
    pages = 0
    while True:
        kwargs = dict(base_kwargs)
        kwargs["limit"] = min(cap - len(collected), page_max)
        if next_token:
            kwargs["nextToken"] = next_token
        resp = method(**kwargs)
        collected.extend(resp.get(result_key) or [])
        pages += 1
        next_token = resp.get("nextToken")
        if not next_token or len(collected) >= cap or pages >= page_guard:
            break
    return collected[:cap]


def _logged_tool(fn):
    """Decorator: wrap a DevOps @tool with consistent ENTER/EXIT/ERROR logging.

    Emits a single line at entry (tool name, customer account, first 80 chars of
    string args) and exit (success/error, ms elapsed). Uses the [DevOps] tag so
    every tool's lifecycle is greppable from a single CloudWatch filter.
    UnknownServiceError gets a special hint pointing at the requirements pin —
    that's the regression that caused the supervisor-routing bug observed on
    2026-05-07.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        tool_name = fn.__name__
        account_name = _current_ctx_get("account_name") or "<unset>"
        # Build a short, low-risk preview of string args. Skip Confidential
        # bodies (descriptions, journal content) — we only preview the first
        # 80 chars of the first string positional arg, which is usually a
        # title/question/id and not sensitive metadata. Bounded length.
        preview = ""
        if args:
            first = args[0]
            if isinstance(first, str):
                preview = f" arg0={first[:80]!r}"
        elif kwargs:
            for k in ("title", "question", "task_id", "execution_id", "recommendation_id"):
                if k in kwargs and isinstance(kwargs[k], str):
                    preview = f" {k}={kwargs[k][:80]!r}"
                    break
        started = time.time()
        logger.info(f"[DevOps] tool ENTER {tool_name} account={account_name}{preview}")
        try:
            result = fn(*args, **kwargs)
            elapsed_ms = int((time.time() - started) * 1000)
            result_len = len(result) if isinstance(result, str) else 0
            logger.info(
                f"[DevOps] tool EXIT {tool_name} account={account_name} "
                f"status=ok elapsed_ms={elapsed_ms} result_len={result_len}"
            )
            return result
        except UnknownServiceError as e:
            elapsed_ms = int((time.time() - started) * 1000)
            logger.error(
                f"[DevOps] tool EXIT {tool_name} account={account_name} "
                f"status=error elapsed_ms={elapsed_ms} "
                f"err=UnknownServiceError: {e}. boto3 in this runtime container "
                f"does not ship the devops-agent service model — bump "
                f"agents/runtime_devops/requirements.txt to boto3>=1.43.6 "
                f"and re-push the runtime image."
            )
            raise
        except ClientError as e:
            elapsed_ms = int((time.time() - started) * 1000)
            err = e.response.get("Error", {}) or {}
            req_id = e.response.get("ResponseMetadata", {}).get("RequestId", "")
            logger.error(
                f"[DevOps] tool EXIT {tool_name} account={account_name} "
                f"status=error elapsed_ms={elapsed_ms} "
                f"code={err.get('Code')} request_id={req_id} msg={err.get('Message')}"
            )
            raise
        except Exception as e:
            elapsed_ms = int((time.time() - started) * 1000)
            logger.error(
                f"[DevOps] tool EXIT {tool_name} account={account_name} "
                f"status=error elapsed_ms={elapsed_ms} "
                f"err_type={type(e).__name__}: {e}",
                exc_info=True,
            )
            raise
    return wrapper


@tool
@_logged_tool
def create_backlog_task(
    title: str,
    description: str,
    task_type: str = "INVESTIGATION",
    priority: str = "HIGH",
) -> str:
    """Start a new investigation or evaluation in the customer's DevOps Agent Space.

    Use this to kick off a root-cause investigation when an alarm fires, or a
    proactive evaluation of the customer's workload. The Agent Space is
    resolved from the current customer context.

    The service may return the task in status "LINKED" if its triage step
    correlates the new task with an existing investigation. In that case the
    task carries a `primaryTaskId` pointing to the original; use
    wait_for_investigation_complete (which follows the link) or pass
    `primaryTaskId` to list_journal_records to read the RCA.

    Args:
        title: Short human-readable title of the task (max 100 chars).
        description: The problem statement or evaluation scope. Include the
            alarm ARN, resource ARN, or brief failure description.
        task_type: "INVESTIGATION" (default) for incident triage, "EVALUATION"
            for a proactive workload assessment.
        priority: One of "CRITICAL", "HIGH" (default), "MEDIUM", "LOW",
            "MINIMAL".
    """
    space_id, space_status = _require_space_id_with_status()
    client = _devops_client(space_id)
    # Title is logged at a bounded length; description is not logged since
    # it can include alarm ARNs / log snippets classified as Confidential
    # (see file header).
    logger.info(
        f"CreateBacklogTask space={space_id} type={task_type} priority={priority} "
        f"title_len={len(title)}"
    )
    resp = client.create_backlog_task(
        agentSpaceId=space_id,
        title=title[:100],
        description=description,
        taskType=task_type,
        priority=priority,
    )
    out = {
        "taskId": resp.get("taskId"),
        "executionId": resp.get("executionId"),
        "status": "queued",
    }
    caveat = _topology_caveat(space_status, space_id)
    if caveat:
        out["caveat"] = caveat
    return json.dumps(out)


@tool
@_logged_tool
def get_backlog_task(task_id: str) -> str:
    """Get the metadata and current status of a backlog task (investigation or evaluation)."""
    space_id = _require_space_id()
    client = _devops_client(space_id)
    logger.info(f"GetBacklogTask space={space_id} task={task_id}")
    resp = client.get_backlog_task(agentSpaceId=space_id, taskId=task_id)
    # Strip noisy envelope fields for LLM context efficiency.
    resp.pop("ResponseMetadata", None)
    return json.dumps(resp, default=str)


@tool
@_logged_tool
def list_backlog_tasks(task_type: Optional[str] = None, max_results: int = 20) -> str:
    """List recent backlog tasks (investigations + evaluations) for the customer.

    Transparently pages through NextToken responses until either `max_results`
    are collected or the service reports no more pages. `max_results` is an
    upper cap — callers asking for 100 never get more than 100 even if the
    service would return thousands.

    Args:
        task_type: Optional filter — "INVESTIGATION" or "EVALUATION". Omit for both.
        max_results: Cap on number of tasks returned (default 20).
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    cap = max(1, min(max_results, 200))
    base = {"agentSpaceId": space_id}
    if task_type:
        # filter.taskType / priority / status are list-typed in the boto3
        # service model; passing a bare string raises ParamValidationError.
        base["filter"] = {"taskType": [task_type]}
    logger.info(f"ListBacklogTasks space={space_id} filter={base.get('filter')} cap={cap}")
    tasks = _paginate(client.list_backlog_tasks, "tasks", cap, **base)
    return json.dumps({"tasks": tasks, "count": len(tasks)}, default=str)


@tool
@_logged_tool
def list_journal_records(execution_id: str, max_records: int = 50) -> str:
    """Stream the agent's findings, hypotheses, and root-cause entries for an execution.

    Each execution (returned by create_backlog_task or list_executions) has a
    journal — a timeline of the agent's reasoning, tool calls, and conclusions.
    Use this to surface the current state of an investigation or its final RCA.
    Pages through NextToken responses up to `max_records`.
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    cap = max(1, min(max_records, 500))
    logger.info(f"ListJournalRecords space={space_id} exec={execution_id} cap={cap}")
    records = _paginate(
        client.list_journal_records, "records", cap,
        page_max=100,
        agentSpaceId=space_id, executionId=execution_id,
    )
    return json.dumps({"records": records, "count": len(records)}, default=str)


# Per the User Guide (pg. 187, 191), every investigation/mitigation produces
# a single canonical summary record in the journal whose `record_type` ends in
# `_summary_md`. EventBridge "Investigation Completed" events also carry the
# matching `summary_record_id`. Filtering by these record types gives the LLM
# the same markdown the web app shows, instead of the full reasoning timeline.
_SUMMARY_RECORD_TYPES = frozenset({
    "investigation_summary_md",
    "mitigation_summary_md",
})


@tool
@_logged_tool
def get_investigation_summary(execution_id: str) -> str:
    """Return the canonical markdown RCA / mitigation summary for an execution.

    Filters journal records to the summary records the DevOps Agent writes at
    the end of an investigation (or after a mitigation runs). Use this instead
    of list_journal_records when the user asks for the RCA, summary, root
    cause, or "what happened" — it returns 1-2 short markdown blobs instead of
    a 100-record timeline. Falls back to status+latest_record_type when the
    investigation has not produced a summary yet.
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    logger.info(f"GetInvestigationSummary space={space_id} exec={execution_id}")
    records = _paginate(
        client.list_journal_records, "records", 100,
        page_max=100,
        agentSpaceId=space_id, executionId=execution_id,
    )
    summaries: list = []
    latest_type: Optional[str] = None
    for rec in records:
        rec_type = rec.get("recordType") or rec.get("record_type") or ""
        latest_type = rec_type or latest_type
        if rec_type in _SUMMARY_RECORD_TYPES:
            content = (
                rec.get("content")
                or rec.get("body")
                or (rec.get("data") or {}).get("content")
                or ""
            )
            summaries.append({"recordType": rec_type, "content": content})
    if summaries:
        return json.dumps({
            "executionId": execution_id,
            "summaries": summaries,
            "summary_count": len(summaries),
        }, default=str)
    return json.dumps({
        "executionId": execution_id,
        "summaries": [],
        "summary_count": 0,
        "note": (
            "Investigation has not produced a summary record yet "
            f"(records_seen={len(records)}, latest_record_type={latest_type!r}). "
            "Either the investigation is still running or it terminated without "
            "an RCA. Try list_journal_records to see the raw timeline."
        ),
    }, default=str)


@tool
@_logged_tool
def list_recommendations(
    task_id: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    max_results: int = 20,
) -> str:
    """List Ops-Backlog recommendations produced by evaluations in the Agent Space.

    Transparently pages through NextToken responses up to `max_results`.

    Args:
        task_id: Optional — restrict to a single evaluation task.
        status: Optional — one of the service's API status values:
            PROPOSED (new, awaiting review), ACCEPTED ("Keep" in the web app),
            REJECTED ("Discard"), CLOSED, COMPLETED ("Implemented"),
            UPDATE_IN_PROGRESS.
        priority: Optional priority filter ("CRITICAL" / "HIGH" / "MEDIUM" / "LOW" / "MINIMAL").
        max_results: Max items returned (default 20).
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    cap = max(1, min(max_results, 200))
    base = {"agentSpaceId": space_id}
    if task_id:
        base["taskId"] = task_id
    if status:
        base["status"] = status
    if priority:
        base["priority"] = priority
    logger.info(
        f"ListRecommendations space={space_id} task={task_id} status={status} cap={cap}"
    )
    recs = _paginate(client.list_recommendations, "recommendations", cap, **base)
    return json.dumps({"recommendations": recs, "count": len(recs)}, default=str)


@tool
@_logged_tool
def update_recommendation_status(
    recommendation_id: str,
    status: str,
    additional_context: Optional[str] = None,
) -> str:
    """Mark a recommendation as Kept, Discarded, or Implemented.

    Args:
        recommendation_id: The recommendation identifier from list_recommendations.
        status: Either an API value or a web-app label. Accepted forms:
            - API:  PROPOSED, ACCEPTED, REJECTED, CLOSED, COMPLETED, UPDATE_IN_PROGRESS
            - Web app: KEEP / KEPT (=ACCEPTED), DISCARD / DISCARDED (=REJECTED),
              IMPLEMENT / IMPLEMENTED (=COMPLETED). User Guide pg 4478 names
              the web-app labels; the API uses the values on the left.
        additional_context: Optional free-text note explaining the decision.
    """
    # Map web-app labels (what the LLM is most likely to pass) onto the API
    # enum that boto3 actually validates against. Unknown values pass through
    # so the service rejects them with a clear ValidationError.
    _UI_TO_API = {
        "KEEP": "ACCEPTED", "KEPT": "ACCEPTED",
        "DISCARD": "REJECTED", "DISCARDED": "REJECTED",
        "IMPLEMENT": "COMPLETED", "IMPLEMENTED": "COMPLETED",
    }
    api_status = _UI_TO_API.get(status.upper(), status.upper())

    space_id = _require_space_id()
    client = _devops_client(space_id)
    kwargs = {
        "agentSpaceId": space_id,
        "recommendationId": recommendation_id,
        "status": api_status,
    }
    if additional_context:
        kwargs["additionalContext"] = additional_context
    logger.info(
        f"UpdateRecommendation space={space_id} rec={recommendation_id} "
        f"status_in={status!r} status_api={api_status}"
    )
    resp = client.update_recommendation(**kwargs)
    resp.pop("ResponseMetadata", None)
    return json.dumps(resp, default=str)


@tool
@_logged_tool
def approve_or_cancel_task(task_id: str, action: str) -> str:
    """Approve a mitigation plan or cancel an active investigation/evaluation.

    Use APPROVE when a task is in PENDING_CUSTOMER_APPROVAL and the operator
    accepts the agent's proposed remediation. Use CANCEL to abort an active
    task. Both paths translate to the service's UpdateBacklogTask call with
    the matching taskStatus value.

    Args:
        task_id: Task identifier returned by create_backlog_task.
        action: One of "APPROVE" (PENDING_CUSTOMER_APPROVAL → IN_PROGRESS) or
            "CANCEL" (any non-terminal state → CANCELED).
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    target_status = {"APPROVE": "IN_PROGRESS", "CANCEL": "CANCELED"}.get(action.upper())
    if not target_status:
        return json.dumps({"error": f"action must be APPROVE or CANCEL, got {action!r}"})
    logger.info(
        f"UpdateBacklogTask space={space_id} task={task_id} taskStatus={target_status}"
    )
    resp = client.update_backlog_task(
        agentSpaceId=space_id, taskId=task_id, taskStatus=target_status,
    )
    resp.pop("ResponseMetadata", None)
    return json.dumps({"action": action.upper(), "result": resp}, default=str)


@tool
@_logged_tool
def get_recommendation(
    recommendation_id: str,
    version: Optional[int] = None,
) -> str:
    """Read full detail (incidents prevented, implementation guidance) for one rec.

    Use this after list_recommendations to drill into a specific
    recommendation. The list call returns sparse summaries for context
    efficiency; this call returns the full structure including the
    implementation steps the LLM can summarize for the user.

    Args:
        recommendation_id: ID returned by list_recommendations.
        version: Optional historical version to fetch a specific
            revision; omit for the current version.
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    kwargs = {"agentSpaceId": space_id, "recommendationId": recommendation_id}
    if version is not None:
        kwargs["recommendationVersion"] = version
    logger.info(
        f"GetRecommendation space={space_id} rec={recommendation_id} version={version}"
    )
    resp = client.get_recommendation(**kwargs)
    resp.pop("ResponseMetadata", None)
    return json.dumps(resp, default=str)


@tool
@_logged_tool
def list_task_executions(task_id: str, max_results: int = 10) -> str:
    """Enumerate executions (runs) of a single backlog task.

    A task can have multiple executions when re-run. Each execution has its
    own journal — pair this with list_journal_records(execution_id) to read
    a specific run's reasoning. Pages through nextToken up to max_results.
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    cap = max(1, min(max_results, 100))
    logger.info(f"ListExecutions space={space_id} task={task_id} cap={cap}")
    executions = _paginate(
        client.list_executions, "executions", cap,
        agentSpaceId=space_id, taskId=task_id,
    )
    return json.dumps({"executions": executions, "count": len(executions)}, default=str)


# Chat is keyed on `executionId` in this service: CreateChat returns
# {executionId, createdAt}; SendMessage takes executionId and returns an
# event stream (boto3 EventStream iterator) carrying the assistant's reply
# inline as contentBlockStart/Delta/Stop events. ListPendingMessages is a
# separate inbox-style API used for clients that miss the live stream.

def _consume_send_message_events(send_resp, timeout_s: float = 25.0):
    """Drain the EventStream returned by SendMessage and assemble assistant text.

    Per the boto3 service model, SendMessage's `events` field is an event
    stream (`serialization: {'eventstream': True}`); iterating yields a
    sequence of single-event dicts. The assistant's reply is delivered as a
    sequence of `contentBlockStart` → `contentBlockDelta` (incremental
    chunks) → `contentBlockStop` (carries the final `text` for that block)
    events, terminated by `responseCompleted` or `responseFailed`. Returns
    (assistant_text or None, list of raw events seen).

    Bounded by `timeout_s` defensively — a runaway stream cannot hang the
    chat turn (Strands tools are not interruptible mid-call). The default
    is 25 s, tied to the supervisor's outbound A2A `read_timeout` of 120 s
    in `agents/runtime/a2a_client_helper.py`: combined with CreateChat +
    a possible stale-chat replay (CreateChat + 25 s + CreateChat + 25 s ≈
    52 s worst case), this keeps the round-trip well under 120 s.

    A "first block stopped" fast-path tightens the deadline to +5 s once a
    complete content block has been emitted — when the agent has already
    started producing text, the rest of the stream typically arrives within
    a couple of seconds, and waiting the full 25 s adds latency to every
    successful call without changing the answer.
    """
    deadline = time.time() + max(5.0, min(timeout_s, 300.0))
    raw_events: list = []
    text_blocks: list = []
    deltas_by_index: dict = {}
    final = None
    error = None

    events_iter = send_resp.get("events")
    if events_iter is None:
        return None, raw_events

    for event in events_iter:
        if time.time() > deadline:
            logger.warning("SendMessage event-stream timeout reached")
            break
        # Each `event` is a dict with exactly one populated key.
        raw_events.append(event)
        if "contentBlockStop" in event:
            stop = event["contentBlockStop"] or {}
            idx = stop.get("index")
            # The Stop event sometimes carries the final `text`, sometimes
            # not — service contract leaves it optional. Fall back to the
            # accumulated deltas for this block index.
            text = stop.get("text")
            if not text and idx in deltas_by_index:
                text = "".join(deltas_by_index[idx])
            if text:
                text_blocks.append(text)
                # Fast-path: once a complete block has been emitted, give the
                # rest of the stream a short tail (5 s) instead of the full
                # ceiling. A typical good response sends one or more blocks
                # in close succession then `responseCompleted`; after
                # `responseCompleted` the loop already breaks. Tightening
                # here matters only for the case where the stream is closed
                # without an explicit terminator — we return what we have
                # without sitting on the connection.
                tail_deadline = time.time() + 5.0
                if tail_deadline < deadline:
                    deadline = tail_deadline
        elif "contentBlockDelta" in event:
            # Per the boto3 service model, contentBlockDelta.delta is a
            # discriminated union: `textDelta.text` for prose, `jsonDelta.partialJson`
            # for tool-use payloads. Only the textDelta path produces user-
            # visible answer content; jsonDelta chunks are tool inputs we
            # ignore. (`event["contentBlockDelta"]["delta"]["text"]` does
            # NOT exist — that was the silent zero-text bug observed on
            # 2026-05-11 when the stream completed cleanly with 0 text.)
            d = event["contentBlockDelta"] or {}
            idx = d.get("index")
            inner = d.get("delta") or {}
            chunk = (inner.get("textDelta") or {}).get("text") if isinstance(inner, dict) else None
            if chunk and idx is not None:
                deltas_by_index.setdefault(idx, []).append(chunk)
        elif "responseCompleted" in event:
            final = "completed"
            break
        elif "responseFailed" in event:
            f = event["responseFailed"] or {}
            error = {
                "code": f.get("errorCode"),
                "message": f.get("errorMessage"),
            }
            final = "failed"
            break
    answer = "\n".join(text_blocks) if text_blocks else None
    logger.info(
        f"SendMessage event-stream consumed events={len(raw_events)} "
        f"blocks={len(text_blocks)} text_chars={len(answer or '')} "
        f"final={final or 'eof'}"
        + (f" error={error}" if error else "")
    )
    return answer, raw_events


@tool
@_logged_tool
def ask_topology_question(question: str) -> str:
    """Ask a natural-language question about the customer's application topology.

    The DevOps Agent service does not expose a programmatic topology API — the
    topology graph is only queryable through a chat session. Multi-turn
    conversations are supported: the first call creates a chat in the
    customer's Agent Space, subsequent calls within the same request reuse
    the executionId so follow-up questions retain context (e.g. "what are the
    dependencies of payments?" → "and what about downstream?"). Call
    reset_topology_chat() if the subject changes to force a fresh chat.

    Args:
        question: Dependency / topology / blast-radius question in natural
            language.
    """
    space_id, space_status = _require_space_id_with_status()
    client = _devops_client(space_id)

    exec_id = _ctx_mod._current_ctx.get("devops_chat_execution_id")
    reused = bool(exec_id)
    if not exec_id:
        logger.info(f"CreateChat space={space_id} (new topology session)")
        chat = client.create_chat(agentSpaceId=space_id)
        exec_id = chat.get("executionId")
        if not exec_id:
            return json.dumps(
                {"error": "CreateChat did not return an executionId", "raw": chat},
                default=str,
            )
        _ctx_mod._current_ctx["devops_chat_execution_id"] = exec_id
    else:
        logger.info(f"Reusing topology chat exec={exec_id} for follow-up")

    # Do not log the question body — topology questions may reference resource
    # ARNs / account IDs / service names classified as Confidential per this
    # file's security header.
    logger.info(f"SendMessage exec={exec_id} question_len={len(question)}")
    send_resp = client.send_message(
        agentSpaceId=space_id,
        executionId=exec_id,
        content=question,
    )

    # SendMessage's `events` field is a boto3 EventStream iterator (per the
    # service model's `eventstream: True` serialization). The assistant's
    # reply arrives as contentBlockStart/Delta/Stop events terminated by
    # responseCompleted; consume the stream to assemble the answer text.
    answer, raw_events = _consume_send_message_events(send_resp, timeout_s=25.0)

    # Service-observed pattern: SendMessage on a chat that has already emitted
    # responseCompleted returns ~5 system events with 0 content blocks. Drop
    # the stale exec, open a fresh chat, replay the question once. Only retry
    # on cache hits — a fresh-chat empty reply is a real "no answer" signal
    # we surface verbatim so the LLM can pivot rather than retry pointlessly.
    if answer is None and reused:
        logger.info(f"Reused chat exec={exec_id} returned 0 blocks; opening fresh chat")
        _ctx_mod._current_ctx.pop("devops_chat_execution_id", None)
        chat = client.create_chat(agentSpaceId=space_id)
        exec_id = chat.get("executionId")
        if exec_id:
            _ctx_mod._current_ctx["devops_chat_execution_id"] = exec_id
            logger.info(f"SendMessage exec={exec_id} question_len={len(question)} (replay)")
            send_resp = client.send_message(
                agentSpaceId=space_id,
                executionId=exec_id,
                content=question,
            )
            answer, raw_events = _consume_send_message_events(send_resp, timeout_s=25.0)
    out: dict = {"executionId": exec_id, "answer": answer}
    if answer is None and raw_events:
        # Surface a brief tail so the LLM can fall back to whatever the
        # service did emit (e.g. responseFailed with an errorMessage).
        out["raw_events_tail"] = raw_events[-5:]
    elif answer is None:
        out["note"] = (
            "DevOps Agent chat completed but produced no user-visible text "
            f"(events={len(raw_events)}, text_blocks=0). The agent may have "
            "answered with a tool-use block only or determined the question "
            "is unanswerable from current topology data. Try rephrasing more "
            "specifically (e.g., name the service or resource) or use "
            "list_journal_records on the most recent investigation execution."
        )
    caveat = _topology_caveat(space_status, space_id)
    if caveat:
        out["caveat"] = caveat
    return json.dumps(out, default=str)


@tool
@_logged_tool
def reset_topology_chat() -> str:
    """Start a fresh topology chat session, discarding prior turns.

    Call this when the user changes subject (e.g. from "payments" to "orders")
    so the next ask_topology_question does not inherit unrelated context.
    """
    prior = _ctx_mod._current_ctx.pop("devops_chat_execution_id", None)
    if prior:
        logger.info(f"Reset topology chat (discarded executionId={prior})")
        return json.dumps({"reset": True, "discarded_execution_id": prior})
    return json.dumps({"reset": True, "discarded_execution_id": None})


# DevOps Agent backlog task terminal states. TaskStatus enum from the service
# model: PENDING_TRIAGE, LINKED, PENDING_START, IN_PROGRESS,
# PENDING_CUSTOMER_APPROVAL, COMPLETED, FAILED, TIMED_OUT, CANCELED.
# LINKED is terminal for *this* task — the service's triage step correlated it
# with an existing investigation (`primaryTaskId`) so no separate journal is
# produced; callers wanting the RCA must follow the link.
_TERMINAL_TASK_STATES = frozenset({
    "COMPLETED", "FAILED", "CANCELED", "CANCELLED", "TIMED_OUT", "LINKED",
})


@tool
@_logged_tool
def wait_for_investigation_complete(
    task_id: str,
    timeout_seconds: int = 300,
    include_journal: bool = False,
    max_journal_records: int = 50,
) -> str:
    """Poll a backlog task until it reaches a terminal state or timeout.

    Useful after create_backlog_task when the caller wants to block for a
    quick investigation to finish rather than opening a task and polling
    themselves. Uses exponential backoff capped at 30s between polls.

    Args:
        task_id: Task identifier returned by create_backlog_task.
        timeout_seconds: Max wall-clock seconds to wait (default 300,
            capped at 1800). Returns status="timeout" if the task is still
            running when the deadline is hit.
        include_journal: If True, includes a snapshot of the investigation
            journal (up to max_journal_records records) in the response.
        max_journal_records: Cap on journal records included when
            include_journal is True (default 50).
    """
    space_id = _require_space_id()
    client = _devops_client(space_id)
    deadline = time.time() + max(10, min(timeout_seconds, 1800))
    delay = 3.0
    last_status: Optional[str] = None
    task_payload: dict = {}
    logger.info(f"WaitForInvestigation space={space_id} task={task_id} timeout={timeout_seconds}s")
    while time.time() < deadline:
        try:
            resp = client.get_backlog_task(agentSpaceId=space_id, taskId=task_id)
            resp.pop("ResponseMetadata", None)
            task_payload = resp.get("task") or resp.get("backlogTask") or resp
            last_status = (task_payload.get("status") or "").upper()
            if last_status in _TERMINAL_TASK_STATES:
                break
        except ClientError as e:
            # Transient errors (throttling, 5xx) — log and keep polling until
            # the deadline. ResourceNotFoundException is fatal.
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                return json.dumps({"status": "not_found", "taskId": task_id})
            logger.info(f"get_backlog_task poll transient error: {e.response['Error']['Code']}")
        time.sleep(delay)  # nosemgrep: arbitrary-sleep -- intentional: polling DevOps Agent task with bounded timeout
        delay = min(delay * 1.5, 30.0)

    result: dict = {
        "taskId": task_id,
        "status": last_status or "timeout",
        "terminal": last_status in _TERMINAL_TASK_STATES,
        "task": task_payload,
    }

    # If this task was correlated with an existing investigation during
    # triage, surface the link so the caller can fetch RCA from the primary
    # task instead of treating this as a fresh investigation. `primaryTaskId`
    # comes from the GetBacklogTask Task shape; `hasLinkedTasks` is set on
    # the primary side when other tasks have been linked into it.
    primary_task_id = task_payload.get("primaryTaskId")
    if last_status == "LINKED" and primary_task_id:
        result["linkedToTaskId"] = primary_task_id
        try:
            primary_resp = client.get_backlog_task(
                agentSpaceId=space_id, taskId=primary_task_id
            )
            primary_resp.pop("ResponseMetadata", None)
            primary_payload = (
                primary_resp.get("task") or primary_resp.get("backlogTask") or primary_resp
            )
            result["primaryTask"] = primary_payload
            # Prefer the primary's executionId for journal extraction below,
            # since the LINKED task has no journal of its own.
            task_payload = primary_payload
        except ClientError as e:
            logger.info(f"Primary task fetch for LINKED task failed: {e}")

    # Pull the journal only for terminal tasks — streaming a journal that is
    # still being written is noisy and the partial view has little value.
    # Skip when the LINKED primary fetch above failed (no executionId to use).
    if include_journal and result["terminal"]:
        execution_id = task_payload.get("executionId") or task_payload.get("currentExecutionId")
        if execution_id:
            try:
                journal_resp = client.list_journal_records(
                    agentSpaceId=space_id,
                    executionId=execution_id,
                    limit=min(max_journal_records, 100),
                )
                journal_resp.pop("ResponseMetadata", None)
                result["journal"] = (
                    journal_resp.get("records")
                    or journal_resp.get("journalRecords")
                    or []
                )
            except ClientError as e:
                logger.info(f"Journal fetch for terminal task failed: {e}")
    return json.dumps(result, default=str)


# =============================================================================
# Factory
# =============================================================================
def get_devops_tools() -> list:
    """Return the list of Strands tools the DevOps specialist agent exposes."""
    return [
        create_backlog_task,
        get_backlog_task,
        list_backlog_tasks,
        list_journal_records,
        get_investigation_summary,
        list_recommendations,
        update_recommendation_status,
        ask_topology_question,
        reset_topology_chat,
        wait_for_investigation_complete,
        approve_or_cancel_task,
        get_recommendation,
        list_task_executions,
    ]
