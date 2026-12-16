import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { channelName, cockpitRange, feedState, nextFeedPage, numberPlan, rangeError } from '../src/core/cockpit.mjs'

test('cockpit date presets use Beijing day boundaries and inclusive ranges', () => {
  const now = new Date('2026-09-27T16:30:00Z')
  assert.deepEqual(cockpitRange('today', now), ['2026-09-28', '2026-09-28'])
  assert.deepEqual(cockpitRange('yesterday', now), ['2026-09-27', '2026-09-27'])
  assert.deepEqual(cockpitRange('week', now), ['2026-09-22', '2026-09-28'])
  assert.deepEqual(cockpitRange('month', now), ['2026-09-01', '2026-09-28'])
  assert.equal(rangeError(['2026-09-28', '2026-09-28']), '')
  assert.equal(rangeError(['2026-01-01', '2027-01-01']), '')
  assert.ok(rangeError(['2026-01-01', '2027-01-02']))
  assert.ok(rangeError(['2026-09-29', '2026-09-28']))
  assert.ok(rangeError(['', '2026-09-28']))
  assert.ok(rangeError(['invalid', '2026-09-28']))
})

test('new orders or tasks reset the feed to the first page and hold it', () => {
  const previous = [{ id: 2 }, { id: 1 }]
  const incoming = [{ id: 3 }, ...previous]
  assert.deepEqual(feedState(previous, incoming, { page: 2 }, 1000), { page: 0, holdUntil: 21000 })
  assert.equal(nextFeedPage({ page: 0, holdUntil: 21000 }, 9, { now: 20999 }), 0)
  assert.equal(nextFeedPage({ page: 0, holdUntil: 21000 }, 9, { now: 21000 }), 1)
})

test('unchanged polling does not continually reset an idle carousel', () => {
  const rows = Array.from({ length: 9 }, (_, id) => ({ id }))
  const state = feedState(rows, rows.map(row => ({ ...row, status: 'paid' })), { page: 1, holdUntil: 5 }, 30000)
  assert.deepEqual(state, { page: 1, holdUntil: 5 })
  assert.equal(nextFeedPage(state, 9, { now: 30001 }), 2)
  assert.equal(nextFeedPage({ page: 2 }, 9, { now: 30001 }), 0)
  assert.equal(nextFeedPage(state, 9, { paused: true, now: 30001 }), 1)
})

test('empty, short and shrinking feeds stay on a valid page', () => {
  assert.equal(nextFeedPage({ page: 0 }, 0), 0)
  assert.equal(nextFeedPage({ page: 0 }, 4), 0)
  assert.equal(feedState([{ id: 1 }, { id: 2 }], [{ id: 1 }], { page: 2 }).page, 0)
})

test('payment methods do not relabel online payments as CDK', () => {
  assert.equal(channelName('wxpay'), '微信支付')
  assert.equal(channelName('alipay'), '支付宝')
  assert.equal(channelName('cdk'), '充值卡')
})

test('numbers use the approved full first roll and staggered digit timing', () => {
  const plan = numberPlan(128640, undefined)
  assert.equal(plan.text, '128,640')
  const digits = plan.columns.filter(column => column.digits.length)
  assert.equal(digits.length, 6)
  assert.ok(digits.every(column => column.to >= 10))
  assert.ok(digits[0].duration > digits[5].duration)
  assert.equal(digits[5].duration, 1250)
  assert.equal(digits[5].delay, 0)
  assert.equal(digits.map(column => column.digits[column.to]).join(''), '128640')
})

test('changed numbers roll in the correct direction and support decimal carry', () => {
  const increase = numberPlan(100, 99.99, 2)
  assert.equal(increase.text, '100.00')
  for (const column of increase.columns.filter(column => column.digits.length)) {
    assert.equal(column.from, 0)
    assert.equal(column.digits[column.to], Number(column.char))
  }
  const decrease = numberPlan(8.24, 10.26, 2)
  for (const column of decrease.columns.filter(column => column.digits.length)) {
    assert.equal(column.to, 0)
    assert.equal(column.digits[0], Number(column.char))
  }
})

