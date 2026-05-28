// frontend/src/components/IncidentBriefCard.tsx
/**
 * Compact "Incident Brief" rendered above the RemediationPlanEditor on every
 * remediation approval gate. Answers three questions at a glance:
 *   - What happened? (alarm, customer account, region, severity, timing)
 *   - What is the probable cause? (1-line summary)
 *   - What evidence did the agent rely on? (collapsible list of tool calls)
 *   - What will the proposed fix touch? (blast-radius preview from curated_steps)
 *
 * Data sources, in order of preference:
 *   1. Structured fields on the `Approval` payload (`probable_cause`, `evidence`,
 *      `affected_resources`, `risk_tier`, `alarm_*`) when the backend supplies them.
 *   2. The most recent agent ChatMessage (probable cause fallback).
 *   3. Client-side regex parsing of `curated_steps` for blast-radius (kind/id pairs).
 *   4. `chatStore.thinkingSteps` from the most recent agent message, filtered to
 *      tool calls/results, for the evidence list.
 *
 * All Cloudscape primitives. Reads from existing stores — no new endpoints, no
 * new dependencies. The card renders a single Container with a SpaceBetween of
 * sections; missing data gracefully degrades sections rather than the whole card.
 */

import React from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Link from '@cloudscape-design/components/link';
import { useChatStore } from '../store/chatStore';
import { useAccountStore } from '../store/accountStore';
import { parseAwsCommand } from '../utils/awsCommandParser';
import type {
  Approval,
  ApprovalEvidence,
  AffectedResource,
  ChatMessage,
  ThinkingStep,
} from '../types';

interface Props {
  approval: Approval;
}

// ─── Helpers ──────────────────────────────────────────────────────────────────

function severityColor(sev?: string): 'red' | 'blue' | 'grey' | 'green' {
  const s = (sev || '').toUpperCase();
  if (s === 'CRITICAL' || s === 'HIGH') return 'red';
  if (s === 'MEDIUM') return 'blue';
  if (s === 'LOW') return 'green';
  return 'grey';
}

function riskTierIndicator(tier?: 'low' | 'medium' | 'high') {
  if (!tier) return null;
  const map = {
    low: { type: 'success' as const, label: 'Low risk' },
    medium: { type: 'warning' as const, label: 'Medium risk' },
    high: { type: 'error' as const, label: 'High risk' },
  };
  const m = map[tier];
  return <StatusIndicator type={m.type}>{m.label}</StatusIndicator>;
}

/**
 * Derive `AffectedResource[]` from the planned commands when the backend hasn't
 * supplied a structured `affected_resources` list. Best-effort, conservative.
 */
function deriveAffectedResources(curatedSteps?: string[]): AffectedResource[] {
  if (!curatedSteps || curatedSteps.length === 0) return [];
  const out: AffectedResource[] = [];
  const seen = new Set<string>();
  for (const cmd of curatedSteps) {
    const parsed = parseAwsCommand(cmd);
    for (const id of parsed.resourceIds) {
      const kind = parsed.service || 'resource';
      const key = `${kind}::${id}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({ kind, id, region: parsed.region });
    }
  }
  return out;
}

/** Pull a one-line probable cause from the most recent agent message text.
 *  Skips messages that are the workflow-trigger lead-in stub — those carry no
 *  diagnostic content; the alarm analysis lives in the earlier agent turn (if any)
 *  or in the structured `approval.probable_cause` field when the backend supplies it. */
function deriveProbableCauseFromChat(messages: ChatMessage[]): string {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.sender !== 'agent') continue;
    if (m.workflowTriggered && (m.content || '').startsWith('Workflow started')) continue;
    const text = (m.content || '').trim();
    if (!text) continue;
    // Take the first non-heading, non-empty line that's not a code fence.
    const lines = text.split('\n');
    for (const raw of lines) {
      const line = raw.replace(/^[#*\s>-]+/, '').trim();
      if (!line) continue;
      if (line.startsWith('```')) continue;
      if (line.length < 12) continue;
      // Truncate to a sensible single line
      return line.length > 220 ? line.slice(0, 220) + '…' : line;
    }
  }
  return '';
}

