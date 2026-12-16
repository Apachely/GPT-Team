<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Refresh, InfoFilled } from '@element-plus/icons-vue'
import { time } from '../core/format.mjs'
import type { Row } from '../core/api'
const props = defineProps<{ quota?: Row; loading?: boolean }>()
defineEmits<{ refresh: [] }>()
const clock = ref(Date.now())
const timer = setInterval(() => { clock.value = Date.now() }, 30000)
onBeforeUnmount(() => clearInterval(timer))
const windows = computed<Row[]>(() => Array.isArray(props.quota?.windows) ? props.quota!.windows.map((window: Row) => window.reset_at && Date.parse(window.reset_at) <= clock.value ? { ...window, remaining_percent: null, reset_pending: true } : window) : [])
const stale = computed(() => props.quota?.stale || (props.quota?.fresh_until && Date.parse(props.quota.fresh_until) <= clock.value))
const tone = (percent: number) => stale.value ? '#929b9f' : percent <= 10 ? '#c63d4e' : percent <= 30 ? '#b48a25' : '#258377'
const message = computed(() => props.loading ? '查询中' : !props.quota ? '尚未获取额度' : props.quota.message || (stale.value ? '上次数据' : '已同步'))
const remaining = (window: Row) => typeof window.remaining_percent === 'number' ? `${window.remaining_percent}%` : window.reset_pending ? '待同步' : '未知'
</script>
<template>
  <div class="quota-cell" :class="{ stale }" :aria-busy="loading">
    <div class="quota-rows">
      <div v-for="(window, index) in windows.slice(0, 2)" :key="`${window.kind}-${index}`" class="quota-window">
        <div class="quota-caption"><span>{{ window.label }}</span><b>{{ remaining(window) }}</b></div>
        <el-progress v-if="typeof window.remaining_percent === 'number'" :percentage="window.remaining_percent" :show-text="false" :stroke-width="3" :color="tone(window.remaining_percent)" :aria-label="`${window.label}剩余额度`" />
        <div v-else class="quota-unknown" role="img" :aria-label="`${window.label}额度未知`" />
      </div>
      <span v-if="!windows.length" class="quota-message" :title="message">{{ message }}</span>
    </div>
    <div class="quota-tools">
      <el-tooltip content="刷新额度"><el-button link :icon="Refresh" :loading="loading" :disabled="loading" aria-label="刷新额度" @click="$emit('refresh')" /></el-tooltip>
      <el-popover trigger="click" placement="left-start" :width="310">
        <template #reference><el-button link :icon="InfoFilled" aria-label="查看额度详情" title="查看额度详情" /></template>
        <section class="quota-detail">
          <h3>额度详情</h3>
          <div v-for="(window, index) in windows" :key="index" class="quota-detail-window">
            <div class="quota-caption"><span>{{ window.label }}</span><b>{{ remaining(window) }}</b></div>
            <el-progress v-if="typeof window.remaining_percent === 'number'" :percentage="window.remaining_percent" :show-text="false" :stroke-width="5" :color="tone(window.remaining_percent)" />
            <p>重置 {{ time(window.reset_at) }}</p>
          </div>
          <p>{{ message }}</p><p v-if="quota?.last_success_at">更新 {{ time(quota.last_success_at) }}</p>
        </section>
      </el-popover>
    </div>
  </div>
</template>
<style scoped>
.quota-cell { width: 100%; min-width: 150px; height: 58px; display: grid; grid-template-columns: minmax(0, 1fr) 24px; align-items: center; gap: 6px; letter-spacing: 0; }
.quota-rows { min-width: 0; display: flex; flex-direction: column; gap: 6px; }
.quota-caption { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: 12px; line-height: 17px; margin-bottom: 2px; }
.quota-caption span { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.quota-caption b { flex-shrink: 0; font-weight: 600; }
.quota-tools { display: grid; gap: 2px; }
.quota-tools .el-button { width: 24px; height: 24px; padding: 3px; margin: 0; }
.quota-message { font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--el-text-color-secondary); }
.quota-unknown { height: 3px; background: var(--el-fill-color); border: 1px dashed var(--el-border-color); border-radius: 2px; }
.stale .quota-caption { color: var(--el-text-color-secondary); }
.quota-detail h3 { font-size: 14px; margin: 0 0 12px; }
.quota-detail p { font-size: 12px; line-height: 1.5; margin: 5px 0; color: var(--el-text-color-secondary); overflow-wrap: anywhere; }
.quota-detail-window + .quota-detail-window { margin-top: 12px; }
</style>
