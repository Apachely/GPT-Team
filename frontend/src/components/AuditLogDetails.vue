<script setup lang="ts">
import { computed } from 'vue'
import type { Row } from '../core/api'
import { auditLogDetailItems, auditLogPresentation } from '../core/auditLogPresentation.mjs'
const props = defineProps<{ record: Row }>()
const view = computed(() => auditLogPresentation(props.record))
const items = computed(() => auditLogDetailItems(props.record))
</script>

<template>
  <section class="audit-log-detail" aria-label="操作经过与结果">
    <p class="audit-log-summary">{{ view.summary }}</p>
    <dl><div v-for="item in items" :key="item.label"><dt>{{ item.label }}</dt><dd>{{ item.value }}</dd></div></dl>
    <details v-if="record.details && Object.keys(record.details).length">
      <summary>查看脱敏审计详情</summary>
      <pre>{{ JSON.stringify(record.details, null, 2) }}</pre>
    </details>
  </section>
</template>

<style scoped>
.audit-log-summary { margin:0 0 16px;line-height:1.7;overflow-wrap:anywhere; }
dl { margin:0;display:grid;gap:12px; } dl>div { display:grid;grid-template-columns:84px minmax(0,1fr);gap:12px; }
dt { color:var(--el-text-color-secondary); } dd { margin:0;white-space:pre-wrap;overflow-wrap:anywhere; }
details { margin-top:20px; } summary { cursor:pointer;color:var(--el-text-color-secondary); }
pre { overflow:auto;max-height:45vh;white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px; }
</style>
