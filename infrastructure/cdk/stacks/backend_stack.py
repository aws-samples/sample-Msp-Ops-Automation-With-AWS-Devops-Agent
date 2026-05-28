"""
Backend Stack: ECS Fargate + ALB + API Gateway + Cognito
=========================================================
Provisions the compute and API surface for the MSP Ops Automation platform.

Key design decisions and architecture context:

  AlbToFargate (AWS Solutions Construct)
    Creates a VPC, ECS Cluster, Fargate Service, and public ALB in one call.
    VPC is pinned to 2 AZs (max_azs=2) to prevent subnet CIDR drift on updates.
    The ALB is PUBLIC because API Gateway VPC Link integration requires an NLB;
    an ALB cannot be the integration target for a REST API VPC Link.

  API Gateway (HTTP_PROXY integration over public ALB)
    All routes are forwarded to the ALB via HTTP_PROXY.  Cognito authorizer
    gates every non-auth, non-health route.  OPTIONS methods are left
    unauthenticated on every resource so browser preflight requests succeed.

  Auth routes (/api/v1/auth/restore, /api/v1/auth/set-refresh, /api/v1/auth/logout)
    Must be unauthenticated because they are called either before a token exists
    or as part of the token-refresh flow.  They are defined as explicit resources
    so they take precedence over the {proxy+} catch-all at the same path level.

  CORS / Gateway Responses
    API Gateway does not add CORS headers to 4XX/5XX error responses by default.
    Without explicit GatewayResponse overrides, browsers report 401/403 as
    generic CORS errors, masking the real auth failure.  We attach CORS headers
    to UNAUTHORIZED, ACCESS_DENIED, DEFAULT_4XX, and DEFAULT_5XX responses.
    On first deploy FRONTEND_URL is empty (CloudFront not yet created), so
    localhost is used.  deploy.sh Step 11 updates the Gateway Responses via CLI
    once the CloudFront URL is known.

  DynamoDB (msp-assistant-chat-requests)
    Stores async chat request state so any Fargate task replica can poll and
    serve a long-running workflow result.  TTL auto-expires items after 10 min.

  Cognito
    Self-sign-up is disabled — MSP operators are added manually.
    An M2M client (client_credentials flow) is provided for Gateway → MCP
    server OAuth authentication.

Dependencies:
  Receives agentcore_resources dict from AgentCoreStack (ARNs baked into ECS
  environment variables at synthesis time).
  Exports self.api_url and self.cognito_config for FrontendStack.
"""
import os
from constructs import Construct
from aws_cdk import (
    Stack,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_ecr as ecr,
    aws_iam as iam,
    aws_logs as logs,
    aws_cognito as cognito,
    aws_apigateway as apigw,
    aws_elasticloadbalancingv2 as elbv2,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as targets,
    aws_lambda as _lambda,
    BundlingOptions,
    CfnOutput, Duration, RemovalPolicy
)
from aws_solutions_constructs.aws_alb_fargate import AlbToFargate

