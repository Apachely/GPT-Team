import test from 'node:test'
import assert from 'node:assert/strict'
import { legacySettingsDestination } from '../src/core/legacyNavigation.mjs'

test('old settings fragments retain their meaning in the new console', () => {
  assert.equal(legacySettingsDestination('/settings', '#settings-password').query.tab, 'password')
  assert.equal(legacySettingsDestination('/settings', '#settings-webhook').query.tab, 'mail')
  assert.equal(legacySettingsDestination('/settings', '#settings-runtime').path, '/accounts')
  assert.equal(legacySettingsDestination('/settings', '#settings-delivery-mode').query.tab, 'general')
  assert.equal(legacySettingsDestination('/orders', '#settings-password'), null)
  assert.equal(legacySettingsDestination('/settings', '#__proto__'), null)
  assert.equal(legacySettingsDestination('/settings', '#unknown'), null)
})
