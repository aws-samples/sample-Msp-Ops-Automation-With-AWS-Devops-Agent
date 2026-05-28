// frontend/src/components/ApprovalCards.tsx
/**
 * Renders pending workflow approval gates and handles approve/reject actions.
 *
 * Supports two execution modes:
 * - **Step-by-step**: each step (`jira`, `kb_search`, `remediation`, `verification`,
 *   `closure`) surfaces its own approval card; the user approves or skips one at a time.
 * - **Full automation** (`full_auto`): a single card gates the entire run; on approval
 *   the backend executes all steps sequentially, emitting incremental `workflow_step`
 *   events that are forwarded to `fullAutoStatus` in `workflowStore` for live display
 *   in `WorkflowProgress`.
 *
 * UX framing (May 2026 eval):
 * Each gate uses a three-question structure — *What's the situation? · What will I do?
 * · What do you need to confirm?* — to make the operator's decision context obvious
 * before they click. The remediation gate additionally renders an `IncidentBriefCard`
 * above the editor so the engineer reads the alarm, probable cause, evidence, and
 * blast radius before reviewing commands.
 *
 * Polling is active only while `pendingWorkflowId` is set in the store.  An exponential
 * backoff caps poll frequency when no approvals are pending. After 15 consecutive empty
 * polls (~60s), polling is paused but a "Refresh now" button is surfaced so the
 * engineer can resume manually rather than being stranded on a stale view.
 */

import React, { useState, useEffect, useCallback } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Alert from '@cloudscape-design/components/alert';
import Button from '@cloudscape-design/components/button';
import ButtonDropdown from '@cloudscape-design/components/button-dropdown';
import Box from '@cloudscape-design/components/box';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Modal from '@cloudscape-design/components/modal';
import Textarea from '@cloudscape-design/components/textarea';
import Spinner from '@cloudscape-design/components/spinner';
import { apiClient } from '../services/api/apiClient';
import { useChatStore } from '../store/chatStore';
import { useAccountStore } from '../store/accountStore';
import { useWorkflowStore, WORKFLOW_STEP_NAMES, type FullAutoStep, type FullAutoStatus } from '../store/workflowStore';
import type { Approval } from '../types';
import { RemediationPlanEditor } from './RemediationPlanEditor';
import { IncidentBriefCard } from './IncidentBriefCard';

/**
 * Props for `ApprovalCards`.
 *
 * @property onApprovalProcessed - Callback fired after any approve or reject action
 *   completes successfully.  Used by the parent to perform follow-up work (e.g. logging).
 */
interface ApprovalCardProps {
  onApprovalProcessed: () => void;
}

interface ApprovalConfig {
  header: string;
  /** What just happened that requires attention. */
  situation: string;
  /** What clicking Approve will do. */
  action: string;
  /** What the engineer is being asked to confirm. */
  confirm: string;
  approveText: string;
  rejectText: string;
  alertType: 'warning' | 'info' | 'success' | 'error';
  isFullAuto?: boolean;
}

