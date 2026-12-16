<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Connection, Refresh, Search, QuestionFilled, Star, Delete, ArrowUp, ArrowDown } from '@element-plus/icons-vue'
import { post, request, type Row } from '../core/api'
import { offerKey, recommendedOffers, runtimeOffers } from '../core/smsOffers.mjs'

const props = defineProps<{ active: boolean }>()
const emit = defineEmits<{ dirty: [value: boolean]; busy: [value: boolean] }>()
const runtime=ref<Row>({})
const runtimeRevision=ref('')
const execution=reactive({timeout:180,reuse_phone:false,reuse_max:1})
const executionInitial = ref('')
const selections = reactive<Record<string, Row[]>>({smsbower:[], herosms:[]})
const selectionInitial = reactive<Record<string, string>>({})
const countryFilter = ref<string[]>([])
const tierFilter = ref('all')
const selected = computed(() => selections[provider.value])
const providers = [{ label: 'SMSBower', value: 'smsbower' }, { label: 'HeroSMS', value: 'herosms' }]
const provider = ref('smsbower')
const drafts = reactive<Row>({})
const metadata = reactive<Row>({})
const initial = reactive<Record<string, string>>({})
const catalogues = reactive<Row>({})
const quotes = reactive<Row>({})
const failures = reactive<Record<string, string>>({})
const busy = ref(false)
const ready = ref(false)
const initError = ref('')
const abort = new AbortController()
const draft = computed(() => drafts[provider.value])
const meta = computed(() => metadata[provider.value])
const catalog = computed(() => catalogues[provider.value])
const error = computed(() => failures[provider.value] || '')
const options = { signal: abort.signal, timeout: 45000 }
const dirty = computed(() => ready.value && (JSON.stringify(execution) !== executionInitial.value || Object.keys(drafts).some(key => JSON.stringify(drafts[key]) !== initial[key] || JSON.stringify(selections[key]) !== selectionInitial[key])))
const rows = computed(() => (quotes[provider.value]?.rows || []).filter((row: Row) =>
  (!draft.value.in_stock_only || row.stock > 0) &&
  (!draft.value.max_price || Number(row.price) <= draft.value.max_price) &&
  (!countryFilter.value.length || countryFilter.value.includes(row.country)) &&
  (tierFilter.value === 'all' || row.tier === tierFilter.value),
).slice().sort((a:Row,b:Row)=>Number(a.price)-Number(b.price) || Number(b.stock)-Number(a.stock)))
const page = ref(1)
const visibleRows = computed(() => rows.value.slice((page.value - 1) * 10, page.value * 10))
const recommendations = computed(() => recommendedOffers(rows.value))
const currencyLabel = computed(() => catalog.value?.currency_label || meta.value?.currency_label || '平台计价单位（未确认）')
const currency = computed(() => catalog.value?.currency || meta.value?.currency || '平台单位')
const tierName = (row:Row) => row.tier === 'gold' ? '黄金' : '未提供等级'
const selectedLabel = (row:Row) => `${countryName(row.country)} · ${row.provider_id ? '#' + row.provider_id : '平台分配'} · ${row.price ?? row.max_price} ${currency.value}`
const countryName = (id: string) => catalog.value?.countries?.value?.find((row: Row) => row.id === id)?.name || `国家 ID ${id}`
watch(dirty, value => emit('dirty', value))
watch(busy, value => emit('busy', value), { flush: 'sync' })
watch([provider, () => draft.value?.service, () => draft.value?.api_key, () => draft.value?.clear_api_key], (value, old) => {
  if(value[0] !== old[0]) return
  quotes[provider.value] = null
  if (ready.value && old[1] && value[1] !== old[1]) selections[provider.value] = []
  page.value = 1
})
watch(() => [draft.value?.max_price, draft.value?.in_stock_only, countryFilter.value, tierFilter.value], () => { page.value = 1 }, {deep:true})
watch(() => props.active, active => { if (active && !ready.value && !busy.value) void init() }, { immediate: true })
onBeforeUnmount(() => { abort.abort(); emit('dirty', false); emit('busy', false) })

