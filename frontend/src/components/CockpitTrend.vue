<script setup lang="ts">
import { computed, ref } from 'vue'
import { salesChartScale } from '../core/salesChart.mjs'
import type { Row } from '../core/api'
const props = defineProps<{ rows: Row[]; mode: 'sales' | 'redeem' }>()
const hovered = ref<number | null>(null)
const series = computed(() => props.mode === 'sales'
  ? [{ key: 'gross_amount', label: '销售积分', color: 'var(--accent)' }, { key: 'refunded_amount', label: '退款积分', color: 'var(--bad)' }]
  : [{ key: 'redemption_count', label: '兑换数量', color: 'var(--cyan)' }])
const value = (row: Row, key: string) => Number(row[key] || 0) / (props.mode === 'sales' ? 100 : 1)
const scale = computed(() => salesChartScale(props.rows.flatMap(row => series.value.map(item => value(row, item.key)))))
const x = (index: number) => props.rows.length === 1 ? 475 : 65 + index / Math.max(1, props.rows.length - 1) * 815
const y = (amount: number) => 20 + scale.value.position(amount) / 100 * 235
const points = (key: string) => props.rows.map((row, index) => `${x(index)},${y(value(row, key))}`).join(' ')
const area = (key: string) => props.rows.length ? `${x(0)},255 ${points(key)} ${x(props.rows.length - 1)},255` : ''
const labels = computed(() => props.rows.map((row, index) => ({ row, index })).filter(({ index }) => index === props.rows.length - 1 || index % Math.max(1, Math.ceil(props.rows.length / 7)) === 0))
const selected = computed(() => hovered.value == null ? null : props.rows[hovered.value])
const fmt = (amount: number) => amount.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
</script>
<template>
  <div class="cockpit-trend">
    <div class="chart-legend"><span v-for="item in series" :key="item.key"><i :style="{ background: item.color }" />{{ item.label }}</span><small>{{ mode === 'sales' ? '积分' : '次' }} / 北京时间</small></div>
    <svg v-if="rows.length" viewBox="0 0 914 300" role="img" :aria-label="mode === 'sales' ? '销售和退款趋势' : '兑换趋势'" @mouseleave="hovered = null">
      <defs><linearGradient :id="`cockpit-area-${mode}`" x1="0" y1="0" x2="0" y2="1"><stop :stop-color="series[0].color" stop-opacity=".23" /><stop offset="1" :stop-color="series[0].color" stop-opacity="0" /></linearGradient></defs>
      <g v-for="tick in scale.ticks" :key="tick.value"><line x1="65" x2="880" :y1="y(tick.value)" :y2="y(tick.value)" class="grid-line" /><text x="54" :y="y(tick.value) + 4" text-anchor="end">{{ fmt(tick.value) }}</text></g>
      <polygon :points="area(series[0].key)" :fill="`url(#cockpit-area-${mode})`" />
      <g v-for="item in series" :key="`${mode}-${item.key}`">
        <polyline class="trend-line" :points="points(item.key)" :stroke="item.color" fill="none" stroke-width="2.5" pathLength="100" />
        <polyline class="trend-sheen" :points="points(item.key)" :stroke="item.color" fill="none" stroke-width="5" pathLength="100" />
        <circle v-for="(row, index) in rows" :key="index" :cx="x(index)" :cy="y(value(row, item.key))" :r="rows.length > 60 ? 0 : 3" :fill="item.color" />
        <circle class="last-pulse" :cx="x(rows.length - 1)" :cy="y(value(rows[rows.length - 1], item.key))" r="6" :fill="item.color" />
      </g>
      <text v-for="{ row, index } in labels" :key="row.date" :x="x(index)" y="281" text-anchor="middle">{{ row.date.slice(5) }}</text>
      <line v-if="hovered != null" :x1="x(hovered)" :x2="x(hovered)" y1="20" y2="255" class="crosshair" />
      <rect v-for="(row, index) in rows" :key="row.date" :x="rows.length === 1 ? 65 : x(index) - 815 / Math.max(1, rows.length - 1) / 2" y="15" :width="rows.length === 1 ? 815 : 815 / Math.max(1, rows.length - 1)" height="245" fill="transparent" tabindex="0" :aria-label="`${row.date} ${series.map(item => `${item.label} ${fmt(value(row, item.key))}`).join('，')}`" @mouseenter="hovered = index" @focus="hovered = index" @blur="hovered = null"><title>{{ row.date }}: {{ series.map(item => `${item.label} ${fmt(value(row, item.key))}`).join(' / ') }}</title></rect>
    </svg>
    <div v-else class="chart-empty">该区间暂无趋势数据</div>
    <div v-if="selected" class="chart-tip"><b>{{ selected.date }}</b><span v-for="item in series" :key="item.key" :style="{ color: item.color }">{{ item.label }} {{ fmt(value(selected, item.key)) }}</span></div>
  </div>
</template>
<style scoped>
.cockpit-trend { position:relative; display:flex; flex-direction:column; flex:1; min-height:0; }
.chart-legend { display:flex; gap:20px; align-items:center; color:var(--muted); font-size:13px; padding:10px 6px; }
.chart-legend i { display:inline-block; width:16px; height:2px; vertical-align:middle; margin-right:6px; }
.chart-legend small { margin-left:auto; }
svg { width:100%; flex:1; min-height:0; overflow:hidden; }
text { fill:var(--muted); font-size:12px; }
.grid-line { stroke:var(--line); stroke-dasharray:3 5; opacity:.6; }
.crosshair { stroke:var(--muted); stroke-dasharray:4 4; }
.trend-line { stroke-dasharray:100; animation:draw-line 1.6s ease both; stroke-linejoin:round; }
.trend-sheen { stroke-dasharray:3 97; animation:line-sheen 7s linear infinite; opacity:.5; }
.last-pulse { transform-box:fill-box; transform-origin:center; animation:pulse 3s ease-out infinite; }
.chart-tip { position:absolute; top:42px; right:24px; display:grid; gap:6px; border:1px solid var(--line); background:var(--panel-bottom); padding:12px; font-size:13px; pointer-events:none; }
.chart-empty { flex:1; display:grid; place-items:center; color:var(--muted); }
@keyframes draw-line { from { stroke-dashoffset:100; } to { stroke-dashoffset:0; } }
@keyframes line-sheen { from { stroke-dashoffset:100; } to { stroke-dashoffset:0; } }
@keyframes pulse { from { transform:scale(.6); opacity:.6; } to { transform:scale(2.2); opacity:0; } }
@media(prefers-reduced-motion:reduce) { * { animation:none !important; } .trend-sheen,.last-pulse { display:none; } }
</style>
