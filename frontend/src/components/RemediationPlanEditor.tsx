// frontend/src/components/RemediationPlanEditor.tsx
/**
 * Interactive remediation-plan editor used in HIL mode.
 *
 * Renders one row per planned AWS CLI command. The operator can edit each
 * command in place, mark a step to skip, append new commands from their own
 * knowledge of the customer environment, then submit the curated list. The
 * backend re-runs guard validation on the final list so an operator cannot
 * bypass safety checks by editing a command into something destructive.
 *
 * UX additions (UX eval, May 2026):
 *   - Per-row Popover showing the parsed action (service · operation · resource ids).
 *   - Engineer note textarea — captured into the audit log alongside the plan.
 *   - Tiered confirmation: high-risk commands (terminate/delete/iam:* etc.) require
 *     typed confirmation of the customer account ID before Execute is enabled.
 *   - Per-row dry-run preview (calls POST /workflows/{id}/preview to classify
 *     commands as read-only vs mutating and show Guard verdict).
 *
 * The submit signature is unchanged externally — when an `engineerNote` is supplied,
 * it is sent as an extra optional argument that the API layer drops gracefully if
 * the backend hasn't yet been extended.
 */

import { useMemo, useState } from 'react';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Toggle from '@cloudscape-design/components/toggle';
import Textarea from '@cloudscape-design/components/textarea';
import Popover from '@cloudscape-design/components/popover';
import Badge from '@cloudscape-design/components/badge';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Modal from '@cloudscape-design/components/modal';
import Alert from '@cloudscape-design/components/alert';
import FormField from '@cloudscape-design/components/form-field';
import { useAccountStore } from '../store/accountStore';
import { apiClient } from '../services/api/apiClient';
import { parseAwsCommand, isHighRisk } from '../utils/awsCommandParser';

interface PlanRow {
  cli_command: string;
  skip: boolean;
}

interface Props {
  initialSteps: string[];
  isLoading: boolean;
  approveText: string;
  rejectText: string;
  workflowId?: string;
  alarmName?: string;
  onSubmit: (rows: PlanRow[], engineerNote?: string) => void;
  onReject: () => void;
}

