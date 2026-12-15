import { h, time, confirmDialog, secretDialog, initials } from '../dom.js';
import { pageHead, empty, field, setFieldError, formValues, act, errorState, focusFirstEmpty,
         passwordHint, passwordAdvice, passwordTooShort, PASSWORD_MISMATCH } from '../ui.js';

function agentImpact(preview, disabledOwner = false) {
  const credentials = Array.isArray(preview.agent_credentials) ? preview.agent_credentials : [];
  if (!credentials.length) return 'This account has no active agent credentials.';
  return 'Agent credential impact: ' + credentials.map((credential) => {
    const kept = credential.disposition === 'keep';
    const disposition = kept && disabledOwner ? 'keep; unusable while the account is disabled' : (kept ? 'keep' : 'revoke');
    return `${credential.agent_name} (${credential.agent_id}), credential ${credential.credential_id}: ${disposition}`;
  }).join('; ') + '.';
}

function resetPolicy(policy) {
  if (policy && policy.profile === 'home') {
    const keep = policy.revoke_agent_credentials_on_account_change === false;
    return { optional: keep, revoke: !keep,
      text: keep
        ? 'Home policy permits keeping agent credentials. They are kept by default; you may revoke them when this reset is used.'
        : 'Home policy requires revocation of agent credentials when this reset is used.' };
  }
  if (policy) {
    return { optional: false, revoke: true, text: 'Office policy always revokes agent credentials when this reset is used.' };
  }
  return { optional: false, revoke: true, text: 'The installation policy could not be read. Agent credentials will be revoked when this reset is used.' };
}

function agentCredentialPolicyPanel(ctx, readPolicy, savePolicy) {
  if (typeof ctx.api.agentCredentialPolicy !== 'function') return { node: null, refresh() {} };
  const body = h('div', { class: 'panel-body stack' });
  const panel = h('section', { class: 'panel', hidden: true, 'aria-labelledby': 'agent-policy-heading' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'small', id: 'agent-policy-heading' }, 'Agent credential policy')), body);
  const dayFields = [
    ['agent_credential_days', 'Lifetime in days', 1],
    ['agent_credential_warning_days', 'Warning days before expiry', 0],
    ['agent_credential_urgent_days', 'Urgent days before expiry', 0],
  ];
  const boolFields = [
    ['agent_credential_extend_all', 'Allow Extend all'],
    ['revoke_agent_credentials_on_account_change', 'Revoke agent credentials by default on account changes'],
  ];

  let saveQueue = Promise.resolve();
  let acceptedPolicy = null;
  function draw(policy) {
    if (!policy) return;
    acceptedPolicy = policy;
    const profile = field({ id: 'agent-policy-profile', label: 'Profile', type: 'select', value: policy.profile,
      options: [['office', 'Office'], ['home', 'Home']], hint: 'Changing the profile applies its defaults.' });
    const custom = h('fieldset', { class: 'stack' }, h('legend', null, 'Effective settings'),
      h('div', { class: 'form-row' }, dayFields.map(([name, label, min]) => h('label', { class: 'field' }, label,
        h('input', { name, type: 'number', min, max: 366, step: 1, required: true, value: String(policy[name]) })))),
      boolFields.map(([name, label]) => {
        const fixed = name === 'revoke_agent_credentials_on_account_change' && policy.profile === 'office';
        return h('label', { class: 'toolbar' }, h('input', { name, type: 'checkbox', checked: fixed ? true : policy[name], disabled: fixed }), label);
      }));
    const button = h('button', { type: 'submit', class: 'primary' }, 'Save agent credential policy');
    const form = h('form', { class: 'form' }, profile, custom,
      field({ id: 'agent-policy-reason', label: 'Reason', required: true, maxlength: 200 }), button);
    const source = { stored: 'Saved policy', profile: 'Profile defaults', 'legacy-launch': 'Legacy launch lifetime and profile defaults' };
    const selector = form.querySelector('#agent-policy-profile');
    selector.addEventListener('change', () => { custom.disabled = selector.value !== policy.profile; });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const values = formValues(form);
      const changes = { profile: values['agent-policy-profile'], reason: values['agent-policy-reason'] };
      if (changes.profile === policy.profile) {
        for (const [name] of dayFields) changes[name] = Number(values[name]);
        for (const [name] of boolFields) {
          changes[name] = name === 'revoke_agent_credentials_on_account_change' && policy.profile === 'office' ? true : values[name] === 'on';
        }
      }
      const run = async () => {
        await act(button, () => savePolicy(changes), { success: 'Policy saved' }).catch(() => null);
      };
      saveQueue = saveQueue.then(run, run);
      await saveQueue;
    });
    panel.hidden = false;
    body.replaceChildren(h('p', { class: 'small muted' }, source[policy.source], '. Zero turns off a warning band.'), form);
  }

  async function load() {
    try { await readPolicy(); }
    catch (error) {
      if (error.status === 404) return;
      if (acceptedPolicy) { draw(acceptedPolicy); return; }
      panel.hidden = false;
      body.replaceChildren(errorState(error, load));
    }
  }
  load();
  return { node: panel, refresh: draw };
}

