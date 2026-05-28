# Pre-Release Scan Attestation

> Records the security, code-quality, and content/conventions reviews performed on the
> `feat/devops-agent-integration` branch prior to release. Each finding has a unique ID and a
> disposition. Cross-referenced from [`THREAT_MODEL.md`](THREAT_MODEL.md),
> [`KEY_MANAGEMENT.md`](KEY_MANAGEMENT.md), and [`DEVOPS_AGENT_INTEGRATION.md`](DEVOPS_AGENT_INTEGRATION.md).
>
> **Scope:** this attestation is for the DevOps Agent release built on
> [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2).
> Reviews focused on the delta from V2: the new specialist, provisioner, IAM plane split,
> and the supervisor changes that route to the new specialist.

## Review record

| Review | Tool / agent | Date | Scope |
|--------|--------------|------|-------|
| Security | `security-scanner` subagent (OWASP Top 10 + Agentic AI Top 10) | 2026-05-22 | Full repo, focus on cross-account credential paths, DevOps agent additions, IAM scoping, MCP server input validation, dependency CVEs |
| Code quality | `code-analyzer` subagent | 2026-05-22 | Last 6 commits on `feat/devops-agent-integration` vs `main`; new files in `agents/runtime_devops/`, `backend/app/services/devops_*`, supervisor changes, CDK changes |
| Content + conventions | `Explore` subagent | 2026-05-22 | All `.py` / `.ts` / `.tsx` / `.md` / `.sh` files for inclusive language, prompt superlatives, future-tense logs, IAM `Resource: "*"` justifications, SPDX/copyright headers |
| AWS DevOps Agent UG cross-check | manual | 2026-05-22 | Pages 17-40 (CLI onboarding, IAM trust policies, regions/endpoints) and 217-228 (Security: Agent Spaces, IAM roles, prompt injection protection, shared responsibility, IAM permissions). Verified that the Batch 1-3+7 fixes do not contradict any documented AWS DevOps Agent contract. |

The branch is 6 commits ahead of `main`; commit `f890b44` already addressed one critical
security finding (DevOps admin/operator role split). The reviews above were performed after
that commit, against the current HEAD.

## Severity counts

| Category | Critical | High | Medium | Low |
|----------|----------|------|--------|-----|
| Security (F-SEC) | 2 | 8 | 3 | 3 |
| Code quality (F-CODE) | 2 | 5 | 2 | — |
| Content / conventions (F-CONT) | — | 3 | 2 | — |

Disposition values:

- **Open** — finding accepted, fix not yet applied.
- **Fixed** — code change merged; reviewer confirmed.
- **Accepted** — risk acknowledged, no fix planned for this release; documented exception below.
- **Deferred** — fix scheduled for a later release.

## Findings — Security

