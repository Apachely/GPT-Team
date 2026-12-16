import { request, post, type Row } from './api'
import { number, select, inSection, type Field, type FormSpec } from './forms'
import { beijingInput, warrantyEditPayload } from './warranty.mjs'
import { warrantyDate } from '../../../app/static/js/warranty-state.mjs'

export function multiWarrantyFields(product = false): Field[] {
  return inSection('多账号使用规则', [
    { ...number('duration_value', '使用时长', 30, 1, 87600), required: true },
    select('duration_unit', '时长单位', { days: '天', hours: '小时' }, 'days'),
    { ...select('warranty_start_mode', '起算方式', { creation: product ? '采购开卡即计时' : '创建即计时', first_success: '首次成功兑换起算' }, 'first_success'), help: '生成后固定起算模式；新增和换绑不延长到期时间。' },
    ...(product ? [
      { ...number('activation_window_value', '采购后首次兑换期限', 30, 1, 87600), required: true, visible: (v: Row) => v.warranty_start_mode === 'first_success', help: '每张新卡从采购开卡时间计算首次兑换截止；到截止尚未兑换也自动销毁。' },
      { ...select('activation_window_unit', '首次兑换期限单位', { days: '天', hours: '小时' }, 'days'), visible: (v: Row) => v.warranty_start_mode === 'first_success' },
    ] : [{ key: 'activation_deadline', label: '首次兑换截止（北京时间）', type: 'datetime' as const, required: true, default: beijingInput(new Date(Date.now() + 30 * 86400000)), visible: (v: Row) => v.warranty_start_mode === 'first_success', help: '仅首次成功起算使用；到截止尚未兑换也自动销毁。' }]),
    select('redemption_limit_mode', '每张卡可兑换次数', { limited: '指定次数', unlimited: '不限次数' }, 'limited'),
    { ...number('max_redemptions', '最多成功兑换次数', 1, 1), required: true, visible: v => v.redemption_limit_mode === 'limited', help: '每次成功新增或换绑计 1 次；待接受邀请也计次，失败与重复提交不重复扣次。' },
    { ...number('max_bindings', '最多同时绑定账号', 1, 1, 1000), required: true, help: '达到上限时必须明确选择一个原绑定换出；不限次数不等于无限账号。' },
  ]).map(field => ({ ...field, visible: v => v.redemption_policy === 'multi_account'
    && !(product && v.expiry_mode === 'fixed' && ['duration_value', 'duration_unit', 'warranty_start_mode', 'activation_window_value', 'activation_window_unit'].includes(field.key))
    && (!field.visible || field.visible(v)) }))
}

export async function multiWarrantyEdit(row: Row): Promise<FormSpec> {
  const data = await request(`/admin/codes/${encodeURIComponent(row.code)}/warranty`)
  const card = data.warranty || data
  if (['closing', 'destroyed', 'migration_required'].includes(card.warranty_state)) throw new Error('此卡已失效或待核查，不能通过编辑恢复。')
  const hasDeadline = !!card.warranty_deadline
  const fields: Field[] = [
    select('redemption_limit_mode', '每张卡可兑换次数', { limited: '指定次数', unlimited: '不限次数' }),
    { ...number('max_redemptions', '最多成功兑换次数', 1, Math.max(1, Number(card.used_redemptions) + Number(card.reserved_redemptions))), required: true, visible: v => v.redemption_limit_mode === 'limited' },
    { ...number('max_bindings', '最多同时绑定账号', 1, Math.max(1, Number(card.binding_count)), 1000), required: true },
    ...(card.fixed_expires_at ? [] : hasDeadline ? [{ key: 'warranty_deadline', label: '整卡到期时间（北京时间）', type: 'datetime' as const, required: true, help: '仅明确延期；不重置原开始时间，已到期或正在清退的卡不可恢复。' }] : [
      { key: 'activation_deadline', label: '首次兑换截止（北京时间）', type: 'datetime' as const, required: true },
    ]),
  ]
  return { title: '编辑多账号质保码', fields, values: { ...card, redemption_limit_mode: card.max_redemptions === null ? 'unlimited' : 'limited',
    warranty_deadline: card.warranty_deadline ? beijingInput(new Date(card.warranty_deadline)) : '', activation_deadline: card.activation_deadline ? beijingInput(new Date(card.activation_deadline)) : '' },
    summary: () => card.fixed_expires_at ? `统一到期：${warrantyDate(card.fixed_expires_at)}。截止时间保持不变。` : `${card.warranty_start_mode === 'creation' ? '创建即计时' : '首次成功起算'}，使用 ${card.warranty_duration_hours} 小时；${hasDeadline ? '原到期' : '首次兑换截止'}：${warrantyDate(card.warranty_deadline || card.activation_deadline)}。修改保留已用次数与历史，不重置期限。`,
    submit: values => post(`/admin/codes/${encodeURIComponent(row.code)}/warranty/update`, warrantyEditPayload(values)) }
}
