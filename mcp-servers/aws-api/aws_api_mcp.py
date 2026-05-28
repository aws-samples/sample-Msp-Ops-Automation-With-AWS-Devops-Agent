"""
AWS API MCP Server - Thin Wrapper for Official AWS Labs Package
================================================================
Wraps awslabs.aws-api-mcp-server==1.3.14 with cross-account credential injection.

Official package provides tools: call_aws, suggest_aws_commands
Tools are already registered on their 'server' FastMCP instance (fastmcp 3.x).

fastmcp 3.x integration:
  - Schema sanitization: patch mcp._list_tools_mcp (the wire-level handler) and
    call mcp._setup_handlers() to re-register. Middleware-based on_list_tools
    does NOT work because tool.to_mcp_tool() in _list_tools_mcp regenerates the
    schema after middleware runs, undoing our sanitization.
  - Credential injection: register a fastmcp 3.x Middleware that hooks
    on_call_tool. The fastmcp 2.x `_tool_manager.call_tool` monkey-patch does
    NOT work on 3.x — `_tool_manager` was removed and accessing it crashes
    the runtime container on import.

Schema sanitization for AgentCore Gateway compatibility:
  mcp>=1.23.0 uses Pydantic model_json_schema() which emits $defs/$ref/anyOf
  in wire-level schemas. AgentCore Gateway rejects these.

Credential injection:
  Patched call_tool extracts account_name/region from arguments, injects AWS
  credentials via os.environ, then delegates to original. try/finally restores
  env vars to prevent credential bleed.

Ref: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html
"""
import asyncio
import copy
import os
import logging

os.environ.setdefault('AWS_API_MCP_HOST', '0.0.0.0')  # nosec B104 -- intentional: AgentCore Runtime container networking
os.environ.setdefault('AWS_API_MCP_ALLOWED_HOSTS', '*')
os.environ.setdefault('AWS_API_MCP_ALLOWED_ORIGINS', '*')
os.environ.setdefault('AWS_API_MCP_TRANSPORT', 'streamable-http')
os.environ.setdefault('AWS_API_MCP_STATELESS_HTTP', 'true')
os.environ.setdefault('AUTH_TYPE', 'no-auth')

from mcp import types as mcp_types
from fastmcp.server.middleware import Middleware, MiddlewareContext
from credential_helper import get_customer_session
from awslabs.aws_api_mcp_server.server import server as mcp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_BANNED = {"$defs", "$anchor", "$schema", "$dynamicRef", "$dynamicAnchor"}