| ID | File:line | Severity | Issue | Recommended fix | Disposition |
|----|-----------|----------|-------|-----------------|-------------|
| **F-SEC-01** | `backend/app/services/devops_agent_space_provisioner.py:110`, `backend/app/services/devops_dashboard.py:45`, `agents/runtime_devops/devops_client.py:133` | Critical | `_ADMIN_EXTERNAL_ID` / `_OPERATOR_EXTERNAL_ID` fall back to well-known strings (`"msp-devops-admin"`, `"msp-devops-operator"`, `""`) when env vars are missing. CDK trust policy mismatch is the only line of defense. | Reject empty or placeholder values at the AssumeRole call site with a clear error (defensive guard at `_assume_admin_role`, `_assume_operator_role`, `_assume_operator`). | **Fixed** — guards added in all three sites; verified against UG p.27-30 (operator role trust uses `aws:SourceAccount` + `aws:SourceArn ArnLike agentspace/*`; ExternalId is the MSP-internal confused-deputy guard, not an `aidevops` contract). |
| **F-SEC-02** | `backend/app/api/routes.py:1322-1347` | Critical | `POST /accounts/prepare` accepts a raw `Dict` body, no Pydantic model, no sanitization on `account_name` before reaching STS / Secrets Manager. | Replace with a typed `PrepareAccountRequest` model + validator on `account_name` (regex `[a-z0-9_-]{1,64}`). | **Fixed** — `PrepareAccountRequest` added with the same validator as `AccountCreateRequest`. |
| **F-SEC-03** | `backend/app/api/routes.py` (every route) | High | No RBAC. Any Cognito-authenticated user can delete accounts, approve remediations, start investigations. | Add `require_role` dependency reading `cognito:groups` claim. | Open |
| **F-SEC-04** | `backend/app/api/routes.py:1550-1615` | High | IDOR on workflow approve/reject — no check that `workflow_id` belongs to the calling user. | Persist `owner_user_id` on workflow record; verify before mutation. | Open |
| **F-SEC-05** | `backend/app/services/devops_dashboard.py:245-276`, `backend/app/api/routes.py:1875-1904` | High | `note` field on `DevOpsRecommendationDecision` is unbounded and forwarded verbatim as `additionalContext`. Persistent indirect prompt injection / memory poisoning surface. | `Field(max_length=500)`; validate `decision` against an enum (`KEEP`/`DISCARD`/`IMPLEMENT`). | **Fixed** — bound + enum validation added. UG p.221 confirms DevOps Agent does not filter PII in recommendation context. |
| **F-SEC-06** | `backend/app/core/account_manager.py:238` | High | Customer ExternalId truncates `uuid4()` to 8 hex chars; predictable prefix `msp-{customer_name}`. Low entropy. | Use full UUID. Note: changing the format requires a customer re-onboarding. | Open |
| **F-SEC-07** | `backend/app/main.py` | High | No rate limiting. `POST /auth/restore` reads cookie pre-auth and hits Cognito `initiate_auth` per request — Cognito-cost amplification. | Add slowapi per-IP limits on `/auth/*` and per-user on `/accounts/refresh-all`. | Open |
| **F-SEC-08** | `mcp-servers/aws-api/aws_api_mcp.py:49-54` | High | `AUTH_TYPE=no-auth`, `ALLOWED_HOSTS=*`, `ALLOWED_ORIGINS=*` set at import. Required by AgentCore Gateway, but dangerous if container is ever exposed. | Document VPC-only deployment constraint; add startup assertion that `AGENTCORE_RUNTIME_ENV=true` before allowing `no-auth`. | Open |
| **F-SEC-09** | `backend/app/core/direct_router.py:147-162` + each specialist's `_extract_metadata_prompt` | High | User message is concatenated after a `__metadata__` JSON prefix using only a newline as boundary. A user message that starts with `{"__metadata__":` bypasses the `account_name` validator and redirects all subsequent MCP tool calls. | Reject any user prompt that starts with the sentinel. Long-term: pass metadata via a separate trusted payload field, not in-band with the prompt. | **Fixed (short-term)** — `ChatRequest.message` validator rejects messages matching `^\s*\{\s*"__metadata__"\s*:`. Long-term out-of-band metadata refactor remains Open. |
| **F-SEC-10** | `mcp-servers/aws-api/credential_helper.py:76-83`, `mcp-servers/cloudwatch/credential_helper.py` | High | `sts.get_caller_identity()` result logged at INFO with account, ARN, user ID. | Drop the call entirely or move to DEBUG. | Open |
| **F-SEC-11** | `backend/app/api/routes.py:1880-1904` | Medium | `rec_id` path param unsanitized before forwarding to DevOps Agent API. | UUID-format check at the route. | **Fixed** — `_DEVOPS_REC_ID_PATTERN` (`[A-Za-z0-9_-]{1,128}`) gate added (kept permissive because the public `aidevops` recommendationId format is undocumented in the UG; will tighten to UUID once UG specifies). |
| **F-SEC-12** | `backend/app/core/auth.py:69-82` | Medium | JWT `audience=COGNITO_CLIENT_ID` only validates ID tokens; Access tokens fail with confusing 401. | Document expected token type; add explicit `token_use == "id"` claim check. | Open |
| **F-SEC-13** | `backend/app/api/routes.py:1814,1841` | Medium | `limit` query params lack FastAPI `Query(ge=1, le=N)` bounds. Service-layer clamp exists. | Add bounded `Query` so OpenAPI schema matches behavior. | **Fixed** — `Query(default=20, ge=1, le=50)` on investigations; `Query(default=50, ge=1, le=100)` on recommendations. |
| **F-SEC-14** | `infrastructure/cdk/stacks/backend_stack.py:529,761-762` | Low | ExternalIds injected as plaintext ECS env vars. | Move to SSM Parameter Store as `Secret` references. | Open |
| **F-SEC-15** | `backend/app/core/secrets_credential_manager.py:326` | Low | `ForceDeleteWithoutRecovery=True` bypasses the recovery window. | Document the intent; consider default recovery window for adopters who add PII to the secret. | Open |
| **F-SEC-16** | `backend/app/api/routes.py:1550-1615` | Low | Workflow approve/reject does not write `approved_by` / `approved_at` to the DynamoDB record. Audit gap. | Add audit fields. | Open |

