<script setup lang="ts">
import { computed } from 'vue'
import { ArrowLeft, ArrowRight } from '@element-plus/icons-vue'
const props = defineProps<{ page: number; total: number; label: string }>()
const emit = defineEmits<{ change: [direction: number] }>()
const pages = computed(() => Math.max(1, Math.ceil(props.total / 4)))
</script>
<template>
  <div class="cockpit-pager">
    <span>{{ String(page + 1).padStart(2, '0') }} / {{ String(pages).padStart(2, '0') }}</span>
    <button type="button" :disabled="pages < 2" :aria-label="`上一页${label}`" :title="`上一页${label}`" @click="emit('change', -1)"><el-icon><ArrowLeft /></el-icon></button>
    <button type="button" :disabled="pages < 2" :aria-label="`下一页${label}`" :title="`下一页${label}`" @click="emit('change', 1)"><el-icon><ArrowRight /></el-icon></button>
  </div>
</template>
<style scoped>
.cockpit-pager { display:flex; align-items:center; gap:8px; color:var(--muted); font-size:12px; white-space:nowrap; }
button { width:24px; height:24px; display:grid; place-items:center; border:1px solid var(--line); background:transparent; color:inherit; cursor:pointer; padding:0; }
button:hover:not(:disabled) { color:var(--accent); border-color:var(--accent); }
button:disabled { opacity:.3; cursor:default; }
</style>
