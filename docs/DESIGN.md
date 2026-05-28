# Sample MSP Ops Automation with AWS DevOps Agent — Design

> Companion document to [`README.md`](../README.md). This file describes the architecture
> in enough depth that a reader can navigate the code without running the system. For the
> headline feature in this release see [`DEVOPS_AGENT_INTEGRATION.md`](DEVOPS_AGENT_INTEGRATION.md).
>
> **Inheritance:** this document covers the full system. The DevOps Agent specialist
> (`agents/runtime_devops/`), `backend/app/services/devops_agent_space_provisioner.py`, and
> the admin/operator IAM plane split are **new** in this release. Everything else — the
> Supervisor, the six original specialists, the A2A topology, the MCP gateway, the 5-step
> workflow, the two-tier Guard, the SSE bypass, and cross-account routing — is inherited
> from [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2).

## Goals and non-goals

The MSP Ops Automation is a sample of how an MSP can put a single chat surface in front of
many customer AWS accounts using Amazon Bedrock AgentCore for agent hosting and the AWS DevOps
Agent service for incident intelligence. It is intended to demonstrate the integration shape;
it is not a production-ready managed service.

In scope:

- Multi-account routing with cross-account STS and ExternalId.
- A supervisor / specialist agent topology over the A2A protocol.
- Async chat with token streaming over Server-Sent Events.
- A 5-step alarm-remediation workflow with two-tier Guard validation.
- A read-only DevOps Agent specialist scoped per customer via Agent Space.

Out of scope (explicitly): production-grade RBAC, multi-region failover, SOC2-aligned key
rotation, DLP on agent outputs, and customer-facing tenancy.

## High-level topology

![System Architecture](../diagrams/current-system-architecture.png)

Three CDK stacks deploy the system:

| Stack | Purpose |
|-------|---------|
| `infrastructure/cdk/stacks/agentcore_stack.py` | AgentCore Memory, Gateway, Observability (Identity SLRs are account-level prerequisites) |
| `infrastructure/cdk/stacks/backend_stack.py` | ECS Fargate + ALB + API Gateway + Cognito + DynamoDB + Secrets Manager + the two DevOps IAM roles |
| `infrastructure/cdk/stacks/frontend_stack.py` | S3 + CloudFront with a dual-origin SSE bypass |

Eleven runtimes are deployed on AgentCore: 1 Supervisor + 7 A2A specialists + 3 MCP servers.
The Supervisor never calls AWS APIs directly; it only routes to specialists.

## The agent layer

![Agent Hierarchy](../diagrams/current-agent-hierarchy.png)

| Specialist | Path | Tools surface |
|------------|------|---------------|
| CloudWatch | `agents/runtime_cloudwatch/` | `cloudwatch_mcp` (alarms, metrics, log-insights) |
| Security | `agents/runtime_security/` | `aws-api-mcp` scoped to Security Hub |
| Cost | `agents/runtime_cost/` | `aws-api-mcp` scoped to Cost Explorer |
| Advisor | `agents/runtime_advisor/` | `aws-api-mcp` scoped to Trusted Advisor |
| Jira | `agents/runtime_jira/` | Atlassian REST (no MCP front) |
| Knowledge | `agents/runtime_knowledge/` | Bedrock Knowledge Base retrieve |
| **DevOps Agent** *(new this release)* | `agents/runtime_devops/` | `aidevops` boto3 surface — Agent Space scoped |

Six specialists go through the AgentCore Gateway, which proxies the three MCP servers. The
DevOps Agent specialist is the only one that talks directly to a boto3 client; the AWS DevOps
Agent service does not have an MCP front. See [`DEVOPS_AGENT_INTEGRATION.md`](DEVOPS_AGENT_INTEGRATION.md).

### Routing

The Supervisor is a Strands Agent (`agents/runtime/supervisor_agent.py`) whose only tools are
A2A handles to each specialist. There are two routing paths:

- **Direct router** — `backend/app/core/direct_router.py` short-circuits common questions
  (e.g. "do I have any active alarms?") to a single specialist using a pattern table, saving
  a Supervisor LLM round-trip.
- **Supervisor router** — Everything that doesn't match the direct table goes to the Supervisor,
  which decides via tool-call which specialist to invoke.

### Cross-account propagation

![Cross-Account Sequence](../diagrams/current-sequence-cross-account.png)

Customer account context is carried in a `__metadata__` JSON object prepended to every A2A
message body. Each specialist's `context_tools.set_context()` reads the prefix and stores
`account_name` and `region` in a per-process `_current_ctx` dict; all subsequent MCP / boto3
tool calls in that turn auto-inject those values. **Note (security):** the metadata prefix is
in-band; see [`THREAT_MODEL.md`](THREAT_MODEL.md) for the indirect-prompt-injection mitigation.

