import { warrantyView, warrantyDate, warrantyTimestamp } from '../../../app/static/js/warranty-state.mjs';
import { beijingInput } from './warranty.mjs';

const multiKeys = ['max_redemptions', 'max_bindings', 'warranty_start_mode', 'warranty_duration_hours', 'activation_window_hours'];
const transientKeys = ['duration_value', 'duration_unit', 'redemption_limit_mode', 'activation_window_value', 'activation_window_unit', 'manual_delivery_type'];
const teamOnlyKeys = ['redemption_policy', 'delivery_mode', 'sale_mode', 'fulfillment_mode', 'fulfillment_trigger', 'delivery_type', 'seat_type', 'supply_mode', 'seat_allocation_mode', 'delivery_delay_minutes', 'valid_hours_after_redeem', 'redeem_deadline_days', 'has_warranty', 'warranty_hours', 'inventory_min', 'inventory_target', 'inventory_max', ...multiKeys, ...transientKeys.filter(key => key !== 'manual_delivery_type')];
const duration = hours => Number(hours) > 0 && Number(hours) % 24 === 0 ? `${Number(hours) / 24} 天（${hours} 小时）` : `${hours || '—'} 小时`;

export const isManualProduct = values => values.product_type === 'manual';
export const productFieldVisible = (key, values) => key === 'manual_delivery_type' ? isManualProduct(values) : !isManualProduct(values) || ![...teamOnlyKeys, 'expiry_mode', 'fixed_expires_at'].includes(key);
export const manualDeliveryLabel = values => (values.manual_delivery_type || values.delivery_type) === 'manual_file' ? '文件引用' : '文本内容';
export const manualProductSummary = values => `交付${manualDeliveryLabel(values)}；在「库存管理」录入库存，下单后预留对应数量，由管理员在订单详情发货。`;

export function productWarrantyValues(item = {}) {
  const hours = Number(item.warranty_duration_hours) || 720;
  const window = Number(item.activation_window_hours) || 720;
  return { ...item, redemption_policy: item.redemption_policy || 'standard',
    expiry_mode: item.fixed_expires_at ? 'fixed' : 'duration',
    fixed_expires_at: item.fixed_expires_at ? beijingInput(new Date(warrantyTimestamp(item.fixed_expires_at))) : '',
    ...(item.fixed_expires_at ? { valid_hours_after_redeem: 720, warranty_hours: 720 } : {}),
    manual_delivery_type: item.delivery_type === 'manual_file' ? 'manual_file' : 'manual_text',
    standard_price_yuan: Number(item.standard_price || 0) / 100,
    redeem_deadline_days: item.first_redeem_days || item.validity_days || 30,
    duration_value: hours % 24 === 0 ? hours / 24 : hours, duration_unit: hours % 24 === 0 ? 'days' : 'hours',
    activation_window_value: window % 24 === 0 ? window / 24 : window, activation_window_unit: window % 24 === 0 ? 'days' : 'hours',
    redemption_limit_mode: item.max_redemptions === null ? 'unlimited' : 'limited',
    max_redemptions: item.max_redemptions ?? 1, max_bindings: item.max_bindings ?? 1,
    warranty_start_mode: item.warranty_start_mode && item.warranty_start_mode !== 'fixed' ? item.warranty_start_mode : 'first_success',
  };
}

