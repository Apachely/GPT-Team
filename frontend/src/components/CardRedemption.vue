<script setup lang="ts">
import { computed, onBeforeMount, onBeforeUnmount, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute } from 'vue-router'
import { ArrowRight, Check, CircleCheck, CreditCard, RefreshRight, Tickets, Wallet } from '@element-plus/icons-vue'
import { post, request, type Row } from '../core/api'
import { cdkRedemptionView } from '../core/cdkRedemption.mjs'
import { idempotencyForPayload, money, time } from '../core/format.mjs'
import { rechargeQuote } from '../core/rechargeQuote.mjs'
import { parseCdkInput, redeemCdkBatch } from '../../../app/static/js/cdk-redemption.mjs'
import ResultDrawer from './ResultDrawer.vue'

const emit = defineEmits<{ redeemed: []; 'busy-change': [value: boolean] }>()
const props = withDefaults(defineProps<{ channel?: 'online' | 'cdk'; account?: Row }>(), { channel: 'cdk' })
const mode = ref('single')
const code = ref('')
const batchCodes = ref('')
const busy = ref(false)
const error = ref('')
const progress = ref('')
const results = ref<Row[]>([])
const detail = ref<Row | null>(null)
const onlineEnabled = ref(false)
const onlineAmount = ref(100)
const onlinePaymentType = ref('alipay')
const availablePaymentTypes = ref<string[]>([])
const paymentOptions = computed(() => [{ label: '支付宝', value: 'alipay', mark: '支' }, { label: '微信支付', value: 'wxpay', mark: '微' }].filter(payment => availablePaymentTypes.value.includes(payment.value)))
const onlineBusy = ref(false)
const onlineRefreshing = ref(false)
const onlineLoading = ref(true)
const onlineLoadError = ref('')
const onlineError = ref('')
const onlineDialogVisible = ref(false)
const onlineOrders = ref<Row[]>([])
const activeOrder = ref<Row | null>(null)
const onlineMinMinor = ref(100)
const onlineMaxMinor = ref(100000000)
const onlineFeeBps = ref(0)
const checkoutDraft = ref<Row | null>(null)
const route = useRoute()
let onlinePollTimer: number | null = null
let orderSelection = 0
let requestKeyFor = idempotencyForPayload()
let alive = true
const quickAmounts = computed(() => [100, 500, 1000, 2000, 5000, 10000].filter(value => value >= onlineMinMinor.value / 100 && value <= onlineMaxMinor.value / 100))
const onlineMinPoints = computed(() => onlineMinMinor.value / 100)
const onlineMaxPoints = computed(() => onlineMaxMinor.value / 100)
const quote = computed(() => rechargeQuote(onlineAmount.value, onlineFeeBps.value, onlineMinMinor.value, onlineMaxMinor.value))
const onlineFeePercent = computed(() => (onlineFeeBps.value / 100).toFixed(2))
const onlineFeeAmount = computed(() => quote.value?.fee ?? '--')
const onlinePaymentAmount = computed(() => quote.value?.payment ?? '--')
const input = computed({ get: () => mode.value === 'batch' ? batchCodes.value : code.value, set: value => { if (mode.value === 'batch') batchCodes.value = value; else code.value = value } })
const count = computed(() => {
  const lines = batchCodes.value.split(/\r?\n/).map(value => value.trim()).filter(Boolean)
  const total = new Set(lines).size
  return `${total} 张卡密 · 每批最多 20 张${lines.length > total ? ` · 已去重 ${lines.length - total} 张` : ''}`
})
function changeMode() {
  if (mode.value === 'batch' && !batchCodes.value) { batchCodes.value = code.value; code.value = '' }
}
watch([busy, onlineBusy], ([redeeming, creating]) => emit('busy-change', redeeming || creating))
function preventUnload(event: BeforeUnloadEvent) { if (busy.value || onlineBusy.value) { event.preventDefault(); event.returnValue = '' } }
window.addEventListener('beforeunload', preventUnload)
onBeforeRouteLeave(() => !busy.value && !onlineBusy.value)
onBeforeUnmount(() => { alive = false; code.value = ''; batchCodes.value = ''; window.removeEventListener('beforeunload', preventUnload) })

function stopOnlinePolling() {
  if (onlinePollTimer !== null) window.clearTimeout(onlinePollTimer)
  onlinePollTimer = null
}

async function loadOnlineOrders() {
  onlineLoading.value = true
  onlineLoadError.value = ''
  try {
    const data = await request('/agent/recharge/online')
    if (!alive) return
    onlineEnabled.value = data.enabled === true
    availablePaymentTypes.value = Array.isArray(data.payment_types) ? data.payment_types : []
    if (!availablePaymentTypes.value.includes(onlinePaymentType.value)) onlinePaymentType.value = availablePaymentTypes.value[0] || ''
    onlineMinMinor.value = Number(data.min_amount_minor || 100)
    onlineMaxMinor.value = Number(data.max_amount_minor || 100000000)
    onlineFeeBps.value = Number(data.fee_rate_bps || 0)
    onlineOrders.value = data.items || []
    onlineAmount.value = Math.min(Math.max(onlineAmount.value, onlineMinPoints.value), onlineMaxPoints.value)
  } catch (cause: any) {
    if (alive) onlineLoadError.value = cause.message || '充值记录加载失败'
  } finally {
    if (alive) onlineLoading.value = false
  }
}

