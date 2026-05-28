# AWS DevOps Agent Integration

> Companion document to [`DESIGN.md`](DESIGN.md). This document describes the headline
> feature added in this release: a 7th specialist that brings AWS DevOps Agent investigations,
> recommendations, and topology questions into the chat surface, scoped per customer via a
> dedicated Agent Space and gated by a strict admin/operator IAM plane split.
>
> **Scope:** everything in this document is **new** in this release. For the foundational
> Supervisor / 6-specialist / A2A / MCP-gateway architecture this specialist plugs into, see
> [`DESIGN.md`](DESIGN.md) and the upstream
> [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2).

## What it does

The DevOps Agent specialist is a read-only facade over the AWS DevOps Agent service (boto3
service name `devops-agent`, endpoint prefix `aidevops`). It surfaces three capabilities to
the chat user:

1. **Investigation triage.** Start an investigation in the customer's Agent Space and stream
   back the root-cause findings, journal records (the agent's reasoning timeline), and
   correlation summaries.
2. **Ops-Backlog recommendations.** Surface recommendations produced by weekly evaluations
   running inside the Agent Space, and let the operator mark them KEEP / DISCARD / IMPLEMENT.
3. **Topology questions.** Answer natural-language questions about the customer's application
   topology, dependencies, and blast radius using the Agent Space's topology graph.

The other specialists (`manage_jira`, `search_knowledge`, the Guard-validated remediation
path, ...) take action on the findings; the DevOps specialist itself never mutates customer
infrastructure.

## Why a separate plane

![DevOps Agent Integration](../diagrams/current-devops-agent-integration.png)

AWS DevOps Agent's own IAM model already separates "who can create an Agent Space" from "who
can chat with one" via two managed policies: `AIDevOpsAgentAccessPolicy` (admin) and
`AIDevOpsOperatorAppAccessPolicy` (operator). The integration mirrors that split so the
runtime container — which serves untrusted chat input — never holds CreateAgentSpace or
iam:CreateRole permissions.

| Plane | Role | Used by | Capabilities |
|-------|------|---------|--------------|
| **Admin** | `MSPAssistant-DevOpsAgentAdminRole` | `backend/app/services/devops_agent_space_provisioner.py` (onboarding/offboarding only) | `aidevops:CreateAgentSpace`, `DeleteAgentSpace`, `AssociateService`, `iam:CreateRole` on `DevOpsAgentRole-*`, `iam:CreateServiceLinkedRole` for `aidevops.amazonaws.com` |
| **Operator** | `MSPAssistant-DevOpsAgentOperatorRole` | `agents/runtime_devops/devops_client.py` (every chat request), `backend/app/services/devops_dashboard.py` (right-rail polling) | AWS-managed `AIDevOpsOperatorAppAccessPolicy` only — read APIs and `UpdateRecommendation` |

The ECS task role itself carries **only** `sts:AssumeRole` on those two roles, gated by
ExternalId. A compromised chat-request handler cannot reach CreateAgentSpace or iam:CreateRole.

## Per-customer isolation: Agent Space

Each onboarded MSP customer gets exactly one Agent Space. Every DevOps Agent API call from the
operator role passes the resolved `agentSpaceId`, and the operator role's trust policy carries
an `aws:PrincipalTag/AgentSpaceId` condition — so even if the operator role were assumed with
the wrong session tag, the API would deny. The agent-space-id lookup is server-side from
`msp-credentials/{account_name}`, so the request-scoped `account_name` is the entire isolation
boundary. There is no API path by which an operator working on Customer A's session can read
Customer B's investigations.

## Onboarding flow

`backend/app/services/devops_agent_space_provisioner.py::ensure_agent_space` runs as part of
`account_service.create_account`:

1. **Region allowlist check.** AWS DevOps Agent is only available in a subset of regions; the
   provisioner refuses to onboard outside the allowlist defined in `_SUPPORTED_REGIONS`.
2. **Assume Admin role** with ExternalId.
3. **Create the MSP-side service role** `DevOpsAgentRole-{account_name}` with
   `aidevops.amazonaws.com` as the trusted service principal and
   `aws:SourceAccount` + `aws:SourceArn ArnLike agentspace/*` conditions.
4. **Bootstrap the customer side** through the existing `msp-credentials` cross-account role:
   - Create `MSPDevOpsAgentSource-{msp_account_id}` with the same `aidevops` trust shape but
     scoped to the customer's account, with the AWS-managed `AIDevOpsAgentAccessPolicy`.
   - Ensure Resource Explorer aggregator + view exist (DevOps Agent's topology graph requires
     a Resource Explorer view).
5. **`CreateAgentSpace`** in the MSP account.
6. **`AssociateService` twice** — once with `configuration.aws={accountType:"monitor"}` to
   register the MSP-side service role, once with `configuration.sourceAws={accountType:"source"}`
   to register the customer source role.
7. **Persist** the returned `devops_agent_space_id`, `devops_agent_space_arn`,
   `devops_space_role_arn`, and `devops_customer_source_role_arn` to the
   `msp-credentials/{account_name}` secret.

The flow is idempotent: each step is gated by the durable job-state row in
`provisioning_jobs.py`, so a container crash mid-flight resumes from the last completed step.

## Customer-side prerequisites

The customer's `msp-credentials` cross-account role's CloudFormation bootstrap (generated by
`backend/app/core/account_manager.py::_build_cfn_template`) carries a narrow DevOps bootstrap
block:

- `iam:Create/Delete/Pass/AttachRolePolicy/DetachRolePolicy/PutRolePolicy/DeleteRolePolicy/GetRole/UpdateAssumeRolePolicy`
  scoped to `arn:aws:iam::*:role/MSPDevOpsAgentSource-*`.
- `iam:PassRole` pinned to `aidevops.amazonaws.com`.
- `iam:CreateServiceLinkedRole` pinned to `resource-explorer-2`.
- Resource Explorer view + aggregator setup.

The provisioner cannot create, modify, or pass any other role on the customer side.

## Request-time flow on every chat turn

`agents/runtime_devops/devops_client.py` is the specialist's sole interface to the
`devops-agent` service:

1. Read `account_name` and `region` from `context_tools._current_ctx` (populated from the A2A
   `__metadata__` prefix on the inbound request).
2. Look up `devops_agent_space_id` from `msp-credentials/{account_name}` (with a 60-second
   per-process secret cache).
3. Assume `MSPAssistant-DevOpsAgentOperatorRole` with ExternalId and a session tag
   `AgentSpaceId={space_id}` (cached per-process keyed by `(role_arn, space_id)` and
   refreshed ~5 minutes before expiry).
4. Build a boto3 `devops-agent` client with the session credentials.
5. Call the requested API, always passing the resolved `agentSpaceId`.

## Tool surface

`agents/runtime_devops/devops_client.py` exposes 13 Strands `@tool`s to the specialist's
LLM. They are listed below with the boto3 API each one wraps.

| `@tool` | boto3 call | Purpose |
|---------|------------|---------|
| `create_backlog_task` | `CreateBacklogTask` | Start an investigation (`taskType=INVESTIGATION`) or weekly evaluation (`EVALUATION`). |
| `get_backlog_task` | `GetBacklogTask` | Returns task status + `investigation_summary_md` + `mitigation_summary_md`. |
| `list_backlog_tasks` | `ListBacklogTasks` | List recent investigations / evaluations. |
| `list_journal_records` | `ListJournalRecords` | Reasoning timeline for an investigation. |
| `get_investigation_summary` | `GetInvestigationSummary` | Final RCA summary. |
| `list_recommendations` | `ListRecommendations` | Ops-Backlog recommendations. |
| `update_recommendation_status` | `UpdateRecommendation` | Mark KEEP / DISCARD / IMPLEMENT (with optional operator note). |
| `get_recommendation` | `GetRecommendation` | One recommendation in detail. |
| `approve_or_cancel_task` | `UpdateBacklogTask` | Approve or cancel a pending investigation. |
| `list_task_executions` | `ListTaskExecutions` | History of executions for one task. |
| `ask_topology_question` | `CreateChat` + `SendMessage` (EventStream) | Natural-language topology query. |
| `reset_topology_chat` | (clears local chat-execution state) | Reset chat context when topology state changes. |
| `wait_for_investigation_complete` | polls `GetBacklogTask` | 5-second poll, 5-minute default deadline. |

### EventStream timeout on `ask_topology_question`

`SendMessage` returns a streaming EventStream. The default consumer in
`devops_client.py::_consume_send_message_events` waits up to 25 seconds for the response to
complete; if the first `contentBlockStop` arrives sooner, a 5-second tail deadline kicks in to
collect any final blocks. This keeps the tool responsive on short answers (typical case)
without truncating long topology summaries.

## Supervisor routing

`agents/runtime/supervisor_agent.py` advertises the DevOps specialist to the LLM as
`check_devops`:

> incident investigations, root-cause findings, application topology / dependencies /
> blast-radius, weekly Ops-Backlog recommendations from the customer's AWS DevOps Agent Space

`backend/app/core/direct_router.py` short-circuits queries that match a fixed pattern table
straight to `check_devops` when the user's wording is unambiguous (e.g. "what depends on X?",
"latest investigation").

