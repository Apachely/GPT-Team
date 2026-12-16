import test from 'node:test'
import assert from 'node:assert/strict'
import { authorizationTone, phoneVerificationTone, workspaceJoinTone } from '../src/core/accountDisplay.mjs'
import { reconcileSelection, selectionKey } from '../src/core/tableSelection.mjs'

test('authorization colors distinguish saved, active, pending and failed states', () => {
  for (const [state, tone] of Object.entries({ completed:'success', running:'primary', pending:'warning', unverified:'warning', failed:'danger' })) {
    assert.equal(authorizationTone(state), tone)
  }
  assert.equal(authorizationTone(undefined), 'info')
  assert.equal(authorizationTone('from_asset'), 'info')
})

test('phone colors never present an unneeded check as a passed check', () => {
  for (const [state, tone] of Object.entries({ done:'success', submitted:'primary', pending:'warning', failed:'danger', none:'info', not_required:'info' })) {
    assert.equal(phoneVerificationTone(state), tone)
  }
})

test('workspace join colors cover the current backend states', () => {
  for (const [state, tone] of Object.entries({ none:'info', joining:'primary', pending_confirmation:'warning', joined:'success', switched:'success', failed:'danger' })) {
    assert.equal(workspaceJoinTone(state), tone)
  }
  assert.equal(workspaceJoinTone(undefined), 'info')
})

test('selection survives replacement and sorting using current row objects', () => {
  const previous = [{id:1,oauth_status:'pending'},{id:2,oauth_status:'pending'}]
  const rows = [{id:2,oauth_status:'completed'},{id:1,oauth_status:'running'}]
  const result = reconcileSelection(rows, previous)
  assert.equal(result[0], rows[1])
  assert.equal(result[1], rows[0])
  assert.equal(result[1].oauth_status, 'completed')
  assert.equal(previous[1].oauth_status, 'pending')
})

test('selection drops removed rows without selecting new arrivals', () => {
  assert.deepEqual(reconcileSelection([{id:2},{id:3}],[{id:1},{id:2}]),[{id:2}])
  assert.deepEqual(reconcileSelection([{id:1},{id:2}],[]),[])
  assert.deepEqual(reconcileSelection([],[{id:1}]),[])
})

test('selection handles zero, compound identities, missing IDs and duplicates', () => {
  const rows=[{id:0},{id:1},{id:'job:1'}]
  assert.deepEqual(reconcileSelection(rows,[{id:'1'},{id:1},{id:'job:1'},{id:0},{}]),[rows[1],rows[2],rows[0]])
  assert.equal(selectionKey({id:0}),'0')
  assert.equal(selectionKey({}),null)
  assert.equal(selectionKey({id:''}),null)
})

test('custom selection keys use fresh records as well', () => {
  const current={key:'item-A',value:2}
  assert.equal(reconcileSelection([current],[{key:'item-A',value:1}],'key')[0],current)
})
