import assert from 'node:assert/strict'
import test from 'node:test'
import { time } from '../src/core/format.mjs'
import { teamSeatDisplay, teamEditValues, teamUpdatePayload, teamWarrantyDisplay, teamWarrantyEnabled, memberRole, memberState, memberSeat } from '../src/core/teamDisplay.mjs'

test('warranty seat badges and edit switches keep the two routing policies separate', () => {
  const row = { warranty_seat_enabled: true, warranty_standard_enabled: false, warranty_premium_enabled: true }
  assert.equal(teamWarrantyDisplay(row).label, '高级质保 · 标准普通')
  assert.equal(teamWarrantyEnabled(row, 'standard'), false)
  assert.equal(teamWarrantyEnabled(row, 'premium'), true)
  assert.equal(teamWarrantyDisplay({ warranty_seat_enabled: true }).label, '质保已开启')
  assert.equal(teamWarrantyDisplay({}).enabled, null)
  assert.equal(teamEditValues(row).warranty_standard_enabled, false)
  assert.deepEqual(teamUpdatePayload(row, { team_name: 'renamed', warranty_standard_enabled: false, warranty_premium_enabled: true }), { team_name: 'renamed' })
  assert.deepEqual(teamUpdatePayload(row, { warranty_standard_enabled: true, warranty_premium_enabled: true }), { warranty_standard_enabled: true })
})

test('Beijing time converts explicit zones and preserves database wall time', () => {
  assert.equal(time('2026-09-08T14:51:23Z'), '2026-09-08 22:51:23')
  assert.equal(time('2026-09-08T22:51:23.123456+08:00'), '2026-09-08 22:51:23')
  assert.equal(time('2026-09-08 22:51:23.000000'), '2026-09-08 22:51:23')
  assert.equal(time('2026-09-08T23:30:00-04:00'), '2026-09-09 11:30:00')
  assert.equal(time('bad'), '-')
})
test('seat ratios include pending invitations while the provider count remains separate', () => {
  const value = teamSeatDisplay({official_maximum_seats:1000,official_standard_seats:{used:1,entitled:2},official_premium_seats:{used:58,entitled:97},official_seat_capacity:{default:{paid:2,available:1,occupied:1,joined:1,pending_invites:0},prolite:{paid:97,available:39,occupied:65,joined:58,pending_invites:7}},premium_seat_pool:{remote_member_count:65,reserved_count:14}})
  assert.equal(value.standard,'1/2');assert.equal(value.premium,'65/97');assert.equal(value.maximum,1000)
  assert.match(value.tooltip,/已加入 58，待接受 7/)
  assert.doesNotMatch(value.tooltip,/本地预留/)
})
test('manual synchronization fallback does not revert occupied counts to joined-only counts', () => {
  const value=teamSeatDisplay({official_premium_seats:{used:58,entitled:97},official_seat_capacity:{prolite:{paid:97,available:39}},premium_seat_pool:{remote_member_count:65}})
  assert.equal(value.premium,'65/97')
})
test('official availability already includes pending invites and is never deducted twice', () => {
  const value=teamSeatDisplay({official_seat_capacity:{default:{paid:2,available:2,occupied:1,pending_invites:1,operational_available:1}},standard_seat_availability:{remaining:1,available:true,label:'可用'}})
  assert.equal(value.standard,'1/2');assert.equal(value.standardAvailable,true);assert.equal(value.standardLabel,'可用')
})
test('local premium holds cannot hide a free official premium seat', () => {
  const value=teamSeatDisplay({official_seat_capacity:{prolite:{paid:97,occupied:96,available:1,operational_available:1}},premium_seat_pool:{enabled:true,manual_limit:97,remote_member_count:96,reserved_count:14},premium_seat_availability:{remaining:1,available:true}})
  assert.equal(value.premium,'96/97');assert.equal(value.premiumAvailable,true);assert.equal(value.premiumLabel,'可用')
})

test('disabled premium policy cannot be bypassed by official spare capacity', () => {
  const value=teamSeatDisplay({official_seat_capacity:{prolite:{paid:97,occupied:96,available:1,operational_available:1}},premium_seat_pool:{enabled:false,manual_limit:97,remote_member_count:96},premium_seat_availability:{remaining:1,available:true}})
  assert.equal(value.premium,'96/97');assert.equal(value.premiumAvailable,false);assert.equal(value.premiumLabel,'未启用')
})