async function refreshOnlineOrder(orderNo = activeOrder.value?.order_no) {
  if (!orderNo || onlineRefreshing.value) return
  const selection = orderSelection
  onlineRefreshing.value = true
  stopOnlinePolling()
  try {
    const data = await request(`/agent/recharge/online/${encodeURIComponent(orderNo)}`)
    if (!alive || selection !== orderSelection) return
    const previousStatus = activeOrder.value?.status
    activeOrder.value = data.order
    onlineError.value = ''
    const index = onlineOrders.value.findIndex(row => row.order_no === orderNo)
    if (index >= 0) onlineOrders.value[index] = data.order
    else onlineOrders.value.unshift(data.order)
    if (data.order.status === 'paid') {
      stopOnlinePolling()
      if (previousStatus !== 'paid') emit('redeemed')
    }
  } catch (cause: any) {
    if (alive && selection === orderSelection) onlineError.value = cause.message || '充值订单状态读取失败'
  } finally {
    onlineRefreshing.value = false
    if (alive) startOnlinePolling()
  }
}

function startOnlinePolling() {
  stopOnlinePolling()
  if (!alive || !onlineDialogVisible.value || !activeOrder.value || !['pending', 'reconciling'].includes(activeOrder.value.status)) return
  onlinePollTimer = window.setTimeout(() => { void refreshOnlineOrder() }, 5000)
}
watch(onlineDialogVisible, visible => { if (visible) startOnlinePolling(); else stopOnlinePolling() })

async function createOnlineOrder() {
  if (onlineBusy.value || !checkoutDraft.value || !onlineEnabled.value) return
  onlineBusy.value = true
  onlineError.value = ''
  try {
    const values = {
      amount_points: checkoutDraft.value.amount,
      payment_type: checkoutDraft.value.paymentType,
    }
    const data = await post('/agent/recharge/online', { ...values, request_key: requestKeyFor(values) })
    if (!alive) return
    activeOrder.value = data.order
    onlineOrders.value = [data.order, ...onlineOrders.value.filter(row => row.order_no !== data.order.order_no)]
    startOnlinePolling()
  } catch (cause: any) {
    onlineError.value = cause.message || '充值订单创建失败'
  } finally {
    onlineBusy.value = false
  }
}

function openOnlinePayment() {
  if (!activeOrder.value?.can_pay || !activeOrder.value?.redirect_url) return
  window.location.assign(activeOrder.value.redirect_url)
}

function startNewOnlineOrder() {
  if (onlineBusy.value || !onlineEnabled.value) return
  if (!quote.value) {
    onlineError.value = `充值积分需在 ${onlineMinPoints.value.toFixed(2)} 至 ${onlineMaxPoints.value.toFixed(2)} 积分之间，最多两位小数`
    return
  }
  stopOnlinePolling()
  orderSelection++
  if (activeOrder.value) requestKeyFor = idempotencyForPayload()
  checkoutDraft.value = { ...quote.value, paymentType: onlinePaymentType.value }
  activeOrder.value = null
  onlineError.value = ''
  onlineDialogVisible.value = true
}

function selectOnlineOrder(row: Row) {
  orderSelection++
  activeOrder.value = row
  onlineError.value = ''
  onlineDialogVisible.value = true
  void refreshOnlineOrder(row.order_no)
  startOnlinePolling()
}

onBeforeMount(async () => {
  if (props.channel !== 'online') return
  await loadOnlineOrders()
  if (!alive) return
  const orderNo = String(route.query.recharge_order || '').trim()
  if (orderNo) {
    await refreshOnlineOrder(orderNo)
    if (!alive) return
    onlineDialogVisible.value = true
  }
})
onBeforeUnmount(stopOnlinePolling)

async function redeem() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const { codes } = parseCdkInput(input.value, mode.value === 'batch')
    const remaining = new Set(codes)
    progress.value = `正在兑换 0 / ${codes.length}`
    const outcome = await redeemCdkBatch(codes, (value: string) => post('/agent/cdks/redeem', { code: value }), (item: Row, completed: Row[]) => {
      if (item.status === 'success') remaining.delete(codes[item.index - 1])
      input.value = [...remaining].join('\n')
      results.value.push(item)
      progress.value = `已处理 ${completed.filter(row => row.status !== 'unprocessed').length} / ${codes.length}`
    }, () => alive)
    if (!alive) return
    input.value = outcome.retryCodes.join('\n')
    const repeated = outcome.results.filter((row: Row) => row.status === 'success' && row.data?.idempotent === true).length
    const success = outcome.results.filter((row: Row) => row.status === 'success' && row.data?.idempotent !== true).length
    const failed = outcome.results.filter((row: Row) => ['failed', 'uncertain'].includes(row.status)).length
    const pending = outcome.results.filter((row: Row) => row.status === 'unprocessed').length
    progress.value = `本次兑换 ${success} 张 · 已兑换 ${repeated} 张（未重复入账） · 失败或待确认 ${failed} 张 · 未处理 ${pending} 张${outcome.retryCodes.length ? '。输入框已保留待处理卡密。' : ''}`
    emit('redeemed')
  } catch (cause: any) { error.value = cause.message || '兑换未完成' }
  finally { busy.value = false }
}

