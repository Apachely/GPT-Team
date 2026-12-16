<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowLeft, Search } from '@element-plus/icons-vue'
import { post, request, type Row } from '../core/api'
import { taskStream } from '../core/taskStream'
import { stableIdempotencyKey, time } from '../core/format.mjs'
import TaskConsole from './TaskConsole.vue'

const props = defineProps<{ open: boolean; initialKey?: string; redemptionOnly?: boolean }>()
const emit = defineEmits<{ close: []; changed: [] }>()
const items = ref<Row[]>([]), selected = ref<Row | null>(null), logEvents = ref<Row[]>([])
const selectedKey = ref(''), selectedAccount = ref<number | undefined>(), query = ref(''), kind = ref(''), status = ref('')
const dates = ref<string[]>([]), page = ref(1), total = ref(0), loading = ref(false), busy = ref(false), earlierBusy = ref(false)
const connection = ref(''), error = ref(''), earlier = ref(0)
let stopStream: (() => void) | undefined, timer: ReturnType<typeof setTimeout> | undefined
let scheduledInterval = 0
let listRequest: AbortController | undefined, generation = 0, dead = false
const actionKeys = new Map<string,string>()
const types = [{value:'redemption',label:'兑换任务'},{value:'registration',label:'注册任务'},{value:'liveness',label:'测活任务'}]
const states = [{value:'active',label:'进行中'},{value:'waiting_seat',label:'等待席位'},{value:'completed',label:'已完成'},
  {value:'partial_failed',label:'部分未完成'},{value:'failed',label:'失败'},{value:'manual_required',label:'待处理'},{value:'needs_review',label:'待核对'},{value:'review',label:'待核对'},{value:'waiting_user',label:'等待用户操作'},{value:'paused',label:'已暂停'},{value:'cancelled',label:'已取消'}]
