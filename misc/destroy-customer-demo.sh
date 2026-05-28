#!/bin/bash
# Destroy the customer-side demo stack and all associated resources.
#
# This tears down everything created by deploy-customer-demo.sh:
#   - Empties the S3 bucket (versioned objects + delete markers)
#   - Destroys the CDK stack (Lambda, API Gateway, alarms, SSM parameter)
#   - Cleans up CDK context and synth output
#
# Usage:
#   AWS_PROFILE=customer-admin ./misc/destroy-customer-demo.sh
#   REGION=us-west-2 AWS_PROFILE=customer-admin ./misc/destroy-customer-demo.sh
#
# Pass --force to skip the confirmation prompt.
set -uo pipefail

export JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION=1

REGION="${REGION:-us-east-1}"
STACK_NAME="MSPAIOpsCustomerDemoStack"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CDK_DIR="${SCRIPT_DIR}/cdk"
FORCE=false

while [[ $# -gt 0 ]]; do
  case $1 in
    --force) FORCE=true; shift ;;
    --region) REGION="$2"; shift 2 ;;
    *) echo "Usage: $0 [--force] [--region us-east-1]"; exit 1 ;;
  esac
done

# --- Validation ---

if [ -z "${AWS_PROFILE:-}" ]; then
  echo "ERROR: AWS_PROFILE not set. Export the customer-account profile and rerun." >&2
  exit 1
fi

if ! command -v aws &>/dev/null; then
  echo "ERROR: AWS CLI not found." >&2
  exit 1
fi

if ! command -v cdk &>/dev/null; then
  echo "ERROR: AWS CDK CLI not found." >&2
  exit 1
fi

# --- Confirmation ---

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text --region "$REGION" 2>/dev/null || echo "unknown")

echo "==> Destroying customer demo stack"
echo "    Profile  : $AWS_PROFILE"
echo "    Account  : $ACCOUNT_ID"
echo "    Region   : $REGION"
echo "    Stack    : $STACK_NAME"
echo ""

if [ "$FORCE" != true ]; then
  echo "WARNING: This will permanently delete all demo resources!"
  read -p "Are you sure? (yes/no): " confirm
  if [ "$confirm" != "yes" ]; then
    echo "Cancelled."
    exit 0
  fi
fi

# --- Empty S3 bucket (required before stack deletion for versioned buckets) ---

echo ""
echo "==> Emptying S3 bucket..."

BUCKET=$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='S3BucketName'].OutputValue" \
  --output text 2>/dev/null)

if [ -n "$BUCKET" ] && [ "$BUCKET" != "None" ]; then
  # Delete current objects
  aws s3 rm "s3://$BUCKET" --recursive --region "$REGION" 2>/dev/null || true

  # Delete all object versions
  VERSIONS=$(aws s3api list-object-versions --bucket "$BUCKET" --region "$REGION" \
    --query '{Objects: Versions[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null)
  if [ -n "$VERSIONS" ] && [ "$VERSIONS" != "null" ] && echo "$VERSIONS" | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('Objects') else 1)" 2>/dev/null; then
    echo "    Deleting object versions..."
    echo "$VERSIONS" | aws s3api delete-objects --bucket "$BUCKET" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
  fi

  # Delete all delete markers
  MARKERS=$(aws s3api list-object-versions --bucket "$BUCKET" --region "$REGION" \
    --query '{Objects: DeleteMarkers[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null)
  if [ -n "$MARKERS" ] && [ "$MARKERS" != "null" ] && echo "$MARKERS" | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('Objects') else 1)" 2>/dev/null; then
    echo "    Deleting delete markers..."
    echo "$MARKERS" | aws s3api delete-objects --bucket "$BUCKET" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
  fi

  echo "    Bucket emptied: $BUCKET"
else
  echo "    No bucket found (stack may already be deleted)"
fi

# --- Destroy CDK stack ---

echo ""
echo "==> Destroying CDK stack..."
cd "$CDK_DIR"

JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION=1 cdk destroy "$STACK_NAME" \
  --force \
  --context region="$REGION" \
  --context account="$ACCOUNT_ID" 2>&1

if [ $? -eq 0 ]; then
  echo "    Stack destroyed successfully"
