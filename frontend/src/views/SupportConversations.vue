<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowLeft, ChatDotRound, CircleCheck, Close, Paperclip, Plus, Promotion, Refresh, Search } from '@element-plus/icons-vue'
import { post, request, type Row } from '../core/api'
import { time as dateTime, money, queryString, stableIdempotencyKey } from '../core/format.mjs'
import BusinessDrawer from '../components/BusinessDrawer.vue'

const props = defineProps<{ member: boolean }>()
const base = computed(() => `${props.member ? '/agent' : '/admin'}/support`)
const items = ref<Row[]>([]), counts = ref<Row>({}), total = ref(0), page = ref(1)
const state = ref('open'), search = ref(''), selected = ref<number | null>(null)
const ticket = ref<Row | null>(null), messages = ref<Row[]>([]), hasMore = ref(false)
const loading = ref(false), conversationLoading = ref(false), sending = ref(false), error = ref('')
const historyLoading = ref(false), thread = ref<HTMLElement>()
const drafts = reactive<Record<number, string>>({})
const outgoing = new Map<number, Map<string, string>>()
const sendErrors = reactive<Record<number, string>>({})
const sendError = computed(() => selected.value ? sendErrors[selected.value] || '' : '')
const draft = computed({ get: () => selected.value ? drafts[selected.value] || '' : '',
  set: value => { if (selected.value) drafts[selected.value] = value } })
const replyStatus = ref('waiting_user')
const newOpen = ref(false), creating = ref(false)
const form = reactive({ order_id: undefined as number | undefined, code: '', reason: '' })
type DraftImage = { id: string; file: File; url: string }
const ticketImages = reactive<Record<number, DraftImage[]>>({})
const replyImages = computed({
  get: () => selected.value ? (ticketImages[selected.value] ||= []) : [],
  set: value => { if (selected.value) ticketImages[selected.value] = value },
})
const intakeImages = ref<DraftImage[]>([])
const fileInput = ref<HTMLInputElement>()
const intakeFileInput = ref<HTMLInputElement>()
const createRequests = new Map<string, string>()
const createError = ref('')
const orderOptions = ref<Row[]>([]), selectedOrder = ref<Row | null>(null), orderLoading = ref(false), orderError = ref('')
const orderSearch = ref(''), nextOrderId = ref<number | null>(null)
const orderDetail = ref<{ type: 'order' | 'agent-order'; id: number } | null>(null)
let orderController: AbortController | undefined
const visibleOrders = computed(() => selectedOrder.value && !orderOptions.value.some(row => row.id === selectedOrder.value?.id)
  ? [selectedOrder.value, ...orderOptions.value] : orderOptions.value)
