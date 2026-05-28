# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import pytest
from app.services.guard_policies import validate_steps, BLOCK_PATTERNS


class TestBlockPatterns:
    def test_blocks_terminate_instances(self):
        approved, reason = validate_steps(["aws ec2 terminate-instances --instance-ids i-123"])
        assert not approved
        assert "terminate-instances" in reason

    def test_blocks_delete_db_instance(self):
        approved, reason = validate_steps(["aws rds delete-db-instance --db-instance-identifier prod-db"])
        assert not approved
        assert "delete-db-instance" in reason

    def test_blocks_delete_bucket(self):
        approved, _ = validate_steps(["aws s3api delete-bucket --bucket my-bucket"])
        assert not approved

    def test_blocks_create_access_key(self):
        approved, _ = validate_steps(["aws iam create-access-key --user-name admin"])
        assert not approved

    def test_blocks_delete_stack(self):
        approved, _ = validate_steps(["aws cloudformation delete-stack --stack-name prod-stack"])
        assert not approved

    def test_blocks_put_user_policy(self):
        approved, _ = validate_steps(["aws iam put-user-policy --user-name admin --policy-name escalate"])
        assert not approved

    def test_blocks_put_role_policy(self):
        approved, _ = validate_steps(["aws iam put-role-policy --role-name admin --policy-name escalate"])
        assert not approved

    def test_blocks_attach_role_policy(self):
        approved, _ = validate_steps(["aws iam attach-role-policy --role-name admin --policy-arn arn:aws:iam::aws:policy/AdministratorAccess"])
        assert not approved

    def test_blocks_create_role(self):
        approved, _ = validate_steps(["aws iam create-role --role-name backdoor"])
        assert not approved

    def test_blocks_update_assume_role_policy(self):
        approved, _ = validate_steps(["aws iam update-assume-role-policy --role-name prod-role --policy-document file://trust.json"])
        assert not approved

    def test_blocks_stop_logging(self):
        approved, _ = validate_steps(["aws cloudtrail stop-logging --name production-trail"])
        assert not approved

    def test_blocks_disable_key(self):
        approved, _ = validate_steps(["aws kms disable-key --key-id abc-123"])
        assert not approved

    def test_blocks_dict_format_steps(self):
        steps = [{"cli_command": "aws ec2 terminate-instances --instance-ids i-abc"}]
        approved, _ = validate_steps(steps)
        assert not approved


class TestAllowedCommands:
    def test_allows_describe_instances(self):
        approved, reason = validate_steps(["aws ec2 describe-instances --instance-ids i-123"])
        assert approved
        assert "passed" in reason

    def test_allows_put_metric_alarm(self):
        approved, _ = validate_steps(["aws cloudwatch put-metric-alarm --alarm-name test --threshold 80"])
        assert approved

    def test_allows_update_service(self):
        approved, _ = validate_steps(["aws ecs update-service --cluster prod --service web --desired-count 3"])
        assert approved

    def test_allows_lambda_update_concurrency(self):
        approved, _ = validate_steps(["aws lambda put-function-concurrency --function-name myFunc --reserved-concurrent-executions 100"])
        assert approved

    def test_allows_multiple_safe_steps(self):
        steps = [
            "aws ec2 describe-instances --instance-ids i-123",
            "aws cloudwatch set-alarm-state --alarm-name test --state-value OK",
            "aws ecs update-service --cluster prod --service web --desired-count 2",
        ]
        approved, _ = validate_steps(steps)
        assert approved

    def test_allows_empty_list(self):
        approved, _ = validate_steps([])
        assert approved


class TestProductionMode:
    def test_production_requires_dry_run_for_ec2(self):
        approved, reason = validate_steps(
            ["aws ec2 run-instances --image-id ami-123 --count 1"],
            mode="production"
        )
        assert not approved
        assert "--dry-run" in reason

    def test_production_passes_ec2_with_dry_run(self):
        approved, _ = validate_steps(
            ["aws ec2 run-instances --image-id ami-123 --count 1 --dry-run"],
            mode="production"
        )
        assert approved

    def test_production_requires_dry_run_for_rds(self):
        approved, _ = validate_steps(
            ["aws rds modify-db-instance --db-instance-identifier prod-db --instance-class db.m5.large"],
            mode="production"
        )
        assert not approved

    def test_demo_mode_skips_dry_run_requirement(self):
        approved, _ = validate_steps(
            ["aws ec2 run-instances --image-id ami-123 --count 1"],
            mode="demo"
        )
        assert approved
