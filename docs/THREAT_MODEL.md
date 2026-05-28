# Threat Model

> Companion to [`DESIGN.md`](DESIGN.md), [`KEY_MANAGEMENT.md`](KEY_MANAGEMENT.md), and
> [`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md). Findings referenced as `F-SEC-NN` are recorded
> in the attestation file.
>
> **Scope:** this model covers the extended system, including the new DevOps Agent specialist
> and admin/operator IAM plane. The foundational A2A topology, cross-account STS / ExternalId
> design, and Cognito-fronted ALB are inherited unchanged from
> [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2)
> and the threats against them apply equally here.

## Trust boundaries

```
                 ┌──────────────────────┐
                 │  MSP Operator (UI)   │  Cognito-authenticated
                 └──────────┬───────────┘
                            │ HTTPS
                 ┌──────────▼───────────┐
                 │  CloudFront / ALB    │
                 └──────────┬───────────┘
                            │ JWT-authorized
                 ┌──────────▼───────────┐
                 │  FastAPI backend     │  ECS Fargate (MSP account)
                 │  + Supervisor router │
                 └────┬─────────────┬───┘
                      │ A2A         │ STS AssumeRole + ExternalId
                      │             │ (admin and operator planes)
            ┌─────────▼───┐  ┌──────▼────────────┐
            │ Specialists │  │ Customer accounts │
            │ on AgentCore│  │ (msp-credentials  │
            │ Runtime     │  │  cross-account    │
            └─────────────┘  │  role + DevOps    │
                             │  Agent Space)     │
                             └───────────────────┘
```

The two trust boundaries that matter for this sample:

1. **Operator → Backend.** The operator's authority comes from a Cognito ID token. The
   backend trusts the JWT but does not enforce role-based authorization (see F-SEC-03).
2. **Backend → Customer account.** STS `AssumeRole` with ExternalId. The customer's role
   trust policy is the only thing preventing one MSP from impersonating another.

## STRIDE summary

| Category | Risk | Status |
|----------|------|--------|
| **Spoofing** | Predictable customer ExternalId enables targeted spoof if a customer name is known | F-SEC-06, fix proposed |
| **Spoofing** | ExternalId fallback to well-known string in DevOps admin/operator paths | F-SEC-01, fix proposed |
| **Tampering** | Indirect prompt injection via in-band `__metadata__` prefix in user message body | F-SEC-09, fix proposed |
| **Tampering** | Persistent prompt injection via `note` field on UpdateRecommendation | F-SEC-05, fix proposed |
| **Repudiation** | Workflow approve/reject does not record `approved_by` on the workflow item | F-SEC-16, fix proposed |
| **Information disclosure** | Customer STS identity logged at INFO level in MCP credential helpers | F-SEC-10, fix proposed |
| **Denial of service** | No rate limiting on `/auth/restore` (Cognito-cost amplification) | F-SEC-07, fix proposed |
| **Elevation of privilege** | Any Cognito-authenticated user can delete accounts, approve remediations, start investigations | F-SEC-03, fix proposed |
| **Elevation of privilege** | IDOR — workflow IDs are not owner-checked on approve / reject | F-SEC-04, fix proposed |

## Agentic AI risks (OWASP Top 10 for LLM Applications + Top 10 Agentic AI Risks)

| Risk | Surface | Mitigation in this sample |
|------|---------|---------------------------|
| **Prompt injection (direct)** | Operator chat message routed to specialist LLMs | Two-tier Guard on remediation plans (`backend/app/services/guard_policies.py`); supervisor system prompt explicitly bounds tool selection; the supervisor itself never executes shell commands. **Outstanding:** F-SEC-09 (in-band metadata prefix can be spoofed by a crafted user message). |
| **Prompt injection (indirect)** | Customer log content, Jira comments, KB articles, DevOps Agent journal records ingested into specialist context | Tools return structured payloads; specialists are instructed to summarize, not act. Guard tier 2 evaluates remediation plans before execution. **Outstanding:** F-SEC-05 (operator note on UpdateRecommendation is unbounded; persists into future investigation context). |
| **Excessive agency** | Workflow remediation step executes shell commands on customer accounts | Two-tier Guard, per-step approval gate (or Full Automation single-confirmation), `GUARD_MODE` env var (`demo` vs `production`). |
| **Sensitive information disclosure** | Customer alarm content, log snippets, DevOps Agent journals returned to operator | Operator is already authorized for the customer they selected — that is the design. CloudWatch logs scrubbed of credentials. **Outstanding:** F-SEC-10 (STS identity at INFO). |
| **Insecure tool design** | DevOps Agent client wraps a private API surface | Two-plane IAM split (admin/operator); operator role read-only via AWS-managed `AIDevOpsOperatorAppAccessPolicy`; per-customer Agent Space as isolation boundary; `agentSpaceId` passed on every call. |
| **Memory poisoning** | AgentCore Memory persists semantic + summary strategies | LTM is scoped to `(account_name, user_id)`; STM is per-chat-session. **Outstanding:** F-SEC-05 (recommendation note path bypasses LTM scoping by writing to DevOps Agent's own context store). |
| **Tool calling abuse** | Specialists' MCP / boto3 tools | Cross-account credentials are short-lived (per-request STS) and scoped by ExternalId. Guard runs only against the remediation step. |
| **Supply chain** | boto3 pin (1.43.6+) is the only public surface for the `aidevops` service model; private API surface | Pin is locked in `requirements.txt` for backend and `runtime_devops/`. **Outstanding:** F-CODE-09 (re-verify EventStream schema before bumping). |
| **Multi-agent trust** | Supervisor invokes 7 specialists over A2A; each receives `__metadata__` prefix | Specialists trust the supervisor's metadata. **Outstanding:** F-SEC-09 (a crafted user message can ship its own metadata prefix). |
| **Improper output handling** | Specialist responses flow through SSE to the browser | Markdown rendered with `react-markdown` + `remark-gfm`; no `dangerouslySetInnerHTML`; no eval of LLM output. |

## Cross-account credential risks

The MSP-side ECS task role does not hold any customer-side privilege directly. To act on a
customer account:

1. The task role calls `sts:AssumeRole` on the customer's `msp-credentials` cross-account role
   with the customer-specific ExternalId stored in `msp-credentials/{name}`.
2. Returned short-lived credentials are scoped by the customer's role trust policy and the
   policies attached to that role.
3. Credentials are never persisted to disk; they live in the per-process credential cache for
   up to ~50 minutes (see [`KEY_MANAGEMENT.md`](KEY_MANAGEMENT.md)) and are cleared at process
   exit.

The DevOps Agent specialist follows the same shape but with two MSP-side roles instead of a
direct customer-account assume:

```
ECS task role (sts:AssumeRole only)
   ├── DevOpsAgentAdminRole (provisioner only — onboarding/offboarding)
   └── DevOpsAgentOperatorRole (per-request, read-only)
                  ├── AssociateService → MSP service role (DevOpsAgentRole-{name})
                  └── per Agent Space, reads:
                          ├── customer source role (MSPDevOpsAgentSource-{msp_account_id})
                          └── customer Resource Explorer view
```

## Confused-deputy mitigations

Every `sts:AssumeRole` chain in the system carries an ExternalId:

| Hop | ExternalId | Mitigation |
|-----|------------|------------|
| ECS task → DevOps admin role | `msp-devops-admin-{msp_account_id}` (CDK-rendered) | Trust policy requires exact match. **F-SEC-01:** module fallback is the bare prefix; production is protected only by CDK mismatch. |
| ECS task → DevOps operator role | `msp-devops-operator-{msp_account_id}` (CDK-rendered) | same |
| Backend → customer cross-account role | `msp-{customer_name}-{uuid4()[:8]}` | **F-SEC-06:** truncated UUID is low-entropy; predictable prefix. |
| AWS DevOps Agent service → customer source role | service-side `aws:SourceAccount` + `aws:SourceArn ArnLike agentspace/*` | Customer trust policy enforces both conditions. |

## Out of scope for this sample

- **Network isolation.** The MCP servers run with `AUTH_TYPE=no-auth`, `ALLOWED_HOSTS=*`,
  `ALLOWED_ORIGINS=*` because they are reachable only over the AgentCore Gateway control
  plane (see F-SEC-08). A real production deployment must enforce VPC-only network reachability
  and add a startup assertion that the runtime is the AgentCore-managed environment.
- **DLP on agent outputs.** No outbound content scanning is performed on chat responses.
- **Tenant-level rate limiting.** No per-customer or per-user throughput controls.
- **Customer-side runbook safety.** The Guard inspects MSP-issued plans; it does not validate
  customer infrastructure state independently.
- **JWT replay window narrowing.** Cognito ID tokens are accepted for their full lifetime;
  no per-request nonce or DPoP-style binding.

## Production hardening checklist

The findings flagged above are tracked in [`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md). Beyond
those, before adopting any of this for production:

- Add Cognito groups → role-gated routes (RBAC).
- Narrow every `Resource: "*"` IAM statement.
- Replace the in-band `__metadata__` prefix with a separate trusted payload field carried out
  of the LLM-visible message body.
- Move ExternalIds to SSM Parameter Store as `Secret` references.
- Add slowapi rate limiting on `/auth/*` and `/accounts/refresh-all`.
- Add audit logging on every workflow approve / reject / steer call.
- Re-run a security scan against the public boto3 SDK before each release.