async function findOrders(query = '', more = false) {
  orderController?.abort()
  const controller = orderController = new AbortController()
  orderLoading.value = true; orderError.value = ''
  if (!more) { orderSearch.value = query; nextOrderId.value = null }
  try {
    const result = await request(`/agent/support/order-options?${queryString({ q: orderSearch.value, before_id: more ? nextOrderId.value : undefined })}`, { signal: controller.signal })
    if (disposed || controller.signal.aborted) return
    orderOptions.value = more ? [...orderOptions.value, ...result.items] : result.items
    nextOrderId.value = result.next_before_id
  } catch (e: any) {
    if (!controller.signal.aborted) { orderError.value = e.message; if (!more) orderOptions.value = [] }
  } finally { if (!controller.signal.aborted) orderLoading.value = false }
}
function chooseOrder(id: number) {
  selectedOrder.value = visibleOrders.value.find(row => row.id === id) || null
  form.code = ''
}
function openNew() {
  if (sending.value || creating.value) return
  newOpen.value = true; void findOrders()
}
function viewOrder(id: number) { orderDetail.value = { type: props.member ? 'agent-order' : 'order', id } }
const openCount = computed(() => ['pending', 'reviewing', 'waiting_user'].reduce((n, key) => n + Number(counts.value[key] || 0), 0))
const statusOptions = computed(() => [
  { label: `待处理 ${openCount.value}`, value: 'open' }, { label: '全部', value: '' },
  { label: props.member ? '待我回复' : '待用户回复', value: 'waiting_user' },
  { label: '已关闭', value: 'closed' },
])
let generation = 0, disposed = false, timer: ReturnType<typeof setTimeout> | undefined
const isOwn = (message: Row) => props.member ? message.sender_type !== 'admin' : message.sender_type === 'admin'
const senderName = (message: Row) => message.sender_type === 'admin' ? '平台客服' : (ticket.value?.requester || '会员')
const statusText = (row: Row) => !props.member && row.status === 'waiting_user' ? '待用户回复' : row.status_label
const visibleMessages = computed(() => {
  const intakeId = Number(ticket.value?.intake?.message_id || 0)
  return messages.value.filter(message => message.id !== intakeId)
})
const imageEndpoint = (ticketId: number, imageId: number) => `${base.value}/${ticketId}/images/${imageId}`
const imageUrls = (images: Row[]) => images.map(image => imageEndpoint(ticket.value!.id, image.id))
const imageSignature = (images: DraftImage[]) => images.map(image => image.id).join('|')
function imageTarget(kind: 'reply' | 'intake') { return kind === 'reply' ? replyImages : intakeImages }
function addFiles(files: FileList | File[], kind: 'reply' | 'intake') {
  if ((kind === 'reply' && sending.value) || (kind === 'intake' && creating.value)) return
  const target = imageTarget(kind)
  for (const file of Array.from(files)) {
    if (target.value.length >= 3) { ElMessage.warning('每条消息最多附带 3 张图片'); break }
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) {
      ElMessage.warning(`${file.name || '图片'}：只支持 PNG、JPG、WebP`)
      continue
    }
    if (file.size > 3 * 1024 * 1024) {
      ElMessage.warning(`${file.name || '图片'}：单张不能超过 3 MB`)
      continue
    }
    target.value.push({ id: stableIdempotencyKey(), file, url: URL.createObjectURL(file) })
  }
}
function removeImage(index: number, kind: 'reply' | 'intake') {
  if ((kind === 'reply' && sending.value) || (kind === 'intake' && creating.value)) return
  const target = imageTarget(kind)
  const image = target.value[index]
  if (image) URL.revokeObjectURL(image.url)
  target.value.splice(index, 1)
}
function clearImages(kind: 'reply' | 'intake') {
  const target = imageTarget(kind)
  target.value.forEach(image => URL.revokeObjectURL(image.url))
  target.value = []
}
function chooseFiles(event: Event, kind: 'reply' | 'intake') {
  const input = event.target as HTMLInputElement
  if (input.files) addFiles(input.files, kind)
  input.value = ''
}
function pasteImages(event: ClipboardEvent, kind: 'reply' | 'intake') {
  const files = Array.from(event.clipboardData?.files || []).filter(file => file.type.startsWith('image/'))
  if (!files.length) return
  event.preventDefault()
  addFiles(files, kind)
}
async function encodeImage(image: DraftImage): Promise<string> {
  return await new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const value = String(reader.result || '')
      const encoded = value.includes(',') ? value.slice(value.indexOf(',') + 1) : value
      encoded ? resolve(encoded) : reject(new Error('图片读取失败'))
    }
    reader.onerror = () => reject(new Error('图片读取失败'))
    reader.readAsDataURL(image.file)
  })
}
async function encodeImages(images: DraftImage[]) {
  return await Promise.all(images.map(async image => ({ content: await encodeImage(image) })))
}
function resetNewForm() {
  form.order_id = undefined; selectedOrder.value = null; form.code = ''; form.reason = ''
  clearImages('intake'); createRequests.clear(); createError.value = ''
}
function moveNewDraftToTicket(ticketId: number): boolean {
  const reason = form.reason.trim()
  const combined = [drafts[ticketId], reason].filter(Boolean).join('\n\n')
  const images = [...ticketImages[ticketId] || [], ...intakeImages.value]
  if (combined.length > 4000 || images.length > 3 || !ticket.value?.can_reply) {
    createError.value = '原工单已有草稿或已结束，本次资料仍保留，请先处理原工单。'
    return false
  }
  drafts[ticketId] = combined
  ticketImages[ticketId] = images
  intakeImages.value = []
  return true
}