export async function users(ctx) {
  if (!ctx.me.superuser) {
    return h('div', { class: 'stack' }, pageHead({ title: 'People & access' }), h('div', { class: 'banner crit', role: 'alert' }, 'Only a superuser can manage accounts.'));
  }
  const host = h('div', { class: 'panel' });
  const disableStatus = h('div', { class: 'banner crit', role: 'alert', hidden: true });
  const filter = h('input', { type: 'search', id: 'user-filter', placeholder: 'Filter by name or username', 'aria-label': 'Filter people' });
  let all = [];
  let accountPolicy = null;
  let policyReadSequence = 0;
  let policyReadAccepted = 0;
  let policySaveEpoch = 0;
  let policyRevision = 0;
  let refreshPolicyPanel = () => {};
  const disableConfirmations = new Map();
  function publishPolicy(policy) {
    const changed = !accountPolicy || Object.keys(policy).length !== Object.keys(accountPolicy).length
      || Object.keys(policy).some((key) => !Object.is(policy[key], accountPolicy[key]));
    accountPolicy = policy;
    if (changed) {
      policyRevision += 1;
      disableConfirmations.clear();
    }
    refreshPolicyPanel();
  }
  function askDisableAgain() {
    disableStatus.textContent = 'The account disable preview is out of date. The account has not been disabled. Choose Disable again.';
    disableStatus.hidden = false;
  }
  async function readPolicy() {
    const reading = ++policyReadSequence;
    const saveEpoch = policySaveEpoch;
    const policy = (await ctx.api.agentCredentialPolicy()).policy;
    if (reading > policyReadAccepted && saveEpoch === policySaveEpoch) {
      policyReadAccepted = reading;
      publishPolicy(policy);
    } else refreshPolicyPanel();
    return accountPolicy;
  }
  async function savePolicy(changes) {
    const answer = await ctx.api.updateAgentCredentialPolicy(changes);
    policySaveEpoch += 1;
    publishPolicy(answer.policy);
    return accountPolicy;
  }
  async function load() {
    try { all = (await ctx.api.accounts()).items; } catch (error) { host.replaceChildren(errorState(error, load)); return; }
    if (typeof ctx.api.agentCredentialPolicy === 'function') {
      try { await readPolicy(); } catch {}
    }
    draw();
  }
  function draw() {
    const q = filter.value.trim().toLowerCase();
    const rows = all.filter((u) => !q || (u.display_name + ' ' + u.username).toLowerCase().includes(q))
      .sort((a, b) => Number(a.disabled) - Number(b.disabled) || a.display_name.localeCompare(b.display_name));
    host.replaceChildren(rows.length ? h('div', { class: 'table-wrap' }, h('table', null,
      h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Person'), h('th', { scope: 'col' }, 'Access'), h('th', { scope: 'col', class: 'hide-narrow' }, 'Created'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Actions')))),
      h('tbody', null, rows.map((u) => h('tr', null,
        h('td', null, h('div', { class: 'toolbar' }, h('span', { class: 'avatar', 'aria-hidden': 'true' }, initials(u.display_name)), h('div', null, h('div', { class: 'title' }, u.display_name), h('div', { class: 'sub' }, u.username, ' · ', h('code', null, u.id))))),
        h('td', null, u.disabled ? h('span', { class: 'chip crit' }, 'Disabled') : u.superuser ? h('span', { class: 'chip plain' }, 'Superuser') : h('span', { class: 'chip ok' }, 'Active')),
        h('td', { class: 'hide-narrow muted' }, time(u.created_at)),
        h('td', null, u.disabled ? null : h('div', { class: 'actions' },
          h('button', { type: 'button', onclick: async (e) => {
            const button = e.currentTarget;
            const choice = resetPolicy(accountPolicy);
            const revoke = choice.optional ? h('input', { type: 'checkbox', name: 'revoke_agent_credentials_on_account_change', checked: choice.revoke === true }) : null;
            const body = h('span', { class: 'stack' },
              h('span', null, `You will see a single-use code, valid for 30 minutes, to pass to them through a trusted channel. Their current password keeps working until they use it. ${choice.text}`),
              revoke ? h('label', { class: 'toolbar' }, revoke, 'Revoke agent credentials when this reset is used') : null);
            if (!(await confirmDialog({ title: `Issue a password reset for ${u.display_name}?`, body, confirmLabel: 'Issue reset code' }))) return;
            const r = await act(button, () => ctx.api.issueReset(u.id, revoke ? revoke.checked === true : true)).catch(() => null);
            if (r) {
              const impact = r.revoke_agent_credentials_on_account_change === false ? 'Agent credentials will be kept when the code is used.' : 'Agent credentials will be revoked when the code is used.';
              secretDialog({ title: 'Reset code for ' + u.display_name, body: `Login name ${u.username}. They choose “Set a new password” on the sign-in page and enter the login name and this code. Account ID ${u.id} also works. Shown once. ${impact}`, secret: r.reset_value });
            }
          } }, 'Reset password'),
          u.id === ctx.me.id ? null : h('button', { type: 'button', class: 'danger', onclick: async (e) => {
            const button = e.currentTarget;
            if (!disableConfirmations.get(u.id)) {
              const previewRevision = policyRevision;
              const preview = await act(button, () => ctx.api.disableAccount(u.id, true)).catch(() => undefined);
              if (preview === undefined) return;
              if (!preview || preview.preview !== true) {
                disableStatus.textContent = 'The account disable preview response was not valid. The account has not been disabled.';
                disableStatus.hidden = false;
                return;
              }
              if (previewRevision !== policyRevision) { askDisableAgain(); return; }
              disableStatus.hidden = true;
              const body = `They are signed out everywhere and their worker credentials stop working immediately. Their records and past work are kept. ${agentImpact(preview, true)}`;
              const confirmed = await confirmDialog({ title: `Disable ${u.display_name}?`, body, confirmLabel: 'Disable account', danger: true });
              if (!confirmed) return;
              if (previewRevision !== policyRevision) { askDisableAgain(); return; }
              disableConfirmations.set(u.id, true);
            }
            if (disableConfirmations.get(u.id)) {
              try { await act(button, () => ctx.api.disableAccount(u.id), { success: 'Account disabled' }); }
              catch (error) {
                if (error.status !== 429) disableConfirmations.delete(u.id);
                return;
              }
              disableConfirmations.delete(u.id);
            }
            load();
          } }, 'Disable')))))))) : empty('No matching people', null));
    drawGrants();
  }

  // Who may create projects. A superuser always may; another account needs this grant,
  // which carries a limit on how many projects it may have at one time.
  const grants = h('div', { class: 'panel-body stack', id: 'project-grants' });
  function drawGrants() {
    const people = all.filter((u) => !u.disabled && !u.superuser);
    const holders = people.filter((u) => u.project_grant);
    const others = people.filter((u) => !u.project_grant);
    const limitForm = (u) => {
      const form = h('form', { class: 'toolbar', novalidate: true, 'data-grant': u.id },
        h('span', null, h('strong', null, u.display_name), ` (${u.username}): ${u.projects_created + ((u.projects_held || []).length)} of ${u.project_grant.limit} in use`, (u.projects_held || []).length ? ` (${u.projects_held.length} not finished or not registered: ${u.projects_held.join(', ')})` : ''),
        h('label', { class: 'visually-hidden', for: 'limit-' + u.id }, 'Limit for ' + u.display_name),
        h('input', { id: 'limit-' + u.id, name: 'limit', type: 'number', min: 1, max: 100, value: String(u.project_grant.limit) }),
        h('button', { type: 'submit' }, 'Change limit'),
        h('button', { type: 'button', class: 'danger', onclick: async (e) => {
          if (!(await confirmDialog({ title: `Stop ${u.display_name} creating projects?`, body: 'The projects they already created are kept and they stay their owner. They cannot create another.', confirmLabel: 'Remove', danger: true }))) return;
          try { await act(e.currentTarget, () => ctx.api.clearProjectGrant(u.id), { success: 'Removed' }); } catch { return; }
          load();
        } }, 'Remove'));
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const limit = Number(form.querySelector('input').value);
        if (!Number.isInteger(limit) || limit < 1 || limit > 100) return;
        try { await act(form.querySelector('button[type=submit]'), () => ctx.api.setProjectGrant(u.id, limit), { success: 'Limit changed' }); } catch { return; }
        load();
      });
      return form;
    };
    const add = others.length ? h('form', { class: 'form', novalidate: true, id: 'grant-add' },
      h('div', { class: 'form-row' },
        field({ id: 'g-account', label: 'Account', type: 'select', value: others[0].id, options: others.map((u) => [u.id, `${u.display_name} (${u.username})`]) }),
        field({ id: 'g-limit', label: 'Projects at one time', type: 'number', value: '5', hint: 'From 1 to 100. Archived projects do not count.' })),
      h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Allow creating projects'))) : null;
    if (add) add.addEventListener('submit', async (event) => {
      event.preventDefault();
      const v = formValues(add);
      const limit = Number(v['g-limit']);
      if (!Number.isInteger(limit) || limit < 1 || limit > 100) return setFieldError(add, 'g-limit', 'Enter a whole number from 1 to 100.');
      setFieldError(add, 'g-limit', '');
      try { await act(add.querySelector('button'), () => ctx.api.setProjectGrant(v['g-account'], limit), { success: 'Allowed' }); } catch { return; }
      load();
    });
    // replaceChildren takes nodes, not arrays or null: spread the forms and leave out a missing one.
    grants.replaceChildren(...[
      h('p', { class: 'small muted' }, 'A superuser can always create a project. Any other account needs to be allowed here, with a limit. An agent can never create a project, whoever owns it.'),
      ...(holders.length ? holders.map(limitForm) : [h('p', { class: 'small muted' }, 'Nobody else may create projects yet.')]),
      add].filter(Boolean));
  }
  filter.addEventListener('input', draw);
  load();

  const legacyAccounts = typeof ctx.href !== 'function';
  const peopleHref = legacyAccounts ? '#/people' : ctx.href('/people');
  const form = legacyAccounts ? h('form', { class: 'form', novalidate: true },
    h('div', { class: 'form-row' },
      field({ id: 'u-username', label: 'Username', hint: 'Lowercase letters, digits, dot, dash or underscore.', required: true }),
      field({ id: 'u-name', label: 'Display name', hint: 'How colleagues will see them.' })),
    h('p', { class: 'small muted' }, 'New accounts have no password. After creating one, issue a reset code so they can set their own.'),
    h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Create account'))) : null;
  if (form) form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const v = formValues(form);
    const username = v['u-username'].trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9._-]{1,63}$/.test(username)) return setFieldError(form, 'u-username', 'Use 2–64 characters: letters, digits, dot, dash or underscore.');
    setFieldError(form, 'u-username', '');
    const created = await act(form.querySelector('button'), () => ctx.api.createAccount(username, v['u-name'].trim() || username), {
      success: 'Account created',
      onError: (e) => { if (e.status === 409 || e.status === 422) { setFieldError(form, 'u-username', e.message); return true; } return false; },
    }).catch(() => null);
    if (created) { form.reset(); load(); }
  });

  const policyPanel = agentCredentialPolicyPanel(ctx, readPolicy, savePolicy);
  refreshPolicyPanel = () => policyPanel.refresh(accountPolicy);
  return h('div', { class: 'stack' },
    pageHead({ title: 'People & access', lede: ['Reset passwords, disable access and manage account grants. Create new accounts on ', h('a', { href: peopleHref }, 'People'), '; project membership is managed in each project’s People section.'] }),
    h('div', { class: 'toolbar' }, filter),
    disableStatus,
    host,
    ...(form ? [h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'New account')), h('div', { class: 'panel-body' }, form))] : []),
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Who may create projects')), grants),
    policyPanel.node);
}

