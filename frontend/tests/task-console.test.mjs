import test from 'node:test'
import assert from 'node:assert/strict'
import { consoleDisplayRows, durationLabel, nearLogBottom, terminalRows } from '../src/core/taskConsole.mjs'

test('elapsed time uses explicit timezones, freezes after completion and never becomes negative', () => {
  const start='2026-09-07T13:36:05+08:00'
  assert.equal(durationLabel(start,null,Date.parse('2026-09-07T05:37:10Z')),'01:05')
  assert.equal(durationLabel(start,'2026-09-07T13:37:05+08:00',Date.parse('2026-09-08T00:00:00Z')),'01:00')
  assert.equal(durationLabel(start,'2026-09-07T13:35:00+08:00'),'00:00')
  assert.equal(durationLabel(null,null),'--:--')
  assert.equal(durationLabel(start,'invalid'),'--:--')
})
test('log follow detects deliberate scrolling away from the bottom', () => {
  assert.equal(nearLogBottom(600,400,1000),true)
  assert.equal(nearLogBottom(560,400,1000),false)
  assert.equal(nearLogBottom(0,400,100),true)
})
test('structured rows keep stable IDs, severity and literal messages', () => {
  const result=terminalRows([{id:42,time:'2026-09-07T13:36:05',level:'ERROR',message:'<script>not executable</script>'}])
  assert.equal(result[0].id,42);assert.equal(result[0].time,'13:36:05');assert.equal(result[0].level,'ERROR')
  assert.equal(result[0].message,'<script>not executable</script>')
  assert.equal(terminalRows([],['literal log'])[0].message,'literal log')
})

test('private verification appears in both views but never changes export rows',()=>{
  const events=[{id:1,time:'2026-09-07 18:00:02',level:'INFO',message:'Verification submitted'}]
  const privateEvents=[{id:'private-1',time:'2026-09-07T18:00:01+08:00',level:'INFO',message:'Verification received: 246810'}]
  const before=JSON.stringify(events)
  const display=consoleDisplayRows(events,null,privateEvents)
  assert.equal(display[0].id,'private-1')
  assert.ok(JSON.stringify(display).includes('246810'))
  assert.ok(JSON.stringify(consoleDisplayRows(events,['Original source line'],privateEvents)).includes('246810'))
  assert.ok(!JSON.stringify(terminalRows(events)).includes('246810'))
  assert.ok(!JSON.stringify(terminalRows(events,['Original source line'])).includes('246810'))
  assert.equal(JSON.stringify(events),before)
  const sourceOrder=[{id:1,time:'2026-09-07 18:01:00'},{id:2,time:'2026-09-07 18:00:00'}]
  assert.deepEqual(consoleDisplayRows(sourceOrder).map(row=>row.id),[1,2])
})
