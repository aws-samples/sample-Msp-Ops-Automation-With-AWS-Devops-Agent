#!/bin/bash
set -uo pipefail

# Sample MSP Ops Automation with AWS DevOps Agent — AgentCore Cleanup Script
# Usage: ./destroy.sh [--region us-east-1] [--force] [--keep-bootstrap]

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

REGION="us-east-1"
FORCE=false
KEEP_BOOTSTRAP=false

while [[ $# -gt 0 ]]; do
  case $1 in
    --region) REGION="$2"; shift 2 ;;
    --force) FORCE=true; shift ;;
    --keep-bootstrap) KEEP_BOOTSTRAP=true; shift ;;
    *) echo "Usage: ./destroy.sh [--region us-east-1] [--force] [--keep-bootstrap]"; exit 1 ;;
  esac
done

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
CFN_EXEC_ROLE="cdk-hnb659fds-cfn-exec-role-${ACCOUNT_ID}-${REGION}"

echo -e "${RED}╔════════════════════════════════════════════╗${NC}"
echo -e "${RED}║  MSP Ops Automation → Full Teardown        ║${NC}"
echo -e "${RED}╚════════════════════════════════════════════╝${NC}"
echo ""
echo "Region: $REGION | Account: $ACCOUNT_ID"
echo ""

if [ "$FORCE" != true ]; then
  echo -e "${YELLOW}⚠️  WARNING: This will delete ALL deployed resources!${NC}"
  read -p "Are you sure? (yes/no): " confirm
  [ "$confirm" != "yes" ] && echo "Cancelled." && exit 0
fi

# ─── Helpers ──────────────────────────────────────────────────────────────────

log()  { echo -e "${GREEN}✓${NC} $1"; }
warn() { echo -e "${YELLOW}⚠️  $1${NC}"; }
step() { echo -e "\n${YELLOW}[$1] $2${NC}"; }

# Filter AWS CLI "None" output so for-loops iterate zero times on empty results
filter_none() { grep -v '^None$' || true; }