## Findings — Code quality

| ID | File:line | Severity | Issue | Recommended fix | Disposition |
|----|-----------|----------|-------|-----------------|-------------|
| **F-CODE-01** | `backend/app/services/devops_dashboard.py:45` | Critical | `_OPERATOR_EXTERNAL_ID` defaults to `""` while siblings use `"msp-devops-operator"`. Misconfigured deploys silently fall back to empty-string ExternalId. | Single coordinated fix with F-SEC-01. | **Fixed** — `_assume_operator` now rejects empty/placeholder values at the AssumeRole boundary. |
| **F-CODE-02** | `agents/runtime_devops/devops_client.py:951-993` | Critical | `ask_topology_question` stores chat `executionId` in `_ctx_mod._current_ctx`, but `context_tools.set_context()` reassigns the dict on every A2A request — the "reused" branch is dead. Multi-turn topology chat starts fresh every call. | Persist session state outside `_current_ctx`, keyed by `(account_name, session_id)`. | Open |
| **F-CODE-03** | `backend/app/services/devops_agent_space_provisioner.py:542-568` | High | `_ensure_customer_resource_explorer` falls through to `update_index_type` on a non-ACTIVE index after the poll loop times out. | Add `return` after the timeout warning. | Open |
| **F-CODE-04** | `agents/runtime_devops/devops_a2a_runtime.py:85` | High | `_devops_sdk_probe()` raises `RuntimeError` at module import, killing the container before FastAPI lifespan can produce a clean error. AgentCore Runtime sees a failed `/ping` and crash-loops. | Wrap in lifespan handler or convert to `/ping` unhealthy state with a logged error. | Open |
| **F-CODE-05** | `backend/app/services/devops_dashboard.py:218-227`, `agents/runtime_devops/devops_client.py:316-326` | Medium | `(raw, topology) → status` normalization duplicated in two files. | Extract `_normalize_space_status` shared helper. | Open |
| **F-CODE-06** | `backend/app/services/devops_agent_space_provisioner.py:262-270` | Medium | `_admin_client` calls `_assume_admin_role()` on every call; no cache. STS quota burn during list pagination. | Add 5-minute admin-cred cache mirroring the operator pattern. | Open |
| **F-CODE-07** | `agents/runtime_devops/context_tools.py`, `agents/runtime_devops/gateway_client.py` | High | Missing SPDX/copyright headers. Sibling runtimes share the gap; this PR adds a new directory and should set the standard. | Add the standard two-line header. | **Fixed** — header added to both files. Broader sweep across sibling runtimes (F-CONT-04) remains Open. |
| **F-CODE-08** | `frontend/src/components/AddAccountModal.tsx:148-156` | Low | Step 1 `prepareAccount` failure path only logs to console, never calls `setError`. User sees a stuck spinner. | Mirror Step 3's error pattern. | Open |
| **F-CODE-09** | `agents/runtime_devops/devops_client.py:81`, `devops_a2a_runtime.py:69` | Low | boto3 `aidevops` API surface (`AssociateService` discriminated union, `SendMessage` EventStream schema) is a private API surface in pre-1.43.6 SDKs. | Pin a public-SDK version before GA; re-verify both shapes against the public docs. | Deferred (pin is already 1.43.6) |

