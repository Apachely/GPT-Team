<script setup lang="ts">
import { computed } from 'vue'
import { ArrowRight, Box, Document, Medal, ShoppingCart, WarningFilled } from '@element-plus/icons-vue'
import { money, stateLabel } from '../core/format.mjs'
import type { Row } from '../core/api'
import { productPurchaseView } from '../core/productPurchase.mjs'
import PurchaseLink from './PurchaseLink.vue'

const props = defineProps<{ rows: Row[]; total: number; page: number; size: number; loading?: boolean; busy?: boolean; purchaseUrl?: string }>()
const emit = defineEmits<{ purchase: [row: Row]; page: [value: number] }>()

const availableProducts = computed(() => props.rows.filter(row => productPurchaseView(row).allowed).length)
const seatType = (row: Row) => row.member_seat_type || row.seat_type || 'standard'
const isJson = (row: Row) => row.delivery_mode === 'json'
const isManual = (row: Row) => row.product_type === 'manual'
const isPremium = (row: Row) => seatType(row) === 'premium'
const accentClass = (row: Row) => isPremium(row) ? 'is-premium' : isJson(row) ? 'is-json' : isManual(row) ? 'is-manual' : 'is-standard'
const productIcon = (row: Row) => isJson(row) ? Document : isManual(row) ? Box : isPremium(row) ? Medal : ShoppingCart
const saving = (row: Row) => Math.max(0, Number(row.standard_price_minor || 0) - Number(row.price_minor || 0))
const purchaseView = (row: Row) => productPurchaseView(row)
const inventoryClass = (row: Row) => purchaseView(row).allowed ? 'is-available' : 'is-empty'
</script>

<template>
  <section class="product-catalog" v-loading="loading" aria-label="可采购商品">
    <header class="catalog-toolbar">
      <div>
        <h2>商品目录</h2>
      </div>
      <div class="catalog-summary">
        <div><span>全部商品</span><strong>{{ total }}</strong></div>
        <div><span>当前可采购</span><strong>{{ availableProducts }}</strong></div>
        <PurchaseLink :url="purchaseUrl" />
      </div>
    </header>

    <div class="product-grid">
      <article v-for="(row, index) in rows" :key="row.id" class="product-card" :class="accentClass(row)" :style="{ '--card-index': index }">
        <div class="product-card-band">
          <div class="product-kind"><el-icon><component :is="productIcon(row)" /></el-icon><span>{{ row.product_type_label || 'Team 商品' }}</span></div>
          <span class="seat-badge">{{ row.member_seat_type_label || stateLabel(seatType(row)) }}</span>
        </div>
        <header class="product-card-head">
          <div class="product-heading">
            <h3>{{ row.name }}</h3>
          </div>
        </header>

        <div class="product-price-row">
          <div class="price-block">
            <strong>{{ money(row.price_minor).replace(' 积分', '') }}<small>积分 / 件</small></strong>
            <small v-if="saving(row) > 0">平台参考价 {{ money(row.standard_price_minor) }} · 省 {{ money(saving(row)) }}</small>
          </div>
        </div>

        <div class="inventory-block" :class="inventoryClass(row)">
          <el-icon v-if="!purchaseView(row).allowed"><WarningFilled /></el-icon>
          <strong>{{ purchaseView(row).inventoryLabel }}</strong>
          <small>{{ purchaseView(row).purchaseLabel }}</small>
        </div>

        <div class="product-spec-grid">
          <div><span>有效期</span><strong>{{ row.redemption_policy === 'multi_account' ? `${row.warranty_duration_hours || '-'} 小时` : row.valid_duration_label || '按系统规则' }}</strong></div>
          <div><span>质保</span><strong>{{ row.redemption_policy === 'multi_account' ? `${row.warranty_duration_hours || '-'} 小时` : row.warranty_label || '无质保' }}</strong></div>
          <div><span>交付</span><strong>{{ isJson(row) ? 'JSON 下载' : isManual(row) ? '人工发货' : '邮箱邀请' }}</strong></div>
        </div>


        <footer class="product-card-footer">
          <el-button type="primary" :disabled="busy || !purchaseView(row).allowed" @click="emit('purchase', row)">
            {{ !purchaseView(row).allowed ? '暂不可采购' : purchaseView(row).reservation ? '预约采购' : purchaseView(row).manual ? '提交采购' : '采购并开卡' }}
            <el-icon><ArrowRight /></el-icon>
          </el-button>
        </footer>
      </article>
    </div>

    <el-empty v-if="!rows.length && !loading" description="暂无可售商品" />
    <footer class="catalog-footer">
      <span>共 {{ total }} 件商品</span>
      <el-pagination v-if="total > size" background :current-page="page" :page-size="size" :total="total" layout="prev, pager, next" @current-change="emit('page', $event)" />
    </footer>
  </section>
</template>

