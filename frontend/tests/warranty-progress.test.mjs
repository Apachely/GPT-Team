import test from 'node:test'
import assert from 'node:assert/strict'
import { warrantyProgress } from '../../app/static/js/warranty-progress.mjs'

test('unacknowledged submission does not claim an allocated seat or completed step', () => {
  const progress = warrantyProgress({ status: 'unknown', kind: 'replace', old_binding_id: 7 })
  assert.deepEqual(progress.rows.map(row => row.state), ['waiting', 'pending', 'pending', 'pending', 'pending'])
  assert.equal(progress.tone, 'waiting')
})

test('successful DELETE waiting for visibility keeps the old-account step pending', () => {
  const progress = warrantyProgress({ operation_id: 'fixture', kind: 'replace', team_id: 1, old_binding_id: 7,
    status: 'review', stage: 'awaiting_removal_visibility', old_released: false, invite_phase: 'none' })
  assert.deepEqual(progress.rows.map(row => row.state), ['done', 'done', 'waiting', 'pending', 'pending'])
  assert.equal(progress.title, '等待旧账号移除结果同步')
})

test('unknown invitation after old release never appears as completed', () => {
  const progress = warrantyProgress({ operation_id: 'fixture', kind: 'replace', team_id: 1, old_binding_id: 7,
    status: 'review', old_released: true, invite_phase: 'uncertain' })
  assert.deepEqual(progress.rows.map(row => row.state), ['done', 'done', 'done', 'waiting', 'pending'])
})

test('partial failure retains completed removal and stops the new invitation', () => {
  const progress = warrantyProgress({ operation_id: 'fixture', kind: 'replace', team_id: 1, old_binding_id: 7,
    status: 'failed', stage: 'failed_after_old_release', old_released: true, invite_phase: 'rejected' })
  assert.deepEqual(progress.rows.map(row => row.state), ['done', 'done', 'done', 'stopped', 'pending'])
})

test('server completion settles all applicable milestones; additions omit old removal', () => {
  const progress = warrantyProgress({ operation_id: 'fixture', kind: 'add', status: 'completed', invite_phase: 'accepted' })
  assert.equal(progress.rows.length, 4)
  assert.equal(progress.rows.every(row => row.state === 'done'), true)
  assert.equal(progress.tone, 'success')
  assert.equal('percent' in progress, false)
})

test('closure has cleanup milestones and never promises an invitation', () => {
  const progress = warrantyProgress({ operation_id: 'fixture', kind: 'close', status: 'review' })
  assert.deepEqual(progress.rows.map(row => row.id), ['queued', 'remove', 'complete'])
  assert.equal(progress.rows.some(row => row.id === 'invite'), false)
})