async function init() {
  busy.value = true
  initError.value = ''
  try {
    const data = await request('/console-api/sms/config', options)
    runtime.value=data.runtime.config;runtimeRevision.value=data.runtime.revision
    if(providers.some(row=>row.value===runtime.value.sms_platform)) provider.value=runtime.value.sms_platform
    Object.assign(execution,{timeout:runtime.value.sms_timeout || 180,reuse_phone:runtime.value.sms_reuse_phone || false,reuse_max:runtime.value.sms_phone_success_max || 1})
    executionInitial.value = JSON.stringify(execution)
    for (const { value } of providers) {
      metadata[value] = {...data.providers[value],has_key:data.providers[value].has_key || data.providers[value].runtime_has_key}
      drafts[value] = { ...metadata[value].config, api_key: '', clear_api_key: false }
      if(value===runtime.value.sms_platform || metadata[value].endpoint===runtime.value.sms_base_url) {
        Object.assign(drafts[value],{service:runtime.value.sms_service,country:runtime.value.sms_country,max_price:runtime.value.sms_max_price})
        selections[value] = (runtime.value.sms_offers || []).map((row:Row)=>({...row,price:row.max_price}))
        if (!selections[value].length && runtime.value.sms_country && runtime.value.sms_max_price) selections[value] = [{country:runtime.value.sms_country,provider_id:'',price:runtime.value.sms_max_price}]
      }
      selectionInitial[value] = JSON.stringify(selections[value])
      if(!drafts[value].service) drafts[value].service='dr'
      initial[value] = JSON.stringify(drafts[value])
    }
    ready.value = true
    if(metadata[provider.value].has_key) await fetchCatalogue(provider.value)
  } catch (e: any) { if (!abort.signal.aborted) initError.value = e.message }
  finally { busy.value = false }
}
async function fetchCatalogue(key: string) {
  catalogues[key] = await post(`/console-api/sms/${key}/catalogue`, {}, options)
  quotes[key] = null
  if(!catalogues[key].services?.error && drafts[key].service) {
    try {quotes[key]=await post(`/console-api/sms/${key}/prices`,{service:drafts[key].service,country:''},options)}
    catch(error:any){failures[key]=error.message}
  }
}
async function save(connect = false) {
  if (busy.value) return
  const key = provider.value
  busy.value = true
  failures[key] = ''
  try {
    const changedKey = !!drafts[key].api_key || drafts[key].clear_api_key
    const result = await post(`/console-api/sms/${key}/config`, {
      ...drafts[key], revision: metadata[key].revision,
    }, options)
    metadata[key] = {...metadata[key],...result}
    drafts[key] = { ...result.config, api_key: '', clear_api_key: false }
    initial[key] = JSON.stringify(drafts[key])
    if (changedKey) { catalogues[key] = null; quotes[key] = null }
    ElMessage.success('平台设置已保存')
    if (connect && result.has_key) await fetchCatalogue(key)
  } catch (e: any) { if (!abort.signal.aborted) failures[key] = e.message }
  finally { busy.value = false }
}
async function apply() {
  if(busy.value) return
  busy.value=true;failures[provider.value]=''
  try {
    if(draft.value.api_key || draft.value.clear_api_key) throw new Error('请先保存并连接 API Key')
    if(!selected.value.length) throw new Error('请勾选至少一条报价')
    const offers = runtimeOffers(selected.value)
    const highest = Math.max(...offers.map((row:Row)=>row.max_price))
    if(draft.value.max_price && highest > draft.value.max_price) throw new Error('已选报价超过单号最高价，请移除超价选项或调整上限')
    const result=await post(`/console-api/sms/${provider.value}/apply`,{runtime_revision:runtimeRevision.value,catalog_revision:meta.value.revision,
      service:draft.value.service,country:offers[0].country,max_price:highest,offers,...execution},options)
    runtime.value=result.runtime.config;runtimeRevision.value=result.runtime.revision
    initial[provider.value]=JSON.stringify(draft.value)
    selectionInitial[provider.value]=JSON.stringify(selected.value)
    executionInitial.value=JSON.stringify(execution)
    ElMessage.success(result.message)
  } catch(error:any) { failures[provider.value]=error.message } finally {busy.value=false}
}
function selectQuote(row:Row, checked:boolean) {
  const index=selected.value.findIndex(item=>offerKey(item)===offerKey(row))
  if(!checked) {if(index>=0) selected.value.splice(index,1);return}
  if(index>=0) return
  if(selected.value.length>=20) {ElMessage.warning('最多选择 20 条报价');return}
  selected.value.push({...row})
}
function chooseRecommended() { selections[provider.value] = recommendations.value.map((row:Row)=>({...row})) }
function moveQuote(index:number, offset:number) {
  const target=index+offset
  if(target<0 || target>=selected.value.length) return
  const row=selected.value.splice(index,1)[0]
  selected.value.splice(target,0,row)
}
async function setEnabled(enabled:boolean) {
  if(enabled) {await apply();return}
  if(busy.value) return;busy.value=true
  try {const result=await post('/console-api/sms/disable',{revision:runtimeRevision.value},options);runtime.value=result.runtime.config;runtimeRevision.value=result.runtime.revision;ElMessage.success('后续任务不再使用接码，运行中批次保持原配置')}
  catch(error:any){failures[provider.value]=error.message}finally{busy.value=false}
}
watch(provider,key=>{countryFilter.value=[];tierFilter.value='all';page.value=1;if(ready.value && !busy.value && metadata[key]?.has_key && !catalogues[key]) void refresh()})
async function refresh() {
  if (busy.value) return
  const key = provider.value
  busy.value = true
  failures[key] = ''
  catalogues[key] = null
  quotes[key] = null
  try { await fetchCatalogue(key) }
  catch (e: any) { if (!abort.signal.aborted) failures[key] = e.message }
  finally { busy.value = false }
}
async function prices() {
  if (busy.value) return
  const key = provider.value
  busy.value = true
  failures[key] = ''
  quotes[key] = null
  page.value = 1
  try {
    quotes[key] = await post(`/console-api/sms/${key}/prices`, {
      service: drafts[key].service, country: '',
    }, options)
  } catch (e: any) { if (!abort.signal.aborted) failures[key] = e.message }
  finally { busy.value = false }
}
</script>