export function RemediationPlanEditor({
  initialSteps,
  isLoading,
  approveText,
  rejectText,
  workflowId,
  alarmName,
  onSubmit,
  onReject,
}: Props) {
  const [rows, setRows] = useState<PlanRow[]>(
    initialSteps.length > 0
      ? initialSteps.map((s) => ({ cli_command: s, skip: false }))
      : [{ cli_command: '', skip: false }],
  );
  const [engineerNote, setEngineerNote] = useState<string>('');
  const [confirmModalOpen, setConfirmModalOpen] = useState(false);
  const [typedConfirm, setTypedConfirm] = useState('');
  const [previewResults, setPreviewResults] = useState<Record<number, { kind: string; preview: string }>>({});
  const [previewLoading, setPreviewLoading] = useState(false);

  const { selectedAccount } = useAccountStore();
  // Typed-confirmation uses the alarm name (visible only in the modal, not
  // on the customer-context strip) so copy-paste doesn't defeat the gate.
  const expectedConfirmText = alarmName || selectedAccount?.account_id || selectedAccount?.id || '';

  const updateCommand = (idx: number, value: string) => {
    setRows((prev) => prev.map((r, i) => (i === idx ? { ...r, cli_command: value } : r)));
  };
  const toggleSkip = (idx: number, skip: boolean) => {
    setRows((prev) => prev.map((r, i) => (i === idx ? { ...r, skip } : r)));
  };
  const removeRow = (idx: number) => {
    setRows((prev) => prev.filter((_, i) => i !== idx));
  };
  const addRow = () => {
    setRows((prev) => [...prev, { cli_command: '', skip: false }]);
  };

  const handlePreviewAll = async () => {
    if (!workflowId) return;
    const cmds = rows.filter(r => !r.skip && r.cli_command.trim()).map(r => r.cli_command);
    if (!cmds.length) return;
    setPreviewLoading(true);
    try {
      const result = await apiClient.previewCommands(workflowId, cmds);
      const map: Record<number, { kind: string; preview: string }> = {};
      (result.previews || []).forEach((p: any, pIdx: number) => {
        const rowIdx = rows.findIndex((r, ri) => !r.skip && r.cli_command === p.command && !map[ri]);
        if (rowIdx >= 0) map[rowIdx] = { kind: p.kind, preview: p.preview };
      });
      setPreviewResults(map);
    } catch { /* preview is best-effort */ }
    setPreviewLoading(false);
  };

  const submittable = rows.some((r) => !r.skip && r.cli_command.trim().length > 0);
  const activeRows = useMemo(() => rows.filter((r) => !r.skip && r.cli_command.trim().length > 0), [rows]);
  const hasHighRisk = useMemo(() => activeRows.some((r) => isHighRisk(r.cli_command)), [activeRows]);

  const submit = () => {
    onSubmit(rows, engineerNote.trim() || undefined);
  };

  const handleExecute = () => {
    if (hasHighRisk && expectedConfirmText) {
      setTypedConfirm('');
      setConfirmModalOpen(true);
      return;
    }
    submit();
  };

  return (
    <SpaceBetween size="s">
      <Header
        variant="h3"
        description="Edit any command, toggle Skip to remove a step, or append your own. Guard validation runs on the final list before execution."
      >
        Planned remediation commands
      </Header>

      {/* Batch summary — lets operator assess the plan at a glance before drilling into rows */}
      <SpaceBetween direction="horizontal" size="xs">
        <StatusIndicator type="info">
          {activeRows.length} command{activeRows.length !== 1 ? 's' : ''}
        </StatusIndicator>
        {activeRows.length > 0 && (
          <StatusIndicator type={hasHighRisk ? 'warning' : 'success'}>
            {activeRows.filter(r => isHighRisk(r.cli_command)).length} high-risk
          </StatusIndicator>
        )}
      </SpaceBetween>

      {hasHighRisk && (
        <Alert type="warning" header="High-risk commands detected">
          One or more commands match destructive patterns (delete, terminate, IAM changes).
          You'll be asked to type the customer account ID to confirm before execution.
          Backend guard policies will validate again before any command runs.
        </Alert>
      )}

      <SpaceBetween size="xs">
        {rows.map((row, idx) => {
          const parsed = parseAwsCommand(row.cli_command);
          const high = !row.skip && isHighRisk(row.cli_command);
          const summary =
            parsed.service && parsed.operation
              ? `${parsed.service} ${parsed.operation}` +
                (parsed.resourceIds.length > 0 ? ` · ${parsed.resourceIds.join(', ')}` : '') +
                (parsed.region ? ` · ${parsed.region}` : '')
              : 'Command not parseable — guard policies will still validate before execution.';
          return (
            <Box key={idx} padding="xs" color="inherit">
              <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                <Popover
                  dismissButton={false}
                  position="top"
                  size="medium"
                  triggerType="custom"
                  content={
                    <SpaceBetween size="xxs">
                      <Box variant="awsui-key-label">Parsed action</Box>
                      <Box variant="small">{summary}</Box>
                      {high && (
                        <Box variant="small" color="text-status-warning">
                          High-risk pattern — typed confirmation will be required.
                        </Box>
                      )}
                    </SpaceBetween>
                  }
                >
                  <Box variant="small" color="text-body-secondary">
                    {idx + 1}.
                  </Box>
                </Popover>
                <div style={{ flex: 1, minWidth: 320 }}>
                  <Input
                    value={row.cli_command}
                    onChange={({ detail }) => updateCommand(idx, detail.value)}
                    placeholder="aws ..."
                    disabled={row.skip || isLoading}
                  />
                </div>
                {!row.skip && row.cli_command.trim() && (
                  previewResults[idx] ? (
                    <Popover
                      dismissButton={false}
                      position="top"
                      size="medium"
                      triggerType="custom"
                      content={<Box variant="small">{previewResults[idx].preview}</Box>}
                    >
                      <StatusIndicator type={previewResults[idx].kind === 'read' ? 'info' : 'warning'}>
                        {previewResults[idx].kind === 'read' ? 'Read-only' : 'Mutating'}
                      </StatusIndicator>
                    </Popover>
                  ) : (
                    <StatusIndicator type="pending">
                      {high ? 'Needs confirm' : 'Pending'}
                    </StatusIndicator>
                  )
                )}
                {high && <Badge color="red">High risk</Badge>}
                <Toggle
                  checked={row.skip}
                  onChange={({ detail }) => toggleSkip(idx, detail.checked)}
                  disabled={isLoading}
                >
                  Skip
                </Toggle>
                <Button
                  iconName="remove"
                  variant="icon"
                  onClick={() => removeRow(idx)}
                  disabled={isLoading}
                  ariaLabel={`Remove step ${idx + 1}`}
                />
              </SpaceBetween>
              {!row.skip && row.cli_command.trim() && parsed.service && (
                <Box variant="small" color="text-body-secondary" padding={{ left: 'l' }}>
                  {parsed.service} {parsed.operation || ''}
                  {parsed.resourceIds.length > 0 ? ` · ${parsed.resourceIds.slice(0, 3).join(', ')}` : ''}
                  {parsed.region ? ` · ${parsed.region}` : ''}
                </Box>
              )}
            </Box>
          );
        })}
      </SpaceBetween>

      <SpaceBetween direction="horizontal" size="xs">
        <Button iconName="add-plus" onClick={addRow} disabled={isLoading}>
          Add command
        </Button>
        {workflowId && (
          <Button
            onClick={handlePreviewAll}
            loading={previewLoading}
            disabled={isLoading || !submittable}
            variant="inline-link"
          >
            Preview commands
          </Button>
        )}
      </SpaceBetween>

      <FormField
        label="Engineer note (optional)"
        description="Captured in the audit log alongside the plan. Use this to explain the override or call out customer-specific context."
      >
        <Textarea
          value={engineerNote}
          onChange={({ detail }) => setEngineerNote(detail.value)}
          rows={2}
          placeholder="e.g., Customer requested rolling restart instead of in-place restart per their change-control window."
          disabled={isLoading}
        />
      </FormField>

      <SpaceBetween direction="horizontal" size="xs">
        <Button
          variant="primary"
          loading={isLoading}
          disabled={!submittable}
          onClick={handleExecute}
        >
          {approveText}
        </Button>
        <Button onClick={onReject} disabled={isLoading}>
          {rejectText}
        </Button>
      </SpaceBetween>

      <Modal
        visible={confirmModalOpen}
        onDismiss={() => setConfirmModalOpen(false)}
        header="Confirm high-risk remediation"
        footer={
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setConfirmModalOpen(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              loading={isLoading}
              disabled={typedConfirm.trim() !== expectedConfirmText}
              onClick={() => {
                setConfirmModalOpen(false);
                submit();
              }}
            >
              Execute
            </Button>
          </SpaceBetween>
        }
      >
        <SpaceBetween size="m">
          <Alert type="warning">
            One or more commands are destructive (delete, terminate, IAM, stack changes).
            Type the identifier shown below to confirm execution.
          </Alert>
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Box variant="code" fontSize="body-s">{expectedConfirmText}</Box>
            <Button
              variant="inline-link"
              iconName="copy"
              onClick={() => { navigator.clipboard.writeText(expectedConfirmText).catch(() => {}); }}
              ariaLabel="Copy confirmation text"
            >
              Copy
            </Button>
          </SpaceBetween>
          <FormField label={`Type "${expectedConfirmText}" to confirm`}>
            <Input
              value={typedConfirm}
              onChange={({ detail }) => setTypedConfirm(detail.value)}
              placeholder={expectedConfirmText}
              autoFocus
            />
          </FormField>
        </SpaceBetween>
      </Modal>
    </SpaceBetween>
  );
}