test('manual premium capacity restricts availability without changing the official ratio', () => {
  const row={official_seat_capacity:{prolite:{paid:97,occupied:96,available:1,operational_available:1}},premium_seat_pool:{enabled:true,manual_limit:90,remote_member_count:96},premium_seat_availability:{remaining:1,available:true}}
  assert.equal(teamSeatDisplay(row).premium,'96/97');assert.equal(teamSeatDisplay(row).premiumAvailable,false)
  row.premium_seat_pool.manual_limit=1000
  row.official_seat_capacity.prolite.occupied=97
  assert.equal(teamSeatDisplay(row).premium,'97/97');assert.equal(teamSeatDisplay(row).premiumAvailable,false)
})

test('backend eligibility and provider paid capacity bound both seat types', () => {
  const row={official_seat_capacity:{default:{paid:2,occupied:1,available:1,operational_available:1},prolite:{paid:97,occupied:96,available:1,operational_available:1}},standard_seat_availability:{remaining:0,available:false},premium_seat_availability:{remaining:0,available:false}}
  const unavailable=teamSeatDisplay(row)
  assert.equal(unavailable.standardAvailable,false);assert.equal(unavailable.premiumAvailable,false)
  row.standard_seat_availability={remaining:1,available:true}
  row.official_seat_capacity.default.occupied=2
  assert.equal(teamSeatDisplay(row).standardAvailable,false)
  row.official_seat_capacity.default={paid:0,available:8,operational_available:8}
  assert.equal(teamSeatDisplay(row).standardAvailable,false)
})
test('zero seats are valid and unknown counts or maxima are never guessed', () => {
  assert.equal(teamSeatDisplay({official_seat_capacity:{prolite:{paid:0,available:0}}}).premium,'0/0')
  const unknown=teamSeatDisplay({max_members:2,official_seats_entitled:99})
  assert.equal(unknown.standard,'—/—');assert.equal(unknown.maximum,'—')
  assert.equal(teamSeatDisplay({official_seat_capacity:{default:{paid:2,available:3}}}).standard,'—/2')
})
test('failed refresh retains old values with a visible warning and timestamp', () => {
  const value=teamSeatDisplay({official_seat_capacity:{default:{paid:2,available:1},_sync:{status:'failed',last_success_at:'2026-09-08T03:00:00Z'}}})
  assert.equal(value.standard,'1/2');assert.equal(value.warning,true);assert.match(value.tooltip,/11:00:00/)
})
test('manual zero and provider unavailability show zero redeemable beside spare paid seats', () => {
  const row = {status:'full',official_seat_capacity:{prolite:{paid:4,occupied:0,available:4,operational_available:4}},premium_seat_pool:{enabled:true,manual_limit:0,limit_source:'manual',remote_member_count:0}}
  const limited = teamSeatDisplay(row)
  assert.equal(limited.premium,'0/4')
  assert.equal(limited.premiumRemaining,0)
  assert.equal(limited.premiumLabel,'手动限额')
  row.premium_seat_pool.limit_source='official'
  assert.equal(teamSeatDisplay(row).premiumRemaining,4)
  row.official_seat_capacity.prolite.available=0
  assert.equal(teamSeatDisplay(row).premiumRemaining,0)
})

