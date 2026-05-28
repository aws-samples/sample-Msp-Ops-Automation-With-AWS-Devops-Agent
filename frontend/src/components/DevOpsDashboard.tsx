// frontend/src/components/DevOpsDashboard.tsx
/**
 * Per-customer DevOps Agent dashboard. Renders inside the NavigationPanel
 * sidebar between the "Currently using" alert and the WorkflowSelector.
 *
 * Two sub-panels (Investigations, Recommendations) inside one outer
 * collapsible ExpandableSection. Hide-but-don't-remove: the operator can
 * collapse the whole thing when not actively triaging; collapse pauses
 * polling so the panel doesn't keep hitting aidevops:* every 30/60s.
 *
 * Each investigation row exposes:
 *   - Title link → chat hand-off pre-populated with taskId/executionId.
 *   - Triage button → kicks off the existing 5-step remediation workflow
 *     seeded with the agent's RCA + top recommendations, respecting the
 *     current Human-in-Loop / Full Automation mode in workflowStore.
 *   - Workflow correlation pill → shows the latest related workflow's
 *     status (in-progress / completed / failed) with click-through to
 *     the existing approval/progress UI.
 *
 * Auto-triage gate (Full-Auto only): when an investigation transitions to
 * COMPLETED and (a) Full Automation mode is on, (b) priority is CRITICAL or
 * HIGH, (c) the customer has opted in via the per-account toggle, the
 * dashboard fires Triage automatically. Same-alarm 30-min throttle is
 * enforced server-side. Failures surface as a flashbar with a "Triage
 * manually" CTA — no silent retries.
 *
 * Account isolation: every call passes the currently selected `accountName`.
 * Switching customers clears local row state before fetching the new one
 * so cust-A's data never flashes while cust-B loads.
 */
import React, { useEffect, useRef, useState } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Badge from '@cloudscape-design/components/badge';
import Link from '@cloudscape-design/components/link';
import ExpandableSection from '@cloudscape-design/components/expandable-section';
import Modal from '@cloudscape-design/components/modal';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Textarea from '@cloudscape-design/components/textarea';
import Select from '@cloudscape-design/components/select';
import Flashbar from '@cloudscape-design/components/flashbar';
import Spinner from '@cloudscape-design/components/spinner';
import Toggle from '@cloudscape-design/components/toggle';
import { apiClient } from '../services/api/apiClient';
import { useChatStore } from '../store/chatStore';
import { useWorkflowStore } from '../store/workflowStore';
import { DevOpsCapabilityCard } from './DevOpsCapabilityCard';

const INVESTIGATIONS_POLL_MS = 30_000;
const RECS_POLL_MS = 60_000;
const WORKFLOWS_POLL_MS = 30_000;
const EXPANDED_LS_KEY = 'msp.devopsDashboard.expanded';
const AUTO_TRIAGE_LS_PREFIX = 'msp.devopsDashboard.autoTriage.'; // suffix=accountName
const POLL_PAUSED_LS_KEY = 'msp.devopsDashboard.pollPaused';
const ARCHIVED_LS_PREFIX = 'msp.devopsDashboard.archived.';

interface BacklogTask {
  taskId: string;
  title: string;
  status?: string;
  priority?: string;
  taskType?: string;
  executionId?: string;
  createdAt?: string;
  description?: string;
}

const ALARM_DESC_PREFIX = 'Auto-created from CloudWatch alarm state change.';

function isAlarmTriggered(t: BacklogTask): boolean {
  return (t.description || '').trim().startsWith(ALARM_DESC_PREFIX);
}

interface Recommendation {
  recommendationId: string;
  title?: string;
  category?: string;
  priority?: string;
  status?: string;
  rationale?: string;
}

interface WorkflowCorrelation {
  workflow_id: string;
  task_id: string;
  started_at: string;
  updated_at?: string;
  mode: 'AUTO' | 'HIL';
  triggered_by: 'manual' | 'auto';
  status: 'in_progress' | 'completed' | 'failed';
}

interface FlashbarItem {
  id: string;
  type: 'error' | 'warning' | 'info' | 'success';
  header: string;
  content: string;
  dismissible?: boolean;
  onDismiss?: () => void;
}

interface DevOpsDashboardProps {
  accountName: string | null;
  /** True when the selected account has a customer-scoped Agent Space. */
  isCustomer: boolean;
}

const PRIORITY_ORDER = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'MINIMAL'];
const AUTO_TRIAGE_PRIORITY_FLOOR = new Set(['CRITICAL', 'HIGH']);

function priorityBadgeColor(priority?: string): 'red' | 'blue' | 'grey' | 'green' {
  const p = (priority || '').toUpperCase();
  if (p === 'CRITICAL') return 'red';
  if (p === 'HIGH') return 'red';
  if (p === 'MEDIUM') return 'blue';
  return 'grey';
}

