// frontend/src/components/MessageDisplay.tsx
/**
 * Chat message rendering module.
 *
 * Exports two components:
 *
 * **`MessageDisplay`** — renders a single completed `ChatMessage` using a
 * Cloudscape `ChatBubble`. User messages use an outgoing bubble; agent
 * messages use an incoming gen-AI bubble with:
 * - One or more agent-type `Badge` labels (resolved via `AGENT_DISPLAY`).
 * - A response-time indicator.
 * - A clickable workflow badge that re-opens the `WorkflowPanel`.
 * - A collapsed `ThinkingLine` showing how long the agent reasoned, expandable
 *   to the full step history and routing decision.
 *
 * **`StreamingIndicator`** — a live `ChatBubble` shown only while `isStreaming`
 * is true in `chatStore`. Displays the real-time thinking steps and partial
 * response text as SSE tokens arrive. Hidden automatically when streaming ends.
 *
 * **`ThinkingLine`** (internal) — a compact collapsible row that shows the
 * latest thinking step as a cycling italic summary. Expanding it reveals all
 * accumulated steps with `StatusIndicator` icons and a routing-decision
 * `KeyValuePairs` panel. Text transitions use a short CSS opacity fade to
 * avoid jarring updates during rapid SSE bursts.
 *
 * Agent display config (`AGENT_DISPLAY`) maps lowercase agent keys to their
 * human-readable label and badge color. Unknown agents fall back to a grey
 * badge using the raw agent string.
 */

import React, { useState, useEffect, useRef } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import ChatBubble from '@cloudscape-design/chat-components/chat-bubble';
import Avatar from '@cloudscape-design/chat-components/avatar';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs';
import Spinner from '@cloudscape-design/components/spinner';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import { useWorkflowStore } from '../store/workflowStore';
import { useChatStore } from '../store/chatStore';
import type { ChatMessage, ThinkingStep, RoutingDecision } from '../types';
import { InvestigationResults } from './InvestigationResults';

// ─── Agent display config ─────────────────────────────────────────────────────

const AGENT_DISPLAY: Record<string, {
  label: string;
  color: 'blue' | 'green' | 'red' | 'grey' | 'severity-low' | 'severity-medium' | 'severity-high' | 'severity-critical';
}> = {
  cloudwatch:  { label: 'CloudWatch',     color: 'blue' },
  security:    { label: 'Security Hub',   color: 'red' },
  cost:        { label: 'Cost Explorer',  color: 'green' },
  advisor:     { label: 'Trusted Advisor', color: 'green' },
  jira:        { label: 'Jira',           color: 'red' },
  knowledge:   { label: 'Knowledge',      color: 'blue' },
  devops:      { label: 'DevOps Agent',   color: 'severity-medium' },
  supervisor:  { label: 'Supervisor',     color: 'grey' },
  error:       { label: 'Error',          color: 'red' },
};

function getAgentDisplay(agentType?: string) {
  if (!agentType) return null;
  const key = agentType.toLowerCase().replace(/[^a-z]/g, '');
  return AGENT_DISPLAY[key] || { label: agentType, color: 'grey' as const };
}

function getMultiAgentDisplays(agentType?: string) {
  if (!agentType) return [];
  return agentType.split(',')
    .map(a => a.trim())
    .filter(Boolean)
    .map(getAgentDisplay)
    .filter((d): d is NonNullable<typeof d> => d !== null);
}

// ─── Thinking step helpers ────────────────────────────────────────────────────

function stepToStatusType(step: ThinkingStep): 'success' | 'in-progress' | 'pending' | 'error' {
  return step.status;
}

// ─── ThinkingLine component ────────────────────────────────────────────────────
// Single compact cycling line showing the current agent thought.
// Expands to show full step history with markdown and routing decision.

interface ThinkingLineProps {
  steps: ThinkingStep[];
  routingDecision?: RoutingDecision | null;
  isStreaming?: boolean;
  streamingStage?: string;   // fallback text when no steps yet
  responseTimeMs?: number;   // for completed messages: shows "Thought for Xs"
}