export function productWarrantyPayload(values) {
  const result = { ...values };
  for (const key of transientKeys) delete result[key];
  if (isManualProduct(values)) {
    delete result.expiry_mode; delete result.fixed_expires_at;
    for (const key of teamOnlyKeys) delete result[key];
    const deliveryType = values.manual_delivery_type || values.delivery_type || 'manual_text';
    if (!['manual_text', 'manual_file'].includes(deliveryType)) throw new Error('手动商品请选择文本内容或文件引用。');
    return { ...result, redemption_policy: 'standard', sale_mode: 'instant', fulfillment_mode: 'manual', fulfillment_trigger: 'admin_release', delivery_type: deliveryType };
  }
  const fixed = values.expiry_mode === 'fixed';
  result.fixed_expires_at = fixed ? values.fixed_expires_at : null;
  if (fixed) {
    if (!Number.isFinite(warrantyTimestamp(values.fixed_expires_at))) throw new Error('请设置统一到期时间（北京时间）。');
    for (const key of ['valid_hours_after_redeem', 'redeem_deadline_days', 'warranty_hours', 'validity_days', 'first_redeem_days']) delete result[key];
    result.delivery_delay_minutes = 0;
  }
  if (values.redemption_policy !== 'multi_account') {
    for (const key of multiKeys) delete result[key];
    return { ...result, redemption_policy: 'standard' };
  }
  const hours = Number(values.duration_value) * (values.duration_unit === 'days' ? 24 : 1);
  const window = Number(values.activation_window_value) * (values.activation_window_unit === 'days' ? 24 : 1);
  const count = values.redemption_limit_mode === 'unlimited' ? null : Number(values.max_redemptions);
  if (!fixed && (!Number.isSafeInteger(hours) || hours < 1 || hours > 87600)) throw new Error('使用时长需为 1 至 87600 小时（最多 3650 天）。');
  if (count !== null && (!Number.isSafeInteger(count) || count < 1)) throw new Error('请明确选择不限次数或填写大于 0 的可兑换次数。');
  if (!Number.isSafeInteger(Number(values.max_bindings)) || Number(values.max_bindings) < 1 || Number(values.max_bindings) > 1000) throw new Error('最多同时绑定账号需为 1 至 1000。');
  if (!fixed && !['creation', 'first_success'].includes(values.warranty_start_mode)) throw new Error('请选择有效的起算方式。');
  const allocation = values.seat_allocation_mode || 'redeem';
  if (!['redeem', 'order'].includes(allocation)) throw new Error('请选择有效的席位分配方式。');
  if (allocation === 'order' && ((!fixed && values.warranty_start_mode !== 'creation') || Number(values.max_bindings) !== 1 || (!fixed && Number(values.delivery_delay_minutes || 0) !== 0))) throw new Error('下单锁位质保卡须开卡立即计时、同时绑定 1 个账号，计时缓冲为 0。');
  if (!fixed && values.warranty_start_mode === 'first_success' && (!Number.isSafeInteger(window) || window < 1 || window > 87600)) throw new Error('首次兑换期限需为 1 至 87600 小时。');
  for (const key of ['valid_hours_after_redeem', 'redeem_deadline_days', 'has_warranty', 'warranty_hours', 'delivery_delay_minutes', 'inventory_min', 'inventory_target', 'inventory_max']) delete result[key];
  return { ...result, delivery_mode: 'invite', supply_mode: 'instant', seat_allocation_mode: allocation, delivery_delay_minutes: 0, max_redemptions: count,
    max_bindings: Number(values.max_bindings), warranty_start_mode: fixed ? 'fixed' : values.warranty_start_mode,
    warranty_duration_hours: fixed ? null : hours, activation_window_hours: !fixed && values.warranty_start_mode === 'first_success' ? window : null };
}

export function productWarrantyRows(product) {
  if (isManualProduct(product)) return [];
  if (product.redemption_policy !== 'multi_account') return [];
  return [
    ['卡密发放', '每采购 1 件发放 1 张卡密'],
    ['成功兑换', product.max_redemptions === null ? '每卡不限次数' : `每卡最多 ${product.max_redemptions || '—'} 次（含首次及换绑）`],
    ['账号上限', `每卡同时最多 ${product.max_bindings || '—'} 个账号`],
    ['席位分配', product.seat_allocation_mode === 'order' ? '下单即锁定具体席位资源，每卡占用 1 个绑定名额' : '兑换成功时占用席位，开卡不锁位'],
    [product.fixed_expires_at ? '统一到期' : '开始计时', product.fixed_expires_at ? warrantyDate(product.fixed_expires_at) : product.warranty_start_mode === 'creation' ? `采购开卡即计时 ${duration(product.warranty_duration_hours)}，未兑换也计时` : `首次成功兑换起算 ${duration(product.warranty_duration_hours)}`],
    ['首次兑换', product.fixed_expires_at || product.warranty_start_mode === 'creation' ? '须在整卡到期前兑换' : `采购开卡后 ${duration(product.activation_window_hours)} 内首次兑换`],
    ['换绑规则', '新增和换绑不延长到期时间；次数用完，已有账号可用至到期'],
    ['到期处理', '整卡到期或首次兑换超期后失效并自动清退'],
  ];
}

