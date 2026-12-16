import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'
import { stateTone } from '../src/core/format.mjs'
const source = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')

test('status colors are semantic for raw keys and translated labels', () => {
  for (const state of ['paid', '已到账', '已授权', '已通过']) assert.equal(stateTone(state), 'success')
  for (const state of ['pending', '待支付', 'reconciling', '待核对']) assert.equal(stateTone(state), 'warning')
  for (const state of ['failed', '支付失败', '已驳回']) assert.equal(stateTone(state), 'danger')
  for (const state of ['未授权', '已过期', 'expired', 'unknown']) assert.equal(stateTone(state), 'info')
})
test('all shared list commands are grouped beside filters and survive hiding search', () => {
  const panel = source('components/TablePanel.vue')
  assert.match(panel, /class="table-querybar"/)
  assert.ok(panel.indexOf('slot name="commands"') > panel.indexOf('</el-collapse-transition>'))
  for (const view of ['Accounts', 'AssetInventory', 'Teams', 'ResourceView']) {
    const text = source(`views/${view}.vue`)
    assert.match(text, /#commands/)
    assert.doesNotMatch(text, /class="header-actions"/)
  }
  assert.match(source('styles.css'), /\.table-surface[^}]*padding: 0 10px/)
})
test('product columns stay focused with explicit opposite-state actions and SKU search', () => {
  const products = source('core/adminResources.ts').split('export const products: Resource = {')[1].split('export const manualInventory')[0]
  for (const label of ['商品名称', '交付方式', '平台价', '提货价', '销量', '席位类型', '席位分配']) assert.ok(products.includes(label), label)
  assert.doesNotMatch(products, /切换上下架|交付与使用规则|更新时间|label: '商品类型'/)
  assert.match(products, /label: '下架', show: row => row.status === 'active'/)
  assert.match(products, /label: '上架', show: row => row.status !== 'active'/)
  assert.match(products, /searchFields: \['name', 'sku'\]/)
})
test('merchant settings expose write-only key and independent channel switches', () => {
  const settings = source('views/Settings.vue')
  assert.match(settings, /configuredSecret\(secret\('merchant_secret', '商户密钥'\)/)
  assert.match(settings, /toggle\('alipay_enabled'/)
  assert.match(settings, /toggle\('wxpay_enabled'/)
  const checkout = source('components/CardRedemption.vue')
  assert.match(checkout, /v-for="payment in paymentOptions"/)
  assert.match(checkout, /Array.isArray\(data.payment_types\)/)
})
test('support order selection is remote, scoped and retains order links', () => {
  const support = source('views/SupportConversations.vue')
  assert.match(support, /\/agent\/support\/order-options/)
  assert.match(support, /filterable remote/)
  assert.match(support, /controller.signal.aborted/)
  assert.match(support, /aria-label="选择订单"/)
  assert.doesNotMatch(support, /label="订单 ID"/)
  assert.match(support, /viewOrder\(ticket.order_id\)/)
})
test('self refunds use only server-authorized allocations and explicit confirmation', () => {
  const view = source('components/BusinessDrawer.vue')
  assert.match(view, /v-if="row.can_self_refund"/)
  assert.match(view, /\/agent\/orders\/\$\{detail.id\}\/allocations\/\$\{row.allocation_id\}\/refund/)
  assert.match(view, /money\(row.refund_amount_minor\)/)
  assert.match(view, /对应成长值与收益将一并扣回/)
})
function updater(overrides = {}) {
  const script = source('components/SystemUpdate.vue').split('<script setup lang="ts">')[1].split('</script>')[0].replace(/^import .+$/gm, '')
  const calls = [], mounts = [], stops = []
  let confirmation = true
  const ui = runInNewContext(ts.transpile(script, { target: ts.ScriptTarget.ES2022 }) + '\n({load,check,retry,apply,state,active,headline,progress,transferred,history,error,showingTask,taskView,releaseNotes,packageSize,reconnecting,maintenance,taskTitle,taskMessage,reconnectSeconds,retryable,backupEnabled})', {
    ref: value => ({ value }), computed: get => ({ get value() { return get() } }),
    request: async path => { calls.push(['get', path]); return { current_version: '3.8.2', enabled: true } },
    post: async (path, body) => { calls.push(['post', path, body]); return { enabled: true } },
    onMounted: fn => mounts.push(fn), onUnmounted: fn => stops.push(fn),
    defineEmits: () => () => {},
    ElMessage: { success() {} }, ElMessageBox: { confirm: async () => { if (!confirmation) throw 'cancel' } },
    setTimeout: () => 1, clearTimeout() {},
    AbortController,
    ...overrides,
  })
  return { ...ui, calls, start: () => mounts[0](), stop: () => stops[0](), cancel: () => { confirmation = false } }
}
test('opening update management only reads status, never checks or installs automatically', async () => {
  const ui = updater(); await ui.start()
  assert.equal(ui.calls.length, 1); assert.equal(ui.calls[0][0], 'get')
  assert.equal(ui.headline.value, '尚未检查更新')
  await ui.check()
  assert.equal(ui.calls[1][1], '/admin/system-update/check')
  ui.stop()
})
test('updates require a confirmed verified release and block concurrent jobs', async () => {
  const ui = updater()
  ui.state.value = { enabled: true, available: { version: '3.9.0', release_id: 7, sha256: 'digest' } }
  await ui.apply()
  assert.equal(ui.calls[0][1], '/admin/system-update/apply')
  assert.equal(ui.calls[0][2].digest, 'digest')
  ui.state.value = { enabled: true, available: { sha256: 'next' }, job: { status: 'backing_up' } }
  await ui.apply(); await ui.check()
  assert.equal(ui.calls.length, 1)
  ui.state.value.job = null; ui.cancel(); await ui.apply()
  assert.equal(ui.calls.length, 1); ui.stop()
})
test('unconfigured service and recovery states cannot check or install', async () => {
  const ui = updater()
  for (const state of [
    { enabled: false, current_version: '3.8.2', available: { sha256: 'old' } },
    { enabled: true, job: { status: 'recovery_required' }, available: { sha256: 'old' } },
    { enabled: true, checking: true, available: { sha256: 'old' } },
  ]) {
    ui.state.value = state
    await ui.check(); await ui.apply()
    assert.equal(ui.calls.length, 0)
  }
  ui.stop()
})
test('a failed result can rediscover a release after updater restart without installing it', async () => {
  const ui = updater({ post: async path => {
    ui.calls.push(['post', path])
    return { enabled: true, checking: true, available: null, check_error: null }
  } })
  ui.state.value = { enabled: true, available: null, checked_at: null,
    job: { status: 'failed', version: '4.1.8', progress: 29 } }
  ui.taskView.value = true
  ui.error.value = 'old connection error'
  await ui.retry()
  assert.equal(ui.taskView.value, false)
  assert.equal(ui.error.value, '')
  assert.equal(ui.state.value.checking, true)
  assert.equal(ui.calls.length, 1)
  assert.equal(ui.calls[0][1], '/admin/system-update/check')
  await ui.retry(); await ui.apply()
  assert.equal(ui.calls.length, 1)
  ui.stop()
})
test('retry is not allowed for active, recovery-required or unconfigured states', async () => {
  const ui = updater()
  for (const state of [
    { enabled: true, job: { status: 'recovery_required' } },
    { enabled: true, job: { status: 'switching' } },
    { enabled: false, job: { status: 'failed' } },
    { enabled: true, job: { status: 'succeeded' } },
  ]) {
    ui.state.value = state
    ui.taskView.value = true
    await ui.retry()
    assert.equal(ui.taskView.value, true)
    assert.equal(ui.calls.length, 0)
  }
  ui.stop()
})
test('update confirmation reflects host backup policy without promising an unavailable restore', async () => {
  const confirmations = []
  const ui = updater({ ElMessageBox: { confirm: async (...args) => { confirmations.push(args) } } })
  for (const enabled of [undefined, true, false]) {
    ui.state.value = { enabled: true, backup_policy: { enabled }, available: {
      version: '4.1.8', release_id: 8, sha256: 'verified',
    } }
    await ui.apply()
    const [message, , options] = confirmations.at(-1)
    if (enabled === false) {
      assert.equal(options.confirmButtonText, '确认更新')
      assert.match(message, /不创建自动备份/)
      assert.match(message, /保留现有数据并暂停访问/)
      assert.match(message, /不自动恢复到更新前/)
      assert.doesNotMatch(message, /检查未通过时恢复原版本/)
    } else {
      assert.equal(options.confirmButtonText, '备份并更新')
      assert.match(message, /备份数据并切换容器/)
    }
  }
  assert.equal(ui.calls.length, 3)
  ui.stop()
})
test('backup policy changes during confirmation require a fresh confirmation', async () => {
  const ui = updater({ ElMessageBox: { confirm: async () => {
    ui.state.value.backup_policy.enabled = false
    await ui.check()
  } } })
  ui.state.value = { enabled: true, backup_policy: { enabled: true }, available: {
    version: '4.1.8', release_id: 8, sha256: 'verified',
  } }
  await ui.apply()
  assert.equal(ui.calls.length, 0)
  ui.stop()
})
test('failed results expose a direct check action and disabled backup status', () => {
  const view = source('components/SystemUpdate.vue')
  assert.match(view, /v-if="retryable"[^>]+@click="retry">重新检查更新/)
  assert.match(view, /自动备份已关闭/)
  assert.match(view, /'重试更新' : '立即更新'/)
})
test('restarting service preserves real progress and resumes after reconnecting', async () => {
  let offline = true
  const ui = updater({ request: async () => {
    if (offline) throw new Error('服务正在重启')
    return { job: { status: 'succeeded', version: '3.9.0' }, history: [{ id: 'done' }] }
  } })
  ui.state.value = { enabled: true, current_version: '3.8.2', job: { status: 'switching', version: '3.9.0', progress: 90 } }
  await ui.load()
  assert.equal(ui.progress.value, 90)
  assert.equal(ui.active.value, true)
  assert.match(ui.headline.value, /正在重新连接/)
  offline = false; await ui.load()
  assert.equal(ui.active.value, false)
  assert.equal(ui.showingTask.value, true)
  assert.equal(ui.error.value, '')
  assert.equal(ui.history.value[0].id, 'done')
  assert.equal(ui.progress.value, 100)
  ui.stop()
})
test('update details use supplied notes and bytes, never simulated release information', () => {
  const ui = updater()
  ui.state.value = { available: { notes: '- 新增：指定母号\n- 优化：表格\n- 修复：换绑\n普通说明',
    size: 2 * 1024 * 1024 } }
  assert.equal(ui.packageSize.value, '2.0 MB')
  assert.deepEqual(Array.from(ui.releaseNotes.value, row => row.kind), ['新增', '优化', '修复', '更新'])
  assert.equal(ui.releaseNotes.value[0].text, '指定母号')
  ui.state.value = { available: { size: 'unknown' }, current_release: { items: ['旧版本内容'] } }
  assert.equal(ui.packageSize.value, '')
  assert.equal(ui.releaseNotes.value.length, 0)
  ui.state.value = { current_release: { items: ['当前内容'] } }
  assert.equal(ui.releaseNotes.value[0].text, '当前内容')
  ui.stop()
})
test('maintenance between polls never presents stale build progress as live or failed', async () => {
  let offline = true, clock = 1000
  const ui = updater({
    Date: { now: () => clock },
    request: async () => {
      if (offline) throw Object.assign(new Error('maintenance'), { status: 503, data: { code: 'update_maintenance' } })
      return { current_version: '4.1.5', job: { status: 'succeeded', progress: 100 } }
    },
  })
  ui.state.value = { enabled: true, job: { status: 'building', progress: 30, message: 'building' } }
  await ui.load()
  assert.equal(ui.maintenance.value, true)
  assert.equal(ui.reconnecting.value, true)
  assert.equal(ui.taskTitle.value, '系统维护中，等待服务恢复')
  assert.equal(ui.progress.value, 30)
  assert.equal(ui.state.value.job.status, 'building')
  clock += 121000; await ui.load()
  assert.equal(ui.reconnectSeconds.value, 121)
  assert.equal(ui.active.value, true)
  await ui.apply(); await ui.check()
  assert.equal(ui.calls.length, 0)
  offline = false; await ui.load()
  assert.equal(ui.reconnecting.value, false)
  assert.equal(ui.maintenance.value, false)
  assert.equal(ui.reconnectSeconds.value, 0)
  assert.equal(ui.taskTitle.value, '更新完成')
  assert.equal(ui.progress.value, 100)
  ui.stop()
})
test('unmarked errors never claim maintenance or successful deployment', async () => {
  let failure
  const ui = updater({ request: async () => { throw failure } })
  ui.state.value = { job: { status: 'building', progress: 30 } }
  for (const [status, data] of [[0, {}], [502, {}], [503, {}], [503, { code: 'service_starting' }], [403, {}]]) {
    failure = Object.assign(new Error('unavailable'), { status, data })
    await ui.load()
    assert.equal(ui.maintenance.value, false)
    assert.equal(ui.taskTitle.value, '状态连接中断，正在重新连接')
    assert.match(ui.taskMessage.value, /不代表任务失败/)
    assert.equal(ui.progress.value, 30)
  }
  ui.stop()
})
test('offline update rendering labels stale values and explains build-before-switch', () => {
  const view = source('components/SystemUpdate.vue')
  assert.match(view, /v-if="active && !reconnecting && progress !== null"/)
  assert.match(view, /最后确认：/)
  assert.match(view, /（非实时）/)
  assert.match(view, /reconnectSeconds >= 120/)
  assert.match(view, /期间旧版继续服务/)
  assert.match(view, /备份数据并切换容器/)
})
test('known check failure blocks installation even if an old candidate remains in memory', async () => {
  const ui = updater()
  ui.state.value = { enabled: true, check_error: '连接失败', available: { release_id: 7, sha256: 'stale' } }
  await ui.apply()
  assert.equal(ui.calls.length, 0)
  ui.stop()
})
test('update dialog has two views and cannot claim cancellation, restart or safe manual rollback', () => {
  const view = source('components/SystemUpdate.vue')
  assert.equal((view.match(/<el-tab-pane /g) || []).length, 2)
  for (const text of ['更新详情', '版本历史', '后台继续', '刷新页面', '恢复前需核对']) assert.ok(view.includes(text))
  assert.doesNotMatch(view, /Math\.random|setInterval|MB\/s|立即重启|确认回滚|稍后提醒/)
  assert.match(view, /总体进度（估算）/)
  assert.doesNotMatch(view, /stepNumber|release-steps/)
  assert.match(view, /最近 \{\{ state.backup_policy.keep \}\} 份/)
  const version = source('components/VersionInfo.vue')
  assert.match(version, /580px/)
  assert.match(version, /@close="open = false"/)
})
test('update percentage uses persisted server values and never invents completion', () => {
  const ui = updater()
  for (const value of [undefined, null, NaN, Infinity, '50']) {
    ui.state.value = { job: { status: 'building', progress: value } }
    assert.equal(ui.progress.value, null)
  }
  for (const [value, expected] of [[-3, 0], [35.9, 35], [100, 99], [300, 99]]) {
    ui.state.value = { job: { status: 'building', progress: value } }
    assert.equal(ui.progress.value, expected)
  }
  ui.state.value = { job: { status: 'failed', progress: 29 } }
  assert.equal(ui.progress.value, 29)
  ui.stop()
})
test('update transfers show measured bytes only for download and backup', () => {
  const ui = updater()
  for (const status of ['downloading', 'backing_up']) {
    ui.state.value = { job: { status, completed_bytes: 1024 ** 2, total_bytes: 4 * 1024 ** 2 } }
    assert.equal(ui.transferred.value, '1.0 / 4.0 MB')
  }
  for (const job of [
    { status: 'building', completed_bytes: 1, total_bytes: 2 },
    { status: 'downloading', completed_bytes: -1, total_bytes: 2 },
    { status: 'downloading', completed_bytes: 3, total_bytes: 2 },
    { status: 'downloading', completed_bytes: 0, total_bytes: 0 },
    { status: 'downloading', completed_bytes: 1, total_bytes: Infinity },
    { status: 'downloading', completed_bytes: '1', total_bytes: 2 },
  ]) {
    ui.state.value = { job }
    assert.equal(ui.transferred.value, '')
  }
  ui.stop()
})
test('late status responses cannot overwrite a newly submitted update job', async () => {
  let resolve
  const ui = updater({
    request: () => new Promise(done => { resolve = done }),
    post: async () => ({ job: { status: 'queued', version: '3.9.0' } }),
  })
  ui.state.value = { enabled: true, available: { release_id: 7, sha256: 'digest' } }
  const pending = ui.load()
  await ui.apply()
  resolve({ enabled: true, job: null })
  await pending
  assert.equal(ui.state.value.job.status, 'queued')
  ui.stop()
})
