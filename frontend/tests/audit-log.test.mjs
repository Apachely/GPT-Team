import test from 'node:test'
import assert from 'node:assert/strict'
import { auditLogPresentation, auditLogDetailItems } from '../src/core/auditLogPresentation.mjs'

test('anonymous inventory denial keeps its attempted action, target and request', () => {
  const record = { action_label: '读取代理席位库存', actor_display: '匿名请求 · 203.0.113.8',
    target_display: '代理可用席位库存', result: 'denied', result_label: '已拒绝',
    failure_reason: '未登录或登录会话已失效', reason_recorded: true, method: 'GET', path: '/agent/seat-inventory', http_status: 401 }
  const view = auditLogPresentation(record)
  assert.equal(view.actor, '匿名请求 · 203.0.113.8')
  assert.equal(view.request, 'GET /agent/seat-inventory')
  assert.match(view.summary, /读取代理席位库存.*代理可用席位库存.*未登录/)
  assert.ok(auditLogDetailItems(record).some(item => item.label === 'HTTP 状态' && item.value === '401'))
})

test('historical HTTP 400 without a saved reason never invents incorrect credentials', () => {
  const record = { action_label: '代理登录', result: 'failure', http_status: 400, reason_recorded: false,
    method: 'POST', path: '/agent/auth/login', failure_reason: '历史日志未记录具体原因（HTTP 400）' }
  const view = auditLogPresentation(record)
  assert.equal(view.reason, '历史日志未记录具体原因（HTTP 400）')
  assert.doesNotMatch(view.summary, /密码错误|凭据错误/)
  assert.ok(auditLogDetailItems(record).some(item => item.label === '原因记录'))
})

test('recorded reason is visible and success does not display an invented failure', () => {
  const failure = auditLogPresentation({ result: 'failure', failure_reason: '人机验证未通过', reason_recorded: true })
  assert.equal(failure.reason, '人机验证未通过')
  const success = auditLogPresentation({ result: 'success', action_label: '撤回成员邀请', message: '撤回成功', actor_name: '管理员' })
  assert.equal(success.failed, false)
  assert.equal(success.actor, '管理员')
  assert.equal(success.reason, '')
  assert.ok(!auditLogDetailItems({ result: 'success' }).some(item => item.label.includes('原因')))
})
