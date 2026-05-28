// frontend/src/components/DevOpsCapabilityCard.tsx
/**
 * DevOps Agent — empty-state primer.
 *
 * Static, content-only React component. Renders inside the Investigations or
 * Recommendations panel of the DevOps dashboard when there are zero rows for
 * the currently selected customer (typical case: a freshly onboarded account
 * whose initial evaluation hasn't produced output yet).
 *
 * Once real rows arrive the parent renders the row list instead; this card
 * remains accessible via a "How does this work?" link in the panel header.
 *
 * Content drawn from the AWS DevOps Agent User Guide (pgs. 82–98 Working with
 * DevOps Agent; pgs. 88–90 Recommendation structure). No API calls, no demo
 * data, no per-customer state beyond the {accountName} interpolation.
 */
import React from 'react';
import Box from '@cloudscape-design/components/box';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Link from '@cloudscape-design/components/link';

export interface DevOpsCapabilityCardProps {
  /** Variant — controls the "How items appear here" footer wording. */
  variant: 'investigations' | 'recommendations';
  /** Customer account name interpolated into the footer/link copy. */
  accountName?: string;
  /** Optional handler invoked when the user clicks "Try in chat".
   * Receives a pre-filled prompt suitable for `chatStore.setInputValue`. */
  onTryInChat?: (prompt: string) => void;
}

const CAPABILITIES: Array<string> = [
  'Investigates CloudWatch alarms automatically and produces a root-cause narrative with supporting evidence.',
  'Recommends improvements across observability, infrastructure, governance, and code optimization — categorized and prioritized.',
  'Answers natural-language questions about your application topology and dependencies.',
];

export function DevOpsCapabilityCard({
  variant,
  accountName,
  onTryInChat,
}: DevOpsCapabilityCardProps) {
  const footer =
    variant === 'investigations'
      ? 'Auto-created when CloudWatch alarms fire, or started manually with the button above.'
      : 'Refreshed weekly; an initial evaluation runs at customer onboarding.';

  const tryInChatPrompt = accountName
    ? `Show me the application topology for ${accountName}`
    : 'Show me the application topology for this customer';

  return (
    <Box padding="s">
      <SpaceBetween size="xs">
        <Box variant="strong">
          AWS DevOps Agent investigates incidents and proposes operational improvements.
        </Box>
        <Box>
          <ul style={{ paddingLeft: '1.2em', margin: 0 }}>
            {CAPABILITIES.map((c, i) => (
              <li key={i}>
                <Box variant="span">{c}</Box>
              </li>
            ))}
          </ul>
        </Box>
        <Box variant="small" color="text-body-secondary">
          {footer}
        </Box>
        {onTryInChat && (
          <Link
            onFollow={(e) => {
              e.preventDefault();
              onTryInChat(tryInChatPrompt);
            }}
          >
            Try in chat: {tryInChatPrompt}
          </Link>
        )}
      </SpaceBetween>
    </Box>
  );
}
