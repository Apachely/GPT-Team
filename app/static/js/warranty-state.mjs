/** Display rules shared by the public redemption page and the administrator console. */
import { inviteEmailError } from './email-validation.mjs?v=3.7.1';

export function warrantyTimestamp(value) {
  if (!value) return NaN;
  const text = String(value);
  return Date.parse(/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(text) ? text.replace(' ', 'T') + '+08:00' : text);
}

export function warrantyDate(value) {
  const timestamp = warrantyTimestamp(value);
  if (!Number.isFinite(timestamp)) return '尚未确定';
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(timestamp) + '（北京时间）';
}

export function warrantyRemaining(value, now = Date.now()) {
  const milliseconds = warrantyTimestamp(value) - now;
  if (!Number.isFinite(milliseconds)) return '';
  if (milliseconds <= 0) return '已到期';
  const minutes = Math.ceil(milliseconds / 60000);
  return minutes >= 1440 ? `${Math.floor(minutes / 1440)} 天 ${Math.floor(minutes % 1440 / 60)} 小时` : minutes >= 60 ? `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟` : `${minutes} 分钟`;
}

/** @param {any} card */
export function warrantyTiming(card, now = Number.isFinite(warrantyTimestamp(card.server_now)) ? warrantyTimestamp(card.server_now) : Date.now()) {
  const closed = ['closing', 'destroyed', 'migration_required'].includes(card.warranty_state);
  const creation = card.warranty_start_mode === 'creation';
  const deadline = card.warranty_deadline;
  const waiting = !creation && !card.warranty_started_at && !deadline;
  const cutoff = waiting ? card.activation_deadline : deadline;
  const expired = Number.isFinite(warrantyTimestamp(cutoff)) && warrantyTimestamp(cutoff) <= now;
  const title = card.warranty_state === 'destroyed' ? '已销毁' : card.warranty_state === 'closing' ? '已失效，清退中' : card.warranty_state === 'migration_required' ? '规则待管理员核查' : expired ? '已到截止，停止兑换' : card.warranty_start_mode === 'fixed' ? '统一到期' : waiting ? '首次成功兑换后起算' : creation ? '创建即计时' : '首次成功兑换起算';
  const lines = waiting
    ? [`首次成功后使用 ${card.warranty_duration_hours} 小时`, `首次兑换截止：${warrantyDate(card.activation_deadline)}`]
    : [`开始：${warrantyDate(card.warranty_started_at)}`, `到期：${warrantyDate(deadline)}`, `剩余：${warrantyRemaining(deadline, now) || '等待服务器核对'}`];
  if (creation && !Number(card.used_redemptions)) lines.push('尚未兑换也持续计时，首次兑换不会重置期限。');
  if (card.warranty_start_mode === 'fixed') lines.splice(0, lines.length,
    `统一到期：${warrantyDate(deadline)}`, '兑换及换绑不延长截止时间，到期自动清理。');
  return { title, lines, waiting, disabled: closed || expired, cutoff };
}

export const bindingStatus = value => ({ active: '已绑定', joined: '已加入', invited: '邀请已发送，待接受', invite_missing: '官方已无该邀请，需重新发送', pending: '等待邀请', reserved: '名额已预占', replacing: '换绑中', releasing: '正在解除', removing: '清退中', review: '远端结果待核查', unknown: '远端结果待核查', released: '已解除本卡绑定', removed: '已解除本卡绑定', protected: '本卡已解除，其他授权保留', failed: '失败' })[value] || value || '待核对';
export const operationStatus = value => ({ queued: '排队中', pending: '等待执行', running: '执行中', processing: '执行中', removing: '正在移出旧账号', inviting: '正在邀请新账号', review: '远端结果待核查', unknown: '远端结果待核查', needs_review: '远端结果待核查', waiting_user: '需要你手动移出旧账号', partial_failed: '部分完成，未扣次数', partial_failure: '部分完成，未扣次数', succeeded: '绑定成功', completed: '绑定成功', failed: '本次未完成，未扣次数', cancelled: '已取消，未扣次数', closing: '卡密已失效，正在清退', destroyed: '已销毁' })[value] || value || '等待核对';
export const operationFinal = value => ['succeeded', 'completed', 'failed', 'partial_failed', 'partial_failure', 'cancelled', 'destroyed'].includes(value);
export const warrantyCanCancel = operation => operation?.can_cancel === true && operation.status === 'queued' && operation.kind !== 'close' && !!operation.operation_token;