## Async chat

![Chat Sequence Diagram](../diagrams/current-sequence-chat-flow.png)

The frontend POSTs a message and gets a `request_id` back in under 100ms. A background thread
in the FastAPI process invokes the Supervisor on AgentCore Runtime and writes streaming events
into DynamoDB. The frontend then opens an SSE stream that bypasses API Gateway entirely — it
goes through a dedicated CloudFront origin pointed at the ALB so the 29-second API Gateway
timeout never applies. `frontend_stack.py` configures the dual-origin behavior; the chat-state
machine lives in `backend/app/services/chat_state.py`.

## Workflow automation

![Workflow Flow](../diagrams/current-workflow-flow.png)

When the CloudWatch specialist detects an active alarm, the Supervisor offers to run a
remediation workflow. Each workflow has 5 steps:

1. **Jira** — open a ticket.
2. **Knowledge** — search Bedrock KB for a remediation plan that matches the alarm's runbook.
3. **Remediate** — Guard-validated plan execution against the customer account.
4. **Verify** — re-check the CloudWatch alarm with a retry loop.
5. **Close** — transition the Jira ticket.

Each step is gated by an approval card in the UI. "Full Automation" mode collapses all five
gates into a single up-front confirmation. The state machine is implemented as an explicit
graph in `backend/app/services/workflow_graph.py`; `workflow_service.py` is the persistence
adapter that wraps it with DynamoDB-backed durable state.

### Two-tier Guard

![Guard Validation](../diagrams/current-sequence-guard-validation.png)

`backend/app/services/guard_policies.py` implements a defense-in-depth check on every plan
before execution:

- **Tier 1**: deterministic regex blocklist (35 patterns). Zero LLM cost; rejects obvious
  destructive commands (`rm -rf`, `iam delete-user`, ...) instantly.
- **Tier 2**: LLM contextual judge — an isolated Bedrock call that decides whether the
  proposed plan fits the alarm. The `GUARD_MODE` environment variable controls strictness
  (`demo` allows judgment calls; `production` is pessimistic by default).

## Frontend

React 18 SPA built with Vite, styled with Cloudscape Design. State is split between two
Zustand stores (`workflowStore`, `accountStore`, `chatStore`). All API calls go through `services/api/apiClient.ts`,
which auto-attaches the Cognito ID token and falls back from SSE to long-poll if the SSE
origin is blocked.

## Where to look in the code

| If you want to know... | Read |
|-------------------------|------|
| How a chat request flows end to end | `backend/app/api/routes.py::chat`, `chat_state.py`, `direct_router.py`, `agentcore_client.py` |
| How specialists get their AWS credentials | `backend/app/core/secrets_credential_manager.py`, `mcp-servers/*/credential_helper.py` |
| How the DevOps Agent Space is provisioned | `backend/app/services/devops_agent_space_provisioner.py` |
| How the supervisor decides which specialist to invoke | `agents/runtime/supervisor_agent.py` (system prompt), `supervisor_tools.py` (A2A tool defs) |
| How the workflow state machine advances | `backend/app/services/workflow_graph.py` |
| How CDK wires the IAM plane split | `infrastructure/cdk/stacks/backend_stack.py` (`DevOpsAgentAdminRole`, `DevOpsAgentOperatorRole`) |

## What's new in this release

The headline feature is the **DevOps Agent specialist**. It adds a 7th specialist that
brings AWS DevOps Agent investigations, recommendations, and topology questions into the
chat surface, with a dedicated admin/operator IAM plane split and a per-customer Agent
Space as the isolation boundary. See [`DEVOPS_AGENT_INTEGRATION.md`](DEVOPS_AGENT_INTEGRATION.md).

Other notable changes since the last release:

- Investigation archival in the right-rail panel (UI).
- Triage flow improvements when an alarm has no matching runbook.
- One critical security finding (commit `f890b44`) — DevOps admin/operator role split was
  formalized and ExternalId trust conditions tightened. See
  [`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md) for the full review record.

## Production hardening checklist

This is a sample. Before adopting any of it for production, work through the items in
[`THREAT_MODEL.md`](THREAT_MODEL.md) and the IAM-wildcard narrowing notes in
`infrastructure/cdk/stacks/*.py`. Specifically:

- Add RBAC (Cognito groups → role-gated routes) — currently any authenticated user has
  every capability.
- Narrow every `Resource: "*"` IAM statement to specific ARN patterns scoped to the
  resources the workload actually touches.
- Replace the in-band `__metadata__` prefix with a separate trusted payload field.
- Add rate limiting on auth and refresh endpoints.
- Move ExternalIds out of plaintext ECS env vars into SSM Parameter Store secrets.