/** Convert thinking steps into evidence items, de-duplicated by tool name. */
function deriveEvidenceFromThinking(messages: ChatMessage[]): ApprovalEvidence[] {
  const out: ApprovalEvidence[] = [];
  const seen = new Set<string>();
  // Walk most recent agent messages until we find some thinking steps. Note: the
  // workflow-trigger lead-in message carries the alarm-investigation thinking
  // steps from MainAppPage's getAndClearThinkingData() — so we DO want its
  // thinkingSteps for evidence (just not its terse content for probable cause).
  for (let i = messages.length - 1; i >= 0 && out.length < 8; i--) {
    const m = messages[i];
    if (m.sender !== 'agent') continue;
    const steps: ThinkingStep[] = m.thinkingSteps || [];
    for (const step of steps) {
      if (step.type !== 'tool_call' && step.type !== 'tool_result') continue;
      const toolName = step.toolName || step.agentName || '';
      const key = `${toolName}::${step.message?.slice(0, 60) || ''}`;
      if (seen.has(key)) continue;
      seen.add(key);
      let kind: ApprovalEvidence['type'] = 'other';
      const tn = toolName.toLowerCase();
      if (tn.includes('cloudwatch') || tn.includes('metric') || tn.includes('alarm')) kind = 'metric';
      else if (tn.includes('log')) kind = 'log';
      else if (tn.includes('kb') || tn.includes('knowledge') || tn.includes('search')) kind = 'kb';
      else if (tn.includes('runbook') || tn.includes('skill')) kind = 'runbook';
      else if (tn.includes('describe') || tn.includes('list') || tn.includes('get')) kind = 'resource';
      const label = step.message?.length ? step.message : toolName || 'Tool call';
      out.push({ type: kind, label: label.length > 200 ? label.slice(0, 200) + '…' : label });
      if (out.length >= 12) break;
    }
    if (out.length > 0) break; // Use only the most recent message's evidence
  }
  return out;
}

// ─── Component ────────────────────────────────────────────────────────────────

