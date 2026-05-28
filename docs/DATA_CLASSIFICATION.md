# Data Classification

> Companion to [`THREAT_MODEL.md`](THREAT_MODEL.md) and [`KEY_MANAGEMENT.md`](KEY_MANAGEMENT.md).
> Classifies the data the system handles by sensitivity, lists where each category lives, and
> documents retention and blast-radius assumptions for the sample. Adopters running this in
> production should re-classify against their own data-handling policy.
>
> **Scope:** covers both stores inherited from
> [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2)
> (chat state, workflow state, `msp-credentials/*` secrets, AgentCore Memory, observability
> traces) and stores added in this release for the DevOps Agent specialist (per-customer
> Agent Space metadata, investigation/recommendation payloads cached in transit).

## Categories

The sample uses three sensitivity tiers, aligned with common AWS customer practice:

| Tier | Examples | Handling expectation |
|------|----------|----------------------|
| **Public** | Repository documentation, sample CloudFormation in `misc/` | Freely shareable; no controls. |
| **Internal** | Operator chat history, workflow state, agent metadata, AgentCore observability traces | Encrypted at rest; access limited to the MSP's authenticated operators. |
| **Confidential** | Customer alarm content, log snippets, Security Hub findings, Cost Explorer figures, DevOps Agent journal records, recommendations, topology snapshots, Jira ticket bodies, KB content | Encrypted at rest **and** in transit; never persisted outside the MSP account; tenant-scoped; never logged at INFO or above. |

## Where each category lives

| Data | Storage | Tier | Retention |
|------|---------|------|-----------|
| Operator login credentials | Cognito User Pool | Internal | Until user is deleted |
| Cognito refresh token | HttpOnly cookie + Cognito | Internal | 30 days |
| Per-customer ExternalId, role ARN, region | `msp-credentials/{account_name}` (Secrets Manager) | Confidential | Customer lifetime; force-deleted on offboarding (F-SEC-15) |
| Per-customer DevOps Agent Space ID | same secret | Confidential | same |
| Chat session state + streamed events | DynamoDB `msp-assistant-chat-state` | Internal | TTL configured on the table (default ~7 days) |
| Workflow state (steps, approvals, results) | DynamoDB `msp-assistant-workflows` | Confidential — workflow result text often quotes customer log snippets | TTL on the table |
| Customer alarm bus events | EventBridge `msp-alarm-bus` | Confidential | Not persisted; events are delivered, not stored |
| Specialist execution traces | CloudWatch Logs (per-runtime log groups) | Confidential — RCA summaries can include customer ARNs and metric values | Default CW Logs retention; set per environment |
| AgentCore Memory (LTM) | AgentCore-managed | Confidential — LTM is scoped to `(account_name, user_id)` to prevent context leak across customers | Configured per Memory strategy |
| AgentCore Memory (STM) | AgentCore-managed | Confidential — scoped to chat session | Per session |
| Bedrock KB content | S3 + OpenSearch (KB-managed) | Internal-to-Confidential depending on what the operator uploads | KB lifetime |
| Jira ticket bodies | Atlassian Cloud (third-party) | Confidential | Tenant-controlled |
| DevOps Agent investigations, recommendations, journal records, topology | Inside the per-customer Agent Space (AWS-managed) | Confidential | Agent Space lifetime |
| Deploy logs (`deploy-*.log` in the repo root) | Local developer machine | Internal — contains stack outputs, ARNs, no secrets | Developer-managed |

## Cross-tenant isolation invariants

The sample has three isolation boundaries that prevent one customer's confidential data from
reaching another customer's chat session:

1. **`account_name` is the request-scoped key.** Every chat request carries an
   `account_name` validated against the operator's accessible-accounts list. All downstream
   reads (`msp-credentials/{name}`, AgentCore Memory `(account_name, user_id)` namespace,
   DevOps Agent Space lookup) derive from that one value.
2. **Per-customer secret only.** No multi-customer aggregate secret exists; a compromised
   path that reads `msp-credentials/customer-A` cannot trivially enumerate
   `msp-credentials/customer-B` without separate `secretsmanager:ListSecrets` permission.
3. **Operator role with session-tag binding.** The DevOps Agent Operator role is assumed
   with `Tags=[AgentSpaceId={space_id}]`; the AWS-managed
   `AIDevOpsOperatorAppAccessPolicy` enforces an `aws:PrincipalTag/AgentSpaceId` condition,
   so credentials returned for Customer A cannot be replayed against Customer B's space.

## Blast-radius assumptions

| Compromise | Blast radius | Why |
|------------|--------------|-----|
| ECS task role credentials | All MSP customers' DevOps Agent Spaces (read-only) + every customer cross-account role the secrets store knows about | Task role can `sts:AssumeRole` on the operator role and on every `msp-credentials/*` cross-account role. Cannot create or delete Agent Spaces or IAM roles (admin plane is not reachable from chat). |
| Single operator's Cognito session | Same as above (no RBAC today, F-SEC-03) | Any authenticated user has full capability. |
| Compromised Bedrock model output | Limited by Guard tier 1+2 on remediation; specialists' outputs are summarized to operator, not auto-executed | Workflow approval gates remain in front of remediation. |
| Compromised customer source role | The customer's own account, scoped by `AIDevOpsAgentAccessPolicy` (read + DevOps Agent service-linked operations) | The customer manages this role's policy attachments. |
| `msp-credentials/{name}` secret read | One customer's STS configuration + Agent Space ID + role ARNs (not credentials themselves; credentials are short-lived STS) | Compromise allows the attacker to assume the customer cross-account role iff they also hold ECS-task-role-equivalent credentials. |

## Retention

The sample defers retention to AWS service defaults except where explicitly configured. For a
production deployment, define and document:

- DynamoDB TTL on chat state and workflow tables.
- CloudWatch Logs retention on every per-runtime log group.
- AgentCore Memory strategy retention.
- Cognito user pool data residency policy.
- Bedrock KB ingestion source retention.
- Jira ticket lifecycle (close-and-archive policy).

## What is **not** stored

- Customer IAM access keys or long-lived credentials.
- Operator passwords (Cognito-managed).
- The contents of Bedrock model invocations (only request IDs are logged).
- Plaintext PII captured from operator chat — but the sample does not implement DLP, so
  operators who type PII into the chat will see it round-trip through model invocations and
  CloudWatch Logs. Adopters should add input-side redaction for production.
