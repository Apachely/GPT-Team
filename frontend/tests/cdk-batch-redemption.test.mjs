import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { parseCdkInput, redeemCdkBatch, maskCdkCode } from '../../app/static/js/cdk-redemption.mjs'

const failure = (status, message = '卡密无效') => Object.assign(new Error(message), { status })
test('batch input trims and deduplicates exactly without changing external card case', () => {
  assert.deepEqual(parseCdkInput(' AbCd \r\nAbCd\n abcd\n\n'), { codes: ['AbCd', 'abcd'], duplicates: 1 })
  assert.throws(() => parseCdkInput(' \n '), /请输入/)
  assert.throws(() => parseCdkInput(Array.from({ length: 21 }, (_, i) => `code-${i}`).join('\n')), /最多.*20/)
  assert.throws(() => parseCdkInput('x'.repeat(65537)), /过长/)
  assert.equal(parseCdkInput(Array.from({ length: 50 }, () => 'same-code').join('\n')).codes.length, 1)
})

test('sequential partial redemption retains only failed codes, not succeeded products pending delivery', async () => {
  const calls = [], progress = []
  let pending = 0
  const result = await redeemCdkBatch(['recharge-secret', 'bad-secret', 'product-secret'], async code => {
    calls.push(code)
    assert.equal(++pending, 1)
    await new Promise(resolve => setImmediate(resolve))
    pending--
    if (code === 'bad-secret') throw failure(404)
    return { success: true, purpose: code === 'product-secret' ? 'product' : 'balance', fulfillment_status: 'queued' }
  }, item => progress.push(item.status))
  assert.deepEqual(calls, ['recharge-secret', 'bad-secret', 'product-secret'])
  assert.deepEqual(progress, ['success', 'failed', 'success'])
  assert.deepEqual(result.retryCodes, ['bad-secret'])
  assert.equal(result.results[2].data.fulfillment_status, 'queued')
  assert.equal(JSON.stringify(result.results).includes('product-secret'), false)
})

for (const status of [401, 403, 429, 500, 503, 0]) test(`batch stops on ${status} and leaves later codes untouched`, async () => {
  let calls = 0
  const outcome = await redeemCdkBatch(['first-secret', 'blocked-secret', 'untouched-secret'], async () => {
    if (++calls === 2) throw failure(status)
    return { success: true, amount_minor: 500 }
  })
  assert.equal(calls, 2)
  assert.deepEqual(outcome.retryCodes, ['blocked-secret', 'untouched-secret'])
  assert.equal(outcome.results[2].status, 'unprocessed')
  assert.equal(outcome.results[1].status, status >= 500 || !status ? 'uncertain' : 'failed')
})

test('unknown success responses stop the batch without claiming an account credit', async () => {
  let calls = 0
  const result = await redeemCdkBatch(['first', 'second'], async () => { calls++; return { success: false } })
  assert.equal(calls, 1)
  assert.equal(result.results[0].status, 'uncertain')
  assert.deepEqual(result.retryCodes, ['first', 'second'])
})

test('navigation stops before the next mutation and response errors cannot echo secrets', async () => {
  let active = true
  const result = await redeemCdkBatch(['SECRET-SENSITIVE-123', 'SECOND-SENSITIVE-456'], async () => {
    active = false
    throw failure(400, 'SECRET-SENSITIVE-123 and SECOND-SENSITIVE-456 unavailable')
  }, () => {}, () => active)
  assert.equal(result.results[1].status, 'unprocessed')
  assert.equal(JSON.stringify(result.results).includes('SECRET-SENSITIVE-123'), false)
  assert.equal(JSON.stringify(result.results).includes('SECOND-SENSITIVE-456'), false)
  assert.equal(maskCdkCode('tiny'), '••••••')
})

test('both customer interfaces use one redemption entry with batch controls', () => {
  const recharge = readFileSync(new URL('../../app/templates/agent/recharge.html', import.meta.url), 'utf8')
  const ledger = readFileSync(new URL('../../app/templates/agent/ledger.html', import.meta.url), 'utf8')
  const shared = readFileSync(new URL('../../app/templates/agent/_cdk_redeem.html', import.meta.url), 'utf8')
  const resources = readFileSync(new URL('../src/core/agentResources.ts', import.meta.url), 'utf8')
  assert.equal((recharge.match(/_cdk_redeem.html/g) || []).length, 1)
  assert.equal(recharge.includes('/agent/recharge/cards'), false)
  assert.equal(ledger.includes('/agent/recharge/cards'), false)
  assert.equal((ledger.match(/_cdk_redeem.html/g) || []).length, 1)
  assert.equal(resources.includes('/agent/recharge/cards'), false)
  assert.equal((shared.match(/<form /g) || []).length, 1)
  assert.match(shared, /data-cdk-mode="batch"/)
  assert.match(shared, /autocomplete="off"/)
})

test('an already-redeemed card returns its receipt instead of claiming a new credit', async () => {
  const result = await redeemCdkBatch(['used-card'], async () => ({
    success: true, purpose: 'balance', idempotent: true, amount_minor: 500,
  }))
  assert.equal(result.results[0].status, 'success')
  assert.equal(result.results[0].message, '已兑换，已返回原记录')
  assert.deepEqual(result.retryCodes, [])
})
