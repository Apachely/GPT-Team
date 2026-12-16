<!-- Adapted from Koi-UI LayoutVertical/Main/Logo. MIT: LICENSE-KOI-UI. -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Fold, Expand, Refresh, FullScreen, User, SwitchButton, ArrowDown, Moon, Sunny, Reading } from '@element-plus/icons-vue'
import { router, agentMode } from '../router'
import { post, request } from '../core/api'
import { useSession } from '../core/session'
import { ElMessage } from 'element-plus'
import AsideMenu from '../components/AsideMenu.vue'
import { adminMenus, adminSidebarMenus, agentMenus, agentMenusForAccess, findMenu } from '../core/navigation'
import { goToLogin } from '../core/authNavigation'
import { dark, themeChanging, toggleTheme } from '../core/appearance'
import { adminReadable, toggleAdminReadable } from '../core/adminReadability'
import AccountDrawer from '../components/AccountDrawer.vue'
import NotificationCenter from '../components/NotificationCenter.vue'
import AnnouncementBar from '../components/AnnouncementBar.vue'
import VersionInfo from '../components/VersionInfo.vue'
const session = useSession()
const route = useRoute()
function savedCollapse() { try { return localStorage.getItem('console:collapse') === '1' } catch { return false } }
const collapse = ref(savedCollapse())
const mobile = ref(window.innerWidth < 800)
const mobileOpen = ref(false)
const accountOpen = ref(false)
const distributionEnabled = ref(false)
const distributionAccessLoaded = ref(!agentMode)
const accessError = ref('')
const menus = computed(() => {
  const source = agentMode ? agentMenus : adminMenus
  if (!agentMode) return source
  return agentMenusForAccess(distributionEnabled.value)
})
const menu = ref<{ open: (index: string) => void }>()
const currentMenu = computed(() => findMenu(menus.value, route.path, route.query.tab))
const sidebarMenus = computed(() => agentMode ? menus.value : adminSidebarMenus)
const sidebarActive = computed(() => agentMode ? active.value.path : currentMenu.value.parent?.path || route.path)
const active = computed(() => currentMenu.value.item || { path: route.path, label: '页面不存在' })
const collapsed = computed(() => !mobile.value && collapse.value)
const toggleLabel = computed(() => mobile.value ? (mobileOpen.value ? '关闭菜单' : '打开菜单') : (collapse.value ? '展开菜单' : '收起菜单'))
async function openCurrentMenu() {
  await nextTick()
  if (agentMode && !collapsed.value && currentMenu.value.parent?.children) menu.value?.open(currentMenu.value.parent.path)
}
async function loadDistributionAccess() {
  if (!agentMode) return
  try {
    const summary = await request('/agent/capabilities')
    distributionEnabled.value = summary.distribution_enabled === true
    distributionAccessLoaded.value = true
    accessError.value = ''
  } catch (error: any) {
    // A transient transport failure is not a permission revocation.
    if (!distributionAccessLoaded.value) accessError.value = error.message || '账户状态暂未加载'
  }
}
watch(() => route.fullPath, async () => {
  mobileOpen.value = false
  if (!agentMode && route.path === '/settings' && route.query.tab === 'password') accountOpen.value = true
  await openCurrentMenu()
}, { immediate: true })
watch(() => session.principal?.must_change_password, value => { if (value) accountOpen.value = true }, { immediate: true })
watch(collapse, value => { try { localStorage.setItem('console:collapse', value ? '1' : '0') } catch {} })
watch(collapsed, openCurrentMenu)
watch([distributionAccessLoaded, () => route.path, () => route.query.tab], ([loaded, path, tab]) => {
  if (!loaded || !agentMode) return
  if (!distributionEnabled.value && ['/commerce', '/network'].includes(path)) router.replace('/')
  else if (!distributionEnabled.value && path === '/announcements' && tab === 'manage') router.replace('/announcements?tab=received')
})
onMounted(loadDistributionAccess)
let eventTimer: ReturnType<typeof setTimeout> | undefined
let polling = false
let pollDelay = 5000
let cursor = 0
let commerceSignature = ''
let stopped = false
async function pollCommerce() {
  if (!agentMode || polling || document.hidden || stopped) return
  if (!distributionAccessLoaded.value) return
  polling = true
  try {
    const state = await request(`/agent/commerce/state?after=${cursor}`)
    if (stopped) return
    if (state.enabled) {
      const signature = JSON.stringify([state.membership, state.grant, state.catalog_revision, state.quotes_allowed])
      const changed = state.events.length > 0 || (commerceSignature !== '' && signature !== commerceSignature)
      commerceSignature = signature
      cursor = state.cursor
      if (changed) {
        pollDelay = 5000
        window.dispatchEvent(new Event('console:refresh'))
        await loadDistributionAccess()
      } else pollDelay = Math.min(30000, pollDelay * 2)
    } else pollDelay = 30000
  } catch { pollDelay = Math.min(60000, pollDelay * 2) }
  finally {
    polling = false
    scheduleCommerce()
  }
}
function scheduleCommerce() {
  if (eventTimer) clearTimeout(eventTimer)
  if (!agentMode || document.hidden || stopped) return
  eventTimer = setTimeout(pollCommerce, pollDelay)
}
function wakeCommerce() {
  pollDelay = 5000
  if (eventTimer) clearTimeout(eventTimer)
  void pollCommerce()
}
watch(distributionAccessLoaded, loaded => {
  if (loaded) wakeCommerce()
})
onMounted(() => {
  if (agentMode) {
    wakeCommerce()
    document.addEventListener('visibilitychange', wakeCommerce)
  }
})
onBeforeUnmount(() => {
  stopped = true
  if (eventTimer) clearTimeout(eventTimer)
  document.removeEventListener('visibilitychange', wakeCommerce)
})
function resize() { mobile.value = window.innerWidth < 800; if (!mobile.value) mobileOpen.value = false }
function openAccount() { mobileOpen.value = false; accountOpen.value = true }
window.addEventListener('resize', resize)
window.addEventListener('console:account', openAccount)
onBeforeUnmount(() => { window.removeEventListener('resize', resize); window.removeEventListener('console:account', openAccount) })
function toggle() { if (mobile.value) mobileOpen.value = !mobileOpen.value; else collapse.value = !collapse.value }
function refresh() { void loadDistributionAccess(); window.dispatchEvent(new Event('console:refresh')) }
async function command(value: string) {
  if (value === 'profile') return openAccount()
  try { await post(agentMode ? '/agent/auth/logout' : '/auth/logout'); session.clear(); goToLogin() }
  catch (e: any) { ElMessage.error(e.message) }
}
async function fullscreen() {
  try { if (document.fullscreenElement) await document.exitFullscreen(); else await document.documentElement.requestFullscreen() } catch { ElMessage.info('当前浏览器不支持全屏') }
}
</script>
<template>
  <el-container class="layout-container layout-vertical">
    <transition name="scrim"><div v-if="mobile && mobileOpen" class="mobile-scrim" @click="mobileOpen = false" /></transition>
    <el-aside id="workspace-navigation" :class="['layout-aside', { 'mobile-open': mobileOpen, 'is-collapsed': collapsed }]" :width="collapsed ? '72px' : '200px'">
      <div class="koi-logo"><img :src="session.brand.site_logo" alt="" /><div v-if="mobile || !collapse" class="brand-copy"><strong>{{ session.brand.site_name }}</strong><small>{{ agentMode ? '会员工作台' : '运营管理中心' }}</small></div></div>
      <div class="layout-menu-scroller">
        <el-menu ref="menu" :default-active="sidebarActive" :default-openeds="agentMode && !collapsed && currentMenu.parent?.children ? [currentMenu.parent.path] : []" :collapse="collapsed" :collapse-transition="false" popper-class="console-menu-popper" popper-effect="light" :show-timeout="160" :hide-timeout="0" :persistent="false" unique-opened @select="(path: string) => router.push(path)">
          <AsideMenu :items="sidebarMenus" />
        </el-menu>
      </div>
      <VersionInfo :collapsed="collapsed" @open="mobileOpen = false" />
    </el-aside>
    <el-container class="layout-body">
      <el-header class="layout-header">
        <el-tooltip :content="toggleLabel"><span class="menu-toggle-wrap"><el-button class="menu-toggle" text :icon="collapsed ? Expand : Fold" :aria-label="toggleLabel" :aria-expanded="String(mobile ? mobileOpen : !collapse)" aria-controls="workspace-navigation" @click="toggle" /></span></el-tooltip>
        <el-breadcrumb><el-breadcrumb-item>{{ agentMode ? '会员工作台' : '管理工作台' }}</el-breadcrumb-item><el-breadcrumb-item v-if="currentMenu.parent?.children">{{ currentMenu.parent.label }}</el-breadcrumb-item><el-breadcrumb-item>{{ active.label }}</el-breadcrumb-item></el-breadcrumb>
        <span class="spacer" />
        <NotificationCenter v-if="!agentMode" />
        <AnnouncementBar v-if="agentMode && distributionAccessLoaded" />
        <el-tooltip content="刷新数据"><el-button class="header-refresh" text :icon="Refresh" aria-label="刷新数据" @click="refresh" /></el-tooltip>
        <el-tooltip content="全屏"><el-button class="desktop-only" text :icon="FullScreen" aria-label="全屏" @click="fullscreen" /></el-tooltip>
        <el-tooltip v-if="!agentMode" :content="adminReadable ? '关闭老登模式' : '开启老登模式'"><el-button class="readability-toggle" :class="{ 'is-active': adminReadable }" text :icon="Reading" aria-label="老登模式" :aria-pressed="String(adminReadable)" @click="toggleAdminReadable"><span>老登模式</span></el-button></el-tooltip>
        <el-tooltip :content="dark ? '切换浅色模式' : '切换夜间模式'"><el-button class="theme-toggle" text :icon="dark ? Sunny : Moon" :aria-label="dark ? '切换浅色模式' : '切换夜间模式'" :aria-busy="themeChanging" @click="toggleTheme" /></el-tooltip>
        <el-dropdown @command="command"><el-button class="account-trigger" text :icon="User" aria-label="账号菜单"><span>{{ session.principal?.display_name || session.principal?.username }}</span><el-icon class="dropdown-mark"><ArrowDown /></el-icon></el-button><template #dropdown><el-dropdown-menu><el-dropdown-item command="profile" :icon="User">个人设置</el-dropdown-item><el-dropdown-item command="logout" divided :icon="SwitchButton">退出登录</el-dropdown-item></el-dropdown-menu></template></el-dropdown>
      </el-header>
      <el-main class="main-content" :class="{ 'cockpit-main': !agentMode && route.path === '/dashboard' }">
        <el-result v-if="agentMode && !distributionAccessLoaded && accessError" icon="warning" title="账户状态暂未加载" :sub-title="accessError"><template #extra><el-button :icon="Refresh" @click="loadDistributionAccess">重试</el-button></template></el-result>
        <el-skeleton v-else-if="agentMode && !distributionAccessLoaded" :rows="5" animated />
        <router-view v-if="distributionAccessLoaded" v-slot="{ Component }"><transition name="fade-default" mode="out-in" appear><component :is="Component" :key="active.path" /></transition></router-view>
      </el-main>
    </el-container>
    <AccountDrawer v-model="accountOpen" />
  </el-container>
</template>