export async function account(ctx) {
  const status = h('div', { class: 'banner info', role: 'status', id: 'account-status', hidden: true });
  const form = h('form', { class: 'form', novalidate: true },
    status,
    field({ id: 'current', label: 'Current password', type: 'password', autocomplete: 'current-password', required: true }),
    field({ id: 'next', label: 'New password', type: 'password', autocomplete: 'new-password', hint: passwordHint(ctx.me) + passwordAdvice(ctx.me), required: true }),
    field({ id: 'confirm', label: 'Repeat new password', type: 'password', autocomplete: 'new-password', required: true }),
    h('div', null, h('button', { type: 'submit', class: 'primary' }, 'Change password')));
  let confirmedPassword = null;
  let submitting = false;
  let inputRevision = 0;
  const edited = () => { inputRevision += 1; confirmedPassword = null; };
  form.addEventListener('input', edited);
  for (const control of form.querySelectorAll('input')) control.addEventListener('input', edited);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (submitting) return;
    submitting = true;
    try {
      const v = formValues(form);
      const submittedRevision = inputRevision;
      const tooShort = passwordTooShort(ctx.me, v.next);
      if (tooShort) return setFieldError(form, 'next', tooShort);
      setFieldError(form, 'next', '');
      if (v.next !== v.confirm) return setFieldError(form, 'confirm', PASSWORD_MISMATCH);
      setFieldError(form, 'confirm', '');
      const onError = (e) => {
        if (e.status === 401) { setFieldError(form, 'current', 'That is not your current password.'); return true; }
        if (e.status === 422) { setFieldError(form, 'next', e.message); return true; }
        return false;
      };
      const button = form.querySelector('button');
      const finalChange = () => ctx.api.changePassword(ctx.me.id, v.current, v.next);
      const unchanged = confirmedPassword && confirmedPassword.current === v.current && confirmedPassword.next === v.next;
      try {
        let done;
        if (unchanged) {
          done = await act(button, finalChange, { onError });
        } else {
          confirmedPassword = null;
          const preview = await act(button, () => ctx.api.changePassword(ctx.me.id, v.current, v.next, true), { onError });
          if (submittedRevision !== inputRevision || preview === undefined) return;
          if (!preview || preview.preview !== true) {
            status.textContent = 'The password preview response was not valid. Your password has not been changed.';
            status.hidden = false;
            return;
          }
          status.hidden = true;
          const confirmed = await confirmDialog({
            title: 'Confirm password change',
            body: `All sessions will be signed out. ${agentImpact(preview)}`,
            confirmLabel: 'Change password',
          });
          if (!confirmed || submittedRevision !== inputRevision) return;
          confirmedPassword = { current: v.current, next: v.next };
          done = await act(button, finalChange, { onError });
        }
        if (!done) { confirmedPassword = null; return; }
        confirmedPassword = null;
        form.reset();
        status.textContent = 'Password changed. All sessions have been signed out; sign in again.';
        status.hidden = false;
      } catch (error) {
        if (error.status !== 429) confirmedPassword = null;
      }
    } finally {
      submitting = false;
    }
  });
  // Once the form is in the page (kittrial-5bb.503).
  setTimeout(() => focusFirstEmpty(form));
  return h('div', { class: 'stack' },
    pageHead({ title: 'Account', lede: `Signed in as ${ctx.me.username || ctx.me.id}${ctx.me.superuser ? ' · superuser' : ''}.` }),
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', { class: 'small' }, 'Change password')), h('div', { class: 'panel-body' }, form)));
}
