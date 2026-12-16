<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { CreditCard, Tickets } from '@element-plus/icons-vue'
import CardRedemption from '../components/CardRedemption.vue'
import PurchaseLink from '../components/PurchaseLink.vue'
import ResourceView from './ResourceView.vue'
import { agentCdkRedemptions } from '../core/agentResources'
import { pageData, request } from '../core/api'
import { useListing } from '../core/listing'
import { purchaseLinkUrl } from '../core/purchaseLink.mjs'

const route = useRoute()
const router = useRouter()
const busy = ref(false)
const historyRevision = ref(0)
const { data, error, load } = useListing(async (_, signal) => {
  const [profile, channel] = await Promise.all([
    pageData('/agent/profile', {}, signal), request('/agent/profile/channel', { signal }),
  ])
  return { ...profile, purchase_url: channel.channel?.purchase_url || '' }
})
const purchaseUrl = computed(() => purchaseLinkUrl(data.value.purchase_url))
const activeTab = computed({
  get: () => route.query.tab === 'cdk' && !route.query.recharge_order ? 'cdk' : 'online',
  set: value => {
    if (!busy.value) void router.replace({ query: { ...route.query, tab: value, page: undefined, recharge_order: undefined } })
  },
})
function redeemed() {
  historyRevision.value++
  window.dispatchEvent(new Event('console:refresh'))
}
</script>

<template>
  <section class="business-page agent-recharge-page">
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon>
      <el-button link @click="load()">重新读取账户</el-button>
    </el-alert>
    <el-tabs v-model="activeTab" class="recharge-tabs">
      <el-tab-pane name="online" :disabled="busy" lazy>
        <template #label><span class="recharge-tab-label"><el-icon><CreditCard /></el-icon>在线充值</span></template>
        <CardRedemption channel="online" :account="data.agent_summary" @busy-change="busy = $event" @redeemed="redeemed" />
      </el-tab-pane>
      <el-tab-pane name="cdk" :disabled="busy" lazy>
        <template #label><span class="recharge-tab-label"><el-icon><Tickets /></el-icon>CDK 兑换</span></template>
        <div v-if="purchaseUrl" class="recharge-purchase"><PurchaseLink :url="purchaseUrl" /></div>
        <CardRedemption channel="cdk" @busy-change="busy = $event" @redeemed="redeemed" />
        <section class="cdk-history" aria-label="CDK 兑换记录">
          <h2>兑换记录</h2>
          <ResourceView :key="historyRevision" :resource="agentCdkRedemptions" />
        </section>
      </el-tab-pane>
    </el-tabs>
  </section>
</template>

<style scoped>
.agent-recharge-page { min-width: 0; max-width: 1180px; margin-inline: auto; }
.recharge-purchase { display: flex; justify-content: flex-end; margin-bottom: 12px; }
.agent-recharge-page :deep(.online-recharge) { padding-bottom: 0; margin-bottom: 0; border-bottom: 0; }
.recharge-tabs { margin-top: 8px; }
.recharge-tab-label { display: inline-flex; align-items: center; gap: 8px; }
.recharge-tabs :deep(.el-tabs__item) { height: 48px; font-size: 14px; }
.cdk-history h2 { margin: 20px 0 0; font-size: 17px; }
</style>
