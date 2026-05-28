# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import os
import pytest

os.environ.setdefault("COGNITO_USER_POOL_ID", "us-east-1_test")
os.environ.setdefault("COGNITO_CLIENT_ID", "testclientid")
os.environ.setdefault("SUPERVISOR_RUNTIME_ARN", "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test")
os.environ.setdefault("GATEWAY_ARN", "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/test")
os.environ.setdefault("GATEWAY_URL", "https://gateway.test.example.com")
os.environ.setdefault("MEMORY_ID", "test-memory-id")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("JIRA_DOMAIN", "test.atlassian.net")
os.environ.setdefault("JIRA_EMAIL", "test@example.com")
os.environ.setdefault("JIRA_API_TOKEN", "test-token")
os.environ.setdefault("JIRA_PROJECT_KEY", "TEST")
os.environ.setdefault("MODEL", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
os.environ.setdefault("FRONTEND_URL", "http://localhost:5173")