/** @param {any} card */
export function warrantyView(card, now = Number.isFinite(warrantyTimestamp(card.server_now)) ? warrantyTimestamp(card.server_now) : Date.now()) {
  const bindings = (card.bindings || []).filter(item => !['released', 'removed', 'failed', 'cancelled', 'protected'].includes(item.status));
  const reserved = Number(card.reserved_redemptions) || 0;
  const used = Number(card.used_redemptions) || 0;
  const unlimited = card.max_redemptions === null;
  const remaining = unlimited ? null : Math.max(0, Number(card.max_redemptions || 0) - used - reserved);
  const bindingCount = Number(card.binding_count ?? bindings.length);
  const maximum = Number(card.max_bindings) || 0;
  const timing = warrantyTiming(card, now);
  const busy = card.busy === true || reserved > 0 || (!!card.active_operation && !operationFinal(card.active_operation.status));
  const disabledReason = timing.disabled ? timing.title : busy ? '已有操作处理中，请等待核对结果。' : !unlimited && remaining === 0 ? '兑换次数已用完，已有账号可使用至原到期时间。' : maximum < 1 ? '绑定规则不完整，请联系管理员。' : card.can_redeem === false ? '当前卡密不可继续兑换，请刷新状态或联系管理员。' : '';
  return { bindings, bindingCount, maximum, full: bindingCount >= maximum, remaining, reserved, used, unlimited, timing, busy, disabledReason,
    quotaText: (timing.disabled && card.warranty_state !== 'migration_required' ? '剩余额度已作废' : unlimited ? '次数不限' : `可用 ${remaining} 次`) + (reserved ? `，另有 ${reserved} 次处理中` : '') };
}

/** @param {any} card */
export function warrantySelection(card, email, oldBindingId, now = Date.now()) {
  const view = warrantyView(card, now);
  const normalized = String(email || '').trim().toLowerCase();
  if (view.disabledReason) return { error: view.disabledReason };
  const emailError = inviteEmailError(email);
  if (emailError) return { error: emailError };
  if (view.bindings.some(item => String(item.email).trim().toLowerCase() === normalized)) return { error: '该邮箱已绑定，无需重复兑换；不会扣次数。' };
  const old = view.full ? view.bindings.find(item => String(item.id) === String(oldBindingId)) : null;
  if (view.full && !old) return { error: '绑定名额已满，请明确选择要解除的旧账号。' };
  return { email: normalized, old_binding_id: old?.id ?? null };
}

/** @param {any} data */
export function warrantyConfirmationRows(data) {
  const subject = data.subject || {};
  const rows = [];
  if (subject.old_email) rows.push(['解除本卡绑定', subject.old_email]);
  rows.push(['加入账号', subject.email || subject.new_email || ''], ['席位', subject.seat_type === 'premium' ? '高级席位' : '标准席位']);
  if (subject.retained_emails?.length) rows.push(['保留账号', subject.retained_emails.join('、')]);
  if (subject.target_selection === 'auto_matching_warranty_pool') rows.push(['分配范围', `自动分配${subject.target_scope?.seat_type === 'premium' ? '高级' : '标准'}质保席位池中的可用 Team`]);
  if (subject.old_email) rows.push(['旧账号处理', subject.shared_old ? '仅解除本卡绑定；其他有效授权保留其 Team 成员身份。' : subject.remote_removal ? '移出 Team 或撤销邀请' : '解除本卡绑定，按核对后的实际授权处理']);
  if (subject.remaining_after !== undefined) rows.push(['成功后可用次数', subject.remaining_after === null ? '不限次数' : `${subject.remaining_after} 次`]);
  if (data.warranty || subject.warranty) {
    const timing = warrantyTiming(data.warranty || subject.warranty);
    rows.push(['计时规则', timing.title], ...timing.lines.map(line => ['时间', line]));
  }
  return rows;
}
