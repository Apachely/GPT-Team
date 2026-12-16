import test from 'node:test'
import assert from 'node:assert/strict'
import { canJoinAccount, joinAccountHint, batchDefaults, batchUsesSms, batchPayload } from '../src/core/workbench.mjs'

test('display-only advanced controls never reach the batch API', () => {
  for (const advanced of [false,true]) {
    const payload=batchPayload({quantity:2,_advanced:advanced,_group:'task',mode:'serial',sms_platform:'disabled'}, {sms_platform:'disabled'})
    assert.equal('_advanced' in payload,false)
    assert.equal('_group' in payload,false)
    assert.equal(payload.quantity,2)
  }
})

test('completed stock and non-account rows cannot join again', () => {
  const row = {kind:'account',oauth_status:'completed',join_status:'none'}
  assert.equal(canJoinAccount(row), true)
  for (const change of [{asset_id:1},{kind:'job'},{join_status:'switched'},{oauth_status:'pending'}]) assert.equal(canJoinAccount({...row,...change}), false)
})

test('banned and invalid accounts cannot invite, unverified accounts can request preflight', () => {
  const row = { kind: 'account', oauth_status: 'completed', join_status: 'none' }
  for (const liveness_status of ['banned', 'invalid_credentials']) assert.equal(canJoinAccount({ ...row, liveness_status }), false)
  for (const liveness_status of ['alive', 'unchecked', 'unknown', undefined]) {
    assert.equal(canJoinAccount({ ...row, liveness_status }), true)
    assert.match(joinAccountHint({ ...row, liveness_status }), /自动核验/)
  }
  assert.match(joinAccountHint({ ...row, liveness_status: 'banned' }), /重新测活/)
  assert.match(joinAccountHint({ ...row, liveness_status: 'invalid_credentials' }), /补授权/)
})
test('inactive SMS does not submit artificial zero prices or budgets', () => {
  const config={sms_platform:'disabled',sms_max_price:0,sms_budget:0,concurrency:1}
  const values=batchDefaults(config)
  assert.equal(values.sms_max_price,0.1)
  assert.equal(batchUsesSms(values,config),false)
  assert.equal('sms_budget' in batchPayload(values,config),false)
})
test('batch mode has an explicit independent concurrency cap', () => {
  const config={sms_platform:'smsbower'}
  assert.equal(batchPayload({mode:'serial',concurrency:8,sms_platform:'inherit'},config).concurrency,1)
  assert.equal(batchPayload({mode:'parallel',concurrency:3,sms_platform:'inherit'},config).concurrency,3)
})
