// frontend/src/components/WorkflowPanel.tsx
/**
 * Right-side tools panel that surfaces workflow state during an active incident response.
 *
 * Renders one of two views depending on `workflowStore` flags:
 * - `showProgress === true` (full-automation mode): renders `WorkflowProgress`, which
 *   displays a live animated progress bar driven by `fullAutoStatus` step events.
 * - `showApprovals === true` (step-by-step mode): renders `ApprovalCards`, which polls
 *   for pending approval gates and lets the user approve or reject each step.
 *
 * Falls back to an empty state when `activeWorkflowId` is null (no workflow in progress).
 * The panel header title switches between "Workflow Automation" and "Workflow Approvals"
 * to reflect the current mode.  The close button calls `closeWorkflowPanel`, which
 * resets all panel and step state atomically in the store.
 */

import React, { useCallback, useMemo } from 'react';
import { Box, Button, Header, SpaceBetween } from '@cloudscape-design/components';
import BreadcrumbGroup from '@cloudscape-design/components/breadcrumb-group';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { useChatStore } from '../store/chatStore';
import { useWorkflowStore, WORKFLOW_STEP_SHORT_LABELS } from '../store/workflowStore';
import { ApprovalCards } from './ApprovalCards';
import { WorkflowProgress } from './WorkflowProgress';

const WorkflowPanel: React.FC = () => {
  const {
    activeWorkflowId,
    showProgress,
    showApprovals,
    closeWorkflowPanel,
    fullAutoStatus,
  } = useWorkflowStore();

  const stableClose = useCallback(() => closeWorkflowPanel(), [closeWorkflowPanel]);

  const messages = useChatStore((s) => s.messages);
  const activityLog = useMemo(() => {
    if (!activeWorkflowId) return [];
    return messages
      .filter((m) => m.workflowId === activeWorkflowId && m.workflowStep)
      .map((m) => ({
        time: m.timestamp.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        step: m.workflowStep!,
        isError: (m.content || '').toLowerCase().includes('failed'),
      }));
  }, [messages, activeWorkflowId]);

  const renderHeader = () => (
    <Header
      variant="h2"
      actions={
        <Button
          variant="icon"
          iconName="close"
          onClick={closeWorkflowPanel}
          ariaLabel="Close workflow panel"
        />
      }
    >
      {showProgress ? 'Workflow Automation' : 'Workflow Approvals'}
    </Header>
  );

  const renderContent = () => {
    if (!activeWorkflowId) {
      return renderEmptyState();
    }

    if (showProgress) {
      return <WorkflowProgress workflowId={activeWorkflowId} onComplete={stableClose} />;
    }

    if (showApprovals) {
      return <ApprovalCards onApprovalProcessed={() => {}} />;
    }

    return renderEmptyState();
  };

  const renderEmptyState = () => (
    <Box textAlign="center" padding={{ vertical: 'xxl' }}>
      <Box variant="p" color="text-body-secondary">
        No active workflow
      </Box>
      <Box variant="small" color="text-body-secondary" margin={{ top: 's' }}>
        Workflows will appear here when triggered by CloudWatch alarms
      </Box>
    </Box>
  );

  const breadcrumbItems = (() => {
    const items = [{ text: 'Workflow', href: '#' }];
    if (activeWorkflowId && showProgress && fullAutoStatus.steps.length > 0) {
      const currentStep = fullAutoStatus.steps[fullAutoStatus.steps.length - 1];
      const label = currentStep.step_name || WORKFLOW_STEP_SHORT_LABELS[currentStep.step_num - 1] || '';
      items.push({ text: label, href: '#' });
      items.push({ text: currentStep.status, href: '#' });
    } else if (activeWorkflowId && showApprovals) {
      items.push({ text: 'Approvals', href: '#' });
    }
    return items;
  })();

  return (
    <SpaceBetween size="m">
      {renderHeader()}
      {activeWorkflowId && (
        <BreadcrumbGroup items={breadcrumbItems} ariaLabel="Workflow progress" />
      )}
      {renderContent()}
      {activityLog.length > 0 && (
        <ExpandableSection headerText={`Activity (${activityLog.length})`} variant="footer">
          <SpaceBetween size="xxs">
            {activityLog.map((entry, idx) => (
              <StatusIndicator key={idx} type={entry.isError ? 'error' : 'success'}>
                {entry.time} — {entry.step}
              </StatusIndicator>
            ))}
          </SpaceBetween>
        </ExpandableSection>
      )}
    </SpaceBetween>
  );
};

export default WorkflowPanel;
