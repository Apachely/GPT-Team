<script setup lang="ts">
import { computed } from 'vue'
import { ShoppingCart, TopRight } from '@element-plus/icons-vue'
import { purchaseLinkUrl } from '../core/purchaseLink.mjs'

const props = defineProps<{ url?: string }>()
const href = computed(() => purchaseLinkUrl(props.url))
</script>

<template>
  <a v-if="href" class="purchase-link" :href="href" target="_blank" rel="noopener noreferrer">
    <el-icon><ShoppingCart /></el-icon><span>购买充值卡</span><el-icon><TopRight /></el-icon>
  </a>
</template>

<style scoped>
.purchase-link { display: inline-flex; align-items: center; justify-content: center; gap: 7px; min-height: 32px; padding: 5px 12px; border: 1px solid var(--el-color-primary); border-radius: 4px; color: var(--el-color-primary); background: var(--el-bg-color); font-size: 13px; line-height: 20px; text-decoration: none; white-space: nowrap; box-sizing: border-box; }
.purchase-link:hover { background: var(--el-color-primary-light-9); }
.purchase-link:focus-visible { outline: 2px solid var(--el-color-primary); outline-offset: 3px; }
</style>
