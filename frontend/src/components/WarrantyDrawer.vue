<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { post, request, type Row } from '../core/api'
import { bindingStatus, operationStatus, warrantyDate, warrantyView } from '../../../app/static/js/warranty-state.mjs'
import { warrantyReviewTargets } from '../core/warranty.mjs'

const props = defineProps<{ code: string | null }>()
const emit = defineEmits<{ close: []; changed: [] }>()
const data = ref<Row>({}), loading = ref(false), submitting = ref(false), error = ref(''), reviewed = ref(false), reason = ref('')
const resolution = ref<Row | null>(null), resolutionOutcome = ref(''), resolutionNote = ref(''), requestSettled = ref(false), resolutionError = ref('')
let timer: ReturnType<typeof setTimeout> | undefined, generation = 0
const card = computed(() => data.value.warranty || {})
const view = computed(() => warrantyView(card.value))
const preview = computed(() => data.value.destruction_preview)
const effects = computed<Row[]>(() => preview.value?.bindings || [])
const operations = computed<Row[]>(() => data.value.operations || card.value.operations || (card.value.active_operation ? [card.value.active_operation] : []))
const history = computed<Row[]>(() => card.value.history_bindings || [])
const cleanup = computed<Row[]>(() => card.value.cleanup_items || [])
const reviewTargets = computed<Row[]>(() => warrantyReviewTargets(card.value))
const closing = computed(() => card.value.warranty_state === 'closing')
const destroyed = computed(() => card.value.warranty_state === 'destroyed')
const close = () => { if (!submitting.value) emit('close') }
const impact = (row: Row) => ({ remove: '将移出 Team / 撤销邀请', protected: '仅解除本卡绑定，其他有效授权保留', review: '归属或远端结果待核查' })[row.action as 'remove' | 'protected' | 'review'] || row.reason || '待核查'
const fingerprint = () => JSON.stringify([card.value.warranty_version, preview.value])
function openResolution(target: Row) {
  resolution.value = target; resolutionOutcome.value = ''; resolutionNote.value = ''; requestSettled.value = false; resolutionError.value = ''
}
async function retryOperation(item: Row) {
  if (submitting.value || !props.code) return
  submitting.value = true
  try { await post(`/admin/codes/${encodeURIComponent(props.code)}/warranty/retry`, { operation_id: item.operation_id }); await load(); emit('changed'); ElMessage.success('已安排继续核对原任务；未知请求不会重复发送。') }
  catch (e: any) { error.value = e.message }
  finally { submitting.value = false }
}
async function resolveOperation() {
  if (!props.code || !resolution.value || submitting.value || !requestSettled.value || !resolutionOutcome.value || resolutionNote.value.trim().length < 5) return
  submitting.value = true; resolutionError.value = ''
  try {
    const selected = resolution.value
    await post(`/admin/codes/${encodeURIComponent(props.code)}/warranty/resolve`, { operation_id: selected.operation_id, target: selected.target, binding_id: selected.binding_id,
      outcome: resolutionOutcome.value, request_settled: true, note: resolutionNote.value.trim() })
    resolution.value = null; await load(); emit('changed'); ElMessage.success('核查依据已记录，继续处理原任务。')
  } catch (e: any) { resolutionError.value = e.message }
  finally { submitting.value = false }
}
async function load() {
  if (!props.code || loading.value) return false
  const own = generation, code = props.code, previous = fingerprint()
  loading.value = true
  try {
    const value = await request(`/admin/codes/${encodeURIComponent(code)}/warranty`)
    if (own !== generation) return false
    data.value = value; error.value = ''
    if (previous !== fingerprint()) reviewed.value = false
    return true
  } catch (e: any) { if (own === generation) error.value = e.message; return false }
  finally {
    if (own === generation) {
      loading.value = false; clearTimeout(timer)
      if (closing.value || card.value.busy) timer = setTimeout(() => void load(), 4000)
    }
  }
}
async function destroy() {
  if (submitting.value || !props.code || (!closing.value && (!reviewed.value || !preview.value))) return
  const before = fingerprint(), wasClosing = closing.value
  if (!await load()) return
  if (!wasClosing && before !== fingerprint()) { ElMessage.warning('账号影响已变化，请重新核对预览。'); return }
  submitting.value = true
  try {
    await post(`/admin/codes/${encodeURIComponent(props.code)}/destroy`, { reason: reason.value })
    ElMessage.success('销毁请求已受理，请查看各账号的清退结果。')
    reviewed.value = false; await load(); emit('changed')
  } catch (e: any) {
    error.value = `${e.message}；请刷新状态核对，重复请求会继续同一销毁任务。`
    await load()
  } finally { submitting.value = false }
}
watch(() => props.code, code => {
  generation++; clearTimeout(timer); data.value = {}; error.value = ''; reviewed.value = false; reason.value = ''; loading.value = false; resolution.value = null
  if (code) void load()
}, { immediate: true })
onBeforeUnmount(() => { generation++; clearTimeout(timer) })
</script>
<template>
  <el-drawer :model-value="!!code" title="多账号质保码：绑定与销毁" size="min(820px, 100vw)" :before-close="close" :close-on-click-modal="false" destroy-on-close>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <div class="warranty-toolbar"><code>{{ code }}</code><el-button :loading="loading" :disabled="submitting" @click="load">刷新状态</el-button></div>
    <template v-if="card.redemption_policy === 'multi_account'">
      <div class="warranty-stats"><strong>{{ card.seat_type === 'premium' ? '高级席位' : '标准席位' }}</strong><span>绑定 {{ view.bindingCount }}/{{ view.maximum }}</span><span>{{ view.quotaText }}</span><span>累计成功 {{ view.used }} 次</span></div>
      <section class="warranty-section"><h3>{{ view.timing.title }}</h3><p v-for="line in view.timing.lines" :key="line">{{ line }}</p></section>
      <section class="warranty-section"><h3>当前绑定</h3>
        <el-table :data="view.bindings" empty-text="暂无当前绑定" row-key="id">
          <el-table-column prop="email" label="账号" min-width="220" />
          <el-table-column prop="team_name" label="Team" min-width="130" />
          <el-table-column label="状态" min-width="170"><template #default="{ row }">{{ bindingStatus(row.status || row.state) }}</template></el-table-column>
          <el-table-column label="绑定时间" min-width="210"><template #default="{ row }">{{ warrantyDate(row.created_at) }}</template></el-table-column>
        </el-table>
      </section>
      <section v-if="history.length" class="warranty-section"><h3>历史绑定与失败预留</h3>
        <el-table :data="history" row-key="id">
          <el-table-column prop="email" label="账号" min-width="220" />
          <el-table-column label="实际结果" min-width="210"><template #default="{ row }">{{ row.message || '本卡绑定已解除' }}<small v-if="row.failure_reason" class="warranty-reason">{{ row.failure_reason }}</small></template></el-table-column>
          <el-table-column label="处理时间" min-width="210"><template #default="{ row }">{{ warrantyDate(row.removed_at || row.released_at) }}</template></el-table-column>
        </el-table>
      </section>
      <section v-if="(closing || destroyed) && cleanup.length" class="warranty-section"><h3>全部清退对象及结果</h3>
        <el-table :data="cleanup" row-key="id">
          <el-table-column prop="email" label="账号" min-width="220" />
          <el-table-column label="处理结果" min-width="240"><template #default="{ row }">{{ row.message || bindingStatus(row.status || row.state) }}<small v-if="row.error" class="warranty-reason">{{ row.error }}</small></template></el-table-column>
        </el-table>
      </section>
      <section v-if="operations.length" class="warranty-section"><h3>操作与清退进度</h3>
        <article v-for="(item, index) in operations" :key="item.operation_token || item.id || index" class="warranty-operation"><strong>{{ item.kind === 'close' ? (item.status === 'completed' ? '整卡销毁已完成' : '整卡销毁处理中') : operationStatus(item.status) }}</strong><p>{{ item.message || item.error || '正在核对实际处理结果' }}</p>
          <el-button v-if="item.status === 'review'" :disabled="submitting" @click="retryOperation(item)">继续核对原任务</el-button>
        </article>
      </section>
      <section v-if="reviewTargets.length" class="warranty-section"><h3>管理员核查未决请求</h3>
        <p>普通重试仅继续核对，不释放未知结果。只有核实原请求已结束且不会迟到，才能提交人工结论。</p>
        <article v-for="item in reviewTargets" :key="`${item.operation_id}:${item.target}:${item.binding_id || ''}`" class="warranty-operation"><strong>{{ item.email }}</strong><p>{{ item.target === 'invite' ? '原邀请请求结果未知' : '原移除请求结果未知' }} · {{ item.team_name || `Team #${item.team_id}` }}</p><el-button :disabled="submitting" @click="openResolution(item)">记录已核实的结果</el-button></article>
      </section>
      <section v-if="preview" class="warranty-section"><h3>{{ destroyed ? '授权解除结果' : closing ? '清退范围与处理状态' : '整卡销毁影响预览' }}</h3>
        <p>解除 {{ effects.length }} 个本卡绑定，其中 {{ preview.actual_removal_count || 0 }} 个需移出 Team，{{ preview.protected_count || 0 }} 个由其他授权保留，{{ preview.unknown_count || 0 }} 个待核查。</p>
        <el-table :data="effects" empty-text="无当前绑定；仍会核对在途操作" row-key="id">
          <el-table-column prop="email" label="账号" min-width="220" />
          <el-table-column label="实际影响 / 结果" min-width="250"><template #default="{ row }">{{ impact(row) }}<small v-if="row.reason" class="warranty-reason">{{ row.reason }}</small></template></el-table-column>
          <el-table-column v-if="closing || destroyed" label="处理状态" min-width="140"><template #default="{ row }">{{ row.message || bindingStatus(row.status || row.state) }}</template></el-table-column>
        </el-table>
        <el-alert v-if="!destroyed" title="销毁后立即停止兑换和换绑，剩余次数作废；只解除本卡授权，其他有效授权受保护。历史保留，原卡不可恢复。" type="warning" :closable="false" show-icon />
        <template v-if="!destroyed && !closing">
          <el-input v-model="reason" type="textarea" :rows="2" placeholder="销毁原因（可选）" aria-label="销毁原因" :disabled="submitting" />
          <el-checkbox v-model="reviewed" :disabled="submitting">已核对各账号实际影响，确认销毁整张卡密</el-checkbox>
        </template>
        <el-button v-if="!destroyed" type="danger" :disabled="loading || (!closing && !reviewed)" :loading="submitting" @click="destroy">{{ closing ? '重试未完成清退' : '确认销毁卡码' }}</el-button>
      </section>
      <el-alert v-else-if="!loading" title="销毁影响尚未核对，暂不能提交销毁。请刷新状态。" type="info" :closable="false" />
    </template>
  </el-drawer>
  <el-dialog :model-value="!!resolution" title="记录原请求的核查结论" width="min(620px, 94vw)" align-center :close-on-click-modal="false" :before-close="() => { if (!submitting) resolution = null }">
    <p><strong>{{ resolution?.email }}</strong> · {{ resolution?.target === 'invite' ? '邀请请求' : '移除请求' }}</p>
    <el-alert title="需要核实原请求已经结束且不会再有迟到结果。仅看到当前成员列表，不能证明未知请求以后不会生效。服务器还会核对官方当前状态。" type="warning" :closable="false" show-icon />
    <el-alert v-if="resolutionError" :title="resolutionError" type="error" :closable="false" />
    <el-radio-group v-model="resolutionOutcome" class="warranty-resolution-options" :disabled="submitting" aria-label="原请求核实后的官方现状">
      <el-radio value="present">当前仍有成员身份或有效邀请</el-radio><el-radio value="absent">当前没有成员身份或有效邀请</el-radio>
    </el-radio-group>
    <el-input v-model="resolutionNote" type="textarea" :rows="4" :minlength="5" :maxlength="1000" show-word-limit :disabled="submitting" placeholder="填写原请求已结束及当前结果的核查依据（至少 5 字）" aria-label="核查依据" />
    <el-checkbox v-model="requestSettled" :disabled="submitting" class="warranty-resolution-check">我已核实原请求已经结束，且不会再有迟到结果</el-checkbox>
    <template #footer><el-button :disabled="submitting" @click="resolution = null">取消</el-button><el-button type="primary" :loading="submitting" :disabled="!requestSettled || !resolutionOutcome || resolutionNote.trim().length < 5" @click="resolveOperation">提交核查结论并继续原任务</el-button></template>
  </el-dialog>
</template>
<style scoped>
.warranty-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 16px; }
.warranty-toolbar code { overflow-wrap: anywhere; min-width: 0; }
.warranty-stats { display: flex; flex-wrap: wrap; gap: 10px 20px; }
.warranty-section { margin: 22px 0; }
.warranty-section h3 { font-size: 15px; margin: 0 0 10px; }
.warranty-section p { line-height: 1.7; margin: 6px 0; }
.warranty-section :deep(.el-alert), .warranty-section :deep(.el-textarea) { margin-top: 14px; }
.warranty-section :deep(.el-checkbox) { display: flex; white-space: normal; height: auto; margin: 16px 0; }
.warranty-operation { padding: 12px; background: var(--el-fill-color-light); border-radius: 8px; margin-top: 10px; }
.warranty-reason { display: block; color: var(--el-text-color-secondary); }
.warranty-resolution-options { display: grid; margin: 16px 0; }
.warranty-resolution-check { display: flex; margin: 16px 0; white-space: normal; }
</style>