function resultText(row: Row) {
  const view = row.data ? cdkRedemptionView(row.data) : null
  return view ? (view.product ? view.label : row.data?.idempotent === true ? view.message : view.lines[0]) : row.message
}
async function openDetail(row: Row) {
  error.value = ''
  try {
    const id = row.data?.id
    const value = id ? (await request(`/agent/cdks/redemptions/${encodeURIComponent(id)}`)).item : row.data
    if (!value) throw new Error('兑换记录暂不可用，请稍后重试')
    detail.value = cdkRedemptionView({ ...value, ...(id ? { idempotent: true } : {}) })
  } catch (cause: any) { error.value = cause.message || '兑换详情读取失败' }
}
</script>

<template>
  <section class="card-redemption" :class="{ 'recharge-only': props.channel === 'online' }" :aria-label="props.channel === 'online' ? '在线充值' : 'CDK 兑换'">
    <template v-if="props.channel === 'online'">
    <el-skeleton v-if="onlineLoading" :rows="3" animated />
    <el-alert v-else-if="onlineLoadError" :title="onlineLoadError" type="error" :closable="false" show-icon>
      <el-button link type="primary" @click="loadOnlineOrders">重试</el-button>
    </el-alert>
    <section v-else-if="onlineEnabled || onlineOrders.length" class="online-recharge" aria-labelledby="online-recharge-title">
      <div class="recharge-metrics" aria-label="充值概览">
        <article class="recharge-metric"><span>可用积分</span><strong>{{ props.account ? money(props.account.balance_minor).replace(' 积分', '') : '--' }}<small>积分</small></strong><p>{{ props.account?.level_name || '账户余额' }}</p></article>
        <article class="recharge-metric"><span>累计充值</span><strong>{{ props.account?.level_progress ? money(props.account.level_progress.total_recharge_minor).replace(' 积分', '') : '--' }}<small>积分</small></strong><p>已入账充值</p></article>
        <article class="recharge-metric"><span>充值手续费</span><strong>{{ onlineFeePercent }}<small>%</small></strong><p>按当前充值金额计算</p></article>
        <article class="recharge-metric"><span>单笔上限</span><strong>{{ onlineMaxPoints.toLocaleString() }}<small>积分</small></strong><p>最低 {{ onlineMinPoints.toLocaleString() }} 积分</p></article>
      </div>
      <form v-if="onlineEnabled" class="recharge-workbench" @submit.prevent="startNewOnlineOrder">
        <section class="workbench-amount" aria-label="选择充值积分">
          <div class="field-heading"><h2 id="online-recharge-title">选择充值积分</h2><el-icon><Wallet /></el-icon></div>
          <div class="amount-options" aria-label="快捷金额">
            <button v-for="amount in quickAmounts" :key="amount" type="button" :class="{ 'is-selected': Number(onlineAmount) === amount }" :aria-pressed="Number(onlineAmount) === amount" :disabled="onlineBusy" @click="onlineAmount = amount">
              <strong>{{ amount.toLocaleString() }}</strong><span>积分</span><el-icon v-if="Number(onlineAmount) === amount"><Check /></el-icon>
            </button>
          </div>
          <label for="online-recharge-amount" class="custom-amount-label">自定义积分</label>
          <div class="amount-input-wrap">
            <el-input-number id="online-recharge-amount" v-model="onlineAmount" :min="onlineMinPoints" :max="onlineMaxPoints" :precision="2" :step="1" :disabled="onlineBusy" controls-position="right" aria-label="充值积分" />
            <span>积分</span>
          </div>
          <p class="amount-limit">单笔 {{ onlineMinPoints.toLocaleString() }} 至 {{ onlineMaxPoints.toLocaleString() }} 积分</p>
        </section>
        <section class="workbench-settlement" aria-label="订单结算">
          <div class="field-heading"><h2>订单结算</h2><span class="settlement-currency">人民币结算</span></div>
          <dl class="checkout-breakdown">
            <div><dt>到账积分</dt><dd>{{ quote?.amount ?? '--' }} <small>积分</small></dd></div>
            <div><dt>手续费（{{ onlineFeePercent }}%）</dt><dd>{{ onlineFeeAmount }} <small>元</small></dd></div>
            <div class="checkout-total"><dt>实付金额</dt><dd>{{ onlinePaymentAmount }} <small>元</small></dd></div>
          </dl>
          <h3 class="payment-method-title">支付方式</h3>
          <div class="payment-methods" aria-label="支付方式">
            <button v-for="payment in paymentOptions" :key="payment.value" type="button" class="payment-method" :class="{ 'is-selected': onlinePaymentType === payment.value }" :aria-pressed="onlinePaymentType === payment.value" :disabled="onlineBusy" @click="onlinePaymentType = payment.value">
              <span class="payment-mark" :class="`payment-mark--${payment.value}`">{{ payment.mark }}</span>
              <span>{{ payment.label }}</span><el-icon v-if="onlinePaymentType === payment.value" class="payment-check"><Check /></el-icon>
            </button>
          </div>
          <el-alert v-if="onlineError && !onlineDialogVisible" :title="onlineError" type="error" :closable="false" show-icon />
          <el-button class="create-payment-button" type="primary" native-type="submit" :disabled="onlineBusy || !quote" :icon="CreditCard">立即充值 · {{ onlinePaymentAmount }} 元</el-button>
        </section>
      </form>
      <el-alert v-else title="在线充值暂不可用，历史订单仍可查看" type="info" :closable="false" />
      <el-dialog v-model="onlineDialogVisible" width="480px" class="online-recharge-dialog" align-center destroy-on-close :close-on-click-modal="!onlineBusy" :close-on-press-escape="!onlineBusy" :show-close="!onlineBusy">
        <template #header>
          <div class="recharge-dialog-header">
            <div>
              <span class="section-kicker">{{ activeOrder ? '充值订单' : '订单确认' }}</span>
              <h3>{{ activeOrder ? '充值详情' : '确认充值信息' }}</h3>
            </div>
          </div>
        </template>
        <template v-if="!activeOrder && checkoutDraft">
          <form class="online-form" @submit.prevent="createOnlineOrder">
            <section class="online-summary" aria-label="充值结算">
              <div><span>到账积分</span><strong>{{ checkoutDraft.amount }} 积分</strong></div>
              <div><span>手续费（{{ checkoutDraft.feePercent }}%）</span><strong>{{ checkoutDraft.fee }} 元</strong></div>
              <div><span>支付方式</span><strong>{{ checkoutDraft.paymentType === 'alipay' ? '支付宝' : '微信支付' }}</strong></div>
              <div class="summary-total"><span>实付金额</span><strong>{{ checkoutDraft.payment }} 元</strong></div>
            </section>
            <el-alert v-if="onlineError" :title="onlineError" type="error" :closable="false" show-icon />
            <div class="confirmation-actions"><el-button :disabled="onlineBusy" @click="onlineDialogVisible = false">返回修改</el-button><el-button type="primary" native-type="submit" :loading="onlineBusy" :icon="CreditCard">确认充值</el-button></div>
          </form>
        </template>
        <template v-else-if="activeOrder">
          <section class="payment-result" aria-label="充值订单状态">
            <div class="result-status">
              <el-icon :class="activeOrder.status === 'paid' ? 'is-success' : 'is-pending'"><CircleCheck v-if="activeOrder.status === 'paid'" /><CreditCard v-else /></el-icon>
              <div><strong>{{ activeOrder.status === 'paid' ? '充值已到账' : activeOrder.status_label }}</strong><span>{{ activeOrder.status === 'paid' ? '积分已加入会员账户' : activeOrder.status === 'pending' ? '等待付款' : activeOrder.status === 'reconciling' ? '支付结果待管理员核对' : activeOrder.status === 'expired' ? '支付窗口已关闭' : '本次支付未完成' }}</span></div>
            </div>
            <div class="result-amount"><strong>{{ activeOrder.credited_amount || activeOrder.amount }} 积分</strong><span>{{ activeOrder.status === 'paid' ? '已到账' : '充值积分' }}</span></div>
            <dl class="result-details">
              <div><dt>订单号</dt><dd>{{ activeOrder.order_no }}</dd></div>
              <div v-if="activeOrder.debt_offset_minor"><dt>充值积分</dt><dd>{{ activeOrder.amount }} 积分</dd></div>
              <div v-if="activeOrder.debt_offset_minor"><dt>抵扣佣金欠款</dt><dd>{{ activeOrder.debt_offset }} 积分</dd></div>
              <div><dt>手续费（{{ Number(activeOrder.fee_rate_percent ?? onlineFeePercent).toFixed(2) }}%）</dt><dd>{{ activeOrder.fee_amount || '0.00' }} 元</dd></div>
              <div><dt>实际支付</dt><dd>{{ activeOrder.payment_amount || activeOrder.amount }} 元</dd></div>
            </dl>
            <p v-if="activeOrder.status === 'pending' && activeOrder.expires_at" class="result-note">订单有效期至 {{ time(activeOrder.expires_at) }}</p>
            <el-alert v-if="onlineError" :title="onlineError" type="error" :closable="false" show-icon />
            <div class="result-actions">
              <el-button v-if="activeOrder.can_pay" type="primary" @click="openOnlinePayment"><el-icon><ArrowRight /></el-icon>去支付</el-button>
              <el-button :loading="onlineRefreshing" @click="refreshOnlineOrder()"><el-icon><RefreshRight /></el-icon>刷新状态</el-button>
              <el-button v-if="onlineEnabled" link type="primary" @click="startNewOnlineOrder">重新发起充值</el-button>
            </div>
          </section>
        </template>
      </el-dialog>
      <div v-if="onlineOrders.length" class="online-history" aria-label="最近充值">
        <div class="history-heading"><h2>最近充值</h2><small>最近 {{ Math.min(onlineOrders.length, 20) }} 笔</small></div>
        <table class="recharge-record-table">
          <thead><tr><th>时间 / 订单号</th><th>充值积分</th><th>支付金额</th><th>状态</th><th><span class="sr-only">操作</span></th></tr></thead>
          <tbody><tr v-for="row in onlineOrders" :key="row.order_no">
            <td class="record-identity"><time>{{ time(row.created_at) }}</time><span>{{ row.order_no }}</span></td>
            <td data-label="充值积分"><strong>{{ row.amount }}</strong><small> 积分</small></td>
            <td data-label="支付金额"><strong>{{ row.payment_amount || row.amount }}</strong><small> 元 · {{ row.status === 'paid' ? '实付' : '应付' }}</small></td>
            <td><el-tag :type="row.status === 'paid' ? 'success' : ['pending', 'reconciling'].includes(row.status) ? 'warning' : row.status === 'failed' ? 'danger' : 'info'" effect="light">{{ row.status_label }}</el-tag></td>
            <td class="record-action"><el-button link type="primary" :aria-label="`查看充值订单 ${row.order_no}`" @click="selectOnlineOrder(row)">查看<el-icon><ArrowRight /></el-icon></el-button></td>
          </tr></tbody>
        </table>
      </div>
      <el-empty v-else description="暂无在线充值记录" :image-size="64" />
    </section>
    <el-empty v-if="!onlineLoading && !onlineLoadError && !onlineEnabled && !onlineOrders.length" description="在线充值暂未配置" />
    </template>
    <template v-else>
      <header><div><h2 id="card-redemption-title">CDK 兑换</h2></div><el-segmented v-model="mode" :options="[{ label: '单张兑换', value: 'single' }, { label: '批量兑换', value: 'batch' }]" :disabled="busy" aria-label="兑换方式" @change="changeMode" /></header>
      <form class="cdk-entry-form" @submit.prevent="redeem">
        <label for="unified-card-code">卡密</label>
        <el-input id="unified-card-code" v-model="input" :type="mode === 'batch' ? 'textarea' : 'password'" :show-password="mode === 'single'" :rows="6" :disabled="busy" :placeholder="mode === 'batch' ? '每行一张卡密，最多 20 张' : '请输入完整卡密'" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="卡密" />
        <p v-if="mode === 'batch'" class="redemption-count">{{ count }}</p>
        <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
        <el-button type="primary" native-type="submit" :loading="busy" :icon="Tickets">确认兑换</el-button>
      </form>
      <p v-if="progress" class="redemption-progress" role="status" aria-live="polite">{{ progress }}</p>
      <ol v-if="results.length" class="redemption-results"><li v-for="(row, index) in results" :key="index" :data-status="row.status"><span>{{ row.index }}. {{ row.maskedCode }}</span><span>{{ resultText(row) }}</span><el-button v-if="row.status === 'success'" size="small" @click="openDetail(row)">查看详情</el-button></li></ol>
      <ResultDrawer :result="detail" title="兑换详情" @close="detail = null" />
    </template>
  </section>