function ThinkingLine({
  steps,
  routingDecision,
  isStreaming = false,
  streamingStage = '',
  responseTimeMs,
}: ThinkingLineProps) {
  const [expanded, setExpanded] = useState(false);
  const [textVisible, setTextVisible] = useState(true);

  // Derive the current cycling text
  const latestStep = steps[steps.length - 1];
  const rawText = isStreaming
    ? (latestStep?.message || streamingStage || 'Processing...')
    : (responseTimeMs !== undefined
        ? `Thought for ${(responseTimeMs / 1000).toFixed(1)}s`
        : (latestStep?.message || ''));

  // Debounce displayed text during streaming to max 1 update per 2 seconds,
  // reducing cognitive load from rapid SSE bursts.
  const [displayedText, setDisplayedText] = useState(rawText);
  const lastUpdateRef = useRef(Date.now());
  const pendingRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!isStreaming) {
      setDisplayedText(rawText);
      return;
    }
    const now = Date.now();
    const elapsed = now - lastUpdateRef.current;
    if (elapsed >= 2000) {
      setDisplayedText(rawText);
      lastUpdateRef.current = now;
    } else if (!pendingRef.current) {
      pendingRef.current = setTimeout(() => {
        setDisplayedText(rawText);
        lastUpdateRef.current = Date.now();
        pendingRef.current = null;
      }, 2000 - elapsed);
    }
    return () => { if (pendingRef.current) { clearTimeout(pendingRef.current); pendingRef.current = null; } };
  }, [rawText, isStreaming]);

  const currentText = displayedText;

  // Fade transition when cycling text changes
  const prevTextRef = useRef(currentText);
  useEffect(() => {
    if (currentText !== prevTextRef.current) {
      setTextVisible(false);
      const t = setTimeout(() => setTextVisible(true), 60);
      prevTextRef.current = currentText;
      return () => clearTimeout(t);
    }
  }, [currentText]);

  // Build routing KV items from routingDecision or derive from steps
  const agentSwitchStep = steps.find(s => s.type === 'agent_switch');
  const derivedAgent = agentSwitchStep?.agentName;
  const derivedReason = agentSwitchStep?.routingReason || routingDecision?.routingReason || '';
  const otherAgents = steps
    .filter(s => s.type === 'agent_switch' && s.agentName !== derivedAgent)
    .map(s => s.agentName)
    .filter(Boolean)
    .join(', ');

  const effectiveAgent = routingDecision?.selectedAgent || derivedAgent || '';
  const effectiveReason = routingDecision?.routingReason || derivedReason;
  const effectiveQuery = routingDecision?.queryType || '';
  const effectiveAlternatives = routingDecision?.alternativeAgents || otherAgents || '';
  const showRouting = !!(effectiveAgent || effectiveReason || effectiveQuery);

  const kvItems = showRouting ? [
    ...(effectiveQuery ? [{ label: 'Query', value: effectiveQuery }] : []),
    ...(effectiveAgent ? [{
      label: 'Routed to',
      value: (
        <StatusIndicator type="success">
          {getAgentDisplay(effectiveAgent)?.label || effectiveAgent}
        </StatusIndicator>
      ),
    }] : []),
    ...(effectiveReason ? [{
      label: 'Why',
      value: <Box color="text-body-secondary" fontSize="body-s">"{effectiveReason}"</Box>,
    }] : []),
    ...(effectiveAlternatives ? [{ label: 'Also considered', value: effectiveAlternatives }] : []),
  ] : [];

  if (!currentText && steps.length === 0 && !showRouting && !isStreaming) return null;

  const handleToggle = () => setExpanded(e => !e);
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      handleToggle();
    }
  };

  return (
    <Box>
      {/* Single cycling line — always visible */}
      <div
        role="button"
        tabIndex={0}
        aria-expanded={expanded}
        onClick={handleToggle}
        onKeyDown={handleKeyDown}
        style={{ display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer', userSelect: 'none' }}
      >
        {isStreaming ? (
          <Spinner size="normal" />
        ) : (
          <Box color="text-body-secondary" fontSize="body-s" display="inline">●</Box>
        )}
        <span
          style={{
            flex: 1,
            minWidth: 0,
            overflow: 'hidden',
            whiteSpace: 'nowrap',
            textOverflow: 'ellipsis',
            fontStyle: 'italic',
            fontSize: '12px',
            color: 'var(--color-text-body-secondary, #5f6b7a)',
            opacity: textVisible ? 1 : 0,
            transition: 'opacity 0.2s ease',
          }}
        >
          {currentText}
        </span>
        <Box color="text-body-secondary" fontSize="body-s" display="inline">
          {expanded ? '▲' : '▼'}
        </Box>
      </div>

      {/* Expanded detail — full step list + routing decision */}
      {expanded && (
        <Box margin={{ top: 'xs', left: 'l' }}>
          <SpaceBetween size="xs">
            {steps.map((step) => (
              <div key={step.id} style={{ display: 'flex', gap: '8px', alignItems: 'flex-start' }}>
                <StatusIndicator type={stepToStatusType(step)}>{''}</StatusIndicator>
                <Box color="text-body-secondary" fontSize="body-s">
                  <ReactMarkdown
                    remarkPlugins={[remarkGfm]}
                    components={{ p: ({ children }) => <span>{children}</span> }}
                  >
                    {step.message}
                  </ReactMarkdown>
                </Box>
              </div>
            ))}

            {/* Live spinner row at bottom when streaming */}
            {isStreaming && (
              <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
                <Spinner size="normal" />
                <Box color="text-status-info" fontSize="body-s">Processing...</Box>
              </div>
            )}

            {/* Routing decision */}
            {kvItems.length > 0 && (
              <Box margin={{ top: 'xs' }}>
                <Box color="text-body-secondary" fontSize="body-s" fontWeight="bold" margin={{ bottom: 'xxs' }}>
                  Routing decision
                </Box>
                <KeyValuePairs columns={1} items={kvItems} />
              </Box>
            )}
          </SpaceBetween>
        </Box>
      )}
    </Box>
  );
}

// ─── ReasoningPanel ───────────────────────────────────────────────────────────
// For *completed* agent messages: renders an ExpandableSection titled
// "Reasoning steps (N)" listing every captured ThinkingStep with agent + tool
// + routing reason — no ellipsis truncation, no cycling. Closed by default.

interface ReasoningPanelProps {
  steps: ThinkingStep[];
  routingDecision?: RoutingDecision | null;
  responseTimeMs?: number;
}

function ReasoningPanel({ steps, routingDecision, responseTimeMs }: ReasoningPanelProps) {
  const agentSwitchStep = steps.find((s) => s.type === 'agent_switch');
  const derivedAgent = agentSwitchStep?.agentName;
  const derivedReason = agentSwitchStep?.routingReason || routingDecision?.routingReason || '';
  const otherAgents = steps
    .filter((s) => s.type === 'agent_switch' && s.agentName !== derivedAgent)
    .map((s) => s.agentName)
    .filter(Boolean)
    .join(', ');

  const effectiveAgent = routingDecision?.selectedAgent || derivedAgent || '';
  const effectiveReason = routingDecision?.routingReason || derivedReason;
  const effectiveQuery = routingDecision?.queryType || '';
  const effectiveAlternatives = routingDecision?.alternativeAgents || otherAgents || '';
  const showRouting = !!(effectiveAgent || effectiveReason || effectiveQuery);

  const kvItems = showRouting
    ? [
        ...(effectiveQuery ? [{ label: 'Query', value: effectiveQuery }] : []),
        ...(effectiveAgent
          ? [
              {
                label: 'Routed to',
                value: (
                  <StatusIndicator type="success">
                    {getAgentDisplay(effectiveAgent)?.label || effectiveAgent}
                  </StatusIndicator>
                ),
              },
            ]
          : []),
        ...(effectiveReason
          ? [
              {
                label: 'Why',
                value: (
                  <Box color="text-body-secondary" fontSize="body-s">
                    "{effectiveReason}"
                  </Box>
                ),
              },
            ]
          : []),
        ...(effectiveAlternatives
          ? [{ label: 'Also considered', value: effectiveAlternatives }]
          : []),
      ]
    : [];

  if (steps.length === 0 && !showRouting && responseTimeMs === undefined) return null;

  const headerText =
    steps.length > 0 ? `Reasoning steps (${steps.length})` : 'Reasoning';
  const headerDescription =
    responseTimeMs !== undefined ? `Thought for ${(responseTimeMs / 1000).toFixed(1)}s` : undefined;

  return (
    <ExpandableSection variant="footer" headerText={headerText} headerDescription={headerDescription}>
      <SpaceBetween size="xs">
        {steps.map((step) => {
          const labelParts: string[] = [];
          if (step.agentName) labelParts.push(getAgentDisplay(step.agentName)?.label || step.agentName);
          if (step.toolName) labelParts.push(step.toolName);
          const labelText = labelParts.join(' · ');
          return (
            <div key={step.id} style={{ display: 'flex', gap: '8px', alignItems: 'flex-start' }}>
              <StatusIndicator type={stepToStatusType(step)}>{''}</StatusIndicator>
              <Box color="text-body-secondary" fontSize="body-s">
                {labelText && (
                  <Box display="inline" fontWeight="bold" color="text-body-secondary">
                    [{labelText}]{' '}
                  </Box>
                )}
                <ReactMarkdown
                  remarkPlugins={[remarkGfm]}
                  components={{ p: ({ children }) => <span>{children}</span> }}
                >
                  {step.message}
                </ReactMarkdown>
              </Box>
            </div>
          );
        })}

        {kvItems.length > 0 && (
          <Box margin={{ top: 'xs' }}>
            <Box color="text-body-secondary" fontSize="body-s" fontWeight="bold" margin={{ bottom: 'xxs' }}>
              Routing decision
            </Box>
            <KeyValuePairs columns={1} items={kvItems} />
          </Box>
        )}
      </SpaceBetween>
    </ExpandableSection>
  );
}

// ─── StreamingChatBubble ──────────────────────────────────────────────────────
// Shown while a response is being generated. Displays live thinking steps
// and partial response text as they stream in.

export function StreamingIndicator() {
  const {
    isStreaming,
    streamingContent,
    streamingAgent,
    streamingStage,
    streamingThinkingSteps,
    streamingRoutingDecision,
  } = useChatStore();
  if (!isStreaming) return null;

  const agentDisplays = getMultiAgentDisplays(streamingAgent);
  const currentAgentDisplay = agentDisplays.length > 0 ? agentDisplays[agentDisplays.length - 1] : null;

  return (
    <div aria-live="polite" aria-atomic={false}>
    <ChatBubble
      type="incoming"
      avatar={
        <Avatar
          color="gen-ai"
          iconName="gen-ai"
          tooltipText={currentAgentDisplay?.label || 'Agent'}
          ariaLabel={currentAgentDisplay?.label || 'Agent'}
        />
      }
      ariaLabel="Agent is processing your request"
      actions={
        <SpaceBetween direction="horizontal" size="xs">
          {agentDisplays.map((display, idx) => (
            <Badge key={idx} color={display.color}>{display.label}</Badge>
          ))}
        </SpaceBetween>
      }
    >
      <SpaceBetween size="s">
        {/* Compact cycling thinking line — shows current step, expands to full history */}
        <ThinkingLine
          steps={streamingThinkingSteps}
          routingDecision={streamingRoutingDecision}
          isStreaming={true}
          streamingStage={streamingStage}
        />

        {/* Response content — shown once tokens start arriving */}
        {streamingContent && (
          <Box variant="p">
            <ReactMarkdown remarkPlugins={[remarkGfm]}>
              {streamingContent}
            </ReactMarkdown>
          </Box>
        )}
      </SpaceBetween>
    </ChatBubble>
    </div>
  );
}

// ─── MessageDisplay ───────────────────────────────────────────────────────────

interface MessageDisplayProps {
  message: ChatMessage;
}

export function MessageDisplay({ message }: MessageDisplayProps) {
  const isUser = message.sender === 'user';
  const isError = message.agentType?.toLowerCase().includes('error');
  const { openWorkflowPanel } = useWorkflowStore();

  const agentDisplays = getMultiAgentDisplays(message.agentType);
  const primaryAgent = agentDisplays.length > 0 ? agentDisplays[agentDisplays.length - 1] : null;

  const handleWorkflowBadgeClick = () => {
    if (message.workflowId) {
      openWorkflowPanel(message.workflowId, message.isAutomated || false);
    }
  };

  // Build actions (badges) shown on agent messages
  const renderActions = () => {
    if (isUser) return undefined;

    const items: React.ReactNode[] = [];

    // Agent type badge(s)
    agentDisplays.forEach((display, idx) => {
      items.push(
        <Badge key={`agent-${idx}`} color={isError ? 'red' : display.color}>
          {display.label}
        </Badge>
      );
    });

    // Response time
    if (message.responseTimeMs !== undefined) {
      const secs = (message.responseTimeMs / 1000).toFixed(1);
      items.push(
        <Box key="time" color="text-body-secondary" fontSize="body-s" display="inline">
          {secs}s
        </Box>
      );
    }

    // Workflow badge (clickable)
    if (message.workflowTriggered && message.workflowId) {
      items.push(
        <span
          key="workflow"
          onClick={handleWorkflowBadgeClick}
          style={{ cursor: 'pointer' }}
          title="Click to view workflow details"
        >
          <Badge color={message.isAutomated ? 'green' : 'blue'}>
            {message.isAutomated ? 'Auto Workflow' : 'Manual Approval'}
          </Badge>
        </span>
      );
    }

    if (items.length === 0) return undefined;
    return (
      <SpaceBetween direction="horizontal" size="xs">
        {items}
      </SpaceBetween>
    );
  };

  if (isUser) {
    return (
      <ChatBubble
        type="outgoing"
        avatar={
          <Avatar
            color="default"
            iconName="user-profile"
            tooltipText="You"
            ariaLabel="You"
          />
        }
        ariaLabel="Your message"
      >
        <Box variant="p">{message.content}</Box>
      </ChatBubble>
    );
  }

  // Agent message
  return (
    <ChatBubble
      type="incoming"
      avatar={
        <Avatar
          color="gen-ai"
          iconName="gen-ai"
          tooltipText={primaryAgent?.label || 'Agent'}
          ariaLabel={primaryAgent?.label || 'Agent'}
        />
      }
      ariaLabel="Agent response"
      actions={renderActions()}
    >
      <SpaceBetween size="s">
        {/* Main response content with markdown rendering */}
        <Box variant="p">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>
            {message.content}
          </ReactMarkdown>
        </Box>

        {/* Reasoning panel (persisted after completion) — full step list with
            agent/tool labels and routing decision. No ellipsis truncation. */}
        {(message.thinkingSteps && message.thinkingSteps.length > 0) || message.routingDecision ? (
          <ReasoningPanel
            steps={message.thinkingSteps || []}
            routingDecision={message.routingDecision}
            responseTimeMs={message.responseTimeMs}
          />
        ) : null}

        {/* Sources — collapsed, shown when backend supplies them */}
        {message.sources && message.sources.length > 0 && (
          <ExpandableSection headerText={`Sources (${message.sources.length})`} variant="footer">
            <SpaceBetween size="xxs">
              {message.sources.map((src, idx) => (
                <Box key={idx} variant="small">
                  {src.url ? <a href={src.url} target="_blank" rel="noopener noreferrer">{src.label}</a> : src.label}
                </Box>
              ))}
            </SpaceBetween>
          </ExpandableSection>
        )}

        {/* Structured workflow results — inline expandable card */}
        {message.workflowResults && message.workflowResults.length > 0 && (
          <InvestigationResults results={message.workflowResults} />
        )}

        {/* Model identifier footer */}
        {message.model_id && (
          <Box variant="small" color="text-body-secondary" fontSize="body-s">
            Powered by {message.model_id}
          </Box>
        )}
      </SpaceBetween>
    </ChatBubble>
  );
}