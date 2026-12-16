/** Fill the generation form from a product without changing order allocation. */
export function codeGenerationValues(product) {
  const timedOnCreation = !product?.fixed_expires_at && product?.seat_allocation_mode === 'order';
  return {
    delivery_mode: product?.delivery_mode || 'invite',
    fixed_expires_at: product?.fixed_expires_at || null,
    seat_type: product?.seat_type || 'standard',
    expires_days: product?.first_redeem_days ?? product?.validity_days ?? 30,
    valid_hours_after_use: product?.valid_hours_after_redeem ?? 0,
    validity_start_mode: timedOnCreation ? 'generation' : 'redeem',
    timing_buffer_minutes: timedOnCreation ? product.delivery_delay_minutes || 0 : 0,
    has_warranty: !!product?.has_warranty,
    warranty_hours: product?.warranty_hours ?? (product?.warranty_days ? product.warranty_days * 24 : 720),
  };
}

export function validateCodeGeneration(values) {
  if (values.redemption_policy === 'multi_account') return;
  if (values.delivery_mode === 'json' && !values.product_id) throw new Error('请先选择 JSON 商品');
  if (values.validity_start_mode === 'generation' && !(Number(values.valid_hours_after_use) > 0)) throw new Error('创建后计时需填写有效时长');
}