async function loadList() {
  if (loading.value) return
  loading.value = true
  try {
    const data = await request(`${base.value}/inbox?${queryString({ page: page.value, state: state.value, q: search.value.trim() })}`)
    if (disposed) return
    items.value = data.items; counts.value = data.counts; total.value = data.total; page.value = data.page
    error.value = ''
  } catch (e: any) { error.value = e.message }
  finally { loading.value = false }
}
async function loadConversation(reset = false) {
  const id = selected.value, own = generation
  if (!id || conversationLoading.value) return
  conversationLoading.value = true
  const atBottom = !thread.value || thread.value.scrollHeight - thread.value.scrollTop - thread.value.clientHeight < 70
  try {
    const data = await request(`${base.value}/${id}/conversation`)
    if (own !== generation || disposed) return
    ticket.value = data.ticket
    if (reset || messages.value.length <= 50) hasMore.value = data.has_more
    messages.value = reset ? data.messages : Array.from(new Map([...messages.value, ...data.messages].map(m => [m.id, m])).values()).sort((a, b) => a.id - b.id)
    error.value = ''
    await nextTick()
    if ((reset || atBottom) && thread.value) thread.value.scrollTop = thread.value.scrollHeight
  } catch (e: any) { if (own === generation) error.value = e.message }
  finally { if (own === generation) conversationLoading.value = false }
}
async function selectTicket(id: number) {
  if (sending.value) return
  generation++; selected.value = id; ticket.value = null; messages.value = []; hasMore.value = false
  conversationLoading.value = false; replyStatus.value = 'waiting_user'
  await loadConversation(true)
}
async function older() {
  const id = selected.value, own = generation, before = messages.value[0]?.id
  if (!id || !before || historyLoading.value) return
  historyLoading.value = true
  const height = thread.value?.scrollHeight || 0
  try {
    const data = await request(`${base.value}/${id}/conversation?before_id=${before}`)
    if (own !== generation) return
    messages.value = Array.from(new Map([...data.messages, ...messages.value].map(m => [m.id, m])).values()).sort((a, b) => a.id - b.id)
    hasMore.value = data.has_more
    await nextTick()
    if (thread.value) thread.value.scrollTop += thread.value.scrollHeight - height
  } catch (e: any) { error.value = e.message }
  finally { historyLoading.value = false }
}
async function send(close = false) {
  const id = selected.value, current = ticket.value
  if (!id || !current?.can_reply || sending.value || (!close && !draft.value.trim() && !replyImages.value.length)) return
  sending.value = true
  if (close) {
    try { await ElMessageBox.confirm('确认问题已处理并关闭此工单？', '关闭工单', { type: 'warning', confirmButtonText: '确认关闭', cancelButtonText: '取消' }) }
    catch { sending.value = false; return }
  }
  const body = draft.value.trim() || (close ? '问题已处理，关闭工单。' : '')
  const signature = JSON.stringify([body, close, props.member ? null : replyStatus.value, imageSignature(replyImages.value)])
  if (!outgoing.has(id)) outgoing.set(id, new Map())
  const keys = outgoing.get(id)!
  if (!keys.has(signature)) keys.set(signature, stableIdempotencyKey())
  try {
    const images = await encodeImages(replyImages.value)
    await post(`${base.value}/${id}/messages`, { body, close, status: props.member ? null : replyStatus.value,
      revision: current.revision, client_key: keys.get(signature), images })
    drafts[id] = ''; clearImages('reply'); outgoing.delete(id)
    sendErrors[id] = ''
    await loadConversation(); await loadList()
    await nextTick()
    if (thread.value) thread.value.scrollTop = thread.value.scrollHeight
  } catch (e: any) {
    sendErrors[id] = `${e.message}；文字和图片已保留。`
    if (e.status === 409) await loadConversation()
  } finally { sending.value = false }
}
async function create() {
  if (!form.order_id || (!form.reason.trim() && !intakeImages.value.length) || creating.value) return
  creating.value = true
  try {
    const signature = JSON.stringify([form.order_id, form.code.trim(), form.reason.trim(), imageSignature(intakeImages.value)])
    if (!createRequests.has(signature)) createRequests.set(signature, stableIdempotencyKey())
    const result = await post('/agent/support', {
      ...form, reason: form.reason.trim(), client_key: createRequests.get(signature), images: await encodeImages(intakeImages.value),
    })
    const isExisting = result.existing === true
    const shouldMoveDraft = isExisting && result.idempotent !== true
    state.value = 'open'; page.value = 1
    await loadList(); await selectTicket(result.ticket_id)
    if (shouldMoveDraft && !moveNewDraftToTicket(result.ticket_id)) return
    newOpen.value = false
    resetNewForm()
    ElMessage.success(shouldMoveDraft ? '已打开原工单，未发送内容已放入回复框' : result.message)
  } catch (e: any) { createError.value = `${e.message}；文字和图片已保留。` }
  finally { creating.value = false }
}
async function filter() { page.value = 1; await loadList() }
async function changePage(value: number) { page.value = value; await loadList() }
async function refresh() { await loadList(); await loadConversation() }
async function poll() {
  if (disposed) return
  if (!document.hidden && !sending.value && !newOpen.value) await refresh()
  if (!disposed) timer = setTimeout(poll, 10000)
}
onMounted(async () => { await loadList(); if (!disposed) timer = setTimeout(poll, 10000) })
onBeforeUnmount(() => {
  disposed = true; generation++; clearTimeout(timer); orderController?.abort()
  Object.values(ticketImages).flat().forEach(image => URL.revokeObjectURL(image.url))
  clearImages('intake')
})
</script>

