import textwrap
from constructs import Construct
from aws_cdk import (
    Stack,
    RemovalPolicy,
    Duration,
    CfnOutput,
    aws_s3 as s3,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_apigateway as apigw,
    aws_cloudwatch as cw,
    aws_ssm as ssm,
)


class CustomerDemoStack(Stack):

    def __init__(self, scope: Construct, id: str, **kwargs):
        super().__init__(scope, id, **kwargs)

        # --- S3 Bucket (versioned, encrypted, public-access-blocked) ---
        bucket = s3.Bucket(
            self, "AIOpsImageBucket",
            versioned=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        # --- SSM Parameter for bucket name ---
        ssm.StringParameter(
            self, "BucketNameParameter",
            parameter_name=f"/{self.stack_name}/bucket-name",
            string_value=bucket.bucket_name,
            description="S3 Bucket name for AIOps Integration Test",
        )

        # --- Image Service Lambda ---
        image_lambda_role = iam.Role(
            self, "ImageLambdaRole",
            role_name=f"{self.stack_name}-lambda-role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "CloudWatchLambdaApplicationSignalsExecutionRolePolicy"
                ),
            ],
        )
        image_lambda_role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogGroup"],
            resources=[f"arn:aws:logs:{self.region}:{self.account}:*"],
        ))
        image_lambda_role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogStream", "logs:PutLogEvents"],
            resources=["*"],
        ))
        image_lambda_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:GetObject", "s3:ListBucket"],
            resources=[bucket.bucket_arn, f"{bucket.bucket_arn}/*"],
        ))
        image_lambda_role.add_to_policy(iam.PolicyStatement(
            actions=["xray:PutTraceSegments", "xray:PutTelemetryRecords"],
            resources=["*"],
        ))
        image_lambda_role.add_to_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter/{self.stack_name}/bucket-name"],
        ))

        image_lambda = _lambda.Function(
            self, "ImageLambda",
            function_name=f"{self.stack_name}-aiops-lambda",
            runtime=_lambda.Runtime.PYTHON_3_13,
            handler="index.lambda_handler",
            role=image_lambda_role,
            timeout=Duration.seconds(60),
            memory_size=128,
            tracing=_lambda.Tracing.ACTIVE,
            environment={
                "BUCKET_NAME_PARAMETER": f"/{self.stack_name}/bucket-name",
            },
            code=_lambda.Code.from_inline(textwrap.dedent("""\
                import boto3
                import random
                import base64
                import os
                import json

                def get_bucket_name():
                    ssm = boto3.client('ssm')
                    parameter_name = os.environ['BUCKET_NAME_PARAMETER']
                    response = ssm.get_parameter(Name=parameter_name)
                    return response['Parameter']['Value']

                def lambda_handler(event, context):
                    try:
                        s3 = boto3.client('s3')
                        bucket_name = get_bucket_name()
                        print(f"Using bucket: {bucket_name}")
                        response = s3.list_objects_v2(Bucket=bucket_name)
                        if 'Contents' not in response:
                            return {
                                'statusCode': 404,
                                'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                                'body': '{"message": "No images found"}'
                            }
                        image_files = [obj for obj in response['Contents']
                                      if obj['Key'].lower().endswith(('.jpg', '.jpeg'))]
                        if not image_files:
                            return {
                                'statusCode': 404,
                                'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                                'body': '{"message": "No JPG/JPEG images found"}'
                            }
                        random_image = random.choice(image_files)
                        print(f"Selected image: {random_image['Key']}")
                        image = s3.get_object(Bucket=bucket_name, Key=random_image['Key'])
                        image_data = image['Body'].read()
                        return {
                            'statusCode': 200,
                            'headers': {'Content-Type': 'image/jpeg'},
                            'body': base64.b64encode(image_data).decode('utf-8'),
                            'isBase64Encoded': True
                        }
                    except Exception as e:
                        print(f"Error: {str(e)}")
                        return {
                            'statusCode': 500,
                            'headers': {'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*'},
                            'body': json.dumps({"message": "Internal Server Error"})
                        }
            """)),
        )

        # --- API Gateway ---
        api = apigw.RestApi(
            self, "AIOpsApi",
            rest_api_name=f"{self.stack_name}-api",
            description="API for random image service",
            endpoint_types=[apigw.EndpointType.REGIONAL],
            binary_media_types=["image/jpeg", "*/*"],
            cloud_watch_role=True,
            deploy_options=apigw.StageOptions(
                stage_name="prod",
                description="Production Stage",
                tracing_enabled=True,
                metrics_enabled=True,
                data_trace_enabled=True,
                logging_level=apigw.MethodLoggingLevel.INFO,
            ),
        )

        # Gateway responses for 401/403
        api.add_gateway_response("Response401",
            type=apigw.ResponseType.UNAUTHORIZED,
            status_code="401",
            templates={"application/json": '{"message": "Unauthorized"}'},
        )
        api.add_gateway_response("Response403",
            type=apigw.ResponseType.ACCESS_DENIED,
            status_code="403",
            templates={"application/json": '{"message": "Access Denied"}'},
        )

        # /random resource
        random_resource = api.root.add_resource("random")

        # GET /random → Lambda proxy
        random_resource.add_method(
            "GET",
            apigw.LambdaIntegration(image_lambda, proxy=True),
            authorization_type=apigw.AuthorizationType.NONE,
        )

        # OPTIONS /random (CORS preflight)
        random_resource.add_cors_preflight(
            allow_origins=["*"],
            allow_methods=["GET", "OPTIONS"],
            allow_headers=["Content-Type", "X-Amz-Date", "Authorization", "X-Api-Key", "X-Amz-Security-Token"],
        )

        # --- CloudWatch Alarm: 4XX errors (fires when deny policy blocks requests) ---
        api_4xx_alarm = cw.Alarm(
            self, "Api4XXAlarm",
            alarm_name=f"{self.stack_name}-api-deny-policy-alarm",
            alarm_description="Alarm when API Gateway deny policy blocks requests (4XX errors)",
            metric=cw.Metric(
                namespace="AWS/ApiGateway",
                metric_name="4XXError",
                dimensions_map={
                    "ApiName": f"{self.stack_name}-api",
                    "Stage": "prod",
                },
                statistic="Sum",
                period=Duration.seconds(60),
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        )

        # --- Outputs ---
        CfnOutput(self, "S3BucketName", value=bucket.bucket_name,
                  description="Name of the created S3 bucket")
        CfnOutput(self, "LambdaFunctionName", value=image_lambda.function_name,
                  description="Name of the created Lambda function")
        CfnOutput(self, "ApiGateway4XXAlarmName", value=api_4xx_alarm.alarm_name,
                  description="Name of the API Gateway 4XX Error Alarm")
        CfnOutput(self, "ApiGatewayId", value=api.rest_api_id,
                  description="API Gateway REST API ID")
        CfnOutput(self, "ApiEndpoint",
                  value=f"https://{api.rest_api_id}.execute-api.{self.region}.amazonaws.com/prod/random",
                  description="API Gateway Endpoint URL")
