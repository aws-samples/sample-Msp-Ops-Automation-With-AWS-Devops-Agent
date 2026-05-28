// frontend/src/components/NavigationPanel.tsx
/**
 * Left-sidebar navigation panel for the MSP assistant.
 *
 * Responsibilities:
 * - Account selector: loads the account list on mount, exposes Add / Delete / Refresh
 *   controls, and calls `apiClient.switchAccount` when the selection changes so the
 *   backend targets the correct AWS account for subsequent requests.
 * - Workflow mode selector: delegates to `WorkflowSelector` which toggles flags in
 *   `workflowStore`.
 * - Approval cards: hosts `ApprovalCards` inline in the sidebar so approval gates appear
 *   alongside the chat without requiring a separate panel.
 * - Sample questions: quick-fill shortcuts that populate the chat input.
 * - Health dashboard: live AWS Health event summary.
 * - User info and sign-out.
 *
 * The Refresh button follows a two-step flow: it first calls `refreshAllAccounts` to
 * re-assume STS roles for every customer account (updating secrets in Secrets Manager),
 * then calls `fetchAccounts` to reload the updated status into the selector.  Any
 * per-account failures are surfaced as an inline warning alert.
 */

import React, { useState, useEffect } from 'react';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Button from '@cloudscape-design/components/button';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Modal from '@cloudscape-design/components/modal';
import Select, { SelectProps } from '@cloudscape-design/components/select';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { useAuth } from '../hooks/useAuth';
import { useAccountStore } from '../store/accountStore';
import { useChatStore } from '../store/chatStore';
import { WorkflowSelector } from './WorkflowSelector';
import { AddAccountModal } from './AddAccountModal';
import { DeleteAccountModal } from './DeleteAccountModal';
import { HealthDashboard } from './HealthDashboard';
import { ApprovalCards } from './ApprovalCards';
import { DevOpsDashboard } from './DevOpsDashboard';
import { apiClient } from '../services/api/apiClient';
import type { Account } from '../types';

