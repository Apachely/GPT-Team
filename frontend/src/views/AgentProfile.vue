<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowRight, Check, CollectionTag, Lock, Medal, Refresh, Setting, StarFilled, Trophy, Wallet } from '@element-plus/icons-vue'
import { pageData, request, type Row } from '../core/api'
import { useListing } from '../core/listing'
import { growthValue, money } from '../core/format.mjs'
import { dark } from '../core/appearance'

const { data, error, loading, load, query } = useListing(async (params, signal) => {
  const filters = new URLSearchParams({ page: String(params.growth_page || 1), kind: String(params.growth_kind || 'all') })
  const [profile, growth] = await Promise.all([
    pageData('/agent/level', {}, signal), request(`/agent/growth?${filters}`, { signal }),
  ])
  return { ...profile, growth }
})
const summary = computed<Row>(() => data.value.agent_summary || {})
const progress = computed<Row>(() => data.value.level_progress || {})
const levels = computed<Row[]>(() => progress.value.levels || [])
const growth = computed<Row>(() => data.value.growth || { items: [], total: 0, page: 1 })
const colors = computed(() => dark.value
  ? ['#83b6ff', '#c4a3ff', '#f0c779', '#f19db8', '#7fd8d0', '#a2c991']
  : ['#2867bf', '#8655b9', '#a16a17', '#b44f76', '#22756e', '#527d38'])
const emblems = [CollectionTag, Medal, Trophy, StarFilled]
const ordinal = computed(() => Math.max(0, levels.value.findIndex(level => level.is_current)) + 1)
const accent = computed(() => colors.value[(ordinal.value - 1) % colors.value.length])
const percent = computed(() => Math.min(100, Math.max(0, Number(progress.value.overall_percent) || 0)))
const actualGrowth = computed(() => Number(progress.value.growth_value_minor ?? progress.value.total_consumption_minor) || 0)
const animatedPercent = ref(0)
const animatedGrowth = ref(0)
const motion = window.matchMedia('(prefers-reduced-motion: reduce)')
const motionPaused = ref(document.hidden || motion.matches)
let frameId = 0
function finishMotion() {
  window.cancelAnimationFrame(frameId)
  animatedPercent.value = percent.value
  animatedGrowth.value = actualGrowth.value
}
watch([percent, actualGrowth], ([target, growthTarget]) => {
  window.cancelAnimationFrame(frameId)
  if (motionPaused.value) { finishMotion(); return }
  const from = animatedPercent.value
  const growthFrom = animatedGrowth.value
  const start = performance.now()
  function frame(now: number) {
    const elapsed = Math.min(1, (now - start) / 850)
    const easing = 1 - Math.pow(1 - elapsed, 3)
    animatedPercent.value = from + (target - from) * easing
    animatedGrowth.value = Math.round(growthFrom + (growthTarget - growthFrom) * easing)
    if (elapsed < 1) frameId = window.requestAnimationFrame(frame)
  }
  frameId = window.requestAnimationFrame(frame)
})
function syncMotion() {
  motionPaused.value = document.hidden || motion.matches
  if (motionPaused.value) finishMotion()
}
motion.addEventListener('change', syncMotion)
document.addEventListener('visibilitychange', syncMotion)
onBeforeUnmount(() => {
  window.cancelAnimationFrame(frameId)
  motion.removeEventListener('change', syncMotion)
  document.removeEventListener('visibilitychange', syncMotion)
})
function editProfile() { window.dispatchEvent(new Event('console:account')) }
function filterGrowth(value: string | number | boolean | undefined) { query({ growth_kind: value, growth_page: 1 }) }
function changeGrowthPage(page: number) { query({ growth_page: page }) }
</script>

