<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { router, agentMode } from './router'
import { useSession } from './core/session'
import { ApiError } from './core/api'
import KoiLayout from './layouts/KoiLayout.vue'
import { goToLogin } from './core/authNavigation'
const session = useSession()
const route = useRoute()
const error = ref('')
const busy = ref(false)
async function authenticate() {
  if (busy.value || session.ready) return
  busy.value = true
  error.value = ''
  try {
    await session.load()
    const expected = agentMode ? 'agent' : 'super_admin'
    if (session.principal?.role !== expected) {
      error.value = agentMode ? '此账号不是会员账号，请使用会员账号登录' : '此账号没有管理员权限'
      return
    }
    if (session.principal?.must_change_password) await router.replace('/settings?tab=password')
  } catch (e: any) {
    if (e instanceof ApiError && e.status === 401) goToLogin(route.fullPath)
    else error.value = e.message
  } finally { busy.value = false }
}
function expired() {
  session.clear()
  ElMessage.warning('登录已失效，请重新登录')
  goToLogin(route.fullPath)
}
watch(() => route.fullPath, authenticate, { immediate: true })
void session.loadBrand().catch(() => {})
window.addEventListener('console:session-expired', expired)
onBeforeUnmount(() => window.removeEventListener('console:session-expired', expired))
</script>
<template>
  <div v-if="error" class="startup-state"><el-result icon="warning" :title="error"><template #extra><el-button @click="session.clear(); authenticate()">重试</el-button><el-button @click="goToLogin()">返回登录</el-button></template></el-result></div>
  <KoiLayout v-else-if="session.ready" />
  <div v-else class="startup-state"><el-skeleton :rows="6" animated /></div>
</template>