export function IncidentBriefCard({ approval }: Props) {
  const messages = useChatStore((s) => s.messages);
  const { selectedAccount } = useAccountStore();

  // Structured fields preferred; fallbacks computed lazily.
  const probableCause =
    (approval.probable_cause && approval.probable_cause.trim()) ||
    deriveProbableCauseFromChat(messages);

  const evidence: ApprovalEvidence[] =
    (approval.evidence && approval.evidence.length > 0 && approval.evidence) ||
    deriveEvidenceFromThinking(messages);

  const affected: AffectedResource[] =
    (approval.affected_resources && approval.affected_resources.length > 0 && approval.affected_resources) ||
    deriveAffectedResources(approval.curated_steps);

  const alarmName = approval.alarm_name || '';
  const alarmRegion = approval.alarm_region || '';
  const alarmSeverity = approval.alarm_severity || '';
  const alarmStartedAt = approval.alarm_started_at || '';

  const customerName =
    selectedAccount?.name || (selectedAccount?.id === 'default' ? 'MSP (default)' : selectedAccount?.id || '');
  const accountId = selectedAccount?.account_id || (selectedAccount?.id === 'default' ? '' : selectedAccount?.id || '');

  return (
    <Container
      header={
        <Header
          variant="h3"
          description="Read this brief before approving. The agent's reasoning, evidence, and the resources your fix will touch."
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {alarmSeverity && <Badge color={severityColor(alarmSeverity)}>{alarmSeverity}</Badge>}
              {riskTierIndicator(approval.risk_tier)}
            </SpaceBetween>
          }
        >
          Incident brief
        </Header>
      }
    >
      <SpaceBetween size="m">
        {/* What happened — alarm + customer context */}
        <ColumnLayout columns={2} variant="text-grid">
          <div>
            <Box variant="awsui-key-label">Alarm</Box>
            <Box>{alarmName || '—'}</Box>
          </div>
          <div>
            <Box variant="awsui-key-label">Customer</Box>
            <Box>{customerName || '—'}</Box>
          </div>
          <div>
            <Box variant="awsui-key-label">Account</Box>
            <Box>{accountId || '—'}</Box>
          </div>
          <div>
            <Box variant="awsui-key-label">Region</Box>
            <Box>{alarmRegion || '—'}</Box>
          </div>
          {alarmStartedAt && (
            <div>
              <Box variant="awsui-key-label">Started</Box>
              <Box>{alarmStartedAt}</Box>
            </div>
          )}
        </ColumnLayout>

        {/* Probable cause */}
        {probableCause && (
          <div>
            <Box variant="awsui-key-label">Probable cause</Box>
            <Box variant="p">{probableCause}</Box>
          </div>
        )}

        {/* Blast radius preview */}
        <div>
          <Box variant="awsui-key-label">Blast radius</Box>
          {affected.length === 0 ? (
            <Box color="text-body-secondary" variant="small">
              Could not infer affected resources from the planned commands. Review each command below before approving.
            </Box>
          ) : (
            <SpaceBetween size="xxs">
              <Box variant="small" color="text-body-secondary">
                {affected.length} resource{affected.length === 1 ? '' : 's'} will be touched
                {(() => {
                  const regions = Array.from(new Set(affected.map((r) => r.region).filter(Boolean))) as string[];
                  return regions.length > 0 ? ` in ${regions.join(', ')}` : '';
                })()}
                .
              </Box>
              <SpaceBetween direction="horizontal" size="xs">
                {affected.slice(0, 5).map((r, idx) => (
                  <Badge key={`${r.kind}-${r.id}-${idx}`} color="blue">
                    {r.kind}: {r.id}
                  </Badge>
                ))}
                {affected.length > 5 && (
                  <Box variant="small" color="text-body-secondary">
                    +{affected.length - 5} more
                  </Box>
                )}
              </SpaceBetween>
            </SpaceBetween>
          )}
        </div>

        {/* Agent confidence */}
        {approval.confidence_score != null && (
          <div>
            <Box variant="awsui-key-label">Agent confidence</Box>
            <StatusIndicator type={approval.confidence_score >= 70 ? 'success' : approval.confidence_score >= 40 ? 'warning' : 'error'}>
              {approval.confidence_score >= 70 ? 'High' : approval.confidence_score >= 40 ? 'Medium' : 'Low'} ({approval.confidence_score}%)
            </StatusIndicator>
          </div>
        )}

        {/* Evidence — collapsed by default */}
        {evidence.length > 0 && (
          <ExpandableSection
            headerText={`Evidence (${evidence.length})`}
            variant="footer"
          >
            <SpaceBetween size="xxs">
              {evidence.map((ev, idx) => (
                <Box key={idx} variant="small">
                  <Badge color="grey">{ev.type}</Badge>{' '}
                  {ev.source_url ? (
                    <Link href={ev.source_url} external>
                      {ev.label}
                    </Link>
                  ) : (
                    <span>{ev.label}</span>
                  )}
                </Box>
              ))}
            </SpaceBetween>
          </ExpandableSection>
        )}

        {/* Rollback plan — collapsed by default */}
        {approval.rollback_steps && approval.rollback_steps.length > 0 && (
          <ExpandableSection headerText="Rollback plan" variant="footer">
            <SpaceBetween size="xxs">
              {approval.rollback_steps.map((cmd, idx) => (
                <Box key={idx} variant="code" fontSize="body-s">{cmd}</Box>
              ))}
            </SpaceBetween>
          </ExpandableSection>
        )}

        {/* Similar past incidents — collapsed by default */}
        {approval.similar_incidents && approval.similar_incidents.length > 0 && (
          <ExpandableSection headerText={`Similar incidents (${approval.similar_incidents.length})`} variant="footer">
            <SpaceBetween size="xxs">
              {approval.similar_incidents.map((inc, idx) => (
                <Box key={idx} variant="small">
                  <strong>{inc.date}</strong> — {inc.alarm}: {inc.resolution}
                </Box>
              ))}
            </SpaceBetween>
          </ExpandableSection>
        )}
      </SpaceBetween>
    </Container>
  );
}
