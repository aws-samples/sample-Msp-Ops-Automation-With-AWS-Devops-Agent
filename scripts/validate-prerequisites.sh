#!/bin/bash
# Validate all prerequisites before deployment

set -e

echo "Checking prerequisites..."

# AWS CLI (must be v2.34.33 or newer — `listingMode` for MCP gateway targets).
# A common pitfall: a Python venv with `awscli` v1 installed shadows the system
# v2 binary on PATH. Detect this and fall back to a known v2 location.
if ! command -v aws &> /dev/null; then
    echo "❌ AWS CLI not found. Install: https://docs.aws.amazon.com/cli/latest/userguide/install-cliv2.html"
    exit 1
fi

AWS_VERSION_RAW=$(aws --version 2>&1 | awk '{print $1}' | cut -d'/' -f2)
AWS_MAJOR=$(echo "$AWS_VERSION_RAW" | cut -d'.' -f1)

# If the active `aws` is v1 (Python package, e.g. shipped via venv), look for a
# v2 binary on the canonical install paths and re-export PATH for this script's
# subprocesses.
if [ "$AWS_MAJOR" = "1" ]; then
    echo "ℹ️  Active aws ($AWS_VERSION_RAW) is v1 — likely from an active venv. Looking for system v2..."
    SYSTEM_AWS=""
    for candidate in /opt/homebrew/bin/aws /usr/local/bin/aws /usr/bin/aws; do
        if [ -x "$candidate" ] && "$candidate" --version 2>&1 | grep -qE "^aws-cli/2\."; then
            SYSTEM_AWS="$candidate"
            break
        fi
    done
    if [ -z "$SYSTEM_AWS" ]; then
        echo "❌ AWS CLI v2 not found. Active 'aws' is v1 ($AWS_VERSION_RAW) — likely a Python package in a venv."
        echo "   Either: deactivate the venv and re-run, or install AWS CLI v2 system-wide."
        echo "   Install: brew install awscli (macOS) or https://awscli.amazonaws.com/AWSCLIV2.pkg"
        exit 1
    fi
    # Hoist the v2 binary's directory ahead of any venv so child processes see v2.
    export PATH="$(dirname "$SYSTEM_AWS"):$PATH"
    AWS_VERSION_RAW=$("$SYSTEM_AWS" --version 2>&1 | awk '{print $1}' | cut -d'/' -f2)
    echo "✓ Using system AWS CLI at $SYSTEM_AWS ($AWS_VERSION_RAW)"
fi

AWS_VERSION="$AWS_VERSION_RAW"
# 2.34.33 is the minimum version that supports `listingMode` for MCP gateway
# targets (used by aws-api-mcp to bypass the 30s cold-start timeout).
REQUIRED_VERSION="2.34.33"

# Simple version comparison (works for X.Y.Z format)
if [ "$(printf '%s\n' "$REQUIRED_VERSION" "$AWS_VERSION" | sort -V | head -n1)" != "$REQUIRED_VERSION" ]; then
    echo "❌ AWS CLI version $AWS_VERSION is too old"
    echo "   AgentCore + MCP listingMode requires AWS CLI v2.34.33 or newer"
    echo "   Update: brew upgrade awscli (macOS)"
    echo "   Or download: https://awscli.amazonaws.com/AWSCLIV2.pkg"
    exit 1
fi

# Verify AgentCore commands available
if ! aws bedrock-agentcore-control help &> /dev/null; then
    echo "❌ AWS CLI doesn't support bedrock-agentcore-control commands"
    echo "   Update to AWS CLI v2.34.33 or newer"
    exit 1
fi

echo "✓ AWS CLI installed (version $AWS_VERSION)"

# AWS credentials
if ! aws sts get-caller-identity &> /dev/null; then
    echo "❌ AWS credentials not configured"
    exit 1
fi
echo "✓ AWS credentials configured"

# Docker
if ! command -v docker &> /dev/null; then
    echo "❌ Docker not found"
    exit 1
fi
echo "✓ Docker installed"

# Node.js
if ! command -v node &> /dev/null; then
    echo "❌ Node.js not found"
    exit 1
fi
echo "✓ Node.js installed"

# Python 3.11
if ! python3 --version | grep -q "3.11"; then
    echo "⚠️  Python 3.11 recommended"
fi
echo "✓ Python installed"

# CDK
if ! command -v cdk &> /dev/null; then
    echo "❌ AWS CDK not found. Install: npm install -g aws-cdk"
    exit 1
fi
echo "✓ AWS CDK installed"

# Bedrock AgentCore toolkit
if ! command -v agentcore &> /dev/null; then
    echo "❌ AgentCore CLI not found. Install: pip install bedrock-agentcore-starter-toolkit"
    exit 1
fi
echo "✓ AgentCore CLI installed"

# Bedrock model access
REGION=${1:-us-east-1}
echo "Checking Bedrock model access..."
if ! aws bedrock list-foundation-models --region $REGION --query "modelSummaries[?modelId=='us.anthropic.claude-3-7-sonnet-20250219-v1:0'].modelId" --output text | grep -q "claude"; then
    echo "⚠️  Claude Sonnet model access required"
    echo "   Enable at: https://console.aws.amazon.com/bedrock/home?region=$REGION#/modelaccess"
fi

echo ""
echo "✓ All prerequisites validated"