delete_versioned_bucket() {
  local bucket=$1
  aws s3api head-bucket --bucket "$bucket" --region "$REGION" 2>/dev/null || return 0
  echo "  Emptying $bucket..."
  
  # Delete current objects (non-versioned) in batch
  aws s3 rm "s3://$bucket" --recursive --region "$REGION" 2>/dev/null || true
  
  # Delete all versions in batch (up to 1000 per call)
  local versions=$(aws s3api list-object-versions --bucket "$bucket" --region "$REGION" \
    --query '{Objects: Versions[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null)
  if [ -n "$versions" ] && [ "$versions" != "null" ] && echo "$versions" | jq -e '.Objects | length > 0' >/dev/null 2>&1; then
    echo "    Deleting $(echo "$versions" | jq '.Objects | length') object versions..."
    echo "$versions" | aws s3api delete-objects --bucket "$bucket" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
  fi
  
  # Delete all delete markers in batch (up to 1000 per call)
  local markers=$(aws s3api list-object-versions --bucket "$bucket" --region "$REGION" \
    --query '{Objects: DeleteMarkers[].{Key:Key,VersionId:VersionId}}' --output json 2>/dev/null)
  if [ -n "$markers" ] && [ "$markers" != "null" ] && echo "$markers" | jq -e '.Objects | length > 0' >/dev/null 2>&1; then
    echo "    Deleting $(echo "$markers" | jq '.Objects | length') delete markers..."
    echo "$markers" | aws s3api delete-objects --bucket "$bucket" --region "$REGION" --delete file:///dev/stdin >/dev/null 2>&1 || true
  fi
  
  aws s3api delete-bucket --bucket "$bucket" --region "$REGION" 2>/dev/null && log "Deleted bucket: $bucket" || warn "Bucket $bucket may already be deleted"
}

delete_iam_role() {
  # Returns 0 on successful deletion (or role already absent), 1 when the role
  # could not be deleted. Verbose: every failure path emits a warn so the
  # operator sees what's actually wrong instead of a silent skip.
  local role=$1
  local role_json
  role_json=$(aws iam get-role --role-name "$role" 2>/dev/null) || return 0

  # Service-linked roles (path /aws-service-role/...) cannot be deleted with
  # delete-role; they require delete-service-linked-role which is async.
  local role_path
  role_path=$(echo "$role_json" | jq -r '.Role.Path // "/"')
  if [[ "$role_path" == /aws-service-role/* ]]; then
    local task_id
    task_id=$(aws iam delete-service-linked-role --role-name "$role" \
      --query 'DeletionTaskId' --output text 2>/dev/null)
    if [ -z "$task_id" ] || [ "$task_id" = "None" ]; then
      warn "Failed to start service-linked-role deletion: $role"
      return 1
    fi
    log "Deleted service-linked role: $role (task=$task_id)"
    return 0
  fi

  # Strip permissions boundary first — delete-role fails silently when one
  # is set and you lack iam:DeleteRolePermissionsBoundary on the boundary.
  if echo "$role_json" | jq -e '.Role.PermissionsBoundary' >/dev/null 2>&1; then
    aws iam delete-role-permissions-boundary --role-name "$role" 2>/dev/null \
      || warn "Could not strip permissions boundary on $role"
  fi

  for arn in $(aws iam list-attached-role-policies --role-name "$role" \
      --query 'AttachedPolicies[].PolicyArn' --output text 2>/dev/null | filter_none); do
    aws iam detach-role-policy --role-name "$role" --policy-arn "$arn" 2>/dev/null \
      || warn "Failed to detach $arn from $role"
  done
  for p in $(aws iam list-role-policies --role-name "$role" \
      --query 'PolicyNames[]' --output text 2>/dev/null | filter_none); do
    aws iam delete-role-policy --role-name "$role" --policy-name "$p" 2>/dev/null \
      || warn "Failed to delete inline policy $p on $role"
  done
  for ip in $(aws iam list-instance-profiles-for-role --role-name "$role" \
      --query 'InstanceProfiles[].InstanceProfileName' --output text 2>/dev/null | filter_none); do
    aws iam remove-role-from-instance-profile --instance-profile-name "$ip" --role-name "$role" 2>/dev/null \
      || warn "Failed to remove $role from instance profile $ip"
  done

  # IAM is eventually consistent; without this brief sleep, delete-role often
  # fails with DeleteConflict immediately after the last detach completes.
  sleep 3

  local err rc
  err=$(aws iam delete-role --role-name "$role" 2>&1 >/dev/null)
  rc=$?
  if [ "$rc" -eq 0 ]; then
    log "Deleted role: $role"
    return 0
  fi

  # Surface the underlying reason and the role's current attachments so the
  # operator can see exactly what is still pinning the role.
  warn "Failed to delete role $role: ${err##*: }"
  local still_attached still_inline
  still_attached=$(aws iam list-attached-role-policies --role-name "$role" \
    --query 'AttachedPolicies[].PolicyArn' --output text 2>/dev/null | filter_none)
  still_inline=$(aws iam list-role-policies --role-name "$role" \
    --query 'PolicyNames[]' --output text 2>/dev/null | filter_none)
  [ -n "$still_attached" ] && echo "    still-attached: $still_attached"
  [ -n "$still_inline" ] && echo "    still-inline:   $still_inline"
  return 1
}

delete_vpc() {
  local vpc_id=$1
  aws ec2 describe-vpcs --vpc-ids "$vpc_id" --region "$REGION" >/dev/null 2>&1 || return 0
  echo "  Tearing down VPC $vpc_id..."
  local nat_ids=$(aws ec2 describe-nat-gateways --region "$REGION" \
    --filter "Name=vpc-id,Values=$vpc_id" "Name=state,Values=available,pending" \
    --query 'NatGateways[].NatGatewayId' --output text | filter_none)
  for nat in $nat_ids; do
    aws ec2 delete-nat-gateway --nat-gateway-id "$nat" --region "$REGION" >/dev/null 2>&1
    echo "    Deleting NAT $nat..."
  done
  if [ -n "$nat_ids" ]; then
    echo "    Waiting for NAT gateways (up to 90s)..."
    local elapsed=0
    while [ $elapsed -lt 90 ]; do
      local remaining=$(aws ec2 describe-nat-gateways --region "$REGION" \
        --filter "Name=vpc-id,Values=$vpc_id" "Name=state,Values=available,pending,deleting" \
        --query 'NatGateways[].NatGatewayId' --output text | filter_none)
      [ -z "$remaining" ] && break
      sleep 10; elapsed=$((elapsed + 10))
    done
  fi
  for ep in $(aws ec2 describe-vpc-endpoints --region "$REGION" --filters "Name=vpc-id,Values=$vpc_id" \
    --query 'VpcEndpoints[].VpcEndpointId' --output text | filter_none); do
    aws ec2 delete-vpc-endpoints --vpc-endpoint-ids "$ep" --region "$REGION" >/dev/null 2>&1
  done
  for fl in $(aws ec2 describe-flow-logs --region "$REGION" --filter "Name=resource-id,Values=$vpc_id" \
    --query 'FlowLogs[].FlowLogId' --output text | filter_none); do
    aws ec2 delete-flow-logs --flow-log-ids "$fl" --region "$REGION" >/dev/null 2>&1
  done
  for sg in $(aws ec2 describe-security-groups --region "$REGION" --filters "Name=vpc-id,Values=$vpc_id" \
    --query 'SecurityGroups[?GroupName!=`default`].GroupId' --output text | filter_none); do
    for rule in $(aws ec2 describe-security-group-rules --region "$REGION" --filters "Name=group-id,Values=$sg" \
      --query 'SecurityGroupRules[?!IsEgress].SecurityGroupRuleId' --output text | filter_none); do
      aws ec2 revoke-security-group-ingress --group-id "$sg" --security-group-rule-ids "$rule" --region "$REGION" >/dev/null 2>&1
    done
    for rule in $(aws ec2 describe-security-group-rules --region "$REGION" --filters "Name=group-id,Values=$sg" \
      --query 'SecurityGroupRules[?IsEgress].SecurityGroupRuleId' --output text | filter_none); do
      aws ec2 revoke-security-group-egress --group-id "$sg" --security-group-rule-ids "$rule" --region "$REGION" >/dev/null 2>&1
    done
  done
  for sg in $(aws ec2 describe-security-groups --region "$REGION" --filters "Name=vpc-id,Values=$vpc_id" \
    --query 'SecurityGroups[?GroupName!=`default`].GroupId' --output text | filter_none); do
    aws ec2 delete-security-group --group-id "$sg" --region "$REGION" 2>/dev/null
  done
  for eni in $(aws ec2 describe-network-interfaces --region "$REGION" --filters "Name=vpc-id,Values=$vpc_id" \
    --query 'NetworkInterfaces[].NetworkInterfaceId' --output text | filter_none); do
    aws ec2 delete-network-interface --network-interface-id "$eni" --region "$REGION" 2>/dev/null
  done
  for s in $(aws ec2 describe-subnets --region "$REGION" --filters "Name=vpc-id,Values=$vpc_id" \
    --query 'Subnets[].SubnetId' --output text | filter_none); do
    aws ec2 delete-subnet --subnet-id "$s" --region "$REGION" 2>/dev/null
  done
  for rt in $(aws ec2 describe-route-tables --region "$REGION" --filters "Name=vpc-id,Values=$vpc_id" \
    --query 'RouteTables[?Associations[0].Main!=`true`].RouteTableId' --output text | filter_none); do
    for assoc in $(aws ec2 describe-route-tables --region "$REGION" --route-table-ids "$rt" \
      --query 'RouteTables[0].Associations[?!Main].RouteTableAssociationId' --output text | filter_none); do
      aws ec2 disassociate-route-table --association-id "$assoc" --region "$REGION" 2>/dev/null
    done
    aws ec2 delete-route-table --route-table-id "$rt" --region "$REGION" 2>/dev/null
  done
  for igw in $(aws ec2 describe-internet-gateways --region "$REGION" \
    --filters "Name=attachment.vpc-id,Values=$vpc_id" --query 'InternetGateways[].InternetGatewayId' --output text | filter_none); do
    aws ec2 detach-internet-gateway --internet-gateway-id "$igw" --vpc-id "$vpc_id" --region "$REGION" 2>/dev/null
    aws ec2 delete-internet-gateway --internet-gateway-id "$igw" --region "$REGION" 2>/dev/null
  done
  for eip in $(aws ec2 describe-addresses --region "$REGION" \
    --filters "Name=tag:aws:cloudformation:stack-name,Values=MSPAssistant*" \
    --query 'Addresses[].AllocationId' --output text | filter_none); do
    aws ec2 release-address --allocation-id "$eip" --region "$REGION" 2>/dev/null
  done
  aws ec2 delete-vpc --vpc-id "$vpc_id" --region "$REGION" 2>/dev/null && log "Deleted VPC $vpc_id" || warn "VPC $vpc_id may need manual cleanup"
}

delete_cfn_stack() {
  local stack=$1
  local status=$(aws cloudformation describe-stacks --stack-name "$stack" --region "$REGION" \
    --query 'Stacks[0].StackStatus' --output text 2>&1) || return 0
  echo "  $stack ($status)"
  if ! aws cloudformation delete-stack --stack-name "$stack" --region "$REGION" 2>/dev/null; then
    warn "$stack delete failed (likely missing exec role)"
    return 1
  fi
  local elapsed=0
  while [ $elapsed -lt 120 ]; do
    sleep 10; elapsed=$((elapsed + 10))
    status=$(aws cloudformation describe-stacks --stack-name "$stack" --region "$REGION" \
      --query 'Stacks[0].StackStatus' --output text 2>&1) || { log "$stack deleted"; return 0; }
    [[ "$status" == *"does not exist"* ]] && { log "$stack deleted"; return 0; }
    [ "$status" = "DELETE_FAILED" ] && break
  done
  if [ "$status" = "DELETE_FAILED" ]; then
    local retain=$(aws cloudformation list-stack-resources --stack-name "$stack" --region "$REGION" \
      --query 'StackResourceSummaries[?ResourceStatus!=`DELETE_COMPLETE`].LogicalResourceId' --output text 2>/dev/null | filter_none)
    if [ -n "$retain" ]; then
      aws cloudformation delete-stack --stack-name "$stack" --region "$REGION" --retain-resources $retain 2>/dev/null
      sleep 15
      aws cloudformation describe-stacks --stack-name "$stack" --region "$REGION" >/dev/null 2>&1 || { log "$stack deleted (with retain)"; return 0; }
    fi
    warn "$stack may still exist in DELETE_FAILED state"
  fi
}

delete_secrets_by_prefix() {
  local prefix=$1
  echo "  Deleting secrets with prefix: $prefix"
  local secrets=$(aws secretsmanager list-secrets --region "$REGION" \
    --filters Key=name,Values="${prefix}" \
    --query 'SecretList[].Name' --output text 2>/dev/null | filter_none)
  [ -z "$secrets" ] && echo "    No secrets found" && return 0
  for secret in $secrets; do
    aws secretsmanager delete-secret --secret-id "$secret" --force-delete-without-recovery \
      --region "$REGION" >/dev/null 2>&1 && log "Deleted secret: $secret" || warn "Failed: $secret"
  done
}

delete_cloudwatch_resource_policy() {
  local policy_name=$1
  echo "  Deleting CloudWatch resource policy: $policy_name"
  aws logs delete-resource-policy --policy-name "$policy_name" --region "$REGION" >/dev/null 2>&1 && \
    log "Deleted policy: $policy_name" || echo "    Policy may not exist"
}

delete_dynamodb_table() {
  local table_name=$1
  echo "  Deleting DynamoDB table: $table_name"
  aws dynamodb describe-table --table-name "$table_name" --region "$REGION" >/dev/null 2>&1 || return 0
  aws dynamodb delete-table --table-name "$table_name" --region "$REGION" >/dev/null 2>&1 && \
    log "Deleted table: $table_name" || warn "Failed: $table_name"
}

delete_orphan_cf_distribution() {
  # Disable + delete a CloudFront distribution. CloudFront requires a
  # disable → wait-for-Deployed → delete sequence; we time-bound the wait
  # so a stuck distribution doesn't hang destroy.sh forever.
  #
  # We also forcibly clear the Logging block before disabling: when a
  # FrontendStack rolls back, the logging S3 bucket is deleted but the
  # distribution still references it, and CloudFront then rejects EVERY
  # update-distribution call with InvalidArgument until the dangling
  # logging reference is removed. This is the most common reason an
  # orphan ResponseHeadersPolicy is left stranded.
  local dist_id=$1
  local err
  local cfg_file new_cfg_file
  cfg_file=$(mktemp); new_cfg_file=$(mktemp)
  if ! aws cloudfront get-distribution-config --id "$dist_id" >"$cfg_file" 2>/dev/null; then
    warn "Could not fetch config for distribution $dist_id"
    rm -f "$cfg_file" "$new_cfg_file"
    return 1
  fi
  local etag enabled
  etag=$(jq -r '.ETag' "$cfg_file")
  enabled=$(jq -r '.DistributionConfig.Enabled' "$cfg_file")
  if [ "$enabled" = "true" ]; then
    # Disable + clear logging in a single mutation. A standalone-disabled
    # distribution that still points at a deleted log bucket is unusable,
    # so we always reset Logging here (idempotent if already disabled).
    jq '.DistributionConfig.Enabled = false
        | .DistributionConfig.Logging = {Enabled:false, IncludeCookies:false, Bucket:"", Prefix:""}
        | .DistributionConfig' "$cfg_file" > "$new_cfg_file"
    err=$(aws cloudfront update-distribution --id "$dist_id" --if-match "$etag" \
        --distribution-config "file://$new_cfg_file" 2>&1 >/dev/null)
    if [ $? -ne 0 ]; then
      warn "Disable failed for distribution $dist_id: ${err##*: }"
      rm -f "$cfg_file" "$new_cfg_file"
      return 1
    fi
    echo "    Disabled distribution $dist_id, waiting for Deployed (up to 15 min)..."
    local elapsed=0
    while [ $elapsed -lt 900 ]; do
      local status
      status=$(aws cloudfront get-distribution --id "$dist_id" \
        --query 'Distribution.Status' --output text 2>/dev/null)
      [ "$status" = "Deployed" ] && break
      sleep 30; elapsed=$((elapsed + 30))
    done
  fi
  rm -f "$cfg_file" "$new_cfg_file"
  etag=$(aws cloudfront get-distribution-config --id "$dist_id" \
    --query 'ETag' --output text 2>/dev/null)
  err=$(aws cloudfront delete-distribution --id "$dist_id" --if-match "$etag" 2>&1 >/dev/null)
  if [ $? -eq 0 ]; then
    log "Deleted distribution: $dist_id"
    return 0
  fi
  warn "Failed to delete distribution $dist_id: ${err##*: }"
  return 1
}

delete_orphan_response_headers_policies() {
  # CloudFront ResponseHeadersPolicy names are unique per account, globally.
  # CDK auto-generates names like `MSPAssistantFrontendStack-SecurityHeadersV*-...`.
  # If a previous FrontendStack rollback orphaned one, the next deploy fails with
  # `Another response headers policy with the same name already exists` (409).
  # CloudFront is a global service, so this runs region-agnostic.
  echo "  Scanning for orphan CloudFront response headers policies..."
  local policies
  policies=$(aws cloudfront list-response-headers-policies --type custom --max-items 100 \
    --output json 2>/dev/null \
    | jq -r '(.ResponseHeadersPolicyList.Items // [])[]
             | select((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Name // "") | startswith("MSPAssistant")
                      or ((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Comment // "") | startswith("MSP Assistant CSP Policy")))
             | .ResponseHeadersPolicy.Id' 2>/dev/null)
  [ -z "$policies" ] && echo "    No orphan policies found" && return 0
  for policy_id in $policies; do
    local in_use
    in_use=$(aws cloudfront list-distributions \
      --query "DistributionList.Items[?DefaultCacheBehavior.ResponseHeadersPolicyId=='$policy_id' || CacheBehaviors.Items[?ResponseHeadersPolicyId=='$policy_id']].Id" \
      --output text 2>/dev/null | filter_none)
    if [ -n "$in_use" ]; then
      # Try to detach by deleting the holder distribution(s) — but only when
      # they're MSPAssistant-tagged (Origin domain or Aliases reference an
      # MSP bucket / domain). Foreign distributions are skipped untouched.
      local handled=0
      for dist_id in $in_use; do
        local origins aliases
        origins=$(aws cloudfront get-distribution-config --id "$dist_id" \
          --query 'DistributionConfig.Origins.Items[].DomainName' --output text 2>/dev/null)
        aliases=$(aws cloudfront get-distribution-config --id "$dist_id" \
          --query 'DistributionConfig.Aliases.Items[]' --output text 2>/dev/null)
        if echo "$origins $aliases" | grep -qiE 'mspassistant|msp-assistant'; then
          echo "    Distribution $dist_id is MSP-orphan, disabling + deleting before policy cleanup"
          delete_orphan_cf_distribution "$dist_id" || true
          handled=1
        else
          warn "Policy $policy_id attached to foreign distribution $dist_id — leaving both alone"
        fi
      done
      [ "$handled" -eq 0 ] && continue
    fi
    local etag
    etag=$(aws cloudfront get-response-headers-policy --id "$policy_id" --query 'ETag' --output text 2>/dev/null)
    [ -z "$etag" ] && continue
    aws cloudfront delete-response-headers-policy --id "$policy_id" --if-match "$etag" 2>/dev/null && \
      log "Deleted response headers policy: $policy_id" || \
      warn "Failed to delete response headers policy: $policy_id"
  done
}

cleanup_local_files() {
  echo "  Cleaning up local files..."
  [ -f "frontend/.env" ] && rm -f "frontend/.env" && log "Deleted frontend/.env"
  [ -f "infrastructure/cdk/outputs.json" ] && rm -f "infrastructure/cdk/outputs.json" && log "Deleted outputs.json"
  [ -f "/tmp/jira-openapi.json" ] && rm -f "/tmp/jira-openapi.json" && log "Deleted /tmp/jira-openapi.json"
  for runtime_dir in agents/runtime agents/runtime_*; do
    [ -f "$runtime_dir/env_config.txt" ] && rm -f "$runtime_dir/env_config.txt" && log "Deleted $runtime_dir/env_config.txt"
  done
}

# ─── Step 1: Delete AgentCore resources ───────────────────────────────────────

step "1/9" "Deleting AgentCore resources..."

for gw_id in $(aws bedrock-agentcore-control list-gateways --region "$REGION" \
  --query 'items[].gatewayId' --output text 2>/dev/null | filter_none); do
  echo "  Deleting gateway $gw_id targets..."
  for target_id in $(aws bedrock-agentcore-control list-gateway-targets \
    --gateway-identifier "$gw_id" --region "$REGION" --query 'items[].targetId' --output text 2>/dev/null | filter_none); do
    if ! aws bedrock-agentcore-control delete-gateway-target \
      --gateway-identifier "$gw_id" --target-id "$target_id" --region "$REGION" 2>&1; then
      warn "Failed to delete gateway target: $target_id"
    fi
  done
  
  # Wait for ALL targets to fully delete (critical for runtime deletion)
  echo "  Waiting for targets to delete (up to 120s)..."
  elapsed=0
  while [ $elapsed -lt 120 ]; do
    remaining=$(aws bedrock-agentcore-control list-gateway-targets \
      --gateway-identifier "$gw_id" --region "$REGION" \
      --query 'items[].targetId' --output text 2>/dev/null | filter_none | wc -w | tr -d ' ')
    [ "$remaining" -eq 0 ] && break
    sleep 10; elapsed=$((elapsed + 10))
  done
  
  if [ "$remaining" -ne 0 ]; then
    warn "Gateway targets still exist after 120s, proceeding anyway"
  else
    log "All gateway targets deleted"
  fi
  
  # Delete gateway
  if ! aws bedrock-agentcore-control delete-gateway --gateway-identifier "$gw_id" --region "$REGION" 2>&1; then
    warn "Failed to delete gateway: $gw_id"
  else
    log "Gateway deletion initiated: $gw_id"
  fi
  
  # Wait for gateway to fully delete (critical for runtime deletion)
  echo "  Waiting for gateway to delete (up to 120s)..."
  elapsed=0
  while [ $elapsed -lt 120 ]; do
    gw_status=$(aws bedrock-agentcore-control get-gateway --gateway-identifier "$gw_id" --region "$REGION" \
      --query 'status' --output text 2>&1)
    if [[ "$gw_status" == *"ResourceNotFoundException"* ]] || [[ "$gw_status" == *"does not exist"* ]]; then
      log "Gateway fully deleted: $gw_id"
      break
    fi
    sleep 10; elapsed=$((elapsed + 10))
  done
  
  if [ $elapsed -ge 120 ]; then
    warn "Gateway may still exist after 120s: $gw_id"
  fi
done

for cred_name in $(aws bedrock-agentcore-control list-api-key-credential-providers --region "$REGION" \
  --query 'credentialProviders[].name' --output text 2>/dev/null | filter_none); do
  if ! aws bedrock-agentcore-control delete-api-key-credential-provider --name "$cred_name" --region "$REGION" 2>&1; then
    warn "Failed to delete API key: $cred_name"
  else
    log "Deleted API key: $cred_name"
  fi
done

# Delete Cedar Policy Engine (policies must be deleted before engine)
for engine_id in $(aws bedrock-agentcore-control list-policy-engines --region "$REGION" \
  --query "policyEngines[?name=='msp-policy-engine'].policyEngineId" --output text 2>/dev/null | filter_none); do
  for policy_id in $(aws bedrock-agentcore-control list-policies \
    --policy-engine-id "$engine_id" --region "$REGION" \
    --query "policies[].policyId" --output text 2>/dev/null | filter_none); do
    aws bedrock-agentcore-control delete-policy \
      --policy-engine-id "$engine_id" --policy-id "$policy_id" --region "$REGION" 2>/dev/null && \
      log "Deleted Cedar policy: $policy_id" || warn "Failed to delete Cedar policy: $policy_id"
  done
  aws bedrock-agentcore-control delete-policy-engine \
    --policy-engine-id "$engine_id" --region "$REGION" 2>/dev/null && \
    log "Deleted Cedar policy engine: $engine_id" || warn "Failed to delete Cedar policy engine: $engine_id"
done

# Delete Bedrock Guardrail
for guardrail_id in $(aws bedrock list-guardrails --region "$REGION" \
  --query "guardrails[?name=='msp-ops-topic-guardrail'].id" --output text 2>/dev/null | filter_none); do
  aws bedrock delete-guardrail --guardrail-identifier "$guardrail_id" --region "$REGION" 2>/dev/null && \
    log "Deleted guardrail: $guardrail_id" || warn "Failed to delete guardrail: $guardrail_id"
done

for cred_name in $(aws bedrock-agentcore-control list-oauth2-credential-providers --region "$REGION" \
  --query 'credentialProviders[].name' --output text 2>/dev/null | filter_none); do
  if ! aws bedrock-agentcore-control delete-oauth2-credential-provider --name "$cred_name" --region "$REGION" 2>&1; then
    warn "Failed to delete OAuth2: $cred_name"
  else
    log "Deleted OAuth2: $cred_name"
  fi
done

for mem_id in $(aws bedrock-agentcore-control list-memories --region "$REGION" \
  --query 'memories[].id' --output text 2>/dev/null | filter_none); do
  if ! aws bedrock-agentcore-control delete-memory --memory-id "$mem_id" --region "$REGION" 2>&1; then
    warn "Failed to delete memory: $mem_id"
  fi
done
log "Deleted all memories"

# First attempt: Delete all runtimes
echo "  Deleting runtimes (first attempt)..."
FAILED_RUNTIMES=""
for rt_id in $(aws bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
  --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null | filter_none); do
  DELETE_OUTPUT=$(aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$rt_id" --region "$REGION" 2>&1)
  if [ $? -ne 0 ]; then
    warn "Failed to delete runtime: $rt_id"
    echo "    Error: $DELETE_OUTPUT"
    FAILED_RUNTIMES="$FAILED_RUNTIMES $rt_id"
  else
    log "Deleted runtime $rt_id"
  fi
done

# Wait for successful deletions to propagate
echo "  Waiting for runtime deletions (up to 120s)..."
RT_WAIT=0
while [ $RT_WAIT -lt 120 ]; do
  RT_REMAINING=$(aws bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
    --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null | filter_none | wc -w | tr -d ' ')
  [ "$RT_REMAINING" -eq 0 ] && break
  sleep 10; RT_WAIT=$((RT_WAIT + 10))
done

# Retry failed runtimes if any remain
if [ "$RT_REMAINING" -gt 0 ]; then
  echo ""
  echo "  $RT_REMAINING runtimes still exist, retrying with extended wait..."
  echo "  (Gateway dependencies may need more time to fully clear)"
  
  # Additional wait for gateway dependencies to clear
  sleep 30
  
  # Retry deletion for remaining runtimes
  for rt_id in $(aws bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
    --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null | filter_none); do
    echo "  Retrying runtime: $rt_id"
    DELETE_OUTPUT=$(aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$rt_id" --region "$REGION" 2>&1)
    if [ $? -ne 0 ]; then
      warn "Retry failed for runtime: $rt_id"
      echo "    Error: $DELETE_OUTPUT"
    else
      log "Successfully deleted runtime on retry: $rt_id"
    fi
  done
  
  # Final wait after retry
  echo "  Waiting for retry deletions (up to 120s)..."
  RT_WAIT=0
  while [ $RT_WAIT -lt 120 ]; do
    RT_REMAINING=$(aws bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
      --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null | filter_none | wc -w | tr -d ' ')
    [ "$RT_REMAINING" -eq 0 ] && break
    sleep 10; RT_WAIT=$((RT_WAIT + 10))
  done
  
  if [ "$RT_REMAINING" -gt 0 ]; then
    warn "$RT_REMAINING runtimes still exist after retry"
    echo "  Remaining runtime IDs:"
    aws bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
      --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null | filter_none | tr '\t' '\n' | sed 's/^/    /'
  else
    log "All runtimes successfully deleted after retry"
  fi
fi

# ─── Step 2: Delete ECS ───────────────────────────────────────────────────────

step "2/9" "Deleting ECS resources..."

for cluster_arn in $(aws ecs list-clusters --region "$REGION" \
  --query 'clusterArns[?contains(@, `MSP`) || contains(@, `Backend`)]' --output text | filter_none); do
  for svc_arn in $(aws ecs list-services --cluster "$cluster_arn" --region "$REGION" \
    --query 'serviceArns[]' --output text 2>/dev/null | filter_none); do
    aws ecs update-service --cluster "$cluster_arn" --service "$svc_arn" --desired-count 0 --region "$REGION" >/dev/null 2>&1 || true
    aws ecs delete-service --cluster "$cluster_arn" --service "$svc_arn" --force --region "$REGION" >/dev/null 2>&1 || true
  done
  aws ecs delete-cluster --cluster "$cluster_arn" --region "$REGION" >/dev/null 2>&1 || true
  log "Deleted ECS cluster"
done

echo "  Waiting for ECS tasks to drain (30s)..."
sleep 30

# ─── Step 3: Delete ALB, Target Groups, API Gateway ──────────────────────────

step "3/9" "Deleting ALB, Target Groups, API Gateway..."

for alb_arn in $(aws elbv2 describe-load-balancers --region "$REGION" \
  --query 'LoadBalancers[?contains(LoadBalancerName, `MSP`) || contains(LoadBalancerName, `Backe`)].LoadBalancerArn' --output text | filter_none); do
  for listener in $(aws elbv2 describe-listeners --load-balancer-arn "$alb_arn" --region "$REGION" \
    --query 'Listeners[].ListenerArn' --output text 2>/dev/null | filter_none); do
    aws elbv2 delete-listener --listener-arn "$listener" --region "$REGION" 2>/dev/null
  done
  aws elbv2 delete-load-balancer --load-balancer-arn "$alb_arn" --region "$REGION" 2>/dev/null
  log "Deleted ALB"
done

for tg in $(aws elbv2 describe-target-groups --region "$REGION" \
  --query 'TargetGroups[?contains(TargetGroupName, `MSP`) || contains(TargetGroupName, `Backe`)].TargetGroupArn' --output text | filter_none); do
  aws elbv2 delete-target-group --target-group-arn "$tg" --region "$REGION" 2>/dev/null
done

for api_id in $(aws apigateway get-rest-apis --region "$REGION" \
  --query 'items[?contains(name, `msp`) || contains(name, `MSP`) || contains(name, `Backend`)].id' --output text | filter_none); do
  aws apigateway delete-rest-api --rest-api-id "$api_id" --region "$REGION" 2>/dev/null
  log "Deleted API Gateway $api_id"
done

echo "  Waiting for ALB to drain (45s)..."
sleep 45

# ─── Step 4: Delete S3 buckets ───────────────────────────────────────────────

step "4/9" "Deleting S3 buckets..."

for bucket in $(aws s3 ls | awk '{print $3}' | grep -iE 'mspassistant|msp-assistant|bedrock-agentcore-codebuild-sources-'"$ACCOUNT_ID"'-'"$REGION"''); do
  delete_versioned_bucket "$bucket"
done

# ─── Step 5: Delete ECR, Lambda, CloudWatch, Cognito, DynamoDB ───────────────

step "5/9" "Deleting ECR, Lambda, CloudWatch, Cognito, DynamoDB..."

for repo in $(aws ecr describe-repositories --region "$REGION" \
  --query 'repositories[?contains(repositoryName, `msp`)].repositoryName' --output text 2>/dev/null | filter_none); do
  aws ecr delete-repository --repository-name "$repo" --force --region "$REGION" >/dev/null 2>&1 && log "Deleted ECR: $repo"
done

for fn in $(aws lambda list-functions --region "$REGION" \
  --query 'Functions[?contains(FunctionName, `MSPAssistant`)].FunctionName' --output text | filter_none); do
  aws lambda delete-function --function-name "$fn" --region "$REGION" 2>/dev/null
  log "Deleted Lambda $fn"
done

for lg in $(aws logs describe-log-groups --region "$REGION" \
  --query 'logGroups[?contains(logGroupName, `MSP`) || contains(logGroupName, `msp`) || contains(logGroupName, `bedrock-agentcore`)].logGroupName' --output text | filter_none); do
  aws logs delete-log-group --log-group-name "$lg" --region "$REGION" 2>/dev/null
done
log "Deleted CloudWatch Log Groups"

for policy_name in $(aws logs describe-resource-policies --region "$REGION" \
  --query 'resourcePolicies[?contains(policyName, `TransactionSearch`)].policyName' --output text 2>/dev/null | filter_none); do
  delete_cloudwatch_resource_policy "$policy_name"
done

for pool_id in $(aws cognito-idp list-user-pools --max-results 60 --region "$REGION" \
  --query 'UserPools[?contains(Name, `msp`)].Id' --output text | filter_none); do
  domain=$(aws cognito-idp describe-user-pool --user-pool-id "$pool_id" --region "$REGION" \
    --query 'UserPool.Domain' --output text 2>/dev/null | filter_none)
  [ -n "$domain" ] && aws cognito-idp delete-user-pool-domain --user-pool-id "$pool_id" --domain "$domain" --region "$REGION" 2>/dev/null
  aws cognito-idp delete-user-pool --user-pool-id "$pool_id" --region "$REGION" 2>/dev/null
  log "Deleted Cognito pool $pool_id"
done

for table in $(aws dynamodb list-tables --region "$REGION" \
  --query 'TableNames[?contains(@, `msp-assistant`)]' --output text 2>/dev/null | filter_none); do
  delete_dynamodb_table "$table"
done

# ─── Step 5.4: Delete DevOps Agent Spaces (per-customer) ─────────────────────
# Runs BEFORE secret deletion (5.5) because delete_agent_space() needs the
# msp-credentials/{account_name} secret to assume into the customer account
# and clean up the customer-side MSPDevOpsAgentSource-{msp_account_id} role.
# The function is idempotent and tolerates missing resources (e.g., legacy
# accounts that were onboarded before the DevOps provisioner existed).

step "5.4/9" "Deleting DevOps Agent Spaces (per-customer)..."

if [ -d backend ]; then
  for secret in $(aws secretsmanager list-secrets --region "$REGION" \
      --filters Key=name,Values=msp-credentials/ \
      --query 'SecretList[].Name' --output text 2>/dev/null | filter_none); do
    account_name="${secret#msp-credentials/}"
    [ -z "$account_name" ] && continue
    echo "  Cleaning DevOps resources for $account_name..."
    (cd backend && AWS_REGION="$REGION" python -c "
from app.services.devops_agent_space_provisioner import delete_agent_space
ok, err = delete_agent_space('$account_name')
print(f'    ok={ok} err={err}')
" 2>&1) || warn "DevOps cleanup for $account_name failed (continuing)"
  done
else
  warn "backend/ not present — skipping per-customer DevOps cleanup"
fi

# ─── Step 5.5: Delete Secrets ─────────────────────────────────────────────────

step "5.5/9" "Deleting Secrets Manager secrets..."
delete_secrets_by_prefix "msp-credentials/"

# ─── Step 6: Delete VPC ──────────────────────────────────────────────────────

step "6/9" "Deleting VPC..."

for vpc_id in $(aws ec2 describe-vpcs --region "$REGION" \
  --filters "Name=tag:aws:cloudformation:stack-name,Values=MSPAssistant*" \
  --query 'Vpcs[].VpcId' --output text | filter_none); do
  delete_vpc "$vpc_id"
done

# ─── Step 7: Delete CloudFormation stacks ─────────────────────────────────────

step "7/9" "Deleting CloudFormation stacks..."

if ! aws iam get-role --role-name "$CFN_EXEC_ROLE" >/dev/null 2>&1; then
  warn "CFN exec role missing — recreating..."
  aws iam create-role --role-name "$CFN_EXEC_ROLE" \
    --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"cloudformation.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null 2>&1
  aws iam attach-role-policy --role-name "$CFN_EXEC_ROLE" \
    --policy-arn arn:aws:iam::aws:policy/AdministratorAccess 2>/dev/null
  echo "  Waiting 15s for IAM propagation..."
  sleep 15
  log "CFN exec role recreated"
fi

# Discover and delete stacks in dependency order (Frontend → Backend → AgentCore → CDKToolkit).
# Status filter MUST cover failed-create / rolled-back states. A FrontendStack that
# fell into ROLLBACK_COMPLETE after a CDK create failure (e.g. orphaned
# ResponseHeadersPolicy 409) is otherwise invisible here, leaving the next deploy
# to collide with the same stale resource.
ALL_STACKS=$(aws cloudformation list-stacks --region "$REGION" \
  --stack-status-filter \
    CREATE_COMPLETE UPDATE_COMPLETE \
    UPDATE_ROLLBACK_COMPLETE UPDATE_ROLLBACK_FAILED \
    ROLLBACK_COMPLETE ROLLBACK_FAILED \
    CREATE_FAILED DELETE_FAILED \
  --query 'StackSummaries[?contains(StackName, `MSPAssistant`)].StackName' --output text | filter_none)

# Delete Frontend first (imports from Backend)
for stack in $ALL_STACKS; do
  case $stack in
    *Frontend*) 
      delete_cfn_stack "$stack"
      # Wait for Frontend to fully delete before proceeding
      echo "  Waiting for Frontend stack deletion to complete..."
      WAIT_COUNT=0
      while [ $WAIT_COUNT -lt 60 ]; do
        STACK_STATUS=$(aws cloudformation describe-stacks --stack-name "$stack" --region "$REGION" \
          --query 'Stacks[0].StackStatus' --output text 2>&1)
        [[ "$STACK_STATUS" == *"does not exist"* ]] && break
        sleep 10; WAIT_COUNT=$((WAIT_COUNT + 10))
      done
      ;;
  esac
done

# Delete Backend second
for stack in $ALL_STACKS; do
  case $stack in
    *Backend*) delete_cfn_stack "$stack" ;;
  esac
done

# Delete AgentCore third
for stack in $ALL_STACKS; do
  case $stack in
    *AgentCore*) delete_cfn_stack "$stack" ;;
  esac
done

# Delete CDKToolkit last (after MSP stacks, before IAM cleanup)
if [ "$KEEP_BOOTSTRAP" = false ]; then
  delete_cfn_stack "CDKToolkit"
  # Wait for CDKToolkit to delete its resources (S3, ECR, IAM roles)
  echo "  Waiting for CDKToolkit deletion to complete..."
  WAIT_COUNT=0
  while [ $WAIT_COUNT -lt 60 ]; do
    STACK_STATUS=$(aws cloudformation describe-stacks --stack-name "CDKToolkit" --region "$REGION" \
      --query 'Stacks[0].StackStatus' --output text 2>&1)
    [[ "$STACK_STATUS" == *"does not exist"* ]] && break
    sleep 10; WAIT_COUNT=$((WAIT_COUNT + 10))
  done
else
  echo "  Skipping CDKToolkit (--keep-bootstrap)"
fi

# ─── Step 8: Delete IAM roles (cleanup any orphaned roles) ───────────────────

step "8/9" "Deleting IAM roles..."

# Pre-flight: detach roles from anything still pinning them. When a CFN stack
# delete fails partway, ECS task definitions and Lambda functions can still
# hold a role reference long after the stack is gone, causing every subsequent
# delete-role to fail with DeleteConflict. Cheap to run unconditionally.
echo "  Pre-flight: deregistering MSP ECS task definitions..."
for td_arn in $(aws ecs list-task-definitions --region "$REGION" \
    --status ACTIVE --query 'taskDefinitionArns[]' --output text 2>/dev/null | filter_none); do
  td_json=$(aws ecs describe-task-definition --task-definition "$td_arn" --region "$REGION" \
    --query 'taskDefinition' --output json 2>/dev/null)
  if echo "$td_json" | jq -e '
        ((.taskRoleArn // "") | test("role/MSPAssistant"))
        or ((.executionRoleArn // "") | test("role/MSPAssistant"))' >/dev/null 2>&1; then
    aws ecs deregister-task-definition --task-definition "$td_arn" --region "$REGION" >/dev/null 2>&1 \
      && log "Deregistered task definition: $(basename "$td_arn")" \
      || warn "Failed to deregister task definition: $td_arn"
  fi
done

echo "  Pre-flight: deleting any lingering Lambdas pinned to MSPAssistant roles..."
for fn in $(aws lambda list-functions --region "$REGION" \
    --query 'Functions[?contains(Role, `:role/MSPAssistant`)].FunctionName' --output text 2>/dev/null | filter_none); do
  aws lambda delete-function --function-name "$fn" --region "$REGION" 2>/dev/null \
    && log "Deleted lingering Lambda: $fn" \
    || warn "Failed to delete Lambda: $fn"
done

for role in $(aws iam list-roles --query 'Roles[?contains(RoleName, `MSPAssistant`)].RoleName' --output text | filter_none); do
  delete_iam_role "$role"
done

for role in $(aws iam list-roles --query 'Roles[?contains(RoleName, `msp-gateway`)].RoleName' --output text | filter_none); do
  delete_iam_role "$role"
done

# Delete any per-customer DevOps Agent service roles left behind by an
# incomplete offboarding. Pattern: DevOpsAgentRole-{account_name} (created by
# backend/app/services/devops_agent_space_provisioner.py).
for role in $(aws iam list-roles --query 'Roles[?starts_with(RoleName, `DevOpsAgentRole-`)].RoleName' --output text | filter_none); do
  delete_iam_role "$role"
done

# Delete per-customer cross-account onboarding roles left behind when an
# operator ran the customer-side CLI snippets (frontend AddAccountModal.tsx)
# but never offboarded the customer cleanly. Pattern: MSP-{customer}-Role and
# MSP-{customer}-Role-AlarmForwarder (operator-created, not stack-managed).
# Excluded: MSPAssistant* (handled above) and MSPDevOpsAgentSource* (customer-
# side roles, in different accounts).
for role in $(aws iam list-roles \
    --query 'Roles[?starts_with(RoleName, `MSP-`) && (ends_with(RoleName, `-Role`) || ends_with(RoleName, `-Role-AlarmForwarder`)) && !starts_with(RoleName, `MSPAssistant`) && !starts_with(RoleName, `MSPDevOpsAgentSource`)].RoleName' \
    --output text | filter_none); do
  delete_iam_role "$role"
done

# Delete orphan IAM roles from the MSPAIOpsCustomerDemoStack (misc/cdk). These
# survive `cdk destroy` because the API Gateway account-level CloudWatch role
# registration holds them after the stack is gone.
for role in $(aws iam list-roles \
    --query 'Roles[?starts_with(RoleName, `MSPAIOpsCustomerDemoStack-`)].RoleName' \
    --output text | filter_none); do
  delete_iam_role "$role"
done

# Best-effort: delete any leftover DevOps Agent Spaces in this region.
# Uses boto3 because `devops-agent` is not yet a registered AWS CLI v2
# service (the model ships only via boto3 ≥ 1.42.96). Step 5.4 above is
# the primary cleanup path — this is a safety net for Spaces whose
# msp-credentials secret was already deleted out-of-band.
python - <<EOF || warn "DevOps Agent Space sweep failed (continuing)"
import boto3
from botocore.exceptions import ClientError, BotoCoreError
try:
    c = boto3.client("devops-agent", region_name="$REGION")
    paginator = c.get_paginator("list_agent_spaces") if c.can_paginate("list_agent_spaces") else None
    spaces = []
    if paginator:
        for page in paginator.paginate():
            spaces.extend(page.get("agentSpaces", []))
    else:
        token = None
        while True:
            kw = {"maxResults": 50}
            if token:
                kw["nextToken"] = token
            resp = c.list_agent_spaces(**kw)
            spaces.extend(resp.get("agentSpaces", []))
            token = resp.get("nextToken")
            if not token:
                break
    for s in spaces:
        if not (s.get("name") or "").startswith("msp-"):
            continue
        sid = s.get("agentSpaceId")
        try:
            c.delete_agent_space(agentSpaceId=sid)
            print(f"  \u2713 Deleted Agent Space: {sid} ({s.get('name')})")
        except ClientError as e:
            print(f"  \u26a0\ufe0f  Could not delete Agent Space {sid}: {e}")
except (ClientError, BotoCoreError) as e:
    print(f"  \u26a0\ufe0f  devops-agent client unavailable: {e}")
EOF

# Delete IAM roles auto-created by `agentcore deploy` for each runtime.
# Pattern: AmazonBedrockAgentCoreSDKRuntime-{region}-{hex8}. One per runtime
# (supervisor + 4 MCP servers + 5 specialists), region-scoped.
for role in $(aws iam list-roles \
  --query "Roles[?starts_with(RoleName, \`AmazonBedrockAgentCoreSDKRuntime-${REGION}-\`)].RoleName" \
  --output text | filter_none); do
  delete_iam_role "$role"
done

# Delete CodeBuild projects auto-created by `agentcore deploy` for container builds.
# Pattern: bedrock-agentcore-{runtime-name}-builder.
for project in $(aws codebuild list-projects --region "$REGION" \
  --query 'projects[?starts_with(@, `bedrock-agentcore-`)]' --output text 2>/dev/null | filter_none); do
  aws codebuild delete-project --name "$project" --region "$REGION" >/dev/null 2>&1 && \
    log "Deleted CodeBuild project: $project" || warn "Failed: $project"
done

# Clean up any remaining CDK roles (should be none if CDKToolkit deleted successfully)
for role in $(aws iam list-roles --query 'Roles[?contains(RoleName, `cdk-hnb659fds`)].RoleName' --output text | filter_none); do
  delete_iam_role "$role"
done

# ─── Step 9: Final cleanup ───────────────────────────────────────────────────

step "9/9" "Final cleanup..."

# Delete orphan CloudFront ResponseHeadersPolicy left behind by FrontendStack
# rollback failures. Runs after CFN stacks are deleted so the distribution is
# already gone and the policy is unattached.
delete_orphan_response_headers_policies

# Clean up CDK assets bucket and ECR repo if they still exist (fallback)
for bucket in $(aws s3 ls | awk '{print $3}' | grep -E "cdk-hnb659fds-assets-${ACCOUNT_ID}-${REGION}"); do
  delete_versioned_bucket "$bucket"
done

for repo in $(aws ecr describe-repositories --region "$REGION" \
  --query 'repositories[?contains(repositoryName, `cdk-hnb659fds-container-assets`)].repositoryName' --output text 2>/dev/null | filter_none); do
  aws ecr delete-repository --repository-name "$repo" --force --region "$REGION" >/dev/null 2>&1 && log "Deleted CDK ECR: $repo"
done

cleanup_local_files

# ─── Step 9.5: Retry orphan sweeps ───────────────────────────────────────────
# IAM and CloudFront are eventually consistent. After all the deletes above,
# a second pass picks up roles whose pinning resource just finished deleting
# and ResponseHeadersPolicies whose distribution just finished disabling.
# Bounded retries — costs nothing on a clean run.
step "9.5/9" "Retry orphan sweeps..."
for attempt in 1 2 3; do
  remaining_roles=$(aws iam list-roles --query \
    'Roles[?contains(RoleName, `MSPAssistant`) || contains(RoleName, `msp-gateway`) || starts_with(RoleName, `DevOpsAgentRole-`) || contains(RoleName, `cdk-hnb659fds`)].RoleName' \
    --output text 2>/dev/null | filter_none)
  remaining_policies=$(aws cloudfront list-response-headers-policies --type custom --max-items 100 \
    --output json 2>/dev/null \
    | jq -r '(.ResponseHeadersPolicyList.Items // [])[]
             | select((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Name // "") | startswith("MSPAssistant")
                      or ((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Comment // "") | startswith("MSP Assistant CSP Policy")))
             | .ResponseHeadersPolicy.Id' 2>/dev/null)
  if [ -z "$remaining_roles" ] && [ -z "$remaining_policies" ]; then
    log "Orphan sweep clean on attempt $attempt"
    break
  fi
  echo "  Attempt $attempt: roles=[${remaining_roles:-none}] policies=[${remaining_policies:-none}]"
  for role in $remaining_roles; do delete_iam_role "$role"; done
  [ -n "$remaining_policies" ] && delete_orphan_response_headers_policies
  sleep 5
done

# ─── Verification ────────────────────────────────────────────────────────────

echo ""
echo -e "${YELLOW}=== Verification ===${NC}"

CLEAN=true
check() {
  local label=$1 result=$2
  if [ -z "$result" ]; then
    echo -e "  ${GREEN}✓${NC} $label: None"
  else
    echo -e "  ${RED}✗${NC} $label: $result"
    CLEAN=false
  fi
}

check "CloudFormation" "$(aws cloudformation list-stacks --region "$REGION" \
  --stack-status-filter \
    CREATE_COMPLETE UPDATE_COMPLETE \
    UPDATE_ROLLBACK_COMPLETE UPDATE_ROLLBACK_FAILED \
    ROLLBACK_COMPLETE ROLLBACK_FAILED \
    CREATE_FAILED DELETE_FAILED \
  --query 'StackSummaries[?contains(StackName, `MSP`) || contains(StackName, `CDKToolkit`)].StackName' --output text 2>/dev/null)"

check "S3 Buckets" "$(aws s3 ls 2>/dev/null | grep -iE 'msp|cdk-hnb659fds|bedrock-agentcore' || true)"

check "IAM Roles" "$(aws iam list-roles \
  --query 'Roles[?contains(RoleName, `MSP`) || contains(RoleName, `cdk-hnb659fds`) || contains(RoleName, `msp-gateway`)].RoleName' --output text 2>/dev/null)"

check "CloudFront ResponseHeadersPolicy" "$(aws cloudfront list-response-headers-policies --type custom --max-items 100 \
  --output json 2>/dev/null \
  | jq -r '(.ResponseHeadersPolicyList.Items // [])[]
           | select((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Name // "") | startswith("MSPAssistant")
                    or ((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Comment // "") | startswith("MSP Assistant CSP Policy")))
           | .ResponseHeadersPolicy.Id' 2>/dev/null | tr '\n' ' ')"

check "Log Groups" "$(aws logs describe-log-groups --region "$REGION" \
  --query 'logGroups[?contains(logGroupName, `MSP`) || contains(logGroupName, `msp`)].logGroupName' --output text 2>/dev/null)"

check "ECR" "$(aws ecr describe-repositories --region "$REGION" \
  --query 'repositories[?contains(repositoryName, `msp`)].repositoryName' --output text 2>/dev/null)"

check "ECS" "$(aws ecs list-clusters --region "$REGION" \
  --query 'clusterArns[?contains(@, `MSP`) || contains(@, `Backend`)]' --output text 2>/dev/null)"

check "AgentCore Gateways" "$(aws bedrock-agentcore-control list-gateways --region "$REGION" \
  --query 'items[].gatewayId' --output text 2>/dev/null)"

check "AgentCore Memories" "$(aws bedrock-agentcore-control list-memories --region "$REGION" \
  --query 'memories[].id' --output text 2>/dev/null)"

check "AgentCore Runtimes" "$(aws bedrock-agentcore-control list-agent-runtimes --region "$REGION" \
  --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null)"

check "DevOps Agent Spaces" "$(python -c "
import boto3
try:
    c = boto3.client('devops-agent', region_name='$REGION')
    out = []
    token = None
    while True:
        kw = {'maxResults': 50}
        if token:
            kw['nextToken'] = token
        r = c.list_agent_spaces(**kw)
        out.extend(s.get('agentSpaceId') for s in r.get('agentSpaces', []) if (s.get('name') or '').startswith('msp-'))
        token = r.get('nextToken')
        if not token:
            break
    print(' '.join(filter(None, out)))
except Exception:
    pass
" 2>/dev/null)"

check "DevOps Service Roles" "$(aws iam list-roles \
  --query 'Roles[?starts_with(RoleName, `DevOpsAgentRole-`) || starts_with(RoleName, `MSPDevOpsAgentSource-`)].RoleName' --output text 2>/dev/null)"

check "Customer Onboarding Roles" "$(aws iam list-roles \
  --query 'Roles[?starts_with(RoleName, `MSP-`) && (ends_with(RoleName, `-Role`) || ends_with(RoleName, `-Role-AlarmForwarder`)) && !starts_with(RoleName, `MSPAssistant`) && !starts_with(RoleName, `MSPDevOpsAgentSource`)].RoleName' --output text 2>/dev/null)"

check "MSPAIOps Demo Stack Orphan Roles" "$(aws iam list-roles \
  --query 'Roles[?starts_with(RoleName, `MSPAIOpsCustomerDemoStack-`)].RoleName' --output text 2>/dev/null)"

check "AgentCore API Key Creds" "$(aws bedrock-agentcore-control list-api-key-credential-providers --region "$REGION" \
  --query 'credentialProviders[].name' --output text 2>/dev/null)"

check "Cedar Policy Engines" "$(aws bedrock-agentcore-control list-policy-engines --region "$REGION" \
  --query "policyEngines[?name=='msp-policy-engine'].policyEngineId" --output text 2>/dev/null)"

check "Bedrock Guardrails" "$(aws bedrock list-guardrails --region "$REGION" \
  --query "guardrails[?name=='msp-ops-topic-guardrail'].id" --output text 2>/dev/null)"

check "AgentCore OAuth2 Creds" "$(aws bedrock-agentcore-control list-oauth2-credential-providers --region "$REGION" \
  --query 'credentialProviders[].name' --output text 2>/dev/null)"

check "Secrets Manager" "$(aws secretsmanager list-secrets --region "$REGION" \
  --filters Key=name,Values=msp-credentials/ \
  --query 'SecretList[].Name' --output text 2>/dev/null)"

check "DynamoDB Tables" "$(aws dynamodb list-tables --region "$REGION" \
  --query 'TableNames[?contains(@, `msp-assistant`)]' --output text 2>/dev/null)"

check "CloudWatch Policies" "$(aws logs describe-resource-policies --region "$REGION" \
  --query 'resourcePolicies[?contains(policyName, `TransactionSearch`)].policyName' --output text 2>/dev/null)"

check "AgentCore SDK Runtime Roles" "$(aws iam list-roles \
  --query 'Roles[?starts_with(RoleName, `AmazonBedrockAgentCoreSDKRuntime-'"${REGION}"'-`)].RoleName' --output text 2>/dev/null)"

check "AgentCore CodeBuild Projects" "$(aws codebuild list-projects --region "$REGION" \
  --query 'projects[?starts_with(@, `bedrock-agentcore-`)]' --output text 2>/dev/null)"

check "CloudFront Response Headers Policies" "$(aws cloudfront list-response-headers-policies --type custom --max-items 100 \
  --output json 2>/dev/null \
  | jq -r '(.ResponseHeadersPolicyList.Items // [])[]
           | select((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Name // "") | startswith(\"MSPAssistant\")
                    or ((.ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Comment // \"\") | startswith(\"MSP Assistant CSP Policy\")))
           | .ResponseHeadersPolicy.Id' 2>/dev/null | tr '\n' ' ')"

check "Local Files" "$(ls -1 frontend/.env infrastructure/cdk/outputs.json /tmp/jira-openapi.json agents/runtime*/env_config.txt 2>/dev/null || true)"

echo ""
if [ "$CLEAN" = true ]; then
  echo -e "${GREEN}╔════════════════════════════════════════════╗${NC}"
  echo -e "${GREEN}║         Cleanup Complete! ✓                ║${NC}"
  echo -e "${GREEN}╚════════════════════════════════════════════╝${NC}"
  echo ""
  echo "All MSP Ops Automation resources removed from $REGION."
else
  echo -e "${YELLOW}╔════════════════════════════════════════════╗${NC}"
  echo -e "${YELLOW}║  Cleanup mostly complete — check above     ║${NC}"
  echo -e "${YELLOW}╚════════════════════════════════════════════╝${NC}"
fi