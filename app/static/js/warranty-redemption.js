import { warrantyView, warrantySelection, bindingStatus, operationFinal, warrantyDate, warrantyCanCancel, warrantyTimestamp } from './warranty-state.mjs?v=3.7.1';
import { warrantyProgress } from './warranty-progress.mjs?v=serial-20260921';

const storageKey = 'multi_account_warranty_session_v1';
const root = document.getElementById('multiWarrantyPanel');
const node = (tag, text, className) => { const element = document.createElement(tag); element.textContent = text ?? ''; if (className) element.className = className; return element; };
const now = () => Date.now() + clockOffset;
let session = null, snapshot = null, operation = null, selected = null, preview = null;
let busy = false, pollTimer = 0, clockTimer = 0, generation = 0, clockOffset = 0;
let warning = '', sessionExpired = false, step = 'overview', acknowledgedOld = false, acknowledgedNew = false;
let dialog, dialogBody, dialogFooter, progressMeter, progressFill, progressLabel, progressStage, dialogTitle, returnFocus, announcer;
let progressFrame = 0, displayedProgress = 0;
const pending = () => !!session?.confirmation_token || !!(operation && !operationFinal(operation.status));
const matchesCode = code => !!session && (String(code ?? '').trim() === session.code
  || (session.completed === true && String(code ?? '').trim() === ''));
const maskedCode = () => '****-' + (session?.code?.length > 4 ? session.code.slice(-4) : '****');

function requireCurrentCard() {
  if (!session) return false;
  if (matchesCode(document.getElementById('code').value)) return true;
  if (pending()) {
    document.getElementById('code').value = session.code;
    warning = '原卡仍有处理中或待核查的操作，已恢复原卡密，请先核对原任务。';
    render();
  } else {
    reset();
    window.showToast?.('卡密已变化，请重新验证后继续。', 'info');
  }
  return false;
}

