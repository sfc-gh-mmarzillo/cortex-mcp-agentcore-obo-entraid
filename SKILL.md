---
name: expose-agent-to-agentcore-obo-entraid
description: "Expose a Cortex Agent to AWS Bedrock AgentCore via Snowflake Managed MCP using On-Behalf-Of (OBO) authentication with Microsoft Entra ID. Preserves per-user identity for RBAC in Snowflake. Use when: user wants per-user access control through AgentCore, OBO auth for MCP, user-level RBAC with Entra ID, delegate user identity through AgentCore to Snowflake. Triggers: agentcore obo, on-behalf-of, entra id obo, per-user rbac agentcore, delegated auth agentcore, user identity agentcore, obo token exchange."
---

# Expose Cortex Agent to AWS Bedrock AgentCore via OBO (Entra ID)

Exposes an existing Snowflake Cortex Agent to AWS Bedrock AgentCore via Snowflake Managed MCP using the On-Behalf-Of (OBO) flow with Microsoft Entra ID. Unlike PAT or 2LO approaches that use a shared service identity, OBO preserves the **calling user's identity** end-to-end, enabling per-user RBAC in Snowflake.

## Prerequisites

- An existing Cortex Agent in Snowflake
- ACCOUNTADMIN role access in Snowflake
- Human Snowflake users with `LOGIN_NAME` matching their Entra ID `upn` (e.g., `user@domain.com`)
- AWS CLI configured with permissions for `bedrock-agentcore-control` and `lambda`
- Access to a Microsoft Entra ID tenant (Azure subscription)
- Azure CLI installed (`az`) OR Azure Portal access
- AWS region supporting Bedrock AgentCore (preview)

## Why OBO Instead of PAT or 2LO?

| Aspect | PAT Token | 2LO (Client Credentials) | OBO (On-Behalf-Of) |
|--------|-----------|--------------------------|---------------------|
| **Identity in Snowflake** | Service user (shared) | Service user (shared) | Human user (individual) |
| **RBAC** | Single role for all callers | Single role for all callers | Per-user roles and grants |
| **Audit Trail** | Actions logged as service user | Actions logged as service user | Actions logged as actual user |
| **Use Case** | Simple automation | Enterprise M2M | Enterprise with user-level access control |

## Architecture

```
User → Frontend App → Token A → AgentCore Gateway (CUSTOM_JWT)
                                         │
                                    Lambda (OBO Exchange)
                                         │
                              Token A → Entra ID → Token B
                                         │
                              Token B → Snowflake MCP → Cortex Agent
                                        (as CURRENT_USER = upn)
```

**Three-App Model:**
- **Resource App**: Represents Snowflake; exposes `session:role-any` delegated scope
- **Middle-Tier App**: Lambda uses its credentials for OBO exchange; exposes `user_impersonation`
- **Frontend Client App**: User-facing; acquires Token A

## Workflow

### Step 1: Gather Information

**Ask user for the following:**

```
To expose your agent to AWS Bedrock AgentCore with Entra ID OBO, provide:

1. DATABASE        : Database containing your agent
2. SCHEMA          : Schema containing your agent
3. AGENT           : Your Cortex Agent name
4. ACCOUNT         : Snowflake account identifier (e.g., ABC12345)
5. WAREHOUSE       : Warehouse for query execution
6. AWS_REGION      : AWS region for AgentCore (e.g., us-east-1)
7. AZURE_TENANT_ID : Your Entra ID tenant ID
```

If user doesn't know their agent location:
```sql
SHOW AGENTS IN ACCOUNT;
```

If user doesn't know their Snowflake account:
```sql
SELECT CURRENT_ACCOUNT();
```

If user doesn't know their Azure tenant ID:
```bash
az account show --query tenantId -o tsv
```

**Store values as:**
- `<DATABASE>` - Database name
- `<SCHEMA>` - Schema name
- `<AGENT>` - Agent name
- `<ACCOUNT>` - Snowflake account identifier
- `<WAREHOUSE>` - Warehouse name
- `<AWS_REGION>` - AWS region
- `<TENANT_ID>` - Azure tenant ID

**Stop**: Confirm all values with user before proceeding.

---

### Step 2: Choose Entra ID Configuration Method

**Ask user how they want to configure Entra ID:**

**Option A: Azure CLI (Automated)**
- Faster, scriptable, recommended for dev/test
- Requires Azure CLI installed and authenticated (`az login`)
- All steps executed via terminal commands

**Option B: Azure Portal (Manual)**
- Step-by-step GUI instructions
- Better for production environments requiring change management
- User performs actions in Azure Portal while you configure Snowflake/AWS

**Stop**: Get user's choice before proceeding.

---

### Step 3A: Entra ID Setup via Azure CLI