<template>
  <section class="sms-provider-panel dialog-two-columns" v-loading="busy">
    <el-alert v-if="initError" :title="initError" type="error" :closable="false" show-icon />
    <el-button v-if="initError" :icon="Refresh" @click="init">重新加载</el-button>
    <template v-if="ready">
      <el-form label-position="top" @submit.prevent="save(true)">
        <el-form-item label="短信平台">
          <el-segmented v-model="provider" :options="providers" :disabled="busy" aria-label="短信平台" />
        </el-form-item>
        <div class="sms-key-row">
          <el-form-item label="API Key" class="sms-key-input">
            <el-input v-model="draft.api_key" type="password" show-password autocomplete="new-password" aria-label="平台 API Key"
              :disabled="busy || draft.clear_api_key" :placeholder="meta.has_key ? '已保存，留空保持原值' : '输入平台 API Key'" />
          </el-form-item>
          <el-button type="primary" :icon="Connection" :disabled="busy || draft.clear_api_key || (!draft.api_key && !meta.has_key)" native-type="submit">保存并连接</el-button>
          <el-tooltip content="刷新余额与项目"><el-button :icon="Refresh" aria-label="刷新平台数据" :disabled="busy || !meta.has_key || !!draft.api_key || draft.clear_api_key" @click="refresh" /></el-tooltip>
        </div>
        <p class="muted">{{ meta.endpoint }}</p>
      </el-form>
      <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
      <div class="sms-account-status">
        <span>账户余额 <strong>{{ catalog?.balance?.value ?? (catalog?.balance?.error ? '查询失败' : '未查询') }}</strong> {{ currency }}</span>
        <span>启用接码 <el-switch :model-value="runtime.sms_platform!=='disabled'" :disabled="busy" aria-label="启用接码" @change="(value:any)=>setEnabled(Boolean(value))" /></span>
        <span v-if="catalog?.updated_at" class="muted">更新于 {{ new Date(catalog.updated_at).toLocaleTimeString() }}</span>
        <el-tooltip :content="`${currencyLabel}；余额与报价不作汇率换算。`"><span class="muted">{{ currencyLabel }}</span></el-tooltip>
      </div>
      <el-alert v-for="part in ['balance', 'services', 'countries'].filter(key => catalog?.[key]?.error)" :key="part"
        :title="`${({balance: '余额', services: '项目', countries: '国家'} as Row)[part]}：${catalog[part].error}`" type="warning" :closable="false" show-icon />
      <el-form label-position="top" class="sms-quote-form" @submit.prevent="prices">
        <div class="dialog-form-grid">
          <el-form-item label="项目">
            <el-select v-model="draft.service" filterable clearable aria-label="短信项目" placeholder="连接后选择项目" :disabled="busy">
              <el-option v-if="draft.service && !catalog?.services?.value?.some((r: Row) => r.id === draft.service)" :value="draft.service" :label="draft.service==='dr'?'OpenAI / ChatGPT (dr)':draft.service" />
              <el-option v-for="item in catalog?.services?.value || []" :key="item.id" :label="`${item.name} (${item.id})`" :value="item.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="国家 / 地区">
            <el-select v-model="countryFilter" multiple collapse-tags collapse-tags-tooltip filterable clearable aria-label="短信国家" placeholder="全部国家 / 地区" :disabled="busy">
              <el-option v-for="item in catalog?.countries?.value || []" :key="item.id" :label="`${item.name} (${item.id})`" :value="item.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="报价上限">
            <template #label><span class="field-label-help">单号最高价（{{ currency }}）<el-tooltip :enterable="false" popper-class="field-help-tooltip" content="0 表示不限制报价筛选；应用时仍以每条已选报价为各自购买上限，超过该报价不购买。"><el-icon tabindex="0" aria-label="单号最高价说明"><QuestionFilled /></el-icon></el-tooltip></span></template>
            <el-input-number :key="'price-'+busy" v-model="draft.max_price" :min="0" :max="1000" :precision="4" :step="0.01" controls-position="right" aria-label="报价上限" :disabled="busy" />
          </el-form-item>
          <el-form-item label="供应商档位">
            <el-select v-model="tierFilter" aria-label="供应商档位" :disabled="busy"><el-option label="全部档位" value="all"/><el-option label="黄金（平台榜单）" value="gold"/><el-option label="未提供等级" value="unknown"/></el-select>
          </el-form-item>
        </div>
        <div class="sms-quote-actions">
          <span class="muted">{{ quotes[provider] ? `共 ${rows.length} 条报价` : '尚未查询报价' }}</span>
          <el-checkbox v-model="draft.in_stock_only" :disabled="busy">仅有库存</el-checkbox>
          <el-button :icon="Search" native-type="submit" :disabled="busy || !meta.has_key || !draft.service || !!draft.api_key || draft.clear_api_key">查询报价</el-button>
        </div>
      </el-form>
      <el-alert v-for="warning in quotes[provider]?.warnings || []" :key="warning" :title="warning" type="warning" :closable="false" show-icon />
      <div v-if="recommendations.length" class="sms-recommendations">
        <div class="sms-quote-actions"><span><strong>候选推荐</strong><el-tooltip content="从当前筛选中选库存不少于 50 的报价；黄金榜单优先，再按价格升序，每国一条，最多三条。不代表接码成功率保证。"><el-icon tabindex="0" aria-label="候选推荐依据"><QuestionFilled/></el-icon></el-tooltip></span><el-button :icon="Star" :disabled="busy" @click="chooseRecommended">选用推荐</el-button></div>
        <div v-for="row in recommendations" :key="offerKey(row)" class="sms-recommendation-row"><el-checkbox :model-value="selected.some(item=>offerKey(item)===offerKey(row))" :disabled="busy" @change="(value:any)=>selectQuote(row,Boolean(value))">{{ selectedLabel(row) }}</el-checkbox><el-tag size="small" :type="row.tier==='gold'?'warning':'info'">{{ row.tier==='gold'?'黄金 · 低价候选':'低价 · 库存候选' }}</el-tag></div>
      </div>
      <el-table :data="visibleRows" max-height="300" empty-text="暂无符合条件的报价" class="sms-prices-table" size="small" :row-key="offerKey">
        <el-table-column label="选用" width="50"><template #default="{row}"><el-checkbox :model-value="selected.some(item=>offerKey(item)===offerKey(row))" :aria-label="`选用 ${selectedLabel(row)}`" :disabled="!row.stock || Number(row.price)<=0 || busy" @change="(value:any)=>selectQuote(row,Boolean(value))"/></template></el-table-column>
        <el-table-column label="国家 / 地区" min-width="115"><template #default="{ row }">{{ countryName(row.country) }}</template></el-table-column>
        <el-table-column label="供应商" width="85"><template #default="{row}">{{row.provider_id ? '#' + row.provider_id : '平台分配'}}</template></el-table-column>
        <el-table-column label="档位" min-width="100"><template #default="{row}"><el-tag size="small" :type="row.tier==='gold'?'warning':'info'">{{tierName(row)}}</el-tag></template></el-table-column>
        <el-table-column prop="price" :label="`单价 ${currency}`" width="100" align="right" />
        <el-table-column prop="stock" label="库存" width="90" align="right" />
      </el-table>
      <el-pagination v-if="rows.length > 10" v-model:current-page="page" :page-size="10" :total="rows.length" layout="prev, pager, next" small />
      <div class="sms-selected-offers">
        <div class="sms-quote-actions"><span><strong>已选报价 {{ selected.length }} / 20</strong><el-tooltip content="按列表顺序使用，只在平台明确返回无号码时尝试下一条。价格上涨或请求结果不明时停止，不自动扩大国家或供应商范围。"><el-icon tabindex="0" aria-label="已选报价执行规则"><QuestionFilled/></el-icon></el-tooltip></span><el-button v-if="selected.length" :icon="Delete" :disabled="busy" @click="selections[provider]=[]">清空</el-button></div>
        <p v-if="!selected.length" class="muted">尚未选用报价</p>
        <ol v-else class="sms-selected-list"><li v-for="(row,index) in selected" :key="offerKey(row)"><span>{{index+1}}. {{selectedLabel(row)}}</span><div><el-tooltip content="上移"><el-button :icon="ArrowUp" :aria-label="`上移报价 ${index+1}`" :disabled="busy || index===0" @click="moveQuote(index,-1)"/></el-tooltip><el-tooltip content="下移"><el-button :icon="ArrowDown" :aria-label="`下移报价 ${index+1}`" :disabled="busy || index===selected.length-1" @click="moveQuote(index,1)"/></el-tooltip><el-tooltip content="移除"><el-button :icon="Delete" :aria-label="`移除报价 ${index+1}`" :disabled="busy" @click="selectQuote(row,false)"/></el-tooltip></div></li></ol>
      </div>
      <el-form label-position="top" style="margin-top:20px"><div class="dialog-form-grid">
        <el-form-item label="短信等待时间（秒）"><el-input-number :key="'timeout-'+busy" v-model="execution.timeout" :min="30" :max="900" controls-position="right" aria-label="短信等待时间" :disabled="busy" /></el-form-item>
        <el-form-item label="号码复用"><el-switch v-model="execution.reuse_phone" aria-label="号码复用" :disabled="busy" /></el-form-item>
        <el-form-item v-if="execution.reuse_phone" label="单号成功次数上限"><el-input-number v-model="execution.reuse_max" :min="1" :max="10" controls-position="right" /></el-form-item>
      </div><el-tooltip content="只复用平台仍允许使用且未超租期的号码；被拒绝或到达上限后停止复用，不保证每个号码都支持。"><span class="muted">号码复用条件</span></el-tooltip></el-form>
      <div class="sms-quote-actions sms-apply-footer"><span class="muted">当前通道：{{ runtime.sms_platform==='disabled'?'未启用':runtime.sms_platform }} · 已应用 {{ runtime.sms_offers?.length || (runtime.sms_country ? 1 : 0) }} 条报价</span><el-button type="primary" :icon="Connection" :disabled="busy || !meta.has_key || !selected.length || !draft.service" @click="apply">应用到后续任务</el-button></div>
    </template>
  </section>
</template>