<template>
  <section class="support-workspace" aria-label="售后会话">
    <div class="support-toolbar">
      <el-input v-model="search" placeholder="搜索工单、订单或消息" aria-label="搜索工单" :prefix-icon="Search" clearable @keyup.enter="filter" @clear="filter" />
      <el-select v-model="state" aria-label="工单状态" @change="filter"><el-option v-for="option in statusOptions" :key="option.value" :label="option.label" :value="option.value" /></el-select>
      <span class="toolbar-spacer" />
      <el-tooltip content="刷新工单"><el-button :icon="Refresh" :loading="loading" aria-label="刷新工单" @click="refresh" /></el-tooltip>
      <el-button v-if="member" type="primary" :icon="Plus" :disabled="sending || creating" @click="openNew">提交工单</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="support-error" />
    <div class="support-columns" :class="{ 'has-selection': selected }">
      <aside class="ticket-inbox" aria-label="工单列表" v-loading="loading">
        <div class="inbox-meta"><strong>工单</strong><span>{{ total }} 条</span></div>
        <div class="ticket-list">
          <button v-for="item in items" :key="item.id" class="ticket-row" :class="{ selected: selected === item.id }" :disabled="sending" :aria-pressed="selected === item.id" @click="selectTicket(item.id)">
            <span class="ticket-row-top"><strong>#{{ item.id }}</strong><span class="ticket-status" :class="item.status">{{ statusText(item) }}</span></span>
            <span class="ticket-subject">{{ item.reason || '图片申请' }}</span>
            <span class="ticket-preview">{{ item.last_sender === 'admin' ? '客服：' : '' }}{{ item.preview }}</span>
            <span class="ticket-row-bottom"><span>订单 #{{ item.order_id || '-' }}</span><time>{{ dateTime(item.updated_at) }}</time></span>
          </button>
          <el-empty v-if="!loading && !items.length" description="暂无工单" :image-size="72" />
        </div>
        <el-pagination small :current-page="page" :page-size="20" :total="total" layout="prev, pager, next" :pager-count="5" @current-change="changePage" />
      </aside>
      <section class="ticket-conversation" aria-label="工单对话" v-loading="conversationLoading && !ticket">
        <template v-if="ticket">
          <header class="conversation-header">
            <el-button class="back-to-inbox" :icon="ArrowLeft" aria-label="返回工单列表" :disabled="sending" @click="selected = null" />
            <div class="conversation-heading"><strong>工单 #{{ ticket.id }}<span class="ticket-status" :class="ticket.status">{{ statusText(ticket) }}</span></strong><small>{{ ticket.requester || '我的工单' }} · 订单 #{{ ticket.order_id || '-' }}<span v-if="ticket.code"> · {{ ticket.code }}</span></small></div>
            <el-button v-if="ticket.order_id" text type="primary" @click="viewOrder(ticket.order_id)">查看订单</el-button>
            <el-button v-if="ticket.can_reply" :icon="CircleCheck" :disabled="sending" @click="send(true)">关闭工单</el-button>
          </header>
          <div ref="thread" class="message-history" aria-label="消息记录" aria-live="polite">
          <section v-if="ticket.intake" class="intake-card" aria-label="工单申请资料">
            <div class="intake-heading"><div><span class="section-kicker">申请资料</span><strong>{{ ticket.intake.order_no || `工单 #${ticket.id}` }}</strong></div><time>{{ dateTime(ticket.intake.created_at) }}</time></div>
            <dl class="intake-facts"><div v-if="ticket.intake.products"><dt>商品</dt><dd>{{ ticket.intake.products }}</dd></div><div v-if="ticket.code"><dt>相关卡密</dt><dd class="mono">{{ ticket.code }}</dd></div></dl>
            <p v-if="ticket.intake.body" class="intake-body">{{ ticket.intake.body }}</p>
            <div v-if="ticket.intake.images?.length" class="image-grid">
              <el-image v-for="(image, index) in ticket.intake.images" :key="image.id" :src="imageEndpoint(ticket.id, image.id)" alt="申请图片" fit="contain" :preview-src-list="imageUrls(ticket.intake.images)" :initial-index="Number(index)" preview-teleported><template #error><span class="image-error">图片暂不可用</span></template></el-image>
            </div>
          </section>
            <div v-if="hasMore" class="older-messages"><el-button text :loading="historyLoading" @click="older">加载更早消息</el-button></div>
            <article v-for="message in visibleMessages" :key="message.id" class="conversation-message" :class="{ own: isOwn(message), legacy: message.kind === 'legacy' }">
              <div class="message-meta"><strong>{{ senderName(message) }}</strong><time>{{ dateTime(message.created_at) }}</time><span v-if="message.kind === 'legacy'">历史记录</span></div>
              <p v-if="message.body">{{ message.body }}</p>
              <div v-if="message.images?.length" class="image-grid message-images">
                <el-image v-for="(image, index) in message.images" :key="image.id" :src="imageEndpoint(ticket.id, image.id)" alt="会话图片" fit="contain" :preview-src-list="imageUrls(message.images)" :initial-index="Number(index)" preview-teleported><template #error><span class="image-error">图片暂不可用</span></template></el-image>
              </div>
              <small v-if="message.status_after === 'closed'">工单已关闭</small>
            </article>
          </div>
          <footer v-if="ticket.can_reply" class="reply-composer">
            <el-alert v-if="sendError" :title="sendError" type="error" :closable="false" class="draft-error" />
            <el-input v-model="draft" type="textarea" aria-label="回复内容" placeholder="回复内容" :rows="3" :maxlength="4000" show-word-limit :disabled="sending" resize="none" @paste="pasteImages($event, 'reply')" />
            <div v-if="replyImages.length" class="draft-images">
              <div v-for="(image, index) in replyImages" :key="image.id" class="draft-image"><el-image :src="image.url" :alt="image.file.name" fit="contain" :preview-src-list="replyImages.map(item => item.url)" :initial-index="index" preview-teleported /><el-button text circle :icon="Close" aria-label="移除图片" :disabled="sending" @click="removeImage(index, 'reply')" /></div>
            </div>
            <div class="composer-actions">
              <div class="composer-tools">
                <input ref="fileInput" class="file-input" type="file" accept="image/png,image/jpeg,image/webp" multiple @change="chooseFiles($event, 'reply')" />
                <el-tooltip content="添加图片"><el-button :icon="Paperclip" aria-label="添加图片" :disabled="sending" @click="fileInput?.click()" /></el-tooltip>
                <span class="composer-caption">PNG / JPG / WebP，单张不超过 3 MB</span>
              </div>
              <el-select v-if="!member" v-model="replyStatus" aria-label="回复后的状态" :disabled="sending">
                <el-option label="待用户回复" value="waiting_user" /><el-option label="处理中" value="reviewing" /><el-option label="已驳回" value="rejected" />
              </el-select><span v-else class="composer-caption">平台客服</span>
              <el-button type="primary" :icon="sendError ? Refresh : Promotion" :loading="sending" :disabled="!draft.trim() && !replyImages.length" @click="send()">{{ sendError ? '重试发送' : '发送' }}</el-button>
            </div>
          </footer>
          <footer v-else class="conversation-ended"><el-icon><CircleCheck /></el-icon><span>{{ statusText(ticket) }}</span><el-button v-if="member" text @click="openNew">新建工单</el-button></footer>
        </template>
        <div v-else class="conversation-placeholder"><el-icon :size="36"><ChatDotRound /></el-icon><strong>{{ selected ? '正在读取工单' : '选择工单' }}</strong></div>
      </section>
    </div>
    <el-dialog v-model="newOpen" title="提交售后工单" width="min(520px, 94vw)" align-center :close-on-click-modal="false" :close-on-press-escape="!creating" :show-close="!creating">
      <el-alert v-if="createError" :title="createError" type="error" :closable="false" class="draft-error" />
      <el-form label-position="top" @submit.prevent="create">
        <el-form-item label="选择订单" required>
          <el-select v-model="form.order_id" filterable remote :remote-method="findOrders" :loading="orderLoading" :disabled="creating" aria-label="选择订单" placeholder="搜索订单号或商品名称" style="width: 100%" @change="chooseOrder">
            <el-option v-for="order in visibleOrders" :key="order.id" :value="order.id" :label="`${order.order_no} · ${order.product_names}`" />
            <template #footer><el-button v-if="nextOrderId" text :loading="orderLoading" @click="findOrders(orderSearch, true)">加载更多订单</el-button></template>
          </el-select>
          <span v-if="orderError" class="error-text">{{ orderError }}</span>
        </el-form-item>
        <dl v-if="selectedOrder" class="support-order-summary"><div><dt>商品</dt><dd>{{ selectedOrder.product_names }}</dd></div><div><dt>订单金额</dt><dd>{{ money(selectedOrder.total_amount) }} · {{ selectedOrder.quantity }} 件</dd></div><div><dt>下单时间</dt><dd>{{ dateTime(selectedOrder.created_at) }}</dd></div></dl>
        <el-form-item label="相关卡密"><el-input v-model="form.code" maxlength="128" aria-label="相关卡密" :disabled="creating" /></el-form-item>
        <el-form-item label="问题描述"><el-input v-model="form.reason" type="textarea" :rows="5" maxlength="4000" show-word-limit aria-label="问题描述" :disabled="creating" @paste="pasteImages($event, 'intake')" /></el-form-item>
        <div class="support-upload-row">
          <input ref="intakeFileInput" class="file-input" type="file" accept="image/png,image/jpeg,image/webp" multiple @change="chooseFiles($event, 'intake')" />
          <el-button :icon="Paperclip" :disabled="creating" @click="intakeFileInput?.click()">添加图片</el-button><span>最多 3 张，单张不超过 3 MB</span>
        </div>
        <div v-if="intakeImages.length" class="draft-images intake-draft-images">
          <div v-for="(image, index) in intakeImages" :key="image.id" class="draft-image"><el-image :src="image.url" :alt="image.file.name" fit="contain" :preview-src-list="intakeImages.map(item => item.url)" :initial-index="index" preview-teleported /><el-button text circle :icon="Close" aria-label="移除图片" :disabled="creating" @click="removeImage(index, 'intake')" /></div>
        </div>
      </el-form>
      <template #footer><el-button :disabled="creating" @click="newOpen = false">取消</el-button><el-button type="primary" :loading="creating" :disabled="!form.order_id || (!form.reason.trim() && !intakeImages.length)" @click="create">提交</el-button></template>
    </el-dialog>
    <BusinessDrawer :detail="orderDetail" @close="orderDetail = null" @changed="refresh" />
  </section>