test('manual standard limit and administrator redemption switch are reflected in display and payload', () => {
  const limited = { status:'active', standard_seat_limit_source:'manual', standard_seat_limit:1,
    official_seat_capacity:{default:{paid:4,occupied:1,available:3}} }
  assert.equal(teamSeatDisplay(limited).standardRemaining,0)
  assert.equal(teamSeatDisplay(limited).standardLabel,'手动限额')
  const disabled = { ...limited, redemption_enabled:false, redemption_disabled_reason:'邀请冷却' }
  assert.equal(teamSeatDisplay(disabled).standardLabel,'兑换已关闭')
  assert.equal(teamSeatDisplay(disabled).premiumLabel,'兑换已关闭')
  assert.deepEqual(teamUpdatePayload(disabled, { redemption_enabled:true, status:'error' }), { status:'error', redemption_enabled:true })
  assert.deepEqual(teamUpdatePayload(limited, { standard_seat_limit_source:'manual', standard_seat_limit:2 }), { standard_seat_limit_source:'manual', standard_seat_limit:2 })
})
test('inactive workspace does not advertise stale free seats even with a future expiry', () => {
  const row={status:'expired',expires_at:'2099-01-01T00:00:00+08:00',official_seat_capacity:{default:{paid:2,occupied:1,available:1},prolite:{paid:22,occupied:21,available:1}},standard_seat_availability:{remaining:1,available:true,label:'可用'},premium_seat_availability:{remaining:1,available:true,label:'可用'}}
  for (const status of ['expired','error','banned','deactivated','delinquent']) {
    const result=teamSeatDisplay({...row,status})
    assert.equal(result.standardRemaining,0,status)
    assert.equal(result.premiumRemaining,0,status)
    assert.equal(result.standardAvailable,false,status)
    assert.equal(result.premiumAvailable,false,status)
    assert.equal(result.standard,'1/2')
    assert.equal(result.premium,'21/22')
  }
  const elapsed=teamSeatDisplay({...row,status:'active',expires_at:'2000-01-01T00:00:00+08:00'})
  assert.equal(elapsed.standardRemaining,0)
  assert.equal(elapsed.standardLabel,'已到期')
})
test('availability labels explain backend restrictions instead of claiming the seat is full', () => {
  const value=teamSeatDisplay({status:'active',official_seat_capacity:{prolite:{paid:4,occupied:0,available:4}},premium_seat_availability:{available:false,remaining:0,label:'受限',reason:'manual_limit'}})
  assert.equal(value.premiumRemaining,0)
  assert.equal(value.premiumLabel,'受限')
  assert.match(value.tooltip,/高级：受限/)
})
test('backend credential failure explains an unavailable workspace with a future expiry', () => {
  const value=teamSeatDisplay({status:'expired',expires_at:'2099-01-01T00:00:00+08:00',official_seat_capacity:{default:{paid:2,occupied:1,available:1}},standard_seat_availability:{available:false,remaining:0,label:'凭据失效',reason:'CREDENTIAL_REFRESH_FAILED'}})
  assert.equal(value.standardRemaining,0)
  assert.equal(value.standardLabel,'凭据失效')
  assert.match(value.tooltip,/标准：凭据失效/)
  assert.doesNotMatch(value.tooltip,/CREDENTIAL_REFRESH_FAILED/)
})
test('saving unrelated workspace fields preserves synchronized capacities and genuine manual limits', () => {
  for (const limit_source of ['official','manual']) {
    const row={max_members:2,premium_seat_pool:{enabled:true,limit_source,manual_limit:0},official_seat_capacity:{prolite:{paid:4}}}
    const initial=teamEditValues(row)
    const payload=teamUpdatePayload(row,{team_name:'updated',max_members:2,premium_seat_enabled:initial.premium_seat_enabled,premium_seat_limit_source:initial.premium_seat_limit_source,...(limit_source==='manual'?{premium_seat_limit:0}:{})})
    assert.deepEqual(payload,{team_name:'updated'})
    assert.deepEqual(teamUpdatePayload(row,{team_name:'updated'}),{team_name:'updated'})
  }
})
test('manual limits require explicit selection and retain an intentional zero', () => {
  const row={premium_seat_pool:{enabled:true,limit_source:'official',manual_limit:4}}
  assert.deepEqual(teamUpdatePayload(row,{premium_seat_limit_source:'official',premium_seat_limit:0}),{})
  assert.deepEqual(teamUpdatePayload(row,{premium_seat_limit_source:'manual',premium_seat_limit:0}),{premium_seat_limit_source:'manual',premium_seat_limit:0})
  assert.throws(()=>teamUpdatePayload(row,{premium_seat_limit_source:'manual'}),/请填写高级席位上限/)
  assert.deepEqual(teamUpdatePayload({premium_seat_pool:{enabled:true,limit_source:'manual',manual_limit:0}},{premium_seat_limit_source:'official'}),{premium_seat_limit_source:'official'})
  assert.equal(teamEditValues({premium_seat_pool:{manual_limit:0},official_seat_capacity:{prolite:{paid:4}}}).premium_seat_limit_source,'official')
  assert.equal(teamEditValues({premium_seat_pool:{manual_limit:0},official_seat_capacity:{prolite:{paid:4}}}).premium_seat_limit,4)
})
test('member roles, lifecycle states and seat types are localized with separate tones', () => {
  assert.deepEqual(memberState('joined'),{label:'已加入',tone:'success'})
  assert.deepEqual(memberState('pending'),{label:'待接受',tone:'warning'})
  assert.equal(memberRole('standard-user').label,'普通成员');assert.equal(memberRole('account-owner').label,'所有者')
  assert.notEqual(memberSeat('default').tone,memberSeat('prolite').tone)
  assert.equal(memberState('something-new').label,'未知状态')
})
