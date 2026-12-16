import test from 'node:test'
import assert from 'node:assert/strict'
import { accountPlan, credentialSummary, planLabel, planSource, accountLiveness } from '../src/core/accountDisplay.mjs'

test('unknown plans and missing RT are not guessed from seat grade', () => {
  assert.equal(planLabel(), '未知')
  assert.equal(accountPlan({ workspace_type: 'premium' }).type, null)
  assert.equal(credentialSummary({ access_token: true, session_token: true, refresh_token: false }), 'AT / ST')
  assert.equal(credentialSummary(), '暂无凭据')
})
test('live plan has priority and metadata provenance remains visible', () => {
  const plan = accountPlan({ account_plan: { type:'free',source:'token' } }, { plan_type:'business', plan_stale:false })
  assert.equal(planLabel(plan.type), 'Business')
  assert.equal(plan.source, 'upstream')
  assert.match(planSource({ type:'free',source:'token' }), /未实时确认/)
})

test('liveness never guesses that registered or imported accounts are alive', () => {
  assert.equal(accountLiveness({ kind: 'account', oauth_status: 'completed' }).label, '待核验')
  for (const kind of ['job', 'asset']) assert.equal(accountLiveness({ kind, liveness_status: 'alive' }).label, '—')
  assert.equal(accountLiveness({ kind: 'account', liveness_status: 'future_status' }).label, '检测失败')
})

test('account liveness distinguishes bans, credential expiry, and temporary probe failure', () => {
  const expected = { alive: ['正常', 'success'], banned: ['已封禁', 'danger'], invalid_credentials: ['凭据失效', 'warning'], unknown: ['检测失败', 'warning'], unchecked: ['待核验', 'info'] }
  for (const [liveness_status, [label, tone]] of Object.entries(expected)) {
    const value = accountLiveness({ kind: 'account', liveness_status, liveness_checked_at: '2026-09-09T02:34:56Z', liveness_message: '脱敏原因' })
    assert.equal(value.label, label)
    assert.equal(value.tone, tone)
    assert.equal(value.checked, '09-09 10:34')
    assert.match(value.hint, /2026-09-09 10:34:56；脱敏原因/)
  }
})