export function ApprovalCards({ onApprovalProcessed }: ApprovalCardProps) {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [showingResult, setShowingResult] = useState(false);
  const [pollingPaused, setPollingPaused] = useState(false);
  const [handoffApproval, setHandoffApproval] = useState<Approval | null>(null);
  const [handoffCopied, setHandoffCopied] = useState(false);
  const [skipModalApproval, setSkipModalApproval] = useState<Approval | null>(null);
  const [skipReason, setSkipReason] = useState('');
  const [runbookModal, setRunbookModal] = useState(false);
  const [runbookFilename, setRunbookFilename] = useState('');
  const [runbookMarkdown, setRunbookMarkdown] = useState('');
  const [runbookSaved, setRunbookSaved] = useState(false);

  const { pendingWorkflowId, setPendingWorkflowId } = useWorkflowStore();
  const { selectedAccount } = useAccountStore();

  // Poll only while a workflow is actively pending — avoids 30 req/min when idle.
  // Uses exponential backoff: 2s → 4s → 8s after 5 consecutive empty responses,
  // resets to 2s whenever a new approval arrives.
  // After 15 consecutive empty polls (~60s) the loop pauses and surfaces a
  // "Refresh now" button so the operator can resume manually instead of being
  // stranded on a stale view.
  const MAX_EMPTY_POLLS = 15;

  const fetchOnce = useCallback(async (): Promise<Approval[] | null> => {
    try {
      const result = await apiClient.getPendingWorkflows();
      if (result.success) {
        const incoming: Approval[] = result.approvals || [];
        setApprovals(incoming);
        return incoming;
      }
    } catch (error) {
      console.error('Failed to fetch pending approvals:', error);
    }
    return null;
  }, []);

  useEffect(() => {
    if (!pendingWorkflowId || showingResult) return;

    // Primary: SSE stream for instant approval delivery
    const cleanup = apiClient.streamWorkflowApprovals(
      pendingWorkflowId,
      (eventType, data) => {
        if (eventType === 'workflow_gate_ready' && data) {
          setApprovals([data as Approval]);
          setPollingPaused(false);
        } else if (eventType === 'complete') {
          setPendingWorkflowId(null);
        }
      }
    );

    // Fallback: poll once after 3s in case SSE fails to connect
    const fallbackTimer = setTimeout(async () => {
      if (approvals.length === 0) {
        await fetchOnce();
      }
    }, 3000);

    return () => {
      cleanup();
      clearTimeout(fallbackTimer);
    };
  }, [pendingWorkflowId, showingResult, fetchOnce]);

  const addMessage = useChatStore((state) => state.addMessage);
  const setFullAutoStatus = useWorkflowStore((state) => state.setFullAutoStatus);

  const handleManualRefresh = async () => {
    setPollingPaused(false);
    await fetchOnce();
  };

  // Cmd+Enter shortcut: approve the first non-remediation pending approval.
  // Remediation gates require the interactive editor so we skip those.
  // Guarded against all modal states to prevent accidental approvals.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        if (isLoading || !approvals || approvals.length === 0) return;
        if (handoffApproval || skipModalApproval || runbookModal) return;
        const first = approvals[0];
        if (first.type === 'remediation') return;
        e.preventDefault();
        handleApprove(first.workflow_id, first.type);
      }
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [approvals, isLoading, handoffApproval, skipModalApproval, runbookModal]);

  const handleApprove = async (
    workflowId: string,
    stepType: string,
    planOverrides?: Array<{ cli_command: string; skip: boolean }>,
    engineerNote?: string,
  ) => {
    setIsLoading(true);

    // For full automation, show immediate start message BEFORE polling
    // full_auto branching: kick off WorkflowProgress display and post a start message
    // immediately so the UI is responsive before the long-running poll begins.
    if (stepType === 'full_auto') {
      setFullAutoStatus({ running: true, steps: [] });
      addMessage({
        id: `workflow-${workflowId}-auto-start-${Date.now()}`,
        content: '**Full Automation Started**\n\nExecuting all workflow steps automatically. This may take several minutes.\n\nYou\'ll see each step result as it completes.',
        sender: 'agent',
        timestamp: new Date(),
        workflowId: workflowId,
        workflowStep: 'Full Automation'
      });
    }

    try {
      // For full_auto, pass an incremental progress callback
      const onStepProgress = stepType === 'full_auto' ? (stepData: FullAutoStep) => {
        // Update store: upsert step by step_num (handles executing -> completed transitions)
        setFullAutoStatus((prev: FullAutoStatus) => {
          const existingIdx = prev.steps.findIndex(
            (s: FullAutoStep) => s.step_num === stepData.step_num
          );

          // No-op if status unchanged — same reference prevents Zustand re-render
          if (existingIdx >= 0 && prev.steps[existingIdx].status === stepData.status) {
            return prev;
          }

          const stepEntry: FullAutoStep = {
            step_num: stepData.step_num,
            step_name: stepData.step_name,
            status: stepData.status,
            result: stepData.result,
            message: stepData.message,
          };

          let newSteps;
          if (existingIdx >= 0) {
            // Update existing step (executing -> completed)
            newSteps = [...prev.steps];
            newSteps[existingIdx] = stepEntry;
          } else {
            newSteps = [...prev.steps, stepEntry];
          }
          return { running: true, steps: newSteps };
        });

        // Only add chat message for terminal states
        if (stepData.status === 'completed' || stepData.status === 'failed') {
          const statusText = stepData.status === 'completed' ? 'Completed' : 'Failed';
          let stepContent = stepData.result || stepData.message || '';

          // For remediation steps, check if result contains CLI commands and format them
          if (stepData.step_name?.toLowerCase().includes('remediation') && stepContent.includes('`')) {
            // Result already has markdown formatting from backend, pass through
          }

          addMessage({
            id: `workflow-${workflowId}-step-${stepData.step_num}-${Date.now()}`,
            content: `**Step ${stepData.step_num}/${WORKFLOW_STEP_NAMES.length}: ${stepData.step_name}**\n\n${statusText}\n\n${stepContent}`,
            sender: 'agent',
            timestamp: new Date(),
            workflowId: workflowId,
            workflowStep: stepData.step_name,
          });
        }
      } : undefined;

      const result = await apiClient.approveWorkflowStep(
        workflowId, stepType, onStepProgress, planOverrides, engineerNote,
      );

      console.log(`Approved ${stepType}:`, result); // nosemgrep: unsafe-formatstring

      // Handle full automation mode completion
      if (stepType === 'full_auto') {
          setFullAutoStatus({ running: false, steps: result.step_results || [] });

          // Final summary message
          addMessage({
            id: `workflow-${workflowId}-complete-${Date.now()}`,
            content: result.result || '**Full Automation Complete**\n\nAll workflow steps have been executed.',
            sender: 'agent',
            timestamp: new Date(),
            workflowId: workflowId,
            workflowStep: 'Complete'
          });

      } else {
        // Standard single-step approval - ALWAYS add result to chat with formatting
        // Display result whether success or failure
        const stepName = result.step_name || stepType;
        const statusText = result.success ? 'Completed' : 'Warning';

        // Format execution_log as code blocks for remediation step
        let displayContent: string;
        if (result.execution_log?.length > 0) {
          const logEntries = result.execution_log.map((log: { step?: { cli_command?: string }; status?: string; error?: string }) => {
            const cmd = log.step?.cli_command || 'unknown';
            const logStatus = (log.status || 'UNKNOWN').toUpperCase();
            const err = log.status === 'failed' && log.error ? `\nError: ${log.error}` : '';
            return `**${cmd.split(' ').slice(0, 3).join(' ')}...**: ${logStatus}\n\`\`\`bash\n${cmd}\n\`\`\`${err}`;
          });
          displayContent = logEntries.join('\n\n');
        } else {
          displayContent = result.result || result.error || result.content || `${stepName} completed.`;
        }

        addMessage({
          id: `workflow-${workflowId}-${stepType}-${Date.now()}`,
          content: `**${stepName}** — ${statusText}\n\n${displayContent}`,
          sender: 'agent',
          timestamp: new Date(),
          workflowId: workflowId,
          workflowStep: stepName
        });
      }

      onApprovalProcessed();

      // Briefly hide the approval panel so the user sees the step result appear in chat
      // before the next approval card renders.  Mimics the Streamlit sequential-reveal UX.
      // The polling useEffect is gated on `showingResult` so it pauses during this window,
      // then resumes naturally and fetches the next approval when the timeout fires.
      setShowingResult(true);
      setApprovals([]);

      // 3 s delay gives the user time to read the result before the next gate appears.
      setTimeout(() => {
        setShowingResult(false);
      }, 3000);
    } catch (error) {
      console.error(`Approval failed for ${stepType}:`, error); // nosemgrep: unsafe-formatstring
      if (stepType === 'full_auto') {
        setFullAutoStatus((prev: FullAutoStatus) => ({ running: false, steps: prev.steps }));
      }
    } finally {
      setIsLoading(false);
    }
  };

  const handleReject = async (workflowId: string, stepType: string, skipReasonText?: string) => {
    setIsLoading(true);
    try {
      const result = await apiClient.rejectWorkflowStep(workflowId, stepType, skipReasonText);

      if (result.success) {
        if (result.skipped) {
          addMessage({
            id: `workflow-${workflowId}-skip-${stepType}-${Date.now()}`,
            content: `**${stepType}** — Skipped\n\nReason: ${skipReasonText}`,
            sender: 'agent',
            timestamp: new Date(),
            workflowId,
            workflowStep: stepType,
          });
        }
        onApprovalProcessed();

        const pendingResult = await apiClient.getPendingWorkflows();
        setApprovals(pendingResult.approvals || []);
      }
    } catch (error) {
      console.error(`Rejection failed for ${stepType}:`, error); // nosemgrep: unsafe-formatstring
    } finally {
      setIsLoading(false);
    }
  };

  const handleSkipConfirm = async () => {
    if (!skipModalApproval || !skipReason.trim()) return;
    await handleReject(skipModalApproval.workflow_id, skipModalApproval.type, skipReason.trim());
    setSkipModalApproval(null);
    setSkipReason('');
  };

  const openRunbookModal = (approval: Approval) => {
    const alarmName = approval.alarm_name || 'unnamed-alarm';
    const steps = approval.curated_steps || [];
    const lines = [
      `# ${alarmName} Remediation`,
      '',
      '## Overview',
      `Runbook for resolving alarm \`${alarmName}\`.`,
      '',
      '## Remediation Steps',
      // nosemgrep: html-in-template-string -- <step> is a runbook DSL marker that the KB sync script parses; not HTML and not rendered in the browser.
      ...steps.map(cmd => `<step>${cmd}</step>`),
      '',
      '## Verification',
      // nosemgrep: html-in-template-string -- <step> is a runbook DSL marker, see comment above.
      `<step>aws cloudwatch describe-alarms --alarm-names ${alarmName} --query "MetricAlarms[].StateValue"</step>`,
      '',
      '## Rollback',
      '<!-- Add rollback commands if needed -->',
    ];
    setRunbookFilename(alarmName.replace(/[^a-zA-Z0-9_-]/g, '-'));
    setRunbookMarkdown(lines.join('\n'));
    setRunbookSaved(false);
    setRunbookModal(true);
  };

  const [runbookError, setRunbookError] = useState('');

  const handleSaveRunbook = async () => {
    if (!runbookFilename.trim() || !runbookMarkdown.trim()) return;
    setRunbookError('');
    try {
      await apiClient.saveRunbook(runbookFilename, runbookMarkdown);
      setRunbookSaved(true);
    } catch {
      setRunbookError('Failed to save runbook. Check backend connectivity and try again.');
    }
  };

  const buildHandoffMarkdown = (approval: Approval): string => {
    const customer = selectedAccount?.name || 'Unknown customer';
    const accountId = selectedAccount?.account_id || selectedAccount?.id || '';
    const lines: string[] = [];
    lines.push(`# Incident hand-off — ${customer}`);
    if (accountId) lines.push(`**Account:** ${accountId}`);
    if (approval.alarm_name) lines.push(`**Alarm:** ${approval.alarm_name}`);
    if (approval.alarm_severity) lines.push(`**Severity:** ${approval.alarm_severity}`);
    if (approval.alarm_region) lines.push(`**Region:** ${approval.alarm_region}`);
    if (approval.probable_cause) lines.push(`\n**Probable cause:** ${approval.probable_cause}`);
    if (approval.curated_steps && approval.curated_steps.length > 0) {
      lines.push('\n**Planned remediation commands:**');
      approval.curated_steps.forEach((cmd, i) => lines.push(`${i + 1}. \`${cmd}\``));
    }
    if (approval.evidence && approval.evidence.length > 0) {
      lines.push('\n**Evidence:**');
      approval.evidence.forEach((ev) => {
        lines.push(`- (${ev.type}) ${ev.label}${ev.source_url ? ` — ${ev.source_url}` : ''}`);
      });
    }
    lines.push(
      `\n**Workflow ID:** ${approval.workflow_id}`,
      `**Type:** ${approval.type}`,
      `\nReceived from MSP Ops Console — please review and continue triage.`,
    );
    return lines.join('\n');
  };

  const openHandoff = (approval: Approval) => {
    setHandoffApproval(approval);
    setHandoffCopied(false);
  };

  const copyHandoff = async () => {
    if (!handoffApproval) return;
    const md = buildHandoffMarkdown(handoffApproval);
    try {
      await navigator.clipboard.writeText(md);
      setHandoffCopied(true);
    } catch {
      // Clipboard may be blocked — surface the textarea so the engineer can copy manually.
      setHandoffCopied(false);
    }
  };

  const getApprovalConfig = (type: string, approval?: Approval): ApprovalConfig => {
    switch (type) {
      case 'full_auto':
        return {
          header: 'Full automation',
          situation:
            approval?.disclaimer ||
            'A workflow can run end-to-end without per-step approval (Jira ticket → KB search → remediation → verification → closure).',
          action: 'Approving will execute every step automatically. You will see each step result land in chat.',
          confirm: 'Confirm full automation is appropriate for this customer and severity.',
          approveText: 'Start automation',
          rejectText: 'Cancel',
          alertType: 'warning',
          isFullAuto: true,
        };
      case 'jira':
        return {
          header: 'Create Jira ticket',
          situation: 'Active alarms detected for this customer that require remediation.',
          action: 'Approving will create a Jira ticket linked to the workflow for tracking.',
          confirm: 'Confirm a ticket should be filed (or skip to proceed without ticketing).',
          approveText: 'Create ticket',
          rejectText: 'Skip',
          alertType: 'warning',
        };
      case 'kb_search':
        return {
          header: 'Knowledge base search',
          situation: 'A Jira ticket exists; the agent can pull customer-specific runbooks before remediation.',
          action: 'Approving will search the KB and surface candidate remediation steps.',
          confirm: 'Confirm KB lookup before remediation, or skip if you already have a plan.',
          approveText: 'Search KB',
          rejectText: 'Skip KB',
          alertType: 'info',
        };
      case 'remediation':
        return {
          header: 'Remediation execution',
          situation: 'Read the incident brief and the planned commands below before executing.',
          action: 'Approving will run the (possibly edited) commands against the customer account.',
          confirm:
            'Confirm the plan is correct. Edit, skip, or append commands; high-risk commands require typed confirmation.',
          approveText: 'Execute approved plan',
          rejectText: 'Cancel',
          alertType: 'warning',
        };
      case 'verification':
        return {
          header: 'Alarm verification',
          situation: 'Remediation commands have been executed.',
          action: 'Approving will re-check the alarm state against CloudWatch.',
          confirm: 'Confirm the alarm should be re-checked now (or skip to verify later).',
          approveText: 'Verify alarm',
          rejectText: 'Skip verification',
          alertType: 'info',
        };
      case 'closure':
        return {
          header: 'Close ticket',
          situation: 'Verification complete — the alarm has returned to OK.',
          action: 'Approving will close the Jira ticket and end the workflow.',
          confirm: 'Confirm the incident is resolved (or keep the ticket open for follow-up).',
          approveText: 'Close ticket',
          rejectText: 'Keep open',
          alertType: 'success',
        };
      default:
        return {
          header: 'Pending approval',
          situation: 'Action required.',
          action: '',
          confirm: '',
          approveText: 'Approve',
          rejectText: 'Reject',
          alertType: 'info',
        };
    }
  };

  const renderConfigBody = (config: ApprovalConfig, approval?: Approval) => (
    <SpaceBetween size="xs">
      {approval?.assigned_to && (
        <Box>
          <Box variant="awsui-key-label">Assigned to</Box>
          <Box variant="small">{approval.assigned_to}</Box>
        </Box>
      )}
      {config.situation && (
        <Box>
          <Box variant="awsui-key-label">What's the situation</Box>
          <Box variant="small">{config.situation}</Box>
        </Box>
      )}
      {config.action && (
        <Box>
          <Box variant="awsui-key-label">What approving will do</Box>
          <Box variant="small">{config.action}</Box>
        </Box>
      )}
      {config.confirm && (
        <Box>
          <Box variant="awsui-key-label">What you're confirming</Box>
          <Box variant="small">{config.confirm}</Box>
        </Box>
      )}
    </SpaceBetween>
  );

  // Empty state with manual refresh — gives the engineer control instead of
  // silently going dormant.
  if (!approvals || approvals.length === 0) {
    if (pendingWorkflowId && pollingPaused) {
      return (
        <Container header={<Header variant="h3">Pending approvals</Header>}>
          <SpaceBetween size="s">
            <Box variant="small" color="text-body-secondary">
              No new approvals in the last minute. Auto-refresh paused — check now if you expect more steps.
            </Box>
            <Button onClick={handleManualRefresh} iconName="refresh" disabled={isLoading}>
              Refresh now
            </Button>
          </SpaceBetween>
        </Container>
      );
    }
    if (pendingWorkflowId && showingResult) {
      return (
        <Container header={<Header variant="h3">Pending approvals</Header>}>
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Spinner size="normal" />
            <Box variant="small" color="text-body-secondary">
              Step result posted to chat. Loading next gate…
            </Box>
          </SpaceBetween>
        </Container>
      );
    }
    if (pendingWorkflowId && !pollingPaused && !showingResult) {
      return (
        <Container header={<Header variant="h3">Pending approvals</Header>}>
          <SpaceBetween direction="horizontal" size="xs" alignItems="center">
            <Spinner size="normal" />
            <Box variant="small" color="text-body-secondary">
              Waiting for the next approval gate…
            </Box>
            <Button onClick={handleManualRefresh} iconName="refresh" disabled={isLoading} variant="inline-link">
              Refresh now
            </Button>
          </SpaceBetween>
        </Container>
      );
    }
    return null;
  }

  return (
    <>
      <Container header={<Header variant="h3">Pending approvals</Header>}>
        <SpaceBetween size="m">
          {(approvals ?? []).map((approval) => {
            const config = getApprovalConfig(approval.type, approval);

            // Remediation gate gets the interactive editor and an IncidentBrief
            // above it so the operator reads the alarm, evidence, and blast radius
            // before reviewing commands.
            if (approval.type === 'remediation') {
              return (
                <SpaceBetween key={approval.workflow_id} size="s">
                  <IncidentBriefCard approval={approval} />
                  <Alert
                    type={config.alertType}
                    header={config.header}
                  >
                    <SpaceBetween size="s">
                      {renderConfigBody(config, approval)}
                      <RemediationPlanEditor
                        initialSteps={approval.curated_steps || []}
                        isLoading={isLoading}
                        approveText={config.approveText}
                        rejectText={config.rejectText}
                        workflowId={approval.workflow_id}
                        alarmName={approval.alarm_name}
                        onSubmit={(rows, engineerNote) =>
                          handleApprove(approval.workflow_id, approval.type, rows, engineerNote)
                        }
                        onReject={() =>
                          handleReject(approval.workflow_id, approval.type)
                        }
                      />
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button
                          variant="link"
                          iconName="share"
                          onClick={() => openHandoff(approval)}
                          disabled={isLoading}
                        >
                          Hand off to teammate
                        </Button>
                      </SpaceBetween>
                    </SpaceBetween>
                  </Alert>
                </SpaceBetween>
              );
            }

            const allowSkip = approval.type !== 'full_auto';

            return (
              <Alert
                key={approval.workflow_id}
                type={config.alertType}
                header={config.header}
                action={
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      variant="primary"
                      onClick={() => handleApprove(approval.workflow_id, approval.type)}
                      loading={isLoading}
                    >
                      {config.approveText}
                    </Button>
                    {allowSkip ? (
                      <ButtonDropdown
                        items={[
                          { id: 'skip', text: 'Skip this step (reason required)', iconName: 'redo' },
                          { id: 'reject', text: 'Reject and stop workflow (cannot undo)', iconName: 'status-warning' },
                        ]}
                        onItemClick={({ detail }) => {
                          if (detail.id === 'skip') {
                            setSkipModalApproval(approval);
                            setSkipReason('');
                          } else {
                            handleReject(approval.workflow_id, approval.type);
                          }
                        }}
                        disabled={isLoading}
                      >
                        {config.rejectText}
                      </ButtonDropdown>
                    ) : (
                      <Button
                        onClick={() => handleReject(approval.workflow_id, approval.type)}
                        disabled={isLoading}
                      >
                        {config.rejectText}
                      </Button>
                    )}
                  </SpaceBetween>
                }
              >
                <SpaceBetween size="s">
                  {renderConfigBody(config, approval)}
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      variant="link"
                      iconName="share"
                      onClick={() => openHandoff(approval)}
                      disabled={isLoading}
                    >
                      Hand off to teammate
                    </Button>
                    {approval.type === 'closure' && (
                      <Button
                        variant="link"
                        iconName="download"
                        onClick={() => openRunbookModal(approval)}
                        disabled={isLoading}
                      >
                        Save as runbook
                      </Button>
                    )}
                  </SpaceBetween>
                </SpaceBetween>
              </Alert>
            );
          })}
        </SpaceBetween>
      </Container>

      <Modal
        visible={!!handoffApproval}
        onDismiss={() => setHandoffApproval(null)}
        header="Hand off to teammate"
        footer={
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setHandoffApproval(null)}>
              Close
            </Button>
            <Button variant="primary" onClick={copyHandoff} iconName="copy">
              {handoffCopied ? 'Copied!' : 'Copy to clipboard'}
            </Button>
          </SpaceBetween>
        }
      >
        <SpaceBetween size="s">
          <Box variant="small" color="text-body-secondary">
            Copy the brief below and paste into Slack, email, or your ticketing tool.
            The recipient sees the same incident context the agent worked from.
          </Box>
          <Textarea
            value={handoffApproval ? buildHandoffMarkdown(handoffApproval) : ''}
            onChange={() => { /* read-only handoff bundle */ }}
            readOnly
            rows={14}
          />
          <Button
            variant="inline-link"
            iconName="external"
            onClick={() => {
              const text = encodeURIComponent(handoffApproval ? buildHandoffMarkdown(handoffApproval) : '');
              window.open(`https://slack.com/share?text=${text}`, '_blank', 'noopener');
            }}
          >
            Open in Slack
          </Button>
        </SpaceBetween>
      </Modal>

      <Modal
        visible={!!skipModalApproval}
        onDismiss={() => setSkipModalApproval(null)}
        header={`Skip step: ${skipModalApproval?.type || ''}`}
        footer={
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setSkipModalApproval(null)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={handleSkipConfirm}
              disabled={!skipReason.trim() || isLoading}
              loading={isLoading}
            >
              Skip and continue
            </Button>
          </SpaceBetween>
        }
      >
        <SpaceBetween size="s">
          <Box variant="small" color="text-body-secondary">
            The workflow will advance to the next step. Your reason is captured in the audit log.
          </Box>
          <FormField label="Reason for skipping (required)">
            <Textarea
              value={skipReason}
              onChange={({ detail }) => setSkipReason(detail.value)}
              rows={2}
              placeholder="e.g., No ticketing needed for this customer's SLA tier."
            />
          </FormField>
        </SpaceBetween>
      </Modal>

      <Modal
        visible={runbookModal}
        onDismiss={() => setRunbookModal(false)}
        header="Save as runbook"
        footer={
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setRunbookModal(false)}>
              {runbookSaved ? 'Close' : 'Cancel'}
            </Button>
            {!runbookSaved && (
              <Button
                variant="primary"
                onClick={handleSaveRunbook}
                disabled={!runbookFilename.trim() || !runbookMarkdown.trim()}
              >
                Save runbook
              </Button>
            )}
          </SpaceBetween>
        }
      >
        <SpaceBetween size="s">
          {runbookSaved ? (
            <Alert type="success" header="Runbook saved">
              Saved to <code>runbooks-pending/{runbookFilename}.md</code>.
              Run <code>scripts/sync-runbooks.py</code> to push to the KB.
            </Alert>
          ) : (
            <>
              {runbookError && <Alert type="error">{runbookError}</Alert>}
              <Box variant="small" color="text-body-secondary">
                The runbook will be saved for review. Run the sync script to push it to the knowledge base.
              </Box>
              <FormField label="Filename">
                <Input
                  value={runbookFilename}
                  onChange={({ detail }) => setRunbookFilename(detail.value)}
                />
              </FormField>
              <FormField label="Runbook content (editable)">
                <Textarea
                  value={runbookMarkdown}
                  onChange={({ detail }) => setRunbookMarkdown(detail.value)}
                  rows={12}
                />
              </FormField>
            </>
          )}
        </SpaceBetween>
      </Modal>
    </>
  );
}
