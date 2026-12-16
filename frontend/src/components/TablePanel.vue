<!-- KoiSearch/KoiToolbar adaptation. MIT: LICENSE-KOI-UI. -->
<script setup lang="ts">
import { nextTick, onBeforeUnmount, provide, ref } from 'vue'
import { Search, Refresh, FullScreen, Close, Operation } from '@element-plus/icons-vue'
const props = defineProps<{ loading?: boolean; compact?: boolean; hideRefresh?: boolean; catalog?: boolean }>()
defineEmits<{ refresh: [] }>()
const searchVisible = ref(true)
const maximized = ref(false)
const density = ref<'default' | 'small' | 'large'>(props.compact ? 'small' : 'default')
const tools = ref<HTMLElement>()
provide('table-density', density)
async function maximize(value = !maximized.value) {
  maximized.value = value
  await nextTick()
  window.dispatchEvent(new Event('resize'))
}
function escape(event: KeyboardEvent) {
  const overlayOpen = [...document.querySelectorAll('.el-dialog, .el-drawer')].some(el => el.getBoundingClientRect().width > 0)
  if (event.key === 'Escape' && maximized.value && !overlayOpen) {
    void maximize(false)
    tools.value?.querySelector<HTMLButtonElement>('[data-maximize]')?.focus()
  }
}
window.addEventListener('keydown', escape)
onBeforeUnmount(() => window.removeEventListener('keydown', escape))
</script>
<template>
  <div :class="['table-panel', { 'table-maximized': maximized, 'table-compact': compact }]">
    <section :class="catalog ? 'catalog-surface' : 'work-surface table-surface'">
      <div v-if="$slots.search || $slots.commands" class="table-querybar">
        <el-collapse-transition>
          <section v-if="$slots.search" v-show="searchVisible" class="search-band" aria-label="筛选条件">
            <slot name="search" />
          </section>
        </el-collapse-transition>
        <div v-if="$slots.commands" class="table-commands" aria-label="页面操作"><slot name="commands" /></div>
      </div>
      <div class="table-toolbar">
        <div class="table-actions"><slot name="actions" /></div>
        <div ref="tools" class="table-tools">
          <el-tooltip v-if="$slots.search" :content="searchVisible ? '隐藏搜索' : '显示搜索'"><el-button :icon="Search" :aria-label="searchVisible ? '隐藏搜索' : '显示搜索'" :aria-pressed="searchVisible" @click="searchVisible = !searchVisible" /></el-tooltip>
          <el-tooltip v-if="!hideRefresh" :content="catalog ? '刷新商品' : '刷新表格'"><el-button :icon="Refresh" :class="{ 'is-refreshing': loading }" :aria-label="catalog ? '刷新商品' : '刷新表格'" @click="$emit('refresh')" /></el-tooltip>
          <el-dropdown v-if="!catalog" @command="(value: 'default' | 'small' | 'large') => density = value"><el-button :icon="Operation" aria-label="表格密度" /><template #dropdown><el-dropdown-menu><el-dropdown-item command="small" :class="{ 'is-active': density === 'small' }">紧凑</el-dropdown-item><el-dropdown-item command="default" :class="{ 'is-active': density === 'default' }">标准</el-dropdown-item><el-dropdown-item command="large" :class="{ 'is-active': density === 'large' }">宽松</el-dropdown-item></el-dropdown-menu></template></el-dropdown>
          <el-tooltip v-if="!catalog" :content="maximized ? '退出表格全屏' : '表格全屏'"><el-button data-maximize :icon="maximized ? Close : FullScreen" :aria-label="maximized ? '退出表格全屏' : '表格全屏'" @click="maximize()" /></el-tooltip>
        </div>
      </div>
      <slot />
    </section>
  </div>
</template>
<style scoped>
.table-compact :deep(.table-footer) { padding: 8px 0; }
.table-compact :deep(.row-actions) { gap: 4px; }
</style>
