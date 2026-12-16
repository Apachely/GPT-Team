import test from 'node:test'
import assert from 'node:assert/strict'
import { productPurchaseView } from '../src/core/productPurchase.mjs'

test('invite redemption cards can be issued at zero live seats while the zero remains visible', () => {
  const view = productPurchaseView({ delivery_mode: 'invite', seat_allocation_mode: 'redeem', available_seats: 0 })
  assert.equal(view.allowed, true); assert.equal(view.limit, 1000); assert.equal(view.gated, false)
  assert.match(view.inventoryLabel, /当前可兑换席位 0/); assert.match(view.note, /实际兑换需有可用席位/)
})
test('order reservations and JSON delivery retain physical-stock purchase limits', () => {
  for (const product of [{delivery_mode:'invite',seat_allocation_mode:'order'}, {delivery_mode:'json',seat_allocation_mode:'redeem'}]) {
    assert.equal(productPurchaseView({...product,available_seats:0}).allowed, false)
    assert.equal(productPurchaseView({...product,available_seats:3}).limit, 3)
    assert.equal(productPurchaseView({...product,available_seats:5000}).limit, 1000)
  }
})
test('stock supply remains unsupported independently of the invitation mode', () => {
  assert.equal(productPurchaseView({delivery_mode:'invite',seat_allocation_mode:'redeem',supply_mode:'stock',available_seats:12}).allowed, false)
})