export function productWarrantySummary(product, quantity) {
  const rows = productWarrantyRows(product);
  if (!rows.length) return '';
  const issued = quantity === undefined ? rows[0][1] : `采购 ${quantity} 件，发放 ${quantity} 张卡密；每件 1 张`;
  return [issued, ...rows.slice(1).map(row => row[1])].join('；') + '。';
}

export function productWarrantyFormSummary(values, editing = false) {
  if (isManualProduct(values)) return `${manualProductSummary(values)}${editing ? '修改仅用于后续新订单，已有订单保留原交付记录。' : ''}`;
  // Keep the legacy wording as part of the explanation so operators understand
  // that editing a product never rewrites cards that were already issued.
  const note = editing ? '仅新卡生效，历史卡密保留原规则；修改商品仅影响以后新发放的卡密，已有卡密与历史订单保留原规则。' : '';
  if (values.expiry_mode === 'fixed') return `统一到期：${warrantyDate(values.fixed_expires_at)}。所有新卡使用相同截止时间，未兑换也到期，兑换及换绑不续期，到期自动清理。${note}`;
  if (values.redemption_policy !== 'multi_account') return note;
  const summary = productWarrantyCompact({ ...values,
    max_redemptions: values.redemption_limit_mode === 'unlimited' ? null : values.max_redemptions,
    warranty_duration_hours: Number(values.duration_value) * (values.duration_unit === 'days' ? 24 : 1),
    activation_window_hours: Number(values.activation_window_value) * (values.activation_window_unit === 'days' ? 24 : 1),
  });
  return `${summary}。${note}`;
}

export function productWarrantyCompact(product) {
  if (product.fixed_expires_at) return `统一到期 ${warrantyDate(product.fixed_expires_at)} · 到期自动清理`;
  if (product.redemption_policy !== 'multi_account') return `${product.valid_hours_after_redeem || '—'} 小时 · ${product.has_warranty ? `原邮箱售后 ${product.warranty_hours || '—'} 小时` : '无质保'}`;
  return `${product.warranty_duration_hours || '—'} 小时 · ${product.max_redemptions === null ? '不限次' : `${product.max_redemptions || '—'} 次`} · ${product.max_bindings || '—'} 个账号 · ${product.warranty_start_mode === 'creation' ? '开卡计时' : '首次兑换计时'}`;
}

export function productCardView(row) {
  const card = { ...row, ...(row.warranty || {}) };
  if (card.redemption_policy !== 'multi_account') return { ...row, policy_label: '普通 / 原邮箱售后卡', quota_label: card.redemption_summary || '待核查', bindings_label: card.binding_summary || '待核查', activation_label: card.expires_at ? warrantyDate(card.expires_at) : '—' };
  const view = warrantyView(card);
  return { ...row, policy_label: '多账号质保码', quota_label: `已成功 ${view.used} 次 · ${view.quotaText} · ${view.unlimited ? '总次数不限' : `总上限 ${card.max_redemptions} 次`}`,
    bindings_label: `${view.bindingCount} / ${view.maximum} 个账号`, timer_label: card.warranty_start_mode === 'fixed' ? view.timing.title : `${view.timing.title} · ${duration(card.warranty_duration_hours)}`,
    release_at: card.warranty_deadline, activation_label: card.warranty_start_mode === 'fixed' ? '统一到期前兑换' : card.warranty_start_mode === 'creation' ? '采购开卡即计时' : card.warranty_started_at || card.warranty_deadline || Number(card.used_redemptions) > 0 ? '已完成首次兑换' : card.activation_deadline ? warrantyDate(card.activation_deadline) : '—',
    warranty_deadline_label: card.warranty_deadline ? warrantyDate(card.warranty_deadline) : '首次成功兑换后确定',
  };
}