<template>
  <section class="business-page member-center" :style="{ '--member-accent': accent }" :data-motion-paused="motionPaused" v-loading="loading">
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <template v-if="summary.id">
      <section class="member-overview" aria-label="账号与会员等级">
        <header class="member-identity">
          <div class="pass-owner">
            <span class="owner-avatar">{{ (summary.display_name || summary.username || '会').slice(0, 1) }}</span>
            <div><strong>{{ summary.display_name || summary.username }}</strong><span>{{ summary.agent_no || summary.username }}<span class="account-kind">{{ summary.distribution_enabled ? '分销账号' : '会员账号' }}</span></span></div>
          </div>
          <div class="identity-actions">
            <div class="member-badge"><el-icon><component :is="emblems[(ordinal - 1) % emblems.length]" /></el-icon><h2>{{ progress.current_name || summary.level_name }}</h2><span>· V{{ ordinal }}</span></div>
            <el-tooltip content="刷新会员资料"><el-button class="growth-refresh" :icon="Refresh" text :loading="loading" aria-label="刷新会员资料" @click="load()" /></el-tooltip>
            <el-tooltip content="账号设置"><el-button :icon="Setting" text aria-label="账号设置" @click="editProfile" /></el-tooltip>
          </div>
        </header>
        <div class="member-status" role="region" aria-label="会员成长">
          <div class="member-metrics">
            <div class="growth-total"><span>当前成长值</span><strong :aria-label="growthValue(progress.growth_value_minor ?? progress.total_consumption_minor)"><span aria-hidden="true">{{ growthValue(animatedGrowth, false) }}</span><small aria-hidden="true">成长值</small></strong></div>
            <div class="growth-next"><span>{{ progress.highest ? '等级状态' : '距下一等级还需' }}</span><strong v-if="!progress.highest">{{ growthValue(progress.growth_remaining_minor ?? progress.consumption_remaining_minor, false) }}<small>成长值</small></strong><strong v-else class="highest-level">已达最高等级</strong></div>
          </div>
          <div class="growth-track" role="progressbar" aria-label="会员成长进度" :aria-valuenow="percent" aria-valuemin="0" aria-valuemax="100">
            <div class="growth-fill" :style="{ width: `${animatedPercent}%` }"><span /></div>
            <span class="growth-dot" :style="{ left: `clamp(8px, ${animatedPercent}%, calc(100% - 8px))` }" aria-hidden="true" />
          </div>
          <div class="growth-caption"><span>V{{ ordinal }} · {{ progress.current_name || summary.level_name }}<small v-if="progress.manual">管理员指定</small></span><span>{{ progress.highest ? '已达最高等级' : `V${ordinal + 1} · ${progress.next_level_name}` }}</span></div>
        </div>
      </section>

      <section class="membership-levels" aria-label="等级权益">
        <div class="section-heading"><h2>等级阶梯</h2><span>{{ progress.unlocked_count || 0 }} / {{ levels.length }} 已达成</span></div>
        <div v-if="levels.length" class="level-track">
          <article v-for="(level, index) in levels" :key="level.rank" class="level-tile" :class="{ 'is-current': level.is_current, 'is-unlocked': level.is_unlocked || level.is_current, 'is-locked': !level.is_unlocked && !level.is_current }"
            :style="{ '--tier-color': colors[index % colors.length], '--tier-index': index }" :aria-label="`${level.name}权益`">
            <div class="tier-top"><span>V{{ index + 1 }}</span><span class="tier-status"><el-icon v-if="level.is_current || level.is_unlocked"><Check /></el-icon><el-icon v-else><Lock /></el-icon>{{ level.is_current ? '当前等级' : level.is_unlocked ? '已达成' : '待解锁' }}</span></div>
            <span class="tier-emblem"><el-icon><component :is="emblems[index % emblems.length]" /></el-icon></span>
            <h3>{{ level.name }}</h3>
            <footer>{{ level.rank === 0 ? '注册审核通过' : growthValue(level.growth_threshold_minor ?? level.threshold_minor) }}</footer>
          </article>
        </div>
        <el-empty v-else description="暂无可用等级" :image-size="64" />
      </section>

      <section class="member-wallet" aria-label="积分账户">
        <div class="wallet-balance"><el-icon><Wallet /></el-icon><span>可用积分</span><strong>{{ money(summary.balance_minor) }}</strong></div>
        <div class="wallet-actions"><el-button link @click="$router.push('/funds')">资金流水</el-button><el-button link @click="$router.push('/recharge')">积分充值</el-button><el-button type="primary" @click="$router.push('/')">商品采购<el-icon class="purchase-arrow"><ArrowRight /></el-icon></el-button></div>
      </section>

      <section class="growth-history" aria-label="成长记录">
        <div class="section-heading"><h2>成长记录</h2>
          <el-radio-group :model-value="$route.query.growth_kind || 'all'" size="small" aria-label="成长记录类型" @change="filterGrowth">
            <el-radio-button value="all">全部</el-radio-button><el-radio-button value="earned">获得</el-radio-button><el-radio-button value="reversed">扣减</el-radio-button>
          </el-radio-group>
        </div>
        <div class="growth-table" role="table" aria-label="成长值流水">
          <div class="growth-row growth-table-head" role="row"><span role="columnheader">来源 / 订单</span><span role="columnheader">时间</span><span role="columnheader">成长值变动</span></div>
          <div v-for="row in growth.items" :key="row.id" class="growth-row" role="row">
            <div class="growth-source" role="cell"><strong>{{ row.label }}</strong><span>{{ row.order_no || '账户成长调整' }}</span></div>
            <time role="cell">{{ row.created_at }}</time><strong role="cell" class="growth-change" :class="row.amount_minor > 0 ? 'is-earned' : 'is-reversed'">{{ row.amount_minor > 0 ? '+' : '' }}{{ growthValue(row.amount_minor) }}</strong>
          </div>
          <el-empty v-if="!growth.items?.length" description="暂无成长记录" :image-size="54" />
        </div>
        <el-pagination v-if="growth.total > 10" class="growth-pagination" background layout="prev, pager, next" :total="growth.total" :page-size="10" :current-page="growth.page" @current-change="changeGrowthPage" />
      </section>
    </template>
    <el-empty v-else-if="!loading && !error" description="会员资料暂不可用" />
  </section>