function save() {
  try {
    if (session && !session.completed) { session.selected_binding_id = selected; sessionStorage.setItem(storageKey, JSON.stringify(session)); }
    else sessionStorage.removeItem(storageKey);
  } catch (_) { /* Storage restrictions do not change the server operation. */ }
}
function applySnapshot(value, adoptOperation = true) {
  if (!value) return;
  snapshot = value;
  const stamp = warrantyTimestamp(value.server_now);
  if (Number.isFinite(stamp)) clockOffset = stamp - Date.now();
  if (adoptOperation && value.active_operation && !operationFinal(value.active_operation.status)) {
    operation = value.active_operation;
    if (session) session.operation_token = operation.operation_token;
  }
  // A status response with no active operation is authoritative for a restored
  // session that had only a locally-created unknown placeholder. Do not keep
  // displaying that placeholder after the server has settled the task.
  if (adoptOperation && value.active_operation === null && operation?.status === 'unknown'
      && !session?.operation_token && !session?.confirmation_token) operation = null;
  if (selected && !value.bindings?.some(binding => String(binding.id) === String(selected))) selected = null;
  save();
}
async function api(path, body) {
  const response = await fetch('/redeem/warranty' + path, {
    method: body === undefined ? 'GET' : 'POST', headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body), credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(30000),
  });
  const data = await response.json().catch(() => null);
  const validData = data && typeof data === 'object' && !Array.isArray(data);
  if (!response.ok || !validData || data.success === false) {
    const message = typeof data?.detail === 'string' ? data.detail : typeof data?.error === 'string' ? data.error : typeof data?.message === 'string' ? data.message : '暂时无法核对服务器结果，请刷新状态。';
    const error = new Error(message); error.status = response.status;
    // A successful HTTP response without usable JSON cannot confirm whether the accepted operation ran.
    error.uncertain = response.ok && !validData; throw error;
  }
  return data;
}
function button(text, action, { primary = false, id, disabled = false } = {}) {
  const element = node('button', text, primary ? 'mw-button mw-button-primary' : 'mw-button mw-button-secondary');
  element.type = 'button'; element.disabled = disabled; if (id) element.id = id;
  element.addEventListener('click', () => void action()); return element;
}
function changeStep(value) { step = value; warning = ''; if (session) { session.identity_open = value === 'identity'; save(); } render(); if (dialog?.open) focusStep(); }
function focusStep() {
  const input = step === 'details' ? dialogBody.querySelector('#warrantyEmail') : null;
  (input || dialogTitle).focus({ preventScroll: true }); dialogBody.scrollTop = 0;
}
function ensureDialog() {
  if (dialog) return;
  dialog = node('dialog', '', 'multi-warranty-modal'); dialog.id = 'warrantyModal';
  dialog.setAttribute('aria-labelledby', 'warrantyModalTitle'); dialog.setAttribute('aria-describedby', 'warrantyModalHint');
  const header = node('header', '', 'mw-header'), heading = node('div');
  heading.append(node('p', 'TEAM · 席位管理', 'mw-eyebrow'));
  dialogTitle = node('h2', '管理你的质保席位'); dialogTitle.id = 'warrantyModalTitle'; dialogTitle.tabIndex = -1;
  const hint = node('p', '核对账号后，按步骤完成新增或换绑。', 'mw-subtitle'); hint.id = 'warrantyModalHint';
  heading.append(dialogTitle, hint);
  const close = button('×', dismiss, { id: 'warrantyModalClose' }); close.className = 'mw-close'; close.setAttribute('aria-label', '收起席位管理弹窗');
  header.append(heading, close);
  progressMeter = node('div', '', 'mw-progress-meter'); progressMeter.setAttribute('role', 'progressbar');
  progressMeter.setAttribute('aria-valuemin', '0'); progressMeter.setAttribute('aria-valuemax', '100');
  const progressMeta = node('div', '', 'mw-progress-meta'); progressStage = node('span', '核对卡密', 'mw-progress-stage');
  progressLabel = node('strong', '0%', 'mw-progress-label'); progressMeta.append(progressStage, progressLabel);
  const progressTrack = node('span', '', 'mw-progress-track'); progressFill = node('span', '', 'mw-progress-fill');
  progressTrack.append(progressFill); progressMeter.append(progressMeta, progressTrack);
  dialogBody = node('div', '', 'mw-body'); dialogBody.id = 'warrantyModalBody'; dialogFooter = node('footer', '', 'mw-footer');
  announcer = node('div', '', 'mw-sr-only'); announcer.setAttribute('role', 'status'); announcer.setAttribute('aria-live', 'polite'); announcer.setAttribute('aria-atomic', 'true');
  dialog.append(header, progressMeter, dialogBody, dialogFooter, announcer); document.body.append(dialog);
  dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
  dialog.addEventListener('close', () => { document.body.classList.remove('mw-modal-open'); });
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const bounds = dialog.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dismiss();
  });
  dialog.addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    const focusable = [...dialog.querySelectorAll('button:not(:disabled), input:not(:disabled), summary, [tabindex="0"]')]
      .filter(element => element.getClientRects().length && (element.type !== 'radio' || element.checked || !dialog.querySelector('input[name="warrantyOldBinding"]:checked')));
    const first = focusable[0], last = focusable.at(-1);
    if (!first) { event.preventDefault(); dialogTitle.focus(); }
    else if (event.shiftKey && (document.activeElement === first || document.activeElement === dialogTitle)) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialogTitle)) { event.preventDefault(); first.focus(); }
  });
  window.addEventListener('resize', positionDialog, { passive: true });
  window.addEventListener('scroll', positionDialog, { passive: true });
}
function positionDialog() {
  if (!dialog) return;
  const desktop = window.matchMedia?.('(min-width: 901px)').matches;
  const anchor = desktop ? document.querySelector('.split-content-panel, .redeem-action-column') : null;
  if (!anchor) {
    dialog.classList.remove('mw-modal-anchored');
    for (const name of ['left', 'top', 'width', 'max-height']) dialog.style.removeProperty(name);
    return;
  }
  const rect = anchor.getBoundingClientRect(), gutter = 24;
  const width = Math.min(620, Math.max(420, rect.width - gutter * 2));
  const left = Math.max(gutter, Math.min(window.innerWidth - width - gutter, rect.left + (rect.width - width) / 2));
  dialog.classList.add('mw-modal-anchored');
  dialog.style.width = `${width}px`; dialog.style.maxHeight = `min(700px, calc(100dvh - ${gutter * 2}px))`;
  dialog.style.left = `${left}px`; dialog.style.top = '50%';
}
function open() {
  if (!session || !snapshot || !requireCurrentCard()) return;
  ensureDialog();
  if (operation && step !== 'identity') step = operationFinal(operation.status) ? 'result' : 'progress';
  session.modal_open = true; save(); render();
  if (!dialog.open) {
    const previous = document.activeElement;
    returnFocus = previous?.matches('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex="0"]') && !dialog.contains(previous)
      ? previous : document.getElementById('verifyBtn');
    positionDialog(); dialog.showModal(); document.body.classList.add('mw-modal-open'); focusStep();
  }
}
function dismiss() {
  if (!dialog?.open) return;
  dialog.close(); document.body.classList.remove('mw-modal-open');
  if (session) { session.modal_open = false; save(); }
  const target = returnFocus?.isConnected && !returnFocus.disabled ? returnFocus : document.getElementById('verifyBtn');
  target?.focus({ preventScroll: true });
}
function activate() {
  document.getElementById('code').value = session.completed ? '' : session.code || '';
  const group = document.getElementById('inviteEmailGroup'); group.hidden = true; group.style.display = 'none'; document.getElementById('email').disabled = true;
  document.querySelector('.redeem-verified-card')?.remove();
  document.dispatchEvent(new CustomEvent('warranty:active', { detail: { code: session.code } })); root.hidden = false;
  clearInterval(clockTimer);
  clockTimer = window.setInterval(() => { if (!dialog?.open || !['details', 'confirm'].includes(step)) render(); }, 30000);
}
function cardSummary(view, compact = false) {
  const card = node('section', '', compact ? 'mw-card mw-card-compact' : 'mw-card');
  const top = node('div', '', 'mw-card-top');
  top.append(node('span', snapshot.seat_type === 'premium' ? '高级质保席位' : '标准质保席位', 'mw-card-label'), node('span', '卡密已验证', 'mw-verified')); card.append(top);
  const stats = node('div', '', 'mw-stats');
  for (const [value, label] of [[view.remaining === null ? '不限' : view.remaining, '剩余可用次数'], [`${view.bindingCount}/${view.maximum}`, '当前绑定'], [view.reserved, '正在处理']]) {
    const item = node('div'); item.append(node('strong', value), node('span', label)); stats.append(item);
  }
  card.append(stats, node('p', view.timing.waiting ? `首次成功后可用 ${snapshot.warranty_duration_hours} 小时` : `到期 ${warrantyDate(snapshot.warranty_deadline)}`, 'mw-card-deadline')); return card;
}
function renderEntry(view) {
  root.replaceChildren();
  const status = operation ? warrantyProgress(operation, snapshot) : null;
  const icon = node('span', status?.tone === 'success' ? '✓' : '↗', 'mw-entry-icon'), copy = node('div', '', 'mw-entry-copy');
  copy.append(node('strong', status ? status.title : snapshot.seat_type === 'premium' ? '高级质保卡已验证' : '标准质保卡已验证'), node('span', `已绑定 ${view.bindingCount}/${view.maximum} · ${view.quotaText}`));
  if (pending()) copy.append(node('small', '任务持续处理，可随时打开查看进度。')); root.append(icon, copy);
  if (session.completed) {
    copy.append(node('small', '本次兑换已完成。'));
    root.append(button('兑换其他卡密', startAnotherCard, { id: 'warrantyNewCard' }));
    if (document.getElementById('code').value === session.code) document.getElementById('code').value = '';
  }
  root.classList.toggle('mw-entry-completed', !!session.completed);
  const verify = document.getElementById('verifyBtn');
  verify.textContent = session.completed ? '查看本次结果' : operation ? operationFinal(operation.status) ? '查看绑定结果' : '查看处理进度' : '打开席位管理';
  verify.disabled = false; verify.setAttribute('aria-haspopup', 'dialog'); verify.setAttribute('aria-controls', 'warrantyModal');
  document.getElementById('code').disabled = pending(); document.getElementById('code').required = !session.completed;
  document.getElementById('email').disabled = true;
}
function bindingsList(view, selectable = false) {
  const list = node(selectable ? 'fieldset' : 'section', '', 'mw-bindings');
  list.append(node(selectable ? 'legend' : 'h3', selectable ? '选择要解除的旧账号' : '当前绑定账号', 'mw-section-title'));
  if (!view.bindings.length) list.append(node('p', '暂未绑定账号，完成首次邀请后会显示在这里。', 'mw-empty'));
  for (const binding of view.bindings) {
    const label = node(selectable ? 'label' : 'div', '', 'mw-binding');
    if (selectable) {
      const radio = node('input'); radio.type = 'radio'; radio.name = 'warrantyOldBinding'; radio.value = binding.id; radio.id = 'warrantyBinding' + binding.id;
      radio.checked = String(selected) === String(binding.id); radio.disabled = busy;
      radio.addEventListener('change', () => { selected = binding.id; save(); render(); }); label.append(radio);
    } else label.append(node('span', '@', 'mw-binding-icon'));
    const copy = node('span', '', 'mw-binding-copy');
    copy.append(node('strong', binding.email), node('span', `${binding.team_name || 'Team'} · ${bindingStatus(binding.status || binding.state)}`));
    if (binding.member_identity?.verified === true) {
      copy.append(node('small', ['账号已识别', binding.member_identity.name, binding.member_identity.member_id_hint].filter(Boolean).join(' · '), 'mw-identity-verified'));
    } else if (!selectable && ['invited', 'joined', 'reserved', 'review'].includes(binding.state || binding.status)) {
      const identify = button('刷新账号核验', () => showIdentity(binding), { id: 'warrantyIdentify' + binding.id, disabled: busy || sessionExpired || view.timing.disabled });
      identify.classList.add('mw-identity-button'); copy.append(identify);
      if ((binding.state || binding.status) === 'invited') {
        const remaining = Number(binding.manual_resend_remaining || 0);
        const retry = button(remaining > 0 ? '手动重发邀请（剩余1次）' : '手动重发已用完', () => retryInvite(binding), { id: 'warrantyRetryInvite' + binding.id, disabled: busy || sessionExpired || view.timing.disabled || remaining < 1 });
        retry.classList.add('mw-identity-button'); copy.append(retry);
      }
    }
    if (selectable && String(selected) === String(binding.id)) copy.append(node('small', binding.shared ? '其他有效授权会保留其成员身份，仅解除本卡绑定。' : '将移出旧账号或撤销尚未接受的邀请。', 'mw-impact'));
    label.append(copy); list.append(label);
  }
  return list;
}
async function retryInvite(binding) {
  if (busy || !session?.warranty_session_token || !binding?.id || Number(binding.manual_resend_remaining || 0) < 1) return;
  busy = true; warning = ''; render();
  try {
    const result = await api('/bindings/' + encodeURIComponent(binding.id) + '/retry-invite', { warranty_session_token: session.warranty_session_token });
    if (result.warranty) applySnapshot(result.warranty);
    warning = result.message || '已手动重试一次邀请，请到邮箱接受。';
  } catch (error) {
    warning = error.message || '邀请重发未完成，请刷新后核对。';
    try {
      const state = await api('/status', { warranty_session_token: session.warranty_session_token });
      if (state.warranty) applySnapshot(state.warranty);
    } catch (_) { /* The server remains authoritative when status is unavailable. */ }
  }
  finally { busy = false; render(); }
}
function showIdentity(binding) {
  if (busy || !requireCurrentCard()) return;
  session.identity = { mode: 'automatic', binding_id: binding.id, email: binding.email, team_name: binding.team_name };
  preview = null; acknowledgedOld = acknowledgedNew = false;
  changeStep('identity');
  void checkIdentity();
}
function identityBinding() {
  return snapshot?.bindings?.find(binding => String(binding.id) === String(session?.identity?.binding_id)
    && ['invited', 'joined', 'reserved', 'review'].includes(binding.state || binding.status));
}
function renderIdentity() {
  dialogTitle.textContent = '核对绑定账号';
  const binding = identityBinding(), identity = session.identity || {};
  const result = identity.result;
  dialogBody.append(node('p', '系统自动核对绑定账号及当前成员名单。本步骤不移除账号、不扣兑换次数。', 'mw-notice mw-notice-info'));
  if (!binding && !result) {
    dialogBody.append(node('p', '原绑定已变化，请返回绑定列表核对。', 'mw-notice'));
  } else {
    const account = node('section', '', 'mw-account-confirm'); account.append(node('span', '当前绑定账号', 'mw-account-caption'), node('strong', binding?.email || identity.email), node('p', binding?.team_name || identity.team_name || 'Team')); dialogBody.append(account);
    if (busy && !result) {
      const progress = node('section', '', 'mw-result-banner mw-identity-result'); progress.setAttribute('role', 'status'); progress.setAttribute('aria-busy', 'true');
      const activity = node('div', '', 'mw-is-current'); activity.append(node('span', '', 'mw-stage-marker')); progress.append(activity, node('strong', '正在核对账号与成员名单'), node('p', '核验结果返回后会显示在这里。')); dialogBody.append(progress);
    }
    if (result) {
      const confirmed = result.verified === true;
      const banner = node('section', '', 'mw-result-banner mw-identity-result ' + (confirmed ? 'mw-tone-success' : 'mw-tone-waiting')); banner.id = 'warrantyIdentityResult'; banner.setAttribute('role', 'status');
      banner.append(node('strong', confirmed ? result.absent ? '已确认旧账号离开' : '账号身份已核实' : result.state === 'unavailable' ? '暂时无法获取成员名单' : '旧账号身份仍待核对'), node('p', result.message || '暂时无法确认，请稍后重新核验。'));
      if (result.member_id_hint) banner.append(node('p', '账号标识 ' + result.member_id_hint)); dialogBody.append(banner);
      if (confirmed) dialogBody.append(node('p', pending() ? '原换绑任务仍会继续核对，请返回查看处理结果。' : '下一步填写新账号，核对要移出和加入的账号后，再确认换绑。', 'mw-footnote'));
    }
  }
  dialogFooter.append(button(pending() ? '查看换绑进度' : '返回绑定列表', () => changeStep(operation ? operationFinal(operation.status) ? 'result' : 'progress' : 'overview'), { id: 'warrantyIdentityBack', disabled: busy }));
  if (result?.verified && !pending()) {
    const view = warrantyView(snapshot, now());
    dialogFooter.append(button('继续换绑', () => { selected = binding?.id || null; save(); changeStep('details'); }, { primary: true, id: 'warrantyIdentityContinue', disabled: busy || sessionExpired || !!view.disabledReason }));
  } else if (binding) {
    dialogFooter.append(button(busy ? '正在核验…' : '重新核验', checkIdentity, { primary: true, id: 'warrantyIdentityCheck', disabled: busy || sessionExpired }));
  }
}
async function checkIdentity() {
  if (!session || busy || !identityBinding() || !requireCurrentCard()) return;
  const own = generation, bindingId = session.identity.binding_id;
  const payload = { warranty_session_token: session.warranty_session_token, binding_id: bindingId };
  busy = true; warning = ''; delete session.identity.result; save(); render();
  try {
    const result = await api('/identity/reconcile', payload); if (own !== generation) return;
    if (typeof result.verified !== 'boolean' || typeof result.absent !== 'boolean' || !['identified', 'absent', 'unresolved', 'unavailable'].includes(result.state)
        || (result.verified !== ['identified', 'absent'].includes(result.state)) || (result.absent !== (result.state === 'absent'))) throw new Error('核验信息不完整，请稍后重新核验。');
    session.identity.result = { verified: result.verified, absent: result.absent, state: result.state,
      message: typeof result.message === 'string' ? result.message : '', member_id_hint: typeof result.member_id_hint === 'string' ? result.member_id_hint : null };
    save();
    if (result.warranty) applySnapshot(result.warranty);
    else try { const status = await api('/status', { warranty_session_token: session.warranty_session_token }); if (own === generation) applySnapshot(status.warranty); } catch (_) { if (own === generation) warning = '核验结果已保留，绑定列表暂未刷新，请稍后重试。'; }
  } catch (error) {
    if (own !== generation) return;
    sessionExpired = error.status === 401 || error.status === 403; warning = error.message;
  } finally { if (own === generation) { busy = false; render(); if (step === 'identity' && dialog.open) document.getElementById('warrantyIdentityResult')?.scrollIntoView({ block: 'nearest' }); schedule(); } }
}
function renderOverview(view) {
  dialogTitle.textContent = '管理你的质保席位'; dialogBody.append(cardSummary(view));
  const time = node('div', '', 'mw-time'); time.append(node('strong', view.timing.title));
  view.timing.lines.forEach(line => time.append(node('p', line))); dialogBody.append(time, bindingsList(view));
  if (snapshot.history_bindings?.length) {
    const history = node('details', '', 'mw-history'), toggle = node('summary', `历史绑定 · ${snapshot.history_bindings.length} 条`); toggle.id = 'warrantyHistoryToggle'; history.append(toggle);
    snapshot.history_bindings.forEach(binding => history.append(node('p', `${binding.email} · ${binding.message || '本卡绑定已解除'} · ${warrantyDate(binding.removed_at || binding.released_at)}`))); dialogBody.append(history);
  }
  dialogBody.append(node('p', '每次成功新增或换绑使用 1 次兑换机会，期限保持不变。', 'mw-footnote'));
  if (view.disabledReason) dialogBody.append(node('p', view.disabledReason, 'mw-notice'));
  dialogBody.append(button(busy ? '正在刷新…' : '刷新卡密状态', refreshState, { id: 'warrantyRefreshOverview', disabled: busy }));
  dialogFooter.append(button('收起', dismiss, { id: 'warrantyDismiss' }), button(view.full ? '开始换绑' : '新增绑定', () => changeStep('details'), { primary: true, id: 'warrantyStart', disabled: !!view.disabledReason || busy || sessionExpired }));
}
function renderDetails(view) {
  dialogTitle.textContent = view.full ? '填写新的绑定账号' : '添加你的绑定账号';
  const form = node('form', '', 'mw-edit-form'); form.id = 'warrantyEditForm'; form.noValidate = true;
  const label = node('label', '新绑定邮箱', 'mw-section-title'); label.htmlFor = 'warrantyEmail';
  const email = node('input'); email.id = 'warrantyEmail'; email.type = 'email'; email.inputMode = 'email'; email.autocomplete = 'email'; email.spellcheck = false;
    email.className = 'mw-email-input'; email.placeholder = '填写完整邮箱，后缀不限'; email.maxLength = 254; email.value = session.draft_email || session.email || ''; email.disabled = busy; email.setAttribute('aria-describedby', 'warrantyEmailHint');
  email.addEventListener('input', () => { session.draft_email = email.value; save(); });
  const hint = node('p', '请核对拼写，勿用同一邮箱同时重复兑换，勿使用购买的匿名邮箱。清理开启时，无邮箱、无有效卡密绑定或授权到期的客户成员将被自动清退。', 'mw-footnote'); hint.id = 'warrantyEmailHint'; form.append(label, email, hint);
  if (view.full) form.append(node('p', `当前 ${view.maximum} 个绑定名额已满，请明确选择要替换的账号。`, 'mw-notice'), bindingsList(view, true));
  else form.append(node('p', '还有空闲绑定名额，本次会新增一个账号。', 'mw-notice mw-notice-info'));
  form.addEventListener('submit', event => { event.preventDefault(); void prepare(); }); dialogBody.append(form);
  dialogFooter.append(button('返回卡信息', () => changeStep('overview'), { id: 'warrantyBack', disabled: busy }), button(busy ? '正在核对…' : '下一步，核对账号', prepare, { primary: true, id: 'warrantyPreview', disabled: busy }));
}
function confirmationAccount(title, email, detail, kind) {
  const panel = node('section', '', 'mw-account-confirm mw-account-' + kind);
  panel.append(node('span', title, 'mw-account-caption'), node('strong', email), node('p', detail)); return panel;
}
function renderConfirmation(view) {
  if (!preview) { step = 'details'; renderDetails(view); return; }
  const subject = preview.subject || {}, old = view.bindings.find(binding => String(binding.id) === String(subject.old_binding_id));
  const oldEmail = subject.old_email || old?.email, newEmail = subject.email || subject.new_email || session.draft_email;
  dialogTitle.textContent = oldEmail ? '确认移出与加入的账号' : '确认新账号与使用次数';
  if (oldEmail) dialogBody.append(confirmationAccount('解除本卡绑定', oldEmail, subject.shared_old ? '其他有效授权保留其 Team 成员身份。' : '旧账号将移出 Team，或撤销尚未接受的邀请。', 'old'));
  dialogBody.append(confirmationAccount('加入新账号', newEmail, `自动分配${snapshot.seat_type === 'premium' ? '高级' : '标准'}质保席位。邀请发出后需要在邮箱中接受。`, 'new'));
  const remaining = subject.remaining_after === null ? '不限次数' : `${subject.remaining_after ?? Math.max(0, (view.remaining || 0) - 1)} 次`;
  dialogBody.append(node('p', `成功后可用 ${remaining} · ${view.timing.waiting ? `首次成功后开始 ${snapshot.warranty_duration_hours} 小时质保` : `到期时间仍为 ${warrantyDate(snapshot.warranty_deadline)}`}`, 'mw-footnote'));
  const notice = node('details', '', 'mw-confirm-notice'); notice.append(node('summary', '查看使用规则与本次影响'));
  const lines = node('ul'); for (const line of preview.notice || []) lines.append(node('li', line)); notice.append(lines); dialogBody.append(notice);
  const acknowledgements = node('div', '', 'mw-acknowledgements');
  function acknowledge(id, text, checked, update) {
    const label = node('label', '', 'mw-acknowledgement'), input = node('input'); input.type = 'checkbox'; input.id = id; input.checked = checked; input.disabled = busy;
    input.addEventListener('change', () => {
      update(input.checked); const confirm = document.getElementById('warrantyConfirm');
      if (confirm) confirm.disabled = busy || !acknowledgedNew || (!!oldEmail && !acknowledgedOld);
      label.scrollIntoView({ block: 'nearest' });
    });
    label.append(input, node('span', text)); acknowledgements.append(label);
  }
  if (oldEmail) acknowledge('warrantyAcknowledgeOld', `我确认解除 ${oldEmail} 的本卡绑定。`, acknowledgedOld, value => { acknowledgedOld = value; });
  acknowledge('warrantyAcknowledgeNew', `我确认加入 ${newEmail}，成功后使用 1 次兑换机会。`, acknowledgedNew, value => { acknowledgedNew = value; }); dialogBody.append(acknowledgements);
  dialogFooter.append(button('返回修改', () => { preview = null; acknowledgedOld = acknowledgedNew = false; changeStep('details'); }, { id: 'warrantyBack', disabled: busy }),
    button(busy ? '正在提交…' : oldEmail ? '确认移出并加入' : '确认并发送邀请', execute, { primary: true, id: 'warrantyConfirm', disabled: busy || !acknowledgedNew || (!!oldEmail && !acknowledgedOld) }));
}
function renderProgress(view) {
  const progress = warrantyProgress(operation, snapshot); dialogTitle.textContent = progress.title;
  const banner = node('section', '', 'mw-result-banner mw-tone-' + progress.tone);
  const statusMessage = operation?.queue_waiting ? progress.hint : operation?.message || progress.hint;
  const announcement = `${progress.title}。${statusMessage}`;
  if (announcer.textContent !== announcement) announcer.textContent = announcement;
  banner.append(node('span', progress.tone === 'success' ? '✓' : progress.tone === 'error' ? '!' : '↻', 'mw-result-icon'), node('strong', operation?.queue_waiting ? progress.title : operation?.message || progress.title));
  if (progress.tone === 'success') {
    const completedBinding = view.bindings?.find(binding => !binding.removed_at && !binding.released_at) || view.bindings?.[0];
    const account = completedBinding?.email || operation?.email || operation?.new_email;
    banner.append(node('p', `请登录${account ? ` ${account} 对应的` : ''} ChatGPT 账号；如邮箱中有 Team 邀请，请先接受，然后在工作区菜单切换到新 Team 即可使用。`, 'mw-success-guidance'));
  } else if (progress.hint) banner.append(node('p', progress.hint));
  dialogBody.append(banner);
  const stages = node('ol', '', 'mw-operation-steps'); stages.setAttribute('aria-label', '后台实际处理进度');
  for (const item of progress.rows) {
    const row = node('li', '', 'mw-operation-step mw-is-' + item.state); row.dataset.stage = item.id; row.dataset.state = item.state;
    if (['current', 'waiting', 'stopped'].includes(item.state)) row.setAttribute('aria-current', 'step');
    const marker = node('span', item.state === 'done' ? '✓' : item.state === 'stopped' ? '!' : '', 'mw-stage-marker'); marker.setAttribute('aria-hidden', 'true');
    row.append(marker, node('span', item.label), node('small', ({ done: '已完成', current: '处理中', waiting: '核对中', stopped: '已停止', pending: '等待' })[item.state])); stages.append(row);
  }
  const doneCount = progress.rows.filter(item => item.done).length;
  const details = node('details', '', 'mw-operation-details');
  details.append(node('summary', `处理明细 · ${doneCount}/${progress.rows.length} 已完成`), stages);
  dialogBody.append(details);
  if (operation && operationFinal(operation.status)) {
    const activeBinding = view.bindings?.find(binding => !binding.removed_at && !binding.released_at) || view.bindings?.[0];
    const summary = node('section', '', 'mw-result-summary');
    summary.append(node('h3', '结果摘要'));
    const summaryRows = [
      ['当前账号', activeBinding?.email || operation?.email || operation?.new_email || '等待账号列表同步'],
      ['席位类型', snapshot.seat_type === 'premium' ? '高级质保席位' : '标准质保席位'],
      ['剩余次数', view.unlimited ? '不限次数' : `${Math.max(0, Number(view.remaining || 0))} 次`],
      ['到期时间', snapshot.warranty_deadline ? warrantyDate(snapshot.warranty_deadline) : view.timing.title],
    ];
    for (const [label, value] of summaryRows) {
      const row = node('div'); row.append(node('span', label), node('strong', value)); summary.append(row);
    }
    dialogBody.append(summary);
    if (operation.old_released && !['completed', 'succeeded'].includes(operation.status)) dialogBody.append(node('p', '旧账号的本卡绑定已解除，新账号未完成加入；本次未计成功次数。', 'mw-notice'));
    dialogFooter.append(button('完成', dismiss, { id: 'warrantyDismiss' }), button('返回管理绑定', () => {
      session.completed = false; activate();
      operation = preview = null; delete session.operation_token; delete session.confirmation_token; selected = null; save(); changeStep('overview');
    }, { primary: true, id: 'warrantyManageAgain' }));
  } else {
    const selfService = snapshot?.self_service;
    if (selfService) {
      const panel = node('section', '', 'mw-notice');
      panel.append(node('strong', selfService.title || '需要你确认'));
      if (selfService.message) panel.append(node('p', selfService.message));
      if (selfService.waiting_for === 'old_exit') {
        panel.append(node('p', '请用旧账号登录 ChatGPT → 设置 → 工作区 → 退出该 Team，完成后点下方按钮；系统会自动确认并继续换绑。', 'mw-footnote'));
      }
      dialogBody.append(panel);
    }
    dialogBody.append(node('p', '收起弹窗不会取消操作。可在本页重新打开，刷新页面后也会恢复同一任务。', 'mw-footnote'));
    const actions = node('div', '', 'mw-inline-actions'); actions.append(button(busy ? '正在刷新…' : '刷新处理状态', refreshState, { id: 'warrantyRefresh', disabled: busy }));
    if (snapshot?.self_service) {
      for (const item of snapshot.self_service.buttons || []) {
        const primary = item.key === 'continue';
        actions.append(button(item.label, () => selfServiceAction(item.key), { primary, id: 'warrantySelf_' + item.key, disabled: busy }));
      }
    }
    if (warrantyCanCancel(operation)) actions.append(button('取消尚未开始的排队', cancelQueuedOperation, { id: 'warrantyCancelQueue', disabled: busy }));
    dialogBody.append(actions, bindingsList(view)); dialogFooter.append(button('收起，稍后查看', dismiss, { primary: true, id: 'warrantyDismiss' }));
  }
}

