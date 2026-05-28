#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Security / shared-responsibility notes for this file:
# -----------------------------------------------------
# - Scope: AgentCore Runtime entrypoint for the DevOps Agent A2A specialist.
#   Hosts a FastAPI app that serves the A2A JSON-RPC protocol on port 9000.
# - TLS: AgentCore Runtime terminates TLS in front of this container; the
#   container itself binds HTTP on 0.0.0.0:9000 inside its isolated microVM
#   network, so the plaintext bind is not reachable from outside.
# - IAM boundary: The AgentCore Runtime role attached to this container only
#   has permission to sts:AssumeRole on the DevOps Operator role (no direct
#   aidevops:* grants). Actual DevOps Agent API calls happen in
#   devops_client.py using the assumed role's short-lived credentials.
# - Cross-customer isolation: The A2A __metadata__ prefix carries the
#   customer's account_name; context_tools._extract_metadata_prompt sets it
#   on a module-level dict that devops_client reads per request. Every
#   tool call is therefore scoped to the current customer's Agent Space.
# - Audit: FastAPI + uvicorn logs include request IDs; tool calls are logged
#   in devops_client.py. CloudTrail records all assume-role and
#   devops-agent:* API calls under the operator session principal.
"""DevOps Agent A2A Runtime — native boto3 client to the `devops-agent` service.

Unlike the other A2A specialists, this one does not connect to the AgentCore
Gateway MCP. The DevOps Agent service is not fronted by an MCP server, so the
specialist talks to boto3 directly. That removes the Gateway cold-start
problem entirely — the container can build the Strands agent at import time.

Architecture:
- FastAPI app with /ping + catch-all A2A route.
- Strands agent is built lazily on first request to keep container boot
  under AgentCore's 30s startup health-check window (Bedrock model
  initialization can take a few seconds).
- context_tools._extract_metadata_prompt strips the __metadata__ JSON prefix
  from every incoming A2A message and sets devops_client._current_ctx so
  that tool calls are scoped to the current customer.
"""
import logging
import os

import boto3
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI

# context_tools is copied into this dir by deploy.sh from the supervisor's
# context_tools.py — it provides _extract_metadata_prompt, set_context, and
# create_a2a_server. We reuse its A2A server hook (which calls
# _extract_metadata_prompt on every incoming message) so cross-customer
# isolation works identically to the other specialists.
from context_tools import create_a2a_server
from devops_agent import create_devops_agent

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _devops_sdk_probe() -> None:
    """Verify boto3 ships the devops-agent service model at container startup.

    The DevOps Agent service ships in boto3 1.43.0+. With an older pin every
    @tool call here raises UnknownServiceError the first time it touches
    boto3.client("devops-agent", ...), the supervisor's direct-router silently
    falls back to the Supervisor LLM, and topology questions get routed to the
    wrong specialist. Fail loud at startup so the bad image never serves
    requests; the operator can then bump agents/runtime_devops/requirements.txt.
    """
    available = "devops-agent" in boto3.Session().get_available_services()
    msg = (
        f"[DevOps] Runtime startup probe: boto3={boto3.__version__}, "
        f"devops-agent service available={available}"
    )
    if not available:
        logger.error(msg)
        raise RuntimeError(
            "DevOps Agent runtime cannot start: boto3 in this container does "
            "not ship the devops-agent service model. Bump "
            "agents/runtime_devops/requirements.txt to boto3>=1.43.6 and "
            "re-push the runtime image."
        )
    logger.info(msg)


_devops_sdk_probe()


_a2a_server = None
_runtime_url = os.environ.get("AGENTCORE_RUNTIME_URL", "http://127.0.0.1:9000/")


def _get_a2a_server():
    """Lazily build the Strands agent + A2A server on first request."""
    global _a2a_server
    if _a2a_server is None:
        logger.info("Lazy init: building DevOps Agent specialist...")
        agent = create_devops_agent()
        _a2a_server = create_a2a_server(agent, _runtime_url)
        logger.info("DevOps A2A server initialized")
    return _a2a_server


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


def ping():
    return {"status": "healthy", "agent": "devops"}


class _LazyA2AApp:
    """ASGI wrapper that lazily initializes the A2A server on first request.

    Lifespan events are handled immediately without triggering initialization,
    keeping container startup fast for AgentCore's health-check window.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        server = _get_a2a_server()
        await server.to_fastapi_app()(scope, receive, send)


def create_app() -> FastAPI:
    app = FastAPI(title="DevOps Agent A2A Runtime", lifespan=lifespan)
    app.add_api_route("/ping", ping, methods=["GET"])
    app.mount("/", _LazyA2AApp())
    logger.info("DevOps A2A Runtime ready (agent build deferred to first request)")
    return app


app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9000)  # nosec B104 -- intentional: containerized service must bind all interfaces for internal ALB/Gateway routing
