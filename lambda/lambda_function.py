"""
OBO Token Exchange Lambda for AgentCore → Snowflake MCP

This Lambda function acts as a middleware between AWS Bedrock AgentCore
and a Snowflake MCP server. It performs the Microsoft Entra ID On-Behalf-Of
(OBO) token exchange to convert the user's access token into a Snowflake-scoped
token, preserving the user's identity for per-user RBAC in Snowflake.

Flow:
1. AgentCore invokes this Lambda with an MCP tool call + user's JWT (Token A)
2. Lambda performs OBO exchange at Entra ID token endpoint (Token A → Token B)
3. Lambda forwards the MCP request to Snowflake MCP server with Token B
4. Lambda returns the Snowflake MCP response to AgentCore
"""

import json
import os
import urllib.request
import urllib.parse
import urllib.error
import ssl


# Environment variables (set via Lambda configuration)
ENTRA_TENANT_ID = os.environ.get("ENTRA_TENANT_ID")
ENTRA_CLIENT_ID = os.environ.get("ENTRA_CLIENT_ID")  # Middle-Tier App ID
ENTRA_CLIENT_SECRET = os.environ.get("ENTRA_CLIENT_SECRET")  # Middle-Tier App Secret
ENTRA_RESOURCE_SCOPE = os.environ.get("ENTRA_RESOURCE_SCOPE")  # e.g., api://<resource-app-id>/.default
SNOWFLAKE_MCP_URL = os.environ.get("SNOWFLAKE_MCP_URL")  # Full Snowflake MCP server URL


def obo_token_exchange(user_token):
    """
    Perform the On-Behalf-Of token exchange with Microsoft Entra ID.

    Args:
        user_token: The user's access token (Token A) from the gateway

    Returns:
        The Snowflake-scoped access token (Token B)

    Raises:
        Exception: If the OBO exchange fails
    """
    token_url = f"https://login.microsoftonline.com/{ENTRA_TENANT_ID}/oauth2/v2.0/token"

    data = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "client_id": ENTRA_CLIENT_ID,
        "client_secret": ENTRA_CLIENT_SECRET,
        "assertion": user_token,
        "scope": ENTRA_RESOURCE_SCOPE,
        "requested_token_use": "on_behalf_of",
    }).encode("utf-8")

    req = urllib.request.Request(token_url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")

    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            return result["access_token"]
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        raise Exception(f"OBO exchange failed ({e.code}): {body}")


def forward_to_snowflake_mcp(snowflake_token, mcp_request_body):
    """
    Forward the MCP request to the Snowflake MCP server using the OBO token.

    Args:
        snowflake_token: The Snowflake-scoped access token (Token B)
        mcp_request_body: The MCP JSON-RPC request body

    Returns:
        The MCP response from Snowflake
    """
    data = json.dumps(mcp_request_body).encode("utf-8")

    req = urllib.request.Request(SNOWFLAKE_MCP_URL, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {snowflake_token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("X-Snowflake-Authorization-Token-Type", "OAUTH")

    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        raise Exception(f"Snowflake MCP request failed ({e.code}): {body}")


def extract_user_token(event):
    """
    Extract the user's access token from the AgentCore gateway event.

    The gateway passes the validated JWT in the request context. The exact
    location depends on the gateway's authorizer configuration.
    """
    # AgentCore Lambda target passes the authorization context
    # Check multiple possible locations for the token
    if "authorizationToken" in event:
        token = event["authorizationToken"]
        if token.startswith("Bearer "):
            return token[7:]
        return token

    # Check requestContext from gateway
    request_context = event.get("requestContext", {})
    authorizer = request_context.get("authorizer", {})
    if "jwt" in authorizer:
        return authorizer["jwt"].get("token", "")

    # Check headers
    headers = event.get("headers", {})
    auth_header = headers.get("Authorization", headers.get("authorization", ""))
    if auth_header.startswith("Bearer "):
        return auth_header[7:]

    # AgentCore MCP Lambda event format — token in identity context
    identity = event.get("identity", {})
    if "token" in identity:
        return identity["token"]

    raise Exception("No user token found in event. Check gateway authorizer configuration.")


def build_mcp_tool_response(tool_name, result_content):
    """Build an MCP-compliant tool response."""
    return {
        "jsonrpc": "2.0",
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result_content) if isinstance(result_content, dict) else str(result_content),
                }
            ]
        },
    }


def handler(event, context):
    """
    Lambda handler for AgentCore MCP gateway target.

    The event structure from AgentCore follows the MCP Lambda target format.
    """
    print(f"Event keys: {list(event.keys())}")

    try:
        # Extract the user's token from the gateway event
        user_token = extract_user_token(event)
        print("User token extracted successfully")

        # Perform OBO token exchange
        snowflake_token = obo_token_exchange(user_token)
        print("OBO token exchange successful")

        # Extract the MCP request body from the event
        # AgentCore Lambda targets receive the MCP request in the event body
        mcp_body = event.get("body")
        if isinstance(mcp_body, str):
            mcp_body = json.loads(mcp_body)

        if mcp_body is None:
            # If no body, this might be a tools/list or initialization request
            mcp_body = {
                "jsonrpc": "2.0",
                "id": event.get("id", "1"),
                "method": event.get("method", "tools/list"),
                "params": event.get("params", {}),
            }

        # Forward to Snowflake MCP server
        response = forward_to_snowflake_mcp(snowflake_token, mcp_body)
        print("Snowflake MCP response received")

        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(response),
        }

    except Exception as e:
        print(f"Error: {str(e)}")
        error_response = {
            "jsonrpc": "2.0",
            "error": {
                "code": -32603,
                "message": f"OBO middleware error: {str(e)}",
            },
        }
        return {
            "statusCode": 500,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(error_response),
        }
