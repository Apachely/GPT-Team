<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance } from 'element-plus'
import { Check, User } from '@element-plus/icons-vue'
import { pageData, post, request } from '../core/api'
import { agentMode, router } from '../router'
import { useSession } from '../core/session'
import { goToLogin } from '../core/authNavigation'
import ImageField from './ImageField.vue'

const props = defineProps<{ modelValue: boolean }>()
const emit = defineEmits<{ 'update:modelValue': [value: boolean] }>()
const session = useSession()
const required = computed(() => !!session.principal?.must_change_password)
const section = ref('profile')
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const profile = reactive({ name: '', avatar: '' })
const initial = ref(JSON.stringify(profile))
const password = reactive({ old_password: '', new_password: '', confirm_password: '' })
const profileForm = ref<FormInstance>()
const passwordForm = ref<FormInstance>()
const profileDirty = computed(() => JSON.stringify(profile) !== initial.value)
const passwordDirty = computed(() => Object.values(password).some(Boolean))
const dirty = computed(() => profileDirty.value || passwordDirty.value)
async function load() {
  loading.value = true
  error.value = ''
  try {
    const value = agentMode ? (await pageData('/agent/profile')).profile
      : required.value ? (await pageData('/admin/settings')).admin_profile : await request('/admin/settings/profile')
    profile.name = value?.[agentMode ? 'display_name' : 'nickname'] || ''
    profile.avatar = value?.avatar || ''
    initial.value = JSON.stringify(profile)
  } catch (e: any) { error.value = e.message }
  finally { loading.value = false }
}
watch(() => props.modelValue, open => {
  if (!open) return
  section.value = required.value || router.currentRoute.value.query.tab === 'password' ? 'password' : 'profile'
  Object.assign(password, { old_password: '', new_password: '', confirm_password: '' })
  void load()
}, { immediate: true })
async function confirmDiscard() {
  if (saving.value || required.value) return false
  if (!dirty.value) return true
  try {
    await ElMessageBox.confirm('尚有未保存的个人设置，确定放弃修改？', '未保存的设置', { confirmButtonText: '放弃修改', cancelButtonText: '继续编辑', type: 'warning' })
    return true
  } catch { return false }
}
async function close(done?: () => void) {
  if (!await confirmDiscard()) return
  emit('update:modelValue', false)
  done?.()
  if (!agentMode && router.currentRoute.value.query.tab === 'password') void router.replace('/settings?tab=general')
}
const removeGuard = router.beforeEach(async to => {
  if (!props.modelValue) return true
  if (required.value) return to.path === '/settings' && to.query.tab === 'password'
  if (!await confirmDiscard()) return false
  emit('update:modelValue', false)
  return true
})
function beforeUnload(event: BeforeUnloadEvent) {
  if (props.modelValue && (dirty.value || saving.value)) { event.preventDefault(); event.returnValue = '' }
}
window.addEventListener('beforeunload', beforeUnload)
onBeforeUnmount(() => { removeGuard(); window.removeEventListener('beforeunload', beforeUnload) })
async function save() {
  if (saving.value || loading.value) return
  const isPassword = section.value === 'password'
  if (!await (isPassword ? passwordForm.value : profileForm.value)?.validate().catch(() => false)) return
  if (isPassword && password.new_password !== password.confirm_password) { error.value = '两次密码不一致'; return }
  if (isPassword && password.new_password.length < 8) { error.value = '新密码至少 8 位'; return }
  saving.value = true
  error.value = ''
  try {
    if (isPassword) {
      await post(agentMode ? '/agent/profile/password' : '/auth/change-password', {
        old_password: password.old_password, new_password: password.new_password,
        [agentMode ? 'password_confirm' : 'confirm_password']: password.confirm_password,
      })
      Object.assign(password, { old_password: '', new_password: '', confirm_password: '' })
      initial.value = JSON.stringify(profile)
      emit('update:modelValue', false)
      session.clear()
      goToLogin()
    } else {
      await post(agentMode ? '/agent/profile' : '/admin/settings/profile', agentMode
        ? { display_name: profile.name } : { nickname: profile.name, avatar: profile.avatar })
      initial.value = JSON.stringify(profile)
      await session.load()
      ElMessage.success('个人资料已保存')
      window.dispatchEvent(new Event('console:refresh'))
    }
  } catch (e: any) { error.value = e.message } finally { saving.value = false }
}
</script>
<template>
  <el-drawer :model-value="modelValue" title="个人设置" class="account-drawer" size="480px"
    :before-close="close" :close-on-click-modal="!required && !saving" :close-on-press-escape="!required && !saving"
    :show-close="!required" append-to-body>
    <div v-loading="loading">
      <div class="account-summary"><el-avatar :size="48" :src="profile.avatar || undefined" :icon="User" /><div><strong>{{ session.principal?.username || session.principal?.email }}</strong><span>{{ agentMode ? '会员账号' : '管理员账号' }}</span></div></div>
      <el-alert v-if="required" title="请先修改初始密码" type="warning" :closable="false" class="form-error" />
      <el-tabs v-model="section" @tab-change="error = ''">
        <el-tab-pane label="个人资料" name="profile" :disabled="required || saving" />
        <el-tab-pane label="修改密码" name="password" :disabled="saving" />
      </el-tabs>
      <el-alert v-if="error" :title="error" type="error" :closable="false" class="form-error" />
      <el-form v-show="section === 'profile'" ref="profileForm" :model="profile" label-position="top" :disabled="saving || loading" @submit.prevent="save">
        <el-form-item v-if="!agentMode" label="头像"><ImageField v-model="profile.avatar" label="头像" :disabled="saving || loading" /></el-form-item>
        <el-form-item :label="agentMode ? '显示名称' : '昵称'" prop="name" :rules="agentMode ? [{ required: true, message: '请填写显示名称' }] : []">
          <el-input v-model="profile.name" :aria-label="agentMode ? '显示名称' : '昵称'" maxlength="100" />
        </el-form-item>
      </el-form>
      <el-form v-show="section === 'password'" ref="passwordForm" :model="password" label-position="top" :disabled="saving || loading" @submit.prevent="save">
        <el-form-item v-for="field in [{ key: 'old_password', label: '原密码' }, { key: 'new_password', label: '新密码 (至少 8 位)' }, { key: 'confirm_password', label: '确认新密码' }]" :key="field.key"
          :label="field.label" :prop="field.key" :rules="[{ required: true, message: `请填写${field.label}` }]">
          <el-input v-model="password[field.key as keyof typeof password]" type="password" show-password :aria-label="field.label" :autocomplete="field.key === 'old_password' ? 'current-password' : 'new-password'" />
        </el-form-item>
      </el-form>
    </div>
    <template #footer><div class="account-footer">
      <el-button v-if="!required" :disabled="saving" @click="close()">关闭</el-button>
      <el-button type="primary" :icon="Check" :loading="saving" :disabled="loading || (section === 'profile' ? !profileDirty : !passwordDirty)" @click="save">{{ section === 'profile' ? '保存资料' : '更新密码' }}</el-button>
    </div></template>
  </el-drawer>
</template>
