/** Issuing an invitation card and having a free redemption seat are different capabilities. */
export function productPurchaseView(product) {
  const reservation = product.sale_mode === 'reservation'
  const gated = product.delivery_mode === 'json' || product.seat_allocation_mode === 'order';
  const inventory = Math.max(0, Math.floor(Number(product.available_seats) || 0));
  const manual = product.product_type === 'manual'
  const supported = manual ? inventory > 0 : product.purchase_supported !== false && (!product.supply_mode || product.supply_mode === 'instant');
  let limit = supported ? manual ? Math.min(1000, inventory) : reservation ? 1000 : gated ? Math.min(1000, inventory) : 1000 : 0;
  const manualLimit = product.sellable_inventory_mode === 'manual';
  const sellable = Math.max(0, Math.floor(Number(product.sellable_inventory) || 0));
  if (manualLimit) limit = Math.min(limit, sellable);
  if (Number.isFinite(product.purchase_limit)) limit = Math.min(limit, Math.max(0, product.purchase_limit));
  const unit = product.delivery_mode === 'json' ? '个账号' : '席';
  return { gated, reservation, manual, limit, allowed: limit > 0,
    inventoryLabel: manualLimit ? `可售库存 ${sellable} 件` : reservation ? `排队预约 · 当前可用 ${inventory} ${unit}` : `${product.delivery_mode === 'json' ? '可交付账号' : gated ? '可锁定席位' : '当前可兑换席位'} ${inventory} ${unit}`,
    purchaseLabel: product.fixed_expires_at && !supported ? '已到期，停止销售' : manual ? '管理员人工发货' : manualLimit ? `单次可开 ${limit} 张` : reservation ? '可预约，按排队顺序发货' : gated ? `单次可开 ${limit} 张` : '单次最多开 1000 张',
    note: reservation ? '预约立即扣余额，不生成卡密；资源补货后自动发货。' : gated ? '下单按实际资源完成预留。' : '开卡不锁位；当前无空位也可开卡，实际兑换需有可用席位。' };
}
