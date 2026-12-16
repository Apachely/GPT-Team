<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Upload, Delete, Refresh, Setting, Document, Search, Edit, Connection, Box, Key, Download, CircleCheck } from '@element-plus/icons-vue'
import DataTable, { type Column } from '../components/DataTable.vue'
import FormDialog from '../components/FormDialog.vue'
import TaskHistoryDrawer from '../components/TaskHistoryDrawer.vue'
import AssetHistoryDrawer from '../components/AssetHistoryDrawer.vue'
import TablePanel from '../components/TablePanel.vue'
import SmsProviderPanel from '../components/SmsProviderPanel.vue'
import QuotaBars from '../components/QuotaBars.vue'
import { pageData, post, request, type Row } from '../core/api'
import { useListing } from '../core/listing'
import { mailboxRegistrationTone, stableIdempotencyKey } from '../core/format.mjs'
import { accountPlan, planLabel, planSource, credentialSummary, authorizationTone, workspaceJoinTone, accountLiveness } from '../core/accountDisplay.mjs'
import { canJoinAccount, joinAccountHint, batchDefaults, batchUsesSms, batchPayload } from '../core/workbench.mjs'
import { number, text, textarea, select, secret, toggle, type FormSpec, type Field } from '../core/forms'
const props = defineProps<{ mailbox?: boolean }>()
const route = useRoute()
function mailboxFilter(value: any) {
  if (value === 'pending') return 'unused'
  if (['queued', 'processing', 'consumed', 'failed', 'manual_required'].includes(value)) return 'used'
  return ['used', 'unused'].includes(value) ? value : ''
}
const section = computed<string>(() => props.mailbox ? 'mailbox_pool' : route.query.tab === 'assets' ? 'assets' : 'accounts')
const { data, loading, error, load, query } = useListing((q, signal) => pageData(section.value === 'accounts' ? '/admin/json-assets/workbench' : '/admin/json-assets', {
  section: section.value, q: q.q, page: q.page || 1, ...(props.mailbox ? { mailbox_status: mailboxFilter(q.status) } : section.value === 'accounts' ? { status: q.status, batch_id: q.batch } : { status: 'ready' }),
}, signal))
const search = ref(String(route.query.q || ''))
const filter = ref(props.mailbox ? mailboxFilter(route.query.status) : String(route.query.status || ''))
watch(() => route.query, () => { search.value = String(route.query.q || ''); filter.value = props.mailbox ? mailboxFilter(route.query.status) : String(route.query.status || '') })
const selected = ref<Row[]>([])
const allPages = ref(false)
function toggleAllPages() { allPages.value = !allPages.value; selected.value = [] }
const selectionScope = computed(() => JSON.stringify([section.value, route.query.q || '', route.query.status || '', route.query.batch || '', route.query.page || 1]))
watch(selectionScope, () => { selected.value = []; allPages.value = false })
const form = ref<FormSpec | null>(null)
const result = ref<Row | null>(null)
const taskOpen = ref(false)
const taskKey = ref('')
const historyAssetId = ref<number | null>(null)
function openTask(key = '') { taskKey.value = key; taskOpen.value = true }
const actionBusy = ref(false)
const smsDirty = ref(false)
const smsOpen = ref(false)
const smsBusy = ref(false)
const proxyTestBusy = ref(false)
const proxyTestResult = ref<Row | null>(null)
const proxyTestError = ref('')
const proxyRevision = ref('')
const proxyTestSnapshot = ref('')
const proxyValues = (model:Row) => Object.fromEntries(['proxy_mode','proxy_url','proxy_pool','dynamic_proxy_url','proxy_username','proxy_password','clear_proxy_url','clear_proxy_pool','clear_dynamic_proxy_url'].filter(key=>model[key]!==undefined).map(key=>[key,model[key]]))
async function testProxy(model:Row, testAction:string) {
  if (proxyTestBusy.value) return
  proxyTestBusy.value=true;proxyTestResult.value=null;proxyTestError.value=''
  try {
    const values=proxyValues(model)
    proxyTestSnapshot.value=JSON.stringify(values)
    proxyTestResult.value=await post('/admin/json-assets/runtime-config/proxy-test',{...values,revision:proxyRevision.value,action:testAction},{timeout:45000})
  } catch(e:any) {proxyTestError.value=e.message} finally {proxyTestBusy.value=false}
}
async function closeSms(done: () => void) {
  if (smsBusy.value) return
  if (smsDirty.value) {
    try { await ElMessageBox.confirm('接码设置有未应用的修改，确定关闭？', '放弃修改', {confirmButtonText:'放弃修改',cancelButtonText:'继续编辑',type:'warning'}) }
    catch { return }
  }
  done()
}
const rows = computed(() => data.value[props.mailbox ? 'json_mailboxes' : section.value === 'assets' ? 'json_assets' : section.value === 'accounts' ? 'json_accounts' : 'json_jobs'] || [])
const columns = computed<Column[]>(() => props.mailbox ? [
  { key: 'email', label: '邮箱', minWidth: 240 }, { key: 'source_host', label: '接码来源', minWidth: 180 },
  { key: 'batch_id', label: '批次', minWidth: 160 }, { key: 'usage_status', label: '使用状态', type: 'status', width: 105, statusTone: row => row.usage_status === 'unused' ? 'success' : 'info' },
  { key: 'registration_status', label: '注册状态', type: 'status', width: 150, statusTone: row => mailboxRegistrationTone(row.registration_status), tooltip: row => row.registration_status_hint || '' }, { key: 'created_at', label: '导入时间', type: 'time', width: 175 },
] : section.value === 'assets' ? [
  { key: 'email', label: '账号邮箱', minWidth: 200 }, { key: 'account_plan', label: '账号套餐', width: 105 },
  { key: 'team_id', label: '工作区', width: 80 },
  { key: 'seat_type', label: '席位类型', type: 'status', width: 100 },
  { key: 'quota', label: '剩余额度', width: 210 },
  { key: 'last_validated_at', label: '最近核验', type: 'time', width: 175 }, { key: 'created_at', label: '入库时间', type: 'time', width: 175 },
  { key: 'credential_expires_at', label: '凭据到期', type: 'time', width: 175 },
] : section.value === 'accounts' ? [
  { key: 'email', label: '邮箱', minWidth: 230 }, { key: 'liveness_status', label: '账号状态', width: 145 }, { key: 'stage_label', label: '当前阶段', minWidth: 190 },
  { key: 'oauth_status', label: '授权状态', width: 125 }, { key: 'join_status', label: '加入状态', type: 'status', width: 100, statusTone: row => workspaceJoinTone(row.join_status) },
  { key: 'team_name', label: '工作区', minWidth: 110 },
] : [
  { key: 'email', label: '邮箱', minWidth: 230 }, { key: 'action', label: '当前动作', width: 200 },
  { key: 'status', label: '状态', type: 'status', width: 115 }, { key: 'attempt_count', label: '尝试', width: 70 },
  { key: 'error', label: '错误信息', minWidth: 250 }, { key: 'updated_at', label: '更新时间', type: 'time', width: 175 },
])
let poll: ReturnType<typeof setTimeout>
let stopped = false
function pollData() {
  if (stopped) return
  poll = setTimeout(async () => { if (section.value === 'accounts' && !document.hidden && !taskOpen.value && !historyAssetId.value && !form.value && !loading.value) { await load(true) }; pollData() }, 15000)
}
pollData()
onBeforeUnmount(() => { stopped = true; clearTimeout(poll); clearTimeout(credentialTimer); credentialView.value = null })
function logs(id?: number) { openTask(id ? `job:${id}` : '') }
function importMailboxes() {
  form.value = { title: '导入邮箱', fileImport: { field: 'content', accept: '.txt,.csv' }, fields: [text('batch_id', '批次名称'), { ...textarea('content', '邮箱----接码 URL', true), placeholder: '一行一条邮箱----接码 URL' }], submit: values => post('/admin/json-assets/import', values), submitLabel: '导入' }
}
function importAsset() {
  form.value = { title: '导入成品账号', fileImport: { field: 'payload_json', accept: '.json' }, fields: [
    { ...text('email', '账号邮箱'), placeholder: '自动读取 JSON 邮箱' },
    select('seat_type', '席位类型', { auto: '自动识别', standard: '标准席位', premium: '高级席位' }, 'auto'),
    textarea('payload_json', '账号 JSON', true),
  ], submit: values => post('/admin/json-assets/assets/manual', values), submitLabel: '提交核验' }
}
function editMailbox(row: Row) {
  form.value = { title: '编辑邮箱', columns: 2, values: { email: row.email, batch_id: row.batch_id }, fields: [
    text('email', '邮箱', true), text('batch_id', '批次', true),
    { ...text('verification_url', '接码 URL'), wide: true, placeholder: '留空保持原值' },
  ], submit: values => post(`/admin/json-assets/mailboxes/${row.id}`, values) }
}
async function createJobs() {
  try {
    const response=await request('/admin/json-assets/runtime-config')
    const cfg=response.config
    const key=stableIdempotencyKey()
    const group=(name:string,fields:Field[])=>fields.map(field=>({...field,visible:(v:Row)=>(name==='task' || v._advanced) && (!field.visible || field.visible(v))}))
    form.value={title:'创建并开始',columns:2,includeHidden:true,transientFields:['_group','_advanced'],values:{...batchDefaults(cfg),_advanced:false},fields:[
      ...group('task',[
        number('quantity',`任务数量 · 可用邮箱 ${data.value.json_available_mailboxes || 0}`,1,1,Math.min(500,Math.max(1,data.value.json_available_mailboxes || 1))),
        select('goal','任务目标',{register:'只注册账号',authorize:'注册并完成授权',deliver:'产出成品 JSON'},'authorize'),
        {...select('seat_type','目标席位',{standard:'标准席位',premium:'高级席位'},'standard'),visible:v=>v.goal==='deliver'},
        {...select('mode','执行方式',{serial:'串行',parallel:'并发'},'serial'),segmented:true},
        {...number('concurrency','同时执行上限',1,1,20),visible:v=>v.mode==='parallel'},
        number('start_interval','账号启动间隔（秒）',0,0,3600),
      ]),
      {...toggle('_advanced','调整本批次高级选项',false),wide:true},
      ...group('connection',[
        select('proxy_mode','浏览器连接',{inherit:`已保存配置（${cfg.proxy_mode==='direct'?'直连':'代理'}）`,direct:'本批使用直连',static:'本批启用已保存静态代理'},'inherit'),
        select('sms_platform','接码通道',{inherit:`默认通道（${({disabled:'未启用',smsbower:'SMSBower',herosms:'HeroSMS'} as Row)[cfg.sms_platform] || cfg.sms_platform}）`,disabled:'本批不使用接码'},'inherit'),
        {...number('sms_max_price','单号最高价',cfg.sms_max_price || 0.1,0.0001,1000),precision:4,visible:v=>batchUsesSms(v,cfg)},
        {...number('sms_budget','本批费用上限（可选）',0,0.0001,100000),default:cfg.sms_budget || undefined,placeholder:'自动计算',precision:4,help:'留空按任务数量 × 最大尝试次数 × 单号最高价计算，不代表实际收费。',visible:v=>batchUsesSms(v,cfg)},
      ]),
      ...group('advanced',[number('max_attempts','最大尝试次数',cfg.max_attempts,1,10),number('retry_delay','失败重试间隔（秒）',cfg.retry_delay,5,3600),{...toggle('pause_on_manual','遇到阻断异常时暂停后续任务',true),help:'开启：账号无法自动继续时，暂停启动后续账号，已运行任务继续。关闭：记录失败后继续后面的账号。预算不足等硬性限制仍会强制暂停。'},{...text('batch_id','限定邮箱来源批次'),placeholder:'留空自动领取全部未用邮箱'}]),
    ],submitLabel:'创建并开始',submit:values=>{
      return post('/admin/json-assets/jobs',batchPayload(values,cfg),{headers:{'Idempotency-Key':key}})
    }}
  } catch(e:any) { ElMessage.error(e.message) }
}
async function action(url: string, body: Row = {}, message?: string) {
  if (actionBusy.value) return
  if (message) { try { await ElMessageBox.confirm(message, '确认操作', { type: 'warning', confirmButtonText: '确定', cancelButtonText: '取消' }) } catch { return } }
  actionBusy.value = true
  try { const response = await post(url, body, { headers: { 'Idempotency-Key': stableIdempotencyKey() } }); if (response.job_id) showOperation(response); ElMessage.success(response.message || '操作完成'); selected.value = []; allPages.value = false; await load() }
  catch (e: any) { ElMessage.error(e.message) } finally { actionBusy.value = false }
}
async function runtime() {
  try {
    const response = await request('/admin/json-assets/runtime-config')
    smsDirty.value = false
    smsBusy.value = false
    proxyRevision.value=response.revision;proxyTestResult.value=null;proxyTestError.value=''
    const fields: Field[] = [
      { ...select('_group', '配置项', { register: '执行默认值', proxy: '网络代理' }, 'register'), wide: true, segmented: true },
      ...[select('executor', '执行器', { unconfigured: '未接入', browser: '内建浏览器引擎（Camoufox）' }, 'unconfigured'), number('concurrency', '并发任务', 1, 1, 20), number('email_timeout', '邮件等待时间 (秒)', 180, 30, 900), number('max_attempts', '最大尝试次数', 3, 1, 10), number('retry_delay', '重试间隔 (秒)', 30, 5, 3600), number('add_phone_concurrency', '补授权/接码批内并发', 3, 1, 10), number('account_op_concurrency', '并行任务批次数', 3, 1, 10)].map(f => ({ ...f, visible: (v: Row) => v._group === 'register' })),
      { ...select('proxy_mode', '连接方式', { direct: '直连', static: '静态代理', dynamic:'动态提取' }, 'direct'), wide: true, segmented: true, visible: v => v._group === 'proxy' },
      { ...secret('proxy_url', '静态代理地址'), placeholder: 'http://proxy.example:8080', help: '完整地址含协议、主机和端口；支持 HTTP、HTTPS、SOCKS5。已保存时留空保持原值。', wide: true, visible: v => v._group === 'proxy' && v.proxy_mode === 'static' },
      { ...textarea('proxy_pool', '静态代理池'), rows: 3, placeholder: 'http://proxy-a.example:8080\nsocks5://proxy-b.example:1080', help: '一行一个完整代理地址。已保存时留空保持原值。', visible: v => v._group === 'proxy' && v.proxy_mode === 'static' },
      { ...secret('dynamic_proxy_url','动态代理提取地址'), wide:true, placeholder:'http://提取服务/gen?...',help:'填写返回 IP:端口 或代理 URL 的接口。每个任务提取一次，同一浏览器会话不主动轮换；支持 split 参数中的 \\r\\n。已保存时留空保持原值。',visible:v=>v._group==='proxy' && v.proxy_mode==='dynamic' },
      ...response.configured_secrets.filter((name:string)=>['proxy_url','proxy_pool','dynamic_proxy_url'].includes(name)).map((name: string) => ({ ...toggle(`clear_${name}`, `清除已保存的${({ proxy_url: '代理地址', proxy_pool: '代理池',dynamic_proxy_url:'动态提取地址' } as Row)[name]}`), visible: (v: Row) => v._group === 'proxy' })),
    ]
    form.value = { title: '运行配置', includeHidden: true, extraBusy:()=>proxyTestBusy.value, transientFields: ['_group'], values: { ...response.config, _group: 'register' }, fields, submit: values => {
      const { _group, ...payload } = values
      return post('/admin/json-assets/runtime-config', { ...payload, revision: response.revision })
    } }
  } catch (e: any) { ElMessage.error(e.message) }
}
function saved(value: Row) {
  if (value.counts) result.value = value
  if (value.job_id) showOperation(value)
  if (value.batch_id && !props.mailbox) openTask(`batch:${value.batch_id}`)
  if (value.email && Object.hasOwn(value, 'password')) {
    credentialView.value = value
    clearTimeout(credentialTimer)
    credentialTimer = setTimeout(() => { credentialView.value = null }, 60000)
  }
  void load()
}
async function joinWorkspace(targets: Row[] = selected.value) {
  const useAll = allPages.value && section.value === 'accounts' && targets === selected.value
  if (actionBusy.value || (!useAll && (!targets.length || targets.some(row=>!canJoinAccount(row))))) return
  const accountIds = targets.map(row => row.id)
  const count = useAll ? (data.value.json_total || 0) : targets.length
  const requestId = stableIdempotencyKey()
  let targetOptions: Record<string, { label: string; value: number }[]> = { standard: [], premium: [] }
  try {
    const [standard, premium] = await Promise.all(['standard', 'premium'].map(seat =>
      request(`/admin/json-assets/join-targets?seat_type=${seat}&include_redemption_disabled=1`)))
    for (const [seat, response] of [['standard', standard], ['premium', premium]] as const) {
      targetOptions[seat] = [
        { value: '', label: '自动分配母号' },
        ...(response.json_join_targets || []).map((row: Row) => ({
          value: row.team_id,
          label: row.label,
        })),
      ]
    }
  } catch (error: any) {
    ElMessage.error(`读取母号列表失败：${error.message}`)
    return
  }
  const seatField = select('workspace_type', '席位类型', { standard: '标准席位', premium: '高级席位' }, 'standard')
  const targetField: Field = {
    ...select('team_id', '指定母号账号', {}),
    wide: true, options: targetOptions.standard,
    help: '选择后只加入这个母号；不选择则由系统自动分配。',
  }
  seatField.onChange = (value, values) => {
    targetField.options = targetOptions[String(value)] || []
    values.team_id = ''
  }
  form.value = {
    title: useAll ? `批量加入工作区（筛选结果 ${count} 条）` : targets.length === 1 ? '加入工作区' : `批量加入工作区 (${targets.length})`,
    fields: [seatField, targetField],
    summary: () => '系统会先核验账号状态，通过后邀请加入工作区。指定母号没有实时空位时任务会失败，不会自动改用其他母号。',
    submitLabel: '核验并加入',
    submit: values => post('/admin/json-assets/accounts/join', useAll ? {
      scope: 'all', q: search.value, status: filter.value, batch: route.query.batch || '',
      workspace_type: values.workspace_type, team_ids: values.team_id ? [values.team_id] : [],
    } : {
      account_ids: accountIds, workspace_type: values.workspace_type, team_ids: values.team_id ? [values.team_id] : [],
    }, { headers: { 'Idempotency-Key': requestId } }),
  }
}
async function addPhone(targets: Row[] = selected.value) {
  const useAll = allPages.value && section.value === 'accounts' && targets === selected.value
  if (actionBusy.value || (!useAll && (!targets.length || targets.some(row=>row.kind!=='account')))) return
  const count = useAll ? (data.value.json_total || 0) : targets.length
  if (!count) return
  const body = useAll ? { scope: 'all', q: search.value, status: filter.value, batch: route.query.batch || '' } : { account_ids: targets.map(row => row.id) }
  await action('/admin/json-assets/accounts/authorize', body,
    useAll ? `确认对筛选出的全部 ${count} 个账号补授权并获取 RT？若授权要求手机验证，将使用已配置的 SMS 通道。` : targets.length === 1 ? `确认对 ${targets[0]!.email} 补授权并获取 RT？若授权要求手机验证，将使用已配置的 SMS 通道。` : `确认对选中的 ${targets.length} 个账号补授权并获取 RT？若授权要求手机验证，将使用已配置的 SMS 通道。`)
}
async function checkLiveness(targets: Row[] = selected.value) {
  const useAll = allPages.value && section.value === 'accounts' && targets === selected.value
  if (actionBusy.value || (!useAll && (!targets.length || targets.some(row=>row.kind!=='account')))) return
  const count = useAll ? (data.value.json_total || 0) : targets.length
  if (!count) return
  const body = useAll ? { scope: 'all', q: search.value, status: filter.value, batch: route.query.batch || '' } : { account_ids: targets.map(row => row.id) }
  await action('/admin/json-assets/accounts/liveness', body,
    useAll ? `确认对筛选出的全部 ${count} 个账号测活？仅探测凭据是否仍然有效，不改变加队或出售状态。` : targets.length === 1 ? `确认对 ${targets[0]!.email} 测活？仅探测凭据是否仍然有效，不改变加队或出售状态。` : `确认对选中的 ${targets.length} 个账号测活？仅探测凭据是否仍然有效，不改变加队或出售状态。`)
}
function showOperation(job: Row) { openTask(`operation:${job.job_id}`) }
watch(()=>[route.query.operation,route.query.job,route.query.tab],([operation,job,tab])=>{
  if(typeof operation==='string' && /^[a-f0-9]{32}$/.test(operation)) showOperation({job_id:operation})
  if(typeof job==='string' && /^\d+$/.test(job)) logs(Number(job))
  if(tab==='jobs' && !operation && !job) openTask()
},{immediate:true})
const credentialView = ref<Row | null>(null)
let credentialTimer: ReturnType<typeof setTimeout>
function revealCredentials(row: Row) {
  form.value = { title: '确认管理员身份', fields: [secret('current_password', '管理员密码', true)],
    submitLabel: '确认并查看', submit: values => post(`/admin/json-assets/accounts/${row.id}/credentials`, values) }
}
async function repairAsset(row: Row) {
  if (actionBusy.value) return
  actionBusy.value = true
  try {
    const response = await post('/admin/json-assets/accounts/refresh', { asset_ids: [row.id] })
    if (response.jobs?.[0]) openTask(`repair:${response.jobs[0].task_uuid}`)
    await load(true)
  } catch (e: any) { ElMessage.error(e.message) } finally { actionBusy.value = false }
}
const quotaValues = ref<Record<string, Row>>({})
const quotaBusy = ref<Record<string, boolean>>({})
let quotaController = new AbortController()
let quotaGeneration = 0
const quotaKey = (row: Row) => `${section.value}:${row.id}`
async function loadQuota(row: Row, force = false, generation = quotaGeneration) {
  const source = section.value
  const key = `${source}:${row.id}`
  if (source!=='assets' || stopped || quotaBusy.value[key] || generation !== quotaGeneration) return
  quotaBusy.value[key] = true
  try {
    const response = await post(`/admin/json-assets/quota/${source}/${row.id}`, { force }, { signal: quotaController.signal, timeout: 30000 })
    if (generation === quotaGeneration && !stopped) quotaValues.value[key] = response.quota
  } catch (error: any) {
    if (generation === quotaGeneration && !stopped) quotaValues.value[key] = { ...(quotaValues.value[key] || row.quota), status: 'error', stale: true, message: error.message || '查询失败' }
  } finally { if (generation === quotaGeneration) quotaBusy.value[key] = false }
}
watch(() => rows.value.map((row: Row) => quotaKey(row)).join(','), () => {
  quotaController.abort()
  quotaController = new AbortController()
  quotaGeneration++
  quotaBusy.value = {}
  const visible = new Set(rows.value.map((row: Row) => quotaKey(row)))
  Object.keys(quotaValues.value).forEach(key => { if (!visible.has(key)) delete quotaValues.value[key] })
}, { immediate: true })
onBeforeUnmount(() => { quotaController.abort() })
</script>
<template>
  <section class="business-page">
    <header class="page-header"><h1>{{ mailbox ? '邮箱池' : section==='accounts' ? '账号工作台' : '成品库存' }}</h1></header>
    <TablePanel :loading="loading" compact @refresh="load()">
      <template #commands>
      <template v-if="mailbox"><el-button type="primary" :icon="Upload" @click="importMailboxes">导入邮箱</el-button></template>
      <template v-else><el-button v-if="section === 'assets'" :icon="Document" @click="$router.push({path:'/transactions',query:{tab:'deliveries',mode:'json'}})">交付记录</el-button>
      <el-button v-if="section === 'assets'" type="primary" :icon="Upload" @click="importAsset">导入成品 JSON</el-button>
      <template v-else-if="section === 'accounts'">
        <el-tooltip content="运行配置"><el-button :icon="Setting" aria-label="运行配置" @click="runtime" /></el-tooltip>
        <el-button :icon="Connection" @click="smsOpen=true">接码设置</el-button>

        <el-button :icon="Document" @click="openTask()">任务记录</el-button>

        <el-button type="primary" :icon="Plus" @click="createJobs">创建并开始</el-button>
      </template></template>
      </template>
      <template #search>
      <form class="filter-bar" @submit.prevent="query({ q: search, status: filter, page: 1 })">
        <el-tag v-if="section==='accounts' && route.query.batch" closable @close="query({batch:undefined,page:1})">任务组 #{{route.query.batch}}</el-tag>
        <div class="filter-field filter-keyword"><span>关键词</span><el-input v-model="search" :prefix-icon="Search" :placeholder="mailbox ? '搜索邮箱或批次' : section === 'accounts' ? '搜索账号邮箱' : '搜索邮箱、任务或卡密'" aria-label="搜索" clearable class="search-input" /></div>
        <div v-if="section!=='assets'" class="filter-field"><span>{{ mailbox ? '使用状态' : '处理状态' }}</span><el-select v-model="filter" :aria-label="mailbox ? '使用状态' : '处理状态'" placeholder="全部状态" class="filter-select"><el-option label="全部状态" value="" /><el-option v-for="[value, label] in data.json_status_options || []" :key="value" :label="label" :value="value" /></el-select></div>
        <div class="filter-actions">
          <el-button native-type="submit" type="primary" :icon="Search">查询</el-button>
          <el-button :icon="Refresh" @click="search = ''; filter = ''; query({ q: '', status: '', batch:undefined, page: 1 })">重置</el-button>
        </div>
      </form>
      </template>
      <template #actions>
        <span class="selection-count">{{ allPages ? `已全选全部 ${data.json_total || 0} 条（跨页）` : selected.length ? `已选择 ${selected.length} 条` : `共 ${data.json_total || 0} 条记录` }}</span>
        <el-button v-if="section !== 'assets' && (data.json_total || 0) > 25" size="small" :type="allPages ? 'primary' : 'default'" @click="toggleAllPages">全选全部 {{ data.json_total || 0 }} 条</el-button>
        <el-button v-if="mailbox && (allPages || selected.length)" :icon="Delete" type="danger" plain :disabled="actionBusy || (!allPages && selected.some(row => row.delete_block_reason))" @click="allPages ? action('/admin/json-assets/mailboxes/bulk', { scope: 'all', action: 'delete', query: search, mailbox_status: mailboxFilter(filter) }, `删除全部 ${data.json_total || 0} 条邮箱及其可删除任务记录？`) : action('/admin/json-assets/mailboxes/bulk', { ids: selected.map(r => r.id), action: 'delete' }, `删除选中的 ${selected.length} 条邮箱及其可删除任务记录？`)">删除 ({{ allPages ? (data.json_total || 0) : selected.length }})</el-button>
        <template v-else-if="(selected.length || (allPages && section === 'accounts')) && section === 'accounts'">
          <el-button :icon="Key" :disabled="actionBusy || selected.some(row=>row.kind!=='account')" @click="addPhone()">批量补授权</el-button>
          <el-button :icon="CircleCheck" :disabled="actionBusy || selected.some(row=>row.kind!=='account')" @click="checkLiveness()">批量测活</el-button>
          <el-button :icon="Delete" type="danger" plain :disabled="actionBusy || selected.some(row=>row.kind!=='account')" @click="allPages ? action('/admin/json-assets/accounts/delete', { scope: 'all', q: search, status: filter, batch: route.query.batch || '' }, `删除筛选结果中的全部 ${data.json_total || 0} 个账号？已形成成品或正在加入的账号会被拒绝删除。`) : action('/admin/json-assets/accounts/delete', { account_ids: selected.map(row => row.id) }, `删除选中的 ${selected.length} 个账号？已形成成品或正在加入的账号会被拒绝删除。`)">删除 ({{ allPages ? (data.json_total || 0) : selected.length }})</el-button>
        </template>
        <el-button v-else-if="selected.length && ['jobs', 'history'].includes(section)" :icon="Delete" type="danger" plain :disabled="actionBusy" @click="action('/admin/json-assets/jobs/bulk', { ids: selected.map(r => r.id), action: 'delete' }, `删除选中的 ${selected.length} 条任务？`)">删除 ({{ selected.length }})</el-button>
      </template>
      <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
      <DataTable :rows="rows" :columns="columns" :loading="loading" :selectable="section !== 'assets'" :selection="section === 'accounts' ? selected : undefined" :selection-scope="selectionScope" :total="data.json_total || 0" :page="data.json_page || 1" :size="25" :operations-width="section === 'accounts' ? 285 : 250" @selection="selected = $event" @page="query({ page: $event })">
        <template #cell-quota="{ row }"><QuotaBars :quota="quotaValues[quotaKey(row)] || row.quota" :loading="quotaBusy[quotaKey(row)]" @refresh="loadQuota(row, true)" /></template>
        <template #cell-account_plan="{ row }"><el-tooltip :content="planSource(accountPlan(row, quotaValues[quotaKey(row)] || row.quota))"><span>{{ planLabel(accountPlan(row, quotaValues[quotaKey(row)] || row.quota).type) }}</span></el-tooltip></template>
        <template #cell-login_method_label="{ row }"><div class="account-credential-cell"><span>{{ row.login_method_label }}</span><small>{{ credentialSummary(row.credentials_present) }}<b v-if="!row.credentials_present?.refresh_token"> · 缺 RT</b></small></div></template>
        <template #cell-stage_label="{row}"><span class="workbench-stage">{{ row.stage_label }}</span></template>
        <template #cell-liveness_status="{ row }"><el-tooltip :content="accountLiveness(row).hint" placement="top"><div class="workbench-liveness"><el-tag :type="accountLiveness(row).tone" effect="light" size="small">{{ accountLiveness(row).label }}</el-tag></div></el-tooltip></template>
        <template #cell-oauth_status="{ row }"><div class="workbench-authorization"><el-tag :type="authorizationTone(row.oauth_status)" effect="light" size="small">{{ row.oauth_status_label }}</el-tag></div></template>
        <template #actions="{ row }">
          <template v-if="mailbox">
            <el-tooltip :disabled="!row.edit_block_reason" :content="row.edit_block_reason"><span><el-button link type="primary" :icon="Edit" :disabled="actionBusy || !!row.edit_block_reason" @click="editMailbox(row)">编辑</el-button></span></el-tooltip>
            <el-button v-if="row.job_id" link @click="logs(row.job_id)">注册日志</el-button>
            <el-tooltip :disabled="!row.delete_block_reason" :content="row.delete_block_reason"><span><el-button link type="danger" :icon="Delete" :disabled="actionBusy || !!row.delete_block_reason" @click="action(`/admin/json-assets/mailboxes/${row.id}/delete`, {}, '确定删除此邮箱及其可删除任务记录？')">删除</el-button></span></el-tooltip>
          </template>
          <template v-else-if="section === 'assets'"><el-button v-if="row.source_job_id" link @click="logs(row.source_job_id)">日志</el-button><el-button link :icon="Refresh" :disabled="!['ready', 'reserved', 'delivered'].includes(row.status) || actionBusy" @click="repairAsset(row)">刷新凭据</el-button><el-button link type="danger" :disabled="row.status !== 'ready' || actionBusy" @click="action(`/admin/json-assets/assets/${row.id}/revoke`, {}, '撤销后此账号不再可售，确定继续？')">撤销</el-button></template>
            <template v-else-if="section === 'accounts'">
            <template v-if="row.kind==='account'">
            <el-tooltip content="确认身份后查看登录信息"><el-button link :icon="Key" aria-label="查看登录信息" @click="revealCredentials(row)" /></el-tooltip>
            <el-tooltip :content="joinAccountHint(row)"><span><el-button link type="primary" :icon="Connection" :disabled="actionBusy || !canJoinAccount(row)" @click="joinWorkspace([row])">加入工作区</el-button></span></el-tooltip>
            <el-tooltip content="补授权 / 获取 RT"><span><el-button link type="primary" :icon="Refresh" aria-label="补授权 / 获取 RT" :disabled="actionBusy || row.oauth_status === 'running'" @click="addPhone([row])" /></span></el-tooltip><el-tooltip content="测活 / 检测账号是否存活"><span><el-button link type="primary" :icon="CircleCheck" aria-label="测活" :disabled="actionBusy" @click="checkLiveness([row])" /></span></el-tooltip>
            <el-tooltip v-if="row.source_job_id" content="查看注册日志"><el-button link :icon="Document" aria-label="查看注册日志" @click="logs(row.source_job_id)" /></el-tooltip>
            <el-tooltip v-if="row.asset_id" content="查看关联交付资产"><el-button link :icon="Box" aria-label="查看关联交付资产" @click="historyAssetId=row.asset_id" /></el-tooltip>
            <el-tooltip v-if="row.join_status==='pending_confirmation'" :content="row.join_error || '上一次加入任务未能确认上游状态'"><el-button link type="warning" :icon="Refresh" aria-label="核对后重置加入状态" :disabled="actionBusy" @click="action(`/admin/json-assets/accounts/${row.id}/reset-join`, {}, '系统会先核对该邮箱在目标母号中是否仍有成员或邀请记录。确认继续？')" /></el-tooltip>
            <el-tooltip :disabled="!row.delete_block_reason" :content="row.delete_block_reason || '删除后仅从工作台移除，历史任务和审计记录保留'"><span><el-button link type="danger" :icon="Delete" :disabled="actionBusy || !!row.delete_block_reason" @click="action(`/admin/json-assets/accounts/${row.id}/delete`, {}, `确定删除邮箱 ${row.email}？历史任务和审计记录会保留。`)">删除邮箱</el-button></span></el-tooltip>
            </template>
            <template v-else-if="row.kind==='job'">
              <el-button link :icon="Document" @click="logs(row.job_id)">日志</el-button>
              <el-button v-if="['manual_required','retryable_failed'].includes(row.job_status) && row.error_code!=='BATCH_CANCELLED'" link :icon="Refresh" :disabled="actionBusy" @click="action(`/admin/json-assets/jobs/${row.job_id}/retry`)">重试</el-button>
            </template>
            <template v-else-if="row.kind==='asset'">
              <el-button v-if="row.asset_status==='quarantined'" link :icon="Refresh" :disabled="actionBusy" @click="action(`/admin/json-assets/assets/${row.asset_id}/verify`)">核验成品</el-button>
              <el-button v-else-if="row.asset_status==='ready'" link :icon="Box" @click="historyAssetId=row.asset_id">查看成品</el-button>
              <el-button v-else link :icon="Document" @click="historyAssetId=row.asset_id">查看成品</el-button>
            </template>
          </template>
          <template v-else><el-button link type="primary" @click="logs(row.id)">日志</el-button>
            <el-button v-if="['queued','paused'].includes(row.status) && row.error_code !== 'SMS_PENDING'" link :disabled="actionBusy" @click="action(`/admin/json-assets/jobs/${row.id}/start`)">启动</el-button>
            <el-button v-if="['queued','processing'].includes(row.status)" link :disabled="actionBusy" @click="action(`/admin/json-assets/jobs/${row.id}/pause`)">暂停</el-button>
            <el-button v-if="row.error_code === 'OAUTH_PENDING'" link type="primary" @click="$router.push({ path: '/accounts', query: { tab: 'accounts', q: row.email } })">去补授权</el-button>
            <el-button v-else-if="['manual_required','retryable_failed'].includes(row.status)" link :disabled="actionBusy" @click="action(`/admin/json-assets/jobs/${row.id}/retry`)">重试</el-button>
            <el-button v-if="!['processing','completed'].includes(row.status)" link type="danger" :disabled="actionBusy" @click="action(`/admin/json-assets/jobs/${row.id}/delete`, {}, '确定删除此任务并释放未使用的邮箱？')">删除</el-button>
          </template>
        </template>
      </DataTable>
    </TablePanel>
    <FormDialog :spec="form" @close="form = null" @saved="saved">
      <template #extra="{model}">
        <el-alert v-if="form?.summary" :title="form.summary(model)" type="info" :closable="false" show-icon />
        <section v-if="form?.title==='运行配置' && model._group==='proxy'" class="proxy-test-section">
          <div class="toolbar"><el-button v-if="model.proxy_mode==='dynamic'" :icon="Download" :loading="proxyTestBusy" @click="testProxy(model,'extract')">提取测试</el-button><el-button :icon="Connection" :loading="proxyTestBusy" @click="testProxy(model,'connect')">连接测试</el-button></div>
          <el-alert v-if="proxyTestError" :title="proxyTestError" type="error" :closable="false" show-icon />
          <el-alert v-if="proxyTestResult && proxyTestSnapshot!==JSON.stringify(proxyValues(model))" title="配置已修改，请重新测试" type="info" :closable="false" />
          <dl v-else-if="proxyTestResult" class="proxy-test-result"><dt>代理入口</dt><dd>{{proxyTestResult.endpoint}}</dd><dt>提取耗时</dt><dd>{{proxyTestResult.extraction_ms}} ms</dd><template v-if="proxyTestResult.exit_ip"><dt>出口 IP</dt><dd>{{proxyTestResult.exit_ip}}</dd><dt>实际地区</dt><dd>{{[proxyTestResult.country,proxyTestResult.city].filter(Boolean).join(' · ') || '未取得地区信息'}}</dd><dt>连接耗时</dt><dd>{{proxyTestResult.connect_ms}} ms</dd></template></dl>
        </section>
      </template>
      <template #footer="{ busy, close, save }">
        <el-button :disabled="busy" @click="close">取消</el-button>
        <el-button type="primary" :loading="busy" @click="save">{{ form?.submitLabel || '保存' }}</el-button>
      </template>
    </FormDialog>
    <el-drawer v-model="smsOpen" title="接码设置" size="min(860px, 100vw)" :before-close="closeSms" destroy-on-close><SmsProviderPanel :active="smsOpen" @dirty="smsDirty=$event" @busy="smsBusy=$event" /></el-drawer>
    <TaskHistoryDrawer :open="taskOpen" :initial-key="taskKey" @close="taskOpen=false" @changed="load(true)"/>
    <AssetHistoryDrawer :asset-id="historyAssetId" @close="historyAssetId=null" @task="openTask" @changed="load(true)"/>
    <el-dialog :model-value="!!result" title="导入结果" width="600px" @close="result = null"><div v-if="result" class="result-body"><el-descriptions :column="2" border><el-descriptions-item v-for="(count, key) in result.counts" :key="key" :label="({ imported: '已导入', duplicate: '重复', rejected: '无效', total: '总数', created: '已创建', invalid: '无效' } as Row)[key] || String(key)">{{ count }}</el-descriptions-item></el-descriptions><pre v-if="result.errors?.length" class="terminal">{{ result.errors.map((e: any) => typeof e === 'string' ? e : JSON.stringify(e)).join('\n') }}</pre></div></el-dialog>
    <el-dialog :model-value="!!credentialView" title="账号登录信息" width="min(520px, 95vw)" @close="credentialView = null"><template v-if="credentialView"><el-descriptions :column="1"><el-descriptions-item label="邮箱">{{ credentialView.email }}</el-descriptions-item><el-descriptions-item label="登录方式">{{ credentialView.login_method === 'password' ? '密码' : '邮箱验证码' }}</el-descriptions-item></el-descriptions><el-input v-if="credentialView.password" :model-value="credentialView.password" type="password" show-password readonly aria-label="账号密码" /></template></el-dialog>

  </section>