test('unchanged and zero metrics stay truthful; replay only animates the same value', () => {
  assert.ok(numberPlan(0, undefined).columns.every(column => column.duration === 0))
  assert.ok(numberPlan(840, 840).columns.every(column => column.duration === 0))
  const replay = numberPlan(840, 840, 0, true)
  assert.equal(replay.text, '840')
  assert.ok(replay.columns.some(column => column.duration >= 1250))
  assert.equal(numberPlan(null, 0).text, '--')
  assert.equal(numberPlan(NaN, 0).text, '--')
  assert.equal(numberPlan(-8.25, 5, 2).text, '-8.25')
})

test('ranking, recharge and order amounts share the animated metric component', () => {
  const vue = readFileSync(new URL('../src/views/Dashboard.vue', import.meta.url), 'utf8')
  for (const value of ['points(item.gross_amount)', 'points(channel.amount)', 'metric(channel.order_count)', 'points(order.amount)']) {
    assert.ok(vue.includes(`<CockpitNumber :value="${value}"`), value)
  }
  assert.match(vue, /aria-label="重播动效" @click="motionReplay\+\+"/)
  const component = readFileSync(new URL('../src/components/CockpitNumber.vue', import.meta.url), 'utf8')
  assert.match(component, /numberPlan/)
  assert.match(component, /animation\.pause\(\)/)
  assert.match(component, /animation\.finished\.then\(release, release\)/)
  assert.match(component, /document\.removeEventListener\('visibilitychange'/)
})

test('integrated cockpit retains the approved geometry, views and safe read-only data loading', () => {
  const vue = readFileSync(new URL('../src/views/Dashboard.vue', import.meta.url), 'utf8')
  const css = readFileSync(new URL('../src/styles/cockpit.css', import.meta.url), 'utf8')
  assert.match(css, /width:1920px; height:1080px/)
  assert.match(css, /grid-template-columns:432px minmax\(0,1fr\) 432px/)
  assert.match(css, /--bottom-row:320px/)
  assert.match(css, /\.kpi\.red strong \{ color:var\(--bad\)/)
  assert.match(css, /\.task-summary>div>span/)
  assert.match(css, /prefers-reduced-motion/)
  assert.match(vue, /CockpitNumber/)
  for (const title of ['资源总览', '销售趋势', '兑换趋势']) assert.ok(vue.includes(title))
  assert.match(vue, /\/admin\/dashboard\?start_date=/)
  assert.match(vue, /controller\?\.abort\(\)/)
  assert.match(vue, /保留上次数据/)
  assert.doesNotMatch(vue, /<iframe|Math\.random|post\(/)
  assert.doesNotMatch(vue, /返佣与分销结算|演示轮播/)
})

test('cockpit shows redemption logs and opens scoped redemption history', () => {
  const vue = readFileSync(new URL('../src/views/Dashboard.vue', import.meta.url), 'utf8')
  const drawer = readFileSync(new URL('../src/components/TaskHistoryDrawer.vue', import.meta.url), 'utf8')
  assert.match(vue, /兑换日志/)
  assert.match(vue, /result\.redemptions \|\| \[\]/)
  assert.match(vue, /redemptionSummary\.total/)
  assert.match(vue, /:initial-key="taskKey" redemption-only/)
  assert.match(vue, /@click="openRedemption\(log\)"/)
  assert.doesNotMatch(vue, /生成凭证|注册账号|刷新凭证|\/accounts\?tab=jobs/)
  assert.match(drawer, /scope:props\.redemptionOnly\?'all':'workbench'/)
  assert.match(drawer, /type:props\.redemptionOnly\?'redemption':kind\.value/)
  assert.match(drawer, /v-if="!redemptionOnly" v-model="kind"/)
})