def _sanitize_schema(schema: dict, defs: dict | None = None) -> dict:
    """Strip banned keywords, resolve $ref inline, flatten anyOf/oneOf Optional[T]."""
    if not isinstance(schema, dict):
        return schema

    local_defs = dict(defs or {})
    if "$defs" in schema:
        local_defs.update(schema["$defs"])

    def _flatten_optional(node: dict) -> dict:
        for combo in ("anyOf", "oneOf"):
            if combo in node:
                non_null = [v for v in node[combo]
                           if not (isinstance(v, dict) and v.get("type") == "null")]
                if len(non_null) == 1:
                    flat = dict(non_null[0])
                    for k, v in node.items():
                        if k not in (combo, "title"):
                            flat.setdefault(k, v)
                    return flat
        return node

    def _go(node):
        if isinstance(node, list):
            return [_go(i) for i in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = node["$ref"]
            if ref.startswith("#/$defs/"):
                name = ref[len("#/$defs/"):]
                if name in local_defs:
                    resolved = _go(copy.deepcopy(local_defs[name]))
                    siblings = {k: v for k, v in node.items() if k != "$ref"}
                    if siblings:
                        resolved = {**resolved, **siblings}
                    return resolved
            return node
        cleaned = {k: _go(v) for k, v in node.items()
                   if k not in _BANNED and k != "title"}
        return _flatten_optional(cleaned)

    return _go(copy.deepcopy(schema))


# =============================================================================
# Schema sanitization: wrap the already-registered handler in
# mcp._mcp_server.request_handlers[ListToolsRequest].
#
# Why this approach (and not reassigning mcp._list_tools_mcp + re-running
# _setup_handlers)?
#   The lowlevel server's request_handlers dict is what dispatch consults at
#   request time. Reassigning the bound method on the FastMCP instance does
#   NOT take effect because the existing registration closes over the original
#   bound method via the middleware chain. Wrapping the registered handler
#   directly is reliable — verified empirically against awslabs+fastmcp 3.3.1.
# =============================================================================
from mcp.types import ListToolsRequest, ServerResult, ListToolsResult

_original_list_tools_handler = mcp._mcp_server.request_handlers[ListToolsRequest]


async def _sanitizing_list_tools_handler(req: ListToolsRequest) -> ServerResult:
    """Run the original handler, then post-process tools with sanitized
    schemas + injected account_name/region."""
    original_result = await _original_list_tools_handler(req)
    list_result = original_result.root  # ListToolsResult
    sanitized_tools = []
    for t in list_result.tools:
        schema = dict(t.inputSchema) if t.inputSchema else {}
        clean_schema = _sanitize_schema(schema)

        props = clean_schema.setdefault("properties", {})
        props["account_name"] = {
            "type": "string",
            "description": "Customer account name for cross-account access",
        }
        if "region" not in props:
            props["region"] = {
                "type": "string",
                "description": "AWS region",
            }

        sanitized_tools.append(mcp_types.Tool(
            name=t.name,
            description=t.description,
            inputSchema=clean_schema,
        ))
    logger.info(
        f"list_tools: returned {len(sanitized_tools)} tools with sanitized "
        f"schemas + account_name/region"
    )
    return ServerResult(ListToolsResult(tools=sanitized_tools))


mcp._mcp_server.request_handlers[ListToolsRequest] = _sanitizing_list_tools_handler
logger.info("Sanitizing list_tools handler installed in request_handlers")


# =============================================================================
# Credential injection: fastmcp 3.x Middleware hooking on_call_tool.
#
# Replaces the fastmcp 2.x `mcp._tool_manager.call_tool` monkey-patch which
# crashes on import in 3.x (`_tool_manager` was removed). Middleware on a
# pre-built FastMCP instance runs for `on_call_tool` because the call goes
# through the middleware chain at invocation time.
# =============================================================================
_credential_lock = asyncio.Lock()


class CredentialInjectionMiddleware(Middleware):
    """Extract account_name/region from tool arguments, inject AWS credentials
    via os.environ for the duration of the underlying tool call, then restore
    the original env vars."""

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        params = context.message  # CallToolRequestParams
        args = dict(params.arguments or {})
        account_name = args.pop("account_name", None)
        region = args.pop("region", "us-east-1")

        # Mutate the in-flight params so the underlying tool sees clean args.
        params.arguments = args

        _cred_keys = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                      "AWS_REGION", "AWS_DEFAULT_REGION")

        async with _credential_lock:
            saved_env = {k: os.environ.get(k) for k in _cred_keys}

            try:
                if account_name and account_name != "default":
                    session, _ = get_customer_session(account_name, region)
                    if session:
                        creds = session.get_credentials().get_frozen_credentials()
                        os.environ["AWS_ACCESS_KEY_ID"] = creds.access_key
                        os.environ["AWS_SECRET_ACCESS_KEY"] = creds.secret_key
                        if creds.token:
                            os.environ["AWS_SESSION_TOKEN"] = creds.token
                        elif "AWS_SESSION_TOKEN" in os.environ:
                            del os.environ["AWS_SESSION_TOKEN"]
                        os.environ["AWS_REGION"] = region
                        os.environ["AWS_DEFAULT_REGION"] = region
                        logger.info(f"Injected credentials for account: {account_name}, region: {region}")
                    else:
                        logger.warning(f"Could not get customer session for {account_name!r}, using default credentials")

                return await call_next(context)

            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


mcp.add_middleware(CredentialInjectionMiddleware())
logger.info("CredentialInjectionMiddleware registered on FastMCP instance")


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",  # nosec B104 -- AgentCore Runtime container networking
        stateless_http=True,
    )