</template>
<style scoped>
.account-credential-cell { display: flex; flex-direction: column; gap: 4px; line-height: 18px; }
.account-credential-cell small { font-size: 11px; color: var(--el-text-color-secondary); white-space: normal; }
.account-credential-cell b { color: #ac741a; font-weight: 500; }
.workbench-authorization { display: flex; align-items: center; min-height: 20px; }
.workbench-liveness { display: flex; align-items: center; min-height: 20px; padding: 2px 0; line-height: 17px; }
.operation-compact-summary { display:flex; align-items:center; flex-wrap:wrap; gap:8px 14px; min-height:34px; margin-bottom:10px; font-size:12px; color:var(--el-text-color-regular); }
.operation-compact-summary .el-button { margin-left:auto; width:28px; height:28px; padding:0; }.operation-error { margin-bottom:10px; }
.operation-results { margin-top:10px; font-size:12px; }.operation-results summary { padding:7px 0; cursor:pointer; color:var(--el-text-color-secondary); }
.proxy-test-section { border-top:1px solid var(--el-border-color-lighter); padding-top:14px; margin-top:8px; }.proxy-test-result { display:grid; grid-template-columns:76px minmax(0,1fr); gap:9px 12px; margin:12px 0 0; font-size:12px; }.proxy-test-result dt {color:var(--el-text-color-secondary)}.proxy-test-result dd{margin:0;overflow-wrap:anywhere}
</style>