function statusType(status?: string): 'success' | 'in-progress' | 'error' | 'stopped' | 'warning' {
  const s = (status || '').toUpperCase();
  if (s === 'COMPLETED') return 'success';
  if (s === 'IN_PROGRESS' || s === 'PENDING_TRIAGE' || s === 'PENDING_START') return 'in-progress';
  if (s === 'PENDING_CUSTOMER_APPROVAL') return 'warning';
  if (s === 'FAILED' || s === 'TIMED_OUT' || s === 'CANCELED' || s === 'CANCELLED') return 'error';
  return 'stopped';
}

function readLocalBool(key: string, fallback: boolean): boolean {
  try {
    const v = localStorage.getItem(key);
    if (v === '1') return true;
    if (v === '0') return false;
  } catch {}
  return fallback;
}

function writeLocalBool(key: string, value: boolean) {
  try {
    localStorage.setItem(key, value ? '1' : '0');
  } catch {}
}

// ═══ Main Component ════════════════════════════════════════════════════════

export function DevOpsDashboard({ accountName, isCustomer }: DevOpsDashboardProps) {
  const setInputValue = useChatStore((s) => s.setInputValue);
  const addMessage = useChatStore((s) => s.addMessage);
  const conversationId = useChatStore((s) => s.conversationId);

  // Workflow store hooks — used by Triage button + auto-triage gate. Reading
  // these *outside* the click handler so React re-renders the mode hint when
  // the operator flips the toggle in WorkflowSelector.
  const fullAutomationEnabled = useWorkflowStore((s) => s.fullAutomationEnabled);
  const openWorkflowPanel = useWorkflowStore((s) => s.openWorkflowPanel);
  const setPendingWorkflowId = useWorkflowStore((s) => s.setPendingWorkflowId);

  const [investigations, setInvestigations] = useState<BacklogTask[]>([]);
  const [recommendations, setRecommendations] = useState<Recommendation[]>([]);
  const [byPriority, setByPriority] = useState<Record<string, Recommendation[]>>({});
  const [workflowsByTask, setWorkflowsByTask] = useState<Record<string, WorkflowCorrelation>>({});
  const [loadingInv, setLoadingInv] = useState(false);
  const [loadingRecs, setLoadingRecs] = useState(false);
  const [showCapInv, setShowCapInv] = useState(false);
  const [showCapRecs, setShowCapRecs] = useState(false);
  const [showStartModal, setShowStartModal] = useState(false);
  const [errorInv, setErrorInv] = useState<string>('');
  const [errorRecs, setErrorRecs] = useState<string>('');
  const [flashItems, setFlashItems] = useState<FlashbarItem[]>([]);
  const [triagingTaskId, setTriagingTaskId] = useState<string>('');

  // Hide-but-don't-remove: localStorage-backed expand state. Default true on
  // first load; persisted across sessions per-browser. When collapsed,
  // polling pauses (no aidevops:* calls) and we cleanup intervals.
  const [expanded, setExpanded] = useState<boolean>(() => readLocalBool(EXPANDED_LS_KEY, true));

  // Operator-controlled polling pause. Distinct from the collapse-state pause:
  // engineers may want the dashboard visible (to read the current snapshot)
  // without the 30s/60s polling churn during incident storms.
  const [pollPaused, setPollPaused] = useState<boolean>(() => readLocalBool(POLL_PAUSED_LS_KEY, false));

  // Per-customer auto-triage opt-in. Stored in localStorage keyed by account
  // name (the long-lived account ID, not the friendly name) so a refresh
  // preserves operator intent. The Account record's `auto_triage_enabled`
  // would be a more durable home; that lives in a follow-up — this storage
  // location is enough for the demo and avoids a backend round-trip on
  // every dashboard mount.
  // nosemgrep: react-props-in-state -- accountName seeds the localStorage key, not the value; the useEffect below resyncs on account switch so the prop drives state correctly.
  const [autoTriageEnabled, setAutoTriageEnabled] = useState<boolean>(() =>
    accountName ? readLocalBool(AUTO_TRIAGE_LS_PREFIX + accountName, false) : false,
  );
  useEffect(() => {
    setAutoTriageEnabled(accountName ? readLocalBool(AUTO_TRIAGE_LS_PREFIX + accountName, false) : false);
  }, [accountName]);

  // nosemgrep: react-props-in-state -- accountName seeds the localStorage key only; archived IDs are persisted client-side and re-read on account change via the effect below.
  const [archivedTaskIds, setArchivedTaskIds] = useState<Set<string>>(() => {
    if (!accountName) return new Set();
    try {
      const raw = localStorage.getItem(ARCHIVED_LS_PREFIX + accountName);
      return raw ? new Set(JSON.parse(raw)) : new Set();
    } catch { return new Set(); }
  });

  const persistArchived = (next: Set<string>) => {
    setArchivedTaskIds(next);
    if (accountName) {
      try { localStorage.setItem(ARCHIVED_LS_PREFIX + accountName, JSON.stringify([...next])); } catch {}
    }
  };

  const activeInvestigations = investigations.filter(t => !archivedTaskIds.has(t.taskId));
  const archivedInvestigations = investigations.filter(t => archivedTaskIds.has(t.taskId));

  // Track previously-seen investigation statuses so we can detect *→COMPLETED
  // transitions for auto-triage (no fire on the first poll where a task is
  // already COMPLETED — that's not a transition we observed, so the gate
  // holds). Keyed by taskId.
  const prevStatusByTask = useRef<Record<string, string>>({});

  // Re-fetch on account change. Clearing local state first keeps the panel
  // empty during the gap between switching customers and the first response,
  // so cust-A's data never flashes while cust-B loads.
  useEffect(() => {
    setInvestigations([]);
    setRecommendations([]);
    setByPriority({});
    setWorkflowsByTask({});
    setErrorInv('');
    setErrorRecs('');
    prevStatusByTask.current = {};
    setArchivedTaskIds(() => {
      if (!accountName) return new Set();
      try {
        const raw = localStorage.getItem(ARCHIVED_LS_PREFIX + accountName);
        return raw ? new Set(JSON.parse(raw)) : new Set();
      } catch { return new Set(); }
    });
    if (!accountName || !isCustomer) return;
    if (!expanded) return; // Polling gated on expanded — no calls while hidden.
    if (pollPaused) {
      // Operator paused polling. Do an initial fetch on mount/account change so
      // the panel isn't blank, but skip the recurring intervals.
    }

    let cancelled = false;

    const fetchInv = async () => {
      setLoadingInv(true);
      try {
        const r = await apiClient.devopsListInvestigations(accountName);
        if (cancelled) return;
        const tasks = r.tasks || [];
        setInvestigations(tasks);
        setErrorInv(r.error || '');
        // Auto-triage detection: any task whose status flipped to COMPLETED
        // since the last poll and meets all gates fires Triage once.
        const prev = prevStatusByTask.current;
        const next: Record<string, string> = {};
        for (const t of tasks) {
          const status = (t.status || '').toUpperCase();
          next[t.taskId] = status;
          const wasNotCompleted = prev[t.taskId] && prev[t.taskId] !== 'COMPLETED';
          if (
            wasNotCompleted &&
            status === 'COMPLETED' &&
            fullAutomationEnabled &&
            autoTriageEnabled &&
            AUTO_TRIAGE_PRIORITY_FLOOR.has((t.priority || '').toUpperCase())
          ) {
            // Skip if a workflow already exists for this task (server is the
            // ultimate source of truth via the same-alarm throttle, but this
            // avoids a redundant POST when the dashboard is open in two tabs).
            if (!workflowsByTask[t.taskId]) {
              void fireTriage(t, 'auto');
            }
          }
        }
        prevStatusByTask.current = next;
      } catch (e: any) {
        if (!cancelled) setErrorInv(e?.message || 'Failed to load investigations');
      } finally {
        if (!cancelled) setLoadingInv(false);
      }
    };
    const fetchRecs = async () => {
      setLoadingRecs(true);
      try {
        const r = await apiClient.devopsListRecommendations(accountName);
        if (cancelled) return;
        setRecommendations(r.recommendations || []);
        setByPriority(r.by_priority || {});
        setErrorRecs(r.error || '');
      } catch (e: any) {
        if (!cancelled) setErrorRecs(e?.message || 'Failed to load recommendations');
      } finally {
        if (!cancelled) setLoadingRecs(false);
      }
    };
    const fetchWorkflows = async () => {
      try {
        const r = await apiClient.devopsInvestigationsWorkflows(accountName);
        if (cancelled) return;
        setWorkflowsByTask(r.by_task_id || {});
      } catch {
        /* swallow — pill simply hides until the next poll */
      }
    };

    fetchInv();
    fetchRecs();
    fetchWorkflows();
    if (pollPaused) {
      // Initial snapshot only — no recurring timers when paused.
      return () => {
        cancelled = true;
      };
    }
    const invTimer = setInterval(fetchInv, INVESTIGATIONS_POLL_MS);
    const recsTimer = setInterval(fetchRecs, RECS_POLL_MS);
    const wfTimer = setInterval(fetchWorkflows, WORKFLOWS_POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(invTimer);
      clearInterval(recsTimer);
      clearInterval(wfTimer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountName, isCustomer, expanded, pollPaused, fullAutomationEnabled, autoTriageEnabled]);

  // Auto-archive investigations whose workflow has completed or failed.
  useEffect(() => {
    if (!Object.keys(workflowsByTask).length) return;
    const toArchive: string[] = [];
    for (const [taskId, wf] of Object.entries(workflowsByTask)) {
      if ((wf.status === 'completed' || wf.status === 'failed') && !archivedTaskIds.has(taskId)) {
        toArchive.push(taskId);
      }
    }
    if (toArchive.length > 0) {
      const next = new Set(archivedTaskIds);
      toArchive.forEach(id => next.add(id));
      persistArchived(next);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workflowsByTask]);

  const handoffToChat = (prompt: string) => {
    // Pre-populate the chat input with a context-rich prompt the operator
    // can send as-is or edit. We do NOT auto-send — keeping the human in the
    // loop preserves the conversational tone described in the plan.
    setInputValue(prompt);
  };

  const fireTriage = async (
    task: BacklogTask,
    triggeredBy: 'manual' | 'auto',
  ) => {
    if (!accountName) return;
    setTriagingTaskId(task.taskId);
    try {
      const result = await apiClient.devopsTriageInvestigation(
        accountName,
        task.taskId,
        task.executionId || '',
        task.title,
        fullAutomationEnabled,
        triggeredBy,
        conversationId,
      );
      if (result.throttled) {
        const remainingMin = Math.ceil((result.remaining_seconds || 0) / 60);
        setFlashItems((prev) => [
          ...prev,
          {
            id: `throttle-${task.taskId}-${Date.now()}`,
            type: 'info',
            header: 'Auto-triage suppressed',
            content: `Same alarm was triaged in the last ${30 - remainingMin} min — manual Triage is still available.`,
            dismissible: true,
            onDismiss: () => {},
          },
        ]);
        return;
      }
      if (result.workflow_id) {
        // Surface the DevOps Agent's RCA + top recommendations in chat
        // BEFORE the first approval card lands. The operator now sees the
        // findings instead of being asked to "create a ticket" with no
        // context, and the message stays in the chat history so a follow-up
        // ("why is the deny policy there?") can reference it visually.
        const findingsParts: string[] = [];
        findingsParts.push(
          `**Triage started — ${task.title}**` +
            (result.alarm_name ? `\n\nAlarm: \`${result.alarm_name}\`` : ''),
        );
        if (result.rca_summary_md && result.rca_summary_md.trim()) {
          findingsParts.push(`**Root-cause analysis**\n\n${result.rca_summary_md.trim()}`);
        }
        if (result.top_recommendations && result.top_recommendations.length > 0) {
          const recLines = result.top_recommendations
            .slice(0, 5)
            .map((rec, i) => {
              const r = rec as Record<string, unknown>;
              const title = String(r.title || r.recommendationId || '').trim();
              const priority = String(r.priority || '').toUpperCase();
              const category = String(r.category || '').trim();
              const tag = [priority, category].filter(Boolean).join(' · ');
              return `${i + 1}. ${title}${tag ? ` _(${tag})_` : ''}`;
            })
            .filter((line) => line.length > 4);
          if (recLines.length > 0) {
            findingsParts.push(`**Top recommendations**\n\n${recLines.join('\n')}`);
          }
        }
        if (!result.rca_summary_md && (!result.top_recommendations || result.top_recommendations.length === 0)) {
          findingsParts.push(
            'DevOps Agent has not produced findings yet — Step 0 will run a fresh RCA before Jira ticket creation.',
          );
        }
        findingsParts.push(
          result.mode === 'AUTO'
            ? '_Mode: Full Automation — workflow will run end-to-end without per-step approval._'
            : '_Mode: Human-in-Loop — review the planned steps before each execution._',
        );
        addMessage({
          id: `triage-${result.workflow_id}-${Date.now()}`,
          content: findingsParts.join('\n\n'),
          sender: 'agent',
          agentType: 'devops',
          timestamp: new Date(),
          workflowId: result.workflow_id,
          workflowStep: 'Triage findings',
          isAutomated: result.mode === 'AUTO',
        });

        // Route into the existing approval / progress UI — no new component.
        // setPendingWorkflowId starts ApprovalCards polling (HIL); openWorkflowPanel
        // shows the panel itself with progress vs approvals based on mode.
        setPendingWorkflowId(result.workflow_id);
        openWorkflowPanel(result.workflow_id, result.mode === 'AUTO');
        // Refresh correlation map so the row's pill flips to in-progress on the
        // next render without waiting for the workflows poll.
        try {
          const r = await apiClient.devopsInvestigationsWorkflows(accountName);
          setWorkflowsByTask(r.by_task_id || {});
        } catch {}
      }
    } catch (e: any) {
      setFlashItems((prev) => [
        ...prev,
        {
          id: `triage-fail-${task.taskId}-${Date.now()}`,
          type: triggeredBy === 'auto' ? 'error' : 'warning',
          header: triggeredBy === 'auto' ? 'Auto-triage failed' : 'Triage failed',
          content:
            (e?.message || 'Workflow start failed') +
            (triggeredBy === 'auto' ? ' — review the alarm and triage manually.' : ''),
          dismissible: true,
          onDismiss: () => {},
        },
      ]);
    } finally {
      setTriagingTaskId('');
    }
  };

  // Dismiss handler is wired per-flash item below so React state updates correctly.
  const dismissFlash = (id: string) => setFlashItems((prev) => prev.filter((f) => f.id !== id));
  const flashbarItems = flashItems.map((f) => ({ ...f, onDismiss: () => dismissFlash(f.id) }));

  if (!accountName || !isCustomer) {
    // The dashboard is only meaningful for customer accounts (the MSP
    // "default" account has no Agent Space). Render nothing for MSP.
    return null;
  }

  const modeLabel = fullAutomationEnabled ? 'Full Automation' : 'Human-in-Loop';
  const modeHint = `Mode: ${modeLabel} — change in workflow selector.`;

  return (
    <ExpandableSection
      headerText={`DevOps Agent — ${accountName}`}
      headerDescription={modeHint}
      variant="container"
      expanded={expanded}
      onChange={({ detail }) => {
        setExpanded(detail.expanded);
        writeLocalBool(EXPANDED_LS_KEY, detail.expanded);
      }}
    >
      <SpaceBetween size="m">
        {flashbarItems.length > 0 && <Flashbar items={flashbarItems} />}

        {/* Severity heat strip + auto-refresh control. Per-severity counts
            come from `investigations` (computed live so they always reflect
            the latest snapshot). */}
        <Box padding={{ horizontal: 'xs' }}>
          <SpaceBetween direction="horizontal" size="m" alignItems="center">
            {(() => {
              const counts: Record<string, number> = { CRITICAL: 0, HIGH: 0, MEDIUM: 0 };
              for (const t of activeInvestigations) {
                const p = (t.priority || '').toUpperCase();
                if (counts[p] !== undefined) counts[p]++;
              }
              return (
                <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                  <StatusIndicator type={counts.CRITICAL > 0 ? 'error' : 'success'}>
                    {counts.CRITICAL} Critical
                  </StatusIndicator>
                  <StatusIndicator type={counts.HIGH > 0 ? 'warning' : 'success'}>
                    {counts.HIGH} High
                  </StatusIndicator>
                  <StatusIndicator type="info">{counts.MEDIUM} Medium</StatusIndicator>
                </SpaceBetween>
              );
            })()}
            <Toggle
              checked={!pollPaused}
              onChange={({ detail }) => {
                setPollPaused(!detail.checked);
                writeLocalBool(POLL_PAUSED_LS_KEY, !detail.checked);
              }}
            >
              Auto-refresh
            </Toggle>
          </SpaceBetween>
        </Box>

        <Container
          header={
            <Header
              variant="h3"
              counter={(() => {
                const liveAlarms = investigations.filter(
                  (t) => isAlarmTriggered(t) && (t.status || '').toUpperCase() !== 'COMPLETED',
                ).length;
                return liveAlarms > 0 ? `(${liveAlarms} active alarm${liveAlarms === 1 ? '' : 's'})` : undefined;
              })()}
              actions={
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={() => setShowStartModal(true)} variant="primary">
                    Start investigation
                  </Button>
                  <Link onFollow={(e) => { e.preventDefault(); setShowCapInv((v) => !v); }}>
                    How does this work?
                  </Link>
                </SpaceBetween>
              }
            >
              Investigations
            </Header>
          }
        >
          <SpaceBetween size="xs">
            <SpaceBetween direction="horizontal" size="xs">
              <Box variant="small" color="text-body-secondary">{modeHint}</Box>
              <AutoTriageToggle
                enabled={autoTriageEnabled}
                onToggle={(v) => {
                  setAutoTriageEnabled(v);
                  if (accountName) writeLocalBool(AUTO_TRIAGE_LS_PREFIX + accountName, v);
                }}
              />
            </SpaceBetween>

            {(showCapInv || activeInvestigations.length === 0) && (
              <DevOpsCapabilityCard
                variant="investigations"
                accountName={accountName}
                onTryInChat={handoffToChat}
              />
            )}
            {activeInvestigations.length > 0 && (
              <SpaceBetween size="xxs">
                {activeInvestigations.slice(0, 10).map((t) => {
                  const wf = workflowsByTask[t.taskId];
                  const status = (t.status || '').toUpperCase();
                  const triageEnabled = status === 'COMPLETED' && !!t.executionId;
                  return (
                    <Box key={t.taskId} padding="xs" color="inherit">
                      <SpaceBetween size="xxs">
                        <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                          <Badge color={priorityBadgeColor(t.priority)}>{t.priority || 'HIGH'}</Badge>
                          {isAlarmTriggered(t) && (
                            <Badge color="red" data-testid="alarm-source-badge">
                              Auto · CloudWatch alarm
                            </Badge>
                          )}
                          <Link
                            onFollow={(e) => {
                              e.preventDefault();
                              const exec = t.executionId ? ` (execution ${t.executionId})` : '';
                              handoffToChat(
                                `Show me the RCA for investigation ${t.taskId}${exec}. Use get_investigation_summary first; if no summary yet, fall back to list_journal_records.`,
                              );
                            }}
                          >
                            {t.title || t.taskId}
                          </Link>
                        </SpaceBetween>
                        <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                          <StatusIndicator type={statusType(t.status)}>
                            {t.status || 'unknown'}
                          </StatusIndicator>
                          {wf && <WorkflowPill wf={wf} onOpen={() => {
                            setPendingWorkflowId(wf.workflow_id);
                            openWorkflowPanel(wf.workflow_id, wf.mode === 'AUTO');
                          }} />}
                          <Button
                            disabled={!triageEnabled || triagingTaskId === t.taskId}
                            loading={triagingTaskId === t.taskId}
                            onClick={() => fireTriage(t, 'manual')}
                            variant="primary"
                          >
                            Triage
                          </Button>
                          {wf && (
                            <Button
                              variant="icon"
                              iconName="close"
                              ariaLabel={`Archive ${t.title || t.taskId}`}
                              onClick={() => {
                                const next = new Set(archivedTaskIds);
                                next.add(t.taskId);
                                persistArchived(next);
                              }}
                            />
                          )}
                        </SpaceBetween>
                        {!triageEnabled && (
                          <Box variant="small" color="text-body-secondary">
                            Triage enables once the investigation completes.
                          </Box>
                        )}
                      </SpaceBetween>
                    </Box>
                  );
                })}
              </SpaceBetween>
            )}
            {loadingInv && investigations.length === 0 && (
              <Box variant="small" color="text-body-secondary">Loading…</Box>
            )}
            {errorInv && <Box variant="small" color="text-status-error">{errorInv}</Box>}
            {archivedInvestigations.length > 0 && (
              <ExpandableSection headerText={`Archived (${archivedInvestigations.length})`} variant="footer">
                <SpaceBetween size="xxs">
                  {archivedInvestigations.slice(0, 10).map((t) => (
                    <ArchivedInvestigationRow
                      key={t.taskId}
                      task={t}
                      wf={workflowsByTask[t.taskId]}
                      onRestore={() => {
                        const next = new Set(archivedTaskIds);
                        next.delete(t.taskId);
                        persistArchived(next);
                      }}
                      onOpenWorkflow={() => {
                        const wf = workflowsByTask[t.taskId];
                        if (wf) {
                          setPendingWorkflowId(wf.workflow_id);
                          openWorkflowPanel(wf.workflow_id, wf.mode === 'AUTO');
                        }
                      }}
                    />
                  ))}
                </SpaceBetween>
              </ExpandableSection>
            )}
          </SpaceBetween>
        </Container>

        <Container
          header={
            <Header
              variant="h3"
              actions={
                <Link onFollow={(e) => { e.preventDefault(); setShowCapRecs((v) => !v); }}>
                  How does this work?
                </Link>
              }
            >
              Recommendations
            </Header>
          }
        >
          {(showCapRecs || recommendations.length === 0) && (
            <DevOpsCapabilityCard
              variant="recommendations"
              accountName={accountName}
              onTryInChat={handoffToChat}
            />
          )}
          {recommendations.length > 0 && (
            <SpaceBetween size="xs">
              {PRIORITY_ORDER.filter((p) => byPriority[p]?.length).map((p) => (
                <ExpandableSection
                  key={p}
                  defaultExpanded={p === 'CRITICAL' || p === 'HIGH'}
                  headerText={`${p} (${byPriority[p].length})`}
                >
                  <SpaceBetween size="xxs">
                    {byPriority[p].slice(0, 10).map((r) => (
                      <RecommendationRow
                        key={r.recommendationId}
                        rec={r}
                        accountName={accountName}
                        onChatHandoff={handoffToChat}
                        onDecided={(updated) => {
                          setRecommendations((prev) =>
                            prev.filter((x) => x.recommendationId !== updated.recommendationId),
                          );
                          setByPriority((prev) => {
                            const next = { ...prev };
                            if (next[p]) {
                              next[p] = next[p].filter((x) => x.recommendationId !== updated.recommendationId);
                            }
                            return next;
                          });
                        }}
                      />
                    ))}
                  </SpaceBetween>
                </ExpandableSection>
              ))}
            </SpaceBetween>
          )}
          {loadingRecs && recommendations.length === 0 && (
            <Box variant="small" color="text-body-secondary">Loading…</Box>
          )}
          {errorRecs && <Box variant="small" color="text-status-error">{errorRecs}</Box>}
        </Container>

        <StartInvestigationModal
          visible={showStartModal}
          accountName={accountName}
          onDismiss={() => setShowStartModal(false)}
          onStarted={() => {
            setShowStartModal(false);
            if (accountName) {
              apiClient
                .devopsListInvestigations(accountName)
                .then((r) => setInvestigations(r.tasks || []))
                .catch(() => undefined);
            }
          }}
        />
      </SpaceBetween>
    </ExpandableSection>
  );
}

// ═══ Sub-Components ════════════════════════════════════════════════════════

interface AutoTriageToggleProps {
  enabled: boolean;
  onToggle: (v: boolean) => void;
}

function AutoTriageToggle({ enabled, onToggle }: AutoTriageToggleProps) {
  return (
    <SpaceBetween size="xxs">
      <Toggle
        checked={enabled}
        onChange={({ detail }) => onToggle(detail.checked)}
        description="Triggers when: investigation COMPLETED + priority CRITICAL or HIGH + Full Automation mode on."
      >
        Auto-triage
      </Toggle>
    </SpaceBetween>
  );
}

interface WorkflowPillProps {
  wf: WorkflowCorrelation;
  onOpen: () => void;
}

function WorkflowPill({ wf, onOpen }: WorkflowPillProps) {
  // Cloudscape doesn't expose a `pill` primitive; StatusIndicator wrapped in
  // a Link gives the same affordance with the existing iconography. The full
  // workflow_id stays out of the pill (debug artifact) — it's revealed on
  // hover via the title attribute.
  const stateMap: Record<string, 'in-progress' | 'success' | 'error' | 'stopped'> = {
    in_progress: 'in-progress',
    completed: 'success',
    failed: 'error',
  };
  const label =
    wf.status === 'in_progress' ? 'Workflow running' : wf.status === 'completed' ? 'Workflow done' : 'Workflow failed';
  const t = stateMap[wf.status] || 'stopped';
  const isAuto = wf.triggered_by === 'auto';
  return (
    <Link
      onFollow={(e) => {
        e.preventDefault();
        onOpen();
      }}
      variant="info"
    >
      <span title={`workflow_id=${wf.workflow_id} mode=${wf.mode} triggered_by=${wf.triggered_by}`}>
        <StatusIndicator type={t}>
          {label}
          {isAuto ? ' · Auto' : ''}
        </StatusIndicator>
      </span>
    </Link>
  );
}

interface RecommendationRowProps {
  rec: Recommendation;
  accountName: string;
  onChatHandoff: (prompt: string) => void;
  onDecided: (rec: Recommendation) => void;
}

function RecommendationRow({ rec, accountName, onChatHandoff, onDecided }: RecommendationRowProps) {
  const [busy, setBusy] = useState<string>('');
  const decide = async (decision: 'KEEP' | 'DISCARD' | 'IMPLEMENT') => {
    setBusy(decision);
    try {
      await apiClient.devopsDecideRecommendation(accountName, rec.recommendationId, decision);
      onDecided(rec);
    } catch (e) {
      console.error('decide failed', e);
    } finally {
      setBusy('');
    }
  };
  return (
    <Box padding="xs">
      <SpaceBetween size="xxs">
        <Link
          onFollow={(e) => {
            e.preventDefault();
            onChatHandoff(
              `Walk me through recommendation ${rec.recommendationId} — incidents prevented, expected impact, and the implementation steps.`,
            );
          }}
        >
          {rec.title || rec.recommendationId}
        </Link>
        {rec.category && <Box variant="small" color="text-body-secondary">{rec.category}</Box>}
        <SpaceBetween direction="horizontal" size="xs">
          <Button onClick={() => decide('KEEP')} loading={busy === 'KEEP'} disabled={!!busy}>Keep</Button>
          <Button onClick={() => decide('DISCARD')} loading={busy === 'DISCARD'} disabled={!!busy}>Discard</Button>
          <Button onClick={() => decide('IMPLEMENT')} loading={busy === 'IMPLEMENT'} variant="primary" disabled={!!busy}>Implement</Button>
        </SpaceBetween>
      </SpaceBetween>
    </Box>
  );
}

interface ArchivedRowProps {
  task: BacklogTask;
  wf?: WorkflowCorrelation;
  onRestore: () => void;
  onOpenWorkflow: () => void;
}

function ArchivedInvestigationRow({ task, wf, onRestore, onOpenWorkflow }: ArchivedRowProps) {
  const [detail, setDetail] = useState<any>(null);
  const [loading, setLoading] = useState(false);

  const loadDetail = async () => {
    if (detail || !wf) return;
    setLoading(true);
    try {
      const result = await apiClient.getWorkflowStatus(wf.workflow_id);
      setDetail(result.step_results || {});
    } catch {}
    setLoading(false);
  };

  return (
    <ExpandableSection
      headerText={task.title || task.taskId}
      headerDescription={
        `${task.priority || 'HIGH'} · ${wf ? (wf.status === 'completed' ? 'Workflow done' : wf.status === 'failed' ? 'Workflow failed' : 'Workflow running') : 'No workflow'}`
      }
      variant="footer"
      onChange={({ detail: d }) => { if (d.expanded) loadDetail(); }}
    >
      <SpaceBetween size="s">
        {loading && <Spinner size="normal" />}
        {detail && (
          <SpaceBetween size="xs">
            {(detail.jira?.jira_key || detail.jira?.response) && (
              <Box>
                <Box variant="awsui-key-label">Jira ticket</Box>
                <Box variant="small">{detail.jira.jira_key || detail.jira.response}</Box>
              </Box>
            )}
            {detail.remediation?.execution_log?.length > 0 && (
              <Box>
                <Box variant="awsui-key-label">Commands executed</Box>
                <SpaceBetween size="xxs">
                  {detail.remediation.execution_log.map((log: any, i: number) => (
                    <Box key={i} variant="small">
                      <StatusIndicator type={log.status === 'success' ? 'success' : log.status === 'failed' ? 'error' : 'info'}>
                        {log.step?.cli_command || 'command'} — {(log.status || 'unknown').toUpperCase()}
                      </StatusIndicator>
                    </Box>
                  ))}
                </SpaceBetween>
              </Box>
            )}
            {detail.verification && (
              <Box>
                <Box variant="awsui-key-label">Verification</Box>
                <Box variant="small">{detail.verification.response || detail.verification.alarm_state || 'No result'}</Box>
              </Box>
            )}
            {detail.closure && (
              <Box>
                <Box variant="awsui-key-label">Closure</Box>
                <Box variant="small">{detail.closure.response || 'Closed'}</Box>
              </Box>
            )}
            {!detail.jira && !detail.remediation && !detail.verification && !detail.closure && (
              <Box variant="small" color="text-body-secondary">No step results recorded for this workflow.</Box>
            )}
          </SpaceBetween>
        )}
        <Button variant="inline-link" onClick={onRestore}>Restore to active</Button>
      </SpaceBetween>
    </ExpandableSection>
  );
}

interface StartInvestigationModalProps {
  visible: boolean;
  accountName: string;
  onDismiss: () => void;
  onStarted: () => void;
}

function StartInvestigationModal({ visible, accountName, onDismiss, onStarted }: StartInvestigationModalProps) {
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [priority, setPriority] = useState<{ label: string; value: string }>({ label: 'HIGH', value: 'HIGH' });
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  const submit = async () => {
    if (!title.trim() || !description.trim()) {
      setError('Title and description required');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      await apiClient.devopsStartInvestigation(accountName, title.trim(), description.trim(), priority.value);
      setTitle('');
      setDescription('');
      onStarted();
    } catch (e: any) {
      setError(e?.message || 'Failed to start investigation');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={`Start a DevOps investigation for ${accountName}`}
      footer={
        <SpaceBetween direction="horizontal" size="xs">
          <Button onClick={onDismiss} variant="link">Cancel</Button>
          <Button onClick={submit} variant="primary" loading={submitting}>Start</Button>
        </SpaceBetween>
      }
    >
      <SpaceBetween size="m">
        <FormField label="Title">
          <Input value={title} onChange={(e) => setTitle(e.detail.value)} placeholder="Short summary" />
        </FormField>
        <FormField label="Description">
          <Textarea
            value={description}
            onChange={(e) => setDescription(e.detail.value)}
            rows={4}
            placeholder="What should the agent investigate? Include relevant resource ARNs or alarm names."
          />
        </FormField>
        <FormField label="Priority">
          <Select
            selectedOption={priority}
            onChange={(e) => setPriority(e.detail.selectedOption as any)}
            options={[
              { label: 'CRITICAL', value: 'CRITICAL' },
              { label: 'HIGH', value: 'HIGH' },
              { label: 'MEDIUM', value: 'MEDIUM' },
              { label: 'LOW', value: 'LOW' },
              { label: 'MINIMAL', value: 'MINIMAL' },
            ]}
          />
        </FormField>
        {error && <Box color="text-status-error">{error}</Box>}
      </SpaceBetween>
    </Modal>
  );
}
