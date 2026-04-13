# Connect Snowflake Cortex Agent to AWS Bedrock AgentCore via MCP (OBO Entra ID)

This guide walks you through exposing a Snowflake Cortex Agent to AWS Bedrock AgentCore using Snowflake's Managed MCP (Model Context Protocol) server with **On-Behalf-Of (OBO)** authentication via **Microsoft Entra ID**, enabling **per-user RBAC** in Snowflake.

## Overview

AWS Bedrock AgentCore allows you to deploy and operate AI agents at scale. By creating an MCP server in Snowflake that wraps your Cortex Agent, AgentCore agents can interact with your Snowflake data and capabilities. The OBO pattern preserves the calling user's identity end-to-end, so Snowflake enforces **per-user role-based access control** rather than using a shared service account.

## Why OBO (On-Behalf-Of) via Entra ID?

Unlike PAT tokens (shared service identity) or 2LO/Client Credentials (service principal identity), OBO preserves the **human user's identity** through the entire chain:

| Aspect | PAT Token | 2LO (Client Credentials) | OBO (On-Behalf-Of) |
|--------|-----------|--------------------------|---------------------|
| **Identity in Snowflake** | Service user (shared) | Service user (shared) | Human user (individual) |
| **RBAC** | Single role for all callers | Single role for all callers | Per-user roles and grants |
| **Token Lifecycle** | Static (90-365 days) | Dynamic, auto-refreshed | Dynamic, per-request exchange |
| **Audit Trail** | Actions logged as service user | Actions logged as service user | Actions logged as actual user |
| **Use Case** | Simple automation | Enterprise M2M | Enterprise with user-level access control |

### When to Use OBO

- You need **per-user access control** in Snowflake (different users see different data)
- Your organization requires **audit trails tied to individual users**
- You have **row-level security policies** or **masking policies** that depend on `CURRENT_USER()`
- Compliance requires that automated actions are **attributable to the initiating user**

## Architecture

```
┌──────────────┐     Token A      ┌───────────────┐
│   User /     │  (user_imperson- │   AgentCore   │
│   Frontend   │──ation scope)───►│   Gateway     │
│   Client     │                  │   (CUSTOM_JWT)│
└──────────────┘                  └───────┬───────┘
                                          │ Lambda Invoke
                                          ▼
                                  ┌───────────────┐     OBO Exchange     ┌──────────────┐
                                  │  OBO Lambda   │────────────────────►│  Entra ID    │
                                  │  Middleware    │◄────────────────────│  Token Endpt │
                                  │               │     Token B          └──────────────┘
                                  │               │  (session:role-any,
                                  │               │   upn=user@domain)
                                  └───────┬───────┘
                                          │ Bearer Token B
                                          ▼
                                  ┌──────────────────────┐
                                  │      Snowflake       │
                                  │  External OAuth      │
                                  │  Integration         │
                                  │    ↓                  │
                                  │  MCP Server           │
                                  │    ↓                  │
                                  │  Cortex Agent         │
                                  │  (as CURRENT_USER)    │
                                  └──────────────────────┘
```

**Flow:**
1. User authenticates to the Frontend Client app, obtains **Token A** (scoped to the Middle-Tier app with `user_impersonation`)
2. Frontend sends Token A to the AgentCore Gateway, which validates the JWT via CUSTOM_JWT authorizer
3. Gateway invokes the **OBO Lambda** middleware, passing Token A
4. Lambda performs the **OBO token exchange** at Entra ID: Token A (user context) becomes **Token B** (Snowflake-scoped, with `upn` claim preserving user identity and `session:role-any` scope)
5. Lambda forwards the MCP request to Snowflake with Token B as Bearer auth
6. Snowflake External OAuth validates Token B, maps `upn` claim to a Snowflake user via `LOGIN_NAME`, and executes the request **as that user**
7. Lambda returns the MCP response through AgentCore to the caller

### Three-App Architecture (Entra ID)

OBO requires three separate app registrations in Entra ID:

| App Registration | Role | Token Version | Key Claims |
|------------------|------|---------------|------------|
| **Resource App** ("Snowflake OBO Resource") | Represents Snowflake as the downstream resource | v1.0 (Token B) | Exposes `session:role-any` delegated scope |
| **Middle-Tier App** ("AgentCore OBO Middle-Tier") | Performs the OBO exchange; Lambda uses its credentials | v2.0 (Token A audience) | Exposes `user_impersonation` delegated scope; has delegated permission to Resource App's `session:role-any` |
| **Frontend Client App** ("OBO Frontend Client") | User-facing app that acquires Token A | - | Has delegated permission to Middle-Tier's `user_impersonation` |

**Critical**: Token B is **always v1.0** regardless of Token A's version, because the Resource App's `requestedAccessTokenVersion` determines Token B's version.

## Prerequisites

### Snowflake
- An existing Cortex Agent in Snowflake
- ACCOUNTADMIN role access (or equivalent privileges)
- A warehouse for query execution
- Human users with `LOGIN_NAME` matching their Entra ID `upn` (e.g., `user@domain.com`)

### Microsoft Azure
- Access to a Microsoft Entra ID tenant
- Permission to create app registrations and grant admin consent
- Azure CLI (`az`) installed OR Azure Portal access

### AWS
- AWS CLI installed and configured
- IAM role with permissions for `bedrock-agentcore-control` and `lambda` operations
- Access to an AWS region that supports Bedrock AgentCore (preview)

## Quick Start

### Using Cortex Code (Recommended)

