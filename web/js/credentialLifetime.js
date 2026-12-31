// Shared secret-free expiry display and explicit extension control.
import { h, confirmDialog } from './dom.js';
import { act } from './ui.js';

export function expiryWindow(credential) {
  const days = credential.expiry_warning === 'urgent'
    ? credential.agent_credential_urgent_days : credential.agent_credential_warning_days;
  if (!Number.isInteger(days) || days === 7) return 'seven days';
  return `${days} ${days === 1 ? 'day' : 'days'}`;
}

export function expiryLine(credential, format = null) {
  const date = new Date(credential.expires_at);
  const label = Number.isNaN(date.getTime()) ? (credential.expires_at || 'Unknown expiry') : date.toLocaleString();
  return h('span', { class: 'small', 'data-expiry': credential.id },
    // kittrial-5bb.607 r2 (condition 4): a suspended credential is not expired; it waits for an operator.
    credential.revoked ? 'Revoked; expiry ' : credential.suspended ? 'Suspended until an operator confirms it; expiry '
      : credential.working === false ? 'Expired; expiry ' : 'Expires ',
    format ? format(credential.expires_at) : h('time', { datetime: credential.expires_at, title: credential.expires_at }, label),
    credential.expires_soon && credential.working !== false && !credential.revoked ?
      h('span', { class: 'chip ' + (credential.expiry_warning === 'urgent' ? 'crit' : 'warn') },
        'Within ' + expiryWindow(credential)) : null);
}

export function extensionButton(agent, credential, extend, refresh) {
  return h('button', { type: 'button', 'data-extend': credential.id,
    'aria-label': 'Extend existing credential ' + credential.id + ' for ' + agent.name,
    onclick: async (event) => {
      if (!(await confirmDialog({ title: 'Extend this existing credential?',
        body: 'Its existing secret keeps working. This extends the expiry without issuing or showing a secret, changing scopes, or reviving an expired or revoked key.',
        confirmLabel: 'Extend existing credential' }))) return;
      if (!refresh) return extend(); // The Agents page owns the write, report and refresh together.
      let answer;
      try { answer = await act(event.currentTarget, extend, { success: 'Existing credential extended' }); }
      catch { return; } // Retain the row and same intent for a refused or uncertain retry.
      refresh(answer);
    } }, 'Extend existing credential');
}
