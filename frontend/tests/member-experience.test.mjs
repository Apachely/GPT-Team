import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { activeNotices, announcementTemplates, noticeDay, noticePreferences, noticeTemplate, noticeVersion, recordNoticeRead, shouldPopup } from '../src/core/announcementPresentation.mjs'
import { commerceBreakdown, commercePeriodQuery, commerceRangeLabel } from '../src/core/agentCommerceDisplay.mjs'
import { memberDestination } from '../src/core/memberNavigation.mjs'
import { money } from '../src/core/format.mjs'
const source = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')
const now = Date.parse('2026-09-24T10:00:00+08:00')
const notice = { id: 1, title: 'Notice', markdown: '**Body**', updated_at: '2026-09-24T09:00:00+08:00' }

test('entry popup is once per login and a content revision can notify again', () => {
  const first = noticePreferences({}, 'login-a')
  assert.equal(shouldPopup(notice, first, now), true)
  recordNoticeRead(first, notice, false, now)
  assert.equal(shouldPopup(notice, noticePreferences(first, 'login-a'), now), false)
  assert.equal(shouldPopup(notice, noticePreferences(first, 'login-b'), now), true)
  assert.equal(shouldPopup({ ...notice, updated_at: '2026-09-24T09:30:00+08:00' }, first, now), true)
})
test('today suppression is specific to notice version and Beijing calendar date', () => {
  const first = noticePreferences({}, 'login-a')
  recordNoticeRead(first, notice, true, now)
  const nextLogin = noticePreferences(first, 'login-b')
  assert.equal(shouldPopup(notice, nextLogin, now), false)
  assert.equal(shouldPopup(notice, nextLogin, Date.parse('2026-09-24T16:00:00Z')), true)
  assert.equal(noticeDay(Date.parse('2026-09-24T15:59:59Z')), '2026-09-24')
  assert.equal(shouldPopup({ ...notice, updated_at: 'new' }, nextLogin, now), true)
})
test('closing a queue suppresses repeated popups without marking other notices read', () => {
  const prefs = noticePreferences({}, 'login-a')
  prefs.snoozed[notice.id] = noticeVersion(notice)
  assert.equal(shouldPopup(notice, prefs, now), false)
  assert.equal(prefs.seen[notice.id], undefined)
  assert.equal(shouldPopup(notice, noticePreferences(prefs, 'login-b'), now), true)
})
test('only active nonempty notices are read, with pinned first and no duplicates', () => {
  const rows = activeNotices([
    notice, notice, { ...notice, id: 2, is_pinned: true },
    { ...notice, id: 3, ends_at: '2026-09-24T10:00:00+08:00' },
    { ...notice, id: 4, starts_at: '2026-09-25T10:00:00+08:00' },
    { ...notice, id: 5, markdown: ' ' }, { ...notice, id: 6, ends_at: 'invalid' },
  ], now)
  assert.deepEqual(rows.map(row => row.id), [2, 1])
})
test('damaged local preferences recover and history remains bounded', () => {
  for (const input of [null, [], 'bad', 15, { seen: [], muted: 'bad' }]) {
    assert.equal(shouldPopup(notice, noticePreferences(input, 'session'), now), true)
  }
  const prefs = noticePreferences({}, 'session')
  for (let id = 1; id <= 230; id++) recordNoticeRead(prefs, { ...notice, id }, true, now)
  assert.equal(Object.keys(prefs.seen).length, 200)
  assert.equal(Object.keys(prefs.muted).length, 200)
})
test('five templates have a safe default and no demo marketing mechanics', () => {
  assert.equal(Object.keys(announcementTemplates).length, 5)
  for (const value of ['unknown', '__proto__', undefined]) assert.equal(noticeTemplate(value), 'notice')
  assert.doesNotMatch(source('components/AnnouncementContent.vue'), /倒计时|立即领取|radial-gradient|eval\(/)
  assert.match(source('core/announcementMarkdown.ts'), /html: false/)
  assert.match(source('core/announcementMarkdown.ts'), /disable\('image'\)/)
  assert.match(source('core/announcementMarkdown.ts'), /noopener noreferrer/)
})
test('member announcements are in the header, old links reopen the popup', () => {
  const navigation = source('core/navigation.ts').split('export const agentMenus:')[1]
  assert.doesNotMatch(navigation.split('export function')[0], /平台公告|\/announcements/)
  assert.deepEqual(memberDestination('/announcements', { tab: 'received' }), { path: '/', query: { modal: 'announcements' }, replace: true })
  assert.deepEqual(memberDestination('/announcements', { tab: 'manage' }), { path: '/', query: { modal: 'announcements' }, replace: true })
  const layout = source('layouts/KoiLayout.vue')
  assert.match(layout.split('<el-header')[1].split('</el-header>')[0], /<AnnouncementBar/)
  assert.doesNotMatch(layout.split('<el-main')[1].split('</el-main>')[0], /<AnnouncementBar/)
})
test('member controls do not allocate full empty bands and invites stay near summary', () => {
  assert.doesNotMatch(source('views/AgentRecharge.vue'), /<header class="page-header"/)
  assert.doesNotMatch(source('views/Workspace.vue'), /#commands.*积分充值/)
  assert.match(source('core/agentResources.ts').split('export const agentInvites')[1], /actionPlacement: 'summary'/)
  assert.match(source('views/ResourceView.vue'), /resource.actionPlacement === 'summary'/)
})
test('commerce order links use the same displayed number as order details', () => {
  const commerce = source('views/AgentCommerce.vue')
  assert.match(commerce, /AG-\{\{ String\(row.order_id\)\.padStart\(8, '0'\) \}\}/)
  assert.doesNotMatch(commerce, /ORD-/)
  assert.match(commerce, /path: '\/orders', query: \{ order: row.order_id/)
})
test('date ranges are inclusive at the UI and exclusive at the API, independent of browser timezone', () => {
  const query = commercePeriodQuery('custom', ['2026-09-01', '2026-09-30'])
  assert.equal(query.get('end'), '2026-10-01')
  assert.equal(commercePeriodQuery('custom', ['2026-09-30', '2026-09-01']), null)
  assert.equal(commercePeriodQuery('custom', null), null)
  assert.equal(commerceRangeLabel({ start: '2026-09-01T00:00:00', end: '2026-10-01T00:00:00' }), '2026-09-01 至 2026-09-30')
  assert.equal(commerceRangeLabel({ start: '2026-09-24T00:00:00', end: '2026-09-25T00:00:00' }), '2026-09-24')
  const commerce = source('views/AgentCommerce.vue')
  assert.match(commerce, /popper-class="commerce-date-range"/)
  assert.match(commerce, /\.commerce-date-range \.el-picker-panel__body\) \{ min-width: 0;/)
  assert.match(commerce, /\.commerce-date-range \.el-date-range-picker__content\) \{ display: block; width: 100%;/)
})
test('composition includes the platform fee and empty amounts never divide by zero', () => {
  const values = commerceBreakdown({ sales_amount_minor: 12000, platform_sales_amount_minor: 9000, agent_markup_amount_minor: 2400, platform_commission_amount_minor: 600 })
  assert.equal(values.reduce((sum, item) => sum + item.amount, 0), 12000)
  assert.equal(values.reduce((sum, item) => sum + item.percent, 0), 100)
  assert.ok(commerceBreakdown({}).every(item => item.percent === 0))
  assert.equal(money(1200, false), '12.00')
  assert.equal(money(1200), '12.00 积分')
})