If you're using [Cortex Code](https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code), add this skill and it will guide you through the entire setup interactively:

```
cortex mcp add agentcore-obo https://github.com/sfc-gh-mmarzillo/cortex-mcp-agentcore-obo-entraid
```

### Manual Setup

See [SKILL.md](SKILL.md) for the complete step-by-step guide with both Azure CLI and Azure Portal instructions.

## Resources Created

### Entra ID
| Object | Purpose |
|--------|---------|
| Resource App Registration | Represents Snowflake as OAuth resource; exposes `session:role-any` delegated scope |
| Middle-Tier App Registration | Performs OBO exchange; exposes `user_impersonation` delegated scope |
| Frontend Client App Registration | User-facing auth; acquires Token A |
| Client Secret (Middle-Tier) | Used by Lambda for OBO exchange |

### Snowflake
| Object | Name Pattern |
|--------|-------------|
| MCP Server | `<DATABASE>.<SCHEMA>.<AGENT>_OBO_MCP_SERVER` |
| Security Integration | `<AGENT>_OBO_ENTRA` (External OAuth - Azure) |
| Human User(s) | Existing users with `LOGIN_NAME` = Entra ID `upn` |
| Role | User's default role (e.g., `<AGENT>_MCP_ROLE`) with `USE_ANY_ROLE` privilege |

### AWS
| Resource | Name Pattern |
|----------|-------------|
| Gateway | `<agent>-obo-gateway` |
| Lambda Function | `<agent>-obo-token-exchange` |
| IAM Role (Gateway) | Role with AgentCore + Lambda invoke permissions |
| IAM Role (Lambda) | Role with basic Lambda execution permissions |
| Gateway Target | `<agent>-obo-mcp-target` (Lambda target) |

## Key Differences from Other Approaches

| Component | PAT Approach | 2LO Approach | OBO Approach |
|-----------|-------------|--------------|--------------|
| Snowflake Auth | PAT token | External OAuth (client_credentials) | External OAuth (OBO jwt-bearer) |
| Snowflake User | `TYPE = SERVICE` | `TYPE = SERVICE` | `TYPE = PERSON` (human users) |
| Identity in Snowflake | Shared service user | Shared service user | Individual human user |
| Token User Mapping | N/A | `appid` claim -> `LOGIN_NAME` | `upn` claim -> `LOGIN_NAME` |
| AWS Credential Provider | `API_KEY` | `OAUTH` (MicrosoftOauth2) | `GATEWAY_IAM_ROLE` (Lambda target) |
| AWS Middleware | None | None | Lambda function (OBO exchange) |
| Entra ID Apps | None | 2 apps (Resource + Client) | 3 apps (Resource + Middle-Tier + Frontend) |
| Per-User RBAC | No | No | **Yes** |

## Known Limitations

- **AgentCore CUSTOM_JWT + Entra ID**: The AgentCore CUSTOM_JWT authorizer may return `insufficient_scope` for Entra ID tokens. This appears to be caused by Entra ID's OIDC discovery document listing only standard scopes (`openid`, `profile`, `email`, `offline_access`) in `scopes_supported`, not custom delegated permissions like `user_impersonation`. The OBO token exchange flow itself works correctly end-to-end. See the Troubleshooting section in [SKILL.md](SKILL.md) for workarounds.
- **One Integration Per Issuer**: Snowflake allows only one External OAuth integration per Azure tenant per account. If you already have an External OAuth integration for this tenant (e.g., from a 2LO setup), you must modify it or share it.
- **OBO Requires User Principals**: The OBO flow only works with user tokens (tokens obtained via interactive user authentication). Service principal tokens cannot be used as the assertion in an OBO exchange.
- **Token B is Always v1.0**: Regardless of Token A's version, the OBO-exchanged Token B is always v1.0 because its version is determined by the Resource App's `requestedAccessTokenVersion`.
- **Client Secret Expiration**: Entra ID client secrets expire (max 2 years). Plan for rotation of the Middle-Tier app's client secret.
- **AgentCore Preview**: AWS Bedrock AgentCore is in preview. APIs may change.
- **60-second Timeout**: MCP operations have a timeout limit.
- **`session:role-any` Not `session:scope:any`**: Snowflake's `EXTERNAL_OAUTH_ANY_ROLE_MODE` requires the scope claim to contain `session:role-any`. Using `session:scope:any` results in error 390317.

## Troubleshooting

See the comprehensive Troubleshooting section in [SKILL.md](SKILL.md) for common errors and fixes covering:
- Entra ID OBO exchange failures (AADSTS errors)
- Token version mismatches (v1.0 vs v2.0)
- Snowflake JWT validation errors (error 390317, 390318)
- `upn` claim mapping issues
- AgentCore gateway CUSTOM_JWT authorization
- Lambda execution errors
- Network/connectivity problems

## Related

- [PAT-based approach](https://github.com/sfc-gh-mmarzillo/cortex-mcp-agentcore) - Simplest setup, shared service identity
- [2LO Entra ID approach](https://github.com/sfc-gh-mmarzillo/cortex-mcp-agentcore-2lo-entraid) - Enterprise OAuth, shared service identity
- [Snowflake External OAuth for Azure](https://docs.snowflake.com/en/sql-reference/sql/create-security-integration-oauth-external) - Snowflake docs
- [Microsoft OBO Flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow) - Entra ID docs
- [AWS Bedrock AgentCore](https://docs.aws.amazon.com/bedrock/latest/userguide/agentcore.html) - AWS docs