<style scoped>
.product-catalog { min-width: 0; }
.catalog-toolbar { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; padding: 4px 0 12px; }
.catalog-toolbar h2 { margin: 0; color: var(--el-text-color-primary); font-size: 14px; }
.catalog-summary { display: flex; align-items: center; flex-wrap: wrap; gap: 18px; }
.catalog-summary > div { display: flex; align-items: baseline; gap: 6px; }
.catalog-summary span { color: var(--el-text-color-secondary); font-size: 12px; }
.catalog-summary strong { color: var(--el-text-color-primary); font-size: 14px; font-variant-numeric: tabular-nums; }
.product-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 250px), 1fr)); align-items: stretch; gap: 12px; }
.product-card { --product-accent: var(--el-color-primary); --product-soft: var(--el-color-primary-light-9); display: flex; flex-direction: column; position: relative; isolation: isolate; min-width: 0; padding: 14px; overflow: hidden; border: 1px solid var(--el-border-color); border-radius: 8px; background: var(--el-bg-color); animation: product-enter .4s calc(var(--card-index) * 40ms) both; transition: translate .25s, box-shadow .25s, border-color .25s; }
.product-card.is-premium { --product-accent: var(--el-color-warning); --product-soft: var(--el-color-warning-light-9); }
.product-card.is-json { --product-accent: var(--el-color-success); --product-soft: var(--el-color-success-light-9); }
.product-card.is-manual { --product-accent: var(--el-color-info); --product-soft: var(--el-color-info-light-9); }
.product-card::before { content: ''; position: absolute; inset: 0; border-radius: inherit; border: 1px solid var(--product-accent); opacity: 0; pointer-events: none; transition: opacity .25s; }
.product-card::after { content: ''; position: absolute; inset: 0; pointer-events: none; background: linear-gradient(110deg, transparent 20%, color-mix(in srgb, var(--product-accent) 8%, transparent), transparent 65%); translate: -120% 0; }
.product-card-band { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px; min-height: 22px; margin-bottom: 10px; }
.product-kind { display: flex; align-items: center; gap: 6px; min-width: 0; font-size: 12px; color: var(--el-text-color-secondary); }
.product-kind .el-icon { color: var(--product-accent); font-size: 16px; }
.seat-badge { font-size: 11px; line-height: 18px; color: var(--product-accent); border-radius: 4px; padding: 1px 6px; background: var(--product-soft); }
.product-heading { min-width: 0; }
.product-heading h3 { margin: 0; min-height: 44px; color: var(--el-text-color-primary); font-size: 15px; line-height: 22px; overflow-wrap: anywhere; }
.product-price-row { padding: 10px 0 8px; }
.price-block { display: grid; gap: 4px; min-width: 0; }
.price-block strong { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; color: var(--product-accent); font-size: 25px; line-height: 30px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.price-block strong small { font-size: 12px; color: var(--el-text-color-regular); font-weight: 400; }
.price-block > small { color: var(--el-text-color-secondary); font-size: 11px; line-height: 16px; overflow-wrap: anywhere; }
.inventory-block { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 6px; min-height: 18px; margin-bottom: 10px; line-height: 18px; }
.inventory-block strong { color: var(--el-color-success); font-size: 12px; font-weight: 500; overflow-wrap: anywhere; }
.inventory-block small { color: var(--el-text-color-secondary); font-size: 11px; overflow-wrap: anywhere; }
.inventory-block.is-empty .el-icon, .inventory-block.is-empty strong { color: var(--el-color-danger); }
.product-spec-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; padding: 10px 0; border-top: 1px solid var(--el-border-color-lighter); }
.product-spec-grid > div { display: grid; align-content: start; gap: 4px; min-width: 0; }
.product-spec-grid span { color: var(--el-text-color-secondary); font-size: 11px; line-height: 16px; }
.product-spec-grid strong { color: var(--el-text-color-regular); font-size: 12px; line-height: 18px; font-weight: 500; overflow-wrap: anywhere; }
.product-card-footer { margin-top: auto; padding-top: 4px; }
.product-card-footer .el-button { justify-content: center; width: 100%; min-height: 34px; height: auto; padding: 8px 10px; border-radius: 6px; white-space: normal; --el-button-bg-color: var(--product-accent); --el-button-border-color: var(--product-accent); }
.product-card-footer .el-button .el-icon { margin-left: 6px; }
.catalog-footer { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding-top: 14px; color: var(--el-text-color-secondary); font-size: 12px; }
@media (hover: hover) {
  .product-card:hover { border-color: var(--product-accent); translate: 0 -2px; box-shadow: 0 10px 22px -20px var(--product-accent); }
  .product-card:hover::before { opacity: 1; }
  .product-card:hover::after { animation: product-sheen .8s ease-out; }
}
@keyframes product-enter { from { opacity: 0; translate: 0 8px; } to { opacity: 1; translate: 0 0; } }
@keyframes product-sheen { from { translate: -120% 0; } to { translate: 120% 0; } }
@media (max-width: 540px) { .catalog-footer { align-items: flex-start; flex-direction: column; } }
@media (prefers-reduced-motion: reduce) { .product-card, .product-card::before, .product-card::after, .product-card:hover::after { transition: none; animation: none; } .product-card:hover { translate: none; } }
</style>