</template>

<style scoped>
.card-redemption { padding: 20px 0 28px; margin-bottom: 18px; border-bottom: 1px solid var(--el-border-color-light); }
.card-redemption.recharge-only { padding-top: 0; border-bottom: 0; }
.online-recharge { padding: 0 0 26px; margin-bottom: 24px; border-bottom: 1px solid var(--el-border-color-light); }
.online-heading { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 18px; }
.section-kicker { color: var(--el-color-primary); font-size: 11px; letter-spacing: 0; text-transform: uppercase; }
.online-recharge h2 { margin: 5px 0 0; font-size: 20px; }
.online-heading p { margin: 7px 0 0; color: var(--el-text-color-secondary); font-size: 12px; }
.online-entry { display: flex; justify-content: space-between; align-items: center; gap: 20px; padding: 20px 0; }
.online-entry-copy { min-width: 0; }
.online-entry-copy h2 { margin: 5px 0 0; }
.online-entry-copy p { margin: 7px 0 0; color: var(--el-text-color-secondary); font-size: 12px; }
.online-entry-actions { display: flex; align-items: center; gap: 12px; flex-shrink: 0; }
.entry-order-status { display: flex; align-items: center; gap: 8px; margin-top: 12px; color: #52677b; font-size: 12px; }
.online-recharge-dialog :deep(.el-dialog) { overflow: hidden; border-radius: 12px; }
.online-recharge-dialog :deep(.el-dialog__header) { margin-right: 0; padding: 22px 24px 18px; border-bottom: 1px solid var(--el-border-color-lighter); }
.online-recharge-dialog :deep(.el-dialog__headerbtn) { top: 20px; right: 20px; }
.online-recharge-dialog :deep(.el-dialog__body) { padding: 20px 24px 24px; }
.recharge-dialog-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; padding-right: 24px; }
.recharge-dialog-header h3 { margin: 5px 0 0; color: var(--el-text-color-primary); font-size: 22px; line-height: 1.25; }
.recharge-dialog-header p { margin: 7px 0 0; color: var(--el-text-color-regular); font-size: 13px; line-height: 1.5; }
.online-form { display: grid !important; justify-items: stretch !important; width: 100%; max-width: none !important; gap: 20px; }
.checkout-amount, .checkout-payment { display: grid; gap: 12px; }
.field-heading { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 8px 12px; }
.field-heading strong { color: var(--el-text-color-primary); font-size: 15px; }
.field-heading small { color: var(--el-text-color-regular); font-size: 12px; }
.amount-input-wrap { display: flex; align-items: center; gap: 10px; }
.amount-input-wrap > .el-input-number { flex: 1; min-width: 0; }
.amount-input-wrap > .el-input-number :deep(.el-input__wrapper) { min-height: 54px; padding-inline: 14px; box-shadow: 0 0 0 1px var(--el-border-color) inset; }
.amount-input-wrap > .el-input-number :deep(.el-input__inner) { color: var(--el-text-color-primary); font-size: 24px; font-weight: 650; text-align: left; }
.amount-input-wrap > span { color: #32b58f; font-size: 15px; font-weight: 700; }
.quick-amounts { display: grid; gap: 9px; }
.quick-amounts > span { color: var(--el-text-color-regular); font-size: 12px; }
.quick-amount-list { display: flex; flex-wrap: wrap; gap: 7px; }
.quick-amounts button { min-width: 64px; padding: 8px 10px; border: 1px solid var(--el-border-color); border-radius: 6px; color: var(--el-text-color-regular); background: transparent; font: inherit; font-size: 12px; cursor: pointer; transition: border-color 140ms ease, color 140ms ease, background-color 140ms ease; }
.quick-amounts button:hover, .quick-amounts button.is-selected { border-color: #177d65; color: #177d65; background: #edf8f3; }
.quick-amounts button:disabled { cursor: not-allowed; opacity: .55; }
.payment-methods { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.payment-method { display: flex; align-items: center; gap: 9px; min-height: 50px; padding: 10px 12px; border: 1px solid var(--el-border-color); border-radius: 8px; color: var(--el-text-color-regular); background: var(--el-fill-color-lighter); font: inherit; font-size: 14px; font-weight: 600; cursor: pointer; transition: border-color 140ms ease, box-shadow 140ms ease, background-color 140ms ease; }
.payment-method:hover, .payment-method.is-selected { border-color: #177d65; background: #f2fbf7; box-shadow: 0 0 0 2px rgba(23, 125, 101, .09); }
.payment-method:disabled { cursor: not-allowed; opacity: .55; }
.payment-mark { display: inline-grid; place-items: center; width: 24px; height: 24px; border-radius: 6px; color: #fff; font-size: 12px; font-weight: 700; }
.payment-mark--alipay { background: #1683d8; }
.payment-mark--wxpay { background: #25ad67; }
.payment-check { margin-left: auto; color: #177d65; font-size: 18px; font-weight: 800; line-height: 1; }
.online-summary { display: grid; gap: 10px; padding: 14px 0 2px; }
.online-summary > div { display: flex; justify-content: space-between; gap: 12px; color: var(--el-text-color-regular); font-size: 13px; line-height: 1.45; }
.online-summary strong { color: var(--el-text-color-primary); font-size: 14px; font-variant-numeric: tabular-nums; }
.online-summary .summary-total { align-items: baseline; margin-top: 3px; padding-top: 14px; border-top: 1px solid var(--el-border-color-lighter); color: var(--el-text-color-primary); font-size: 14px; font-weight: 700; }
.online-summary .summary-total strong { color: #32b58f; font-size: 28px; line-height: 1.1; }
.create-payment-button { width: 100%; min-height: 42px; }
.payment-result { display: grid; gap: 18px; }
.result-status { display: flex; align-items: center; gap: 12px; }
.result-status > .el-icon { width: 34px; height: 34px; font-size: 30px; }
.result-status > .is-success { color: #177d65; }
.result-status > .is-pending { color: #b7791f; }
.result-status strong, .result-status span { display: block; }
.result-status strong { color: var(--el-text-color-primary); font-size: 17px; }
.result-status span { margin-top: 4px; color: var(--el-text-color-secondary); font-size: 12px; }
.result-amount { display: flex; align-items: baseline; gap: 8px; padding: 16px 0; border-top: 1px solid var(--el-border-color-lighter); border-bottom: 1px solid var(--el-border-color-lighter); }
.result-amount strong { color: #177d65; font-size: 28px; font-variant-numeric: tabular-nums; }
.result-amount span { color: var(--el-text-color-secondary); font-size: 12px; }
.result-details { display: grid; gap: 9px; margin: 0; }
.result-details div { display: flex; justify-content: space-between; gap: 14px; font-size: 12px; }
.result-details dt { color: var(--el-text-color-secondary); }
.result-details dd { margin: 0; color: var(--el-text-color-primary); font-variant-numeric: tabular-nums; text-align: right; overflow-wrap: anywhere; }
.result-note { margin: -4px 0 0; color: var(--el-text-color-secondary); font-size: 12px; line-height: 1.6; }
.result-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.online-history { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--el-border-color-lighter); }
.history-heading { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 8px; color: var(--el-text-color-regular); font-size: 12px; }
.history-heading small { color: var(--el-text-color-secondary); }
.online-order-row { display: grid; grid-template-columns: minmax(160px, 1fr) 90px minmax(155px, .8fr) auto; align-items: center; gap: 12px; padding: 12px 0; border-top: 1px solid var(--el-border-color-lighter); }
.online-order-row > div:first-child { display: grid; gap: 3px; min-width: 0; }
.online-order-row strong { color: var(--el-text-color-primary); font-size: 14px; font-variant-numeric: tabular-nums; }
.online-order-row span, .online-order-row time { color: var(--el-text-color-secondary); font-size: 11px; overflow-wrap: anywhere; }
.order-row-actions { display: flex; justify-content: flex-end; gap: 4px; }
.card-redemption header { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; margin-bottom: 18px; }
.card-redemption h2 { margin: 0; font-size: 18px; }
.card-redemption header p, .redemption-count, .redemption-progress { margin: 8px 0 0; color: var(--el-text-color-secondary); font-size: 13px; }
.card-redemption form { display: grid; justify-items: start; gap: 12px; max-width: 740px; }
.card-redemption form label { font-size: 13px; }
.recharge-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin: 8px 0 18px; }
.recharge-metric { --metric: #2387bc; position: relative; min-width: 0; padding: 16px 18px; border: 1px solid var(--el-border-color-lighter); border-radius: 8px; background: var(--el-bg-color); overflow: hidden; animation: recharge-enter .4s both; }
.recharge-metric::before { content: ''; position: absolute; inset: 16px auto 16px 0; width: 3px; background: var(--metric); }
.recharge-metric:nth-child(2) { --metric: #189173; }
.recharge-metric:nth-child(3) { --metric: #b78128; }
.recharge-metric:nth-child(4) { --metric: #79828e; }
.recharge-metric > span, .recharge-metric p { color: var(--el-text-color-regular); font-size: 12px; }
.recharge-metric > strong { display: flex; align-items: baseline; flex-wrap: wrap; gap: 5px; margin: 10px 0 8px; font-size: 24px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.recharge-metric small { font-size: 12px; font-weight: 400; color: var(--el-text-color-secondary); }
.recharge-metric p { margin: 0; }
.card-redemption form.recharge-workbench { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); justify-items: stretch; gap: 0; max-width: none; border-block: 1px solid var(--el-border-color); background: var(--el-bg-color); animation: recharge-enter .5s both; }
.workbench-amount, .workbench-settlement { min-width: 0; padding: 24px; }
.workbench-amount { border-right: 1px solid var(--el-border-color-lighter); }
.workbench-settlement { display: flex; flex-direction: column; background: var(--el-fill-color-lighter); }
.recharge-workbench h2 { font-size: 15px; margin: 0; }
.settlement-currency { color: var(--el-color-success); font-size: 11px; }
.amount-options { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin: 20px 0; }
.amount-options button { position: relative; display: grid; place-content: center; gap: 7px; min-width: 0; min-height: 84px; border: 1px solid var(--el-border-color); border-radius: 8px; background: var(--el-fill-color-blank); color: var(--el-text-color-primary); font: inherit; cursor: pointer; transition: border-color .2s, box-shadow .2s, translate .2s; }
.amount-options strong { font-size: 21px; font-variant-numeric: tabular-nums; }
.amount-options span { font-size: 11px; color: var(--el-text-color-regular); }
.amount-options .el-icon { position: absolute; top: 7px; right: 7px; font-size: 13px; }
.amount-options button.is-selected, .amount-options button:hover { border-color: var(--el-color-primary); color: var(--el-color-primary); box-shadow: inset 0 0 0 1px var(--el-color-primary); background: var(--el-color-primary-light-9); }
.amount-options button:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 3px; }
.amount-options button:disabled { cursor: not-allowed; opacity: .6; }
.custom-amount-label { display: block; margin-bottom: 10px; color: var(--el-text-color-regular); }
.amount-limit { font-size: 12px; color: var(--el-text-color-secondary); line-height: 1.6; margin: 12px 0 0; }
.checkout-breakdown { margin: 16px 0 20px; }
.checkout-breakdown > div { display: flex; align-items: baseline; justify-content: space-between; gap: 14px; margin: 12px 0; font-size: 13px; }
.checkout-breakdown dt { color: var(--el-text-color-regular); }
.checkout-breakdown dd { margin: 0; text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.checkout-breakdown small { font-size: 12px; font-weight: 400; }
.checkout-breakdown .checkout-total { padding-top: 18px; margin-top: 18px; border-top: 1px dashed var(--el-border-color); }
.checkout-total dd { color: var(--el-color-primary); font-size: 28px; }
.payment-method-title { font-size: 13px; margin: 0 0 12px; }
.workbench-settlement .payment-methods { margin-bottom: 20px; }
.payment-method:hover, .payment-method.is-selected { color: var(--el-text-color-primary); border-color: var(--el-color-primary); background: var(--el-color-primary-light-9); box-shadow: none; }
.payment-check { color: var(--el-color-primary); }
.workbench-settlement .create-payment-button { margin-top: auto; min-height: 44px; }
.confirmation-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.confirmation-actions .el-button + .el-button { margin-left: 0; }
.online-history { margin-top: 24px; padding: 0; border: 0; }
.history-heading { align-items: center; padding-bottom: 12px; }
.history-heading h2 { font-size: 15px; }
.recharge-record-table { width: 100%; border-collapse: collapse; table-layout: fixed; background: var(--el-bg-color); }
.recharge-record-table th { padding: 11px 14px; font-size: 12px; font-weight: 500; color: var(--el-text-color-secondary); background: var(--el-fill-color-light); text-align: left; }
.recharge-record-table td { padding: 14px; border-bottom: 1px solid var(--el-border-color-lighter); font-size: 13px; overflow-wrap: anywhere; }
.recharge-record-table th:first-child { width: 36%; }
.recharge-record-table th:last-child { width: 65px; }
.recharge-record-table tr:hover td { background: var(--el-fill-color-lighter); }
.recharge-record-table small { font-size: 11px; color: var(--el-text-color-regular); }
.record-identity time, .record-identity span { display: block; }
.record-identity time { font-size: 12px; }
.record-identity span { margin-top: 5px; font-size: 10px; color: var(--el-text-color-secondary); }
.record-action { text-align: right; }
.card-redemption form.cdk-entry-form { max-width: 800px; padding: 22px 0; border-block: 1px solid var(--el-border-color-lighter); }
@keyframes recharge-enter { from { opacity: 0; translate: 0 9px; } to { opacity: 1; translate: 0 0; } }
@media (max-width: 980px) {
  .recharge-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .card-redemption form.recharge-workbench { grid-template-columns: minmax(0, 1fr); }
  .workbench-amount { border-right: 0; border-bottom: 1px solid var(--el-border-color-lighter); }
}
@media (max-width: 560px) {
  .recharge-metric { padding: 13px; }
  .recharge-metric > strong { font-size: 20px; }
  .recharge-metric p { font-size: 11px; }
  .workbench-amount, .workbench-settlement { padding: 18px 14px; }
  .amount-options { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .recharge-record-table thead { display: none; }
  .recharge-record-table, .recharge-record-table tbody { display: block; }
  .recharge-record-table tr { display: grid; grid-template-columns: minmax(0, 1fr) auto; padding: 12px; border-bottom: 1px solid var(--el-border-color); }
  .recharge-record-table td { display: block; padding: 6px 0; border: 0; }
  .recharge-record-table .record-identity { grid-column: 1 / -1; }
  .recharge-record-table td[data-label] { grid-column: 1 / -1; }
  .recharge-record-table td[data-label]::before { content: attr(data-label); display: inline-block; min-width: 88px; color: var(--el-text-color-regular); font-size: 12px; }
}
@media (prefers-reduced-motion: reduce) {
  .recharge-metric, .card-redemption form.recharge-workbench { animation: none; }
  .amount-options button { transition: none; }
}
.redemption-progress { margin-top: 20px; }
.redemption-results { list-style: none; padding: 0; margin: 12px 0 0; }
.redemption-results li { display: grid; grid-template-columns: minmax(100px, .7fr) minmax(0, 2fr) auto; gap: 16px; align-items: center; padding: 12px 0; border-top: 1px solid var(--el-border-color-lighter); font-size: 13px; }
.redemption-results span { overflow-wrap: anywhere; }
.redemption-results li[data-status='failed'] span:nth-child(2), .redemption-results li[data-status='uncertain'] span:nth-child(2) { color: var(--el-color-warning-dark-2); }
html.dark .online-recharge-dialog .recharge-dialog-header p,
html.dark .online-recharge-dialog .field-heading small,
html.dark .online-recharge-dialog .quick-amounts > span,
html.dark .online-recharge-dialog .online-summary > div { color: #c4c8d0; }
html.dark .online-recharge-dialog .quick-amounts button:hover,
html.dark .online-recharge-dialog .quick-amounts button.is-selected { border-color: #35b994; color: #dffaf0; background: #163d33; }
html.dark .online-recharge-dialog .payment-method:hover { border-color: #35b994; background: #1a302b; color: #f0f8f5; }
html.dark .online-recharge-dialog .payment-method.is-selected { border-color: #35b994; background: #174b3d; color: #f5fffb; box-shadow: 0 0 0 2px rgba(53, 185, 148, .22); }
html.dark .online-recharge-dialog .payment-check { color: #8ee2c4; }
html.dark .online-recharge-dialog .amount-input-wrap > .el-input-number :deep(.el-input__wrapper) { box-shadow: 0 0 0 1px #6b7078 inset; }
@media (max-width: 560px) { .redemption-results li { grid-template-columns: minmax(0, 1fr) auto; gap: 8px; } .redemption-results span:nth-child(2) { grid-column: 1 / -1; grid-row: 2; } }
@media (max-width: 560px) {
  .online-entry { align-items: flex-start; flex-direction: column; padding: 18px; }
  .online-entry-actions { width: 100%; justify-content: space-between; }
  .online-recharge-dialog :deep(.el-dialog__header), .online-recharge-dialog :deep(.el-dialog__body) { padding-inline: 18px; }
  .online-order-row { grid-template-columns: minmax(0, 1fr) auto; }
  .online-order-row time { grid-column: 1 / -1; }
  .order-row-actions { justify-content: flex-start; }
}
</style>
