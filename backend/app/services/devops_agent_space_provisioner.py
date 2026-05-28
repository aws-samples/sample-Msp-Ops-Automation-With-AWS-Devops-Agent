# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: Onboarding/offboarding helper for AWS DevOps Agent "Agent Spaces".
#   Creates one Agent Space per customer account and wires the customer
#   account up as a "source" of the Agent Space. Called only from
#   backend/app/services/account_service.py during customer onboarding.
# - IAM boundary (MSP side): Every privileged MSP-side call is issued via the
#   DevOps Agent Admin role (sts:AssumeRole on
#   MSPAssistant-DevOpsAgentAdminRole, gated by ExternalId). The ECS task
#   role itself does not carry aidevops:CreateAgentSpace or iam:CreateRole;
#   those permissions only materialize when this provisioner assumes the
#   admin role. A compromised chat request cannot reach these APIs.
# - IAM boundary (customer side): Source-role creation uses the EXISTING
#   msp-credentials cross-account role. That role's CloudFormation bootstrap
#   grants a narrowly-scoped DevOps bootstrap block (see
#   backend/app/core/account_manager.py::_build_cfn_template): IAM CRUD
#   restricted to arn:aws:iam::*:role/MSPDevOpsAgentSource-*, iam:PassRole
#   pinned to aidevops.amazonaws.com, iam:CreateServiceLinkedRole pinned to
#   resource-explorer-2, and Resource Explorer aggregator/view setup.
#   The provisioner cannot create, modify, or pass any other role on the
#   customer side.
# - Data classification: Stores the returned Agent Space ID, Agent Space
#   ARN, per-customer service role ARN, and source role ARN on the
#   `msp-credentials/{name}` secret — same classification boundary as the
#   STS credentials already stored there.
# - TLS: All AWS calls go over AWS-managed TLS endpoints; boto3 verifies
#   the certificate chain by default.
# - Audit logging: Every CreateAgentSpace / DeleteAgentSpace /
#   CreateRole / DeleteRole action is recorded in CloudTrail under the
#   admin role's session principal. The RoleSessionName embeds the
#   customer account name so ops can reconstruct "who onboarded whom".
# - Idempotency: `ensure_agent_space` is safe to call repeatedly — it
#   short-circuits when the secret already contains a devops_agent_space_id
#   and the space is healthy.
"""DevOps Agent Space provisioner — admin-plane operations.

Onboarding flow, invoked from `account_service.create_account`:

    1. Region allowlist check (AWS DevOps Agent is only available in a subset
       of regions per the User Guide).
    2. Assume MSPAssistant-DevOpsAgentAdminRole (confused-deputy guard via
       ExternalId).
    3. Create per-customer MSP-side IAM service role
       `DevOpsAgentRole-{account_name}` (aidevops.amazonaws.com trust with
       aws:SourceAccount + aws:SourceArn ArnLike agentspace/* conditions).
       This is the role DevOps Agent assumes to read MSP-account resources.
    4. Assume the existing msp-credentials cross-account role on the customer
       side; create `MSPDevOpsAgentSource-{msp_account_id}` with the same
       aidevops trust shape but scoped to the customer's account, attach the
       AWS-managed AIDevOpsAgentAccessPolicy, and ensure Resource Explorer
       aggregator + view exist.
    5. Call `devops-agent:CreateAgentSpace` in the MSP account.
    6. Call `AssociateService(serviceId="aws",
       configuration.aws={accountType:"monitor", ...})` to register the MSP
       service role as the monitor source, then
       `AssociateService(configuration.sourceAws={accountType:"source", ...})`
       to register the customer's source role.
    7. Write `devops_agent_space_id`, `devops_agent_space_arn`,
       `devops_space_role_arn`, and `devops_customer_source_role_arn` back to
       the `msp-credentials/{name}` secret.
"""
import json
import logging
import os
import time
from typing import Dict, Optional, Tuple

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# Local import — provisioning_jobs is the durable-state layer for this module.
# `ensure_agent_space` reads the job row at entry to skip steps already
# completed in a prior run, and writes through `advance_step` after each
# AWS-mutating call so a crash mid-flight leaves enough state for another
# container to resume from the last completed step.
from app.services import provisioning_jobs

logger = logging.getLogger(__name__)


# One-time SDK probe — surfaces the most common failure mode (wrong boto3 pin)
# at module import. The DevOps Agent service model ships in boto3 1.43.0+; on
# older releases every call here raises UnknownServiceError, which the existing
# error handlers catch and silently degrade to "stale cached status", leaving
# the UI stuck on "Topology building" forever.
_DEVOPS_SERVICE_AVAILABLE = "devops-agent" in boto3.Session().get_available_services()
logger.info(
    f"[DevOps] Provisioner import: boto3={boto3.__version__}, "
    f"devops-agent service available={_DEVOPS_SERVICE_AVAILABLE}"
)
if not _DEVOPS_SERVICE_AVAILABLE:
    logger.error(
        "[DevOps] boto3 in this container does not ship the devops-agent service "
        "model. Bump backend/requirements.txt to boto3>=1.43.6. Symptoms: every "
        "list_associations call raises UnknownServiceError; UI right-rail "
        "indicator stays on 'Topology building'; check_agent_space_status logs "
        "warnings but returns the cached status instead of refreshing it."
    )


# =============================================================================
# Module-level configuration
# =============================================================================
_MSP_REGION = os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1"))
_ADMIN_ROLE_ARN = os.environ.get("DEVOPS_ADMIN_ROLE_ARN", "")
_ADMIN_EXTERNAL_ID = os.environ.get("DEVOPS_ADMIN_EXTERNAL_ID", "msp-devops-admin")
_SECRETS_PREFIX = os.environ.get("MSP_SECRETS_PREFIX", "msp-credentials")

# boto3 timeouts — DevOps Agent onboarding calls can take 30-60s for the
# underlying service to provision resources. 180s is the upper bound we want
# the backend to hold for a single AWS call during onboarding.
_BOTO_CONFIG = Config(read_timeout=180, connect_timeout=10, retries={"max_attempts": 3})

_TOPOLOGY_POLL_TIMEOUT_S = int(os.environ.get("DEVOPS_TOPOLOGY_POLL_TIMEOUT_S", "900"))

# AssociateService verifies the supplied role by assuming it (session name
# "monitorVerificationAssociationRoleSession"). With a freshly created IAM
# role, that assume can race trust-policy propagation and surface as a
# ValidationException. Bounded retry window — propagation typically completes
# within 30s; 90s is the safety net before giving up.
_ASSOC_PROPAGATION_DEADLINE_S = 90
_TRUST_VALIDATION_HINTS = (
    "verify the role's trust policy",
    "invalid sts role configuration",
)

# Optional MSP-wide customer-managed KMS key for encrypting Agent Space data
# at rest. If unset, CreateAgentSpace uses the AWS-owned default key. Operators
# who require a CMK for compliance set this env var at deploy time; per-customer
# overrides come in via ensure_agent_space(kms_key_arn=...).
_DEFAULT_KMS_KEY_ARN = os.environ.get("DEVOPS_AGENT_SPACE_KMS_KEY_ARN", "").strip() or None

# AWS DevOps Agent is only available in a subset of regions
# (per AWS DevOps Agent User Guide, "Supported Regions", pg. 21).
# Creating an Agent Space in an unsupported region would fail with an
# InvalidParameterException far enough into onboarding to be painful; we
# fail fast here instead.
_SUPPORTED_REGIONS = frozenset({
    "us-east-1",
    "us-west-2",
    "ap-southeast-2",
    "ap-northeast-1",
    "eu-central-1",
    "eu-west-1",
})

# Name of the customer-side IAM role the provisioner creates. Kept static
# (no customer name in it) because:
#   - one Agent Space per customer => one source role per customer account;
#   - the customer CFN bootstrap pins this exact name-prefix; pinning MSP
#     account id into the suffix means multiple MSP deployments onboarding
#     the same customer account don't collide.
_CUSTOMER_SOURCE_ROLE_NAME_FMT = "MSPDevOpsAgentSource-{msp_account_id}"

# Resource Explorer view name used for topology discovery. Pinned so that
# repeat onboarding for the same customer account is idempotent.
_CUSTOMER_TOPOLOGY_VIEW_NAME = "msp-devops-topology"


