export function beijingInput(date) {
  const parts = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }).format(date);
  return parts.replace(' ', 'T');
}

export function warrantyGenerationPayload(values) {
  const result = { ...values };
  delete result.redemption_limit_mode; delete result.duration_value; delete result.duration_unit;
  if (values.redemption_policy !== 'multi_account') return result;
  const hours = Number(values.duration_value) * (values.duration_unit === 'days' ? 24 : 1);
  if (!Number.isSafeInteger(hours) || hours < 1 || hours > 87600) throw new Error('使用时长需为 1 至 87600 小时（最多 3650 天）。');
  const count = values.redemption_limit_mode === 'unlimited' ? null : Number(values.max_redemptions);
  if (count !== null && (!Number.isSafeInteger(count) || count < 1)) throw new Error('请明确选择不限次数或填写大于 0 的可兑换次数。');
  if (!Number.isSafeInteger(Number(values.max_bindings)) || Number(values.max_bindings) < 1 || Number(values.max_bindings) > 1000) throw new Error('最多同时绑定账号需为 1 至 1000。');
  if (values.warranty_start_mode === 'first_success' && !values.activation_deadline) throw new Error('首次成功起算的卡需要填写首次兑换截止。');
  Object.assign(result, { redemption_policy: 'multi_account', delivery_mode: 'invite', max_redemptions: count, max_bindings: Number(values.max_bindings), warranty_duration_hours: hours });
  delete result.product_id;
  for (const key of ['has_warranty', 'warranty_hours', 'valid_hours_after_use', 'validity_start_mode', 'timing_buffer_minutes', 'expires_days']) delete result[key];
  if (values.warranty_start_mode === 'creation') delete result.activation_deadline;
  return result;
}

export function warrantyGenerationSummary(values) {
  if (values.redemption_policy !== 'multi_account') return '';
  const duration = `${values.duration_value || '—'} ${values.duration_unit === 'days' ? '天' : '小时'}`;
  const count = values.redemption_limit_mode === 'unlimited' ? '不限次数' : `最多成功兑换 ${values.max_redemptions || '—'} 次`;
  const timing = values.warranty_start_mode === 'creation' ? `创建即计时 ${duration}，尚未兑换也持续计时` : `首次成功兑换起算 ${duration}`;
  const warning = values.redemption_limit_mode !== 'unlimited' && Number(values.max_redemptions) < Number(values.max_bindings) ? '；可兑换次数少于绑定上限，可能无法填满名额' : '';
  return `${values.seat_type === 'premium' ? '高级' : '标准'}席位 · ${timing} · ${count} · 同时绑定最多 ${values.max_bindings || '—'} 个账号 · 新增/换绑不续期，到期自动销毁${warning}`;
}

export function warrantyEditPayload(values) {
  const count = values.redemption_limit_mode === 'unlimited' ? null : Number(values.max_redemptions);
  if (count !== null && (!Number.isSafeInteger(count) || count < 1)) throw new Error('请填写有效的兑换次数。');
  const result = { max_redemptions: count, max_bindings: Number(values.max_bindings) };
  if (values.warranty_deadline) result.warranty_deadline = values.warranty_deadline;
  if (values.activation_deadline) result.activation_deadline = values.activation_deadline;
  if (values.warranty_duration_hours !== undefined) result.warranty_duration_hours = Number(values.warranty_duration_hours);
  return result;
}

export function warrantyReviewTargets(card) {
  const targets = [];
  for (const operation of card.operations || []) {
    if (!['review', 'queued'].includes(operation.status)) continue;
    if (['sending', 'uncertain'].includes(operation.invite_phase)) targets.push({ operation_id: operation.operation_id, target: 'invite', email: operation.email, team_id: operation.team_id });
    for (const binding of card.cleanup_items || []) {
      if (binding.operation_id !== operation.operation_id || !['sending', 'uncertain'].includes(binding.remove_phase || binding.phase)) continue;
      targets.push({ operation_id: operation.operation_id, target: 'remove', binding_id: binding.binding_id || binding.id, email: binding.email, team_id: binding.team_id, team_name: binding.team_name });
    }
  }
  return targets;
}