</template>

<style scoped>
.member-center {
  --member-text: #252d3a; --member-muted: #646e80; --member-line: #dce1e9;
  --member-surface: #fff; --member-soft: #f4f6fa; --member-track: #e2e6ec;
  --member-highlight: #fff; --member-shadow: #24334916; --member-locked: #737e90;
  max-width: 1080px; width: 100%; margin-inline: auto; min-width: 0; letter-spacing: 0; color: var(--member-text);
}
:global(html.dark .member-center) {
  --member-text: #eef1f7; --member-muted: #a0a7b8; --member-line: #ffffff17;
  --member-surface: #111218; --member-soft: #171920; --member-track: #ffffff12;
  --member-highlight: #ffffff18; --member-shadow: #00000050; --member-locked: #a0a7b8;
}
:global(.main-content:has(.member-center)) { background: #f3f5f8; }
:global(html.dark .main-content:has(.member-center)) { background: #08090e; }
.member-overview {
  position: relative; padding: 28px 30px 26px; overflow: hidden; border-radius: 26px;
  color: var(--member-text); border: 1px solid var(--member-line);
  background: linear-gradient(135deg, color-mix(in srgb, var(--member-accent) 18%, transparent), transparent 58%),
    linear-gradient(160deg, var(--member-highlight), transparent 55%), var(--member-surface);
  box-shadow: 0 26px 52px -40px color-mix(in srgb, var(--member-accent) 70%, transparent), inset 0 1px var(--member-highlight);
  animation: tier-enter .7s ease both;
}
.member-identity, .identity-actions, .pass-owner { display: flex; align-items: center; gap: 13px; min-width: 0; }
.member-identity { justify-content: space-between; gap: 16px; }
.pass-owner { flex: 1; }
.owner-avatar { display: grid; place-items: center; width: 48px; height: 48px; flex: 0 0 48px; border-radius: 50%; color: #202733; background: linear-gradient(135deg, color-mix(in srgb, var(--member-accent) 72%, white), #f3f5fb); font-size: 18px; font-weight: 600; box-shadow: 0 8px 26px -10px var(--member-accent), inset 0 1px #ffffffb0; }
.pass-owner > div { display: grid; gap: 6px; min-width: 0; overflow-wrap: anywhere; }
.pass-owner strong { font-size: 15px; font-weight: 600; }
.pass-owner div > span { color: var(--member-muted); font-size: 12px; display: flex; flex-wrap: wrap; gap: 6px 14px; }
.account-kind { color: var(--member-muted); }
.identity-actions { flex-shrink: 0; gap: 4px; }
.identity-actions .el-button, .growth-refresh { color: var(--member-muted); height: 32px; width: 32px; padding: 0; margin: 0; }
.identity-actions .el-button:hover, .growth-refresh:hover { color: var(--member-text); background: var(--member-track); }
.member-badge { display: flex; align-items: center; gap: 7px; padding: 8px 16px; margin-right: 8px; color: var(--member-accent); border: 1px solid color-mix(in srgb, var(--member-accent) 55%, transparent); border-radius: 999px; background: color-mix(in srgb, var(--member-accent) 10%, transparent); box-shadow: 0 0 26px -12px var(--member-accent), inset 0 0 18px -14px var(--member-accent); }
.member-badge .el-icon { font-size: 17px; }
.member-badge h2 { margin: 0; font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.member-badge > span { font-size: 12px; white-space: nowrap; }
.member-status { min-width: 0; }
.member-metrics { display: flex; align-items: flex-end; flex-wrap: wrap; gap: 28px 44px; margin: 26px 0 20px; }
.member-metrics > div { display: flex; flex-direction: column; gap: 9px; min-width: 0; }
.member-metrics > div > span { font-size: 12px; color: var(--member-muted); }
.member-metrics strong { display: flex; align-items: baseline; flex-wrap: wrap; gap: 5px; font-size: 22px; font-weight: 600; line-height: 1.2; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.member-metrics .growth-total strong { color: var(--member-accent); font-size: 42px; font-weight: 700; text-shadow: 0 0 34px color-mix(in srgb, var(--member-accent) 20%, transparent); }
.member-metrics strong > span { min-width: 0; overflow-wrap: anywhere; }
.member-metrics small { font-size: 12px; font-weight: 400; color: var(--member-muted); white-space: nowrap; }
.member-metrics .growth-total small { color: var(--member-muted); font-size: 11px; }
.member-metrics .highest-level { font-size: 19px; }
.growth-refresh { align-self: start; }
.growth-track { position: relative; height: 10px; background: var(--member-track); border-radius: 999px; box-shadow: inset 0 0 0 1px var(--member-line); }
.growth-fill { height: 100%; min-width: 0; position: relative; overflow: hidden; background: linear-gradient(90deg, color-mix(in srgb, var(--member-accent) 45%, transparent), var(--member-accent)); border-radius: inherit; box-shadow: 0 0 20px -4px var(--member-accent); }
.growth-fill > span { position: absolute; inset: 0; background: linear-gradient(90deg, transparent, #ffffffa6, transparent); animation: growth-sheen 2.6s ease-in-out infinite; }
.growth-dot { position: absolute; top: 50%; width: 16px; height: 16px; margin-left: -8px; border-radius: 50%; background: var(--member-accent); box-shadow: 0 0 20px 3px color-mix(in srgb, var(--member-accent) 55%, transparent); transform: translateY(-50%); animation: growth-pulse 2.2s ease-in-out infinite; }
.growth-caption { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; color: var(--member-muted); font-size: 12px; margin-top: 13px; }
.growth-caption small { margin-left: 9px; color: var(--member-muted); font-size: 10px; }
.purchase-arrow { margin-left: 5px; }
.member-wallet { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px 20px; padding: 18px 0; margin-top: 8px; border-block: 1px solid var(--member-line); }
.wallet-balance { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px 14px; min-width: 0; }
.wallet-balance > .el-icon { align-self: center; color: var(--member-muted); font-size: 18px; }
.wallet-balance > span { font-size: 12px; color: var(--member-muted); }
.wallet-balance strong { font-size: 17px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.wallet-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 18px; }
.wallet-actions .el-button + .el-button { margin-left: 0; }
.section-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; margin: 26px 0 18px; }
.section-heading h2 { margin: 0; font-size: 16px; font-weight: 600; }
.section-heading > span { color: var(--member-muted); font-size: 12px; }
.level-track { display: grid; grid-template-columns: repeat(auto-fit, minmax(146px, 1fr)); gap: 12px; padding: 6px 2px 14px; }
.level-tile { position: relative; min-width: 0; min-height: 156px; padding: 14px 12px 18px; text-align: center; overflow: hidden; background: var(--member-surface); color: var(--member-text); border: 1px solid var(--member-line); border-radius: 16px; animation: tier-enter .6s ease both; animation-delay: calc(var(--tier-index) * 70ms); transition: transform .35s ease, border-color .35s ease, box-shadow .35s ease; }
.level-tile.is-unlocked { border-color: color-mix(in srgb, var(--tier-color) 45%, var(--member-line)); background: linear-gradient(180deg, color-mix(in srgb, var(--tier-color) 10%, transparent), transparent 85%), var(--member-surface); }
.level-tile.is-locked { color: var(--member-text); border-color: color-mix(in srgb, var(--tier-color) 22%, var(--member-line)); background: linear-gradient(160deg, color-mix(in srgb, var(--tier-color) 9%, transparent), transparent 80%), var(--member-surface); }
.level-tile:hover { transform: translateY(-4px); border-color: var(--tier-color); }
.level-tile.is-current { transform: translateY(-5px); color: var(--member-text); border-color: var(--tier-color); animation: tier-enter .6s ease both, tier-glow 3s .6s ease-in-out infinite; }
.level-tile.is-current::after { content: ''; position: absolute; inset: 0; border-radius: inherit; background: linear-gradient(115deg, transparent 32%, var(--member-highlight) 48%, transparent 62%); animation: tier-sheen 3.4s ease-in-out infinite; pointer-events: none; }
.tier-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; min-height: 19px; color: var(--member-muted); font-size: 10px; }
.tier-emblem { display: grid; place-items: center; width: 46px; height: 46px; margin: 9px auto 12px; color: var(--tier-color); border: 1px solid color-mix(in srgb, var(--tier-color) 32%, transparent); background: color-mix(in srgb, var(--tier-color) 10%, var(--member-surface)); border-radius: 50%; font-size: 23px; transition: transform .3s ease; }
.is-unlocked .tier-emblem { color: var(--tier-color); border-color: color-mix(in srgb, var(--tier-color) 55%, transparent); background: color-mix(in srgb, var(--tier-color) 10%, transparent); box-shadow: 0 0 22px -10px var(--tier-color); }
.level-tile:hover .tier-emblem { transform: scale(1.06); }
.is-current .tier-emblem { animation: tier-node-pulse 2.6s ease-in-out infinite; }
.tier-status { display: flex; align-items: center; gap: 4px; padding: 2px 7px; border: 1px solid var(--member-line); border-radius: 999px; font-size: 10px; color: var(--member-muted); }
.is-current .tier-status { color: var(--tier-color); background: color-mix(in srgb, var(--tier-color) 12%, transparent); border-color: color-mix(in srgb, var(--tier-color) 40%, transparent); font-weight: 600; }
.level-tile h3 { font-size: 13px; font-weight: 600; margin: 0; overflow-wrap: anywhere; }
.level-tile footer { margin-top: 7px; font-size: 11px; line-height: 1.5; color: var(--member-muted); overflow-wrap: anywhere; }
.growth-history { padding-top: 6px; }
.growth-table { border-top: 1px solid var(--member-line); }
.growth-row { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(145px, 1fr) minmax(90px, .6fr); align-items: center; gap: 15px; padding: 14px 12px; border-bottom: 1px solid var(--member-line); font-size: 12px; }
.growth-table-head { background: var(--member-soft); color: var(--member-muted); padding-block: 10px; font-size: 11px; }
.growth-row > :last-child { text-align: right; }
.growth-source { display: grid; gap: 5px; min-width: 0; overflow-wrap: anywhere; }
.growth-source strong { font-weight: 500; }
.growth-source > span, .growth-row time { color: var(--member-muted); font-size: 11px; }
.growth-change { font-size: 15px; font-weight: 600; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.is-earned { color: #278069; }.is-reversed { color: #b45050; }
:global(html.dark) .is-earned { color: #78d3ba; }
:global(html.dark) .is-reversed { color: #f4a0a0; }
.growth-pagination { margin-top: 18px; justify-content: flex-end; }
@keyframes tier-enter { from { opacity: 0; translate: 0 14px; } to { opacity: 1; translate: 0 0; } }
@keyframes growth-sheen { 0% { transform: translateX(-110%); } 65%, 100% { transform: translateX(110%); } }
@keyframes tier-sheen { 0%, 12% { transform: translateX(-110%); } 65%, 100% { transform: translateX(110%); } }
@keyframes growth-pulse { 0%, 100% { transform: translateY(-50%) scale(1); } 50% { transform: translateY(-50%) scale(1.18); } }
@keyframes tier-glow { 0%, 100% { box-shadow: 0 0 0 1px color-mix(in srgb, var(--tier-color) 32%, transparent), 0 14px 34px -24px var(--tier-color); } 50% { box-shadow: 0 0 0 1px color-mix(in srgb, var(--tier-color) 58%, transparent), 0 20px 40px -22px var(--tier-color); } }
@keyframes tier-node-pulse { 0%, 100% { scale: 1; } 50% { scale: 1.06; } }
.member-center[data-motion-paused="true"] *, .member-center[data-motion-paused="true"] *::after { animation-play-state: paused !important; }
@media (max-width: 720px) {
  .member-overview { padding: 22px 20px 21px; border-radius: 22px; }
  .member-identity { flex-wrap: wrap; }
  .identity-actions { justify-content: space-between; width: 100%; }
  .member-badge { padding: 7px 12px; margin-right: auto; }
  .member-metrics { gap: 18px 24px; margin: 24px 0 19px; }
  .member-metrics .growth-total strong { font-size: 34px; }
  .member-metrics strong { font-size: 20px; }
  .member-metrics .growth-total small { display: none; }
  .member-metrics > div > span { font-size: 11px; }
  .growth-caption { font-size: 11px; }
  .member-wallet { gap: 14px; }
  .wallet-actions { width: 100%; gap: 18px; }
  .wallet-actions > :last-child { margin-left: auto; }
  .level-track { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .level-tile { padding: 12px 10px 15px; min-height: 157px; }.tier-status { font-size: 9px; }
  .growth-row { grid-template-columns: minmax(0, 1fr) 100px; gap: 6px 12px; padding-inline: 4px; }
  .growth-table-head > :nth-child(2) { display: none; }.growth-row time { grid-row: 2; grid-column: 1; }.growth-change { grid-column: 2; grid-row: 1 / span 2; }
}
@media (prefers-reduced-motion: reduce) {
  .member-overview, .level-tile, .level-tile::after, .tier-emblem, .growth-fill > span, .growth-dot { animation: none; transition: none; }
  .level-tile:hover, .level-tile:hover .tier-emblem { transform: none; }
  .tier-emblem { transition: none; }
  .growth-fill > span, .level-tile.is-current::after { display: none; }
}
</style>
