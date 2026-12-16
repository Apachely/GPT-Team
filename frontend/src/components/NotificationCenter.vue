<script setup lang="ts">
import { onBeforeUnmount,ref,watch } from 'vue'
import { Bell,Check,Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { router } from '../router'
import { post,request,type Row } from '../core/api'
import { time } from '../core/format.mjs'
const open=ref(false),data=ref<Row>({items:[],unread_count:0}),unread=ref(true),page=ref(1),error=ref('')
const summary=(item:Row)=>String(item.summary || '').replace('add_phone','补授权').replace('verify_asset','成品核验').replace('账号库','账号工作台')
let controller:AbortController|undefined,timer:ReturnType<typeof setTimeout>|undefined,stopped=false
async function connect() {
  clearTimeout(timer);controller?.abort()
  if(stopped || document.hidden) return
  const current=new AbortController();controller=current
  try { const value=await request(`/admin/notifications?unread=${unread.value}&page=${page.value}`,{signal:current.signal});
    if(!current.signal.aborted){data.value=value;error.value=''}
  } catch(e:any) {if(!current.signal.aborted) error.value=e.message}
  finally {if(!stopped && !current.signal.aborted) timer=setTimeout(connect,5000)}
}
document.addEventListener('visibilitychange',connect)
watch([unread,page],connect,{immediate:true})
watch(open,value=>{if(value) void connect()})
onBeforeUnmount(()=>{stopped=true;clearTimeout(timer);controller?.abort();document.removeEventListener('visibilitychange',connect)})
async function read(row?:Row) {
  try {await post('/admin/notifications/read',row?{keys:[row.key]}:{all:true});connect()}
  catch(e:any){ElMessage.error(e.message)}
}
async function visit(row:Row) {await read(row);open.value=false;await router.push(row.href)}
</script>
<template>
  <el-popover v-model:visible="open" placement="bottom-end" trigger="click" :width="380" popper-class="notification-popover">
    <template #reference><el-badge :value="data.unread_count" :max="99" :hidden="!data.unread_count"><el-button text :icon="Bell" aria-label="通知" :title="`通知 · ${data.unread_count} 条未读`" /></el-badge></template>
    <div class="notification-heading"><strong>通知</strong><span class="spacer"/><el-tooltip content="全部标为已读"><el-button text :icon="Check" aria-label="全部标为已读" @click="read()" /></el-tooltip><el-tooltip content="刷新通知"><el-button text :icon="Refresh" aria-label="刷新通知" @click="connect" /></el-tooltip></div>
    <el-segmented :model-value="unread" :options="[{label:'未读',value:true},{label:'全部',value:false}]" aria-label="通知范围" @update:model-value="unread=$event;page=1" />
    <p v-if="error" role="status" class="error-text">{{ error }}</p>
    <div class="notification-list"><button v-for="item in data.items" :key="item.key" type="button" class="notification-item" :class="{'is-unread':item.unread}" @click="visit(item)"><strong>{{ item.title }}</strong><p>{{ summary(item) }}</p><time>{{ time(item.created_at) }}</time></button><p v-if="!data.items.length" class="notification-empty">{{unread?'暂无未读通知':'暂无通知'}}</p></div>
    <el-pagination v-if="data.total>30" v-model:current-page="page" :page-size="30" :total="data.total" layout="prev,pager,next" small />
  </el-popover>
</template>
<style>
.notification-popover { max-width:calc(100vw - 24px);box-sizing:border-box; }
.notification-heading { display:flex;align-items:center;margin-bottom:12px; }.notification-list { max-height:min(470px,65dvh);overflow:auto;margin-top:12px; }
.notification-item { display:block;text-align:left;box-sizing:border-box;width:100%;padding:12px 8px;border:0;border-bottom:1px solid var(--el-border-color-lighter);background:transparent;color:var(--el-text-color-primary);cursor:pointer;letter-spacing:0; }
.notification-item:hover,.notification-item:focus-visible { background:var(--el-fill-color-light); }.notification-item strong { font-size:13px; }.notification-item p { margin:4px 0;line-height:1.55;overflow-wrap:anywhere;font-size:12px; }.notification-item time,.notification-empty { color:var(--el-text-color-secondary);font-size:11px; }.notification-item.is-unread strong { color:var(--el-color-primary); }.notification-empty { padding:24px 0;text-align:center; }
</style>
