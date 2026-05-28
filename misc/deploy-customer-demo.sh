#!/bin/bash
# Deploy the customer-side demo stack (AIOps Image Service) via CDK.
#
# This is self-contained — run it from anywhere. It deploys a standalone
# CDK stack into the customer account with an S3 bucket, Lambda, API Gateway,
# and CloudWatch alarms that the MSP agent can investigate.
#
# Pre-reqs:
#   - AWS_PROFILE set to a credential with IAM + Lambda + API GW + S3 + SSM
#     permissions in the customer account.
#   - AWS CDK CLI installed (npm install -g aws-cdk)
#   - Python 3.9+ with pip
#
# Usage:
#   AWS_PROFILE=customer-admin ./misc/deploy-customer-demo.sh
#   REGION=us-west-2 AWS_PROFILE=customer-admin ./misc/deploy-customer-demo.sh
#
# Idempotent: re-running updates the stack and re-uploads the image.
set -euo pipefail

export JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION=1

REGION="${REGION:-us-east-1}"
STACK_NAME="MSPAIOpsCustomerDemoStack"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CDK_DIR="${SCRIPT_DIR}/cdk"
IMAGE="${SCRIPT_DIR}/catImage.jpg"

# --- Validation ---

if [ -z "${AWS_PROFILE:-}" ]; then
  echo "ERROR: AWS_PROFILE not set. Export the customer-account profile and rerun." >&2
  echo "  Example: AWS_PROFILE=customer-admin $0" >&2
  exit 1
fi

if ! command -v aws &>/dev/null; then
  echo "ERROR: AWS CLI not found. Install it first." >&2
  exit 1
fi

if ! command -v cdk &>/dev/null; then
  echo "ERROR: AWS CDK CLI not found. Install with: npm install -g aws-cdk" >&2
  exit 1
fi

if ! command -v python3 &>/dev/null; then
  echo "ERROR: python3 not found." >&2
  exit 1
fi

if [ ! -f "$IMAGE" ]; then
  echo "ERROR: catImage.jpg not found at $IMAGE" >&2
  exit 1
fi

if [ ! -d "$CDK_DIR" ]; then
  echo "ERROR: CDK directory not found at $CDK_DIR" >&2
  exit 1
fi

# --- Get account info ---
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text --region "$REGION")
echo "==> Deploying customer demo stack"
echo "    Profile  : $AWS_PROFILE"
echo "    Account  : $ACCOUNT_ID"
echo "    Region   : $REGION"
echo "    Stack    : $STACK_NAME"
echo ""

# --- Install CDK dependencies ---
echo "==> Installing CDK dependencies..."
cd "$CDK_DIR"
pip install -q -r requirements.txt

# --- Bootstrap (required for asset-backed custom resources) ---
echo "==> Bootstrapping CDK..."

# Handle stale states from previous deploys/destroys:
CDK_BUCKET="cdk-hnb659fds-assets-${ACCOUNT_ID}-${REGION}"

# Case 1: CDKToolkit stack exists but its S3 bucket is missing → delete the stack
if aws cloudformation describe-stacks --stack-name CDKToolkit --region "$REGION" >/dev/null 2>&1; then
  if ! aws s3api head-bucket --bucket "$CDK_BUCKET" --region "$REGION" 2>/dev/null; then
    echo "    CDKToolkit stack exists but assets bucket is missing. Recreating..."
    aws cloudformation delete-stack --stack-name CDKToolkit --region "$REGION"
    aws cloudformation wait stack-delete-complete --stack-name CDKToolkit --region "$REGION"
    echo "    Stale CDKToolkit stack removed"
  fi
else
  # Case 2: CDKToolkit stack is gone but orphan bucket still exists → delete the bucket
  if aws s3api head-bucket --bucket "$CDK_BUCKET" --region "$REGION" 2>/dev/null; then
    echo "    Orphan CDK assets bucket found. Deleting..."
    aws s3 rm "s3://$CDK_BUCKET" --recursive --region "$REGION" 2>/dev/null || true
    # Delete versions and markers
    aws s3api list-object-versions --bucket "$CDK_BUCKET" --region "$REGION" \
      --query '{Objects: Versions[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null | \
      python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('Objects') else 1)" 2>/dev/null && \
      aws s3api list-object-versions --bucket "$CDK_BUCKET" --region "$REGION" \
        --query '{Objects: Versions[].{Key:Key,VersionId:VersionId}}' --output json | \
        aws s3api delete-objects --bucket "$CDK_BUCKET" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
    aws s3api list-object-versions --bucket "$CDK_BUCKET" --region "$REGION" \
      --query '{Objects: DeleteMarkers[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null | \
      python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('Objects') else 1)" 2>/dev/null && \
      aws s3api list-object-versions --bucket "$CDK_BUCKET" --region "$REGION" \
        --query '{Objects: DeleteMarkers[].{Key:Key,VersionId:VersionId}}' --output json | \
        aws s3api delete-objects --bucket "$CDK_BUCKET" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
    aws s3api delete-bucket --bucket "$CDK_BUCKET" --region "$REGION" 2>/dev/null && \
      echo "    Orphan bucket deleted" || echo "    Warning: could not delete orphan bucket"
  fi
fi

if ! cdk bootstrap "aws://$ACCOUNT_ID/$REGION"; then
  echo "ERROR: CDK bootstrap failed." >&2
  echo "  Ensure your credentials have permissions to create:" >&2
  echo "  - S3 bucket, ECR repository, IAM roles, SSM parameter" >&2
  exit 1
fi

# --- Deploy ---
echo "==> Deploying $STACK_NAME..."
cdk deploy "$STACK_NAME" \
  --require-approval never \
  --context region="$REGION" \
  --context account="$ACCOUNT_ID"

echo ""
echo "==> Stack deployed. Reading outputs..."

# --- Get outputs ---
BUCKET=$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='S3BucketName'].OutputValue" \
  --output text)

API_ID=$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='ApiGatewayId'].OutputValue" \
  --output text)

API_ENDPOINT=$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='ApiEndpoint'].OutputValue" \
  --output text)

if [ -z "$BUCKET" ] || [ "$BUCKET" = "None" ]; then
  echo "ERROR: Could not read S3BucketName from stack outputs" >&2
  exit 1
fi

# --- Upload image ---
echo "==> Uploading catImage.jpg to s3://$BUCKET/generated_image_1.jpg"
aws s3 cp "$IMAGE" "s3://${BUCKET}/generated_image_1.jpg" \
  --region "$REGION" \
  --content-type image/jpeg

# --- Done ---
echo ""
echo "============================================"
echo "  DEMO READY"
echo "============================================"
echo ""
echo "  Stack      : $STACK_NAME"
echo "  Bucket     : $BUCKET"
echo "  API ID     : $API_ID"
echo "  Endpoint   : $API_ENDPOINT"
echo ""
echo "Test it:"
echo "  curl -sS -o /tmp/cat.jpg -w '%{http_code} %{content_type}\\n' \\"
echo "    $API_ENDPOINT"
echo ""
echo "  # View the image (macOS):"
echo "  open /tmp/cat.jpg"
echo ""