export function NavigationPanel() {
  const { signOut, user } = useAuth();
  const { selectedAccount, setSelectedAccount } = useAccountStore();
  const { messages, setInputValue, clearMessages } = useChatStore();
  const [showAddAccountModal, setShowAddAccountModal] = useState(false);
  const [showDeleteAccountModal, setShowDeleteAccountModal] = useState(false);
  const [showClearChatModal, setShowClearChatModal] = useState(false);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [isLoadingAccounts, setIsLoadingAccounts] = useState(false);
  const [refreshError, setRefreshError] = useState('');
  // Sticky credential status: right after onboarding, the secret in Secrets
  // Manager has a brief read-after-write window where aws_access_key_id is
  // not yet visible to the next GET /accounts call, so list_accounts maps
  // status to "pending" for a few seconds. The POST /accounts response
  // already returned the authoritative status; hold it for one polling
  // interval so that downgrade can't reach the UI.
  const [stickyStatus, setStickyStatus] = useState<{ id: string; status: string; until: number } | null>(null);
  const [everActiveIds, setEverActiveIds] = useState<Set<string>>(new Set());

  // Fetch accounts from backend
  const fetchAccounts = async () => {
    setIsLoadingAccounts(true);
    try {
      const accountList = await apiClient.getAccounts();
      setAccounts(accountList);
      
      // Set default selected account if none selected
      if (!selectedAccount && accountList.length > 0) {
        const defaultAccount = accountList.find(acc => acc.id === 'default') || accountList[0];
        setSelectedAccount(defaultAccount);
      }
    } catch (error) {
      console.error('Failed to fetch accounts:', error);
      // Fallback to default MSP account
      setAccounts([
        {
          id: 'default',
          name: 'Default (Current MSP)',
          type: 'msp',
          status: 'active'
        }
      ]);
    } finally {
      setIsLoadingAccounts(false);
    }
  };

  // Load accounts on mount
  useEffect(() => {
    fetchAccounts();
  }, []);

  useEffect(() => {
    if (!accounts.length) return;
    const next = new Set(everActiveIds);
    let changed = false;
    for (const acc of accounts) {
      if (acc.status === 'active' && !next.has(acc.id)) {
        next.add(acc.id);
        changed = true;
      }
    }
    if (changed) setEverActiveIds(next);
  }, [accounts]);

  // Poll the selected account's DevOps Agent Space status every 15s while it is
  // still provisioning. The backend runs CreateAgentSpace + topology-readiness on
  // a background task, so the initial /accounts response often lacks a terminal
  // status. Polling stops the moment the status becomes "active" (or the user
  // switches away from this account) so idle customers generate no traffic.
  useEffect(() => {
    if (!selectedAccount || selectedAccount.type !== 'customer') {
      return;
    }
    // Only poll while provisioning is genuinely in flight. Stop once the Space
    // is active or in a terminal failure state. `pending-devops`, `topology-failed`,
    // and `unsupported-region` are terminal — they only clear when the operator
    // re-onboards, so polling them is wasted requests.
    const s = selectedAccount.devops_agent_space_status;
    const inFlight = s === 'provisioning' || s === 'pending-topology';
    if (!inFlight) {
      return;
    }
    const accountId = selectedAccount.id;
    const timer = setInterval(async () => {
      try {
        const fresh = await apiClient.getAccount(accountId);
        const merged = {
          ...selectedAccount,
          ...fresh,
          devops_agent_space_status: fresh.devops_agent_space_status || selectedAccount.devops_agent_space_status,
        };
        setAccounts((prev) => prev.map((a) => (a.id === accountId ? { ...a, ...merged } : a)));
        setSelectedAccount(merged);
      } catch (err) {
        console.debug('DevOps Agent status poll failed:', err);
      }
    }, 15000);
    return () => clearInterval(timer);
  }, [selectedAccount?.id, selectedAccount?.devops_agent_space_status]);

  // Status icon helper (must be defined before use)
  const getStatusIcon = (status: string) => {
    switch (status) {
      case 'active': return 'Active';
      case 'pending': return 'Pending';
      case 'expired': return 'Expired';
      case 'error': return 'Error';
      default: return 'Unknown';
    }
  };

  // Apply the sticky-status override: when the sticky entry matches an
  // account id and is still within its 20 s window, prefer the held value
  // over whatever list_accounts returned. Outside the window, sticky is
  // ignored. The override is intentionally limited to terminal credential
  // states — `pending` is a transient onboarding-failure state and must not
  // override a fresh /accounts read that says the account is `active`.
  // Without this, the dropdown shows "Active" while the alert below shows
  // "pending" for the full 20s window.
  const effectiveStatus = (a: { id: string; status: string }) => {
    if (
      stickyStatus &&
      stickyStatus.id === a.id &&
      Date.now() < stickyStatus.until &&
      stickyStatus.status !== 'pending'
    ) {
      return stickyStatus.status;
    }
    if (a.status === 'pending' && everActiveIds.has(a.id)) {
      return 'expired';
    }
    return a.status;
  };

  // Convert accounts to select options
  const accountOptions: SelectProps.Options = (accounts ?? []).map(account => ({
    label: account.type === 'customer'
      ? `${getStatusIcon(effectiveStatus(account))} ${account.name} (${account.account_id})`
      : account.name,
    value: account.id,
    iconName: account.type === 'msp' ? 'settings' : 'user-profile'
  }));

  const currentOption = accountOptions.find(opt => opt.value === selectedAccount?.id) || accountOptions[0] || null;

  const handleAccountChange = async (option: SelectProps.Option | null) => {
    if (!option) return;
    const account = (accounts ?? []).find(acc => acc.id === option.value);
    if (account) {
      setSelectedAccount(account);
    }
    try {
      await apiClient.switchAccount(option.value!);
    } catch (error) {
      console.warn('Account switch warmup failed:', error);
    }
    // Pull a fresh DevOps Agent Space status on selection. The backend's
    // GET /accounts/{name} re-checks ListAssociations live, so the indicator
    // reflects current AWS state without waiting for the 15s poll cycle.
    if (account && account.type === 'customer') {
      try {
        const fresh = await apiClient.getAccount(account.id);
        const merged = {
          ...account,
          ...fresh,
          devops_agent_space_status: fresh.devops_agent_space_status || account.devops_agent_space_status,
        };
        setAccounts((prev) => prev.map((a) => (a.id === account.id ? { ...a, ...merged } : a)));
        setSelectedAccount(merged);
      } catch (err) {
        console.debug('On-select DevOps status fetch failed:', err);
      }
    }
  };

  const handleAccountAdded = (createdAccount?: { id: string; status: string }) => {
    // Refresh account list after adding new account.
    // Hold the authoritative status from POST /accounts for 20 s (one 15 s
    // poll cycle plus margin) so a transient Secrets Manager
    // read-after-write race in list_accounts cannot flicker the UI to
    // "pending" before the next poll converges.
    if (createdAccount) {
      setStickyStatus({ id: createdAccount.id, status: createdAccount.status, until: Date.now() + 20000 });
    }
    fetchAccounts();
  };

  const handleAccountDeleted = () => {
    // Refresh account list after deleting account
    fetchAccounts();
  };

  const handleRefreshAccounts = async () => {
    // Two-step refresh-all flow:
    // 1. Call refresh-all to re-assume STS roles and update Secrets Manager entries.
    // 2. Re-fetch the account list so the selector shows updated statuses.
    // Both steps run even if the first partially fails (some accounts may refresh OK).
    setIsLoadingAccounts(true);
    setRefreshError('');
    try {
      console.log('Refreshing all account tokens...');
      const refreshResult = await apiClient.refreshAllAccounts();
      
      if (refreshResult.success) {
        const alreadyActive = refreshResult.already_active ?? 0;
        console.log(
          `Refresh: ${refreshResult.refreshed} re-issued, ${alreadyActive} already active, ${refreshResult.failed} failed`
        );
        if (refreshResult.refreshed === 0 && refreshResult.failed === 0 && alreadyActive > 0) {
          console.log(`All ${alreadyActive} credential(s) still active — no AssumeRole performed.`);
        }
        
        // Show detailed error information if any accounts failed
        if (refreshResult.failed > 0 && refreshResult.results) {
          const failedAccounts = refreshResult.results.filter((r: any) => r.status === 'failed' || r.status === 'error');
          if (failedAccounts.length > 0) {
            const errorDetails = failedAccounts.map((r: any) => 
              `• ${r.account}: ${r.error || r.message}`
            ).join('\n');
            
            // Show alert with error details
            setRefreshError(`Refresh completed with ${refreshResult.failed} failure(s):\n\n${errorDetails}\n\nCommon causes:\n- IAM role trust policy doesn't match current MSP principal\n- External ID mismatch\n- IAM role doesn't exist in customer account`);
          }
        }
      }
      
      // Now fetch updated account list
      await fetchAccounts();
    } catch (error) {
      console.error('Account refresh failed:', error);
      // Still try to fetch accounts even if refresh failed
      await fetchAccounts();
    } finally {
      setIsLoadingAccounts(false);
    }
  };

  const handleApprovalProcessed = () => {
    // Callback when approval is processed
    console.log('Approval processed');
  };

  // Get customer accounts count for delete button
  const customerAccounts = (accounts ?? []).filter(acc => acc.type === 'customer');

  return (
    <SpaceBetween size="l">
      {/* Account Section */}
      <Container>
        <SpaceBetween size="m">
          <Select
            selectedOption={currentOption}
            options={accountOptions}
            onChange={({ detail }) => handleAccountChange(detail.selectedOption)}
            placeholder={isLoadingAccounts ? "Loading accounts..." : "Select AWS account"}
          />
          <SpaceBetween size="xs">
            <SpaceBetween direction="horizontal" size="xs">
              <Button 
                iconName="add-plus" 
                variant="normal"
                onClick={() => setShowAddAccountModal(true)}
              >
                Add
              </Button>
              <Button 
                iconName="remove" 
                variant="normal"
                onClick={() => setShowDeleteAccountModal(true)}
                disabled={customerAccounts.length === 0}
              >
                Delete
              </Button>
              <Button 
                iconName="refresh" 
                variant="normal"
                onClick={handleRefreshAccounts}
                loading={isLoadingAccounts}
              >
                Refresh
              </Button>
            </SpaceBetween>
          </SpaceBetween>
          {refreshError && <Alert type="warning" dismissible onDismiss={() => setRefreshError('')}>{refreshError}</Alert>}
          {selectedAccount && (
            <Alert type="info">
              Currently using: {selectedAccount.name}
              {selectedAccount.type === 'customer' && (
                <>
                  <br />
                  {(() => {
                    const credStatus = effectiveStatus(selectedAccount);
                    return (
                      <StatusIndicator type={credStatus === 'active' ? 'success' : 'warning'}>
                        {credStatus}
                      </StatusIndicator>
                    );
                  })()}
                  <br />
                  {(() => {
                    const s = selectedAccount.devops_agent_space_status;
                    if (s === 'active') {
                      return (
                        <StatusIndicator type="success">
                          DevOps Agent: Ready
                        </StatusIndicator>
                      );
                    }
                    if (s === 'provisioning') {
                      return (
                        <StatusIndicator type="in-progress">
                          DevOps Agent: Provisioning (~3 min)
                        </StatusIndicator>
                      );
                    }
                    if (s === 'pending-topology') {
                      return (
                        <StatusIndicator type="in-progress">
                          DevOps Agent: Topology building
                        </StatusIndicator>
                      );
                    }
                    if (s === 'topology-failed') {
                      return (
                        <StatusIndicator type="error">
                          DevOps Agent: Topology failed — inspect Agent Space console
                        </StatusIndicator>
                      );
                    }
                    if (s === 'unsupported-region') {
                      return (
                        <StatusIndicator type="warning">
                          DevOps Agent: Unsupported region
                        </StatusIndicator>
                      );
                    }
                    if (s === 'pending-devops') {
                      return (
                        <StatusIndicator type="error">
                          DevOps Agent: Provision failed — re-onboard account
                        </StatusIndicator>
                      );
                    }
                    return (
                      <StatusIndicator type="stopped">
                        DevOps Agent: Not provisioned
                      </StatusIndicator>
                    );
                  })()}
                </>
              )}
            </Alert>
          )}
        </SpaceBetween>
      </Container>

      {/* DevOps Agent dashboard (per-customer Investigations + Recommendations) */}
      <DevOpsDashboard
        accountName={selectedAccount?.id || null}
        isCustomer={selectedAccount?.type === 'customer'}
      />

      {/* Workflow Mode with Approvals */}
      <SpaceBetween size="m">
        <WorkflowSelector />
        <ApprovalCards onApprovalProcessed={handleApprovalProcessed} />
      </SpaceBetween>

      {/* Quick start — compact subset; full list available via Cmd+K */}
      <Container header={<Header variant="h3">Quick start</Header>}>
        <SpaceBetween size="xs">
          <Button variant="inline-link" onClick={() => setInputValue('Give me a complete AWS environment health check')}>
            Environment health check
          </Button>
          <Button variant="inline-link" onClick={() => setInputValue('Show me critical security findings')}>
            Critical security findings
          </Button>
          <Button variant="inline-link" onClick={() => setInputValue("What's my AWS spending over the last 4 months?")}>
            Recent spending
          </Button>
          <Box variant="small" color="text-body-secondary">
            Press <strong>Cmd+K</strong> for all commands and questions
          </Box>
        </SpaceBetween>
      </Container>

      {/* Health Dashboard */}
      <HealthDashboard />

      {/* User Info & Actions */}
      <Container header={<Header variant="h3">User</Header>}>
        <SpaceBetween size="m">
          <Box variant="p">
            Signed in as: {user?.email || 'Unknown'}
          </Box>
          <Button 
            fullWidth 
            variant="normal" 
            onClick={signOut}
          >
            Sign out
          </Button>
        </SpaceBetween>
      </Container>

      {/* Clear Chat */}
      <Button
        fullWidth
        iconName="delete-marker"
        variant="normal"
        onClick={() => setShowClearChatModal(true)}
      >
        Clear chat
      </Button>

      <Modal
        visible={showClearChatModal}
        onDismiss={() => setShowClearChatModal(false)}
        header="Clear conversation"
        footer={
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setShowClearChatModal(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={() => { clearMessages(); setShowClearChatModal(false); }}
            >
              Clear chat
            </Button>
          </SpaceBetween>
        }
      >
        <Box>
          This will erase {messages.length} message{messages.length !== 1 ? 's' : ''} and start a fresh session. This cannot be undone.
        </Box>
      </Modal>

      {/* Add Account Modal */}
      <AddAccountModal
        visible={showAddAccountModal}
        onDismiss={() => setShowAddAccountModal(false)}
        onAccountAdded={handleAccountAdded}
      />

      {/* Delete Account Modal */}
      <DeleteAccountModal
        visible={showDeleteAccountModal}
        accounts={accounts}
        onDismiss={() => setShowDeleteAccountModal(false)}
        onAccountDeleted={handleAccountDeleted}
      />
    </SpaceBetween>
  );
}
