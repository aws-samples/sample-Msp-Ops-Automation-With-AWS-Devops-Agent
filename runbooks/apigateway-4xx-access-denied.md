# API Gateway 4xx Access Denied Remediation

> Inherited from [`aws-samples/sample-MSP-Ops-Automation-V2`](https://github.com/aws-samples/sample-MSP-Ops-Automation-V2); used by this repo's 5-step remediation workflow (see [`../docs/DESIGN.md`](../docs/DESIGN.md)).

## Overview
This runbook addresses Amazon API Gateway REST APIs returning HTTP 403 Forbidden / "Access Denied" errors caused by a restrictive resource policy (a Deny policy left attached to the API). Symptoms include all endpoints returning 4xx, customers reporting `{"message": "Access Denied"}`, and CloudWatch alarms on `4XXError` rate. The fix is to clear the policy and redeploy the affected stage.

## Applicable Alarms
- CloudWatch metric: AWS/ApiGateway 4XXError
- Alarm pattern: API Gateway 4xx errors, Access Denied, restrictive resource policy
- Common reasons text fragments: "Access Denied", "Deny ALL policy", "circuit breaker"
- Related metrics: 5XXError, Count, IntegrationLatency

## Diagnosis Steps

Retrieve the alarm configuration and current state.
<step>aws cloudwatch describe-alarms --alarm-names ALARM_NAME</step>

Inspect the API Gateway resource policy currently in effect.
<step>aws apigateway get-rest-api --rest-api-id API_ID --query "policy"</step>

List deployment stages so the correct stage can be redeployed after the fix.
<step>aws apigateway get-stages --rest-api-id API_ID</step>

## Remediation Steps

Clear the restrictive resource policy by replacing it with an empty value. This is reversible and removes the Deny that is blocking all callers.
<step>aws apigateway update-rest-api --rest-api-id API_ID --patch-operations op=replace,path=/policy,value=""</step>

Create a new deployment to the affected stage so the cleared policy takes effect on traffic.
<step on_success="1">aws apigateway create-deployment --rest-api-id API_ID --stage-name prod --description "Automated remediation - cleared restrictive resource policy"</step>

## Verification

Confirm the policy field is now empty.
<step>aws apigateway get-rest-api --rest-api-id API_ID --query "policy"</step>

Confirm the alarm has returned to OK state after the deploy.
<step>aws cloudwatch describe-alarms --alarm-names ALARM_NAME --query "MetricAlarms[].StateValue"</step>

## Rollback

Restore the previous resource policy if the fix caused unintended access (replace ORIGINAL_POLICY with the JSON captured before the change).
<rollback>aws apigateway update-rest-api --rest-api-id API_ID --patch-operations op=replace,path=/policy,value="ORIGINAL_POLICY"</rollback>

Redeploy to apply the rollback policy to production.
<rollback>aws apigateway create-deployment --rest-api-id API_ID --stage-name prod --description "Rollback - restored original resource policy"</rollback>
