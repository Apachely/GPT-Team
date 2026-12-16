import test from 'node:test'
import assert from 'node:assert/strict'
import { offerKey, recommendedOffers, runtimeOffers } from '../src/core/smsOffers.mjs'
import { batchDefaults, batchPayload } from '../src/core/workbench.mjs'

test('recommendations respect available rows, stock and independent countries', () => {
  const rows = [{country:'52',provider_id:'12',price:.12,stock:100,tier:'gold'}, {country:'52',provider_id:'13',price:.13,stock:100,tier:'gold'}, {country:'31',provider_id:'14',price:.01,stock:1}, {country:'3',price:.2,stock:100}, {country:'4',price:.3,stock:100}, {country:'5',price:0,stock:100}]
  assert.deepEqual(recommendedOffers(rows).map(r=>r.country), ['52','3','4'])
  assert.equal(rows[0].tier, 'gold')
})
test('selected quote identity and caps are retained without server-only fields', () => {
  const row={country:'52',provider_id:'12',price:.12,stock:100,tier:'gold'}
  assert.notEqual(offerKey(row),offerKey({...row,provider_id:'13'}))
  assert.deepEqual(runtimeOffers([row]),[{country:'52',provider_id:'12',max_price:.12}])
})
test('zero platform budget is omitted so the server can derive each batch cap', () => {
  const cfg={sms_platform:'smsbower',sms_budget:0,sms_max_price:.12}
  const values=batchDefaults(cfg)
  assert.equal(values.sms_budget,undefined)
  assert.equal('sms_budget' in batchPayload(values,cfg),false)
})
