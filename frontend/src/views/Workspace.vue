<script setup lang="ts">
import { computed, defineAsyncComponent } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { adminMenus, agentMenus, findMenu } from '../core/navigation'
import { agentMode } from '../router'
import { adminGroups } from '../core/adminResources'
import { agentGroups } from '../core/agentResources'
import ResourceView from './ResourceView.vue'
import { money } from '../core/format.mjs'
const AssetInventory = defineAsyncComponent(() => import('./AssetInventory.vue'))
const Accounts = defineAsyncComponent(() => import('./Accounts.vue'))
const Teams = defineAsyncComponent(() => import('./Teams.vue'))
const Settings = defineAsyncComponent(() => import('./Settings.vue'))
const SalesStats = defineAsyncComponent(() => import('./SalesStats.vue'))
const AgentProfile = defineAsyncComponent(() => import('./AgentProfile.vue'))
const AgentCommerce = defineAsyncComponent(() => import('./AgentCommerce.vue'))
const AgentRecharge = defineAsyncComponent(() => import('./AgentRecharge.vue'))
const SupportConversations = defineAsyncComponent(() => import('./SupportConversations.vue'))
const Announcements = defineAsyncComponent(() => import('./Announcements.vue'))
const Dashboard = defineAsyncComponent(() => import('./Dashboard.vue'))
const route = useRoute()
const router = useRouter()
const group = computed(() => (agentMode ? agentGroups : adminGroups)[route.path])
const resource = computed(() => group.value?.resources.find(r => r.key === route.query.tab) || group.value?.resources[0])
const title = computed(() => findMenu(agentMode ? agentMenus : adminMenus, route.path, route.query.tab).item?.label || group.value?.title)
const pageMenu = computed(() => agentMode ? undefined : findMenu(adminMenus, route.path, route.query.tab))
</script>
<template>
  <div class="workspace-view" :class="{ 'cockpit-workspace': !agentMode && route.path === '/dashboard' }">
  <nav v-if="pageMenu?.parent?.children" class="workspace-page-nav" :aria-label="pageMenu.parent.label">
    <el-tabs :model-value="pageMenu.item?.path" @update:model-value="router.push(String($event))">
      <el-tab-pane v-for="item in pageMenu.parent.children" :key="item.path" :name="item.path" :label="item.label" />
    </el-tabs>
  </nav>
  <AssetInventory v-if="!agentMode && route.path === '/inventory' && route.query.tab !== 'manual-inventory'" />
  <Announcements v-else-if="!agentMode && route.path === '/announcements'" />
  <Accounts v-else-if="!agentMode && ['/accounts','/mailboxes'].includes(route.path)" :mailbox="route.path === '/mailboxes'" />
  <Dashboard v-else-if="!agentMode && route.path === '/dashboard'" />
  <Teams v-else-if="!agentMode && route.path === '/'" />
  <Settings v-else-if="!agentMode && route.path === '/settings'" />
  <SalesStats v-else-if="!agentMode && route.path === '/transactions' && route.query.tab === 'stats'" />
  <AgentProfile v-else-if="agentMode && route.path === '/profile'" />
  <AgentCommerce v-else-if="agentMode && route.path === '/commerce'" />
  <AgentRecharge v-else-if="agentMode && route.path === '/recharge'" />
  <SupportConversations v-else-if="(agentMode && route.path === '/support') || (!agentMode && route.path === '/transactions' && route.query.tab === 'support')" :member="agentMode" />
  <section v-else-if="group && resource" class="business-page">
    <header class="page-header"><h1>{{ title }}</h1></header>
    <el-tabs v-if="agentMode && route.path === '/funds'" :model-value="resource.key" @update:model-value="router.replace({ query: { tab: String($event) } })">
      <el-tab-pane label="资金流水" name="funds" />
      <el-tab-pane label="收益明细" name="benefits" />
    </el-tabs>
    <ResourceView :key="resource.key" :resource="resource">
      <template v-if="agentMode" #summary="{ data }"><div v-if="data.agent_summary" class="summary-strip">
        <span>可用积分 <strong>{{ money(data.agent_summary.balance_minor) }}</strong></span><span>等级 <strong>{{ data.agent_summary.level_name }}</strong></span>
        <span v-if="route.path === '/network'">本月佣金积分 <strong class="success-text">{{ money(data.agent_summary.month_commission_minor) }}</strong></span>
      </div>
      </template>
    </ResourceView>
  </section>
  <el-result v-else icon="warning" title="页面不存在"><template #extra><el-button type="primary" @click="router.replace('/')">返回工作台</el-button></template></el-result>
  </div>
</template>
<style scoped>
.workspace-view { min-width: 0; }
.cockpit-workspace { height: 100%; min-height: 0; }
:global(.main-content.cockpit-main) { padding: 0; overflow: hidden; scrollbar-gutter: auto; }
.workspace-page-nav { min-width: 0; max-width: 1800px; margin: 0 auto 12px; }
.workspace-page-nav :deep(.el-tabs__header) { margin: 0; }
.workspace-page-nav :deep(.el-tabs__content) { display: none; }
</style>