## Findings — Content & conventions

| ID | File:line | Severity | Issue | Recommended fix | Disposition |
|----|-----------|----------|-------|-----------------|-------------|
| **F-CONT-01** | `backend/app/services/workflow_service.py:9` | Medium | Comment uses `"master workflow record"`. | Replace with `"primary workflow record"`. | **Fixed** — replaced. |
| **F-CONT-02** | `agents/runtime/supervisor_agent.py:49,50,52`, `backend/app/services/workflow_graph.py:1271` | High | Superlatives (`NEVER retry...`, `ALWAYS use manage_jira...`, `NEVER ask...`, `You MUST wrap...`) in agent prompts. | Convert to softer guidance ("Do not...", "Use the X tool when appropriate", "Wrap each command..."). | Open |
| **F-CONT-03** | `agents/runtime*/context_tools.py` (8 sibling files) | Medium | `"will be injected"` in log messages — project convention is present-tense (`"is injected"`). | Replace per convention. | Open |
| **F-CONT-04** | ~65 production `.py` files (test files comply) | High | Missing SPDX-License-Identifier and copyright headers. | Single commit adding the standard two-line header to every production `.py`. | Open |
| **F-CONT-05** | `infrastructure/cdk/stacks/backend_stack.py` lines 141, 151, 176, 183, 197, 269, 319-321, 325, 465, 580 (and any wildcards in `agentcore_stack.py`/`frontend_stack.py`) | High | IAM `Resource: "*"` entries need (a) AWS docs link justifying the wildcard, (b) explicit "demo/sample scope — narrow by ARN for production" callout, (c) ARN pattern guidance. | Audit and annotate every wildcard. | Open |

## Suggested fix sequencing

1. F-SEC-01 / F-CODE-01 (single coordinated change across `devops_dashboard.py`, `devops_client.py`, `devops_agent_space_provisioner.py`).
2. F-SEC-02, F-SEC-05, F-SEC-13, F-SEC-11 (input validation cluster — Pydantic models on `routes.py`).
3. F-SEC-09 (metadata prefix injection — touches `direct_router.py` and every specialist's `context_tools.py`).
4. F-SEC-03 + F-SEC-04 + F-SEC-16 (RBAC + IDOR + audit fields — `owner_user_id` schema change on workflow item).
5. F-SEC-06 (ExternalId entropy — onboarding flow + customer-side CLI snippet generator).
6. F-CODE-02..06 (DevOps runtime correctness).
7. F-CODE-07 + F-CONT-04 (SPDX header sweep across all `.py`; one commit).
8. F-CONT-02, F-CONT-03, F-CONT-01 (prompt/log language sweep).
9. F-CONT-05 (IAM wildcard justification sweep).
10. Remaining lows: F-SEC-07, F-SEC-08, F-SEC-10, F-SEC-12, F-SEC-14, F-SEC-15, F-CODE-08, F-CODE-09.

## Documentation lookups required before applying fixes

Each code change should be cross-checked against the relevant service docs to confirm the fix
does not break behavior. Primary references:

- STS AssumeRole + ExternalId: <https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_create_for-user_externalid.html>
- Cognito groups in tokens: <https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-settings-user-groups.html>
- AgentCore Gateway target: <https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html>
- Bedrock prompt-injection guidance.
- AWS DevOps Agent / `aidevops` API surface — re-verify `CreateAgentSpace`, `AssociateService`, `SendMessage` EventStream against the public SDK before changes touching `devops_client.py` or `devops_agent_space_provisioner.py`.

When a fix is applied, this file is updated with the finding ID, fix summary, commit hash,
and the doc URL consulted.