function updateProgress(target, stageLabel, running) {
  target = Math.max(0, Math.min(100, Math.round(target)));
  cancelAnimationFrame(progressFrame);
  progressStage.textContent = stageLabel;
  progressMeter.classList.toggle('mw-progress-running', !!running);
  const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  const start = displayedProgress;
  const duration = dialog?.open && !reduceMotion ? 520 : 0;
  const paint = value => {
    displayedProgress = Math.round(value);
    progressMeter.setAttribute('aria-valuenow', String(displayedProgress));
    progressMeter.setAttribute('aria-label', `${stageLabel}，当前进度 ${displayedProgress}%`);
    progressFill.style.width = `${displayedProgress}%`; progressLabel.textContent = `${displayedProgress}%`;
  };
  if (!duration || start === target) { paint(target); return; }
  const startedAt = performance.now();
  const tick = timestamp => {
    const elapsed = Math.min(1, (timestamp - startedAt) / duration);
    const eased = 1 - Math.pow(1 - elapsed, 3);
    paint(start + (target - start) * eased);
    if (elapsed < 1) progressFrame = requestAnimationFrame(tick);
  };
  progressFrame = requestAnimationFrame(tick);
}

function render() {
  if (!root || !session || !snapshot) return;
  const view = warrantyView(snapshot, now()); renderEntry(view); ensureDialog();
  dialog.classList.toggle('mw-seat-premium', snapshot.seat_type === 'premium');
  document.getElementById('warrantyModalHint').textContent = `卡密 ${maskedCode()} · ${step === 'identity' ? '系统自动核验，无需修改账号资料。' : '核对账号后，按步骤完成新增或换绑。'}`;
  const focused = dialog.contains(document.activeElement) ? document.activeElement.id : '', scroll = dialogBody.scrollTop, historyOpen = dialogBody.querySelector('.mw-history')?.open;
  const progressState = (() => {
    if (step === 'identity') return { value: session.identity?.result || warning ? 100 : 45, label: session.identity?.result || warning ? '账号核验完成' : '正在核对账号', running: busy };
    if (operation && ['progress', 'result'].includes(step)) {
      const state = warrantyProgress(operation, snapshot), done = state.rows.filter(row => row.done).length;
      const current = state.rows.find(row => ['current', 'waiting', 'stopped'].includes(row.state));
      const final = state.tone === 'success';
      const value = final ? 100 : Math.min(96, 56 + Math.round(done / Math.max(1, state.rows.length) * 40) + (current?.state === 'current' ? 3 : 0));
      return { value, label: final ? '处理完成' : current?.label || state.title, running: !operationFinal(operation.status) && state.tone === 'active' };
    }
    return ({ overview: { value: 10, label: '核对卡密' }, details: { value: 32, label: '填写绑定账号' }, confirm: { value: 56, label: '确认本次操作' }, progress: { value: 60, label: '提交处理中', running: true }, result: { value: 100, label: '处理完成' } })[step]
      || { value: 0, label: '准备开始' };
  })();
  updateProgress(progressState.value, progressState.label, progressState.running);
  const previousStep = dialog.dataset.step;
  dialogBody.replaceChildren(); dialogFooter.replaceChildren();
  if (step === 'identity') renderIdentity(); else if (step === 'overview') renderOverview(view); else if (step === 'details') renderDetails(view); else if (step === 'confirm') renderConfirmation(view); else renderProgress(view);
  if (warning) { const alert = node('p', warning, 'mw-error'); alert.id = 'warrantyWarning'; alert.setAttribute('role', 'alert'); dialogBody.append(alert); }
  if (sessionExpired) dialogBody.append(button('重新验证原卡并恢复状态', () => {
    const code = session.code; reset(true); document.getElementById('code').value = code; document.getElementById('verifyBtn').click();
  }, { id: 'warrantyReverify' }));
  if (previousStep !== step) {
    dialog.dataset.step = step; dialogBody.classList.remove('mw-step-enter');
    void dialogBody.offsetWidth; dialogBody.classList.add('mw-step-enter');
  }
  if (dialog.open && focused && document.getElementById(focused)?.closest('dialog') === dialog) document.getElementById(focused).focus({ preventScroll: true });
  if (historyOpen && dialogBody.querySelector('.mw-history')) dialogBody.querySelector('.mw-history').open = true;
  dialogBody.scrollTop = scroll;
}
function schedule() {
  clearTimeout(pollTimer);
  // waiting_user 不再由后台自动推进（等用户自助），停止轮询但保留手动刷新与自助按钮。
  if (!sessionExpired && session && pending() && !['waiting_user', 'review', 'unknown', 'needs_review'].includes(operation?.status)) {
    pollTimer = window.setTimeout(() => void refreshState(), 2500);
  }
}
function acceptOperation(data) {
  const active = data.warranty?.active_operation;
  operation = active?.operation_id === data.operation_id ? { ...data, ...active } : data;
  applySnapshot(data.warranty, false);
  if (data.operation_token) session.operation_token = data.operation_token;
  if (operationFinal(data.status)) { delete session.confirmation_token; selected = null; }
  if (['completed', 'succeeded'].includes(data.status)) {
    session.completed = true;
    document.dispatchEvent(new CustomEvent('warranty:completed'));
  }
  if (step !== 'identity') step = operationFinal(data.status) ? 'result' : 'progress'; preview = null; save(); render(); schedule();
}
async function refreshState() {
  if (!session || busy) return;
  if (snapshot && !requireCurrentCard()) { schedule(); return; }
  const own = generation; busy = true; warning = ''; render();
  try {
    if (session.operation_token) {
      const result = await api('/operations/' + encodeURIComponent(session.operation_token)); if (own !== generation) return; acceptOperation(result);
    } else if (session.confirmation_token) {
      const result = await api('/confirm', { warranty_session_token: session.warranty_session_token, confirmation_token: session.confirmation_token, accepted: true }); if (own !== generation) return; acceptOperation(result);
    } else {
      const data = await api('/status', { warranty_session_token: session.warranty_session_token }); if (own !== generation) return; applySnapshot(data.warranty);
      if (operation && step !== 'identity') step = operationFinal(operation.status) ? 'result' : 'progress';
    }
  } catch (error) {
    if (own !== generation) return; sessionExpired = error.status === 401 || error.status === 403;
    warning = sessionExpired ? '卡密查询会话已过期，请重新验证原卡；已有操作会继续保留。' : error.message;
  } finally { if (own === generation) { busy = false; render(); schedule(); } }
}
async function prepare() {
  if (!session || !snapshot || busy || pending()) return;
  if (!requireCurrentCard()) return;
  const value = document.getElementById('warrantyEmail')?.value ?? session.draft_email, selection = warrantySelection(snapshot, value, selected, now());
  if (selection.error) { warning = selection.error; render(); return; }
  session.draft_email = selection.email; save();
  const own = generation; busy = true; warning = ''; render();
  try {
    const data = await api('/confirmation', { warranty_session_token: session.warranty_session_token, email: selection.email, old_binding_id: selection.old_binding_id }); if (own !== generation) return; applySnapshot(data.warranty);
    if (data.already_bound) { warning = '该邮箱已绑定，不会重复扣次。'; return; }
    if (!data.confirmation_token || !data.subject) throw new Error('确认信息不完整，请刷新状态后重新核对。');
    preview = data; acknowledgedOld = acknowledgedNew = false; step = 'confirm';
  } catch (error) {
    if (own !== generation) return; sessionExpired = error.status === 401 || error.status === 403; warning = error.message;
    if (error.status === 409) {
      try { const data = await api('/status', { warranty_session_token: session.warranty_session_token }); if (own === generation) { applySnapshot(data.warranty); if (operation) step = 'progress'; } } catch (_) {}
    }
  } finally { if (own === generation) { busy = false; render(); if (step === 'confirm' && dialog.open) focusStep(); schedule(); } }
}
async function execute() {
  if (!session || !preview || busy || pending() || !acknowledgedNew || (preview.subject?.old_binding_id && !acknowledgedOld)) return;
  if (!requireCurrentCard()) return;
  const own = generation, token = preview.confirmation_token;
  session.confirmation_token = token; session.email = preview.subject.email || preview.subject.new_email || session.draft_email; save();
  busy = true; warning = ''; operation = { status: 'processing', kind: preview.subject.action, old_binding_id: preview.subject.old_binding_id, email: session.email, message: '正在提交已确认的操作。' };
  step = 'progress'; render(); focusStep();
  try {
    const data = await api('/confirm', { warranty_session_token: session.warranty_session_token, confirmation_token: token, accepted: true }); if (own === generation) acceptOperation(data);
  } catch (error) {
    if (own !== generation) return;
    if (error.uncertain || !error.status || error.status >= 500) operation = { ...operation, status: 'unknown', message: '服务器结果尚未确认，正在核对已确认的操作。恢复时会继续同一任务。' };
    else {
      delete session.confirmation_token; operation = preview = null; acknowledgedOld = acknowledgedNew = false; step = 'details'; save(); sessionExpired = error.status === 401 || error.status === 403;
      if (error.status === 409) {
        try { const data = await api('/status', { warranty_session_token: session.warranty_session_token }); if (own === generation) { applySnapshot(data.warranty); if (operation) step = 'progress'; } } catch (_) {}
      }
    }
    warning = error.message;
  } finally { if (own === generation) { busy = false; render(); schedule(); } }
}
async function cancelQueuedOperation() {
  if (!session || busy || !warrantyCanCancel(operation)) return;
  const own = generation, token = operation.operation_token; busy = true; warning = ''; render();
  try {
    const data = await api('/operations/' + encodeURIComponent(token) + '/cancel', { warranty_session_token: session.warranty_session_token }); if (own === generation) acceptOperation(data);
  } catch (error) {
    if (own !== generation) return; warning = error.message || '取消结果尚未确认，请刷新状态。';
    try { const data = await api('/operations/' + encodeURIComponent(token)); if (own === generation) acceptOperation(data); } catch (_) { warning += ' 当前结果仍待核对。'; }
  } finally { if (own === generation) { busy = false; render(); schedule(); } }
}
async function selfServiceAction(key) {
  if (!session || busy || !session.operation_token) return;
  const own = generation, token = session.operation_token; busy = true; warning = ''; render();
  try {
    const data = await api('/operations/' + encodeURIComponent(token) + '/' + key, { warranty_session_token: session.warranty_session_token });
    if (own === generation) { warning = ''; acceptOperation(data); }
  } catch (error) {
    if (own === generation) warning = error.message || '操作未能确认，请刷新状态后重试。';
  } finally { if (own === generation) { busy = false; render(); schedule(); } }
}
function startAnotherCard() {
  if (!reset()) return;
  const input = document.getElementById('code');
  input.value = '';
  input.focus();
}
function reset(force = false) {
  if (pending() && !force) {
    document.getElementById('code').value = session.code;
    warning = '原卡仍有处理中或待核查的操作，请先核对原任务。';
    open(); return false;
  }
  generation++; clearTimeout(pollTimer); clearInterval(clockTimer); dismiss();
  session = snapshot = operation = preview = selected = null; warning = ''; busy = sessionExpired = acknowledgedOld = acknowledgedNew = false; step = 'overview'; save();
  if (root) { root.hidden = true; root.replaceChildren(); }
  document.getElementById('code').disabled = false;
  document.getElementById('code').required = true;
  const group = document.getElementById('inviteEmailGroup'); group.hidden = true; group.style.display = 'none'; document.getElementById('email').disabled = true;
  const verify = document.getElementById('verifyBtn'); verify.disabled = false; verify.textContent = '验证卡密'; verify.removeAttribute('aria-haspopup'); verify.removeAttribute('aria-controls');
  document.dispatchEvent(new CustomEvent('warranty:reset')); return true;
}
window.warrantyRedemption = {
  get active() { return !!session; }, get pending() { return pending(); }, matchesCode, render, open, submit: open, reset,
  adopt(data, code) {
    if (pending() && session.code === code) { session.warranty_session_token = data.warranty_session_token; applySnapshot(data.warranty); activate(); open(); schedule(); return; }
    if (pending()) { reset(); return; }
    reset(true); session = { warranty_session_token: data.warranty_session_token, code, modal_open: true }; applySnapshot(data.warranty); activate(); open(); schedule();
  },
};
async function restore() {
  const own = generation;
  try { session = JSON.parse(sessionStorage.getItem(storageKey) || 'null'); } catch (_) {}
  if (!session?.warranty_session_token) { session = null; return; }
  selected = session.selected_binding_id || null;
  try {
    if (session.operation_token) {
      const data = await api('/operations/' + encodeURIComponent(session.operation_token)); if (own !== generation) return; acceptOperation(data);
      if (session?.completed) { startAnotherCard(); return; }
    } else {
      const data = await api('/status', { warranty_session_token: session.warranty_session_token }); if (own !== generation) return; applySnapshot(data.warranty);
      if (session.confirmation_token && !operation) operation = { status: 'unknown', message: '正在恢复此前已确认的操作。' };
      if (operation) step = operationFinal(operation.status) ? 'result' : 'progress';
    }
    let reconcileIdentity = false;
    if (session.identity_open && session.identity?.binding_id) {
      step = 'identity';
      if (session.identity.mode !== 'automatic') {
        const binding = identityBinding();
        session.identity = { mode: 'automatic', binding_id: session.identity.binding_id, email: binding?.email, team_name: binding?.team_name };
        reconcileIdentity = !!binding;
        save();
      }
    }
    activate(); render(); if (session.modal_open !== false) open();
    if (reconcileIdentity) await checkIdentity();
    if (session.confirmation_token && !session.operation_token) await refreshState(); else schedule();
  } catch (_) { if (own === generation) session = null; /* Keep stored tokens for a later reload. */ }
}
if (root) {
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => void restore(), { once: true }); else void restore();
  window.addEventListener('pageshow', event => { if (event.persisted) void refreshState(); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden && !['details', 'confirm'].includes(step)) void refreshState(); });
}
