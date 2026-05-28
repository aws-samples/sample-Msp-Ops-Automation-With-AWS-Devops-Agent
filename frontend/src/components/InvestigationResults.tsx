import React from 'react';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Box from '@cloudscape-design/components/box';
import type { WorkflowStepResult } from '../types';

interface InvestigationResultsProps {
  results: WorkflowStepResult[];
}

export function InvestigationResults({ results }: InvestigationResultsProps) {
  if (!results || results.length === 0) return null;

  const passed = results.filter((r) => r.status === 'completed').length;
  const failed = results.filter((r) => r.status === 'failed').length;
  const summary = `${results.length} steps: ${passed} passed${failed > 0 ? `, ${failed} failed` : ''}`;

  return (
    <ExpandableSection
      variant="footer"
      headerText={`Investigation Results — ${summary}`}
      defaultExpanded={failed > 0}
    >
      <SpaceBetween size="xs">
        {results.map((step) => (
          <ExpandableSection
            key={step.step_num}
            variant="footer"
            headerText={
              <StatusIndicator type={step.status === 'completed' ? 'success' : step.status === 'failed' ? 'error' : 'pending'}>
                Step {step.step_num}: {step.step_name}
              </StatusIndicator>
            }
          >
            <Box variant="code" fontSize="body-s">
              {step.result || 'No output'}
            </Box>
          </ExpandableSection>
        ))}
      </SpaceBetween>
    </ExpandableSection>
  );
}
