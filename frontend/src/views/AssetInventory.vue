<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Upload, Search, Refresh, Document, Download, Delete } from '@element-plus/icons-vue'
import { download, post, request, type Row } from '../core/api'
import { queryString, stableIdempotencyKey } from '../core/format.mjs'
import { accountPlan, planLabel, planSource } from '../core/accountDisplay.mjs'
import { useListing } from '../core/listing'
import { text, textarea, select, type FormSpec } from '../core/forms'
import DataTable, { type Column } from '../components/DataTable.vue'
import TablePanel from '../components/TablePanel.vue'
import FormDialog from '../components/FormDialog.vue'
import QuotaBars from '../components/QuotaBars.vue'
import AssetHistoryDrawer from '../components/AssetHistoryDrawer.vue'
import TaskHistoryDrawer from '../components/TaskHistoryDrawer.vue'
const route=useRoute()
const {data,loading,error,load,query}=useListing((q,signal)=>request(`/admin/json-assets/inventory?${queryString({q:q.q,page:q.page||1,page_size:25,inventory_status:q.status,health_status:q.health})}`,{signal}))
const search=ref(String(route.query.q||'')), filter=ref(String(route.query.status||'')), health=ref(String(route.query.health||''))
const assetId=ref<number|null>(route.query.asset?Number(route.query.asset):null)
const taskOpen=ref(false), taskKey=ref(''), form=ref<FormSpec|null>(null), actionBusy=ref(false)
const selected=ref<Row[]>([]), allPages=ref(false)
const selectionScope=computed(()=>JSON.stringify([route.query.q||'',route.query.status||'',route.query.health||'',route.query.page||1]))
function toggleAllPages(){allPages.value=!allPages.value;selected.value=[]}
const inventories=[{key:'',label:'全部成品',count:'all'},{key:'in_stock',label:'在库',count:'in_stock'},{key:'outbound',label:'出库中',count:'outbound'},{key:'delivered',label:'已出库',count:'delivered'}]
const healthOptions:Record<string,string>={normal:'正常',pending:'待核验',repairing:'修复中',abnormal:'异常',expired:'已失效'}
const rows=computed<Row[]>(()=>data.value.rows||[])
const columns:Column[]=[
  {key:'email',label:'账号邮箱',minWidth:230},{key:'inventory_status',label:'出库状态',width:110},{key:'health_status',label:'账号状态',width:110},
  {key:'account_plan',label:'套餐',width:100},{key:'team_name',label:'工作区',minWidth:135},{key:'seat_type',label:'席位',type:'status',width:100,format:r=>r.seat_type==='premium'?'高级':r.seat_type==='standard'?'标准':'未记录'},
  {key:'quota',label:'剩余额度',width:200},{key:'successful_download_count',label:'成功下载',width:110},{key:'last_claim_at',label:'最近领取',type:'time',width:175},
  {key:'created_at',label:'入库时间',type:'time',width:175},{key:'delivered_at',label:'出库时间',type:'time',width:175},{key:'last_validated_at',label:'最近核验',type:'time',width:175},
]
const quotaValues=ref<Record<number,Row>>({}),quotaBusy=ref<Record<number,boolean>>({})
let closed=false, quotaController=new AbortController()
async function quota(row:Row,force=false){
  if(quotaBusy.value[row.id]||closed)return
  quotaBusy.value[row.id]=true
  try{const result=await post(`/admin/json-assets/quota/assets/${row.id}`,{force},{signal:quotaController.signal});if(!closed)quotaValues.value[row.id]=result.quota}
  catch(e:any){if(!closed&&e.name!=='AbortError')quotaValues.value[row.id]={...(row.quota||{}),status:'error',stale:true,message:e.message}}
  finally{quotaBusy.value[row.id]=false}
}
function openTask(key=''){taskKey.value=key;taskOpen.value=true}
function importAsset(){form.value={title:'导入成品账号',fileImport:{field:'payload_json',accept:'.json'},fields:[{...text('email','账号邮箱'),placeholder:'自动读取 JSON 邮箱'},select('seat_type','席位类型',{auto:'自动识别',standard:'标准席位',premium:'高级席位'},'auto'),textarea('payload_json','账号 JSON',true)],submit:v=>post('/admin/json-assets/assets/manual',v),submitLabel:'提交核验'}}
async function saved(value:Row){await load();if(value.job_id)openTask(`operation:${value.job_id}`);else if(value.asset_id)assetId.value=value.asset_id}
async function repair(row:Row){
  if(actionBusy.value)return;actionBusy.value=true
  try{const value=await post('/admin/json-assets/accounts/refresh',{asset_ids:[row.id]});if(value.jobs?.[0])openTask(`repair:${value.jobs[0].task_uuid}`);await load(true)}catch(e:any){ElMessage.error(e.message)}finally{actionBusy.value=false}
}
async function revoke(row:Row){try{await ElMessageBox.confirm('撤销后此账号不再可售，历史记录会保留。','撤销成品',{type:'warning'});await post(`/admin/json-assets/assets/${row.id}/revoke`);await load()}catch(e:any){if(!['cancel','close'].includes(e))ElMessage.error(e.message)}}
async function bulkExport(format:'cpa'|'sub2api'){
  if(actionBusy.value || (!allPages.value && !selected.value.length)) return
  actionBusy.value=true
  try{
    const body=allPages.value
      ? {scope:'all',q:search.value,inventory_status:filter.value,health_status:health.value,format}
      : {asset_ids:selected.value.map(row=>row.id),format}
    await download('/admin/json-assets/inventory/assets/bulk-export',
      `${format}-${new Date().toISOString().replace(/[-:TZ.]/g,'').slice(0,14)}.json`,body)
    ElMessage.success(`已导出 ${allPages.value ? data.value.total || 0 : selected.value.length} 个成品`)
  }catch(e:any){ElMessage.error(e.message)}
  finally{actionBusy.value=false}
}
async function bulkDelete(){
  if(actionBusy.value || (!allPages.value && !selected.value.length)) return
  const count=allPages.value ? (data.value.total||0) : selected.value.length
  try{
    await ElMessageBox.confirm(`确认删除 ${count} 个成品？已出库或出库中的成品会被保护，历史记录不会被强制清理。`,'批量删除成品',{type:'warning',confirmButtonText:'确认删除',cancelButtonText:'取消'})
  }catch{return}
  actionBusy.value=true
  try{
    const body=allPages.value
      ? {scope:'all',q:search.value,inventory_status:filter.value,health_status:health.value}
      : {asset_ids:selected.value.map(row=>row.id)}
    const result=await post('/admin/json-assets/inventory/assets/bulk-delete',body)
    ElMessage.success(result.message||'删除完成')
    selected.value=[];allPages.value=false;await load()
  }catch(e:any){ElMessage.error(e.message)}
  finally{actionBusy.value=false}
}
watch(()=>route.query,()=>{search.value=String(route.query.q||'');filter.value=String(route.query.status||'');health.value=String(route.query.health||'');if(route.query.asset)assetId.value=Number(route.query.asset)})
const poll=setInterval(()=>{if(!document.hidden&&!loading.value&&!form.value)void load(true)},6000)
watch(selectionScope,()=>{selected.value=[];allPages.value=false})
onBeforeUnmount(()=>{closed=true;quotaController.abort();clearInterval(poll)})
</script>
<template>
 <section class="business-page">
  <header class="page-header"><h1>成品库存</h1></header>
  <div class="inventory-overview"><button v-for="item in inventories" :key="item.key" :class="{active:filter===item.key}" @click="filter=item.key;query({status:item.key,page:1})"><span>{{item.label}}</span><strong>{{data.counts?.[item.count]??'—'}}</strong></button></div>
  <TablePanel :loading="loading" compact @refresh="load()">
   <template #commands><el-button :icon="Document" @click="openTask()">任务记录</el-button><el-button type="primary" :icon="Upload" @click="importAsset">导入成品 JSON</el-button></template>
   <template #search><form class="filter-bar" @submit.prevent="query({q:search,status:filter,health,page:1})">
    <el-input v-model="search" :prefix-icon="Search" placeholder="搜索邮箱、工作区、卡密或任务" aria-label="搜索成品" class="search-input" clearable/>
    <el-select v-model="health" placeholder="全部账号状态" aria-label="账号状态" class="filter-select" clearable><el-option v-for="(label,key) in healthOptions" :key="key" :label="label" :value="key"/></el-select>
    <div class="filter-actions"><el-button type="primary" native-type="submit" :icon="Search">查询</el-button><el-button :icon="Refresh" @click="search='';filter='';health='';query({q:'',status:'',health:'',page:1})">重置</el-button></div>
   </form></template>
   <template #actions>
    <span class="selection-count">{{allPages ? `已全选全部 ${data.total||0} 个成品（跨页）` : selected.length ? `已选择 ${selected.length} 个成品` : `共 ${data.total||0} 个成品`}}</span>
    <el-button v-if="(data.total||0)>25" size="small" :type="allPages?'primary':'default'" @click="toggleAllPages">全选全部 {{data.total||0}} 个</el-button>
    <el-button :icon="Download" :disabled="actionBusy||(!allPages&&!selected.length)" @click="bulkExport('cpa')">导出 CPA JSON</el-button>
    <el-button :icon="Download" :disabled="actionBusy||(!allPages&&!selected.length)" @click="bulkExport('sub2api')">导出 Sub2API JSON</el-button>
    <el-button :icon="Delete" type="danger" plain :disabled="actionBusy||(!allPages&&!selected.length)" @click="bulkDelete">删除</el-button>
    <span class="inventory-note">额度仅在点击单行刷新后查询</span>
   </template>
   <el-alert v-if="error" :title="error" type="error" :closable="false"/>
   <DataTable :rows="rows" :columns="columns" :loading="loading" :selectable="true" :selection="selected" :selection-scope="selectionScope" :total="data.total||0" :page="data.page||1" :size="25" :operations-width="210" @selection="selected=$event" @page="query({page:$event})">
    <template #cell-email="{row}"><el-button link type="primary" @click="assetId=row.id">{{row.email}}</el-button></template>
    <template #cell-inventory_status="{row}"><el-button link type="primary" @click="assetId=row.id"><el-tag :type="row.inventory_status==='delivered'?'info':row.inventory_status==='in_stock'?'success':'warning'" size="small">{{row.inventory_status_label}}</el-tag></el-button></template>
    <template #cell-health_status="{row}"><el-tooltip :content="row.validation_error||row.health_status_label"><el-tag :type="row.health_status==='normal'?'success':row.health_status==='repairing'?'primary':row.health_status==='pending'?'info':'warning'" size="small">{{row.health_status_label}}</el-tag></el-tooltip></template>
    <template #cell-account_plan="{row}"><el-tooltip :content="planSource(accountPlan(row,quotaValues[row.id]||row.quota))"><span>{{planLabel(accountPlan(row,quotaValues[row.id]||row.quota).type)}}</span></el-tooltip></template>
    <template #cell-quota="{row}"><QuotaBars :quota="quotaValues[row.id]||row.quota" :loading="quotaBusy[row.id]" @refresh="quota(row,true)"/></template>
    <template #cell-successful_download_count="{row}">{{row.download_history_unknown?'至少 ':''}}{{row.successful_download_count??'未记录'}}</template>
    <template #actions="{row}"><el-button link type="primary" @click="assetId=row.id">详情</el-button><el-button link :disabled="actionBusy||!['ready','reserved','delivered'].includes(row.status)" @click="repair(row)">修复凭据</el-button><el-button v-if="row.status==='ready'" link type="danger" @click="revoke(row)">撤销</el-button><el-button v-if="row.status==='quarantined'" link @click="post(`/admin/json-assets/assets/${row.id}/verify`, {}, {headers:{'Idempotency-Key':stableIdempotencyKey()}}).then(saved).catch(e=>ElMessage.error(e.message))">核验</el-button></template>
   </DataTable>
  </TablePanel>
  <AssetHistoryDrawer :asset-id="assetId" @close="assetId=null" @task="openTask" @changed="load(true)"/>
  <TaskHistoryDrawer :open="taskOpen" :initial-key="taskKey" @close="taskOpen=false" @changed="load(true)"/>
  <FormDialog :spec="form" @close="form=null" @saved="saved"/>
 </section>
</template>
<style scoped>
.inventory-overview{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));margin-bottom:18px;background:var(--el-bg-color);border:1px solid var(--el-border-color-light);border-radius:5px}.inventory-overview button{text-align:left;border:0;border-right:1px solid var(--el-border-color-light);border-bottom:2px solid transparent;padding:18px 20px;background:transparent;color:var(--el-text-color-primary);cursor:pointer}.inventory-overview button:last-child{border-right:0}.inventory-overview button.active{border-bottom-color:var(--el-color-primary);background:var(--el-color-primary-light-9)}.inventory-overview span{display:block;font-size:13px;margin-bottom:8px}.inventory-overview strong{font-size:25px}.inventory-note{font-size:12px;color:var(--el-text-color-secondary)}@media(max-width:650px){.inventory-overview{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