class BackendStack(Stack):
    """
    Backend infrastructure using AWS Solutions Constructs patterns
    Validated: aws-alb-fargate, aws-cloudfront-apigateway
    """
    
    def __init__(self, scope: Construct, id: str, agentcore_resources: dict, **kwargs):
        super().__init__(scope, id, **kwargs)
        
        # 1. ECR Repository for backend image
        # Import existing repository created by deploy.sh (not creating to avoid conflicts)
        ecr_repo = ecr.Repository.from_repository_name(
            self, "BackendRepository",
            repository_name="msp-assistant-backend"
        )
        
        # 2. DynamoDB Table for async chat state (multi-container support)
        chat_table = dynamodb.Table(self, "ChatRequestsTable",
            table_name="msp-assistant-chat-requests",
            partition_key=dynamodb.Attribute(name="request_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,  # Serverless, scales to zero
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl",  # Auto-cleanup expired items after 10 minutes
        )

        # 2b. DynamoDB Table for DevOps Agent Space provisioning jobs.
        # Source of truth for the multi-step onboarding state machine
        # (CreateAgentSpace -> AssociateService monitor/source -> poll topology).
        # The previous design relied on asyncio.create_task(...) inside a FastAPI
        # request handler plus two Secrets Manager writes (start + end), which
        # left customers permanently half-onboarded if the worker died between
        # the two writes (uvicorn restart, ECS task draining, exception). This
        # table records `current_step` and the IDs of every AWS resource as
        # soon as it is created, so any backend container can resume a job from
        # the last successful step. The worker loop in
        # backend/app/services/provisioning_jobs.py polls this table.
        provisioning_table = dynamodb.Table(self, "DevOpsProvisioningTable",
            table_name="msp-devops-provisioning-jobs",
            partition_key=dynamodb.Attribute(name="account_name", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl",  # 30-day auto-cleanup for terminal jobs
        )

        # 3. ECS Task Role (invoke AgentCore) - Complete IAM permissions
        task_role = iam.Role(self, "BackendTaskRole",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            description="Role for ECS tasks to invoke AgentCore services"
        )

        # Grant DynamoDB access for async chat state and provisioning jobs
        chat_table.grant_read_write_data(task_role)
        provisioning_table.grant_read_write_data(task_role)
        
        # AgentCore permissions (thin orchestration layer)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=[
                "bedrock-agentcore:InvokeAgentRuntime",
                "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
                "bedrock-agentcore:StopRuntimeSession",
                "bedrock-agentcore:InvokeGateway",
                "bedrock-agentcore:CreateEvent",
                "bedrock-agentcore:GetEvent",
                "bedrock-agentcore:ListEvents",
                "bedrock-agentcore:DeleteEvent",
                "bedrock-agentcore:RetrieveMemoryRecords",
                "bedrock-agentcore:ListMemoryRecords",
                "bedrock-agentcore:GetMemory",
                "bedrock-agentcore:GetWorkloadAccessToken",
                "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
            ],
            resources=["*"]
        ))

        # AgentCore control plane (list/describe runtimes)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=[
                "bedrock-agentcore:ListAgentRuntimes",
                "bedrock-agentcore:GetAgentRuntime",
            ],
            resources=["*"]
        ))

        # Bedrock model invocation (health summary generation)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["bedrock:InvokeModel"],
            resources=[f"arn:aws:bedrock:{self.region}::foundation-model/*"]
        ))
        
        # Bedrock Knowledge Base retrieval (workflow KB search)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["bedrock:Retrieve"],
            resources=[f"arn:aws:bedrock:{self.region}:{self.account}:knowledge-base/*"]
        ))

        # AWS Health API (outage dashboard)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=[
                "health:DescribeEvents",
                "health:DescribeEventDetails",
                "health:DescribeEventAggregates",
            ],
            resources=["*"]
        ))

        # STS (cross-account assume role, caller identity)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["sts:GetCallerIdentity", "sts:AssumeRole"],
            resources=["*"]
        ))

        # Secrets Manager (customer account credentials under msp-credentials/ prefix)
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["secretsmanager:CreateSecret", "secretsmanager:GetSecretValue",
                     "secretsmanager:PutSecretValue", "secretsmanager:DeleteSecret",
                     "secretsmanager:DescribeSecret", "secretsmanager:UpdateSecret"],
            resources=[f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:msp-credentials/*"]
        ))
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["secretsmanager:ListSecrets"],
            resources=["*"]
        ))

        # EventBridge bus permission management — lets account_service wire up
        # cross-account PutEvents for msp-alarm-bus at onboarding time (and
        # revoke on offboarding), so alarm forwarding does NOT require a
        # per-customer `cdk deploy MSPAssistantBackendStack`. The bus ARN
        # here is a forward reference; `msp-alarm-bus` is created later in
        # this same stack, so its ARN format is well-known at synth time.
        task_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["events:PutPermission", "events:RemovePermission", "events:DescribeEventBus"],
            resources=[f"arn:aws:events:{self.region}:{self.account}:event-bus/msp-alarm-bus"],
        ))

        # ----------------------------------------------------------------
        # DevOps Agent — Admin & Operator IAM roles
        # ----------------------------------------------------------------
        # We intentionally split the DevOps Agent permissions across two
        # roles (mirrors PDF pg. 28 vs pg. 30): the Admin role owns the
        # onboarding / offboarding blast radius (CreateAgentSpace, IAM
        # role management) and is only assumed by the provisioner
        # (backend/app/services/devops_agent_space_provisioner.py).  The
        # Operator role carries only day-to-day read permissions
        # (investigations, recommendations, chat) and is assumed by the
        # runtime_devops specialist on every chat request.  Keeping the
        # two planes on separate roles means a compromised chat-path
        # request cannot create or delete Agent Spaces.

        # External IDs pin the sts:AssumeRole trust to this deployment so
        # a confused-deputy in another account cannot assume these roles.
        DEVOPS_ADMIN_EXTERNAL_ID = f"msp-devops-admin-{self.account}"
        DEVOPS_OPERATOR_EXTERNAL_ID = f"msp-devops-operator-{self.account}"

        devops_admin_role = iam.Role(
            self, "DevOpsAgentAdminRole",
            role_name="MSPAssistant-DevOpsAgentAdminRole",
            assumed_by=iam.PrincipalWithConditions(
                iam.ArnPrincipal(task_role.role_arn),
                conditions={"StringEquals": {"sts:ExternalId": DEVOPS_ADMIN_EXTERNAL_ID}},
            ),
            description=(
                "Admin plane for AWS DevOps Agent - used only by the "
                "provisioner during customer onboarding/offboarding to "
                "create Agent Spaces and the per-customer service role. "
                "Not assumed on the chat request path."
            ),
        )
        # AgentSpace lifecycle permissions. Resource is scoped to the MSP
        # account's aidevops namespace. `agentspace/*` is required because
        # agent-space IDs are generated by the service at creation time —
        # we cannot pin to a known ARN before CreateAgentSpace returns.
        devops_admin_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=[
                "aidevops:CreateAgentSpace",
                "aidevops:DeleteAgentSpace",
                "aidevops:GetAgentSpace",
                "aidevops:ListAgentSpaces",
                "aidevops:UpdateAgentSpace",
                "aidevops:AssociateService",
                "aidevops:DisassociateService",
                "aidevops:ListAssociations",
            ],
            # `*` resource: see above — agent-space IDs are service-generated
            # and there is no per-customer prefix to pin against. AWS docs:
            # https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html
            resources=[f"arn:aws:aidevops:{self.region}:{self.account}:agentspace/*"],
        ))
        # IAM permissions to create the per-customer DevOpsAgentRole-{name}
        # that the DevOps Agent service itself assumes when reading the
        # customer's resources (trust policy grants aidevops.amazonaws.com).
        # Resource wildcard is scoped by name prefix DevOpsAgentRole-* to
        # the MSP account — the provisioner never touches roles outside
        # this prefix. Ref: AWS IAM docs — role ARN wildcards must include
        # the full role path/name pattern.
        devops_admin_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=[
                "iam:CreateRole",
                "iam:DeleteRole",
                "iam:GetRole",
                "iam:AttachRolePolicy",
                "iam:DetachRolePolicy",
                "iam:PutRolePolicy",
                "iam:DeleteRolePolicy",
                "iam:ListRolePolicies",
                "iam:ListAttachedRolePolicies",
                "iam:PassRole",
                # TagRole/UntagRole are needed because CreateRole is called
                # with Tags=[...] in devops_agent_space_provisioner.py, which
                # IAM treats as a separate authz check.
                "iam:TagRole",
                "iam:UntagRole",
                # UpdateAssumeRolePolicy is called on the reuse path of
                # _ensure_space_service_role to refresh the SourceAccount/
                # SourceArn-pinned trust policy on an already-provisioned
                # role (idempotent upgrade).
                "iam:UpdateAssumeRolePolicy",
            ],
            resources=[f"arn:aws:iam::{self.account}:role/DevOpsAgentRole-*"],
        ))
        # The managed AIDevOpsAgentAccessPolicy is what the admin plane
        # uses to attach to freshly-created per-customer service roles.
        devops_admin_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["iam:AttachRolePolicy"],
            resources=[f"arn:aws:iam::{self.account}:role/DevOpsAgentRole-*"],
            conditions={
                "ArnEquals": {
                    "iam:PolicyARN": [
                        "arn:aws:iam::aws:policy/AIDevOpsAgentAccessPolicy",
                    ]
                }
            },
        ))
        # aidevops creates its own service-linked role (AWSServiceRoleForAIDevOps)
        # on the first CreateAgentSpace call in the MSP account. Without this,
        # the call fails with InvalidParameterException on
        # iam:CreateServiceLinkedRole (AWS DevOps Agent User Guide, pg. 232:
        # "Creating the service-linked role"). Scoped to the aidevops service
        # principal only via the iam:AWSServiceName condition key, per AWS
        # guidance. Resource: * is required because CreateServiceLinkedRole is
        # account-scoped and does not support resource-level permissions. See:
        # https://docs.aws.amazon.com/IAM/latest/UserGuide/using-service-linked-roles.html
        devops_admin_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["iam:CreateServiceLinkedRole"],
            resources=["*"],
            conditions={
                "StringEquals": {"iam:AWSServiceName": "aidevops.amazonaws.com"}
            },
        ))

        devops_operator_role = iam.Role(
            self, "DevOpsAgentOperatorRole",
            role_name="MSPAssistant-DevOpsAgentOperatorRole",
            # Defense-in-depth cross-tenant guard: reject AssumeRole calls that
            # do not supply an AgentSpaceId session tag. The managed policy
            # (AIDevOpsOperatorAppAccessPolicy) is scoped by
            # aws:PrincipalTag/AgentSpaceId, so an untagged session would
            # already get AccessDenied on every aidevops:* call — but
            # stopping the session at the trust boundary means a bug in the
            # specialist (forgetting to tag) surfaces as a clear AssumeRole
            # failure instead of silently assuming a useless session, and
            # a compromised task role cannot use this role as a generic
            # AWS principal.
            assumed_by=iam.PrincipalWithConditions(
                iam.ArnPrincipal(task_role.role_arn),
                conditions={
                    "StringEquals": {"sts:ExternalId": DEVOPS_OPERATOR_EXTERNAL_ID},
                    "Null": {"aws:RequestTag/AgentSpaceId": "false"},
                },
            ),
            description=(
                "Operator plane for AWS DevOps Agent - assumed by the "
                "runtime_devops A2A specialist on every chat request to "
                "list/read investigations, recommendations, and topology "
                "chats. Read-heavy, no mutation of customer resources."
            ),
            managed_policies=[
                # AWS-managed policy bundles the narrow set of operator
                # actions (ListBacklogTasks, GetBacklogTask, CreateChat,
                # SendMessage, ListRecommendations, UpdateRecommendation,
                # ListJournalRecords, etc.) scoped to an agent space via the
                # aws:PrincipalTag/AgentSpaceId condition (PDF pg. 30).
                iam.ManagedPolicy.from_aws_managed_policy_name("AIDevOpsOperatorAppAccessPolicy"),
            ],
        )
        # sts:TagSession is required so the runtime_devops specialist can
        # attach Tags=[{Key:"AgentSpaceId", Value:<id>}] when assuming this
        # role. Without TagSession the assume_role call fails, because the
        # AIDevOpsOperatorAppAccessPolicy is scoped by aws:PrincipalTag/
        # AgentSpaceId (PDF pg. 29-30). The trust policy pins the set of
        # allowable tag keys to {"AgentSpaceId"} via aws:TagKeys, so the
        # caller cannot inject additional PrincipalTags the policy might
        # trust.
        devops_operator_role.assume_role_policy.add_statements(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["sts:TagSession"],
                principals=[iam.ArnPrincipal(task_role.role_arn)],
                # sts:ExternalId is intentionally absent from this TagSession
                # statement. The ExternalId condition is authorized against
                # the AssumeRole statement above; replicating it here causes
                # the TagSession check to fail because IAM evaluates each
                # action's conditions independently for the same API call.
                conditions={
                    "ForAllValues:StringEquals": {"aws:TagKeys": ["AgentSpaceId"]},
                    # Require the AgentSpaceId tag to actually be present (not
                    # just listed) — same cross-tenant guard as the AssumeRole
                    # statement above, applied symmetrically to TagSession so
                    # neither path can produce an untagged operator session.
                    "Null": {"aws:RequestTag/AgentSpaceId": "false"},
                },
            ),
        )
        # Let the operator role read msp-credentials secrets so it can
        # resolve the customer's agent-space ID before every call.
        # Kept off the admin role on purpose — the admin role is only used
        # during onboarding, where the caller already has the account name.
        devops_operator_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
            resources=[f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:msp-credentials/*"],
        ))

        # Expose these ARNs + external IDs to the ECS task via env vars so
        # the provisioner and specialist code can assume the right role.
        # They are plumbed in to the ECS container environment below.
        self._devops_admin_role_arn = devops_admin_role.role_arn
        self._devops_operator_role_arn = devops_operator_role.role_arn
        self._devops_admin_external_id = DEVOPS_ADMIN_EXTERNAL_ID
        self._devops_operator_external_id = DEVOPS_OPERATOR_EXTERNAL_ID

        # ---------------------------------------------------------------
        # 3b. EventBridge alarm-forwarding plane (MSP-side).
        # ---------------------------------------------------------------
        # Architecture (per docs/DEVOPS_AGENT_INTEGRATION.md):
        #   Customer account       MSP account
        #   ----------------       -----------
        #   CW alarm → default bus forwarding rule --PutEvents--> msp-alarm-bus
        #                                                          │
        #                                                          ▼
        #                                              rule → MspAlarmDispatcher Lambda
        #                                                          │
        #                                                          ▼
        #                                   AssumeRole(operator) → create_backlog_task
        #
        # Keeping the Lambda + bus MSP-side means every DevOps Agent credential
        # stays inside the MSP account; the customer only grants PutEvents to
        # this bus via a resource policy.
        alarm_bus = events.EventBus(
            self, "MspAlarmBus",
            event_bus_name="msp-alarm-bus",
        )
        # Resource policy is managed at RUNTIME by account_service.create_account()
        # / delete_account() via the events:PutPermission / RemovePermission APIs
        # (one statement per onboarded customer, SID = "AllowCustomer-{account_name}").
        # Keeping the policy out of the CDK template means onboarding a new
        # customer through the MSP UI does not require re-running `cdk deploy`
        # on this stack. The task-role grant for those two APIs lives further
        # up in this file (search for "EventBridge bus permission management").

        # Lambda execution role — narrow, read-only on Secrets Manager, scoped
        # AssumeRole on the operator role. No direct aidevops:* permissions.
        alarm_lambda_role = iam.Role(
            self, "MspAlarmDispatcherRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )
        alarm_lambda_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
            resources=[
                f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:msp-credentials/*"
            ],
        ))
        alarm_lambda_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            # ListSecrets is account-wide by design (AWS docs:
            # https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_ListSecrets.html),
            # but we pass a name-prefix filter at runtime so only msp-credentials/* is scanned.
            actions=["secretsmanager:ListSecrets"],
            resources=["*"],
        ))
        alarm_lambda_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            # TagSession is required because handler.py:115 calls assume_role
            # with Tags=[AgentSpaceId=...] so the AWS-managed
            # AIDevOpsOperatorAppAccessPolicy condition on
            # aws:PrincipalTag/AgentSpaceId is satisfied.
            actions=["sts:AssumeRole", "sts:TagSession"],
            resources=[devops_operator_role.role_arn],
        ))

        # Trust the dispatcher Lambda role on the operator role. The trust
        # policy was originally pinned to the ECS task_role; the Lambda
        # path needs the same AssumeRole + TagSession privileges to attach
        # the AgentSpaceId session tag the operator policy keys on.
        devops_operator_role.assume_role_policy.add_statements(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["sts:AssumeRole"],
                principals=[iam.ArnPrincipal(alarm_lambda_role.role_arn)],
                conditions={
                    "StringEquals": {"sts:ExternalId": DEVOPS_OPERATOR_EXTERNAL_ID},
                    "Null": {"aws:RequestTag/AgentSpaceId": "false"},
                },
            ),
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["sts:TagSession"],
                principals=[iam.ArnPrincipal(alarm_lambda_role.role_arn)],
                conditions={
                    "ForAllValues:StringEquals": {"aws:TagKeys": ["AgentSpaceId"]},
                    "Null": {"aws:RequestTag/AgentSpaceId": "false"},
                },
            ),
        )

        # The Lambda runtime ships an older boto3 that does not include the
        # `devops-agent` service model, which makes `boto3.client("devops-agent")`
        # raise UnknownServiceError on every alarm event. Bundle the same pinned
        # boto3 the backend ECS image uses so the dispatcher can call
        # CreateBacklogTask. See backend/requirements.txt for the pin source.
        alarm_dispatcher = _lambda.Function(
            self, "MspAlarmDispatcher",
            function_name="msp-alarm-dispatcher",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(
                os.path.join(os.path.dirname(__file__), "..", "lambdas", "msp_alarm_dispatcher"),
                bundling=BundlingOptions(
                    image=_lambda.Runtime.PYTHON_3_12.bundling_image,
                    command=[
                        "bash", "-c",
                        # nosemgrep: string-concat-in-list -- intentional implicit concat to keep the bash command on two readable lines; this is a single shell argument, not two list items.
                        "pip install --no-cache-dir -r requirements.txt -t /asset-output && "
                        "cp -au . /asset-output",
                    ],
                ),
            ),
            role=alarm_lambda_role,
            timeout=Duration.seconds(60),
            memory_size=256,
            environment={
                "DEVOPS_OPERATOR_ROLE_ARN": devops_operator_role.role_arn,
                "DEVOPS_OPERATOR_EXTERNAL_ID": DEVOPS_OPERATOR_EXTERNAL_ID,
                "MSP_SECRETS_PREFIX": "msp-credentials",
                "ALARM_DEDUP_WINDOW_SECONDS": "3600",
            },
            description=(
                "Receives forwarded CloudWatch alarm events from customer accounts, "
                "resolves account_id to Agent Space, creates INVESTIGATION task."
            ),
        )

        # Rule on the custom bus: every ALARM state-change event targets the Lambda.
        events.Rule(
            self, "MspAlarmDispatcherRule",
            event_bus=alarm_bus,
            rule_name="msp-alarm-dispatch",
            description="Forward CloudWatch alarm state-change events to DevOps Agent dispatcher",
            event_pattern=events.EventPattern(
                source=["aws.cloudwatch"],
                detail_type=["CloudWatch Alarm State Change"],
                detail={"state": {"value": ["ALARM"]}},
            ),
            targets=[targets.LambdaFunction(alarm_dispatcher)],
        )

        # ---------------------------------------------------------------
        # 3c. Weekly EVALUATION scheduler.
        # ---------------------------------------------------------------
        # Runs every Monday at 12:00 UTC. For each active customer Agent Space,
        # creates a single EVALUATION task whose title carries the ISO week tag
        # so re-runs are idempotent. The resulting Ops-Backlog recommendations
        # surface via the DevOps specialist's list_recommendations tool.
        evaluator_role = iam.Role(
            self, "MspWeeklyEvaluatorRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )
        evaluator_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
            resources=[
                f"arn:aws:secretsmanager:{self.region}:{self.account}:secret:msp-credentials/*"
            ],
        ))
        evaluator_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            # ListSecrets is account-wide by design; see AWS docs linked above.
            actions=["secretsmanager:ListSecrets"],
            resources=["*"],
        ))
        evaluator_role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            # TagSession required for the same reason as the alarm dispatcher:
            # handler.py:96 passes Tags=[AgentSpaceId=...] on AssumeRole.
            actions=["sts:AssumeRole", "sts:TagSession"],
            resources=[devops_operator_role.role_arn],
        ))
        # Trust the evaluator Lambda role on the operator role (mirror of
        # the dispatcher trust pair above).
        devops_operator_role.assume_role_policy.add_statements(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["sts:AssumeRole"],
                principals=[iam.ArnPrincipal(evaluator_role.role_arn)],
                conditions={
                    "StringEquals": {"sts:ExternalId": DEVOPS_OPERATOR_EXTERNAL_ID},
                    "Null": {"aws:RequestTag/AgentSpaceId": "false"},
                },
            ),
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["sts:TagSession"],
                principals=[iam.ArnPrincipal(evaluator_role.role_arn)],
                conditions={
                    "ForAllValues:StringEquals": {"aws:TagKeys": ["AgentSpaceId"]},
                    "Null": {"aws:RequestTag/AgentSpaceId": "false"},
                },
            ),
        )

        weekly_evaluator = _lambda.Function(
            self, "MspWeeklyEvaluator",
            function_name="msp-weekly-evaluator",
            runtime=_lambda.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=_lambda.Code.from_asset(
                os.path.join(os.path.dirname(__file__), "..", "lambdas", "msp_weekly_evaluator")
            ),
            role=evaluator_role,
            timeout=Duration.minutes(5),
            memory_size=256,
            environment={
                "DEVOPS_OPERATOR_ROLE_ARN": devops_operator_role.role_arn,
                "DEVOPS_OPERATOR_EXTERNAL_ID": DEVOPS_OPERATOR_EXTERNAL_ID,
                "MSP_SECRETS_PREFIX": "msp-credentials",
            },
            description=(
                "Weekly cron that creates a per-customer EVALUATION task in the "
                "DevOps Agent Space to refresh the Ops-Backlog recommendations."
            ),
        )

        events.Rule(
            self, "MspWeeklyEvaluatorRule",
            rule_name="msp-weekly-evaluation",
            description="Weekly DevOps Agent evaluation cadence for every active customer",
            schedule=events.Schedule.expression("cron(0 12 ? * MON *)"),
            targets=[targets.LambdaFunction(weekly_evaluator)],
        )

        self._alarm_bus_arn = alarm_bus.event_bus_arn

        # 4. Cognito User Pool (create before ECS so we can pass IDs to container)
        user_pool = cognito.UserPool(self, "UserPool",
            user_pool_name="msp-assistant-users",
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            password_policy=cognito.PasswordPolicy(
                min_length=8,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True
            ),
            mfa=cognito.Mfa.OPTIONAL,
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY
        )
        
        user_pool_client = user_pool.add_client("WebClient",
            auth_flows=cognito.AuthFlow(
                user_password=True,  # Allow plaintext auth (fallback)
                user_srp=True        # Allow SRP auth (secure, SDK default)
            ),
            generate_secret=False,
            access_token_validity=Duration.hours(1),
            id_token_validity=Duration.hours(1),
            refresh_token_validity=Duration.days(30)
        )
        
        # M2M OAuth: Resource server + client for Gateway→MCP authentication
        resource_server = user_pool.add_resource_server("MCPResourceServer",
            identifier="mcp-server",
            scopes=[cognito.ResourceServerScope(
                scope_name="invoke",
                scope_description="Invoke MCP server tools"
            )]
        )
        
        m2m_client = user_pool.add_client("M2MClient",
            generate_secret=True,
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(client_credentials=True),
                scopes=[cognito.OAuthScope.custom("mcp-server/invoke")]
            ),
            access_token_validity=Duration.hours(1)
        )
        # Ensure resource server exists before M2M client
        m2m_client.node.add_dependency(resource_server)
        
        # Add Cognito domain for OAuth token endpoint
        user_pool_domain = user_pool.add_domain("CognitoDomain",
            cognito_domain=cognito.CognitoDomainOptions(
                domain_prefix=f"msp-assistant-{self.account}"
            )
        )
        
        # 5. ECS Fargate + ALB (AWS Solutions Construct)
        # Note: AlbToFargate creates its own VPC automatically
        # Using public ALB for testing (API Gateway VPC Link requires NLB, not ALB)
        # IMPORTANT: This call must remain IDENTICAL across both deployment stages
        # CloudFormation will skip updating unchanged resources (VPC, ALB, ECS)
        alb_fargate = AlbToFargate(self, "BackendService",
            public_api=True,  # Public ALB (VPC Link only works with NLB)
            vpc_props=ec2.VpcProps(max_azs=2),  # Pin to 2 AZs — prevents subnet CIDR drift on updates
            container_definition_props=ecs.ContainerDefinitionOptions(
                image=ecs.ContainerImage.from_ecr_repository(ecr_repo, "latest"),
                port_mappings=[ecs.PortMapping(container_port=8000)],  # CRITICAL: Match Dockerfile EXPOSE
                # Backend is thin orchestration layer - passes config to Runtime via ECS env vars
                environment={
                    # AWS Configuration
                    "AWS_REGION": self.region,
                    
                    # Cognito Configuration (required by backend)
                    "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                    "COGNITO_CLIENT_ID": user_pool_client.user_pool_client_id,
                    
                    # AgentCore ARNs (Runtime handles observability)
                    "SUPERVISOR_RUNTIME_ARN": agentcore_resources['supervisor_runtime_arn'],
                    "GATEWAY_ARN": agentcore_resources['gateway_arn'],
                    "GATEWAY_URL": agentcore_resources['gateway_url'],
                    "MEMORY_ID": agentcore_resources['memory_id'],
                    
                    # DynamoDB for async chat state
                    "CHAT_REQUESTS_TABLE": chat_table.table_name,
                    # DynamoDB for DevOps Agent Space provisioning jobs
                    "DEVOPS_PROVISIONING_TABLE": provisioning_table.table_name,


                    # Bedrock Configuration (for Runtime agents)
                    "MODEL": os.getenv('MODEL', 'global.anthropic.claude-sonnet-4-20250514-v1:0'),
                    "BEDROCK_KNOWLEDGE_BASE_ID": os.getenv('BEDROCK_KNOWLEDGE_BASE_ID', ''),
                    
                    # Agent Prompts (for Runtime agents) - multi-line strings from config_loader.py
                    "CLOUDWATCH_PROMPT": os.getenv('CLOUDWATCH_PROMPT', 'You are an expert AWS CloudWatch assistant.'),
                    "JIRA_PROMPT": os.getenv('JIRA_PROMPT', 'You are an expert Jira assistant.'),
                    "KNOWLEDGEBASE_PROMPT": os.getenv('KNOWLEDGEBASE_PROMPT', 'You are a fast API Gateway troubleshooting specialist.'),
                    
                    # Jira Configuration (for Runtime agents)
                    "JIRA_URL": os.getenv('JIRA_DOMAIN', ''),
                    "JIRA_DOMAIN": os.getenv('JIRA_DOMAIN', ''),
                    "JIRA_EMAIL": os.getenv('JIRA_EMAIL', ''),
                    "JIRA_API_TOKEN": os.getenv('JIRA_API_TOKEN', ''),
                    "JIRA_PROJECT_KEY": os.getenv('JIRA_PROJECT_KEY', ''),
                    
                    # A2A Specialist Runtime ARNs for direct routing (bypasses Supervisor LLM hop)
                    # Populated by deploy.sh Step 9 via agentcore_resources dict
                    "CLOUDWATCH_A2A_ARN": agentcore_resources.get('cloudwatch_a2a_arn', ''),
                    "SECURITY_A2A_ARN": agentcore_resources.get('security_a2a_arn', ''),
                    "COST_A2A_ARN": agentcore_resources.get('cost_a2a_arn', ''),
                    "ADVISOR_A2A_ARN": agentcore_resources.get('advisor_a2a_arn', ''),
                    "JIRA_A2A_ARN": agentcore_resources.get('jira_a2a_arn', ''),
                    "KNOWLEDGE_A2A_ARN": agentcore_resources.get('knowledge_a2a_arn', ''),
                    "DEVOPS_A2A_ARN": agentcore_resources.get('devops_a2a_arn', ''),

                    # DevOps Agent admin/operator plane role ARNs (plane separation).
                    # The backend provisioner assumes the admin role during onboarding;
                    # the specialist assumes the operator role on every chat request.
                    "DEVOPS_ADMIN_ROLE_ARN": self._devops_admin_role_arn,
                    "DEVOPS_OPERATOR_ROLE_ARN": self._devops_operator_role_arn,
                    "DEVOPS_ADMIN_EXTERNAL_ID": self._devops_admin_external_id,
                    "DEVOPS_OPERATOR_EXTERNAL_ID": self._devops_operator_external_id,
                },
                logging=ecs.LogDrivers.aws_logs(
                    stream_prefix="backend",
                    log_retention=logs.RetentionDays.ONE_WEEK
                )
            ),
            fargate_task_definition_props=ecs.FargateTaskDefinitionProps(
                task_role=task_role,
                cpu=512,  # Task CPU must be >= sum of container CPUs
                memory_limit_mib=1024  # Task memory must be >= sum of container memory
            ),
            fargate_service_props={
                "desired_count": 2,
                # min_healthy_percent=50 allows rolling deploys to take one task down
                # while the replacement starts (no over-provisioning needed).
                # max_healthy_percent=200 allows ECS to start replacement tasks before
                # stopping the old ones, achieving zero-downtime rolling updates.
                "min_healthy_percent": 50,
                "max_healthy_percent": 200,
                # Grace period gives the container time to start and pass health checks
                # before the ALB begins routing traffic and ECS begins evaluating health.
                "health_check_grace_period": Duration.seconds(60)
            },
            listener_props={
                "port": 80,
                "protocol": elbv2.ApplicationProtocol.HTTP
            },
            target_group_props={
                "health_check": elbv2.HealthCheck(
                    path="/health",
                    interval=Duration.seconds(30),
                    timeout=Duration.seconds(10),
                    healthy_threshold_count=2,
                    unhealthy_threshold_count=3
                ),
                "deregistration_delay": Duration.seconds(30)
            }
        )

        # ECS auto-scaling: scale 2→10 tasks on CPU utilization
        scaling = alb_fargate.service.auto_scale_task_count(
            min_capacity=2,
            max_capacity=10,
        )
        scaling.scale_on_cpu_utilization("CpuScaling",
            target_utilization_percent=70,
            # Asymmetric cooldowns: scale out quickly (60s) to absorb traffic spikes,
            # but scale in slowly (300s) to avoid thrashing during bursty workloads.
            scale_in_cooldown=Duration.seconds(300),
            scale_out_cooldown=Duration.seconds(60),
        )

        # 6. API Gateway with Cognito Authorizer
        # CORS: include localhost for dev + CloudFront URL if already known from a prior deployment.
        # On first deploy FRONTEND_URL is empty; deploy.sh step 11 updates Gateway Responses via AWS CLI.
        # On redeployments (e.g. step 9.8) FRONTEND_URL is set from backend/.env so CDK bakes it in
        # directly, preventing every CDK redeploy from resetting ACAO headers back to localhost.
        frontend_url = os.getenv('FRONTEND_URL', '')
        allowed_origins = [
            "http://localhost:5173",  # Vite dev server
            "http://localhost:3000",  # Alternative dev server
        ]
        if frontend_url and frontend_url.startswith('https://') and frontend_url not in allowed_origins:
            allowed_origins.append(frontend_url)
        
        api = apigw.RestApi(self, "BackendAPI",
            rest_api_name="msp-assistant-api",
            description="Sample MSP Ops Automation API with Cognito auth",
            default_cors_preflight_options=apigw.CorsOptions(
                allow_origins=allowed_origins,
                allow_methods=apigw.Cors.ALL_METHODS,
                allow_headers=["Content-Type", "Authorization", "X-Amzn-Trace-Id", "Cache-Control"],
                allow_credentials=True,  # Required for Cognito authentication
                max_age=Duration.seconds(600)
            ),
            deploy_options=apigw.StageOptions(
                stage_name="prod",
                throttling_rate_limit=100,
                throttling_burst_limit=200,
                logging_level=apigw.MethodLoggingLevel.INFO,
                metrics_enabled=True
            )
        )
        
        # Cognito authorizer
        auth = apigw.CognitoUserPoolsAuthorizer(self, "Authorizer",
            cognito_user_pools=[user_pool]
        )
        
        # Integration for REGULAR resources (health endpoint - no proxy parameter)
        health_integration = apigw.Integration(
            type=apigw.IntegrationType.HTTP_PROXY,
            integration_http_method="ANY",
            uri=f"http://{alb_fargate.load_balancer.load_balancer_dns_name}/health",
            options=apigw.IntegrationOptions(
                timeout=Duration.seconds(29)
            )
        )
        
        # Integration for PROXY resources (with proxy path parameter)
        proxy_integration = apigw.Integration(
            type=apigw.IntegrationType.HTTP_PROXY,
            integration_http_method="ANY",
            uri=f"http://{alb_fargate.load_balancer.load_balancer_dns_name}/{{proxy}}",
            options=apigw.IntegrationOptions(
                timeout=Duration.seconds(29),
                request_parameters={
                    "integration.request.path.proxy": "method.request.path.proxy"
                }
            )
        )
        
        # Explicit /health endpoint without authentication (required for ALB health checks)
        health_resource = api.root.add_resource('health')
        health_resource.add_method('GET', health_integration,
            authorization_type=apigw.AuthorizationType.NONE
        )
        
        # Routes - add authenticated methods and unauthenticated OPTIONS separately
        # NOTE: Do NOT add ANY method to root as it would require auth for OPTIONS (preflight)
        # OPTIONS requests never include credentials, so they must not require authentication

        # --- Explicit unauthenticated auth routes ---
        # These must be explicit resources (not caught by {proxy+}) because auth/restore
        # is called on page load WITHOUT a token — it IS the mechanism to obtain tokens.
        # Explicit resources in API GW take precedence over {proxy+} at the same level.
        #
        # IMPORTANT: Adding explicit /api resource "steals" the /api/* prefix from the
        # root {proxy+}. We therefore also add a {proxy+} under /api/v1 with Cognito auth
        # to handle all other /api/v1/* routes (chat, accounts, workflows, etc.).
        alb_dns = alb_fargate.load_balancer.load_balancer_dns_name

        def _fixed_auth_integration(path: str) -> apigw.Integration:
            """Fixed-path integration for auth endpoints (no {proxy} variable)."""
            return apigw.Integration(
                type=apigw.IntegrationType.HTTP_PROXY,
                integration_http_method="POST",
                uri=f"http://{alb_dns}/{path}",
                options=apigw.IntegrationOptions(timeout=Duration.seconds(29))
            )

        api_r  = api.root.add_resource("api")
        v1_r   = api_r.add_resource("v1")
        auth_r = v1_r.add_resource("auth")

        for auth_endpoint in ["restore", "set-refresh", "logout"]:
            auth_sub = auth_r.add_resource(auth_endpoint)
            auth_sub.add_method(
                "POST",
                _fixed_auth_integration(f"api/v1/auth/{auth_endpoint}"),
                authorization_type=apigw.AuthorizationType.NONE,
                method_responses=[apigw.MethodResponse(status_code="200")]
            )

        # --- Authenticated catch-all for /api/v1/* ---
        # Handles chat, accounts, workflows, health-checks etc.
        # URI must include /api/v1/ prefix so the forwarded path is correct.
        v1_proxy_integration = apigw.Integration(
            type=apigw.IntegrationType.HTTP_PROXY,
            integration_http_method="ANY",
            uri=f"http://{alb_dns}/api/v1/{{proxy}}",
            options=apigw.IntegrationOptions(
                timeout=Duration.seconds(29),
                request_parameters={
                    "integration.request.path.proxy": "method.request.path.proxy"
                }
            )
        )

        v1_proxy = v1_r.add_proxy(
            default_integration=v1_proxy_integration,
            # any_method=False: do NOT add an ANY method here.  ANY would apply the
            # Cognito authorizer to OPTIONS preflight requests, which browsers send
            # without credentials — causing every cross-origin call to fail with 401
            # before the real request is attempted.  Individual HTTP methods with auth
            # are added explicitly in the loop below; OPTIONS is left absent (handled
            # by the default CORS preflight options on the RestApi).
            any_method=False
        )

        _method_responses = [
            apigw.MethodResponse(
                status_code="200",
                response_parameters={
                    "method.response.header.Access-Control-Allow-Origin": True,
                    "method.response.header.Access-Control-Allow-Headers": True,
                    "method.response.header.Access-Control-Allow-Methods": True,
                    "method.response.header.Access-Control-Allow-Credentials": True
                }
            )
        ]

        for method in ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"]:
            v1_proxy.add_method(method, v1_proxy_integration,
                authorization_type=apigw.AuthorizationType.COGNITO,
                authorizer=auth,
                request_parameters={"method.request.path.proxy": True},
                method_responses=_method_responses
            )

        # --- Root catch-all proxy (non-/api, non-/health paths) ---
        # Catches any paths that are not /health or /api/v1/*.  In practice this
        # handles legacy or unversioned endpoints.  any_method=False for the same
        # reason as v1_proxy above: keep OPTIONS unauthenticated.
        proxy = api.root.add_proxy(
            default_integration=proxy_integration,
            any_method=False  # Don't use any_method=True as it applies auth to OPTIONS
        )

        # Add authenticated methods to proxy (all except OPTIONS)
        for method in ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"]:
            proxy.add_method(method, proxy_integration,
                authorization_type=apigw.AuthorizationType.COGNITO,
                authorizer=auth,
                request_parameters={
                    "method.request.path.proxy": True
                },
                method_responses=[
                    apigw.MethodResponse(
                        status_code="200",
                        response_parameters={
                            "method.response.header.Access-Control-Allow-Origin": True,
                            "method.response.header.Access-Control-Allow-Headers": True,
                            "method.response.header.Access-Control-Allow-Methods": True,
                            "method.response.header.Access-Control-Allow-Credentials": True
                        }
                    )
                ]
            )
        
        # Add CORS headers to API Gateway error responses
        # This is critical - without these, 401/403 errors won't have CORS headers
        # and browsers will report them as CORS errors instead of auth errors.
        # On first deploy, set to localhost. On redeployments, use the known CloudFront URL
        # (read from FRONTEND_URL env var that deploy.sh writes to backend/.env).
        acao_origin = f"'{frontend_url}'" if frontend_url and frontend_url.startswith('https://') else "'http://localhost:5173'"
        cors_headers = {
            "Access-Control-Allow-Origin": acao_origin,
            "Access-Control-Allow-Headers": "'Content-Type,Authorization,X-Amzn-Trace-Id,Cache-Control'",
            "Access-Control-Allow-Methods": "'OPTIONS,GET,PUT,POST,DELETE,PATCH,HEAD'",
            "Access-Control-Allow-Credentials": "'true'"  # Required for authentication
        }
        
        # 401 Unauthorized responses
        api.add_gateway_response("UnauthorizedResponse",
            type=apigw.ResponseType.UNAUTHORIZED,
            response_headers=cors_headers
        )
        
        # 403 Access Denied responses
        api.add_gateway_response("AccessDeniedResponse",
            type=apigw.ResponseType.ACCESS_DENIED,
            response_headers=cors_headers
        )
        
        # Default 4XX responses (catches other client errors)
        api.add_gateway_response("Default4XXResponse",
            type=apigw.ResponseType.DEFAULT_4_XX,
            response_headers=cors_headers
        )
        
        # Default 5XX responses (catches server errors)
        api.add_gateway_response("Default5XXResponse",
            type=apigw.ResponseType.DEFAULT_5_XX,
            response_headers=cors_headers
        )
        
        # Outputs
        self.api_url = api.url
        self.cognito_config = {
            "user_pool_id": user_pool.user_pool_id,
            "client_id": user_pool_client.user_pool_client_id,
            "region": self.region
        }
        
        CfnOutput(self, "APIURL", value=self.api_url)
        CfnOutput(self, "ALBEndpoint", value=alb_fargate.load_balancer.load_balancer_dns_name)
        CfnOutput(self, "CognitoUserPoolId", value=user_pool.user_pool_id)
        CfnOutput(self, "CognitoWebClientId", value=user_pool_client.user_pool_client_id)
        CfnOutput(self, "CognitoM2MClientId", value=m2m_client.user_pool_client_id)
        CfnOutput(self, "CognitoTokenEndpoint", 
            value=f"https://{user_pool_domain.domain_name}.auth.{self.region}.amazoncognito.com")
        CfnOutput(self, "ECRRepositoryUri", value=ecr_repo.repository_uri)
        CfnOutput(self, "ECSClusterName", value=alb_fargate.service.cluster.cluster_name)
        CfnOutput(self, "ECSServiceName", value=alb_fargate.service.service_name)
        CfnOutput(self, "MspAlarmBusArn", value=self._alarm_bus_arn,
                  description="Target ARN for customer-account EventBridge forwarding rules")
        CfnOutput(self, "ChatRequestsTableName", value=chat_table.table_name)
        CfnOutput(self, "DevOpsProvisioningTableName", value=provisioning_table.table_name)