> **Skip to Step 3B if user chose Azure Portal.**

OBO requires **three** app registrations. This is more than the 2LO pattern (which only needs two).

#### 3A.1: Create the Resource App (Represents Snowflake)

```bash
az ad app create \
  --display-name "Snowflake <AGENT> OBO Resource" \
  --query "{appId:appId, id:id}" -o json
```

Save:
- `<RESOURCE_APP_ID>` = appId
- `<RESOURCE_OBJECT_ID>` = id

Set the identifier URI:
```bash
az ad app update --id "<RESOURCE_APP_ID>" \
  --identifier-uris "api://<RESOURCE_APP_ID>"
```

#### 3A.2: Add Delegated Scope for Snowflake Session

**Critical difference from 2LO**: OBO uses **delegated scopes** (`type: Scope` with `allowedMemberTypes: ["User"]`), NOT app roles (`type: Role` with `allowedMemberTypes: ["Application"]`).

The scope value **must** be `session:role-any` (not `session:scope:any` — Snowflake's `EXTERNAL_OAUTH_ANY_ROLE_MODE` specifically requires `session:role-any` in the `scp` claim).

```bash
SCOPE_ID=$(python3 -c "import uuid; print(uuid.uuid4())")
echo "Scope ID: $SCOPE_ID"

az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/applications/<RESOURCE_OBJECT_ID>" \
  --headers "Content-Type=application/json" \
  --body '{
    "api": {
      "requestedAccessTokenVersion": 1,
      "oauth2PermissionScopes": [
        {
          "adminConsentDescription": "Allows the app to use any Snowflake session role on behalf of the signed-in user",
          "adminConsentDisplayName": "Session Role Any",
          "id": "'"$SCOPE_ID"'",
          "isEnabled": true,
          "type": "User",
          "userConsentDescription": "Allow the app to use any Snowflake session role on your behalf",
          "userConsentDisplayName": "Session Role Any",
          "value": "session:role-any"
        }
      ]
    }
  }'
```

Save: `<RESOURCE_SCOPE_ID>` = the UUID you generated

> **Note**: `requestedAccessTokenVersion: 1` is set here because Token B (the OBO-exchanged token that Snowflake sees) must be v1.0 for Snowflake's External OAuth with Azure to work correctly with `upn` claims.

#### 3A.3: Create Service Principal for Resource App

```bash
az ad sp create --id "<RESOURCE_APP_ID>" \
  --query "{id:id}" -o json
```

Save: `<RESOURCE_SP_ID>` = id

#### 3A.4: Create the Middle-Tier App (Performs OBO Exchange)

This is the app whose credentials the Lambda function uses to perform the OBO exchange.

```bash
az ad app create \
  --display-name "AgentCore <AGENT> OBO Middle-Tier" \
  --query "{appId:appId, id:id}" -o json
```

Save:
- `<MIDDLE_TIER_APP_ID>` = appId
- `<MIDDLE_TIER_OBJECT_ID>` = id

Set the identifier URI and token version:
```bash
az ad app update --id "<MIDDLE_TIER_APP_ID>" \
  --identifier-uris "api://<MIDDLE_TIER_APP_ID>"
```

Set `requestedAccessTokenVersion: 2` so Token A (issued to this app's audience) is v2.0:
```bash
IMPERSONATION_SCOPE_ID=$(python3 -c "import uuid; print(uuid.uuid4())")
echo "Impersonation Scope ID: $IMPERSONATION_SCOPE_ID"

az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/applications/<MIDDLE_TIER_OBJECT_ID>" \
  --headers "Content-Type=application/json" \
  --body '{
    "api": {
      "requestedAccessTokenVersion": 2,
      "oauth2PermissionScopes": [
        {
          "adminConsentDescription": "Allows the calling app to make requests on behalf of the user",
          "adminConsentDisplayName": "User Impersonation",
          "id": "'"$IMPERSONATION_SCOPE_ID"'",
          "isEnabled": true,
          "type": "User",
          "userConsentDescription": "Allow the app to make requests on your behalf",
          "userConsentDisplayName": "Access on your behalf",
          "value": "user_impersonation"
        }
      ]
    }
  }'
```

#### 3A.5: Create Service Principal for Middle-Tier App

```bash
az ad sp create --id "<MIDDLE_TIER_APP_ID>" \
  --query "{id:id}" -o json
```

Save: `<MIDDLE_TIER_SP_ID>` = id

#### 3A.6: Create Client Secret for Middle-Tier App

This secret is used by the Lambda function to authenticate during the OBO exchange.

```bash
az ad app credential reset --id "<MIDDLE_TIER_APP_ID>" \
  --display-name "OBO Lambda Secret" \
  --years 1 \
  --query "{password:password}" -o json
```

**IMPORTANT**: Save the `password` value immediately. It is shown only once!

Save: `<MIDDLE_TIER_SECRET>` = password

#### 3A.7: Grant Middle-Tier Delegated Permission to Resource App

Add the Resource App's `session:role-any` as a delegated permission on the Middle-Tier App:

```bash
az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/applications/<MIDDLE_TIER_OBJECT_ID>" \
  --headers "Content-Type=application/json" \
  --body '{
    "requiredResourceAccess": [
      {
        "resourceAppId": "<RESOURCE_APP_ID>",
        "resourceAccess": [
          {
            "id": "<RESOURCE_SCOPE_ID>",
            "type": "Scope"
          }
        ]
      }
    ]
  }'
```

Grant admin consent:
```bash
az ad app permission admin-consent --id "<MIDDLE_TIER_APP_ID>"
```

#### 3A.8: Create the Frontend Client App

This app represents the user-facing application that acquires Token A.

```bash
az ad app create \
  --display-name "OBO <AGENT> Frontend Client" \
  --query "{appId:appId, id:id}" -o json
```

Save:
- `<FRONTEND_APP_ID>` = appId
- `<FRONTEND_OBJECT_ID>` = id

Add redirect URI (for local testing):
```bash
az ad app update --id "<FRONTEND_APP_ID>" \
  --public-client-redirect-uris "http://localhost:8400/callback"
```

#### 3A.9: Grant Frontend Delegated Permission to Middle-Tier

```bash
az rest --method PATCH \
  --uri "https://graph.microsoft.com/v1.0/applications/<FRONTEND_OBJECT_ID>" \
  --headers "Content-Type=application/json" \
  --body '{
    "requiredResourceAccess": [
      {
        "resourceAppId": "<MIDDLE_TIER_APP_ID>",
        "resourceAccess": [
          {
            "id": "'"$IMPERSONATION_SCOPE_ID"'",
            "type": "Scope"
          }
        ]
      }
    ]
  }'
```

Create a service principal for the Frontend Client and grant admin consent:
```bash
az ad sp create --id "<FRONTEND_APP_ID>"
az ad app permission admin-consent --id "<FRONTEND_APP_ID>"
```

#### 3A.10: Verify OBO Token Flow

**Step 1**: Acquire Token A (user token for Middle-Tier app):

Using Azure CLI (for testing):
```bash
az login --scope "api://<MIDDLE_TIER_APP_ID>/user_impersonation"
TOKEN_A=$(az account get-access-token --resource "api://<MIDDLE_TIER_APP_ID>" --query accessToken -o tsv)
echo "Token A acquired"
```

**Step 2**: Perform OBO exchange to get Token B:
```bash
curl -s -X POST "https://login.microsoftonline.com/<TENANT_ID>/oauth2/v2.0/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer" \
  -d "client_id=<MIDDLE_TIER_APP_ID>" \
  -d "client_secret=<MIDDLE_TIER_SECRET>" \
  -d "assertion=$TOKEN_A" \
  -d "scope=api://<RESOURCE_APP_ID>/.default" \
  -d "requested_token_use=on_behalf_of"
```

**Expected**: JSON response with `access_token` (Token B). Decode Token B at https://jwt.ms to verify:
- `aud` = `api://<RESOURCE_APP_ID>`
- `upn` = user's email (e.g., `user@domain.com`)
- `scp` = `session:role-any`
- `ver` = `1.0`
- `appid` = `<MIDDLE_TIER_APP_ID>`

**Stop**: Verify Token B contains the correct claims before proceeding.

---

### Step 3B: Entra ID Setup via Azure Portal

> **Skip to Step 4 if user already completed Step 3A.**

Provide these step-by-step instructions to the user:

```
ENTRA ID CONFIGURATION (Azure Portal) — OBO Three-App Setup
=============================================================

PART 1: Create the Resource App (Represents Snowflake)

1. Go to: Azure Portal → Microsoft Entra ID → App registrations → New registration
2. Name: "Snowflake <AGENT> OBO Resource"
3. Supported account types: "Accounts in this organizational directory only"
4. Click "Register"
5. Copy the "Application (client) ID" → this is <RESOURCE_APP_ID>
6. Go to "Expose an API" in the left menu
7. Click "Set" next to Application ID URI
8. Accept the default: api://<RESOURCE_APP_ID>
9. Click "Save"
10. Click "Add a scope":
    - Scope name: session:role-any
    - Who can consent: Admins and users
    - Admin consent display name: "Session Role Any"
    - Admin consent description: "Allows the app to use any Snowflake session role on behalf of the user"
    - State: Enabled
    - Click "Add scope"
11. Go to "Manifest" in the left menu
12. Find "requestedAccessTokenVersion" and set it to 1 (Token B must be v1.0)
13. Click "Save"

PART 2: Create the Middle-Tier App (Performs OBO Exchange)

1. Go to: Microsoft Entra ID → App registrations → New registration
2. Name: "AgentCore <AGENT> OBO Middle-Tier"
3. Supported account types: "Accounts in this organizational directory only"
4. Click "Register"
5. Copy the "Application (client) ID" → this is <MIDDLE_TIER_APP_ID>
6. Go to "Expose an API" in the left menu
7. Click "Set" next to Application ID URI → accept default: api://<MIDDLE_TIER_APP_ID>
8. Click "Add a scope":
    - Scope name: user_impersonation
    - Who can consent: Admins and users
    - Admin consent display name: "User Impersonation"
    - Admin consent description: "Allows the calling app to make requests on behalf of the user"
    - State: Enabled
    - Click "Add scope"
9. Go to "Manifest" in the left menu
10. Find "requestedAccessTokenVersion" and set it to 2
11. Click "Save"
12. Go to "Certificates & secrets" → "Client secrets" → "New client secret"
13. Description: "OBO Lambda Secret", Expires: 12 months
14. Click "Add"
15. IMMEDIATELY copy the "Value" → this is <MIDDLE_TIER_SECRET> (shown only once!)
16. Go to "API permissions" → "Add a permission"
17. Click "My APIs" (or "APIs my organization uses")
18. Select "Snowflake <AGENT> OBO Resource"
19. Select "Delegated permissions"
20. Check "session:role-any"
21. Click "Add permissions"
22. Click "Grant admin consent for [Your Org]"

PART 3: Create the Frontend Client App

1. Go to: Microsoft Entra ID → App registrations → New registration
2. Name: "OBO <AGENT> Frontend Client"
3. Supported account types: "Accounts in this organizational directory only"
4. Redirect URI: Web → http://localhost:8400/callback
5. Click "Register"
6. Copy the "Application (client) ID" → this is <FRONTEND_APP_ID>
7. Go to "API permissions" → "Add a permission"
8. Click "My APIs"
9. Select "AgentCore <AGENT> OBO Middle-Tier"
10. Select "Delegated permissions"
11. Check "user_impersonation"
12. Click "Add permissions"
13. Click "Grant admin consent for [Your Org]"
```

**Stop**: Ask user to confirm they've completed all Portal steps and provide the saved values.

---

### Step 4: Snowflake External OAuth Integration

Create the External OAuth security integration for Azure OBO:

```sql
USE ROLE ACCOUNTADMIN;

CREATE OR REPLACE SECURITY INTEGRATION <AGENT>_OBO_ENTRA
    TYPE = EXTERNAL_OAUTH
    ENABLED = TRUE
    EXTERNAL_OAUTH_TYPE = AZURE
    EXTERNAL_OAUTH_ISSUER = 'https://sts.windows.net/<TENANT_ID>/'
    EXTERNAL_OAUTH_JWS_KEYS_URL = 'https://login.microsoftonline.com/<TENANT_ID>/discovery/v2.0/keys'
    EXTERNAL_OAUTH_AUDIENCE_LIST = ('<RESOURCE_APP_ID>', 'api://<RESOURCE_APP_ID>')
    EXTERNAL_OAUTH_TOKEN_USER_MAPPING_CLAIM = ['upn', 'sub']
    EXTERNAL_OAUTH_SNOWFLAKE_USER_MAPPING_ATTRIBUTE = 'login_name'
    EXTERNAL_OAUTH_ANY_ROLE_MODE = 'ENABLE';
```

**Important notes:**
- The issuer URL uses `sts.windows.net` (v1.0 format) because Token B from OBO is always v1.0
- The audience list includes both the raw app ID and the `api://` URI for robustness — Token B's `aud` claim may use either format depending on Entra ID configuration
- The token user mapping claim uses `['upn', 'sub']` — `upn` is primary for OBO (maps to LOGIN_NAME), with `sub` as a fallback
- Only **one** External OAuth integration per Azure tenant per Snowflake account is allowed. If one already exists, modify it to include the additional audience.

Verify the integration:
```sql
DESCRIBE SECURITY INTEGRATION <AGENT>_OBO_ENTRA;
```

---

### Step 5: Snowflake User and MCP Server Setup

#### 5.1: Ensure Snowflake Users Exist

Each user who will access the agent via OBO needs a Snowflake user with `LOGIN_NAME` matching their Entra ID `upn`:

```sql
-- Check if user already exists
SHOW USERS LIKE '%<USER_EMAIL_PREFIX>%';

-- Create user if needed (adjust role/warehouse as appropriate)
CREATE USER IF NOT EXISTS <USERNAME>
    LOGIN_NAME = '<user@domain.com>'
    DEFAULT_ROLE = '<AGENT>_MCP_ROLE'
    DEFAULT_WAREHOUSE = '<WAREHOUSE>'
    TYPE = PERSON;
```

#### 5.2: Create Role and Grant Permissions

```sql
-- Create role
CREATE ROLE IF NOT EXISTS <AGENT>_MCP_ROLE
    COMMENT = 'Role for OBO MCP access to <AGENT>';

-- Grant role to users
GRANT ROLE <AGENT>_MCP_ROLE TO USER <USERNAME>;

-- Grant USE_ANY_ROLE to enable EXTERNAL_OAUTH_ANY_ROLE_MODE
GRANT USE_ANY_ROLE ON INTEGRATION <AGENT>_OBO_ENTRA TO ROLE <AGENT>_MCP_ROLE;

-- Grant permissions
GRANT USAGE ON DATABASE <DATABASE> TO ROLE <AGENT>_MCP_ROLE;
GRANT USAGE ON SCHEMA <DATABASE>.<SCHEMA> TO ROLE <AGENT>_MCP_ROLE;
GRANT USAGE ON WAREHOUSE <WAREHOUSE> TO ROLE <AGENT>_MCP_ROLE;
GRANT USAGE ON AGENT <DATABASE>.<SCHEMA>.<AGENT> TO ROLE <AGENT>_MCP_ROLE;
GRANT SELECT ON ALL TABLES IN SCHEMA <DATABASE>.<SCHEMA> TO ROLE <AGENT>_MCP_ROLE;
```

Additional grants if needed:
```sql
-- If agent uses a semantic model stage:
GRANT READ ON STAGE <DATABASE>.<SCHEMA>.<STAGE_NAME> TO ROLE <AGENT>_MCP_ROLE;

-- If agent uses Cortex Search:
GRANT USAGE ON CORTEX SEARCH SERVICE <DATABASE>.<SCHEMA>.<SERVICE_NAME> TO ROLE <AGENT>_MCP_ROLE;
```

#### 5.3: Create MCP Server

```sql
CREATE OR REPLACE MCP SERVER <DATABASE>.<SCHEMA>.<AGENT>_OBO_MCP_SERVER
  FROM SPECIFICATION $$
    tools:
      - title: "<AGENT>"
        name: "<AGENT>"
        type: "CORTEX_AGENT_RUN"
        identifier: "<DATABASE>.<SCHEMA>.<AGENT>"
        description: "Cortex Agent exposed via MCP (OBO per-user auth)"
  $$;

GRANT USAGE ON MCP SERVER <DATABASE>.<SCHEMA>.<AGENT>_OBO_MCP_SERVER TO ROLE <AGENT>_MCP_ROLE;
```

Verify:
```sql
SHOW MCP SERVERS IN SCHEMA <DATABASE>.<SCHEMA>;
```

#### 5.4: Verify Snowflake External OAuth with Token B

Test that the OBO Token B works with Snowflake:

```bash
TOKEN_B="<paste Token B from Step 3A.10 or obtain via OBO exchange>"

curl -s -X POST "https://<ACCOUNT>.snowflakecomputing.com/api/v2/statements" \
  -H "Authorization: Bearer $TOKEN_B" \
  -H "Content-Type: application/json" \
  -H "X-Snowflake-Authorization-Token-Type: OAUTH" \
  -d '{
    "statement": "SELECT CURRENT_USER(), CURRENT_ROLE(), CURRENT_WAREHOUSE()",
    "warehouse": "<WAREHOUSE>",
    "role": "<AGENT>_MCP_ROLE"
  }'
```

**Expected**: Response shows `CURRENT_USER()` matching the human user (from `upn` claim), not a service account.

You can also validate the token directly:
```sql
SELECT SYSTEM$VERIFY_EXTERNAL_OAUTH_TOKEN('<TOKEN_B>');
```

**Stop**: Verify Snowflake authentication works with Token B before proceeding to AWS setup.

---

### Step 6: Deploy OBO Lambda Function

The Lambda function is the middleware that performs the OBO token exchange. It receives the user's token from the AgentCore gateway, exchanges it for a Snowflake-scoped token via Entra ID OBO, and forwards the MCP request to Snowflake.

#### 6.1: Create Lambda IAM Role

```bash
aws iam create-role \
  --role-name "<AGENT>-obo-lambda-role" \
  --assume-role-policy-document '{
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Principal": {"Service": "lambda.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }]
  }'

aws iam attach-role-policy \
  --role-name "<AGENT>-obo-lambda-role" \
  --policy-arn "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
```

Save: `<LAMBDA_ROLE_ARN>` from the output

#### 6.2: Package and Deploy Lambda

The Lambda function code is in the `lambda/` directory of this repository.

```bash
# Clone the repo (if not already done)
git clone https://github.com/sfc-gh-mmarzillo/cortex-mcp-agentcore-obo-entraid.git
cd cortex-mcp-agentcore-obo-entraid/lambda

# Package
zip lambda_function.zip lambda_function.py

# Deploy
aws lambda create-function \
  --function-name "<AGENT>-obo-token-exchange" \
  --runtime python3.12 \
  --handler lambda_function.handler \
  --role "<LAMBDA_ROLE_ARN>" \
  --zip-file fileb://lambda_function.zip \
  --timeout 30 \
  --memory-size 256 \
  --environment "Variables={
    ENTRA_TENANT_ID=<TENANT_ID>,
    ENTRA_CLIENT_ID=<MIDDLE_TIER_APP_ID>,
    ENTRA_CLIENT_SECRET=<MIDDLE_TIER_SECRET>,
    ENTRA_RESOURCE_SCOPE=api://<RESOURCE_APP_ID>/.default,
    SNOWFLAKE_MCP_URL=https://<ACCOUNT>.snowflakecomputing.com/api/v2/databases/<DATABASE>/schemas/<SCHEMA>/mcp-servers/<AGENT>_OBO_MCP_SERVER/mcp
  }" \
  --region <AWS_REGION>
```

Save: `<LAMBDA_ARN>` from the output

> **Security Note**: For production, store `ENTRA_CLIENT_SECRET` in AWS Secrets Manager and retrieve it at runtime instead of using environment variables.

#### 6.3: Add Lambda Resource Policy

Allow AgentCore to invoke the Lambda:

```bash
aws lambda add-permission \
  --function-name "<AGENT>-obo-token-exchange" \
  --statement-id "AllowAgentCoreInvoke" \
  --action "lambda:InvokeFunction" \
  --principal "bedrock-agentcore.amazonaws.com" \
  --region <AWS_REGION>
```

---

### Step 7: Create AgentCore Gateway

#### 7.1: Create Gateway IAM Role

The gateway role must be created **before** the gateway. It needs permissions for AgentCore and Lambda invocation:

```bash
aws iam create-role \
  --role-name "AgentCoreGatewayRole-<AGENT>" \
  --assume-role-policy-document '{
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }]
  }'

aws iam attach-role-policy \
  --role-name "AgentCoreGatewayRole-<AGENT>" \
  --policy-arn "arn:aws:iam::aws:policy/AmazonBedrockAgentCoreFullAccess"

aws iam put-role-policy \
  --role-name "AgentCoreGatewayRole-<AGENT>" \
  --policy-name "InvokeOBOLambda" \
  --policy-document '{
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Action": "lambda:InvokeFunction",
      "Resource": "<LAMBDA_ARN>"
    }]
  }'
```

Save: `<GATEWAY_IAM_ROLE_ARN>` from the `create-role` output (the `Role.Arn` field)

#### 7.2: Create the Gateway

```bash
aws bedrock-agentcore-control create-gateway \
  --name "<AGENT>-obo-gateway" \
  --description "OBO Gateway for Snowflake Cortex Agent with per-user RBAC" \
  --role-arn "<GATEWAY_IAM_ROLE_ARN>" \
  --protocol-type MCP \
  --authorizer-type CUSTOM_JWT \
  --authorizer-configuration '{
    "customJWTAuthorizer": {
      "discoveryUrl": "https://login.microsoftonline.com/<TENANT_ID>/v2.0/.well-known/openid-configuration",
      "allowedAudience": ["<MIDDLE_TIER_APP_ID>", "api://<MIDDLE_TIER_APP_ID>"],
      "allowedClients": ["<FRONTEND_APP_ID>"]
    }
  }' \
  --region <AWS_REGION>
```

Save: `<GATEWAY_ID>` from the output

**Note on `allowedClients`**: The `allowedClients` array must include the `azp` (authorized party) claim from Token A. This is the app ID of the client that acquired the token:
- For production: use `<FRONTEND_APP_ID>`
- For testing with Azure CLI (`az`): add the Azure CLI well-known app ID `04b07795-8ddb-461a-bbee-02f9e1bf7b46`
- Optionally include the Middle-Tier App ID `<MIDDLE_TIER_APP_ID>` if it may also act as a client

Example with multiple clients for testing:
```json
"allowedClients": ["<FRONTEND_APP_ID>", "04b07795-8ddb-461a-bbee-02f9e1bf7b46"]
```

**Note on CUSTOM_JWT and Entra ID**: The `allowedAudience` should include the Middle-Tier App ID (Token A's audience). See the Known Limitations section regarding potential `insufficient_scope` errors with Entra ID tokens.

Wait for gateway to be READY:
```bash
aws bedrock-agentcore-control get-gateway \
  --gateway-identifier "<GATEWAY_ID>" \
  --region <AWS_REGION>
```

---

### Step 8: Create Gateway Target (Lambda)

The gateway target points to the Lambda function (not directly to Snowflake):

```bash
aws bedrock-agentcore-control create-gateway-target \
  --gateway-identifier "<GATEWAY_ID>" \
  --name "snowflake-<AGENT>-obo-mcp" \
  --description "OBO Lambda target for Snowflake MCP" \
  --target-configuration '{
    "mcp": {
      "lambdaTarget": {
        "lambdaArn": "<LAMBDA_ARN>"
      },
      "toolSchema": {
        "inlinePayload": [
          {
            "name": "<AGENT>",
            "description": "Cortex Agent exposed via MCP with OBO per-user auth",
            "inputSchema": {
              "type": "object",
              "properties": {
                "query": {
                  "type": "string",
                  "description": "The query or request to send to the agent"
                }
              },
              "required": ["query"]
            }
          }
        ]
      }
    }
  }' \
  --credential-provider-configurations '[{
    "credentialProviderType": "GATEWAY_IAM_ROLE"
  }]' \
  --region <AWS_REGION>
```

Save: `<TARGET_ID>` from the output

> **Note**: Lambda targets only support `GATEWAY_IAM_ROLE` credential provider type (not OAUTH or API_KEY). The `toolSchema.inlinePayload` is a JSON array of tool objects — add additional entries if your MCP server exposes multiple tools (e.g., a Cortex Agent tool and a Cortex Analyst tool).

Wait for target to be READY:
```bash
aws bedrock-agentcore-control get-gateway-target \
  --gateway-identifier "<GATEWAY_ID>" \
  --target-id "<TARGET_ID>" \
  --region <AWS_REGION>
```

---

### Step 9: End-to-End Verification

#### 9.1: Acquire Token A

```bash
az login --scope "api://<MIDDLE_TIER_APP_ID>/user_impersonation"
TOKEN_A=$(az account get-access-token --resource "api://<MIDDLE_TIER_APP_ID>" --query accessToken -o tsv)
```

#### 9.2: Test OBO Exchange Directly

```bash
OBO_RESPONSE=$(curl -s -X POST "https://login.microsoftonline.com/<TENANT_ID>/oauth2/v2.0/token" \
  -d "grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer" \
  -d "client_id=<MIDDLE_TIER_APP_ID>" \
  -d "client_secret=<MIDDLE_TIER_SECRET>" \
  -d "assertion=$TOKEN_A" \
  -d "scope=api://<RESOURCE_APP_ID>/.default" \
  -d "requested_token_use=on_behalf_of")

TOKEN_B=$(echo "$OBO_RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
echo "Token B acquired"
```

#### 9.3: Test Snowflake Access with Token B

```bash
curl -s -X POST "https://<ACCOUNT>.snowflakecomputing.com/api/v2/statements" \
  -H "Authorization: Bearer $TOKEN_B" \
  -H "Content-Type: application/json" \
  -H "X-Snowflake-Authorization-Token-Type: OAUTH" \
  -d '{
    "statement": "SELECT CURRENT_USER(), CURRENT_ROLE(), CURRENT_WAREHOUSE()",
    "warehouse": "<WAREHOUSE>"
  }'
```

**Expected**: `CURRENT_USER()` returns the human user mapped from the `upn` claim.

#### 9.4: Test via AgentCore Gateway

```bash
curl -s -X POST "https://<GATEWAY_ID>.gateway.bedrock-agentcore.<AWS_REGION>.amazonaws.com/mcp" \
  -H "Authorization: Bearer $TOKEN_A" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "1",
    "method": "tools/list",
    "params": {}
  }'
```

> **Note**: If the CUSTOM_JWT authorizer returns `insufficient_scope`, see Known Limitations below. The OBO flow itself (Steps 9.2 and 9.3) is fully functional independent of the gateway authorization.

---

### Step 10: Cleanup (If Needed)

To remove all resources:

```bash
# AWS
aws bedrock-agentcore-control delete-gateway-target --gateway-identifier "<GATEWAY_ID>" --target-id "<TARGET_ID>" --region <AWS_REGION>
aws bedrock-agentcore-control delete-gateway --gateway-identifier "<GATEWAY_ID>" --region <AWS_REGION>
aws lambda delete-function --function-name "<AGENT>-obo-token-exchange" --region <AWS_REGION>

# Snowflake
DROP MCP SERVER IF EXISTS <DATABASE>.<SCHEMA>.<AGENT>_OBO_MCP_SERVER;
DROP SECURITY INTEGRATION IF EXISTS <AGENT>_OBO_ENTRA;
DROP ROLE IF EXISTS <AGENT>_MCP_ROLE;

# Entra ID (Azure CLI)
az ad app delete --id "<FRONTEND_APP_ID>"
az ad app delete --id "<MIDDLE_TIER_APP_ID>"
az ad app delete --id "<RESOURCE_APP_ID>"
```

---

## Known Limitations

### AgentCore CUSTOM_JWT + Entra ID `insufficient_scope`

The AgentCore CUSTOM_JWT authorizer may return HTTP 401 `insufficient_scope` when validating Entra ID access tokens. This appears to be caused by Entra ID's OIDC discovery document only listing standard OIDC scopes (`openid`, `profile`, `email`, `offline_access`) in the `scopes_supported` field, not custom delegated permissions like `user_impersonation`. The CUSTOM_JWT authorizer may validate the token's `scp` claim against this list.

**Impact**: The OBO token exchange flow works correctly end-to-end (Token A → Token B → Snowflake). Only the gateway's JWT validation of Token A is affected.

**Workarounds**:
1. Monitor AgentCore updates — this may be resolved as the CUSTOM_JWT authorizer matures
2. Use the OBO Lambda flow independently (bypass the gateway) by invoking the Lambda directly
3. Contact AWS support for guidance on CUSTOM_JWT with Entra ID custom scopes

### One Integration Per Issuer

Snowflake allows only one External OAuth integration per Azure tenant per account. If you already have an integration for this tenant, you must:
- Modify the existing integration to include additional audiences
- Or share the integration across use cases

### OBO Requires User Principals

The OBO flow requires a user-delegated token (Token A must have been obtained via user authentication). Service principal tokens cannot be used as the assertion in an OBO exchange. This means every request must originate from a user login.

### `session:role-any` vs `session:scope:any`

Snowflake's `EXTERNAL_OAUTH_ANY_ROLE_MODE = 'ENABLE'` requires the scope claim to contain exactly `session:role-any`. Using `session:scope:any` results in error 390317. This is a Snowflake-specific requirement, not an Entra ID convention.

## Troubleshooting

### OBO Exchange Fails with AADSTS65001

**Error**: `AADSTS65001: The user or administrator has not consented to use the application`

**Fix**: Admin consent has not been granted for the Middle-Tier app's access to the Resource App's `session:role-any` scope. Run:
```bash
az ad app permission admin-consent --id "<MIDDLE_TIER_APP_ID>"
```
Or grant consent in Azure Portal → Middle-Tier App → API Permissions → "Grant admin consent".

### OBO Exchange Fails with AADSTS50013

**Error**: `AADSTS50013: Assertion failed signature validation`

**Cause**: Token A was not issued for the Middle-Tier App's audience. Ensure you acquired Token A with `--resource "api://<MIDDLE_TIER_APP_ID>"`.

### Snowflake Error 390317

**Error**: `OAuth access token does not contain a role scope in the external OAuth scope mapping`

**Cause**: The OBO Token B's `scp` claim does not contain `session:role-any`, or the Resource App's delegated scope value is incorrect (e.g., `session:scope:any` instead of `session:role-any`).

**Fix**: Verify the Resource App has a delegated scope with value exactly `session:role-any`. Then re-consent and re-acquire tokens.

### Snowflake Error 390318

**Error**: `OAuth access token is invalid or has expired`

**Possible causes**:
- Token B has expired (default 1 hour lifetime)
- The External OAuth integration's `EXTERNAL_OAUTH_AUDIENCE_LIST` does not include Token B's `aud` claim
- The integration's `EXTERNAL_OAUTH_ISSUER` does not match Token B's `iss` claim

**Fix**: Check integration settings match Token B's claims:
```sql
DESCRIBE SECURITY INTEGRATION <AGENT>_OBO_ENTRA;
```

### Snowflake User Not Found (390144)

**Error**: User mapping failed / no user found

**Cause**: Token B's `upn` claim (e.g., `user@domain.com`) does not match any Snowflake user's `LOGIN_NAME`.

**Fix**: Create or update the Snowflake user:
```sql
CREATE USER IF NOT EXISTS <USERNAME>
  LOGIN_NAME = 'user@domain.com'
  TYPE = PERSON;
-- Or update existing:
ALTER USER <USERNAME> SET LOGIN_NAME = 'user@domain.com';
```

### Lambda Timeout

**Error**: Lambda function times out

**Cause**: Lambda default timeout may be too short for the OBO exchange + Snowflake MCP roundtrip.

**Fix**: Increase Lambda timeout to at least 30 seconds:
```bash
aws lambda update-function-configuration \
  --function-name "<AGENT>-obo-token-exchange" \
  --timeout 30 \
  --region <AWS_REGION>
```
