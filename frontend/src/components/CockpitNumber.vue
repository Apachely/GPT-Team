<script setup lang="ts">
import { inject, nextTick, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'
import { numberPlan } from '../core/cockpit.mjs'
const props = withDefaults(defineProps<{ value?: number | null; decimals?: number; delay?: number }>(), { decimals: 0, delay: 0 })
const motion = inject<{ paused: Ref<boolean>; replay: Ref<number> } | undefined>('cockpit-motion', undefined)
const root = ref<HTMLElement>()
const plan = ref(numberPlan(props.value, props.value, props.decimals))
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)')
let previous: number | null | undefined
let animations: Animation[] = [], generation = 0
function cancel() { animations.forEach(animation => animation.cancel()); animations = [] }
function syncMotion() {
  for (const animation of animations) {
    if (reducedMotion.matches) animation.finish()
    else if (motion?.paused.value || document.hidden) animation.pause()
    else if (animation.playState === 'paused') animation.play()
  }
}
async function render(replay = false) {
  const own = ++generation
  cancel()
  const next = numberPlan(props.value, previous, props.decimals, replay)
  previous = props.value
  plan.value = next
  await nextTick()
  if (own !== generation || !root.value || reducedMotion.matches || document.hidden) return
  root.value.querySelectorAll<HTMLElement>('.digit-strip').forEach(strip => {
    const column = next.columns[Number(strip.dataset.column)]
    if (!column.duration || typeof strip.animate !== 'function') return
    const animation = strip.animate([
      { transform: `translateY(-${column.from * 1.1}em)` },
      { transform: `translateY(-${column.to * 1.1}em)` },
    ], { duration: column.duration, delay: props.delay + column.delay, easing: 'cubic-bezier(.22,.7,.18,1)', fill: 'backwards' })
    animations.push(animation)
    const release = () => { animations = animations.filter(item => item !== animation) }
    void animation.finished.then(release, release)
  })
  syncMotion()
}
watch(() => [props.value, props.decimals], () => { void render() }, { flush: 'post' })
watch(() => motion?.replay.value, () => { void render(true) }, { flush: 'post' })
watch(() => motion?.paused.value, syncMotion)
onMounted(() => {
  void render()
  document.addEventListener('visibilitychange', syncMotion)
  reducedMotion.addEventListener('change', syncMotion)
})
onBeforeUnmount(() => {
  generation++; cancel()
  document.removeEventListener('visibilitychange', syncMotion)
  reducedMotion.removeEventListener('change', syncMotion)
})
</script>

<template>
  <span ref="root" class="cockpit-number">
    <span class="number-final">{{ plan.text }}</span>
    <span class="number-visual" aria-hidden="true">
      <span v-for="(column, index) in plan.columns" :key="index" :class="column.digits.length ? 'digit-window' : 'number-punctuation'">
        <span v-if="column.digits.length" class="digit-strip" :data-column="index" :style="{ transform: `translateY(-${column.to * 1.1}em)` }">
          <span v-for="(digit, position) in column.digits" :key="position" class="digit-glyph">{{ digit }}</span>
        </span>
        <template v-else>{{ column.char }}</template>
      </span>
    </span>
  </span>
</template>

<style scoped>
.cockpit-number { display: inline-block; max-width: 100%; font: inherit; color: inherit; vertical-align: bottom; font-variant-numeric: tabular-nums; }
.number-final { position: absolute; width: 1px; height: 1px; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.number-visual { display: inline-flex; height: 1.1em; line-height: 1.1; white-space: nowrap; vertical-align: bottom; }
.digit-window { width: 1ch; height: 1.1em; overflow: hidden; flex: none; }
.digit-strip { display: flex; flex-direction: column; }
.digit-glyph { height: 1.1em; flex: none; text-align: center; }
.number-punctuation { width: .6ch; flex: none; text-align: center; }
@media(prefers-reduced-motion:reduce) { .digit-strip { transition: none; } }
</style>
