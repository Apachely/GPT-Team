<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { download, request, post, type Row } from '../core/api'
import { time } from '../core/format.mjs'
import DataTable, { type Column } from './DataTable.vue'
const props = defineProps<{ assetId?: number | null }>()
const emit = defineEmits<{ close: []; task: [key: string]; changed: [] }>()
const router = useRouter()
const info = ref<Row>({}), history = ref<Row>({}), busy = ref(false), error = ref('')
const downloadBusy=ref<''|'cpa'|'sub2api'>(''), adminDownloads=ref(0), customerLinks=ref<string[]>([]), linkDialog=ref(false)
const downloadUnavailable = computed(() => !['ready','reserved','delivered'].includes(info.value.asset?.status) || ['repairing','expired'].includes(info.value.asset?.health_status))
const tab = ref('deliveries'), page = ref(1), logs = ref<Row[]>([]), repairId = ref<number>()
let controller: AbortController | undefined, generation = 0, running = false, closed = false
const tabs = [{key:'deliveries',label:'领取记录'},{key:'downloads',label:'客户下载记录'},{key:'admin_downloads',label:'管理员下载记录'},{key:'repairs',label:'401 / 凭据修复'},{key:'receipts',label:'用户确认'},{key:'timeline',label:'账号历史'}]
const labels: Record<string,string> = {delivered:'已出库',pending:'待处理',replaced:'已替换',revoked:'已撤销',accepted:'已确认',completed:'已完成',failed:'失败',denied:'已拒绝',running:'处理中',success:'成功',succeeded:'已完成',sent:'成功返回文件',prepared:'发送中',created:'已入库',ready:'在库',reserved:'出库中',released:'已释放',quarantined:'待处理',expired:'已失效'}
const count = (value: any) => value === null || value === undefined ? '未记录' : value
const historyRows = computed(() => (history.value.rows || []).map((row:Row) => ({...row,event_key:`${row.kind}:${row.id}`})))
const columns = computed<Column[]>(() => {
  if(tab.value==='deliveries') return [
    {key:'created_at',label:'领取时间',type:'time',width:174},{key:'claimed_by_email',label:'领取时填写的邮箱',minWidth:190,format:r=>r.claimed_by_email||'未记录'},{key:'redemption_code',label:'关联卡密',minWidth:190},{key:'issued_ip',label:'领取 IP',width:145},
    {key:'status_label',label:'状态',width:100},{key:'download_state',label:'下载情况',width:130},{key:'successful_download_count',label:'成功下载',width:100},
  ]
  if(tab.value==='downloads') return [
    {key:'requested_at',label:'下载时间',type:'time',width:174},{key:'source_label',label:'来源',width:125},{key:'ip',label:'下载 IP',width:145},{key:'outcome_label',label:'结果',width:115},{key:'http_status',label:'响应状态',width:100},{key:'message',label:'说明',minWidth:190},
  ]
  if(tab.value==='admin_downloads') return [
    {key:'requested_at',label:'下载时间',type:'time',width:174},{key:'actor_name',label:'管理员',minWidth:140},{key:'source_label',label:'来源',width:125},{key:'ip',label:'下载 IP',width:145},{key:'outcome_label',label:'结果',width:135},{key:'bytes_returned',label:'文件字节数',width:115},{key:'message',label:'说明',minWidth:190},
  ]
  if(tab.value==='repairs') return [
    {key:'created_at',label:'发起时间',type:'time',width:174},{key:'source_label',label:'来源',width:120},{key:'status_label',label:'状态',width:115},{key:'error_code',label:'错误码',minWidth:160},{key:'error_message',label:'处理结果',minWidth:220},{key:'downloaded_at',label:'结果下载时间',type:'time',width:174},
  ]
  if(tab.value==='receipts') return [
    {key:'accepted_at',label:'确认时间',type:'time',width:174},{key:'action_label',label:'操作',width:150},{key:'email',label:'操作账号邮箱',minWidth:180,format:r=>r.email||'未记录'},{key:'ip',label:'IP',width:145},{key:'outcome',label:'结果',width:110,format:r=>labels[r.outcome]||r.outcome},{key:'message',label:'说明',minWidth:200},
  ]
  return [{key:'created_at',label:'时间',type:'time',width:174},{key:'message',label:'事件',minWidth:280},{key:'status',label:'状态',width:120,format:r=>labels[r.status]||r.status},{key:'ip',label:'IP',width:145}]
})
async function load(quiet=false) {
  if (!props.assetId || closed) return
  if (quiet && running) return
  controller?.abort(); controller = new AbortController(); const current = ++generation; running=true
  if (!quiet) busy.value=true
  try {
    const adminTab=tab.value==='admin_downloads'
    const [detail, events, adminSummary] = await Promise.all([
      request(`/admin/json-assets/inventory/${props.assetId}`,{signal:controller.signal}),
      request(adminTab?`/admin/json-assets/inventory/${props.assetId}/admin-downloads?page=${page.value}&page_size=25`:`/admin/json-assets/inventory/${props.assetId}/history?kind=${tab.value}&page=${page.value}&page_size=25`,{signal:controller.signal}),
      adminTab?Promise.resolve(null):request(`/admin/json-assets/inventory/${props.assetId}/admin-downloads?page_size=1`,{signal:controller.signal}),
    ])
    if(current===generation){info.value=detail;history.value=events;adminDownloads.value=(adminSummary||events).successful_download_count||0;error.value=''}
  } catch(e:any){if(current===generation&&e.name!=='AbortError')error.value=e.message}
  finally{if(current===generation){busy.value=false;running=false}}
}
function close(){generation++;controller?.abort();info.value={};history.value={};logs.value=[];repairId.value=undefined;customerLinks.value=[];linkDialog.value=false;emit('close')}
async function directDownload(format:'cpa'|'sub2api'){
  const asset=info.value.asset
  if(!asset||downloadBusy.value||downloadUnavailable.value)return
  downloadBusy.value=format
  const email=String(asset.email||`asset-${asset.id}`).replace(/[^A-Za-z0-9@._-]/g,'_')
  const filename=format==='cpa'?`${email}.codex.cpa.json`:`${email}.sub2api.json`
  try{await download(`/admin/json-assets/inventory/${asset.id}/download?format=${format}`,filename,{});ElMessage.success(`${format==='cpa'?'CPA':'Sub2API'} JSON 已发送，请查看浏览器下载记录`);await load(true);emit('changed')}
  catch(e:any){ElMessage.error(e.message)}finally{downloadBusy.value=''}
}
async function copyLink(value:string){
  try{
    if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(value)
    else{const input=document.createElement('textarea');input.value=value;input.style.position='fixed';input.style.opacity='0';document.body.append(input);input.select();const copied=document.execCommand('copy');input.remove();if(!copied)throw new Error('请选中链接手动复制')}
    ElMessage.success('客户链接已复制')
  }catch(e:any){ElMessage.error(e.message||'请选中链接手动复制')}
}
async function reissue(row:Row){
  try{
    const {value}=await ElMessageBox.prompt('为客户重新生成一次性下载链接，原链接将失效。请输入补发原因。','补发客户链接',{inputValidator:v=>v?.trim().length>=3&&v.trim().length<=255||'请填写 3 至 255 字的原因'})
    const result=await post(`/admin/deliveries/${row.id}/reissue`,{reason:value});await load();emit('changed')
    customerLinks.value=(result.lines||[]).flatMap((value:unknown)=>{try{const url=new URL(String(value),location.origin);return url.origin===location.origin&&url.pathname.startsWith('/redeem/delivery/')?[url.href]:[]}catch{return[]}});linkDialog.value=true
  }catch(e:any){if(!['cancel','close'].includes(e))ElMessage.error(e.message)}
}
watch(()=>props.assetId,()=>{tab.value='deliveries';page.value=1;info.value={};history.value={};logs.value=[];repairId.value=undefined;if(props.assetId)void load();else{generation++;controller?.abort()}},{immediate:true})
watch([tab,page],()=>{logs.value=[];repairId.value=undefined;void load()})
const timer=setInterval(()=>{if(props.assetId&&!document.hidden)void load(true)},5000)
onBeforeUnmount(()=>{closed=true;generation++;controller?.abort();clearInterval(timer)})
</script>
<template>
  <el-drawer :model-value="!!assetId" :title="`成品详情 · ${info.asset?.email || ''}`" size="min(1160px, 96vw)" @close="close" destroy-on-close>
    <el-alert v-if="error" :title="error" type="error" :closable="false"/>
    <template v-if="info.asset">
      <div class="asset-summary">
        <div><span>出库状态</span><strong>{{info.asset.inventory_status_label}}</strong></div>
        <div><span>账号状态</span><strong>{{info.asset.health_status_label}}</strong></div>
        <div><span>客户成功下载</span><strong>{{info.asset.download_history_unknown?'至少 ':''}}{{count(info.asset.successful_download_count)}} 次</strong></div>
        <div><span>修复任务</span><strong>{{count(info.asset.repair_count)}} 次</strong></div>
      </div>
      <p class="asset-meta">{{info.asset.team_name || '未关联工作区'}} · {{info.asset.seat_type==='premium'?'高级席位':info.asset.seat_type==='standard'?'标准席位':'席位未记录'}} · 入库 {{time(info.asset.created_at)}}</p>
      <div class="asset-download-tools">
        <el-button type="primary" :loading="downloadBusy==='cpa'" :disabled="downloadUnavailable||!!downloadBusy" @click="directDownload('cpa')">下载 CPA JSON</el-button>
        <el-button :loading="downloadBusy==='sub2api'" :disabled="downloadUnavailable||!!downloadBusy" @click="directDownload('sub2api')">下载 Sub2API JSON</el-button>
        <span class="asset-meta">管理员成功下载 {{adminDownloads}} 次 · 客户领取状态保留</span>
      </div>
      <el-alert v-if="info.asset.download_history_unknown" title="部分历史下载未记录，下载次数为已有记录统计。" type="info" :closable="false"/>
    </template>
    <el-tabs :model-value="tab" @update:model-value="(value: string | number)=>{page=1;tab=String(value)}">
      <el-tab-pane v-for="item in tabs" :key="item.key" :name="item.key" :label="item.label"/>
    </el-tabs>
    <el-alert v-if="tab==='repairs' && history.rows?.some((row:Row)=>row.history_incomplete)" title="部分旧任务曾只保存末尾日志；现存记录完整保留，缺失的早期日志无法补回。" type="info" :closable="false"/>
    <DataTable :rows="historyRows" row-key="event_key" :columns="columns" :loading="busy" :page="history.page || page" :size="25" :total="history.total || 0" :operations-width="tab==='deliveries'?210:150" @page="page=$event">
      <template #cell-successful_download_count="{row}">{{row.download_history_unknown?'至少 ':''}}{{count(row.successful_download_count)}}</template>
      <template #actions="{row}">
        <template v-if="tab==='deliveries'">
          <el-button v-if="row.order_id" link type="primary" @click="router.push({path:'/transactions',query:{tab:'orders',order:row.order_id}});close()">关联订单</el-button>
          <el-button v-if="['pending','delivered'].includes(row.status)" link type="primary" @click="reissue(row)">补发客户链接</el-button>
        </template>
        <el-button v-else-if="tab==='repairs'" link type="primary" @click="emit('task',`repair:${row.task_uuid}`)">查看实时日志</el-button>
        <el-button v-else-if="tab==='timeline' && row.task_key" link type="primary" @click="emit('task',row.task_key)">查看任务日志</el-button>
        <span v-else>—</span>
      </template>
    </DataTable>
    <p class="asset-meta">每 5 秒自动更新 · 所有时间为北京时间 · 缺失的历史信息显示为未记录</p>
  </el-drawer>
  <el-dialog v-model="linkDialog" title="客户下载链接" width="min(720px, 94vw)" append-to-body>
    <p>此链接供客户领取文件，管理员可点击上方 CPA 或 Sub2API 下载按钮直接保存对应格式。</p>
    <div v-for="link in customerLinks" :key="link" class="customer-download-link"><a :href="link" target="_blank" rel="noopener noreferrer">{{link}}</a><el-button @click="copyLink(link)">复制链接</el-button></div>
    <el-alert v-if="!customerLinks.length" title="未获得有效客户链接，请核对补发结果。" type="warning" :closable="false"/>
  </el-dialog>
</template>
<style scoped>
.asset-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:14px}.asset-summary>div{padding:14px 16px;border:1px solid var(--el-border-color-light);border-radius:6px}.asset-summary span{display:block;font-size:12px;color:var(--el-text-color-secondary);margin-bottom:8px}.asset-summary strong{font-size:19px}.asset-meta{font-size:12px;color:var(--el-text-color-secondary);line-height:1.7}@media(max-width:650px){.asset-summary{grid-template-columns:repeat(2,minmax(0,1fr))}}
.asset-download-tools{display:flex;align-items:center;gap:14px;margin:12px 0 18px;flex-wrap:wrap}.customer-download-link{display:flex;align-items:center;gap:14px;margin:16px 0}.customer-download-link a{color:var(--el-color-primary);overflow-wrap:anywhere;min-width:0}
</style>
