export interface ParsedAwsCommand {
  service?: string;
  operation?: string;
  resourceIds: string[];
  region?: string;
  account?: string;
}

const RESOURCE_FLAGS = new Set([
  '--instance-ids',
  '--instance-id',
  '--function-name',
  '--cluster',
  '--cluster-name',
  '--bucket',
  '--db-instance-identifier',
  '--auto-scaling-group-name',
  '--queue-url',
  '--topic-arn',
  '--role-name',
  '--user-name',
  '--policy-arn',
  '--stack-name',
]);

export function parseAwsCommand(cmd: string): ParsedAwsCommand {
  const trimmed = (cmd || '').trim();
  if (!trimmed.startsWith('aws ')) return { resourceIds: [] };

  const tokens = trimmed.split(/\s+/);
  const service = tokens[1];
  const operation = tokens[2];
  const resourceIds: string[] = [];
  let region: string | undefined;
  let account: string | undefined;

  for (let i = 3; i < tokens.length; i++) {
    const t = tokens[i];
    const next = tokens[i + 1];
    if (!next || next.startsWith('--')) continue;
    if (t === '--region') {
      region = next;
    } else if (t === '--account-id') {
      account = next;
    } else if (RESOURCE_FLAGS.has(t)) {
      next.split(',').forEach((id) => {
        const v = id.trim();
        if (v) resourceIds.push(v);
      });
    }
  }

  return { service, operation, resourceIds, region, account };
}

export const HIGH_RISK_REGEX =
  /\b(terminate-instances|delete-|put-bucket-policy|put-bucket-acl|stop-db-instance|delete-db-instance|delete-stack|detach-policy|put-user-policy|attach-user-policy|create-access-key|update-assume-role-policy|iam\s+(?:delete|attach|detach|put|create|update))/i;

export function isHighRisk(cmd: string): boolean {
  return HIGH_RISK_REGEX.test(cmd || '');
}
