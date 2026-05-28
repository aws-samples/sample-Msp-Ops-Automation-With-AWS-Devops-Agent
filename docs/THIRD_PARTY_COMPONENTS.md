# Third-Party Components

> Inventory of pinned third-party dependencies across the backend, agent runtimes, MCP
> servers, and frontend. License field is the upstream license at the time of writing —
> verify before each release.
>
> **Scope:** this inventory is for the DevOps Agent release built on
> [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2).
> Most pins are inherited from V2; net-new in this release are the additions in
> `agents/runtime_devops/requirements.txt` and any version bumps required by the
> `aidevops` boto3 surface (called out in the Backend / DevOps runtime sections below).

## Backend (`backend/requirements.txt`)

| Package | Version | License | Purpose |
|---------|---------|---------|---------|
| `fastapi` | 0.135.1 | MIT | HTTP framework |
| `uvicorn[standard]` | 0.41.0 | BSD-3-Clause | ASGI server |
| `pydantic` | 2.12.5 | MIT | Request/response models |
| `pydantic-settings` | 2.13.1 | MIT | Env-var-driven settings |
| `bedrock-agentcore` | 1.4.3 | Apache-2.0 | AgentCore SDK |
| `boto3` | **1.43.6** | Apache-2.0 | **Required pin** — first SDK release with the `devops-agent` (endpoint `aidevops`) service model. See [`DEVOPS_AGENT_INTEGRATION.md`](DEVOPS_AGENT_INTEGRATION.md) and finding **F-CODE-09** in [`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md). |
| `botocore` | 1.43.6 | Apache-2.0 | boto3 dependency |
| `PyJWT[crypto]` | 2.12.0 | MIT | Cognito JWT verification (`backend/app/core/auth.py`) |
| `python-dotenv` | 1.2.2 | BSD-3-Clause | `.env` loading |
| `python-multipart` | 0.0.29 | Apache-2.0 | Form parsing |
| `httpx` | 0.28.1 | BSD-3-Clause | A2A client + outbound HTTP |
| `requests` | 2.33.0 | Apache-2.0 | Atlassian REST + misc |
| `parsedatetime` | 2.6 | Apache-2.0 | Cost agent natural-language dates |
| `mangum` | 0.21.0 | MIT | Lambda adapter (only used in dev) |
| `fastapi-cors` | 0.0.6 | MIT | CORS middleware |

## Agent runtimes

All runtimes pin a common Strands + AgentCore + A2A toolset. The DevOps runtime additionally
pins `boto3==1.43.6`.

### Common across all runtimes (`agents/runtime*/requirements.txt`)

| Package | Version | License | Purpose |
|---------|---------|---------|---------|
| `strands-agents` | 1.29.0 | Apache-2.0 | Agent runtime |
| `strands-agents-tools` | 0.2.22 | Apache-2.0 | `@tool` decorator + helpers |
| `bedrock-agentcore` | 1.4.3 | Apache-2.0 | AgentCore SDK |
| `bedrock-agentcore-starter-toolkit` | 0.3.2 | Apache-2.0 | CLI used by `deploy.sh` only (pulled in transitively for some runtimes) |
| `a2a-sdk` | 0.3.24 | Apache-2.0 | A2A protocol |
| `mcp` | 1.26.0 | MIT | MCP client |
| `fastapi` | 0.135.1 | MIT | A2A server |
| `uvicorn` | 0.41.0 | BSD-3-Clause | ASGI server |
| `httpx` | 0.28.1 | BSD-3-Clause | HTTP client |
| `requests` | 2.32.5 / 2.33.0 | Apache-2.0 | Specialist-specific HTTP |
| `orjson` | 3.11.7 | Apache-2.0 / MIT | JSON serialization for SSE events |
| `python-dateutil` | 2.9.0.post0 | Apache-2.0 / BSD-3-Clause | Cost agent date parsing |
| `aws-opentelemetry-distro` | 0.15.0 | Apache-2.0 | OTel auto-instrumentation |

### DevOps runtime additional pin (`agents/runtime_devops/requirements.txt`)

| Package | Version | License | Notes |
|---------|---------|---------|-------|
| `boto3` | 1.43.6 | Apache-2.0 | First SDK release with the `devops-agent` service model. Comment in the pinfile explains the symptom of regressing the pin. |
| `botocore` | 1.43.6 | Apache-2.0 | matches `boto3` |

## MCP servers (`mcp-servers/*/requirements.txt`)

| Package | Version | License | Purpose |
|---------|---------|---------|---------|
| `awslabs.aws-api-mcp-server` | 1.3.14 | Apache-2.0 | AWS API MCP front |
| `fastmcp` | 3.3.1 | Apache-2.0 | MCP server framework |
| `boto3` | 1.42.47 / 1.42.54 | Apache-2.0 | MCP servers don't need the DevOps Agent surface; pinned to a smaller version to keep the AWS API MCP container slim. |
| `botocore` | 1.42.47 / 1.42.54 | Apache-2.0 | matches `boto3` |
| `mcp` | 1.26.0 | MIT | MCP runtime |

## Frontend (`frontend/package.json`)

Top-level dependencies. License field is the upstream license; transitive licenses are
audited via `npm audit` and `npx license-checker`.

| Package | Version | License | Purpose |
|---------|---------|---------|---------|
| `react` | 18.3.1 | MIT | UI library |
| `react-dom` | 18.3.1 | MIT | DOM renderer |
| `react-router-dom` | 6.30.3 | MIT | SPA routing |
| `@cloudscape-design/components` | 3.0.1212 | Apache-2.0 | UI components |
| `@cloudscape-design/global-styles` | 1.0.50 | Apache-2.0 | Global theme |
| `@cloudscape-design/chat-components` | 1.0.101 | Apache-2.0 | Chat-specific Cloudscape components |
| `zustand` | 4.5.7 | MIT | State management |
| `axios` | ^1.16.1 | MIT | HTTP client |
| `react-markdown` | 10.1.0 | MIT | Markdown rendering for chat |
| `remark-gfm` | 4.0.1 | MIT | GitHub-flavored markdown |
| `amazon-cognito-identity-js` | 6.3.16 | Apache-2.0 | Cognito client (sign-in flow) |
| `uuid` | 13.0.0 | MIT | Client-side ID generation |

### Frontend dev dependencies (selected)

| Package | Version | License |
|---------|---------|---------|
| `vite` | ^6.4.2 | MIT |
| `@vitejs/plugin-react` | 4.7.0 | MIT |
| `typescript` | 5.9.3 | Apache-2.0 |
| `eslint` | 9.39.3 | MIT |

## Container base images

| Image | Where | Notes |
|-------|-------|-------|
| `public.ecr.aws/docker/library/python:3.11-alpine` | Backend ECS task, agent runtimes, MCP servers | Pulled and built via `deploy.sh` |
| `public.ecr.aws/docker/library/node:18-alpine` | Frontend build only (Vite output is uploaded to S3) | Build-time only |

## License compliance

The repository is licensed under MIT-0 (see `LICENSE`). All third-party dependencies above
are MIT, BSD-3-Clause, or Apache-2.0 — compatible with MIT-0 distribution.

## Verification before each release

```bash
# Backend
pip-compile --upgrade backend/requirements.in
pip-audit -r backend/requirements.txt

# Agent runtimes (each)
for d in agents/runtime*/; do pip-audit -r "$d/requirements.txt"; done

# Frontend
cd frontend
npm audit --omit=dev
npx license-checker --summary
```

When the security audit reports a CVE that affects a pin in this list, log it in
[`SCAN_ATTESTATION.md`](SCAN_ATTESTATION.md) under a new `F-DEP-NN` ID with disposition
**Open**, then bump the pin and re-run all verification commands.
