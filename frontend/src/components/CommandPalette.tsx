import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Box from '@cloudscape-design/components/box';
import Input from '@cloudscape-design/components/input';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useAccountStore } from '../store/accountStore';
import { useWorkflowStore } from '../store/workflowStore';
import { useChatStore } from '../store/chatStore';
import { SAMPLE_QUESTION_CATEGORIES } from './SampleQuestions';

interface PaletteAction {
  id: string;
  label: string;
  shortcut?: string;
  section: string;
  handler: () => void;
}

export function CommandPalette() {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [selectedIdx, setSelectedIdx] = useState(0);
  const containerRef = useRef<HTMLDivElement>(null);

  const { accounts, selectedAccount, setSelectedAccount } = useAccountStore();
  const {
    smartWorkflowsEnabled,
    fullAutomationEnabled,
    setSmartWorkflows,
    setFullAutomation,
  } = useWorkflowStore();
  const { setInputValue, clearMessages } = useChatStore();

  const actions = useMemo<PaletteAction[]>(() => {
    const list: PaletteAction[] = [];

    (accounts || []).forEach((acc) => {
      if (acc.id === selectedAccount?.id) return;
      list.push({
        id: `switch-${acc.id}`,
        label: `Switch to ${acc.name || acc.id}`,
        section: 'Accounts',
        handler: () => setSelectedAccount(acc),
      });
    });

    const currentMode = smartWorkflowsEnabled
      ? fullAutomationEnabled ? 'Full auto' : 'Supervised'
      : 'Manual';
    list.push({
      id: 'mode-manual',
      label: `Set mode: Manual${currentMode === 'Manual' ? ' (current)' : ''}`,
      section: 'Workflow',
      handler: () => { setSmartWorkflows(false); setFullAutomation(false); },
    });
    list.push({
      id: 'mode-supervised',
      label: `Set mode: Supervised${currentMode === 'Supervised' ? ' (current)' : ''}`,
      section: 'Workflow',
      handler: () => { setSmartWorkflows(true); setFullAutomation(false); },
    });
    list.push({
      id: 'mode-full-auto',
      label: `Set mode: Full automation${currentMode === 'Full auto' ? ' (current)' : ''}`,
      section: 'Workflow',
      handler: () => { setSmartWorkflows(true); setFullAutomation(true); },
    });

    list.push({
      id: 'ask-kb',
      label: 'Ask knowledge base...',
      shortcut: 'kb:',
      section: 'Chat',
      handler: () => { setInputValue('kb: '); },
    });
    list.push({
      id: 'ask-cost',
      label: 'Ask about costs...',
      section: 'Chat',
      handler: () => { setInputValue('What are the current costs for '); },
    });
    list.push({
      id: 'ask-security',
      label: 'Check security findings...',
      section: 'Chat',
      handler: () => { setInputValue('What are the latest security findings for '); },
    });
    list.push({
      id: 'clear-chat',
      label: 'Clear chat',
      section: 'Chat',
      handler: () => { clearMessages(); },
    });

    SAMPLE_QUESTION_CATEGORIES.forEach((cat) => {
      cat.questions.forEach((q, i) => {
        list.push({
          id: `sample-${cat.title}-${i}`,
          label: q,
          section: `Questions: ${cat.title}`,
          handler: () => { setInputValue(q); },
        });
      });
    });

    return list;
  }, [accounts, selectedAccount, smartWorkflowsEnabled, fullAutomationEnabled,
      setSelectedAccount, setSmartWorkflows, setFullAutomation, setInputValue, clearMessages]);

  const filtered = useMemo(() => {
    if (!query.trim()) return actions;
    const q = query.toLowerCase();
    return actions.filter(a => a.label.toLowerCase().includes(q) || a.section.toLowerCase().includes(q));
  }, [actions, query]);

  useEffect(() => {
    setSelectedIdx(0);
  }, [query]);

  const close = useCallback(() => {
    setOpen(false);
    setQuery('');
    setSelectedIdx(0);
  }, []);

  const executeAction = useCallback((action: PaletteAction) => {
    close();
    action.handler();
  }, [close]);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
        e.preventDefault();
        setOpen(prev => !prev);
        setQuery('');
        setSelectedIdx(0);
      }
      if (e.key === 'Escape' && open) {
        e.preventDefault();
        close();
      }
    };
    document.addEventListener('keydown', handler);
    return () => document.removeEventListener('keydown', handler);
  }, [open, close]);

  useEffect(() => {
    if (open) {
      requestAnimationFrame(() => {
        const input = containerRef.current?.querySelector('input');
        input?.focus();
      });
    }
  }, [open]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setSelectedIdx(i => Math.min(i + 1, filtered.length - 1));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setSelectedIdx(i => Math.max(i - 1, 0));
    } else if (e.key === 'Enter' && filtered[selectedIdx]) {
      e.preventDefault();
      executeAction(filtered[selectedIdx]);
    }
  };

  if (!open) return null;

  const grouped = new Map<string, PaletteAction[]>();
  filtered.forEach(a => {
    const list = grouped.get(a.section) || [];
    list.push(a);
    grouped.set(a.section, list);
  });

  const activeDescendantId = filtered[selectedIdx] ? `palette-option-${filtered[selectedIdx].id}` : undefined;

  return (
    <div
      style={{
        position: 'fixed', inset: 0, zIndex: 9999,
        display: 'flex', alignItems: 'flex-start', justifyContent: 'center',
        paddingTop: 120,
        background: 'rgba(0,0,0,0.35)',
      }}
      onClick={close}
      role="dialog"
      aria-modal="true"
      aria-label="Command palette"
    >
      <div
        style={{
          width: 520, maxHeight: 420,
          background: 'var(--color-background-container-content, #fff)',
          borderRadius: 12,
          boxShadow: '0 16px 48px rgba(0,0,0,0.2)',
          overflow: 'hidden',
          display: 'flex', flexDirection: 'column',
        }}
        onClick={e => e.stopPropagation()}
      >
        <div ref={containerRef} style={{ padding: '12px 16px', borderBottom: '1px solid var(--color-border-divider-default, #e9ebed)' }}>
          <Input
            value={query}
            onChange={({ detail }) => setQuery(detail.value)}
            onKeyDown={handleKeyDown as any}
            placeholder="Type a command..."
            autoFocus
            ariaLabel="Command palette search"
            // nosemgrep: react-props-spreading -- Cloudscape Input doesn't expose typed aria-activedescendant/aria-controls; spread is the only way to forward them for combobox a11y.
            {...({ 'aria-activedescendant': activeDescendantId, 'aria-controls': 'palette-listbox' } as any)}
          />
        </div>
        <div style={{ overflowY: 'auto', maxHeight: 340, padding: '8px 0' }} role="listbox" id="palette-listbox" aria-label="Available commands">
          {filtered.length === 0 && (
            <Box padding="m" textAlign="center" color="text-body-secondary">
              No matching commands
            </Box>
          )}
          {Array.from(grouped.entries()).map(([section, items]) => (
            <div key={section}>
              <Box padding={{ horizontal: 'l', vertical: 'xxs' }} variant="small" color="text-body-secondary" fontWeight="bold">
                {section}
              </Box>
              {items.map(action => {
                const globalIdx = filtered.indexOf(action);
                const isSelected = globalIdx === selectedIdx;
                return (
                  <div
                    key={action.id}
                    id={`palette-option-${action.id}`}
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => executeAction(action)}
                    onMouseEnter={() => setSelectedIdx(globalIdx)}
                    style={{
                      padding: '8px 16px',
                      cursor: 'pointer',
                      background: isSelected ? 'var(--color-background-dropdown-item-hover, #f2f3f3)' : 'transparent',
                      display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                    }}
                  >
                    <Box variant="p">{action.label}</Box>
                    {action.shortcut && (
                      <Box variant="small" color="text-body-secondary">{action.shortcut}</Box>
                    )}
                  </div>
                );
              })}
            </div>
          ))}
        </div>
        <div style={{
          padding: '8px 16px',
          borderTop: '1px solid var(--color-border-divider-default, #e9ebed)',
          display: 'flex', justifyContent: 'space-between',
        }}>
          <Box variant="small" color="text-body-secondary">
            <SpaceBetween direction="horizontal" size="xs">
              <span>Navigate</span>
              <span>Enter to select</span>
              <span>Esc to close</span>
            </SpaceBetween>
          </Box>
        </div>
      </div>
    </div>
  );
}