def _devops_service_trust(msp_account_id: str, region: str) -> Dict:
    """Return the aidevops service-principal trust policy.

    Per AWS DevOps Agent User Guide (pg. 27-28, 32-33), the role assumed by
    the DevOps Agent service itself must be trusted by
    `aidevops.amazonaws.com` with confused-deputy protections:

      - aws:SourceAccount pins the calling (monitoring) account.
      - aws:SourceArn ArnLike agentspace/* pins the calling agent space
        namespace, preventing a different AWS customer from assuming this
        role via aidevops in their own account.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "aidevops.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": msp_account_id},
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:aidevops:{region}:{msp_account_id}:agentspace/*"
                        )
                    },
                },
            }
        ],
    }


# Inline permissions needed by the MSP-side Agent Space service role to
# enable topology discovery via Resource Explorer (creating the SLR once per
# account + reading views). Kept inline rather than managed so the blast
# radius is visible.
_RESOURCE_EXPLORER_INLINE = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "iam:CreateServiceLinkedRole",
            ],
            "Resource": "*",
            # Resource: * is required because CreateServiceLinkedRole is
            # account-scoped and does not support resource-level permissions.
            # See: https://docs.aws.amazon.com/IAM/latest/UserGuide/using-service-linked-roles.html
            "Condition": {
                "StringEquals": {
                    "iam:AWSServiceName": "resource-explorer-2.amazonaws.com"
                }
            },
        },
        {
            "Effect": "Allow",
            "Action": [
                "resource-explorer-2:Search",
                "resource-explorer-2:GetView",
                "resource-explorer-2:ListViews",
                "resource-explorer-2:ListResources",
            ],
            "Resource": "*",
            # Resource: * is required because topology discovery walks all
            # views/indexes in the account; the service itself enforces view
            # visibility at call time. AWS Resource Explorer IAM ref:
            # https://docs.aws.amazon.com/resource-explorer/latest/userguide/security-iam.html
        },
    ],
}


# =============================================================================
# Helpers — assume admin role and build clients under it
# =============================================================================
def _assume_admin_role() -> Dict[str, str]:
    """Assume the DevOps Agent Admin role and return short-lived credentials."""
    if not _ADMIN_ROLE_ARN:
        raise RuntimeError(
            "DEVOPS_ADMIN_ROLE_ARN is not set. Check CDK backend stack deploy "
            "(it writes the env var via agentcore_resources)."
        )
    # Fail-fast on a missing or placeholder ExternalId. The CDK trust policy
    # requires an exact match including the account-id suffix; a misconfigured
    # ECS task definition would otherwise AssumeRole with the placeholder
    # string. See finding F-SEC-01.
    if not _ADMIN_EXTERNAL_ID or _ADMIN_EXTERNAL_ID == "msp-devops-admin":
        raise RuntimeError(
            "DEVOPS_ADMIN_EXTERNAL_ID is not set or uses the placeholder "
            "value 'msp-devops-admin'. The CDK stack renders the real value "
            "as 'msp-devops-admin-{account_id}' and writes it into the ECS "
            "task definition; verify backend_stack.py was deployed and the "
            "task definition was refreshed."
        )
    sts = boto3.client("sts", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    session_name = f"msp-devops-provisioner-{int(time.time())}"[:64]
    resp = sts.assume_role(
        RoleArn=_ADMIN_ROLE_ARN,
        RoleSessionName=session_name,
        ExternalId=_ADMIN_EXTERNAL_ID,
        DurationSeconds=3600,
    )
    c = resp["Credentials"]
    return {
        "aws_access_key_id": c["AccessKeyId"],
        "aws_secret_access_key": c["SecretAccessKey"],
        "aws_session_token": c["SessionToken"],
    }


def _admin_client(service: str, region: Optional[str] = None):
    """Build a boto3 client authenticated as the DevOps Agent Admin role."""
    creds = _assume_admin_role()
    return boto3.client(
        service,
        region_name=region or _MSP_REGION,
        config=_BOTO_CONFIG,
        **creds,
    )


def _msp_account_id_from_admin_role() -> str:
    """Parse the MSP account id out of DEVOPS_ADMIN_ROLE_ARN.

    Falls back to sts:GetCallerIdentity under the task role if the env var
    isn't set (shouldn't happen in deployed environments). Used when the
    msp-credentials secret doesn't carry an explicit msp_account_id field.
    """
    if _ADMIN_ROLE_ARN:
        try:
            return _ADMIN_ROLE_ARN.split(":")[4]
        except (IndexError, AttributeError):
            pass
    sts = boto3.client("sts", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    return sts.get_caller_identity()["Account"]


def _assume_customer_role(secret: Dict, account_id: str) -> Dict[str, str]:
    """Assume the existing msp-credentials cross-account role in the customer account.

    Returns short-lived credentials scoped to the customer. Used only by
    onboarding to create the customer-side DevOps source role and configure
    Resource Explorer — nothing else in this module reaches customer IAM.
    """
    role_name = secret.get("role_name")
    role_arn = secret.get("role_arn") or (
        f"arn:aws:iam::{account_id}:role/{role_name}" if role_name else None
    )
    external_id = secret.get("external_id")
    if not role_arn or not external_id:
        raise RuntimeError(
            "Customer msp-credentials entry is missing role_arn / external_id. "
            "Run prepare_account + create_account first."
        )

    sts = boto3.client("sts", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    session_name = f"msp-devops-bootstrap-{int(time.time())}"[:64]
    resp = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName=session_name,
        ExternalId=external_id,
        DurationSeconds=3600,
    )
    c = resp["Credentials"]
    return {
        "aws_access_key_id": c["AccessKeyId"],
        "aws_secret_access_key": c["SecretAccessKey"],
        "aws_session_token": c["SessionToken"],
    }


def _customer_client(service: str, customer_creds: Dict[str, str], region: str):
    """Build a boto3 client using customer-side short-lived credentials."""
    return boto3.client(
        service,
        region_name=region,
        config=_BOTO_CONFIG,
        **customer_creds,
    )


# =============================================================================
# MSP-side per-customer IAM service role
# =============================================================================
def _ensure_space_service_role(account_name: str, msp_account_id: str, region: str) -> str:
    """Create (or return) the MSP-side DevOpsAgentRole-{account_name} IAM role.

    This is the role the DevOps Agent service assumes to investigate MSP-
    account resources (the "monitor" source). Idempotent.
    """
    iam = _admin_client("iam")
    role_name = f"DevOpsAgentRole-{account_name}"
    trust = _devops_service_trust(msp_account_id, region)

    try:
        existing = iam.get_role(RoleName=role_name)
        logger.info(
            f"[DevOps] Reusing existing MSP-side service role "
            f"{existing['Role']['Arn']} for {account_name}"
        )
        # Refresh trust policy in case SourceAccount/SourceArn pinning was
        # added after the role was first created. update_assume_role_policy
        # is idempotent.
        iam.update_assume_role_policy(
            RoleName=role_name,
            PolicyDocument=json.dumps(trust),
        )
        return existing["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise

    logger.info(f"[DevOps] Creating MSP-side service role {role_name} for {account_name}")
    created = iam.create_role(
        RoleName=role_name,
        AssumeRolePolicyDocument=json.dumps(trust),
        Description=(
            "Role assumed by the AWS DevOps Agent service to investigate the "
            f"MSP side of customer {account_name}'s environment. Created by "
            "MSP Ops Automation onboarding."
        ),
        Tags=[
            {"Key": "msp:customer", "Value": account_name},
            {"Key": "msp:purpose", "Value": "devops-agent-space"},
        ],
    )
    iam.attach_role_policy(
        RoleName=role_name,
        PolicyArn="arn:aws:iam::aws:policy/AIDevOpsAgentAccessPolicy",
    )
    iam.put_role_policy(
        RoleName=role_name,
        PolicyName="ResourceExplorerAccess",
        PolicyDocument=json.dumps(_RESOURCE_EXPLORER_INLINE),
    )
    logger.info(
        f"[DevOps] Created MSP-side service role {created['Role']['Arn']} for "
        f"{account_name}; trust-policy propagation deadline={_ASSOC_PROPAGATION_DEADLINE_S}s"
    )
    return created["Role"]["Arn"]


def _delete_space_service_role(account_name: str) -> None:
    """Detach/inline-delete and remove the MSP-side service role. Idempotent."""
    iam = _admin_client("iam")
    role_name = f"DevOpsAgentRole-{account_name}"
    try:
        iam.detach_role_policy(
            RoleName=role_name,
            PolicyArn="arn:aws:iam::aws:policy/AIDevOpsAgentAccessPolicy",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("NoSuchEntity",):
            logger.warning(f"detach_role_policy {role_name}: {e}")
    try:
        iam.delete_role_policy(RoleName=role_name, PolicyName="ResourceExplorerAccess")
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("NoSuchEntity",):
            logger.warning(f"delete_role_policy {role_name}: {e}")
    try:
        iam.delete_role(RoleName=role_name)
        logger.info(f"Deleted MSP-side service role {role_name}")
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            logger.warning(f"delete_role {role_name}: {e}")


# =============================================================================
# Customer-side source role + Resource Explorer bootstrap
# =============================================================================
def _ensure_customer_source_role(
    customer_creds: Dict[str, str],
    msp_account_id: str,
    region: str,
    account_name: str,
) -> str:
    """Create (or return) the customer-side MSPDevOpsAgentSource role.

    This is the role the DevOps Agent service assumes to read the CUSTOMER's
    resources. Trust is granted to `aidevops.amazonaws.com` with aws:SourceAccount
    pinned to the MSP account and aws:SourceArn pinned to the MSP account's
    agentspace/* namespace (PDF pg. 32-33).

    Uses the existing msp-credentials cross-account role for authorization.
    That role's CloudFormation bootstrap grants a narrowly-scoped IAM
    permission set restricted to this exact role name prefix (see
    account_manager._build_cfn_template).
    """
    iam = _customer_client("iam", customer_creds, region)
    role_name = _CUSTOMER_SOURCE_ROLE_NAME_FMT.format(msp_account_id=msp_account_id)
    trust = _devops_service_trust(msp_account_id, region)

    try:
        existing = iam.get_role(RoleName=role_name)
        logger.info(f"Reusing existing customer-side source role {role_name}")
        iam.update_assume_role_policy(
            RoleName=role_name,
            PolicyDocument=json.dumps(trust),
        )
        return existing["Role"]["Arn"]
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            raise

    logger.info(f"Creating customer-side source role {role_name} for {account_name}")
    created = iam.create_role(
        RoleName=role_name,
        AssumeRolePolicyDocument=json.dumps(trust),
        Description=(
            "Role assumed by AWS DevOps Agent to read this account's resources "
            f"on behalf of MSP account {msp_account_id}. Managed by MSP Ops "
            "Automation onboarding - do not edit."
        ),
        Tags=[
            {"Key": "msp:customer", "Value": account_name},
            {"Key": "msp:purpose", "Value": "devops-agent-source"},
            {"Key": "msp:managed-by", "Value": "msp-ops-automation"},
        ],
    )
    iam.attach_role_policy(
        RoleName=role_name,
        PolicyArn="arn:aws:iam::aws:policy/AIDevOpsAgentAccessPolicy",
    )
    return created["Role"]["Arn"]


def _delete_customer_source_role(
    customer_creds: Dict[str, str],
    msp_account_id: str,
    region: str,
) -> None:
    """Offboarding: detach the managed policy and delete the source role. Idempotent."""
    iam = _customer_client("iam", customer_creds, region)
    role_name = _CUSTOMER_SOURCE_ROLE_NAME_FMT.format(msp_account_id=msp_account_id)
    try:
        iam.detach_role_policy(
            RoleName=role_name,
            PolicyArn="arn:aws:iam::aws:policy/AIDevOpsAgentAccessPolicy",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            logger.warning(f"detach customer source role policy: {e}")
    try:
        iam.delete_role(RoleName=role_name)
        logger.info(f"Deleted customer-side source role {role_name}")
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchEntity":
            logger.warning(f"delete customer source role: {e}")


def _ensure_customer_resource_explorer(
    customer_creds: Dict[str, str], region: str
) -> None:
    """Ensure the customer account has a Resource Explorer aggregator index + view.

    DevOps Agent topology discovery relies on Resource Explorer to walk
    resources outside CloudFormation. Without an aggregator index and view,
    topology is partial and investigations return weaker RCA.

    Idempotent.
    """
    re2 = _customer_client("resource-explorer-2", customer_creds, region)

    # --- aggregator index ---
    try:
        listed = re2.list_indexes()
    except ClientError as e:
        logger.warning(f"ListIndexes in customer account: {e}; skipping RE bootstrap")
        return

    indexes = listed.get("Indexes", [])
    aggregator = next(
        (i for i in indexes if i.get("Region") == region and i.get("Type") == "AGGREGATOR"),
        None,
    )
    local = next(
        (i for i in indexes if i.get("Region") == region and i.get("Type") == "LOCAL"),
        None,
    )

    if aggregator:
        logger.info(f"Customer aggregator index already present in {region}")
    elif local:
        logger.info(f"Promoting local Resource Explorer index in {region} to aggregator")
        try:
            re2.update_index_type(Arn=local["Arn"], Type="AGGREGATOR")
        except ClientError as e:
            logger.warning(f"UpdateIndexType: {e}")
    else:
        logger.info(f"Creating Resource Explorer aggregator index in customer {region}")
        try:
            created = re2.create_index()
        except ClientError as e:
            logger.warning(f"CreateIndex: {e}")
            return
        # Wait for the index to become ACTIVE before promoting to AGGREGATOR.
        # Typical provisioning time is ~20s.
        deadline = time.time() + 120
        state = None
        while time.time() < deadline:
            try:
                got = re2.get_index()
                state = got.get("State")
                if state == "ACTIVE":
                    break
            except ClientError:
                pass
            time.sleep(5)  # nosemgrep: arbitrary-sleep -- intentional: polling Resource Explorer index creation with bounded timeout
        if state != "ACTIVE":
            logger.warning(
                f"Resource Explorer index did not become ACTIVE within timeout "
                f"(state={state!r}); continuing anyway"
            )
        try:
            re2.update_index_type(Arn=created["Arn"], Type="AGGREGATOR")
        except ClientError as e:
            logger.warning(f"UpdateIndexType post-create: {e}")

    # --- aggregator view ---
    try:
        views = re2.list_views().get("Views", [])
    except ClientError as e:
        logger.warning(f"ListViews: {e}")
        return
    if any(v.endswith(f":view/{_CUSTOMER_TOPOLOGY_VIEW_NAME}/") or v.endswith(f"/{_CUSTOMER_TOPOLOGY_VIEW_NAME}") for v in views):
        logger.info(f"Resource Explorer view '{_CUSTOMER_TOPOLOGY_VIEW_NAME}' already present")
        return
    try:
        re2.create_view(
            ViewName=_CUSTOMER_TOPOLOGY_VIEW_NAME,
            IncludedProperties=[{"Name": "tags"}],
        )
        logger.info(f"Created Resource Explorer view '{_CUSTOMER_TOPOLOGY_VIEW_NAME}'")
    except ClientError as e:
        # Race with another concurrent onboarding — treat as success.
        if e.response["Error"]["Code"] not in ("ConflictException", "ValidationException"):
            logger.warning(f"CreateView: {e}")


# =============================================================================
# Secrets Manager accessors — one-stop for reading/writing devops_* fields
# =============================================================================
def _read_secret(account_name: str) -> Optional[Dict]:
    """Read the msp-credentials/{account_name} secret as a dict (or None)."""
    sm = boto3.client("secretsmanager", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    try:
        resp = sm.get_secret_value(SecretId=f"{_SECRETS_PREFIX}/{account_name}")
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise
    try:
        return json.loads(resp.get("SecretString") or "{}")
    except json.JSONDecodeError:
        return None


def _update_secret(account_name: str, updates: Dict) -> None:
    """Merge `updates` into the msp-credentials/{account_name} secret."""
    sm = boto3.client("secretsmanager", region_name=_MSP_REGION, config=_BOTO_CONFIG)
    secret_id = f"{_SECRETS_PREFIX}/{account_name}"
    resp = sm.get_secret_value(SecretId=secret_id)
    current = json.loads(resp.get("SecretString") or "{}")
    current.update(updates)
    sm.update_secret(SecretId=secret_id, SecretString=json.dumps(current))


# =============================================================================
# Public API
# =============================================================================
def ensure_agent_space(
    account_name: str,
    account_id: str,
    region: Optional[str] = None,
    kms_key_arn: Optional[str] = None,
) -> Tuple[bool, Optional[str], Dict]:
    """Create (or reuse) the customer's Agent Space and register their account.

    Idempotent — if a healthy Agent Space already exists in the secret, this
    returns (True, None, {...existing fields}) without touching AWS.

    Args:
        account_name: Customer account name (matches msp-credentials/{name}).
        account_id: Customer AWS account ID.
        region: Target region for the Agent Space (must be in
            _SUPPORTED_REGIONS). Falls back to the MSP deploy region.
        kms_key_arn: Optional customer-managed KMS key ARN. When supplied,
            it is passed to CreateAgentSpace so Agent Space data at rest is
            encrypted with the CMK rather than the AWS-owned default key
            (PDF pg. 31). Falls back to the MSP-wide default set via
            DEVOPS_AGENT_SPACE_KMS_KEY_ARN, and finally to None (AWS-owned
            key). The caller is responsible for granting the aidevops
            service principal `kms:GenerateDataKey` / `kms:Decrypt` on the
            supplied key.

    Returns:
        (success, error_message, secret_updates) where:
        - success: True if the Agent Space is active and wired up.
        - error_message: Human-readable error or None.
        - secret_updates: Dict of fields to merge into the customer's
          msp-credentials secret. Caller is responsible for the merge so
          onboarding status tracking stays in one place.
    """
    _t0 = time.time()
    logger.info(
        f"[DevOps] ensure_agent_space ENTER account={account_name} "
        f"account_id={account_id} region={region or _MSP_REGION}"
    )
    secret = _read_secret(account_name) or {}

    # Pull the durable job row written by start_job at HTTP-handler time. The
    # job row records how far the previous attempt got; on resume after a
    # crash the persisted IDs are fed into the corresponding helpers (each
    # of which is already idempotent on the AWS side). When the secret
    # already has the IDs (rare; happens on re-onboarding of a previously
    # successful customer) those win — that path keeps the original "live
    # readiness check, do not recreate" behaviour exactly as before.
    job = provisioning_jobs.get_job(account_name) or {}

    # Idempotency guard: if a space ID already exists in the secret we never
    # re-create. Re-creating Agent Spaces produces orphans because the service
    # does not enforce name-uniqueness — observed during partial-failure
    # retries that left three spaces named msp-<customer> behind. Instead, run
    # the live readiness check; the caller can use the returned status as if
    # provisioning had just completed.
    if secret.get("devops_agent_space_id"):
        space_id = secret["devops_agent_space_id"]
        target_region = secret.get("devops_agent_space_region") or region or _MSP_REGION
        logger.info(
            f"[DevOps] Agent Space {space_id} already exists for {account_name}; "
            f"running live readiness check instead of re-creating"
        )
        try:
            devops = _admin_client("devops-agent", region=target_region)
            outcome = _check_associations_outcome(devops, space_id)
        except Exception as e:
            logger.exception(f"[DevOps] Live readiness check failed for {account_name}")
            provisioning_jobs.mark_failed(account_name, f"Readiness check failed: {e}")
            return False, f"Readiness check failed: {e}", {}
        new_status = _outcome_to_status(outcome, account_name=account_name)
        logger.info(
            f"[DevOps] ensure_agent_space EXIT account={account_name} "
            f"outcome=adopted-existing status={new_status} "
            f"elapsed_ms={int((time.time()-_t0)*1000)}"
        )
        provisioning_jobs.mark_succeeded(
            account_name,
            agent_space_id=space_id,
        )
        return True, None, {"devops_agent_space_status": new_status}

    target_region = region or _MSP_REGION

    # --- Step 1: region allowlist ---
    if target_region not in _SUPPORTED_REGIONS:
        logger.warning(
            f"Region {target_region} is not in the AWS DevOps Agent supported "
            f"regions list; skipping Agent Space provisioning for {account_name}"
        )
        provisioning_jobs.mark_failed(
            account_name, f"unsupported region: {target_region}"
        )
        return False, (
            f"AWS DevOps Agent is not available in region {target_region}. "
            f"Supported regions: {', '.join(sorted(_SUPPORTED_REGIONS))}."
        ), {
            "devops_agent_space_status": "unsupported-region",
        }

    msp_account_id = secret.get("msp_account_id") or _msp_account_id_from_admin_role()

    # --- Step 3: MSP-side service role ---
    # If a previous attempt already recorded the role ARN in the job row, skip
    # the IAM call and reuse it. _ensure_space_service_role is idempotent on
    # the AWS side; the short-circuit here mainly avoids a redundant RPC
    # and keeps the IAM trust-policy refresh from running on every resume.
    role_arn = job.get("msp_role_arn")
    if role_arn:
        logger.info(
            f"[DevOps] Resuming with persisted MSP role {role_arn} for {account_name}"
        )
    else:
        try:
            role_arn = _ensure_space_service_role(account_name, msp_account_id, target_region)
            provisioning_jobs.advance_step(
                account_name, "MSP_ROLE", msp_role_arn=role_arn
            )
        except Exception as e:
            logger.exception(f"Failed to create MSP-side service role for {account_name}")
            provisioning_jobs.mark_failed(
                account_name, f"MSP-side IAM role creation failed: {e}"
            )
            return False, f"MSP-side IAM role creation failed: {e}", {
                "devops_agent_space_status": "pending-devops",
            }

    # --- Step 4: customer-side source role + Resource Explorer ---
    # This reaches INTO the customer account via the existing msp-credentials
    # role. Authorization scope for that role is narrowed by the CFN bootstrap
    # (see account_manager._build_cfn_template — DevOpsAgentSourceRoleLifecycle
    # and related statements).
    try:
        customer_creds = _assume_customer_role(secret, account_id)
    except Exception as e:
        logger.exception(f"Could not assume customer role for {account_name}")
        provisioning_jobs.mark_failed(
            account_name, f"Customer role assumption failed: {e}"
        )
        return False, f"Customer role assumption failed: {e}", {
            "devops_space_role_arn": role_arn,
            "devops_agent_space_status": "pending-devops",
        }

    customer_source_role_arn = job.get("customer_source_role_arn")
    if customer_source_role_arn:
        logger.info(
            f"[DevOps] Resuming with persisted customer source role "
            f"{customer_source_role_arn} for {account_name}"
        )
    else:
        try:
            customer_source_role_arn = _ensure_customer_source_role(
                customer_creds, msp_account_id, target_region, account_name
            )
            provisioning_jobs.advance_step(
                account_name,
                "CUSTOMER_ROLE",
                customer_source_role_arn=customer_source_role_arn,
            )
        except Exception as e:
            logger.exception(f"Failed to create customer-side source role for {account_name}")
            provisioning_jobs.mark_failed(
                account_name, f"Customer-side source role creation failed: {e}"
            )
            return False, (
                f"Customer-side source role creation failed: {e}. Verify the customer's "
                f"msp-credentials role has the DevOpsAgentSource* IAM permissions from "
                f"the onboarding CloudFormation bootstrap."
            ), {
                "devops_space_role_arn": role_arn,
                "devops_agent_space_status": "pending-devops",
            }

    # Resource Explorer bootstrap is best-effort — a failure here degrades
    # topology quality but does not block the Agent Space being usable.
    try:
        _ensure_customer_resource_explorer(customer_creds, target_region)
    except Exception as e:
        logger.warning(f"Customer Resource Explorer bootstrap warning: {e}")
    provisioning_jobs.advance_step(account_name, "RESOURCE_EXPLORER")

    # --- Step 5: CreateAgentSpace ---
    try:
        devops = _admin_client("devops-agent", region=target_region)
    except Exception as e:
        # Most common reason this fails is boto3 < 1.42.96 (missing service
        # model). Surface a clear error so the operator can fix the pin.
        logger.exception("Failed to build devops-agent admin client")
        provisioning_jobs.mark_failed(
            account_name, f"devops-agent boto3 client unavailable: {e}"
        )
        return False, f"devops-agent boto3 client unavailable: {e}", {
            "devops_space_role_arn": role_arn,
            "devops_customer_source_role_arn": customer_source_role_arn,
            "devops_agent_space_status": "pending-devops",
        }

    # If a previous attempt already recorded the space ID + ARN, skip
    # CreateAgentSpace entirely. This is the resume path that recovers
    # the half-written-secret bug: the AWS resource exists, only the
    # subsequent AssociateService calls need to run.
    persisted_space_id = job.get("agent_space_id")
    persisted_space_arn = job.get("agent_space_arn")
    effective_kms_key_arn = kms_key_arn or _DEFAULT_KMS_KEY_ARN
    space_resp: Optional[Dict] = None
    if persisted_space_id:
        logger.info(
            f"[DevOps] Resuming with persisted Agent Space {persisted_space_id} "
            f"for {account_name}; skipping CreateAgentSpace"
        )
        space_resp = {
            "agentSpace": {
                "agentSpaceId": persisted_space_id,
                "agentSpaceArn": persisted_space_arn,
            }
        }

    if space_resp is None:
        # CreateAgentSpace inputs: name, description, locale, kmsKeyArn,
        # clientToken, tags. The per-customer service role is wired up below via
        # AssociateService (accountType "monitor" for MSP, "source" for customer),
        # per PDF pg. 31.
        try:
            logger.info(
                f"Creating Agent Space for {account_name} "
                f"(MSP role {role_arn}; customer source role {customer_source_role_arn}; "
                f"kms={'customer-managed' if effective_kms_key_arn else 'aws-owned'})"
            )
            create_kwargs = {
                "name": f"msp-{account_name}"[:64],
                "description": (
                    f"MSP Ops Automation — DevOps Agent Space for customer {account_name}. "
                    f"Monitor account: {msp_account_id}, source account: {account_id}."
                ),
            }
            if effective_kms_key_arn:
                create_kwargs["kmsKeyArn"] = effective_kms_key_arn
            space_resp = devops.create_agent_space(**create_kwargs)
        except ClientError as e:
            code = e.response["Error"]["Code"]
            # Idempotency for partial-failure retries: if a space with this name
            # already exists, reuse it.
            if code in ("ConflictException", "ResourceAlreadyExistsException"):
                logger.info(f"Agent Space for {account_name} already exists, recovering...")
                try:
                    listed = devops.list_agent_spaces(maxResults=50)
                    target_name = f"msp-{account_name}"[:64]
                    matches = [
                        s for s in listed.get("agentSpaces", [])
                        if s.get("name") == target_name
                    ]
                    if not matches:
                        provisioning_jobs.mark_failed(
                            account_name,
                            "Agent Space reported as existing but not found in list",
                        )
                        return False, "Agent Space reported as existing but not found in list", {
                            "devops_space_role_arn": role_arn,
                            "devops_customer_source_role_arn": customer_source_role_arn,
                            "devops_agent_space_status": "pending-devops",
                        }
                    if len(matches) > 1:
                        # Multiple Agent Spaces share this name (typically the
                        # result of pre-idempotency-guard retry storms that left
                        # orphans). Auto-adopting one is non-deterministic and
                        # risks attaching the secret to a stale, unwired space —
                        # bail and require manual cleanup so the operator's intent
                        # is explicit.
                        ids = [m.get("agentSpaceId") or m.get("id") for m in matches]
                        logger.error(
                            f"Found {len(matches)} Agent Spaces named {target_name}: {ids}. "
                            f"Refusing to auto-adopt; manual cleanup required."
                        )
                        provisioning_jobs.mark_failed(
                            account_name,
                            f"{len(matches)} duplicate Agent Spaces named {target_name}",
                        )
                        return False, (
                            f"{len(matches)} Agent Spaces named {target_name} exist "
                            f"(IDs: {', '.join(str(i) for i in ids)}). Delete the stale "
                            f"ones in the AWS console, then re-onboard the customer."
                        ), {
                            "devops_space_role_arn": role_arn,
                            "devops_customer_source_role_arn": customer_source_role_arn,
                            "devops_agent_space_status": "pending-devops",
                        }
                    space_resp = {"agentSpace": matches[0]}
                except Exception as le:
                    provisioning_jobs.mark_failed(
                        account_name, f"Agent Space recovery failed: {le}"
                    )
                    return False, f"Agent Space recovery failed: {le}", {
                        "devops_space_role_arn": role_arn,
                        "devops_customer_source_role_arn": customer_source_role_arn,
                        "devops_agent_space_status": "pending-devops",
                    }
            else:
                logger.exception(f"CreateAgentSpace failed for {account_name}")
                provisioning_jobs.mark_failed(
                    account_name, f"CreateAgentSpace failed: {e}"
                )
                return False, f"CreateAgentSpace failed: {e}", {
                    "devops_space_role_arn": role_arn,
                    "devops_customer_source_role_arn": customer_source_role_arn,
                    "devops_agent_space_status": "pending-devops",
                }

    # CreateAgentSpace response shape per PDF pg. 31: `{"agentSpace": {...}}`.
    # The boto3 service model exposes only `agentSpaceId` on agentSpace — no
    # `agentSpaceArn` — so we construct the ARN ourselves to match the format
    # used in the source-role trust policy (`aws:SourceArn ArnLike agentspace/*`).
    agent_space_obj = space_resp.get("agentSpace") or space_resp
    space_id = agent_space_obj.get("agentSpaceId") or agent_space_obj.get("id")
    space_arn = (
        f"arn:aws:aidevops:{target_region}:{msp_account_id}:agentspace/{space_id}"
        if space_id else None
    )
    if not space_id:
        provisioning_jobs.mark_failed(
            account_name, "CreateAgentSpace did not return an agentSpaceId"
        )
        return False, "CreateAgentSpace did not return an agentSpaceId", {
            "devops_space_role_arn": role_arn,
            "devops_customer_source_role_arn": customer_source_role_arn,
            "devops_agent_space_status": "pending-devops",
        }
    # Persist the space handle BEFORE issuing AssociateService. This is the
    # critical recovery hop — if the worker dies between this point and the
    # final secret write, the next worker can resume from the existing space.
    if not persisted_space_id:
        provisioning_jobs.advance_step(
            account_name,
            "CREATE_SPACE",
            agent_space_id=space_id,
            agent_space_arn=space_arn or "",
        )

    # --- Step 6a: AssociateService (MSP account — accountType "monitor") ---
    # The MSP account is where the Agent Space lives; its associated role is
    # what DevOps Agent uses to investigate any MSP-side resources that might
    # be referenced in a customer's topology.
    #
    # Skip on resume past this step. AssociateService is idempotent (the helper
    # absorbs ConflictException), but skipping the call entirely on resume
    # keeps the retry budget and trust-policy verification race window from
    # being burned needlessly.
    persisted_step = job.get("current_step", "")
    past_monitor = provisioning_jobs.step_index(persisted_step) >= provisioning_jobs.step_index("ASSOCIATE_MONITOR")
    if past_monitor:
        logger.info(
            f"[DevOps] Skipping Monitor AssociateService for {account_name}; "
            f"persisted_step={persisted_step}"
        )
    else:
        try:
            logger.info(
                f"Associating MSP account {msp_account_id} as monitor "
                f"on space {space_id} with role {role_arn}"
            )
            _associate_with_propagation_retry(
                devops,
                agent_space_id=space_id,
                configuration={
                    "aws": {
                        "accountId": msp_account_id,
                        "accountType": "monitor",
                        "assumableRoleArn": role_arn,
                    }
                },
                label="Monitor",
            )
            provisioning_jobs.advance_step(account_name, "ASSOCIATE_MONITOR")
        except ClientError as e:
            logger.exception(f"Monitor AssociateService failed for {account_name}")
            provisioning_jobs.mark_failed(
                account_name, f"Monitor AssociateService failed: {e}"
            )
            return False, f"Monitor AssociateService failed: {e}", {
                "devops_agent_space_id": space_id,
                "devops_agent_space_arn": space_arn,
                "devops_space_role_arn": role_arn,
                "devops_customer_source_role_arn": customer_source_role_arn,
                "devops_agent_space_status": "pending-devops",
            }

    # --- Step 6b: AssociateService (customer account — accountType "source") ---
    # The customer account is where the workload lives; its source role is
    # what DevOps Agent assumes (via the aidevops service principal) to read
    # customer resources. No externalId field — the aws:SourceAccount +
    # aws:SourceArn conditions on the trust policy handle confused-deputy
    # protection (PDF pg. 32-33).
    past_source = provisioning_jobs.step_index(persisted_step) >= provisioning_jobs.step_index("ASSOCIATE_SOURCE")
    if past_source:
        logger.info(
            f"[DevOps] Skipping Source AssociateService for {account_name}; "
            f"persisted_step={persisted_step}"
        )
    else:
        try:
            logger.info(
                f"Associating customer account {account_id} as source "
                f"on space {space_id} with role {customer_source_role_arn}"
            )
            _associate_with_propagation_retry(
                devops,
                agent_space_id=space_id,
                configuration={
                    "sourceAws": {
                        "accountId": account_id,
                        "accountType": "source",
                        "assumableRoleArn": customer_source_role_arn,
                    }
                },
                label="Source",
            )
            provisioning_jobs.advance_step(account_name, "ASSOCIATE_SOURCE")
        except ClientError as e:
            logger.exception(f"Source AssociateService failed for {account_name}")
            provisioning_jobs.mark_failed(
                account_name, f"Source AssociateService failed: {e}"
            )
            return False, f"Source AssociateService failed: {e}", {
                "devops_agent_space_id": space_id,
                "devops_agent_space_arn": space_arn,
                "devops_space_role_arn": role_arn,
                "devops_customer_source_role_arn": customer_source_role_arn,
                "devops_agent_space_status": "pending-devops",
            }

    provisioning_jobs.advance_step(account_name, "POLL_TOPOLOGY")
    # --- Step 7: topology readiness gate (best-effort, non-blocking) ---
    # Poll GetAgentSpace for up to ~15 minutes waiting for topology discovery
    # to finish. If it does not complete within the window, we still mark the
    # space usable but note the sub-status — investigations work either way,
    # just with weaker RCA until the learned skill finishes.
    topology_status = _poll_topology_readiness(devops, space_id)
    if topology_status == "ready":
        space_status = "active"
    elif topology_status == "failed":
        # Space is usable for direct-task workflows, but topology discovery
        # reported a terminal failure — surface it distinctly so operators can
        # investigate via the console.
        space_status = "topology-failed"
    else:
        space_status = "pending-topology"

    # --- Step 8: kick off the customer's first EVALUATION (best-effort) ---
    # The weekly evaluator cron eventually creates an EVALUATION task, but
    # operators onboarding a new customer expect to see Ops-Backlog
    # recommendations in the dashboard within minutes — not "wait until
    # Monday". Fire one EVALUATION here, idempotent on the canonical title.
    if space_status == "active":
        _ensure_initial_evaluation(devops, space_id, account_name)

    updates = {
        "devops_agent_space_id": space_id,
        "devops_agent_space_arn": space_arn,
        "devops_space_role_arn": role_arn,
        "devops_customer_source_role_arn": customer_source_role_arn,
        "devops_agent_space_region": target_region,
        "devops_agent_space_status": space_status,
        "msp_account_id": msp_account_id,
    }
    if effective_kms_key_arn:
        updates["devops_agent_space_kms_key_arn"] = effective_kms_key_arn
    # Job row reaches DONE with the final status. The secret write is the
    # caller's responsibility (account_service merges `updates` back in); we
    # treat the job row as the durable source of truth for the IDs.
    provisioning_jobs.mark_succeeded(
        account_name,
        agent_space_id=space_id,
        agent_space_arn=space_arn or "",
        msp_role_arn=role_arn,
        customer_source_role_arn=customer_source_role_arn,
        final_space_status=space_status,
    )
    logger.info(
        f"[DevOps] ensure_agent_space EXIT account={account_name} "
        f"outcome=created space_id={space_id} status={space_status} "
        f"elapsed_ms={int((time.time()-_t0)*1000)}"
    )
    return True, None, updates


# Per-association lifecycle states reported by ListAssociations. The DevOps
# Agent User Guide (pg. 40, "Verification") confirms ListAssociations is the
# documented readiness signal — GetAgentSpace returns only metadata
# (name, description, createdAt, updatedAt, agentSpaceId) and does not expose
# topology-learning state. Association `status` values observed in practice:
#   - "valid"    — association is healthy; the agent can read this account.
#   - "invalid"  — trust policy / role mis-scoped; the customer must fix it.
# Pending/transient values (anything else) keep polling.
_ASSOCIATION_HEALTHY_STATES = frozenset({"VALID", "ACTIVE", "READY"})
_ASSOCIATION_FAILED_STATES = frozenset({"INVALID", "FAILED", "ERROR"})


def _associate_with_propagation_retry(
    devops_client,
    *,
    agent_space_id: str,
    configuration: Dict,
    label: str,
) -> None:
    """AssociateService that tolerates the trust-policy verification race.

    AWS DevOps Agent assumes the supplied role at AssociateService time using
    a session like monitorVerificationAssociationRoleSession; with a freshly
    created IAM role the assume can fail with ValidationException until trust
    policy propagation completes. That single failure mode is treated as
    transient. Conflict/AlreadyExists are absorbed (idempotent re-onboarding).
    Any other error propagates immediately.
    """
    started = time.time()
    deadline = started + _ASSOC_PROPAGATION_DEADLINE_S
    backoff = 5
    attempt = 0
    while True:
        attempt += 1
        try:
            devops_client.associate_service(
                agentSpaceId=agent_space_id,
                serviceId="aws",
                configuration=configuration,
            )
            elapsed_ms = int((time.time() - started) * 1000)
            if attempt == 1:
                logger.info(
                    f"[DevOps] {label} AssociateService success "
                    f"space={agent_space_id} attempt={attempt} elapsed_ms={elapsed_ms}"
                )
            else:
                logger.info(
                    f"[DevOps] {label} AssociateService success-after-retry "
                    f"space={agent_space_id} attempts={attempt} elapsed_ms={elapsed_ms}"
                )
            return
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code in ("ConflictException", "ResourceAlreadyExistsException"):
                logger.info(
                    f"[DevOps] {label} association already present on "
                    f"space={agent_space_id} (idempotent re-onboarding)"
                )
                return
            msg = (e.response["Error"].get("Message") or "").lower()
            is_trust_race = code == "ValidationException" and any(
                hint in msg for hint in _TRUST_VALIDATION_HINTS
            )
            if not is_trust_race or time.time() >= deadline:
                if is_trust_race:
                    logger.error(
                        f"[DevOps] {label} AssociateService gave up after "
                        f"attempts={attempt} elapsed_s={int(time.time()-started)} "
                        f"deadline_s={_ASSOC_PROPAGATION_DEADLINE_S} (trust-race timeout)"
                    )
                raise
            logger.info(
                f"[DevOps] {label} AssociateService trust-policy verification race "
                f"space={agent_space_id} attempt={attempt} retrying_in={backoff}s "
                f"code={code}"
            )
            time.sleep(min(backoff, 30))  # nosemgrep: arbitrary-sleep -- bounded IAM propagation wait
            backoff = min(backoff * 2, 30)


def _summarize_association_statuses(associations: list) -> Tuple[str, Dict[str, int]]:
    """Reduce a list of associations to one of (ready, failed, pending, unassociated).

    Returns the aggregate status plus a per-state counter for log lines.
    "unassociated" means the space has no associations at all — typically a
    half-failed onboarding where AssociateService never succeeded; the caller
    surfaces this as pending-devops so the operator re-onboards rather than
    waiting forever for "topology" to finish on a space that was never wired.
    "ready" requires every association to be in a healthy terminal state;
    a single failed association short-circuits to "failed"; otherwise the
    space is still converging and the caller should keep polling.
    """
    counts: Dict[str, int] = {}
    if not associations:
        return "unassociated", counts
    has_failed = False
    all_healthy = True
    for assoc in associations:
        raw = assoc.get("status")
        norm = raw.upper() if isinstance(raw, str) else "UNKNOWN"
        counts[norm] = counts.get(norm, 0) + 1
        if norm in _ASSOCIATION_FAILED_STATES:
            has_failed = True
            all_healthy = False
        elif norm not in _ASSOCIATION_HEALTHY_STATES:
            all_healthy = False
    if has_failed:
        return "failed", counts
    if all_healthy:
        return "ready", counts
    return "pending", counts


def _check_associations_outcome(devops_client, space_id: str) -> str:
    """Single-shot readiness check (no polling).

    Returns "ready" / "failed" / "pending". Used by check_agent_space_status
    so the UI can surface live state on demand without re-creating the space.
    """
    try:
        resp = devops_client.list_associations(agentSpaceId=space_id)
    except ClientError as e:
        logger.warning(
            f"list_associations check failed for {space_id}: "
            f"{e.response['Error']['Code']}: {e.response['Error'].get('Message','')}"
        )
        return "pending"
    associations = resp.get("associations") or []
    outcome, _ = _summarize_association_statuses(associations)
    return outcome


def _outcome_to_status(outcome: str, account_name: Optional[str] = None) -> str:
    """Map a readiness outcome to the secret's devops_agent_space_status field."""
    if outcome == "ready":
        return "active"
    if outcome == "failed":
        return "topology-failed"
    if outcome == "unassociated":
        # A space with zero associations is normally a stalled/half-failed
        # onboarding (operator should re-onboard). But mid-provisioning, the
        # worker creates the space and only then calls AssociateService —
        # the trust-policy retry loop can take ~15 s — during which a
        # concurrent live-refresh would see zero associations and clobber
        # the cached status with `pending-devops`, flickering the UI to
        # "Provision failed" before the worker writes `active` a few
        # seconds later. Consult the durable job row to tell the two cases
        # apart: if a non-terminal job exists for this account, the worker
        # is still wiring things up, so hold at `pending-topology`.
        if account_name:
            try:
                from app.services import provisioning_jobs
                job = provisioning_jobs.get_job(account_name)
                if job and job.get("status") != "FAILED" and job.get("current_step") != "DONE":
                    return "pending-topology"
            except Exception as e:
                logger.warning(
                    f"[DevOps] _outcome_to_status job lookup failed for {account_name}: {e}"
                )
        return "pending-devops"
    return "pending-topology"


_INITIAL_EVAL_TITLE = "Initial workload evaluation"


def _ensure_initial_evaluation(devops_client, space_id: str, account_name: str) -> None:
    """Kick off one EVALUATION task per newly-active Agent Space.

    Idempotent on the canonical title — re-running provisioning does not
    create duplicates. Mirrors the dedup pattern used by the weekly evaluator
    Lambda. Best-effort: a failure here does not block onboarding; the
    weekly cron will pick it up if needed.
    """
    try:
        resp = devops_client.list_backlog_tasks(
            agentSpaceId=space_id,
            limit=10,
            filter={"taskType": ["EVALUATION"]},
        )
    except ClientError as e:
        logger.info(
            f"[DevOps] _ensure_initial_evaluation list_backlog_tasks failed "
            f"space={space_id} code={e.response['Error']['Code']} — skipping"
        )
        return
    for task in resp.get("tasks", []) or resp.get("backlogTasks", []):
        if (task.get("title") or "") == _INITIAL_EVAL_TITLE:
            logger.info(
                f"[DevOps] _ensure_initial_evaluation skip space={space_id} "
                f"account={account_name} — initial eval already exists"
            )
            return
    try:
        result = devops_client.create_backlog_task(
            agentSpaceId=space_id,
            title=_INITIAL_EVAL_TITLE,
            description=(
                f"Initial Ops-Backlog evaluation for {account_name}. "
                "Created automatically at customer onboarding so the dashboard "
                "has recommendations to surface before the weekly cron runs."
            ),
            taskType="EVALUATION",
            priority="MEDIUM",
        )
        logger.info(
            f"[DevOps] _ensure_initial_evaluation created space={space_id} "
            f"account={account_name} taskId={result.get('taskId')} "
            f"executionId={result.get('executionId')}"
        )
    except ClientError as e:
        logger.info(
            f"[DevOps] _ensure_initial_evaluation create failed space={space_id} "
            f"code={e.response['Error']['Code']} — skipping"
        )


def _poll_topology_readiness(devops_client, space_id: str) -> str:
    """Best-effort wait for the Agent Space to finish onboarding.

    Returns one of:
      - "ready"   — every association reports a healthy terminal status, so
                    the agent can read both the monitor and source accounts.
      - "failed"  — at least one association is in a terminal failure state
                    (caller marks the space pending-topology and surfaces a
                    support ticket).
      - "timeout" — still converging when the poll deadline was hit. Not
                    fatal; the space keeps initialising in the background
                    and the customer secret is marked pending-topology.

    Readiness signal: per the DevOps Agent User Guide (pg. 40, "Verification"),
    `list-associations` is the documented post-onboarding check. GetAgentSpace
    returns only static metadata. We treat a healthy `status` on each
    association (monitor + source) as the contract for readiness.

    Never raises — the caller degrades gracefully when readiness is unclear.
    """
    started = time.time()
    deadline = started + _TOPOLOGY_POLL_TIMEOUT_S
    backoff = 10
    last_summary: Optional[str] = None
    logger.info(
        f"[DevOps] _poll_topology_readiness ENTER space={space_id} "
        f"deadline_s={_TOPOLOGY_POLL_TIMEOUT_S}"
    )
    while time.time() < deadline:
        try:
            resp = devops_client.list_associations(agentSpaceId=space_id)
            associations = resp.get("associations") or []
            outcome, counts = _summarize_association_statuses(associations)
            summary = ",".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no-associations"
            if summary != last_summary:
                logger.info(
                    f"[DevOps] Association readiness space={space_id} "
                    f"outcome={outcome} ({summary})"
                )
                last_summary = summary
            if outcome == "ready":
                logger.info(
                    f"[DevOps] _poll_topology_readiness EXIT space={space_id} "
                    f"result=ready elapsed_s={int(time.time()-started)}"
                )
                return "ready"
            if outcome == "failed":
                logger.info(
                    f"[DevOps] _poll_topology_readiness EXIT space={space_id} "
                    f"result=failed elapsed_s={int(time.time()-started)} ({summary})"
                )
                return "failed"
        except ClientError as e:
            # Transient errors (throttling, 5xx) keep polling; an auth error
            # means the admin role is mis-scoped and retrying will not help —
            # but we still prefer returning "timeout" over raising, per docstring.
            logger.info(
                f"[DevOps] list_associations poll transient error space={space_id} "
                f"code={e.response['Error']['Code']}"
            )
        time.sleep(min(backoff, 60))  # nosemgrep: arbitrary-sleep -- intentional: polling Agent Space readiness with bounded timeout
        backoff = min(backoff * 2, 60)
    logger.info(
        f"[DevOps] _poll_topology_readiness EXIT space={space_id} result=timeout "
        f"elapsed_s={int(time.time()-started)} last={last_summary or 'unknown'}"
    )
    return "timeout"


def _adopt_orphan_space_id(
    account_name: str, region: str
) -> Tuple[Optional[str], Optional[str]]:
    """Look up an existing Agent Space when the secret has lost its ID.

    Two-step lookup:
      1. Read the durable job row written by `provisioning_jobs.start_job`.
         If a previous worker advanced past `CREATE_SPACE`, the row has the
         space ID even when the secret does not.
      2. Fall back to `list_agent_spaces` and match on name `msp-{account_name}`.
         The fail-loud guard from `ensure_agent_space` is preserved here:
         if more than one space carries the same name we refuse to adopt
         and return None so the operator must resolve the duplicate manually.

    Returns (space_id, space_arn) or (None, None) if nothing usable was found.
    """
    # Step 1 — durable job row.
    try:
        job = provisioning_jobs.get_job(account_name) or {}
        job_space_id = job.get("agent_space_id")
        if job_space_id:
            return job_space_id, job.get("agent_space_arn")
    except Exception as e:
        logger.warning(
            f"[DevOps] _adopt_orphan_space_id job lookup failed for "
            f"{account_name}: {e}"
        )

    # Step 2 — name-based lookup against AWS.
    try:
        devops = _admin_client("devops-agent", region=region)
    except Exception as e:
        logger.warning(
            f"[DevOps] _adopt_orphan_space_id devops-agent client unavailable "
            f"for {account_name}: {e}"
        )
        return None, None

    target_name = f"msp-{account_name}"[:64]
    try:
        listed = devops.list_agent_spaces(maxResults=50)
    except Exception as e:
        logger.warning(
            f"[DevOps] _adopt_orphan_space_id list_agent_spaces failed for "
            f"{account_name}: {e}"
        )
        return None, None
    matches = [
        s for s in (listed.get("agentSpaces") or [])
        if s.get("name") == target_name
    ]
    if not matches:
        return None, None
    if len(matches) > 1:
        ids = [m.get("agentSpaceId") or m.get("id") for m in matches]
        logger.error(
            f"[DevOps] _adopt_orphan_space_id refused: {len(matches)} Agent "
            f"Spaces named {target_name}: {ids}. Manual cleanup required."
        )
        return None, None
    match = matches[0]
    space_id = match.get("agentSpaceId") or match.get("id")
    if not space_id:
        return None, None
    msp_account_id = _msp_account_id_from_admin_role()
    space_arn = f"arn:aws:aidevops:{region}:{msp_account_id}:agentspace/{space_id}"
    return space_id, space_arn


def check_agent_space_status(account_name: str) -> Optional[str]:
    """Refresh the cached Agent Space status from live association state.

    Read-only with respect to AWS — only `list_associations` is called. Writes
    the resolved status back to the customer's msp-credentials secret so the
    UI's next poll picks it up. Returns the new status, or None if there is
    no Agent Space to check.

    Used by list_accounts / get_account so the right-rail indicator reflects
    reality every time the operator selects an account or refreshes the page.
    The Agent Space create flow runs exactly once during onboarding; from then
    on, status is determined by what AWS says, not what we cached.
    """
    secret = _read_secret(account_name) or {}
    space_id = secret.get("devops_agent_space_id")
    cached_status = secret.get("devops_agent_space_status")
    region = secret.get("devops_agent_space_region") or _MSP_REGION

    # Recovery path for the half-written-secret bug. If the secret has no
    # `devops_agent_space_id` but the customer is still in a non-terminal
    # state (`provisioning`, `pending-topology`, `pending-devops`), look
    # up the space ID from the durable job row first, then fall back to
    # `list_agent_spaces` with a name match (`msp-{account_name}`). This
    # heals customers whose backend died between CreateAgentSpace and the
    # final secret write — without re-creating any AWS resources.
    if not space_id and cached_status in ("provisioning", "pending-topology", "pending-devops"):
        adopted_id, adopted_arn = _adopt_orphan_space_id(account_name, region)
        if adopted_id:
            logger.info(
                f"[DevOps] check_agent_space_status account={account_name} "
                f"adopted orphan space_id={adopted_id} via name lookup"
            )
            try:
                _update_secret(
                    account_name,
                    {
                        "devops_agent_space_id": adopted_id,
                        "devops_agent_space_arn": adopted_arn or "",
                        "devops_agent_space_region": region,
                    },
                )
            except Exception as e:
                logger.warning(
                    f"[DevOps] Could not persist adopted space_id for {account_name}: {e}"
                )
            space_id = adopted_id

    if not space_id:
        logger.debug(
            f"[DevOps] check_agent_space_status account={account_name} "
            f"space_id=None (no provisioned Space); returning cached={cached_status}"
        )
        return cached_status
    logger.info(
        f"[DevOps] check_agent_space_status ENTER account={account_name} "
        f"space={space_id} region={region} cached_status={cached_status}"
    )
    try:
        devops = _admin_client("devops-agent", region=region)
        outcome = _check_associations_outcome(devops, space_id)
    except Exception as e:
        # UnknownServiceError + EndpointConnectionError are the two failure modes
        # that silently freeze the UI on "Topology building" — log with a
        # traceback and a hint so the next operator does not have to re-discover
        # the cause.
        logger.warning(
            f"[DevOps] check_agent_space_status account={account_name} "
            f"space={space_id} live-refresh-failed err_type={type(e).__name__}: {e} "
            f"(returning cached={cached_status})",
            exc_info=True,
        )
        return cached_status
    new_status = _outcome_to_status(outcome, account_name=account_name)
    if new_status != cached_status:
        logger.info(
            f"[DevOps] check_agent_space_status account={account_name} "
            f"space={space_id} status_transition: {cached_status} -> {new_status}"
        )
        try:
            _update_secret(account_name, {"devops_agent_space_status": new_status})
        except Exception as e:
            logger.warning(
                f"[DevOps] Could not persist new devops status for {account_name}: {e}"
            )
    else:
        logger.info(
            f"[DevOps] check_agent_space_status account={account_name} "
            f"space={space_id} status_unchanged={new_status}"
        )
    return new_status


def delete_agent_space(account_name: str) -> Tuple[bool, Optional[str]]:
    """Offboarding: delete the customer's Agent Space + both service roles.

    Ordering is load-bearing:
      1. DeleteAgentSpace first — while it still exists, DisassociateService
         would otherwise be required on each associated source.
      2. Customer-side source role — requires the customer's msp-credentials
         role to still exist, so we do this before account_service deletes
         the secret.
      3. MSP-side service role.

    Idempotent — missing resources are treated as success.
    """
    _t0 = time.time()
    secret = _read_secret(account_name) or {}
    space_id = secret.get("devops_agent_space_id")
    region = secret.get("devops_agent_space_region") or _MSP_REGION
    account_id = secret.get("account_id")
    msp_account_id = secret.get("msp_account_id") or _msp_account_id_from_admin_role()
    logger.info(
        f"[DevOps] delete_agent_space ENTER account={account_name} "
        f"space={space_id} region={region}"
    )

    # --- 1. DeleteAgentSpace ---
    if space_id:
        try:
            devops = _admin_client("devops-agent", region=region)
            logger.info(f"[DevOps] [1/3] Deleting Agent Space {space_id} for {account_name}")
            devops.delete_agent_space(agentSpaceId=space_id)
            logger.info(f"[DevOps] [1/3] DeleteAgentSpace OK space={space_id}")
        except ClientError as e:
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                logger.info(f"[DevOps] [1/3] Agent Space {space_id} already absent (idempotent)")
            else:
                logger.warning(f"[DevOps] [1/3] DeleteAgentSpace {space_id}: {e}")
        except Exception as e:
            logger.warning(f"[DevOps] [1/3] DeleteAgentSpace {space_id}: {e}")
    else:
        logger.info(f"[DevOps] [1/3] No space_id on secret for {account_name}; skipping DeleteAgentSpace")

    # --- 2. customer-side source role ---
    # Only attempt if we can still reach the customer account. Secret may
    # already be missing on forced cleanup — tolerate that.
    if account_id and secret.get("role_name") and secret.get("external_id"):
        try:
            logger.info(
                f"[DevOps] [2/3] Cleaning customer-side source role for "
                f"account={account_name} customer_id={account_id}"
            )
            customer_creds = _assume_customer_role(secret, account_id)
            _delete_customer_source_role(customer_creds, msp_account_id, region)
            logger.info(f"[DevOps] [2/3] Customer-side source role cleanup OK for {account_name}")
        except Exception as e:
            logger.warning(f"[DevOps] [2/3] Customer-side source role cleanup: {e}")
    else:
        logger.info(
            f"[DevOps] [2/3] Skipping customer-side source role cleanup for "
            f"{account_name} (missing customer cross-account credentials)"
        )

    # --- 3. MSP-side service role ---
    try:
        logger.info(f"[DevOps] [3/3] Cleaning MSP-side service role for {account_name}")
        _delete_space_service_role(account_name)
        logger.info(f"[DevOps] [3/3] MSP-side service role cleanup OK for {account_name}")
    except Exception as e:
        logger.warning(f"[DevOps] [3/3] MSP-side service role cleanup: {e}")

    logger.info(
        f"[DevOps] delete_agent_space EXIT account={account_name} "
        f"elapsed_ms={int((time.time()-_t0)*1000)}"
    )
    return True, None