</template>

<style scoped>
.support-workspace { color: var(--el-text-color-primary); min-width: 0; }
.intake-card { border: 1px solid var(--el-border-color-light); border-radius: 6px; padding: 16px; margin-bottom: 22px; background: var(--el-bg-color); }
.intake-heading { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; font-size: 12px; }
.intake-heading > div { display: grid; gap: 5px; min-width: 0; }
.intake-heading strong { font-size: 14px; overflow-wrap: anywhere; }
.intake-heading time, .section-kicker, .intake-facts dt { color: var(--el-text-color-secondary); font-size: 11px; }
.intake-facts { display: grid; gap: 8px; margin: 14px 0; font-size: 12px; }
.intake-facts > div { display: grid; grid-template-columns: 66px minmax(0, 1fr); gap: 10px; }
.intake-facts dd { margin: 0; overflow-wrap: anywhere; }
.intake-body { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; line-height: 1.7; margin: 12px 0 0; }
.image-grid { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
.image-grid > .el-image { width: 128px; height: 96px; max-width: 100%; border: 1px solid var(--el-border-color-light); border-radius: 4px; background: var(--el-fill-color-light); }
.image-error { display: grid; place-items: center; height: 100%; font-size: 12px; color: var(--el-text-color-secondary); }
.file-input { display: none; }
.draft-images { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 12px; }
.draft-image { position: relative; width: 82px; height: 68px; border: 1px solid var(--el-border-color); border-radius: 4px; background: var(--el-fill-color-light); }
.draft-image > .el-image { width: 100%; height: 100%; }
.draft-image > .el-button { position: absolute; top: -8px; right: -8px; width: 24px; height: 24px; padding: 0; border: 1px solid var(--el-border-color); background: var(--el-bg-color); z-index: 1; }
.support-upload-row, .composer-tools { display: flex; align-items: center; gap: 10px; min-width: 0; }
.support-upload-row { flex-wrap: wrap; }
.support-upload-row span { font-size: 12px; color: var(--el-text-color-secondary); }
.composer-tools { flex: 1; }
.draft-error { margin-bottom: 10px; }
.intake-draft-images { padding-bottom: 8px; }
.support-order-summary { padding: 12px 0; margin: 0 0 18px; border-block: 1px solid var(--el-border-color-lighter); display: grid; gap: 8px; font-size: 12px; }
.support-order-summary > div { display: grid; grid-template-columns: 64px minmax(0, 1fr); gap: 10px; }
.support-order-summary dt { color: var(--el-text-color-secondary); }
.support-order-summary dd { margin: 0; overflow-wrap: anywhere; }
.support-toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; padding: 0 0 14px; }
.support-toolbar > .el-input { width: 260px; max-width: 100%; }
.support-toolbar > .el-select { width: 150px; }
.toolbar-spacer { flex: 1; }
.support-error { margin-bottom: 12px; }
.support-columns { display: grid; grid-template-columns: 290px minmax(0, 1fr); min-height: 420px; height: calc(100dvh - 164px); border-block: 1px solid var(--el-border-color); background: var(--el-bg-color); }
.ticket-inbox { display: flex; flex-direction: column; min-width: 0; min-height: 0; border-right: 1px solid var(--el-border-color); }
.inbox-meta { display: flex; justify-content: space-between; padding: 16px; font-size: 13px; }
.inbox-meta span, .ticket-row-bottom, .ticket-preview, .message-meta time, .message-meta > span, .conversation-heading small, .composer-caption { color: var(--el-text-color-secondary); }
.ticket-list { flex: 1; overflow-y: auto; }
.ticket-row { display: grid; width: 100%; gap: 8px; padding: 16px; color: inherit; text-align: left; font: inherit; background: transparent; border: 0; border-top: 1px solid var(--el-border-color-lighter); cursor: pointer; border-left: 3px solid transparent; }
.ticket-row:hover { background: var(--el-fill-color-light); }
.ticket-row.selected { border-left-color: var(--el-color-primary); background: var(--el-color-primary-light-9); }
.ticket-row-top, .ticket-row-bottom { display: flex; justify-content: space-between; gap: 8px; align-items: center; font-size: 12px; }
.ticket-row-top strong { font-size: 14px; }
.ticket-subject, .ticket-preview { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; font-size: 13px; }
.ticket-row-bottom { flex-wrap: wrap; font-size: 11px; }
.ticket-status { font-size: 12px; font-weight: 400; color: var(--el-text-color-secondary); white-space: nowrap; }
.ticket-status.pending, .ticket-status.reviewing { color: var(--el-color-primary); }
.ticket-status.waiting_user { color: var(--el-color-warning); }
.ticket-status.closed, .ticket-status.replaced { color: var(--el-color-success); }
.ticket-inbox > .el-pagination { padding: 12px 8px; justify-content: center; border-top: 1px solid var(--el-border-color); }
.ticket-conversation { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
.conversation-header { display: flex; align-items: center; gap: 12px; padding: 15px 20px; border-bottom: 1px solid var(--el-border-color-lighter); }
.conversation-heading { flex: 1; min-width: 0; }
.conversation-heading > strong { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; font-size: 15px; }
.conversation-heading small { display: block; margin-top: 6px; line-height: 1.5; overflow-wrap: anywhere; font-size: 12px; }
.back-to-inbox { display: none; }
.message-history { flex: 1; min-height: 100px; overflow-y: auto; padding: 20px; overscroll-behavior: contain; background: var(--el-fill-color-extra-light); }
.older-messages { text-align: center; margin-bottom: 16px; }
.conversation-message { max-width: 84%; width: fit-content; margin: 0 0 22px; }
.message-meta { display: flex; gap: 10px; font-size: 11px; flex-wrap: wrap; align-items: center; padding: 0 2px 7px; }
.message-meta strong { font-weight: 500; font-size: 12px; }
.conversation-message p { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14px; line-height: 1.7; padding: 12px 15px; border-radius: 6px; background: var(--el-fill-color-light); }
.conversation-message.own { margin-left: auto; }
.conversation-message.own .message-meta { justify-content: flex-end; }
.conversation-message.own p { background: var(--el-color-primary-light-9); }
.conversation-message.legacy p { border-left: 2px solid var(--el-border-color); }
.conversation-message > small { color: var(--el-text-color-secondary); display: block; margin-top: 6px; }
.reply-composer { padding: 14px 20px; border-top: 1px solid var(--el-border-color-lighter); }
.composer-actions { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-top: 10px; flex-wrap: wrap; }
.composer-actions > .el-select { width: 150px; }
.composer-caption { font-size: 12px; }
.conversation-ended { display: flex; align-items: center; justify-content: center; gap: 10px; min-height: 65px; border-top: 1px solid var(--el-border-color-lighter); color: var(--el-text-color-secondary); font-size: 13px; }
.conversation-placeholder { flex: 1; display: flex; flex-direction: column; justify-content: center; align-items: center; gap: 15px; color: var(--el-text-color-placeholder); font-size: 14px; }
@media (max-width: 1050px) { .support-columns { grid-template-columns: 265px minmax(0, 1fr); } }
@media (max-width: 760px) {
  .support-toolbar { gap: 8px; }
  .support-toolbar > .el-input { width: calc(100% - 148px); min-width: 130px; flex: 1; }
  .support-toolbar > .el-select { width: 135px; }
  .toolbar-spacer { display: none; }
  .support-columns { grid-template-columns: minmax(0, 1fr); height: calc(100dvh - 196px); min-height: 480px; }
  .ticket-inbox { border-right: 0; }
  .ticket-conversation { display: none; }
  .has-selection .ticket-inbox { display: none; }
  .has-selection .ticket-conversation { display: flex; }
  .back-to-inbox { display: inline-flex; }
  .conversation-header { gap: 8px; padding: 12px; align-items: flex-start; flex-wrap: wrap; }
  .conversation-header > .el-button { padding-inline: 9px; margin: 0; }
  .conversation-heading { flex-basis: calc(100% - 52px); }
  .conversation-header > .el-button:last-child { margin-left: auto; }
  .message-history { padding: 14px 12px; }
  .conversation-message { max-width: 95%; }
  .reply-composer { padding: 12px; }
  .composer-tools { flex-basis: 100%; }
  .composer-tools .composer-caption { font-size: 11px; overflow-wrap: anywhere; }
  .intake-heading { flex-wrap: wrap; }
  .intake-card { padding: 12px; }
  .image-grid > .el-image { width: 92px; height: 76px; }
}
</style>
