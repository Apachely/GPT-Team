import { productWarrantyRows } from './productWarranty.mjs'
import { productPurchaseView } from './productPurchase.mjs'

export function purchaseReviewRows(product) {
  const warranty = productWarrantyRows(product)
  const details = warranty.length ? warranty : [
    ['有效期', product.valid_duration_label || '以订单约定为准'],
    ['质保', product.warranty_label || '无质保'],
    ['计时规则', product.timing_label || '以订单约定为准'],
    ['卡密发放', product.supply_label || (product.product_type === 'manual' ? '管理员人工交付' : '以订单约定为准')],
    ['库存占用', product.seat_allocation_label || '以订单约定为准'],
  ]
  return [['商品', product.name], ...(product.description ? [['商品说明', product.description]] : []),
    ...details, ['采购说明', productPurchaseView(product).note]]
}

export function requirePurchaseReview(values) {
  if (values.review_accepted !== true) throw new Error('请先阅读并勾选确认商品交付与使用规则')
}
