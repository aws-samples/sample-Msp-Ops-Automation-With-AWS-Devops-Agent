# Key and Secret Management

> Companion to [`THREAT_MODEL.md`](THREAT_MODEL.md). Describes how secrets, short-lived
> credentials, and trust artifacts are created, stored, rotated, and destroyed.
>
> **Inheritance:** the Cognito user-pool flow, per-customer ExternalId schema, short-lived
> STS credential caching, and the `msp-credentials/{account_name}` secret layout are
> inherited from [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2).
> New in this release: the MSP-side DevOps Agent admin/operator role pair, their
> ExternalIds (`msp-devops-admin-{account}` / `msp-devops-operator-{account}`), the
> `agent_space_id` field stored alongside per-customer credentials, and the Agent Space
> lifecycle (create on onboard, destroy on offboard).

## Inventory

| Artifact | Storage | Lifetime | Owner |
|----------|---------|----------|-------|
| Cognito user pool + client | Cognito User Pool (managed) | Pool lifetime | Backend stack |
| Cognito ID/refresh tokens | Browser memory + HttpOnly cookie (refresh) | Token TTL (60 min ID, 30 d refresh) | Frontend |
| Per-customer ExternalId | `msp-credentials/{account_name}` JSON secret | Customer lifetime | `account_manager.py` |
| Per-customer cross-account role ARN | `msp-credentials/{account_name}` JSON secret | Customer lifetime | `account_manager.py` |
| Per-customer DevOps Agent Space ID | `msp-credentials/{account_name}` JSON secret | Customer lifetime | `devops_agent_space_provisioner.py` |
| MSP-side DevOps Agent service role (`DevOpsAgentRole-{name}`) | IAM in MSP account | Customer lifetime | `devops_agent_space_provisioner.py` |
| Customer-side DevOps source role (`MSPDevOpsAgentSource-{msp_account_id}`) | IAM in customer account | Customer lifetime | `devops_agent_space_provisioner.py` (via cross-account role) |
| MSP DevOps Admin / Operator role ExternalIds | ECS task env (plaintext today) | Stack lifetime | `backend_stack.py` |
| Jira API token | `backend/.env` → ECS env var | Indefinite, manually rotated | Operator |
| Bedrock Knowledge Base ID | `backend/.env` → ECS env var | KB lifetime | Operator |
| Short-lived STS credentials | In-process cache only | Up to ~50 min | `secrets_credential_manager.py` |

## Cognito user lifecycle

`deploy.sh` creates a single admin user during the initial deployment with a temporary
password printed to the deploy log. The user must change the password on first login.
Additional users are added via the AWS console or Cognito CLI; this sample does not include
a sign-up flow. Tokens are validated by `backend/app/core/auth.py`:

- `verify_aud` on the Cognito client ID. **Note (F-SEC-12):** Cognito ID tokens carry
  `aud=client_id`; Cognito Access tokens carry `client_id` as a separate claim, not `aud`.
  If the frontend ever sends an Access token the verifier will reject it. Document explicitly
  which token type is expected, and consider a `token_use == "id"` claim check.
- `verify_signature` against the Cognito JWKS, cached in-process for the JWKS TTL.
- `verify_exp` — no per-request nonce binding; replay within the token lifetime is possible.

## Per-customer secret schema

`msp-credentials/{account_name}` is a JSON secret with these fields:

```json
{
  "account_id": "123456789012",
  "role_arn": "arn:aws:iam::123456789012:role/MSPCrossAccountRole",
  "external_id": "msp-customer-name-a1b2c3d4",
  "region": "us-east-1",
  "devops_agent_space_id": "agentspace-xxxxxxxx",
  "devops_agent_space_arn": "arn:aws:aidevops:...:agentspace/...",
  "devops_space_role_arn": "arn:aws:iam::<msp>:role/DevOpsAgentRole-customer-name",
  "devops_customer_source_role_arn": "arn:aws:iam::<customer>:role/MSPDevOpsAgentSource-<msp>"
}
```

`backend/app/core/secrets_credential_manager.py` is the only module that reads or writes this
secret. It maintains a 60-second TTL cache so a single chat turn (typically 1–2 tool calls)
fetches each secret once.

### Force-delete on offboarding

`delete_customer_credentials` uses `ForceDeleteWithoutRecovery=True` (F-SEC-15), bypassing the
7-30 day Secrets Manager recovery window. This is intentional for the sample because the
secret only contains short-lived STS-related identifiers — but adopters who add customer-PII
fields to this secret should remove the force-delete and use the default `ScheduleKeyDeletion`
recovery window.

## Short-lived STS credential cache

Two distinct caches exist:

1. **`backend/app/core/secrets_credential_manager.py::_cred_cache`** — keyed by
   `account_name`; stores the result of assuming the customer cross-account role with
   ExternalId. Refreshed proactively ~5 minutes before expiry; 50-minute hard TTL.
2. **`agents/runtime_devops/devops_client.py::_operator_creds`** — keyed by
   `(operator_role_arn, agent_space_id)`. Two customers must never share an entry because
   the operator role is assumed with `Tags=[AgentSpaceId=...]` baked into the credentials.

`backend/app/services/devops_dashboard.py` has its own operator-credential cache mirroring
the client's pattern. The provisioner does not currently cache admin credentials (F-CODE-06)
— the fix is to add a 5-minute admin-cred cache.

## ExternalId rotation

Two distinct ExternalIds:

1. **Per-customer ExternalId** (`msp-{customer}-{uuid4()[:8]}`) — generated once in
   `account_manager.py::create_account` and stored in `msp-credentials/{name}`. Rotation
   requires onboarding the customer again (the customer's IAM role trust policy embeds the
   ExternalId). **F-SEC-06** flags the truncated UUID as low entropy.
2. **MSP DevOps plane ExternalIds** (`msp-devops-admin-{account}`, `msp-devops-operator-{account}`)
   — set by CDK in the role trust policy at stack synth time. Rotation is a CDK redeploy.

Both should move to SSM Parameter Store with versioning (F-SEC-14) so rotation is independent
of code deploys.

## DevOps Agent Space encryption

`CreateAgentSpace` accepts an optional `kmsKeyArn`. If `DEVOPS_AGENT_SPACE_KMS_KEY_ARN` is set
in the provisioner's environment, the customer-managed key is used; otherwise the AWS-owned
default key applies. Production deployments should set a CMK so key access can be audited and
revoked.

## What this document does not cover

- **TLS certificates** — All AWS API calls go over AWS-managed endpoints with default boto3
  certificate verification. CloudFront uses an AWS-issued ACM certificate.
- **At-rest encryption of DynamoDB / S3** — Defaults from the AWS Solutions Constructs are
  used (`AlbToFargate`, `CloudFrontToS3`); both encrypt at rest with AWS-managed keys.
- **Customer secrets** — The customer is responsible for rotating the IAM access key on the
  customer-side cross-account role's trust principal (the deploying account). The MSP only
  ever holds short-lived STS sessions, never long-lived customer credentials.
