import test from 'node:test'
import assert from 'node:assert/strict'
import { mailboxRegistrationTone, stateTone } from '../src/core/format.mjs'

test('mailbox registration colors cover every current backend projection', () => {
  const expected = {
    not_started: 'info', queued: 'primary', processing: 'primary', completed: 'success',
    sms_pending: 'warning', retryable_failed: 'danger', permanent_failed: 'danger', failed: 'danger',
    manual_required: 'warning', paused: 'warning', quarantined: 'danger', cancelled: 'info',
    unknown: 'warning', account_exists: 'info', account_pending: 'warning', account_authorized: 'success',
    account_authorizing: 'primary', asset_exists: 'info', executor_missing: 'warning',
  }
  for (const [state, tone] of Object.entries(expected)) assert.equal(mailboxRegistrationTone(state), tone, state)
})

test('unrecognized mailbox states stay neutral instead of implying success', () => {
  for (const state of [undefined, null, '', 'future_state', 'toString', 'constructor']) {
    assert.equal(mailboxRegistrationTone(state), 'info')
  }
})

test('mailbox palette does not change shared business status colors', () => {
  assert.equal(stateTone('processing'), 'warning')
  assert.equal(stateTone('retryable_failed'), 'warning')
  assert.equal(mailboxRegistrationTone('processing'), 'primary')
  assert.equal(mailboxRegistrationTone('retryable_failed'), 'danger')
})
