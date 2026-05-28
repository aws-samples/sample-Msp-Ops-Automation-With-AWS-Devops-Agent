// frontend/src/components/WorkflowSelector.tsx
/**
 * Workflow mode selector.
 *
 * Renders a single 3-state Cloudscape `RadioGroup`:
 *
 * - **Manual** — agent only investigates / answers; no automated workflow runs.
 *   `smartWorkflowsEnabled = false`, `fullAutomationEnabled = false`.
 * - **Supervised** — agent triggers the workflow, but every mutating step is gated
 *   by an approval card (HIL).
 *   `smartWorkflowsEnabled = true`, `fullAutomationEnabled = false`.
 * - **Full Automation** — workflow executes end-to-end without per-step gates.
 *   `smartWorkflowsEnabled = true`, `fullAutomationEnabled = true`.
 *
 * The two underlying booleans in `workflowStore` are preserved so the chat request
 * payload to the backend is unchanged — only the operator-facing UI is simplified.
 */

import React from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import RadioGroup from '@cloudscape-design/components/radio-group';
import Alert from '@cloudscape-design/components/alert';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useWorkflowStore } from '../store/workflowStore';

type Mode = 'manual' | 'supervised' | 'full_auto';

function deriveMode(smart: boolean, full: boolean): Mode {
  if (smart && full) return 'full_auto';
  if (smart) return 'supervised';
  return 'manual';
}

export function WorkflowSelector() {
  const {
    smartWorkflowsEnabled,
    fullAutomationEnabled,
    setSmartWorkflows,
    setFullAutomation,
  } = useWorkflowStore();

  const mode = deriveMode(smartWorkflowsEnabled, fullAutomationEnabled);

  const setMode = (next: Mode) => {
    if (next === 'manual') {
      setSmartWorkflows(false);
      setFullAutomation(false);
    } else if (next === 'supervised') {
      setSmartWorkflows(true);
      setFullAutomation(false);
    } else {
      setSmartWorkflows(true);
      setFullAutomation(true);
    }
  };

  return (
    <Container header={<Header variant="h3">Automation mode</Header>}>
      <SpaceBetween size="m">
        <RadioGroup
          value={mode}
          onChange={({ detail }) => setMode(detail.value as Mode)}
          items={[
            {
              value: 'manual',
              label: 'Manual',
              description: 'Agent investigates and answers only — no automated remediation runs.',
            },
            {
              value: 'supervised',
              label: 'Supervised',
              description:
                'Agent triggers the workflow, but every mutating step is gated by an approval card.',
            },
            {
              value: 'full_auto',
              label: 'Full automation',
              description:
                'Agent executes the entire workflow without per-step approval. Use only for trusted scenarios.',
            },
          ]}
        />

        {mode === 'full_auto' && (
          <Alert type="warning" header="Full automation enabled">
            All workflow steps will execute without per-step confirmation.
            Per-customer auto-triage opt-in still applies on the DevOps dashboard.
          </Alert>
        )}
        {mode === 'supervised' && (
          <Alert type="info" header="Supervised mode">
            You'll be prompted to approve each mutating step. Investigation and
            knowledge-base lookups run automatically; remediation, verification, and
            closure require your approval.
          </Alert>
        )}
        {mode === 'manual' && (
          <Alert type="info" header="Manual mode">
            Smart workflows are off — chat with the agents to investigate. Switch to
            Supervised to enable alarm-triggered automation.
          </Alert>
        )}
      </SpaceBetween>
    </Container>
  );
}
