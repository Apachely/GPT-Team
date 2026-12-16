<!-- Koi-UI recursive sidebar adaptation. MIT: LICENSE-KOI-UI. -->
<script setup lang="ts">
import type { MenuItem } from '../core/navigation'
import { CaretRight, CaretBottom } from '@element-plus/icons-vue'
defineProps<{ items: MenuItem[] }>()
</script>
<template>
  <template v-for="item in items" :key="item.path">
    <el-sub-menu v-if="item.children?.length" :index="item.path" :aria-label="item.label" :expand-close-icon="CaretRight" :expand-open-icon="CaretBottom">
      <template #title><el-icon class="menu-icon"><component :is="item.icon" /></el-icon><span>{{ item.label }}</span></template>
      <AsideMenu :items="item.children" />
    </el-sub-menu>
    <el-menu-item v-else :index="item.path" :aria-label="item.label">
      <el-icon class="menu-icon"><component :is="item.icon" /></el-icon><template #title><span>{{ item.label }}</span></template>
    </el-menu-item>
  </template>
</template>