const selectedChild = computed(() => selectedAccount.value === undefined ? null : selected.value?.children?.find((row:Row) => row.account_id === selectedAccount.value))
const formatTime = (value?:string) => value ? time(value) : '未记录'
const subjectOf = (row:Row | null | undefined) => row?.subject_label || row?.email || ''
const cardOf = (row:Row | null | undefined) => row?.card_ref ? `卡密 ${row.card_ref}` : row?.card_id ? `卡密 #${row.card_id}` : ''
const tone = (state:string) => state==='completed'?'success':['failed','partial_failed','permanent_failed','quarantined'].includes(state)?'danger':['manual_required','waiting_seat','retryable_failed','needs_review','review','waiting_user'].includes(state)?'warning':'info'
function stop() { stopStream?.(); stopStream=undefined; clearTimeout(timer); timer=undefined; scheduledInterval=0; listRequest?.abort(); generation++ }
function endpoint(key=selectedKey.value) { const i=key.indexOf(':'); return `/admin/json-assets/task-history/${encodeURIComponent(key.slice(0,i))}/${encodeURIComponent(key.slice(i+1))}` }
function parameters() { return selectedAccount.value ? `?account_id=${selectedAccount.value}` : '' }
async function loadList(quiet=false) {
  if (!props.open || dead) return
  listRequest?.abort(); const active=new AbortController(); listRequest=active
  if (!quiet) loading.value=true
  try {
    const qs=new URLSearchParams({scope:props.redemptionOnly?'all':'workbench',q:query.value || '',type:props.redemptionOnly?'redemption':kind.value || '',status:status.value || '',page:String(page.value),...(dates.value?.[0]?{from:dates.value[0],to:dates.value[1]}:{})})
    const data=await request(`/admin/json-assets/task-history?${qs}`,{signal:active.signal})
    if (active.signal.aborted || !props.open) return
    items.value=data.items || []; total.value=data.total || 0
    if (!selectedKey.value && items.value.length) select(items.value[0].key)
    const current = items.value.find((item:Row) => item.key === selectedKey.value)
    if (selected.value && !selected.value.active) {
      if (current && (current.active || current.summary_revision !== selected.value.summary_revision)) select(current.key, selectedAccount.value)
      else if (!current) {
        const own = generation
        const detail = await request(`${endpoint()}${parameters()}`, { signal: active.signal })
        if (own === generation && !active.signal.aborted && props.open) {
          if (detail.active) select(selectedKey.value, selectedAccount.value)
          else applySnapshot(detail)
        }
      }
    }
  } catch(e:any) { if(!active.signal.aborted) error.value=e.message }
  finally { if(listRequest===active) { loading.value=false; scheduleList() } }
}
function scheduleList() {
  if(!props.open || dead) return
  const interval = items.value.some((item:Row) => item.active) || selected.value?.active ? 6000 : 30000
  if(timer && scheduledInterval===interval) return
  clearTimeout(timer); scheduledInterval=interval
  timer=setTimeout(async()=>{ timer=undefined; if(!document.hidden) await loadList(true); scheduleList() },interval)
}
function clearSelection() {
  stopStream?.(); stopStream=undefined; generation++
  selectedKey.value=''; selectedAccount.value=undefined; selected.value=null
  logEvents.value=[]; earlier.value=0; error.value=''; connection.value=''
}
function applyFilters() { clearSelection(); page.value=1; void loadList() }
function applySnapshot(data:Row) {
  selected.value=data; error.value=''
  const incoming=data.events || []
  // Rebase a disconnected window that no longer overlaps before merging IDs.
  if(logEvents.value.length && incoming.length && incoming[0].id>logEvents.value[logEvents.value.length-1].id) logEvents.value=[]
  const merged=new Map(logEvents.value.map(event=>[event.id,event]))
  for(const event of incoming) merged.set(event.id,event)
  logEvents.value=[...merged.values()].sort((a,b)=>a.id-b.id)
  earlier.value=Math.max(0,(data.event_total || 0)-logEvents.value.length)
  const index=items.value.findIndex(row=>row.key===data.key)
  if(index>=0) items.value[index]={...items.value[index],...data,events:undefined,children:undefined}
  scheduleList()
}
function select(key:string, accountId?:number) {
  stopStream?.(); stopStream=undefined
  selectedKey.value=key; selectedAccount.value=accountId; selected.value=null; logEvents.value=[]; earlier.value=0; error.value=''; connection.value='正在连接'
  const own=++generation
  if(!props.open || !/^(batch|job|operation|repair|redemption|warranty|audit):[^:]+$/.test(key)) return
  stopStream=taskStream(`${endpoint(key)}/events${parameters()}`,{
    onSnapshot(data) {
      if(own!==generation || !props.open) return
      applySnapshot(data)
    },
    onConnection(state) { if(own===generation) connection.value=({connected:'实时连接',completed:'任务已结束',reconnecting:'连接中断，正在重连',paused:'切回页面后继续更新'} as Row)[state] || state },
    onError(e) { if(own===generation) error.value=e.message },
  })
}
async function loadEarlier() {
  if(!selectedKey.value || !logEvents.value.length || earlierBusy.value) return
  const own=generation; earlierBusy.value=true
  try {
    const qs=new URLSearchParams({before:String(logEvents.value[0].id),...(selectedAccount.value?{account_id:String(selectedAccount.value)}:{})})
    const data=await request(`${endpoint()}?${qs}`)
    if(own!==generation) return
    const merged=new Map(logEvents.value.map(event=>[event.id,event]))
    for(const event of data.events || []) merged.set(event.id,event)
    logEvents.value=[...merged.values()].sort((a,b)=>a.id-b.id); earlier.value=data.earlier_count || 0
  } catch(e:any) { if(own===generation) ElMessage.error(e.message) }
  finally { earlierBusy.value=false }
}
async function control(action:Row) {
  if(busy.value) return
  if(action.confirm) { try { await ElMessageBox.confirm(action.confirm,'任务操作',{type:'warning',confirmButtonText:'确认',cancelButtonText:'返回'}) } catch { return } }
  busy.value=true
  try {
    const identity=action.url+JSON.stringify(action.body || {})
    if(!actionKeys.has(identity)) actionKeys.set(identity,stableIdempotencyKey())
    const result=await post(action.url,action.body || {},{headers:{'Idempotency-Key':actionKeys.get(identity)!}})
    actionKeys.delete(identity)
    ElMessage.success(result.message || '任务已更新'); emit('changed')
    const newKey=result.key || (result.jobs?.[0]?.task_uuid ? `repair:${result.jobs[0].task_uuid}` : '')
    if(newKey) select(newKey)
    else if(selectedKey.value) select(selectedKey.value, selectedAccount.value)
    await loadList(true)
  } catch(e:any) { ElMessage.error(e.message) }
  finally { busy.value=false }
}
watch(()=>[props.open,props.initialKey,props.redemptionOnly] as const,([open,key])=>{
  stop()
  if(!open) return
  if(key) select(key)
  else clearSelection()
  void loadList(); scheduleList()
},{immediate:true})
const refreshVisible = () => { if(props.open && !document.hidden) void loadList(true) }
document.addEventListener('visibilitychange', refreshVisible)
onBeforeUnmount(()=>{dead=true;stop();document.removeEventListener('visibilitychange', refreshVisible)})
</script>