## Configuration

| Environment variable | Where used | Required |
|----------------------|------------|----------|
| `DEVOPS_OPERATOR_ROLE_ARN` | `agents/runtime_devops/devops_client.py`, `backend/app/services/devops_dashboard.py` | Yes |
| `DEVOPS_OPERATOR_EXTERNAL_ID` | same | Yes — see security note below |
| `DEVOPS_ADMIN_ROLE_ARN` | `backend/app/services/devops_agent_space_provisioner.py` | Yes |
| `DEVOPS_ADMIN_EXTERNAL_ID` | same | Yes — see security note below |
| `MSP_SECRETS_PREFIX` | both | Defaults to `msp-credentials` |
| `DEVOPS_AGENT_SPACE_KMS_KEY_ARN` | provisioner | Optional CMK; if unset, AWS-owned key is used |
| `DEVOPS_TOPOLOGY_POLL_TIMEOUT_S` | provisioner | Default 900s |

> **Security note on ExternalIds.** The current code falls back to the literal strings
> `"msp-devops-admin"` and `"msp-devops-operator"` when the env vars are missing. Production
> is protected only by the CDK trust-policy mismatch (which appends `-{account_id}`). See
> finding **F-SEC-01** in [`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md). The pre-release fix
> is to remove the fallback and fail fast at module load.

## Verification

End-to-end smoke test after a clean deploy:

1. **Onboard a customer** through the UI. Watch the `MSPAssistantBackendStack` logs:
   ```bash
   aws logs tail /aws/ecs/msp-assistant-backend --follow --since 1m \
     --filter-pattern "DevOps"
   ```
   Expect to see `CreateAgentSpace`, `AssociateService` (twice), and the secret-write
   acknowledgement.
2. **Confirm the Agent Space exists**:
   ```bash
   aws aidevops list-agent-spaces --region us-east-1 \
     --profile msp-assistant-admin
   ```
3. **Ask a topology question** in the chat: *"What depends on the API Gateway in the demo
   stack?"* — supervisor should route to `check_devops` (visible in the agent badge), and
   the response should cite a topology snapshot timestamp.
4. **Trigger a runbook fault** with `misc/api-gateway-add-deny-policy.py` (option 1), wait
   for the alarm, then ask: *"Investigate the recent API Gateway 4XX alarm"* — the DevOps
   specialist should `create_backlog_task` and stream back journal records.
5. **Offboard** the customer through the UI and confirm the Agent Space is deleted:
   ```bash
   aws aidevops list-agent-spaces --region us-east-1 \
     --profile msp-assistant-admin
   ```
   The customer's space ID should no longer appear, and the per-customer
   `MSPDevOpsAgentSource-{msp_account_id}` role should be gone from the customer account.

## Known limitations

- **Multi-turn topology chat is single-turn-only today.** `ask_topology_question` attempts to
  persist a chat-execution ID across calls, but `context_tools.set_context()` reassigns the
  per-process context dict on every A2A request, so each tool call starts a fresh chat. See
  finding **F-CODE-02** in [`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md). The pre-release fix
  is to move chat-execution state out of `_current_ctx` into a dedicated session-keyed map.
- **Boto3 pin is a private API surface.** The `aidevops` service model ships in boto3 1.43.6+.
  Earlier releases will fail at module import with a clear log message. The
  `AssociateService` discriminated-union shape and `SendMessage` EventStream schema are
  derived from the public service model — re-verify against the public docs before pinning a
  newer SDK release.