else
  echo "    CDK destroy returned non-zero. Checking stack status..."
  STACK_STATUS=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" \
    --query 'Stacks[0].StackStatus' --output text 2>&1)
  if [[ "$STACK_STATUS" == *"does not exist"* ]]; then
    echo "    Stack already deleted"
  else
    echo "    Stack status: $STACK_STATUS"
    echo "    You may need to manually delete via AWS Console"
  fi
fi

# --- Delete CDKToolkit bootstrap stack ---

echo ""
echo "==> Deleting CDKToolkit bootstrap stack..."

# Fully empty and delete the CDK assets bucket (versioned — must remove versions + delete markers)
CDK_BUCKET="cdk-hnb659fds-assets-${ACCOUNT_ID}-${REGION}"
if aws s3api head-bucket --bucket "$CDK_BUCKET" --region "$REGION" 2>/dev/null; then
  echo "    Emptying CDK assets bucket..."
  aws s3 rm "s3://$CDK_BUCKET" --recursive --region "$REGION" 2>/dev/null || true

  # Delete all object versions
  CDK_VERSIONS=$(aws s3api list-object-versions --bucket "$CDK_BUCKET" --region "$REGION" \
    --query '{Objects: Versions[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null)
  if [ -n "$CDK_VERSIONS" ] && [ "$CDK_VERSIONS" != "null" ] && echo "$CDK_VERSIONS" | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('Objects') else 1)" 2>/dev/null; then
    echo "$CDK_VERSIONS" | aws s3api delete-objects --bucket "$CDK_BUCKET" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
  fi

  # Delete all delete markers
  CDK_MARKERS=$(aws s3api list-object-versions --bucket "$CDK_BUCKET" --region "$REGION" \
    --query '{Objects: DeleteMarkers[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null)
  if [ -n "$CDK_MARKERS" ] && [ "$CDK_MARKERS" != "null" ] && echo "$CDK_MARKERS" | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('Objects') else 1)" 2>/dev/null; then
    echo "$CDK_MARKERS" | aws s3api delete-objects --bucket "$CDK_BUCKET" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
  fi

  # Delete the bucket itself
  aws s3api delete-bucket --bucket "$CDK_BUCKET" --region "$REGION" 2>/dev/null && \
    echo "    CDK assets bucket deleted" || \
    echo "    CDK assets bucket deletion failed (may need manual cleanup)"
else
  echo "    CDK assets bucket not found"
fi

# Also delete ECR repo created by bootstrap
CDK_ECR="cdk-hnb659fds-container-assets-${ACCOUNT_ID}-${REGION}"
if aws ecr describe-repositories --repository-names "$CDK_ECR" --region "$REGION" >/dev/null 2>&1; then
  aws ecr delete-repository --repository-name "$CDK_ECR" --force --region "$REGION" >/dev/null 2>&1 && \
    echo "    CDK ECR repository deleted" || true
fi

# Delete the CDKToolkit CloudFormation stack
if aws cloudformation describe-stacks --stack-name CDKToolkit --region "$REGION" >/dev/null 2>&1; then
  aws cloudformation delete-stack --stack-name CDKToolkit --region "$REGION" 2>/dev/null
  echo "    Waiting for CDKToolkit deletion..."
  aws cloudformation wait stack-delete-complete --stack-name CDKToolkit --region "$REGION" 2>/dev/null && \
    echo "    CDKToolkit stack deleted" || \
    echo "    CDKToolkit deletion may still be in progress"
else
  echo "    CDKToolkit stack not found (already deleted)"
fi

# --- Clean up local CDK artifacts ---

echo ""
echo "==> Cleaning up local artifacts..."

if [ -d "$CDK_DIR/cdk.out" ]; then
  rm -rf "$CDK_DIR/cdk.out"
  echo "    Removed cdk.out/"
fi

if [ -f "$CDK_DIR/cdk.context.json" ]; then
  rm -f "$CDK_DIR/cdk.context.json"
  echo "    Removed cdk.context.json"
fi

# Remove Python cache
find "$CDK_DIR" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
echo "    Removed __pycache__/"

# --- Done ---

echo ""
echo "============================================"
echo "  DEMO TEARDOWN COMPLETE"
echo "============================================"
echo ""
echo "All customer demo resources have been removed."
echo "  (CDKToolkit bootstrap stack also cleaned up)"
echo ""