<template>
  <el-drawer :model-value="open" :title="redemptionOnly ? '兑换任务' : '任务记录'" size="min(1180px, 98vw)" @close="emit('close')" destroy-on-close class="task-history-drawer">
    <div class="history-filters">
      <el-input v-model="query" placeholder="搜索邮箱或任务编号" :prefix-icon="Search" clearable @keyup.enter="applyFilters" @clear="applyFilters" />
      <el-select v-if="!redemptionOnly" v-model="kind" placeholder="全部任务类型" clearable @change="applyFilters"><el-option v-for="item in types" :key="item.value" :label="item.label" :value="item.value" /></el-select>
      <el-select v-model="status" placeholder="全部状态" clearable @change="applyFilters"><el-option v-for="item in states" :key="item.value" :label="item.label" :value="item.value" /></el-select>
      <el-date-picker v-model="dates" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" @change="applyFilters" />
      <el-button type="primary" @click="applyFilters">查询</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" class="history-error" />
    <div class="history-layout">
      <aside v-loading="loading" class="history-sidebar" aria-label="任务列表">
        <div class="history-count">共 {{total}} 个任务</div>
        <div class="history-list">
          <button v-for="item in items" :key="item.key" type="button" class="history-item" :class="{selected:selectedKey===item.key || selected?.parent_key===item.key}" @click="select(item.key)">
            <div><strong>{{item.title}}</strong><el-tag size="small" :type="tone(item.status)">{{item.status_label}}</el-tag></div>
            <p v-if="item.kind==='warranty' && (item.card_ref || subjectOf(item))">{{[cardOf(item), subjectOf(item)].filter(Boolean).join(' · ')}}</p>
            <p v-else-if="subjectOf(item)">{{subjectOf(item)}}</p>
            <p v-else>完成 {{item.completed || 0}} / {{item.total || 0}}</p>
            <small>{{formatTime(item.created_at)}}</small>
          </button>
          <el-empty v-if="!loading && !items.length" description="暂无任务记录" :image-size="50" />
        </div>
        <el-pagination :current-page="page" :page-size="25" :total="total" layout="prev, pager, next" small :pager-count="5" @current-change="page=$event;loadList()" />
      </aside>
      <main class="history-detail" aria-label="所选任务详情">
        <template v-if="selected">
          <div class="history-heading">
            <el-button v-if="selected.parent_key" link :icon="ArrowLeft" @click="select(selected.parent_key)">返回任务</el-button>
            <strong>{{subjectOf(selectedChild || selected) || selected.title}}</strong>
            <el-tag :type="tone(selected.status)">{{selected.status_label}}</el-tag>
            <span v-if="selected.total>1">完成 {{selected.completed || 0}} / {{selected.total}}</span>
          </div>
          <div class="history-meta"><span>创建 {{formatTime(selected.created_at)}}</span><span v-if="selected.stage">{{selected.stage}}</span><span v-if="selected.success_count!==undefined">成功 {{selected.success_count}} · 未完成 {{selected.failed_count || 0}}</span></div>
          <div v-if="selected.kind==='redemption'" class="history-meta">
            <span>兑换任务 #{{selected.id}}</span><span>{{selected.delivery_mode==='json'?'JSON 账号领取':selected.delivery_mode==='invite'?'工作区邀请':'前台兑换'}}</span>
            <span v-if="selected.ip">领取 IP {{selected.ip}}</span><span v-if="selected.receipt_id">确认记录 #{{selected.receipt_id}}</span>
            <span v-if="selected.card_ref">卡密 {{selected.card_ref}}</span>
            <span v-if="selected.team_id">工作区 #{{selected.team_id}}{{selected.team_name ? ` · ${selected.team_name}` : ''}}</span>
            <span v-if="selected.result?.delivery_record_id">出库记录 #{{selected.result.delivery_record_id}}</span>
            <span v-if="selected.result?.redemption_record_id">兑换记录 #{{selected.result.redemption_record_id}}</span>
          </div>
          <div v-else-if="selected.kind==='warranty'" class="history-meta">
            <span>{{cardOf(selected)}}</span><span>{{selected.operation_kind==='close'?'整卡清退':selected.operation_kind==='replace'?'换绑':'新增绑定'}}</span>
            <span v-if="selected.card_status">卡密状态 {{selected.card_status}}</span>
            <span v-if="selected.emails?.length">涉及账号 {{selected.emails.length}} 个</span>
            <span v-if="selected.seat_type">{{selected.seat_type==='premium'?'高级席位':'标准席位'}}</span><span v-if="selected.team_id">工作区 #{{selected.team_id}}</span>
            <span v-if="selected.invite_phase">邀请阶段 {{selected.invite_phase}}</span><span v-if="selected.old_released">旧绑定已释放</span>
            <span v-if="selected.reason">原因：{{selected.reason}}</span>
          </div>
          <div v-else-if="selected.kind==='audit'" class="history-meta">
            <span>系统记录 #{{selected.id}}</span><span v-if="selected.actor_name">{{selected.actor_name}}</span>
            <span v-if="selected.duration_ms!==null">耗时 {{selected.duration_ms}} ms</span>
            <span v-if="selected.error_code">错误码 {{selected.error_code}}</span>
            <span v-for="(value,key) in selected.summary_details || {}" :key="key">{{({checked:'检查工作区',kicked:'已移除',reconciled:'已核对',failed:'失败',deferred:'下轮处理',processed:'已处理',destroyed:'已销毁',scanned:'已检查',team_id:'工作区',email:'邮箱',uid:'UID',reason:'原因',error_code:'错误码'} as Row)[key] || key}}：{{value}}</span>
          </div>
          <el-alert v-if="selected.error" :title="selected.error" type="warning" :closable="false" class="history-error">
            <template #default>
              <span>{{selected.error}}</span>
              <small v-if="selected.reason_label || selected.error_code"> · {{selected.reason_label || selected.error_code}}</small>
            </template>
          </el-alert>
          <div v-if="selected.actions?.length" class="history-actions"><el-button v-for="action in selected.actions" :key="action.url" size="small" :disabled="busy" @click="control(action)">{{action.label}}</el-button></div>
          <div v-if="selected.children?.length" class="history-children">
            <el-select :model-value="selectedAccount || ''" placeholder="查看账号日志" clearable filterable @change="(value:string|number)=>{ const child=selected?.children?.find((row:Row)=>(row.account_id || row.key)===value); select(child?.key || selectedKey,child?.account_id) }">
              <el-option label="全部账号日志" value="" />
              <el-option v-for="child in selected.children" :key="child.account_id || child.key" :value="child.account_id || child.key" :label="`${child.email || child.title} · ${child.status_label}`" />
            </el-select>
            <span>{{selected.children.length}} 个账号，点击切换日志</span>
          </div>
          <div class="history-log-meta"><span>已加载 {{logEvents.length}} / {{selected.event_total || 0}} 条日志</span><el-button v-if="earlier" link type="primary" :loading="earlierBusy" @click="loadEarlier">加载更早日志（{{earlier}} 条）</el-button></div>
          <TaskConsole class="history-console" :task-key="`${selectedKey}:${selectedAccount || ''}`" :title="subjectOf(selectedChild || selected) || selected.title" :events="logEvents" :connection="connection" :running="selected.active" :started-at="selected.started_at" :finished-at="selected.finished_at" :estimated="selected.timing_estimated" />
          <p v-if="!selected.event_total && !selected.active" class="history-note">该任务没有留存日志；原始任务记录已保留。</p>
        </template>
        <el-empty v-else :description="selectedKey?'正在加载任务…':'请选择一个任务'" />
      </main>
    </div>
  </el-drawer>
