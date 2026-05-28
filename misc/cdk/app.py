#!/usr/bin/env python3
"""
Customer Demo CDK App — AIOps Integration Test (Image Service)

Deploys a standalone demo stack into the customer account. This is
independent from the main MSP infrastructure in infrastructure/cdk/.

Usage:
  cd misc/cdk
  pip install -r requirements.txt
  cdk deploy --require-approval never
"""
import aws_cdk as cdk
from stacks.customer_demo_stack import CustomerDemoStack

app = cdk.App()

env = cdk.Environment(
    account=app.node.try_get_context("account"),
    region=app.node.try_get_context("region") or "us-east-1",
)

stack = CustomerDemoStack(
    app, "MSPAIOpsCustomerDemoStack",
    env=env,
    description="Customer-side demo: S3 image service + API Gateway + CloudWatch alarms (uksb-46vn169nzb)(tag:customer-demo)",
)

cdk.Tags.of(stack).add("Project", "MSP-AIOps-CustomerDemo")
cdk.Tags.of(stack).add("ManagedBy", "CDK")

app.synth()