</template>

<style scoped>
.history-filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}.history-filters>.el-input{flex:1;min-width:190px}.history-filters>.el-select{width:150px}.history-filters :deep(.el-date-editor){max-width:255px;flex:0 0 255px}
.history-layout{display:grid;grid-template-columns:280px minmax(0,1fr);gap:20px;min-height:550px;height:calc(100dvh - 195px)}.history-sidebar{display:flex;flex-direction:column;min-height:0;border-right:1px solid var(--el-border-color-lighter);padding-right:15px}.history-count{font-size:12px;color:var(--el-text-color-secondary);padding-bottom:10px}.history-list{overflow-y:auto;flex:1}.history-item{font:inherit;display:block;text-align:left;width:100%;padding:12px;border:1px solid transparent;border-radius:7px;background:transparent;color:var(--el-text-color-primary);cursor:pointer;margin-bottom:6px}.history-item:hover{background:var(--el-fill-color-light)}.history-item.selected{border-color:var(--el-color-primary-light-7);background:var(--el-color-primary-light-9)}.history-item>div{display:flex;justify-content:space-between;gap:6px;align-items:center}.history-item strong{font-size:13px;font-weight:500}.history-item p{font-size:12px;overflow-wrap:anywhere;margin:7px 0}.history-item small{color:var(--el-text-color-secondary);font-size:11px}.history-detail{min-width:0;overflow:auto;display:flex;flex-direction:column}.history-heading{display:flex;align-items:center;flex-wrap:wrap;gap:8px;font-size:13px}.history-heading strong{overflow-wrap:anywhere}.history-heading>span,.history-meta,.history-log-meta,.history-children>span,.history-note{font-size:12px;color:var(--el-text-color-secondary)}.history-meta{display:flex;gap:12px;flex-wrap:wrap;line-height:1.6;margin-top:10px}.history-error{margin:10px 0}.history-actions{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap}.history-actions>.el-button{margin-left:0}.history-children{margin-top:12px;display:flex;gap:10px;align-items:center}.history-children .el-select{width:340px;max-width:100%}.history-log-meta{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:12px 0 8px}.history-console{flex:1;min-height:320px}.history-sidebar>.el-pagination{margin-top:10px}
@media(max-width:800px){.history-layout{grid-template-columns:minmax(0,1fr);height:auto;gap:14px}.history-sidebar{max-height:225px;border-right:0;padding-right:0;border-bottom:1px solid var(--el-border-color-lighter);padding-bottom:12px}.history-list{display:flex;gap:8px;overflow-x:auto}.history-item{min-width:235px;max-width:235px}.history-console{height:430px;flex:auto}.history-children{flex-wrap:wrap}.history-filters>.el-select{flex:1;min-width:130px}.history-detail{overflow:visible}}
</style>
